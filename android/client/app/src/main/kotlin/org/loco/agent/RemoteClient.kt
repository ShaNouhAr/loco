package org.loco.agent

import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.util.TreeMap

/**
 * Relais du bureau/terminal/fichiers : interroge /agent/api/remote, relaie l'écran encodé et les entrées par paquets
 * numérotés et acquittés (jamais de rejeu après une coupure). Aucune connexion entrante : l'appareil sort en HTTPS.
 */
class RemoteClient(private val context: Context, private val store: Store, private val screen: () -> FrameSource?,
                   private val screenReady: () -> Boolean, private val allowed: () -> Boolean,
                   private val onWatching: (Boolean) -> Unit) {
    private val sessions = HashMap<String, Session>()
    @Volatile private var running = true
    /** Vrai tant qu'une session (écran, terminal, fichiers) est ouverte : pas de mise à jour de l'application pendant ce temps. */
    @Volatile var inUse = false
        private set
    private var watching = false     // une session d'écran est ouverte : l'appareil l'affiche (notification)
    private var lastActivity = 0L
    private var lastCheckin = 0L
    @Volatile private var failures = 0
    private val stats = Rfb.Stats("échanges")
    // Canal persistant quand loco l'offre (RelaySocket), sinon allers-retours HTTPS comme avant. Canal absent ou rompu :
    // nouvel essai plus tard, de plus en plus rarement (30 s à 10 min).
    @Volatile private var relay: RelaySocket? = null
    private var relayRetryAt = 0L
    private var relayRetryIn = 30_000L
    private var relaySince = 0L          // canal ouvert depuis (horloge continue, veille comprise)
    private var lastExchange = 0L        // dernier échange réussi par le canal
    /** Le canal persistant est ouvert : loco prévient, il n'y a rien à relever. */
    val linked: Boolean get() = relay?.broken == false

    // Sur batterie, un signe de vie toutes les 20 s réveillait la radio en permanence. loco dit le silence qu'il accepte
    // (« quiet », 5 min) ; l'appareil l'annonce à chaque échange et se tait d'autant, son canal ouvert. Un équipement du
    // réseau qui coupe plus tôt les connexions muettes (trois fois de suite) fait revenir aux 20 s pour quelques heures.
    private var serverQuiet = 0          // secondes, 0 : serveur plus ancien
    private var announced = 0            // silence annoncé au dernier échange
    private var cuts = 0
    private var fragileUntil = 0L
    @Volatile private var moved = false  // réseau changé : le canal est à refaire

    private val wakeLock = Object()
    private var woken = false

    /** Réveil programmé, alimentation ou réseau changé : l'échange suivant part tout de suite (canal persistant rouvert
     *  s'il était tombé), sans attendre la fin d'un délai après échec. */
    fun poke() {
        failures = 0
        signal()
    }

    /** L'appareil a changé de réseau : le canal ouvert sur l'ancien ne sert plus, un neuf le remplace aussitôt. */
    fun renew() {
        moved = true
        poke()
    }

    /** Quelque chose à échanger tout de suite : loco prévient, ou une session a écrit. Le processeur est tenu jusqu'à la
     *  fin de l'échange : un message reçu en veille ne le garde éveillé qu'un instant. */
    private fun signal() {
        synchronized(wakeLock) {
            woken = true
            if (!inUse) KeepAwake.begin(context, "canal")
            wakeLock.notifyAll()
        }
    }

    /** Attend [ms], écourté dès que loco prévient ou qu'une session a quelque chose à envoyer. */
    private fun await(ms: Long) {
        synchronized(wakeLock) {
            if (!woken && ms > 0) {
                if (sessions.isEmpty() && ms >= 1000) KeepAwake.end("canal")
                try { wakeLock.wait(ms) } catch (_: InterruptedException) {}
            }
            woken = false
        }
    }

    private fun dropRelay() {
        relay?.close()
        relay = null
        // Canal qui tenait depuis un moment : rouvert tout de suite. Refusé ou coupé aussitôt : de plus en plus rarement.
        val healthy = SystemClock.elapsedRealtime() - relaySince > 60_000
        relayRetryAt = if (healthy) 0L else System.currentTimeMillis() + relayRetryIn
    }

    /** Canal coupé pendant un silence annoncé, bien avant sa fin : compté, voir [fragileUntil]. */
    private fun noteCut() {
        val now = SystemClock.elapsedRealtime()
        if (announced == 0 || now - lastExchange !in 25_000 until announced * 1000L) return
        if (++cuts >= 3) { cuts = 0; fragileUntil = now + 6 * 3_600_000L }
    }

    /** Un échange, par le canal persistant s'il est ouvert. Canal rompu : le même échange repart par HTTPS (rien n'est
     *  rejoué, les paquets sont numérotés). */
    private fun send(body: String): String {
        val server = store.server
        val token = store.token
        if (moved) {
            moved = false
            relay?.close()
            relay = null
            relayRetryAt = 0L; relayRetryIn = 30_000L; cuts = 0; fragileUntil = 0L
        }
        relay?.let {
            if (it.broken) noteCut()
            if (it.broken || it.key != "$server\n$token") dropRelay()
        }
        if (relay == null && System.currentTimeMillis() >= relayRetryAt) {
            try {
                relay = RelaySocket(server, token, store.caPem, ::signal)
                relaySince = SystemClock.elapsedRealtime()
                lastExchange = relaySince
                relayRetryIn = 30_000L
            } catch (e: Exception) {
                relayRetryAt = System.currentTimeMillis() + relayRetryIn
                relayRetryIn = minOf(600_000L, relayRetryIn * 2)
            }
        }
        relay?.let { link ->
            try {
                return link.exchange(body, 15000).also {
                    val now = SystemClock.elapsedRealtime()
                    if (now - lastExchange > 100_000) cuts = 0          // un long silence a bien tenu
                    lastExchange = now
                }
            } catch (e: Net.HttpError) {
                throw e
            } catch (e: Exception) {
                dropRelay()
            }
        }
        return Net.postJson("$server/agent/api/remote", body, store.caPem, token, timeoutMs = 20000)
    }

    private inner class Session(val id: String, val kind: String) {
        val toAgent = Pipe()         // navigateur -> agent (messages RFB, frappes, requêtes de fichiers)
        val toBrowser = Pipe().also { it.onData = ::signal }   // agent -> navigateur (écran encodé, sortie du terminal, réponses)
        var ack = 0L                 // dernier paquet entrant consommé
        var seq = 0L                 // compteur sortant
        var pending = ByteArray(0)   // un seul envoi en vol, gardé jusqu'à l'acquittement
        var state = "active"
        var error = ""
        var consent = ""
        private val inbound = TreeMap<Long, ByteArray>()
        var thread: Thread? = null

        /** Fil de la session ; à sa fin, ce qui reste à envoyer part encore, puis la session se ferme. */
        fun start(name: String, body: () -> Unit) {
            thread = Thread({
                try {
                    body()
                } catch (e: Exception) {
                    error = (e.message ?: "session terminée").take(300)
                } finally {
                    toBrowser.close()
                }
            }, "loco-$name-$id").also { it.isDaemon = true; it.start() }
        }

        fun ingest(packets: JSONArray) {
            for (i in 0 until packets.length()) {
                val p = packets.getJSONObject(i)
                val s = p.getLong("seq")
                if (s <= ack || inbound.containsKey(s)) continue
                inbound[s] = Base64.decode(p.getString("data"), Base64.DEFAULT)
            }
            while (inbound.containsKey(ack + 1)) {
                val s = ack + 1
                toAgent.write(inbound.remove(s)!!)
                ack = s
            }
        }

        fun payload(): JSONObject {
            if (state == "active" && pending.isEmpty()) {
                val data = toBrowser.take(256 * 1024)
                if (data.isNotEmpty()) { pending = data; seq += 1 }
                else if (toBrowser.isClosed) { state = "closed"; if (error.isEmpty()) error = "Session terminée." }
            }
            return JSONObject()
                .put("id", id).put("ack", ack).put("seq", seq)
                .put("data", Base64.encodeToString(pending, Base64.NO_WRAP))
                .put("state", state).put("error", error).put("consent", consent)
        }

        fun close() {
            state = "closed"
            toAgent.close(); toBrowser.close()
        }
    }

    /** Un échange avec le serveur. Renvoie le délai conseillé avant le prochain, en millisecondes. */
    fun exchange(): Long {
        val payload = JSONObject()
        val arr = JSONArray()
        for (s in sessions.values) arr.put(s.payload())
        payload.put("sessions", arr)
        val battery = sessions.isEmpty() && KeepAwake.onBattery(context)
        val quiet = if (battery && SystemClock.elapsedRealtime() >= fragileUntil) serverQuiet else 0
        if (quiet > 0) payload.put("quiet", quiet)

        val started = System.currentTimeMillis()
        val body = payload.toString()
        val resp = JSONObject(send(body))
        announced = quiet
        serverQuiet = resp.optInt("quiet", 0).coerceIn(0, 600)
        if (sessions.isNotEmpty()) stats.add(body.length, System.currentTimeMillis() - started)
        // Action en attente pour cet appareil (le serveur le dit, comme aux agents Linux et Windows) : contact principal
        // tout de suite, au lieu d'attendre la minuterie (jusqu'à deux minutes).
        if (resp.optBoolean("checkin") && started - lastCheckin > 4000) {
            lastCheckin = started
            LocoService.checkNow(context)
        }
        val descriptors = resp.optJSONArray("sessions") ?: JSONArray()
        val seen = HashMap<String, JSONObject>()
        for (i in 0 until descriptors.length()) {
            val d = descriptors.getJSONObject(i)
            seen[d.getString("id")] = d
        }
        // Sessions disparues ou fermées côté serveur
        for (id in sessions.keys.toList()) {
            val d = seen[id]
            if (d == null || d.optString("state") == "closed") sessions.remove(id)?.close()
        }
        var busy = false
        var opened = false
        for ((id, d) in seen) {
            val stateD = d.optString("state")
            if (stateD != "waiting" && stateD != "active") continue
            val s = sessions.getOrPut(id) {
                opened = true
                Session(id, d.optString("kind")).also { session ->
                    // Session d'écran : l'écran en veille est rallumé avant la première image (voir Wake).
                    if (session.kind == "desktop") Wake.screen(context, waitMs = 1500)
                    val src = if (session.kind == "desktop") screen() else null
                    when (session.kind) {
                        "desktop" -> if (src != null) {
                            session.start("rfb") { Rfb.serveDesktop(session.toAgent, session.toBrowser, src, ScaledInput(context, src)) }
                        } else {
                            session.state = "closed"; session.error = context.getString(R.string.remote_no_screen)
                        }
                        "terminal" -> session.start("terminal") {
                            Terminal(context, d.optInt("cols", 80), d.optInt("rows", 24)).serve(session.toAgent, session.toBrowser)
                        }
                        "files" -> session.start("files") { FileSession(context).serve(session.toAgent, session.toBrowser) }
                        else -> { session.state = "closed"; session.error = context.getString(R.string.remote_unsupported) }
                    }
                }
            }
            if (d.optLong("ack") == s.seq) s.pending = ByteArray(0)
            // Accord : sur son propre appareil, l'autorisation de capture d'écran vaut accord.
            if (d.has("consent") && s.consent.isEmpty()) s.consent = if (screenReady()) "given" else "nobody"
            d.optJSONArray("packets")?.let { if (it.length() > 0) { s.ingest(it); busy = true } }
            if (s.toBrowser.available() > 0 || s.pending.isNotEmpty()) busy = true
        }
        // La poignée de main et le flux sont interactifs : rester rapide tant qu'il y a de l'activité récente,
        // ralentir seulement après un vrai silence (onglet caché, écran figé sans demande du navigateur).
        inUse = sessions.isNotEmpty()
        val seenNow = sessions.values.any { it.kind == "desktop" && it.state == "active" }
        if (seenNow != watching) { watching = seenNow; onWatching(seenNow) }
        val now = System.currentTimeMillis()
        // Une session qui s'ouvre compte comme une activité : sans cela, après une longue pause, son premier texte
        // attendait le relevé lent (1,2 s) d'une session silencieuse.
        if (busy || opened || sessions.isNotEmpty() && lastActivity == 0L) lastActivity = now
        // Aucune session : cadence demandée par le serveur — courte quand la fiche de l'appareil est ouverte dans le
        // portail, pour qu'une session s'ouvre sans attendre —, jamais plus lente qu'avant (3 s).
        if (sessions.isEmpty()) {
            // Sur batterie : le silence s'annonce avant de se taire (premier échange, session qui vient de se fermer).
            if (battery && quiet == 0 && serverQuiet > 0 && SystemClock.elapsedRealtime() >= fragileUntil) return 100
            // Action en attente, pas encore prise : ne pas se taire longtemps.
            val waiting = resp.optBoolean("checkin")
            if (linked) return if (quiet > 0 && !waiting) quiet * 1000L else 20_000        // canal persistant : loco prévient
            val asked = (resp.optDouble("interval", 3.0).let { if (it.isNaN()) 3.0 else it } * 1000).toLong().coerceIn(300L, 3000L)
            // Sans canal, sur batterie : relevé toutes les 10 s écran allumé, aux seuls réveils programmés écran éteint —
            // sauf quand quelqu'un regarde la fiche de l'appareil (cadence courte demandée par loco).
            if (!battery || asked < 3000L) return asked
            return if (quiet > 0 && !waiting && !KeepAwake.interactive(context)) quiet * 1000L else 10_000
        }
        // Des octets attendent encore (image plus grosse qu'un envoi) : enchaîner sans pause.
        if (sessions.values.any { it.toBrowser.available() > 0 }) return 0
        // Canal persistant : loco prévient et la sortie d'une session réveille ; il ne reste qu'un signe de vie (loco
        // ferme une session après 30 s sans nouvelles de l'appareil).
        if (relay?.broken == false) return if (busy) 0 else 10_000
        val idle = now - lastActivity
        return when {
            idle < 4000 -> 10
            idle < 15000 -> 250
            else -> 1200
        }
    }

    fun run() {
        while (running) {
            if (!allowed()) {
                // Hors réseau de confiance : les sessions ouvertes se ferment, et rien n'est demandé à loco.
                if (sessions.isNotEmpty() || watching || relay != null) pause()
                await(30_000)               // réveillé dès que le réseau redevient de confiance (LocoService)
                continue
            }
            val delay = try {
                exchange().also { failures = 0 }
            } catch (e: Net.HttpError) {
                android.util.Log.e("loco-remote", "HTTP ${e.code} : ${e.body.take(120)}")
                if (e.code == 401) { stop(); return }
                if (++failures <= 2) 2000 else retryDelay()
            } catch (e: Exception) {
                android.util.Log.e("loco-remote", "échange", e)
                // Une connexion gardée a pu être fermée par le serveur : un nouvel essai tout de suite la remplace
                // (rien n'est rejoué, les paquets sont numérotés). Ensuite seulement, espacer.
                if (++failures <= 2) 150 else retryDelay()
            }
            await(delay)
        }
        dropRelay()
        KeepAwake.end("canal")
    }

    /** loco injoignable : toutes les 3 s sur secteur ou pendant une session ; sur batterie, de plus en plus rarement (une
     *  minute au plus), et aux seuls réveils programmés écran éteint. Un contact réussi ou un changement de réseau
     *  relance aussitôt (poke). */
    private fun retryDelay(): Long {
        if (sessions.isNotEmpty() || !KeepAwake.onBattery(context)) return 3000
        if (!KeepAwake.interactive(context)) return 300_000
        return minOf(60_000L, 3000L shl (failures - 3).coerceIn(0, 5))
    }

    fun stop() {
        running = false
        pause()
        signal()
    }

    private fun pause() {
        dropRelay()
        for (s in sessions.values) s.close()
        sessions.clear()
        inUse = false
        if (watching) { watching = false; onWatching(false) }
    }

    /** Entrées vers le service d'accessibilité, recalées sur la taille réelle de l'écran. Le service est cherché à
     *  chaque événement : activé en cours de session, il prend effet sans rouvrir le bureau. */
    private class ScaledInput(private val context: Context, private val source: FrameSource) : InputSink {
        private fun sx(x: Int) = if (source.width > 0) x * source.screenWidth / source.width else x
        private fun sy(y: Int) = if (source.height > 0) y * source.screenHeight / source.height else y
        private var held = 0
        // Appareil rendormi pendant la session : le premier clic ou la première touche rallume l'écran, comme un
        // doigt sur un téléphone en veille — ce geste-là sert au réveil et n'est pas transmis.
        override fun pointer(buttons: Int, x: Int, y: Int) {
            val pressed = buttons and held.inv()
            held = buttons
            if (pressed != 0 && Wake.screen(context)) return
            InputService.instance?.pointer(buttons, sx(x), sy(y))
        }
        override fun key(down: Boolean, keysym: Long) {
            // Le marqueur « Déverrouiller » réveille lui-même l'écran : il n'est jamais avalé par le réveil.
            if (down && keysym != InputService.XF86_WAKEUP && Wake.screen(context)) return
            InputService.instance?.key(down, keysym)
        }
        override fun clipboard(text: String) {
            Handler(Looper.getMainLooper()).post {
                try {
                    (context.getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager)
                        .setPrimaryClip(ClipData.newPlainText("loco", text))
                } catch (_: Exception) {
                }
            }
        }
    }
}
