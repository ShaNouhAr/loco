package org.loco.admin

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.provider.Settings as AndroidSettings
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.Switch
import android.widget.TextView
import kotlin.concurrent.thread

/** Paramètres de l'application, écran natif : connexion biométrique, mises à jour (version, notification) et serveur.
 *  Ouverts depuis le menu du compte du portail, Mon compte › Application Android, un appui long sur l'icône de
 *  l'application (raccourci « Paramètres ») ou ses informations dans Android. */
class AppSettings(private val activity: MainActivity, private val vault: Vault, private val signIn: SignIn) {
    private val ui = activity.ui
    private val root = LinearLayout(activity).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(ui.dp(16), ui.dp(12), ui.dp(16), ui.dp(28))
    }
    val view: View = ScrollView(activity).apply {
        isFillViewport = true
        setBackgroundColor(ui.canvas)
        addView(root)
    }
    /** Résultat de « Rechercher » : version de loco, ou null tant qu'on n'a pas cherché. */
    private var latest: String? = null
    private var checking = false

    /** Redessine l'écran (après un changement : biométrie, autorisation, recherche de mise à jour). */
    fun refresh() {
        root.removeAllViews()
        root.addView(topBar())
        section(R.string.settings_section_signin, listOf(biometricRow()))
        section(R.string.settings_section_updates, listOf(versionRow(), notifyRow()))
        section(R.string.settings_section_server, serverRows())
        root.addView(ui.text(activity.getString(R.string.settings_footer, BuildConfig.VERSION_NAME), 12.5f, 400, ui.text3).apply {
            gravity = Gravity.CENTER
        }, ui.spaced(22))
    }

    init {
        refresh()
    }

    // --- Mise en page --------------------------------------------------------------------------------------------------
    private fun topBar(): View = LinearLayout(activity).apply {
        orientation = LinearLayout.HORIZONTAL
        gravity = Gravity.CENTER_VERTICAL
        addView(ui.text("←", 22f, 400).apply {
            gravity = Gravity.CENTER
            minWidth = ui.dp(44)
            minHeight = ui.dp(44)
            isClickable = true
            isFocusable = true
            contentDescription = activity.getString(R.string.settings_back)
            setOnClickListener { activity.closeSettings() }
        })
        addView(ui.text(activity.getString(R.string.settings_title), 21f, 600).apply { setPadding(ui.dp(6), 0, 0, 0) })
    }

    private fun section(title: Int, rows: List<View>) {
        root.addView(ui.text(activity.getString(title), 13f, 600, ui.text2).apply { setPadding(ui.dp(4), 0, 0, 0) }, ui.spaced(22))
        val panel = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            background = ui.rounded(ui.bg, 14, ui.line)
        }
        rows.forEachIndexed { i, row ->
            if (i > 0) panel.addView(View(activity).apply { setBackgroundColor(ui.line) },
                LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ui.dp(1)))
            panel.addView(row)
        }
        root.addView(panel, ui.spaced(8))
    }

    /** Ligne : titre, explication, et à droite un interrupteur ou un bouton. */
    private fun row(title: String, subtitle: String, trailing: View?, mono: Boolean = false): LinearLayout =
        LinearLayout(activity).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(ui.dp(16), ui.dp(14), ui.dp(12), ui.dp(14))
            val text = LinearLayout(activity).apply {
                orientation = LinearLayout.VERTICAL
                addView(ui.text(title, 15f, 500))
                addView(ui.text(subtitle, if (mono) 12.5f else 13f, 400, ui.text2, mono = mono).apply {
                    setTextIsSelectable(mono)
                }, ui.spaced(3))
            }
            addView(text, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
            if (trailing != null) addView(trailing, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT,
                ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginStart = ui.dp(12) })
        }

    private fun switch(on: Boolean, enabled: Boolean, onChange: (Boolean) -> Unit): Switch = Switch(activity).apply {
        isChecked = on
        isEnabled = enabled
        setOnCheckedChangeListener { _, checked -> onChange(checked) }
    }

    // --- Connexion biométrique -----------------------------------------------------------------------------------------
    private fun biometricRow(): View {
        val entry = vault.entry()
        val capability = vault.capability()
        val subtitle = when {
            entry != null -> activity.getString(if (entry.kind == Vault.Kind.DEVICE) R.string.settings_bio_on_device else R.string.settings_bio_on, entry.user)
            vault.enroll -> activity.getString(R.string.settings_bio_pending)
            vault.unavailableReason() == "android" -> activity.getString(R.string.settings_bio_android)
            capability == null -> activity.getString(R.string.settings_bio_unavailable)
            else -> activity.getString(R.string.settings_bio_off)
        }
        val toggle = switch(entry != null || vault.enroll, entry != null || vault.enroll || capability != null) { on ->
            if (on) enableBiometric() else disableBiometric()
        }
        return row(activity.getString(R.string.settings_biometric), subtitle, toggle)
    }

    private fun enableBiometric() {
        when (signIn.kind) {
            // Session ouverte : le mot de passe ne se lit qu'à la connexion, on se reconnecte une fois.
            "portal", "setup" -> ui.confirm(activity, activity.getString(R.string.enable_title), activity.getString(R.string.enable_text),
                null, activity.getString(R.string.cancel), activity.getString(R.string.enable_action),
                onCancel = { refresh() }) { signIn.enable() }
            "login", "mfa" -> {
                signIn.enable()
                activity.closeSettings()
            }
            else -> {
                vault.declined = false
                vault.enroll = true
                refresh()
            }
        }
    }

    private fun disableBiometric() {
        if (vault.entry() == null) {
            vault.enroll = false
            refresh()
            return
        }
        ui.confirm(activity, activity.getString(R.string.forget_title), activity.getString(R.string.forget_text), null,
            activity.getString(R.string.cancel), activity.getString(R.string.forget_action), onCancel = { refresh() }) {
            signIn.forget()
            refresh()
        }
    }

    // --- Mises à jour --------------------------------------------------------------------------------------------------
    private fun versionRow(): View {
        val found = latest
        val newer = found != null && Updater.newer(found, BuildConfig.VERSION_NAME)
        val subtitle = when {
            checking -> activity.getString(R.string.settings_checking)
            found == null -> BuildConfig.VERSION_NAME
            newer -> activity.getString(R.string.settings_version_available, found, BuildConfig.VERSION_NAME)
            else -> activity.getString(R.string.settings_version_uptodate, BuildConfig.VERSION_NAME)
        }
        val action = ui.button(activity.getString(if (newer) R.string.settings_install else R.string.settings_check),
            if (newer) Ui.Kind.PRIMARY else Ui.Kind.DEFAULT) { if (newer) activity.startUpdate() else check() }
        action.isEnabled = !checking
        return row(activity.getString(R.string.settings_version), subtitle, action)
    }

    private fun check() {
        checking = true
        refresh()
        val config = activity.config
        thread(name = "loco-settings-check") {
            val found = Updater.latest(config.server(), config.caPem)
            activity.runOnUiThread {
                checking = false
                latest = found
                if (found == null) activity.notice(activity.getString(R.string.update_failed_download))
                refresh()
            }
        }
    }

    private fun notifyRow(): View {
        val allowed = activity.notificationsAllowed()
        val wanted = UpdateCheck.wanted(activity)
        val subtitle = activity.getString(if (wanted && !allowed) R.string.settings_notify_blocked else R.string.settings_notify_text)
        val toggle = switch(wanted && allowed, true) { on ->
            UpdateCheck.want(activity, on)
            if (on && !activity.notificationsAllowed()) activity.allowNotifications()
            refresh()
        }
        return row(activity.getString(R.string.settings_notify), subtitle, toggle)
    }

    // --- Serveur -------------------------------------------------------------------------------------------------------
    private fun serverRows(): List<View> {
        val config = activity.config
        val servers = config.servers.map { it.removePrefix("https://") }
        val pinned = Trust.fingerprintOfFirst(config.caPem)
        val authority = if (pinned.isEmpty()) activity.getString(R.string.settings_authority_public) else Trust.grouped(pinned)
        val change = LinearLayout(activity).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(ui.dp(16), ui.dp(12), ui.dp(16), ui.dp(14))
            addView(ui.button(activity.getString(R.string.change_server)) { activity.showServers() })
        }
        return listOf(
            row(activity.getString(R.string.settings_address), servers.joinToString("\n"), null, mono = true),
            row(activity.getString(R.string.settings_authority), authority, null, mono = pinned.isNotEmpty()),
            change,
        )
    }

    companion object {
        /** Ouvre les réglages des notifications de l'application dans Android (autorisation refusée pour de bon). */
        fun notificationSettings(activity: MainActivity) {
            val intent = Intent(AndroidSettings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(AndroidSettings.EXTRA_APP_PACKAGE, activity.packageName)
            try {
                activity.startActivity(intent)
            } catch (_: Exception) {
                activity.notice(activity.getString(R.string.no_app))
            }
        }

        fun permissionGranted(activity: MainActivity): Boolean = Build.VERSION.SDK_INT < 33 ||
            activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED
    }
}
