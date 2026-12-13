package org.loco.admin

import android.net.Uri
import android.os.Build
import android.os.CancellationSignal
import android.os.SystemClock
import android.webkit.WebView
import org.json.JSONObject
import org.json.JSONTokener
import javax.crypto.Cipher

/** Connexion biométrique et enregistrement du mot de passe (voir Vault ; côté portail : admin_app.py, app.js).
 *
 *  1. Le portail signale à l'application les formulaires envoyés (pont LocoAdmin) : connexion, nouveau mot de passe,
 *     déconnexion. Rien n'est gardé tant que la page suivante n'a pas montré la réussite : le portail marque ses pages
 *     (attributs data-app-* de <html> : connexion, double authentification, mot de passe temporaire, session ouverte).
 *  2. Après une connexion réussie avec le mot de passe saisi, ou un mot de passe changé, l'application propose de
 *     l'enregistrer ; la personne confirme par biométrie, qui seule permet de le chiffrer.
 *  3. Sur la page de connexion, le portail montre « Se connecter par biométrie » et le demande d'emblée : la biométrie
 *     ouvre le mot de passe, que l'application place dans le formulaire du serveur avant de l'envoyer.
 *  4. Un mot de passe enregistré que loco refuse (changé ailleurs) est oublié aussitôt : un seul essai, jamais de
 *     blocage du compte par une série d'échecs. */
class SignIn(private val activity: MainActivity, private val vault: Vault) {
    private enum class What { LOGIN, CHANGE }

    /** Formulaire parti depuis la page numéro `page` : la page suivante dira s'il a réussi. */
    private class Sent(val what: What, val user: String, val password: String, val fromVault: Boolean, val page: Int)

    /** Mot de passe accepté, en attente de la session (code de double authentification), ou mot de passe temporaire
     *  accepté (password null) en attente du nouveau. */
    private class Waiting(val user: String, val password: String?, val fromVault: Boolean, val until: Long)

    /** Ce que la page dit d'elle-même (attributs data-app-* posés par le portail pour l'application). */
    private class PageState(val path: String, val kind: String, val user: String, val failure: String)

    @Volatile private var sent: Sent? = null
    private var waiting: Waiting? = null
    /** Numéro de la page principale affichée (un par chargement) et son adresse : le pont les lit depuis son fil. */
    @Volatile private var page = 0
    @Volatile private var url: String? = null
    /** Déconnexion demandée : pas de biométrie d'emblée sur la page de connexion qui suit (on veut peut-être changer de
     *  compte), seulement par le bouton. */
    private var signedOut = false
    /** Biométrie fermée par la personne : pas de nouvelle demande d'emblée avant ce moment. */
    private var quietUntil = 0L
    private var autoPage = -1
    private var prompting: CancellationSignal? = null
    private var unlockOnResume = false
    private var offerOnResume: (() -> Unit)? = null
    /** Fenêtre « Enregistrer le mot de passe ? » ouverte (ou en attente du retour au premier plan). */
    private var offering = false

    /** Connexion ou proposition en cours : pas le moment de demander autre chose à la personne. */
    fun busy() = sent != null || waiting != null || prompting != null || offering

    /** Ce que la dernière page de loco a dit d'elle-même : genre (login, mfa, setup, portal) et compte. */
    @Volatile var kind = ""
        private set

    // --- Suivi des pages (fil principal) ---------------------------------------------------------------------------------
    fun pageStarted(address: String) {
        page++
        url = address
        unlockOnResume = false
    }

    fun historyUpdated(address: String) {
        url = address
    }

    /** Page qui n'a pas pu s'afficher : le formulaire envoyé n'a pas de réponse à attendre. */
    fun pageFailed() {
        sent = null
        waiting = null
    }

    fun pageFinished(view: WebView, address: String) {
        if (!activity.config.isLoco(address)) return
        val s = sent
        if (s != null) {
            if (page == s.page) return                      // la page qui a envoyé le formulaire finit de charger
            if (page > s.page + 1) sent = null              // sa réponse est déjà passée : trop tard pour la reconnaître
        }
        val number = page
        view.evaluateJavascript(PAGE_STATE) { raw ->
            if (number != page) return@evaluateJavascript
            val state = parse(raw)
            kind = state?.kind ?: ""
            if (sent != null || waiting != null) settle(state)
            activity.pageKnown(kind)
        }
    }

    fun resumed() {
        offerOnResume?.let { offerOnResume = null; it() }
        if (unlockOnResume) {
            unlockOnResume = false
            startUnlock(auto = true)
        }
    }

    // --- Pont LocoAdmin (fil du pont) -------------------------------------------------------------------------------------
    /** {user, kind} du mot de passe enregistré pour ce serveur, sur sa page de connexion ; vide sinon. */
    fun unlockState(): String {
        if (Build.VERSION.SDK_INT < 28 || !onLoginPage() || sent != null) return ""
        val entry = vault.usable(Config.origin(url ?: return "")) ?: return ""
        return JSONObject().put("user", entry.user).put("kind", entry.kind.key).toString()
    }

    fun unlock(auto: Boolean) = activity.runOnUiThread { startUnlock(auto) }

    fun signIn(user: String?, password: String?) {
        if (!onLoginPage() || user.isNullOrBlank() || password.isNullOrEmpty()) return
        val current = sent
        if (current != null && current.fromVault && current.page == page) return     // l'envoi de l'application elle-même
        sent = Sent(What.LOGIN, normalized(user), password, false, page)
    }

    fun passwordChanged(user: String?, password: String?) {
        val address = url ?: return
        if (!activity.config.isLoco(address) || Uri.parse(address).path != "/account") return
        if (user.isNullOrBlank() || password.isNullOrEmpty()) return
        sent = Sent(What.CHANGE, normalized(user), password, false, page)
    }

    fun signedOut() {
        val address = url ?: return
        if (!activity.config.isLoco(address)) return
        activity.runOnUiThread {
            signedOut = true
            waiting = null
        }
    }

    /** État de l'enregistrement pour Mon compte : saved {user, kind} ou null, capable, declined, reason. */
    fun vaultState(): String {
        val address = url ?: return ""
        if (!activity.config.isLoco(address)) return ""
        val entry = vault.usable(Config.origin(address))
        return JSONObject()
            .put("saved", entry?.let { JSONObject().put("user", it.user).put("kind", it.kind.key) } ?: JSONObject.NULL)
            .put("capable", vault.capability()?.key ?: "")
            .put("declined", vault.declined)
            .put("reason", vault.unavailableReason() ?: "")
            .toString()
    }

    // --- Commandes de Mon compte (liens locoadmin://, fil principal) ------------------------------------------------------
    fun forget() {
        vault.forget()
        activity.notice(activity.getString(R.string.vault_forgotten))
        vaultChanged()
    }

    fun offerAgain() {
        vault.declined = false
        activity.notice(activity.getString(R.string.vault_offer_again))
        vaultChanged()
    }

    /** Le serveur configuré change : le mot de passe d'un autre serveur est oublié. */
    fun serversChanged() = vault.keepOnly(origins())

    /** Activer la connexion biométrique : le prochain mot de passe accepté sera enregistré, après confirmation par la
     *  biométrie, sans autre question. Le mot de passe ne se lit qu'à la connexion : session ouverte, on se reconnecte. */
    fun enable() {
        vault.declined = false
        vault.enroll = true
        when (kind) {
            "portal", "setup" -> activity.relogin()
            else -> activity.notice(activity.getString(R.string.enable_type_password))
        }
    }

    /** Présentation de la connexion biométrique, une seule fois, sur la page de connexion ou une page du portail,
     *  quand l'appareil la permet et que rien n'est enregistré. Vrai si elle s'affiche. */
    fun introduce(kind: String): Boolean {
        if (Build.VERSION.SDK_INT < 28 || busy() || !activity.resumedNow || (kind != "portal" && kind != "login")) return false
        if (vault.introduced || vault.declined || vault.enroll || vault.entry() != null) return false
        val capability = vault.capability() ?: return false
        vault.introduced = true
        offering = true
        activity.ui.choose(activity, activity.getString(R.string.intro_title),
            activity.getString(if (capability == Vault.Kind.DEVICE) R.string.intro_text_device else R.string.intro_text),
            activity.getString(R.string.intro_enable), activity.getString(R.string.offer_later), activity.getString(R.string.intro_settings),
            onPrimary = { enable() }, onTertiary = { activity.showSettings() }, onClosed = { offering = false })
        return true
    }

    // --- Connexion par biométrie ------------------------------------------------------------------------------------------
    private fun startUnlock(auto: Boolean) {
        trace("biométrie demandée (d'emblée $auto) page $page, déconnecté $signedOut")
        if (Build.VERSION.SDK_INT < 28 || !onLoginPage() || prompting != null) return
        val address = url ?: return
        val entry = vault.usable(Config.origin(address)) ?: return
        if (auto) {
            if (signedOut || SystemClock.elapsedRealtime() < quietUntil || autoPage == page) return
            if (!activity.resumedNow) {
                unlockOnResume = true
                return
            }
            autoPage = page
        }
        val cipher = try {
            vault.open() ?: return
        } catch (_: Vault.Invalidated) {
            invalidated()
            return
        } catch (e: Exception) {
            failed(e)
            return
        }
        val startedOn = page
        prompting = Prompt.show(activity, entry.kind, cipher, activity.getString(R.string.unlock_title), entry.user,
            Uri.parse(address).host ?: "", activity.getString(R.string.unlock_password), object : Prompt.Result {
                override fun ok(cipher: Cipher) {
                    prompting = null
                    val password = try {
                        vault.reveal(cipher, entry.user)
                    } catch (_: Vault.Invalidated) {
                        invalidated()
                        return
                    } catch (e: Exception) {
                        failed(e)
                        return
                    }
                    if (page != startedOn || !onLoginPage()) {
                        activity.notice(activity.getString(R.string.unlock_page_changed))
                        return
                    }
                    submit(entry.user, password)
                }

                override fun cancelled(message: CharSequence) {
                    prompting = null
                    if (message.isEmpty()) quietUntil = SystemClock.elapsedRealtime() + QUIET_MS
                    else activity.notice(activity.getString(R.string.vault_error, message))
                }
            })
    }

    /** Remplit le formulaire de connexion du serveur et l'envoie — seulement si la page est toujours, à cet instant,
     *  la page de connexion de ce serveur (vérifié dans la page, où l'adresse ne peut pas être falsifiée). */
    private fun submit(user: String, password: String) {
        val w = activity.web ?: return
        val origin = scriptOrigin(url ?: return) ?: return
        sent = Sent(What.LOGIN, user, password, true, page)
        val script = "(function(o,u,p){if(location.origin!==o||location.pathname!=='/login')return 'page';" +
            "var f=document.querySelector('form.auth-form'),a=f&&f.querySelector('[name=username]')," +
            "b=f&&f.querySelector('[name=password]');if(!a||!b)return 'form';a.value=u;b.value=p;" +
            "if(f.requestSubmit)f.requestSubmit();else f.submit();return 'ok';})(" +
            JSONObject.quote(origin) + "," + JSONObject.quote(user) + "," + JSONObject.quote(password) + ")"
        w.evaluateJavascript(script) { result ->
            if (result != "\"ok\"") {
                sent = null
                activity.notice(activity.getString(R.string.unlock_page_changed))
            }
        }
    }

    // --- Ce que la page suivante a montré ---------------------------------------------------------------------------------
    private fun settle(state: PageState?) {
        val s = sent
        trace("page $page : ${state?.kind ?: "?"}${state?.failure?.let { " $it" } ?: ""} (envoi ${s?.what ?: "-"}${if (s?.fromVault == true) " enregistré" else ""}, attente ${waiting != null})")
        if (s != null) {
            sent = null
            if (s.what == What.LOGIN) settleLogin(s, state) else settleChange(s, state)
            return
        }
        val w = waiting ?: return
        if (state == null || SystemClock.elapsedRealtime() > w.until) {
            waiting = null
            return
        }
        when (state.kind) {
            "portal" -> {
                waiting = null
                signedOut = false
                if (w.password != null && !w.fromVault) offer(state.user.ifEmpty { w.user }, w.password, changed = false)
            }
            "mfa", "setup" -> {}                              // toujours en cours
            else -> waiting = null
        }
    }

    private fun settleLogin(s: Sent, state: PageState?) {
        val now = SystemClock.elapsedRealtime()
        when (state?.kind) {
            "login" -> if (s.fromVault && state.failure == "refused") {
                vault.forget()
                activity.notice(activity.getString(R.string.vault_refused))
            }
            "mfa" -> waiting = Waiting(s.user, s.password, s.fromVault, now + MFA_MS)
            // Mot de passe temporaire : c'est le nouveau, choisi à la page suivante, qui sera proposé.
            "setup" -> waiting = Waiting(s.user, null, false, now + SETUP_MS)
            "portal" -> {
                signedOut = false
                if (!s.fromVault) offer(state.user.ifEmpty { s.user }, s.password, changed = false)
            }
        }
    }

    private fun settleChange(s: Sent, state: PageState?) {
        // Réussite : la session continue ailleurs que sur Mon compte (le serveur y renvoie un refus).
        if (state == null || state.kind != "portal" || state.path == "/account") return
        waiting = null
        offer(state.user.ifEmpty { s.user }, s.password, changed = true)
    }

    // --- Proposer d'enregistrer -------------------------------------------------------------------------------------------
    private fun offer(user: String, password: String, changed: Boolean) {
        if (Build.VERSION.SDK_INT < 28) return
        val kind = vault.capability() ?: return
        trace("proposition : ${kind.key}, changé $changed, refusée ${vault.declined}, activation ${vault.enroll}")
        if (vault.enroll) {                                     // « Activer » : enregistré sans redemander
            vault.enroll = false
            if (activity.resumedNow) save(user, password, kind) else offerOnResume = { save(user, password, kind) }
            return
        }
        val entry = vault.usable(Config.origin(url ?: return))
        val same = entry != null && entry.user == user
        if (same && !changed) return                           // déjà enregistré pour ce compte
        if (!same && vault.declined) return
        val ask = { ask(user, password, kind, update = same, replacing = entry?.user?.takeIf { it != user }) }
        offering = true
        if (activity.resumedNow) ask() else offerOnResume = ask
    }

    private fun ask(user: String, password: String, kind: Vault.Kind, update: Boolean, replacing: String?) {
        val s = { id: Int, arg: String -> activity.getString(id, arg) }
        val text = when {
            update -> s(R.string.offer_update_text, user)
            kind == Vault.Kind.DEVICE -> s(R.string.offer_text_device, user)
            else -> s(R.string.offer_text, user)
        } + (replacing?.let { "\n\n" + s(R.string.offer_replace, it) } ?: "")
        activity.ui.choose(activity,
            activity.getString(if (update) R.string.offer_update_title else R.string.offer_title), text,
            activity.getString(if (update) R.string.offer_update else R.string.offer_save), activity.getString(R.string.offer_later),
            if (update) null else activity.getString(R.string.offer_never),
            onPrimary = { save(user, password, kind) },
            onTertiary = {
                vault.declined = true
                activity.notice(activity.getString(R.string.offer_never_done))
            },
            onClosed = { offering = false })
    }

    private fun save(user: String, password: String, kind: Vault.Kind) {
        if (Build.VERSION.SDK_INT < 28 || prompting != null) return
        val sealing = try {
            vault.seal(kind)
        } catch (e: Exception) {
            failed(e)
            return
        }
        val device = kind == Vault.Kind.DEVICE
        prompting = Prompt.show(activity, kind, sealing.cipher, activity.getString(R.string.save_title), user,
            activity.getString(if (device) R.string.save_description_device else R.string.save_description),
            activity.getString(R.string.cancel), object : Prompt.Result {
                override fun ok(cipher: Cipher) {
                    prompting = null
                    try {
                        vault.store(sealing, user, password, origins())
                        activity.notice(activity.getString(if (device) R.string.vault_saved_device else R.string.vault_saved))
                        vaultChanged()
                    } catch (e: Exception) {
                        vault.abandon(sealing)
                        failed(e)
                    }
                }

                override fun cancelled(message: CharSequence) {
                    prompting = null
                    vault.abandon(sealing)
                    if (message.isNotEmpty()) activity.notice(activity.getString(R.string.vault_error, message))
                }
            })
    }

    // --- Outils -----------------------------------------------------------------------------------------------------------
    /** Traces de l'application de débogage seulement ; jamais de compte ni de mot de passe. */
    private fun trace(message: String) {
        if (BuildConfig.DEBUG) android.util.Log.d("loco-admin", message)
    }

    private fun onLoginPage(): Boolean {
        val address = url ?: return false
        return activity.config.isLoco(address) && Uri.parse(address).path == "/login"
    }

    /** Toutes les adresses du serveur (nom du portail, IP) : le mot de passe vaut pour chacune. */
    private fun origins(): Set<String> = activity.config.servers.mapNotNull { Config.origin(it) }.toSet()

    private fun invalidated() {
        activity.notice(activity.getString(R.string.vault_invalidated))
        activity.web?.evaluateJavascript("document.querySelectorAll('[data-app-shown]').forEach(function(e){e.hidden=true})", null)
        vaultChanged()
    }

    private fun failed(e: Exception) =
        activity.notice(activity.getString(R.string.vault_error, e.message ?: e.javaClass.simpleName))

    /** Mon compte, s'il est affiché, relit l'état de l'enregistrement. */
    private fun vaultChanged() {
        activity.web?.evaluateJavascript("window.dispatchEvent(new Event('locoadmin:vault'))", null)
    }

    private fun parse(raw: String?): PageState? {
        return try {
            val text = JSONTokener(raw ?: "null").nextValue() as? String ?: return null
            val o = JSONObject(text)
            PageState(o.optString("p"), o.optString("k"), o.optString("u"), o.optString("f"))
        } catch (_: Exception) {
            null
        }
    }

    companion object {
        private const val PAGE_STATE = "(function(){var d=document.documentElement.dataset;return JSON.stringify(" +
            "{p:location.pathname,k:d.appPage||'',u:d.appUser||'',f:d.appLogin||''})})()"
        private const val QUIET_MS = 5 * 60_000L
        private const val MFA_MS = 6 * 60_000L
        private const val SETUP_MS = 30 * 60_000L

        /** Le serveur ramène l'identifiant en minuscules, sans espaces autour : on garde le même. */
        private fun normalized(user: String) = user.trim().lowercase().take(64)

        /** Origine telle que location.origin l'écrit dans la page (port omis s'il est celui par défaut). */
        private fun scriptOrigin(address: String): String? = try {
            val u = java.net.URL(address)
            u.protocol + "://" + u.host + (if (u.port != -1 && u.port != u.defaultPort) ":" + u.port else "")
        } catch (_: Exception) {
            null
        }
    }
}
