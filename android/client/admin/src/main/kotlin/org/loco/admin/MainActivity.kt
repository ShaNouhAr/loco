package org.loco.admin

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.graphics.Bitmap
import android.graphics.Color
import android.net.Uri
import android.net.http.SslError
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.view.WindowInsetsController
import android.view.inputmethod.EditorInfo
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.RenderProcessGoneDetail
import android.webkit.SslErrorHandler
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import kotlin.concurrent.thread

/** Le portail loco dans une application : la page web du serveur, plein écran, avec ce qu'un simple navigateur ne
 *  sait pas faire ici — reconnaître l'autorité de ce serveur sans l'installer sur l'appareil, essayer le nom du portail
 *  puis son IP, enregistrer les téléchargements, choisir des fichiers à envoyer, et se mettre à jour avec loco. */
class MainActivity : Activity() {
    lateinit var config: Config
        private set
    lateinit var ui: Ui
        private set
    private lateinit var downloads: Downloads
    private lateinit var vault: Vault
    private lateinit var signIn: SignIn
    /** Écran des paramètres, s'il est ouvert (redessiné au retour d'Android : autorisation, réglages). */
    private var settings: AppSettings? = null
    private lateinit var root: FrameLayout
    private lateinit var bar: View
    var web: WebView? = null
        private set
    /** L'activité est au premier plan : Android n'ouvre sa fenêtre biométrique qu'à ce moment-là. */
    var resumedNow = false
        private set
    private var overlay: View? = null
    private var banner: View? = null
    private var fileCallback: ValueCallback<Array<Uri>>? = null
    private val main = Handler(Looper.getMainLooper())

    /** Adresses du serveur essayées pour la page demandée (repli du nom du portail vers l'IP). */
    private val tried = HashSet<Int>()
    /** Page principale demandée en dernier, et son numéro : un échec n'est traité qu'une fois par page. */
    @Volatile private var pending: String? = null
    private var generation = 0
    private var handled = -1
    /** La page affichée vient du serveur loco : seule elle peut confier un fichier à enregistrer (pont LocoAdmin). */
    @Volatile private var onLoco = false
    private var updateAfterPermission = false
    private var lastProgress = 0L

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        WebView.setWebContentsDebuggingEnabled(BuildConfig.DEBUG)
        config = Config(this)
        ui = Ui(this)
        downloads = Downloads(this)
        vault = Vault(this)
        signIn = SignIn(this, vault)
        // APK préconfiguré par un serveur loco : ses adresses et son autorité remplacent les précédentes (une seule fois).
        Stamps.read(this)?.let {
            if (it.digest != config.stamp) {
                config.save(it.servers, it.caPem, it.digest)
                signIn.serversChanged()
            }
        }
        root = FrameLayout(this).apply { setBackgroundColor(ui.canvas) }
        bar = View(this).apply {
            setBackgroundColor(ui.text)
            pivotX = 0f
            scaleX = 0f
            visibility = View.GONE
        }
        root.addView(bar, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(3), Gravity.TOP))
        setContentView(root)
        if (config.configured) openPortal("/") else showSetup(first = true)
        UpdateCheck.schedule(this)
        UpdateCheck.clearIfInstalled(this)
        handle(intent)
    }

    /** Notification de mise à jour, raccourci « Paramètres » ou réglages d'Android alors que l'application est ouverte. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        handle(intent)
    }

    private fun handle(intent: Intent?) {
        if (!config.configured) return
        when (intent?.action) {
            UpdateCheck.ACTION_UPDATE -> startUpdate()
            ACTION_SETTINGS, Intent.ACTION_APPLICATION_PREFERENCES -> showSettings()
        }
    }

    override fun onResume() {
        super.onResume()
        resumedNow = true
        inFront = true
        web?.onResume()
        signIn.resumed()
        settings?.refresh()
        if (updateAfterPermission) {
            updateAfterPermission = false
            if (packageManager.canRequestPackageInstalls()) startUpdate() else notice(getString(R.string.update_not_allowed))
        }
    }

    override fun onPause() {
        resumedNow = false
        inFront = false
        web?.onPause()
        CookieManager.getInstance().flush()
        super.onPause()
    }

    override fun onDestroy() {
        web?.destroy()
        web = null
        super.onDestroy()
    }

    override fun onConfigurationChanged(newConfig: Configuration) {
        super.onConfigurationChanged(newConfig)
        web?.let { tint(it) }
    }

    @Deprecated("Retour d'Android : page précédente du portail, sinon sortie.")
    override fun onBackPressed() {
        val w = web
        when {
            overlay != null && overlay?.tag == SETUP && config.configured && w != null -> openPortal(currentPath())
            overlay != null && overlay?.tag == SETTINGS -> closeSettings()
            overlay == null && w != null && w.canGoBack() -> w.goBack()
            else -> @Suppress("DEPRECATION") super.onBackPressed()
        }
    }

    // --- Le portail -----------------------------------------------------------
    private fun openPortal(path: String) {
        hideOverlay()
        tried.clear()
        if (web == null) attachWeb()
        load(config.current, path)
    }

    private fun load(index: Int, path: String) {
        val servers = config.servers
        if (index !in servers.indices) {
            showSetup(first = true)
            return
        }
        config.current = index
        tried += index
        val url = servers[index] + path
        expect(url)
        web?.loadUrl(url)
    }

    private fun expect(url: String) {
        pending = url
        generation++
    }

    /** Chemin de la page affichée (pour la rouvrir), « / » hors du portail. */
    private fun currentPath(): String = web?.url?.takeIf { config.isLoco(it) }?.let { pathOf(it) } ?: "/"

    private fun pathOf(url: String): String {
        val uri = Uri.parse(url)
        return (uri.encodedPath?.ifEmpty { "/" } ?: "/") + (uri.encodedQuery?.let { "?$it" } ?: "")
    }

    @SuppressLint("SetJavaScriptEnabled", "JavascriptInterface")
    private fun attachWeb() {
        val w = WebView(this)
        w.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            setSupportMultipleWindows(false)
            javaScriptCanOpenWindowsAutomatically = false
            builtInZoomControls = true
            displayZoomControls = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            // Le portail reconnaît l'application (version comprise) : il y propose ses réglages et sa mise à jour.
            userAgentString = "$userAgentString $AGENT_TOKEN/${BuildConfig.VERSION_NAME}"
        }
        CookieManager.getInstance().setAcceptCookie(true)
        w.webViewClient = Client()
        w.webChromeClient = Chrome()
        w.setDownloadListener { url, userAgent, disposition, mime, _ -> download(url, userAgent, disposition, mime) }
        w.addJavascriptInterface(Bridge(), "LocoAdmin")
        w.setBackgroundColor(ui.canvas)
        root.addView(w, 0, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        web = w
    }

    private inner class Client : WebViewClient() {
        override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
            val uri = request.url
            val url = uri.toString()
            return when (uri.scheme?.lowercase()) {
                SCHEME -> { if (config.isLoco(view.url ?: "")) command(uri.host ?: ""); true }
                "https" -> when {
                    !request.isForMainFrame -> false
                    config.isLoco(url) -> { expect(url); false }
                    // Autre site : un lien touché dans loco s'ouvre dans le navigateur ; une redirection (connexion par un
                    // fournisseur d'identité) et la navigation dans ses pages restent dans l'application.
                    onLoco && request.hasGesture() && !request.isRedirect -> { external(uri); true }
                    else -> { expect(url); false }
                }
                "http", "mailto", "tel" -> { if (request.hasGesture()) external(uri); true }
                else -> true
            }
        }

        override fun onPageStarted(view: WebView, url: String, favicon: Bitmap?) {
            onLoco = config.isLoco(url)
            signIn.pageStarted(url)
            progress(10)
        }

        override fun doUpdateVisitedHistory(view: WebView, url: String, isReload: Boolean) {
            onLoco = config.isLoco(url)
            signIn.historyUpdated(url)
        }

        override fun onPageFinished(view: WebView, url: String) {
            progress(100)
            CookieManager.getInstance().flush()
            if (handled == generation) return               // page en échec : l'écran d'erreur est affiché
            val index = config.indexOf(url)
            if (index < 0) return
            tried.clear()
            tried += index
            config.current = index
            tint(view)
            signIn.pageFinished(view, url)
            // La page sait maintenant que l'application la connaît : elle peut l'interroger (voir app.js du portail).
            view.evaluateJavascript("window.dispatchEvent(new Event('locoadmin:ready'))", null)
        }

        override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
            if (request.isForMainFrame) failed(request.url.toString(), reason(error.errorCode))
        }

        override fun onReceivedSslError(view: WebView, handler: SslErrorHandler, error: SslError) {
            if (Trust.acceptable(error, config.caPem)) {
                handler.proceed()
                return
            }
            handler.cancel()
            val page = pending ?: return
            if (Config.origin(page) == Config.origin(error.url)) failed(page, getString(R.string.error_certificate))
        }

        override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
            // Moteur de la page arrêté par Android (mémoire) : on repart d'une page neuve, au même endroit.
            val url = view.url ?: pending
            root.removeView(view)
            view.destroy()
            web = null
            attachWeb()
            url?.let { expect(it); web?.loadUrl(it) }
            return true
        }
    }

    /** Échec de la page demandée : l'adresse suivante du serveur (nom du portail, puis IP), sinon l'écran d'erreur. */
    private fun failed(url: String, reason: String) {
        if (Config.origin(url) != Config.origin(pending ?: url) || handled == generation) return
        handled = generation
        signIn.pageFailed()
        progress(100)
        if (config.isLoco(url)) {
            val next = config.servers.indices.firstOrNull { it !in tried }
            if (next != null) {
                load(next, pathOf(url))
                return
            }
        }
        showError(reason, Uri.parse(url).host ?: url, if (config.isLoco(url)) pathOf(url) else "/")
    }

    private fun reason(code: Int): String = getString(when (code) {
        WebViewClient.ERROR_HOST_LOOKUP -> R.string.error_dns
        WebViewClient.ERROR_CONNECT, WebViewClient.ERROR_TIMEOUT, WebViewClient.ERROR_IO -> R.string.error_connect
        WebViewClient.ERROR_FAILED_SSL_HANDSHAKE -> R.string.error_certificate
        else -> R.string.error_other
    })

    private inner class Chrome : WebChromeClient() {
        override fun onProgressChanged(view: WebView, newProgress: Int) = progress(newProgress)

        override fun onShowFileChooser(view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
            fileCallback?.onReceiveValue(null)
            fileCallback = callback
            val pick = params.createIntent().apply {
                if (params.mode == FileChooserParams.MODE_OPEN_MULTIPLE) putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
            }
            return try {
                startActivityForResult(pick, PICK_FILES)
                true
            } catch (_: ActivityNotFoundException) {
                fileCallback = null
                false
            }
        }
    }

    @Deprecated("Choix de fichiers du portail (téléversements).")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode != PICK_FILES) {
            @Suppress("DEPRECATION") super.onActivityResult(requestCode, resultCode, data)
            return
        }
        val callback = fileCallback ?: return
        fileCallback = null
        val clip = data?.clipData
        val uris = when {
            resultCode != RESULT_OK || data == null -> null
            clip != null && clip.itemCount > 0 -> Array(clip.itemCount) { clip.getItemAt(it).uri }
            data.data != null -> arrayOf(data.data!!)
            else -> null
        }
        callback.onReceiveValue(uris)
    }

    override fun onRequestPermissionsResult(requestCode: Int, permissions: Array<out String>, grantResults: IntArray) {
        if (requestCode == NOTIFY_PERMISSION) settings?.refresh()
        if (requestCode == STORAGE_PERMISSION && grantResults.isNotEmpty()) {
            notice(getString(if (grantResults[0] == 0) R.string.download_permission_granted else R.string.download_permission_refused))
        }
    }

    private fun progress(p: Int) {
        if (p >= 100) {
            bar.visibility = View.GONE
            bar.scaleX = 0f
        } else {
            bar.visibility = View.VISIBLE
            bar.animate().scaleX(p / 100f).setDuration(160).start()
        }
    }

    /** Barres d'Android aux couleurs de la page (fond du thème choisi dans le portail : clair, sombre…). */
    private fun tint(view: WebView) {
        view.evaluateJavascript("getComputedStyle(document.body).backgroundColor") { value ->
            val m = Regex("""rgba?\((\d+),\s*(\d+),\s*(\d+)""").find(value ?: "") ?: return@evaluateJavascript
            val (r, g, b) = m.destructured
            val color = Color.rgb(r.toInt(), g.toInt(), b.toInt())
            window.statusBarColor = color
            window.navigationBarColor = color
            val light = (0.299 * r.toInt() + 0.587 * g.toInt() + 0.114 * b.toInt()) > 150
            if (Build.VERSION.SDK_INT >= 30) {
                val bars = WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS or WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS
                window.insetsController?.setSystemBarsAppearance(if (light) bars else 0, bars)
            } else {
                @Suppress("DEPRECATION")
                window.decorView.systemUiVisibility = if (light)
                    View.SYSTEM_UI_FLAG_LIGHT_STATUS_BAR or View.SYSTEM_UI_FLAG_LIGHT_NAVIGATION_BAR else 0
            }
        }
    }

    private fun external(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE))
        } catch (_: ActivityNotFoundException) {
            notice(getString(R.string.no_app))
        }
    }

    /** Liens « locoadmin:// » du portail (Mon compte › Application Android, dans l'application seulement). */
    private fun command(name: String) {
        when (name) {
            "servers" -> showSetup(first = false)
            "update" -> checkUpdate()
            "install" -> startUpdate()                        // note du portail : la mise à jour d'un coup
            "settings" -> showSettings()
            "forget" -> signIn.forget()
            "offer" -> signIn.offerAgain()
        }
    }

    /** Page de loco chargée et reconnue (genre lu dans la page) : la présentation de la connexion biométrique, une
     *  fois ; sinon, sur une page du portail, l'autorisation des notifications, une fois. Jamais pendant autre chose. */
    fun pageKnown(kind: String) {
        if (overlay != null || signIn.introduce(kind) || kind != "portal" || signIn.busy()) return
        if (Build.VERSION.SDK_INT < 33 || notificationsAllowed() || !UpdateCheck.wanted(this)) return
        val prefs = getSharedPreferences("loco-admin-update", MODE_PRIVATE)
        if (prefs.getBoolean("asked", false)) return
        prefs.edit().putBoolean("asked", true).apply()
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFY_PERMISSION)
    }

    /** Android permet d'afficher les notifications de l'application (autorisation, et pas coupées dans ses réglages). */
    fun notificationsAllowed(): Boolean =
        AppSettings.permissionGranted(this) && getSystemService(android.app.NotificationManager::class.java)?.areNotificationsEnabled() != false

    /** Demande l'autorisation des notifications ; refusée pour de bon, ouvre les réglages d'Android de l'application. */
    fun allowNotifications() {
        val prefs = getSharedPreferences("loco-admin-update", MODE_PRIVATE)
        val asked = prefs.getBoolean("asked", false)
        if (Build.VERSION.SDK_INT >= 33 && !AppSettings.permissionGranted(this) &&
            (!asked || shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS))) {
            prefs.edit().putBoolean("asked", true).apply()
            requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), NOTIFY_PERMISSION)
        } else {
            AppSettings.notificationSettings(this)
        }
    }

    // --- Paramètres de l'application ---------------------------------------------------------------------------
    fun showSettings() {
        if (!config.configured) return
        val screen = AppSettings(this, vault, signIn)
        showOverlay(screen.view, SETTINGS)
        settings = screen
    }

    fun closeSettings() {
        if (overlay?.tag != SETTINGS) return
        hideOverlay()
        web?.let { tint(it) }
    }

    fun showServers() = showSetup(first = false)

    /** Déconnexion par le formulaire du portail (comme dans le menu du compte), pour se reconnecter avec le mot de passe
     *  qu'on enregistre alors ; sans ce formulaire sur la page, la page de connexion. */
    fun relogin() {
        closeSettings()
        notice(getString(R.string.enable_relogin))
        web?.evaluateJavascript("(function(){var f=document.querySelector('form[action=\"/logout\"]');if(!f)return 'none';" +
            "if(f.requestSubmit)f.requestSubmit();else f.submit();return 'ok'})()") { result ->
            if (result != "\"ok\"") openPortal("/login")
        }
    }

    // --- Téléchargements --------------------------------------------------------
    /** Un fichier assemblé par la page (blob:) passe par le pont : la politique de sécurité du portail (connect-src
     *  'self') interdit de le relire ensuite, et le gestionnaire de fichiers l'envoie directement (voir files.js). */
    private fun download(url: String, userAgent: String, disposition: String?, mime: String?) {
        when {
            url.startsWith("data:") -> downloads.saveData(url, mime)
            url.startsWith("https://") -> downloads.fetch(url, userAgent, disposition, mime)
            else -> notice(getString(R.string.download_unsupported))
        }
    }

    /** Pont de la page vers l'application : un fichier assemblé par la page (gestionnaire de fichiers d'un poste,
     *  archive ZIP d'un partage) arrive par morceaux, puis rejoint Téléchargements. Refusé hors des pages de loco. */
    private inner class Bridge {
        @JavascriptInterface
        fun begin(name: String?, type: String?, size: Double): Int = if (!onLoco) -1 else downloads.begin(name ?: "", type ?: "", size.toLong())

        @JavascriptInterface
        fun chunk(id: Int, data: String?): Boolean = data != null && downloads.chunk(id, data)

        @JavascriptInterface
        fun end(id: Int, ok: Boolean) = downloads.end(id, ok)

        @JavascriptInterface
        fun version(): String = BuildConfig.VERSION_NAME

        // Connexion biométrique (voir SignIn) : jamais le mot de passe enregistré vers la page, seulement le compte.
        @JavascriptInterface
        fun unlockState(): String = if (onLoco) this@MainActivity.signIn.unlockState() else ""

        @JavascriptInterface
        fun unlock(auto: Boolean) { if (onLoco) this@MainActivity.signIn.unlock(auto) }

        @JavascriptInterface
        fun signIn(user: String?, password: String?) { if (onLoco) this@MainActivity.signIn.signIn(user, password) }

        @JavascriptInterface
        fun passwordChanged(user: String?, password: String?) { if (onLoco) this@MainActivity.signIn.passwordChanged(user, password) }

        @JavascriptInterface
        fun signedOut() { if (onLoco) this@MainActivity.signIn.signedOut() }

        @JavascriptInterface
        fun vaultState(): String = if (onLoco) this@MainActivity.signIn.vaultState() else ""
    }

    fun progress(name: String, done: Long, total: Long) {
        val now = SystemClock.uptimeMillis()
        if (done > 0 && now - lastProgress < 250) return
        lastProgress = now
        val text = if (total > 0) getString(R.string.download_progress_pct, name, (done * 100 / total).toInt())
            else getString(R.string.download_progress, name)
        runOnUiThread { showBanner(text, null, null, autoHide = false) }
    }

    fun saved(file: Downloads.Saved) = runOnUiThread {
        val uri = file.uri
        showBanner(getString(R.string.download_saved, file.name), if (uri != null) getString(R.string.open) else null, {
            try {
                startActivity(Intent(Intent.ACTION_VIEW).setDataAndType(uri, file.mime)
                    .addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK))
            } catch (_: ActivityNotFoundException) {
                notice(getString(R.string.no_app))
            }
        })
    }

    fun failedDownload(message: String) = runOnUiThread { showBanner(message, null, null) }

    fun notice(message: String) = runOnUiThread { showBanner(message, null, null) }

    // --- Mise à jour ------------------------------------------------------------
    /** « Rechercher une mise à jour » (Mon compte). D'elle-même, l'application ne cherche plus en premier plan : le
     *  portail affiche sa note en haut des pages, et la notification vient de UpdateCheck, application fermée. */
    private fun checkUpdate() {
        val server = config.server()
        val pem = config.caPem
        thread(name = "loco-update-check") {
            val latest = Updater.latest(server, pem)
            runOnUiThread {
                when {
                    latest != null && Updater.newer(latest, BuildConfig.VERSION_NAME) ->
                        showBanner(getString(R.string.update_available, latest), getString(R.string.update_install), { startUpdate() }, autoHide = false)
                    latest != null -> notice(getString(R.string.update_none, BuildConfig.VERSION_NAME))
                    else -> notice(getString(R.string.update_failed_download))
                }
            }
        }
    }

    fun startUpdate() {
        if (!packageManager.canRequestPackageInstalls()) {
            // Android demande d'autoriser l'application à installer : on y envoie la personne, puis on reprend.
            updateAfterPermission = true
            notice(getString(R.string.update_allow))
            try {
                startActivity(Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:$packageName")))
            } catch (_: ActivityNotFoundException) {
                updateAfterPermission = false
            }
            return
        }
        UpdateCheck.clear(this)
        showBanner(getString(R.string.update_downloading), null, null, autoHide = false)
        val server = config.server()
        val pem = config.caPem
        thread(name = "loco-update") {
            val error = Updater.install(this, server, pem)
            runOnUiThread { if (error != null) notice(error) else hideBanner() }
        }
    }

    // --- Bandeau (bas de l'écran) ------------------------------------------------
    private val hideLater = Runnable { hideBanner() }

    private fun showBanner(text: String, action: String?, onAction: (() -> Unit)?, autoHide: Boolean = true) {
        hideBanner()
        val box = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            background = ui.rounded(ui.text, 12, null)
            elevation = ui.dp(6).toFloat()
            setPadding(ui.dp(16), ui.dp(8), ui.dp(8), ui.dp(8))
            minimumHeight = ui.dp(52)
        }
        box.addView(ui.text(text, 14f, 400, ui.bg).apply { maxLines = 3 },
            LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        if (action != null && onAction != null) {
            box.addView(bannerButton(action, bold = true) { hideBanner(); onAction() })
        }
        box.addView(bannerButton("✕", bold = false) { hideBanner() }.apply { contentDescription = getString(R.string.close) })
        val lp = FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT, Gravity.BOTTOM).apply {
            setMargins(ui.dp(12), 0, ui.dp(12), ui.dp(12))
        }
        root.addView(box, lp)
        banner = box
        if (autoHide) main.postDelayed(hideLater, 10_000)
    }

    private fun bannerButton(label: String, bold: Boolean, onClick: () -> Unit): TextView =
        ui.text(label, 14f, if (bold) 600 else 400, ui.bg).apply {
            gravity = Gravity.CENTER
            minHeight = ui.dp(40)
            minWidth = ui.dp(40)
            setPadding(ui.dp(12), 0, ui.dp(12), 0)
            isClickable = true
            isFocusable = true
            setOnClickListener { onClick() }
        }

    private fun hideBanner() {
        main.removeCallbacks(hideLater)
        banner?.let { root.removeView(it) }
        banner = null
    }

    // --- Écrans hors du portail : choix du serveur, erreur ---------------------
    private fun showOverlay(view: View, tag: String) {
        hideOverlay()
        view.tag = tag
        root.addView(view, FrameLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT))
        overlay = view
        window.statusBarColor = ui.canvas
        window.navigationBarColor = ui.canvas
    }

    private fun hideOverlay() {
        overlay?.let { root.removeView(it) }
        overlay = null
        settings = null
    }

    private fun screen(build: (LinearLayout) -> Unit): View {
        val column = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_HORIZONTAL
            setPadding(ui.dp(22), ui.dp(56), ui.dp(22), ui.dp(32))
        }
        column.addView(ui.logo(40))
        val panel = ui.panel()
        build(panel)
        val width = minOf(resources.displayMetrics.widthPixels - ui.dp(44), ui.dp(480))
        column.addView(panel, LinearLayout.LayoutParams(width, ViewGroup.LayoutParams.WRAP_CONTENT).apply { topMargin = ui.dp(28) })
        return ScrollView(this).apply {
            isFillViewport = true
            setBackgroundColor(ui.canvas)
            addView(column)
        }
    }

    private fun showError(reason: String, host: String, path: String) {
        showOverlay(screen { panel ->
            panel.addView(ui.text(getString(R.string.error_title), 19f, 600))
            panel.addView(ui.text(reason, 14f, 400, ui.text2), ui.spaced(8))
            panel.addView(ui.code(host), ui.spaced(12))
            panel.addView(ui.button(getString(R.string.retry), Ui.Kind.PRIMARY) { openPortal(path) }, ui.spaced(18))
            panel.addView(ui.button(getString(R.string.change_server)) { showSetup(first = false) }, ui.spaced(8))
        }, ERROR)
    }

    /** Adresse du serveur (APK générique, ou changement demandé) ; l'autorité est confirmée par son empreinte. */
    private fun showSetup(first: Boolean) {
        showOverlay(screen { panel ->
            panel.addView(ui.text(getString(R.string.setup_title), 20f, 600))
            panel.addView(ui.text(getString(R.string.setup_text), 14f, 400, ui.text2), ui.spaced(8))
            panel.addView(ui.label(getString(R.string.setup_label)), ui.spaced(18))
            val address = ui.field(getString(R.string.setup_hint)).apply {
                inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
                imeOptions = EditorInfo.IME_ACTION_GO
                setText(config.server().removePrefix("https://"))
            }
            panel.addView(address)
            val status = ui.text("", 13.5f, 400, ui.err).apply { visibility = View.GONE }
            panel.addView(status, ui.spaced(10))
            lateinit var go: TextView
            go = ui.button(getString(R.string.setup_continue), Ui.Kind.PRIMARY) { connect(address.text.toString(), status, go) }
            address.setOnEditorActionListener { _, id, _ -> if (id == EditorInfo.IME_ACTION_GO) { go.performClick(); true } else false }
            panel.addView(go, ui.spaced(16))
            if (!first && config.configured) panel.addView(ui.button(getString(R.string.cancel)) { openPortal(currentPath()) }, ui.spaced(8))
            val pinned = Trust.fingerprintOfFirst(config.caPem)
            if (!first && pinned.isNotEmpty()) {
                panel.addView(ui.text(getString(R.string.setup_pinned), 13f, 500, ui.text2), ui.spaced(20))
                panel.addView(ui.code(Trust.grouped(pinned)), ui.spaced(6))
            }
            panel.addView(ui.text(getString(R.string.setup_version, BuildConfig.VERSION_NAME), 12.5f, 400, ui.text3), ui.spaced(18))
        }, SETUP)
    }

    private fun connect(input: String, status: TextView, go: TextView) {
        val server = Config.normalize(input)
        if (server == null) {
            say(status, getString(R.string.setup_invalid), error = true)
            return
        }
        go.isEnabled = false
        go.alpha = 0.6f
        say(status, getString(R.string.setup_checking), error = false)
        thread(name = "loco-probe") {
            val result = Probe.check(server)
            runOnUiThread {
                go.isEnabled = true
                go.alpha = 1f
                when (result) {
                    is Probe.Trusted -> {
                        config.save(listOf(server), "")
                        signIn.serversChanged()
                        openPortal("/")
                    }
                    is Probe.Pin -> {
                        status.visibility = View.GONE
                        ui.confirm(this, getString(R.string.trust_title), getString(R.string.trust_text),
                            ui.code(Trust.grouped(result.fingerprint)), getString(R.string.cancel), getString(R.string.trust_action)) {
                            config.save(listOf(server), result.pem)
                            signIn.serversChanged()
                            openPortal("/")
                        }
                    }
                    is Probe.Failed -> say(status, getString(result.message, result.detail).trim(), error = true)
                }
            }
        }
    }

    private fun say(view: TextView, text: String, error: Boolean) {
        view.text = text
        view.setTextColor(if (error) ui.err else ui.text2)
        view.visibility = View.VISIBLE
    }

    companion object {
        const val STORAGE_PERMISSION = 41
        private const val PICK_FILES = 42
        private const val NOTIFY_PERMISSION = 43
        /** Une activité de l'application est au premier plan (UpdateCheck ne notifie pas alors). */
        @Volatile var inFront = false
        private const val SCHEME = "locoadmin"
        /** Marque de l'application dans son User-Agent (le portail la reconnaît). */
        const val AGENT_TOKEN = "LocoAdmin"
        private const val SETUP = "setup"
        private const val ERROR = "error"
        private const val SETTINGS = "settings"
        /** Raccourci « Paramètres » de l'icône de l'application (res/xml/shortcuts.xml). */
        const val ACTION_SETTINGS = "org.loco.admin.SETTINGS"
    }
}
