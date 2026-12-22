package org.loco.agent

import android.app.KeyguardManager
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.projection.MediaProjection
import android.media.projection.MediaProjectionManager
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Build
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import android.os.SystemClock
import org.json.JSONArray
import org.json.JSONObject
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean

/** Service visible : contacts réguliers avec loco, relais du bureau distant, et capture d'écran si autorisée. */
class LocoService : Service() {
    @Volatile private var checking = false
    private lateinit var agent: Agent
    @Volatile private var remote: RemoteClient? = null
    @Volatile private var remoteThread: Thread? = null
    @Volatile private var capture: ScreenCapture? = null
    // Partage d'écran masqué par le système : certaines surcouches (OxygenOS, ColorOS) protègent un partage accordé
    // sans fenêtre d'accord et n'y laissent voir que leurs barres, les applications restant noires. Repéré pendant une
    // session, il est arrêté et n'est plus redemandé tant que l'application tourne : l'accessibilité donne l'image.
    @Volatile private var projectionMasked = false
    private val work = Executors.newSingleThreadExecutor()     // installations demandées par loco, une à la fois
    private val updating = AtomicBoolean(false)
    private val pace = Object()                                // attente entre deux contacts
    private var wake = false                                   // contact à faire sans attendre (sous « pace »)
    @Volatile private var working = false                      // commande ou mise à jour reçue au dernier contact
    private var netWatch: ConnectivityManager.NetworkCallback? = null

    override fun onCreate() {
        super.onCreate()
        alive = true
        agent = Agent(this)
        // Type explicite : sans lui, Android 14+ exigerait aussi le type « projection d'écran », pas encore autorisé ici.
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIF_ID, notification(getString(R.string.svc_connecting)), ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTIF_ID, notification(getString(R.string.svc_connecting)))
        }
        // Après un redémarrage, sans attendre le premier contact — jamais hors d'un réseau de confiance.
        if (agent.store.keepAdb && onTrustedNetwork()) AdbProbe.keep(this)
        watchNetwork()
        watchPower()
        startRemote()
    }

    /** Canal des sessions (terminal, écran, fichiers) dans son propre fil, à côté du contact régulier. */
    private fun startRemote() {
        val client = RemoteClient(this, agent.store, ::screenSource, ::screenReady, ::onTrustedNetwork) { on ->
            watched = on
            showControl()
            if (!on) lockNow()
        }
        remote = client
        remoteThread = Thread({ client.run() }, "loco-remote").apply { isDaemon = true; start() }
    }

    /** Canal des sessions arrêté (erreur imprévue) ou muet alors que le contact régulier passe (loco le voit et répond
     *  « remote »: "restart") : un canal neuf remplace l'ancien, au lieu d'ignorer les sessions jusqu'au redémarrage du
     *  service — l'appareil restait « en ligne » sans qu'aucun terminal, écran ni fichier ne s'ouvre. */
    private fun keepRemote(restart: Boolean) {
        val alive = remoteThread?.isAlive == true
        if (alive && !restart) return
        if (remote?.inUse == true && alive) return             // une session passe encore : rien à relancer
        remote?.stop()
        android.util.Log.i("loco", if (alive) "canal des sessions relancé (muet pour loco)" else "canal des sessions relancé (fil arrêté)")
        startRemote()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        when (intent?.action) {
            ACTION_SCREEN_ON -> startCapture(intent)
            ACTION_SCREEN_OFF -> stopCapture()
            ACTION_NETWORKS -> { Networks.invalidate(); nudge(true) }     // réglage changé dans l'application
            ACTION_CHECKIN -> nudge(true)                                 // application ouverte, action en attente : contact tout de suite
            // Réveil programmé : signe de vie par le canal (rouvert s'il était tombé), contact s'il est dû. Hors ligne,
            // le contact seul tente sa chance ; il relancera le canal s'il aboutit.
            ACTION_WAKE -> if (offline) nudge(true) else { remote?.poke(); nudge(false) }
            ACTION_AWAKE -> { KeepAwake.apply(this); remote?.poke(); nudge(false) }       // réglage « toujours joignable » changé
            ACTION_UPDATE -> installOffered()
        }
        if (!checking && agent.store.enrolled) {
            checking = true
            Thread(::checkinLoop, "loco-checkin").start()
        }
        return START_STICKY
    }

    /** Réveille la boucle des contacts : pour un contact immédiat ([now]), ou pour recalculer son attente (écran allumé,
     *  alimentation changée, réveil programmé). */
    private fun nudge(now: Boolean) = synchronized(pace) {
        if (now) { wake = true; KeepAwake.begin(this, "contact") }
        pace.notifyAll()
    }

    /** Secondes entre deux contacts : ce que loco demande ; au repos (sur batterie, écran éteint), un quart d'heure s'il ne
     *  se passe rien — le canal, lui, donne signe de vie à chaque réveil et rapporte les actions en attente. */
    private fun spacing(wait: Int, fails: Int): Int {
        val rest = KeepAwake.resting(this)
        return when {
            paused != null -> if (rest) 300 else 30
            // Hors ligne : on réessaie vite, avec un délai qui croît (5, 10, 20, 40, 60 s) puis plafonne, pour retrouver
            // le serveur sans attendre l'intervalle complet ni marteler le réseau.
            fails > 0 -> if (rest) 300 else minOf(wait, 5 * (1 shl minOf(fails - 1, 4)), 60)
            rest && wait >= 120 -> REST_CONTACT
            else -> wait
        }
    }

    private fun checkinLoop() {
        var fails = 0
        while (checking) {
            var wait = 120
            synchronized(pace) { wake = false }
            working = false
            val before = paused != null
            KeepAwake.begin(this, "contact")
            val net = Networks.current(this, agent.store)
            if (!net.active) {
                // Hors réseau de confiance : aucun contact. Le service reste visible et dit pourquoi ; il reprend dès
                // que le réseau change (watchNetwork) ou que la personne change son réglage.
                paused = pauseText(net); offline = false; fails = 0
                if (!before) remote?.poke()          // le canal se ferme tout de suite
                refresh()
            } else try {
                paused = null
                if (before) remote?.poke()
                ControlKeeper.ensure(this, agent.store)     // contrôle à distance coupé par Android : rallumé, ou signalé
                keepRemote(false)                           // fil du canal des sessions arrêté : relancé
                val answer = agent.checkin()
                wait = answer.optInt("interval", 120)
                if (fails > 0) remote?.poke()        // loco retrouvé : le canal n'attend pas la fin de son délai
                lastContact = System.currentTimeMillis(); offline = false; fails = 0
                refresh()
                handle(answer)
            } catch (e: Net.HttpError) {
                if (e.code == 401) { agent.store.clear(); stopSelf(); return }
                offline = true; fails++
                refresh(getString(R.string.svc_server_error, e.code))
            } catch (e: Exception) {
                offline = true; fails++
                refresh(getString(R.string.svc_offline))
            }
            rest(wait, fails)
        }
        KeepAwake.end("contact")
    }

    /** Attend le prochain contact, d'une traite : aucun réveil entre-temps, sauf nudge(). L'horloge continue compte aussi
     *  la veille de l'appareil, et l'attente est recalculée à chaque réveil (écran allumé, alimentation). */
    private fun rest(wait: Int, fails: Int) = synchronized(pace) {       // tout sous « pace » : aucun nudge() ne se perd
        val since = SystemClock.elapsedRealtime()
        while (checking && !wake) {
            // Réseaux de confiance : l'état peut basculer sans que le réseau change (application qui quitte l'écran sans
            // l'autorisation « toujours », localisation coupée) — le relire toutes les cinq secondes, trente écran éteint.
            val watched = agent.store.netMode != Networks.ALL
            if (watched && onTrustedNetwork() != (paused == null)) break
            val left = since + spacing(wait, fails) * 1000L - SystemClock.elapsedRealtime()
            if (left <= 0) break
            if (!working) KeepAwake.end("contact")          // installation en cours : le verrou va jusqu'à sa limite
            try {
                pace.wait(if (watched) minOf(left, if (KeepAwake.interactive(this)) 5_000L else 30_000L) else left)
            } catch (_: InterruptedException) {
            }
        }
    }

    // --- Joignable en permanence (voir KeepAwake) ---------------------------
    private var powerWatch: android.content.BroadcastReceiver? = null

    /** Branché ou débranché : le processeur est tenu éveillé, ou relâché, aussitôt, et loco apprend le nouveau rythme du
     *  canal. Écran allumé : l'heure affichée est remise à jour, et le contact fait s'il est dû. */
    private fun watchPower() {
        val watch = object : android.content.BroadcastReceiver() {
            override fun onReceive(context: Context, intent: Intent) {
                if (intent.action == Intent.ACTION_SCREEN_ON) {
                    refresh()
                    if (remote?.linked == false) remote?.poke()
                } else {
                    remote?.poke()
                    KeepAwake.apply(this@LocoService)
                }
                nudge(false)
            }
        }
        val filter = android.content.IntentFilter().apply {
            addAction(Intent.ACTION_POWER_CONNECTED); addAction(Intent.ACTION_POWER_DISCONNECTED); addAction(Intent.ACTION_SCREEN_ON)
        }
        try {
            if (Build.VERSION.SDK_INT >= 33) registerReceiver(watch, filter, Context.RECEIVER_NOT_EXPORTED) else registerReceiver(watch, filter)
            powerWatch = watch
        } catch (_: Exception) {
        }
        KeepAwake.apply(this)
    }

    // --- Réseaux de confiance ----------------------------------------------
    private fun onTrustedNetwork() = Networks.current(this, agent.store).active

    private fun pauseText(net: Networks.Status) = when (net.why) {
        Networks.Why.OTHER_WIFI -> getString(R.string.svc_paused_wifi, net.wifi ?: "")
        Networks.Why.UNNAMED -> getString(R.string.svc_paused_unnamed)
        Networks.Why.WIRED -> getString(R.string.svc_paused_wired)
        else -> getString(R.string.svc_paused_mobile)
    }

    /** Changement de réseau : l'agent se met en pause ou reprend tout de suite, sans attendre son prochain contact. */
    private fun watchNetwork() {
        val watch = object : ConnectivityManager.NetworkCallback() {
            private var current: Network? = null
            override fun onAvailable(network: Network) {
                val other = current != null && current != network
                current = network
                if (other) remote?.renew()              // Wi-Fi, données mobiles, VPN : le canal passe sur le nouveau réseau
                if (offline) nudge(true)
                changed()
            }
            override fun onLost(network: Network) = changed()
            override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) = changed()
        }
        try {
            (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager).registerDefaultNetworkCallback(watch)
            netWatch = watch
        } catch (_: Exception) {
        }
    }

    private fun changed() {
        if (agent.store.netMode == Networks.ALL) return
        Networks.invalidate()
        // Ne réveiller la boucle que si l'état bascule : ces événements arrivent aussi pour un simple changement de signal.
        if (Networks.current(this, agent.store).active != (paused == null)) nudge(true)
    }

    /** Commandes reçues (installations, retrait) et mise à jour de l'application proposée par le serveur. */
    private fun handle(answer: JSONObject) {
        if (answer.optString("remote") == "restart") keepRemote(true)
        piloted = answer.optBoolean("control", false)
        showControl()
        // loco a appairé cet appareil par adb : garder son débogage sans fil joignable tant que c'est le cas.
        val keep = answer.optJSONObject("adb")?.optBoolean("keep", false) ?: false
        if (keep != agent.store.keepAdb) agent.store.keepAdb = keep
        val managed = answer.optJSONObject("adb")?.optBoolean("managed", false) ?: false
        if (managed != agent.store.adbManaged) agent.store.adbManaged = managed
        if (keep) AdbProbe.keep(this)
        val commands = answer.optJSONArray("commands") ?: JSONArray()
        working = commands.length() > 0
        for (i in 0 until commands.length()) {
            val cmd = commands.getJSONObject(i)
            when (cmd.optString("action")) {
                "install-apk" -> work.execute { Apps(this, agent.store).run(cmd) }
                "remove-package" -> work.execute { Apps(this, agent.store).remove(cmd) }
                "uninstall" -> work.execute { leave(cmd) }
                else -> work.execute { Apps(this, agent.store).unsupported(cmd) }
            }
        }
        // Mise à jour de l'application proposée par le serveur : gardée pour l'écran de l'application, qui permet de
        // l'installer tout de suite ; et tentée seule, hors session, une fois par jour.
        val update = answer.optJSONObject("agent_apk")?.takeIf {
            it.optString("sha256").length == 64 && Apps.newer(it.optString("version"), BuildConfig.VERSION_NAME)
        }
        offered = update
        if (update == null) updateProblem = null
        if (update != null && remote?.inUse != true && updating.compareAndSet(false, true)) {
            working = true
            work.execute {
                try { Apps(this, agent.store).selfUpdate(update) } finally { updating.set(false) }
            }
        }
    }

    /** « Installer la mise à jour », touché dans l'application : téléchargement puis fenêtre d'installation d'Android. */
    private fun installOffered() {
        val update = offered ?: return
        if (paused != null) return                                  // hors des réseaux de confiance : aucun échange avec loco
        if (!updating.compareAndSet(false, true)) return           // déjà en cours
        updateProblem = null
        installing = true
        work.execute {
            try { updateProblem = Apps(this, agent.store).selfUpdate(update, asked = true) } finally { installing = false; updating.set(false) }
        }
    }

    /** « Retirer l'agent » depuis le portail : l'appareil quitte loco ; l'application reste installée. */
    private fun leave(cmd: JSONObject) {
        Apps(this, agent.store).report(cmd.getLong("id"), "success", getString(R.string.apps_left))
        checking = false
        nudge(false)
        agent.store.clear()
        stopSelf()
    }

    // --- Écran d'une session -----------------------------------------------
    /** Écran à montrer à la session qui s'ouvre, ou null si rien n'est autorisé sur l'appareil. */
    private fun screenSource(): FrameSource? = if (screenReady()) LiveScreen() else null

    private fun screenReady() = capture != null || ProjectionActivity.silent(this) || InputService.instance?.screen != null

    /**
     * Écran d'une session, obtenu sans geste sur l'appareil : le partage d'écran s'il est en cours ou si Android l'a
     * autorisé une fois pour toutes (il est alors repris, sans fenêtre), sinon la lecture par le service d'accessibilité,
     * plus lente. La source est choisie à chaque image : si Android coupe le partage (verrouillage de l'appareil),
     * l'accessibilité prend le relais, et le partage est redemandé une fois l'appareil déverrouillé.
     */
    private inner class LiveScreen : FrameSource {
        private var asked = 0L

        init {
            if (capture == null && askProjection()) {
                val limit = SystemClock.uptimeMillis() + 4000
                while (capture == null && SystemClock.uptimeMillis() < limit) pause(100)
            }
            val limit = SystemClock.uptimeMillis() + 1500          // première image prête : pas d'écran noir à l'ouverture
            while (frame() == null && SystemClock.uptimeMillis() < limit) pause(50)
        }

        private fun pause(ms: Long) { try { Thread.sleep(ms) } catch (_: InterruptedException) {} }

        private fun askProjection(): Boolean {
            val now = SystemClock.uptimeMillis()
            if (projectionMasked || now - asked < 5000 || !ProjectionActivity.silent(this@LocoService)) return false
            if ((getSystemService(Context.KEYGUARD_SERVICE) as KeyguardManager).isKeyguardLocked) return false
            asked = now
            return try { ProjectionActivity.request(this@LocoService); true } catch (_: Exception) { false }
        }

        private var fresh = 0L          // dernière image venue du partage
        private var last: Frame? = null

        private var checkedAt = 0L      // dernière comparaison du partage avec l'accessibilité
        private var darkSeen = 0        // comparaisons de suite où seul le partage était noir

        /** Le partage d'écran est-il masqué par le système ? Ses images restent noires (barres du système à part) là où
         *  l'accessibilité montre l'écran — deux fois de suite, à deux secondes d'écart, pour ne pas confondre avec un
         *  écran qui change. Rien n'est comparé tant que le partage montre quelque chose. */
        private fun masked(f: Frame, now: Long): Boolean {
            if (lit(f) >= 0.02) { darkSeen = 0; return false }
            if (now - checkedAt < 2000) return false
            checkedAt = now
            val other = InputService.instance?.screen?.frame() ?: return false
            darkSeen = if (lit(other) > 0.10) darkSeen + 1 else 0
            return darkSeen >= 2
        }

        /** Part de l'image qui n'est pas noire, sur une grille de 40 × 40 points. */
        private fun lit(f: Frame): Double {
            if (f.width <= 0 || f.height <= 0) return 0.0
            var on = 0
            for (j in 0 until 40) for (i in 0 until 40) {
                val k = (((j * f.height / 40) * f.width) + i * f.width / 40) * 4
                if (k + 2 < f.data.size && (f.data[k].toInt() and 0xff) + (f.data[k + 1].toInt() and 0xff) + (f.data[k + 2].toInt() and 0xff) > 60) on++
            }
            return on / 1600.0
        }

        override fun frame(): Frame? {
            val now = SystemClock.uptimeMillis()
            var shared = if (projectionMasked) null else capture
            var f = shared?.frame()
            if (f != null && masked(f, now)) {
                projectionMasked = true
                Handler(Looper.getMainLooper()).post { stopCapture() }
                shared = null
                f = null
            }
            if (shared == null) askProjection()
            // Partage absent, ou repris à l'instant et encore muet : l'accessibilité fournit l'image en attendant.
            if (f != null) fresh = now else if (shared == null || now - fresh > 2000) f = InputService.instance?.screen?.frame()
            if (f != null) last = f
            return f ?: last            // jamais d'écran noir au passage d'une source à l'autre
        }

        private fun known(): FrameSource? = (if (projectionMasked) null else capture) ?: InputService.instance?.screen
        override val width get() = known()?.width ?: 0
        override val height get() = known()?.height ?: 0
        override val screenWidth get() = known()?.screenWidth ?: 0
        override val screenHeight get() = known()?.screenHeight ?: 0
    }

    // --- Capture d'écran (MediaProjection) ---------------------------------
    private fun startCapture(intent: Intent) {
        if (capture != null) return
        val code = intent.getIntExtra(EXTRA_CODE, 0)
        shownText = null                            // la notification est remplacée ci-dessous
        val data = intent.getParcelableExtra<Intent>(EXTRA_DATA) ?: return
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(NOTIF_ID, notification(getString(R.string.svc_screen_on)),
                ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION or ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        }
        val mgr = getSystemService(Context.MEDIA_PROJECTION_SERVICE) as MediaProjectionManager
        val projection = mgr.getMediaProjection(code, data) ?: return
        projection.registerCallback(object : MediaProjection.Callback() {
            override fun onStop() { stopCapture() }
        }, Handler(Looper.getMainLooper()))
        capture = try {
            ScreenCapture(this, projection)
        } catch (e: Exception) {
            projection.stop(); null
        }
        sharing = capture != null
        refresh()
    }

    private fun stopCapture() {
        capture?.stop()
        capture = null
        sharing = false
        refresh()
    }

    // --- Notification ------------------------------------------------------
    private var channelReady = false

    private fun notification(text: String): Notification {
        if (Build.VERSION.SDK_INT >= 26 && !channelReady) {
            channelReady = true
            val ch = NotificationChannel(CHANNEL, getString(R.string.app_name), NotificationManager.IMPORTANCE_LOW)
            ch.description = getString(R.string.svc_channel_desc)
            manager().createNotificationChannel(ch)
        }
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE)
        return Notification.Builder(this, CHANNEL)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(text)
            .setSmallIcon(R.drawable.ic_stat_loco)
            .setContentIntent(open)
            .setOngoing(true)
            .build()
    }

    @Volatile private var shownText: String? = null     // texte affiché, et s'il s'agit de l'heure du dernier contact
    private var shownClock = false
    private var offlineText: String? = null             // dernière erreur dite : réaffichée telle quelle tant qu'elle dure

    /** Notification du service, refaite seulement si son texte change ; l'heure du dernier contact, que personne ne lit
     *  écran éteint, attend que l'écran s'allume. */
    @Synchronized
    private fun refresh(text: String? = null) {
        if (text != null) offlineText = text
        val clock = text == null && paused == null && capture == null && !offline && lastContact > 0L
        val base = text ?: paused ?: when {
            capture != null -> getString(R.string.svc_screen_on)
            clock -> getString(R.string.svc_connected, clock())
            offline -> offlineText ?: getString(R.string.svc_offline)
            else -> getString(R.string.svc_connecting)
        }
        if (base == shownText || clock && shownClock && shownText != null && !KeepAwake.interactive(this)) return
        shownText = base
        shownClock = clock
        manager().notify(NOTIF_ID, notification(base))
    }

    @Volatile private var piloted = false      // loco pilote l'écran par adb (annoncé à chaque contact)
    @Volatile private var watched = false      // une session d'écran est ouverte par l'agent

    private var controlShown = true            // peut-être affichée par une exécution précédente : retirée une fois

    private fun showControl() = Handler(Looper.getMainLooper()).post { controlNotice(piloted || watched) }

    /**
     * Fin de la dernière session d'écran sur un téléphone ou une tablette : l'appareil se verrouille aussitôt, pour ne
     * pas rester ouvert après le départ de la personne qui le pilotait depuis loco (pas sur un téléviseur, qui n'a pas de
     * verrouillage). Sans délai de grâce : une session rouverte juste après — pour vérifier, justement — trouve l'appareil
     * verrouillé (« Déverrouiller », dans la session). Jamais pendant que loco pilote encore l'écran par adb. Par le
     * service d'accessibilité (Android 9 et plus), comme le bouton marche/arrêt ; le résultat va au journal d'Android
     * (étiquette « loco »).
     */
    private fun lockNow() {
        if (Inventory.form(this) == "tv") return
        Handler(Looper.getMainLooper()).post {
            if (watched || piloted) return@post                       // une autre session d'écran, ou adb, pilote encore
            val input = InputService.instance
            val outcome = if (input == null) "service d'accessibilité absent" else input.lockScreen()
            android.util.Log.i("loco", "fin de la session d'écran : verrouillage — $outcome")
        }
    }

    /** Garde-fou : tant qu'un administrateur voit ou pilote l'écran (session de l'agent, ou adb sans dialogue système),
     *  l'appareil l'affiche, bien en vue. */
    private fun controlNotice(on: Boolean) {
        val nm = manager()
        if (!on) {
            if (controlShown) nm.cancel(CONTROL_NOTIF)
            controlShown = false
            return
        }
        controlShown = true
        if (Build.VERSION.SDK_INT >= 26) {
            val ch = NotificationChannel(CONTROL_CHANNEL, getString(R.string.control_channel), NotificationManager.IMPORTANCE_HIGH)
            nm.createNotificationChannel(ch)
        }
        nm.notify(CONTROL_NOTIF, Notification.Builder(this, CONTROL_CHANNEL)
            .setContentTitle(getString(R.string.control_title))
            .setContentText(getString(R.string.control_text))
            .setStyle(Notification.BigTextStyle().bigText(getString(R.string.control_text)))
            .setSmallIcon(R.drawable.ic_stat_loco)
            .setContentIntent(PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE))
            .setOngoing(true)
            .build())
    }

    private fun manager() = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    private fun clock() = SimpleDateFormat("HH:mm", Locale.getDefault()).format(Date(lastContact))

    override fun onDestroy() {
        alive = false
        powerWatch?.let { try { unregisterReceiver(it) } catch (_: Exception) {} }
        KeepAwake.release()
        checking = false
        nudge(false)
        KeepAwake.end("contact")
        paused = null
        netWatch?.let { try { (getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager).unregisterNetworkCallback(it) } catch (_: Exception) {} }
        remote?.stop()
        controlNotice(false)
        stopCapture()
        work.shutdown()
        super.onDestroy()
    }

    override fun onBind(intent: Intent?): IBinder? = null

    companion object {
        private const val CHANNEL = "loco"
        private const val NOTIF_ID = 1
        private const val REST_CONTACT = 870        // 14 min 30 : le troisième réveil programmé (5 min) fait le contact
        private const val CONTROL_CHANNEL = "control"
        private const val CONTROL_NOTIF = 2

        /** Dernier contact réussi avec loco (millisecondes), et état du dernier essai. */
        @Volatile var alive = false                 // service démarré (réveil programmé : simple relance)
        @Volatile var lastContact = 0L
            private set
        @Volatile var offline = false
            private set

        /** Mise à jour de l'application proposée par le serveur à son dernier contact (version, sha256), ou null. */
        @Volatile var offered: JSONObject? = null
            private set
        /** Une installation demandée dans l'application est en cours ; et ce qui a empêché la dernière, ou null. */
        @Volatile var installing = false
            private set
        @Volatile var updateProblem: String? = null
            private set

        /** Texte de la pause quand l'appareil est hors de ses réseaux de confiance ; null quand l'agent est actif. */
        @Volatile var paused: String? = null
            private set

        /** Vrai tant que l'écran est réellement partagé (reflète la capture, pas un drapeau persistant). */
        @Volatile var sharing = false
            private set
        const val ACTION_WAKE = "org.loco.agent.WAKE"
        const val ACTION_AWAKE = "org.loco.agent.AWAKE"
        const val ACTION_SCREEN_ON = "org.loco.agent.SCREEN_ON"
        const val ACTION_SCREEN_OFF = "org.loco.agent.SCREEN_OFF"
        const val ACTION_NETWORKS = "org.loco.agent.NETWORKS"
        const val ACTION_CHECKIN = "org.loco.agent.CHECKIN"
        const val ACTION_UPDATE = "org.loco.agent.UPDATE"
        const val EXTRA_CODE = "code"
        const val EXTRA_DATA = "data"

        fun start(context: Context) {
            val i = Intent(context, LocoService::class.java)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(i) else context.startService(i)
        }

        fun startScreen(context: Context, code: Int, data: Intent) {
            val i = Intent(context, LocoService::class.java).setAction(ACTION_SCREEN_ON)
                .putExtra(EXTRA_CODE, code).putExtra(EXTRA_DATA, data)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(i) else context.startService(i)
        }

        fun stopScreen(context: Context) {
            context.startService(Intent(context, LocoService::class.java).setAction(ACTION_SCREEN_OFF))
        }

        /** Réveil programmé (KeepAwakeReceiver) : signe de vie, contact s'il est dû ; le service repart s'il avait été arrêté. */
        fun wakeUp(context: Context) {
            val intent = Intent(context, LocoService::class.java).setAction(ACTION_WAKE)
            try {
                // Service en marche (premier plan) : simple relance. Arrêté (application tuée) : il repart au premier
                // plan, permis le temps d'un réveil programmé.
                if (alive || Build.VERSION.SDK_INT < 26) context.startService(intent) else context.startForegroundService(intent)
            } catch (_: Exception) {
            }
        }

        /** Réglage « toujours joignable » changé dans l'application. */
        fun awakeChanged(context: Context) {
            try { context.startService(Intent(context, LocoService::class.java).setAction(ACTION_AWAKE)) } catch (_: Exception) {}
        }

        /** Application ouverte, action en attente… : un contact tout de suite. */
        fun checkNow(context: Context) {
            try { context.startService(Intent(context, LocoService::class.java).setAction(ACTION_CHECKIN)) } catch (_: Exception) {}
        }

        /** Installe maintenant la mise à jour proposée (voir [offered]). */
        fun installUpdate(context: Context) {
            try { context.startService(Intent(context, LocoService::class.java).setAction(ACTION_UPDATE)) } catch (_: Exception) {}
        }

        /** Réseaux de confiance changés dans l'application : le service réévalue tout de suite. */
        fun networksChanged(context: Context) {
            Networks.invalidate()
            try { context.startService(Intent(context, LocoService::class.java).setAction(ACTION_NETWORKS)) } catch (_: Exception) {}
        }

        fun stop(context: Context) = context.stopService(Intent(context, LocoService::class.java))
    }
}
