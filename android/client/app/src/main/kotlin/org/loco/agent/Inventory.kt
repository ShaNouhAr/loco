package org.loco.agent

import android.app.ActivityManager
import android.app.UiModeManager
import android.content.Context
import android.content.Intent
import android.content.IntentFilter
import android.content.pm.PackageManager
import android.content.res.Configuration
import android.net.TrafficStats
import android.os.BatteryManager
import android.os.Build
import android.os.Environment
import android.os.StatFs
import android.os.SystemClock
import android.provider.Settings
import org.json.JSONArray
import org.json.JSONObject
import java.net.NetworkInterface

/** Ce que l'appareil déclare à loco : identité, applications (version, boutique d'origine) et système (niveau
 *  d'API, processeurs) pour choisir l'APK compatible. Pas de mises à jour système : « updates » reste vide. */
object Inventory {
    fun identity(context: Context): JSONObject = JSONObject().apply {
        put("hostname", deviceName(context))
        put("os", JSONObject().put("family", "android").put("name", osName()))
        put("agent_version", BuildConfig.VERSION_NAME)
        put("addresses", JSONArray(addresses()))
        put("interfaces", interfaces())
        put("form", form(context))
    }

    /** Type de l'appareil, pour son icône dans loco : « tv » (Android TV : interface de téléviseur), « tablet » (plus
     *  petite largeur d'écran d'au moins 600 dp, le seuil d'Android pour une tablette), sinon « phone ». */
    fun form(context: Context): String {
        val ui = context.getSystemService(Context.UI_MODE_SERVICE) as? UiModeManager
        val pm = context.packageManager
        if (ui?.currentModeType == Configuration.UI_MODE_TYPE_TELEVISION || pm.hasSystemFeature(PackageManager.FEATURE_LEANBACK) ||
            pm.hasSystemFeature("android.software.leanback_only")) return "tv"
        return if (context.resources.configuration.smallestScreenWidthDp >= 600) "tablet" else "phone"
    }

    /** Contact complet, ou allégé ([light]) quand loco a déjà cette liste d'applications : le reste (batterie, accès,
     *  mesures) part toujours. */
    fun report(context: Context, light: Boolean): JSONObject = identity(context).apply {
        put("adb", AdbProbe.snapshot(context))
        // Réseaux de confiance choisis sur l'appareil : loco sait ainsi pourquoi il le voit par intermittence. Le nom
        // des Wi-Fi reste sur l'appareil.
        Store(context).let {
            Networks.tailscaleUp(context, it)          // retient que Tailscale sert sur cet appareil
            put("networks", JSONObject().put("mode", it.netMode).put("count", it.trustedWifi.size)
                .put("tailscale", it.tailscaleSeen && it.viaTailscale))
        }
        val system = JSONObject()
            .put("sdk", Build.VERSION.SDK_INT)
            .put("abis", JSONArray(Build.SUPPORTED_ABIS.toList()))
            .put("can_install", context.packageManager.canRequestPackageInstalls())
        battery(context)?.let { system.put("battery", it) }
        system.put("power", KeepAwake.state(context))
        // Contrôle à distance (accessibilité) en marche et accès aux fichiers : la fiche dit ce qui manque.
        system.put("control", ControlKeeper.enabled(context)).put("files", StorageAccess.granted(context))
        val (rev, apps) = appList(context)
        put("inventory_rev", rev)
        if (light) put("system", system)
        else put("inventory", JSONObject()
            .put("updates", JSONArray())
            .put("apps", apps)
            .put("rev", rev)
            .put("system", system))
        put("metrics", metrics(context))
    }

    /** Empreinte de la liste des applications : la même tant que rien n'est installé, mis à jour ni retiré. */
    fun revision(context: Context): String = appList(context).first

    private var kept: Pair<String, JSONArray>? = null     // empreinte et liste du dernier relevé
    private var keptLocale = ""                            // les noms des applications suivent la langue de l'appareil
    private var sequence = 0                               // point de reprise d'Android (getChangedPackages)

    /** Liste des applications et son empreinte. Android dit si un paquet a changé depuis un point donné : tant que non,
     *  la liste gardée sert telle quelle, au lieu de relire des centaines d'applications à chaque contact. */
    @Synchronized
    private fun appList(context: Context): Pair<String, JSONArray> {
        val locale = context.resources.configuration.locales.toLanguageTags()
        var changed = true
        try {
            // Point de reprise lu avant la liste : un changement pendant la lecture sera vu au contact suivant.
            context.packageManager.getChangedPackages(sequence).let {
                changed = it != null
                if (it != null) sequence = it.sequenceNumber
            }
        } catch (_: Exception) {
        }
        kept?.let { if (!changed && locale == keptLocale) return it }
        val apps = apps(context)
        return (Apps.sha256(apps.toString().toByteArray()) to apps).also { kept = it; keptLocale = locale }
    }

    @Volatile private var lastNet: LongArray? = null      // instant, octets reçus, octets envoyés au contact précédent

    /** Mesures de supervision, mêmes clés que les agents Linux et Windows : mémoire, stockage interne, durée depuis le
     *  démarrage, débit réseau moyen depuis le contact précédent. Pas l'occupation du processeur : Android ne la laisse
     *  plus lire à une application depuis sa version 8. */
    fun metrics(context: Context): JSONObject {
        val m = JSONObject()
        try {
            val info = ActivityManager.MemoryInfo()
            (context.getSystemService(Context.ACTIVITY_SERVICE) as ActivityManager).getMemoryInfo(info)
            if (info.totalMem > 0) m.put("mem_total", info.totalMem).put("mem_used", (info.totalMem - info.availMem).coerceAtLeast(0))
        } catch (_: Exception) {
        }
        try {
            val stat = StatFs(Environment.getDataDirectory().path)
            if (stat.totalBytes > 0) m.put("disks", JSONArray().put(JSONObject()
                .put("mount", context.getString(R.string.files_internal)).put("fs", "")
                .put("total", stat.totalBytes).put("used", (stat.totalBytes - stat.freeBytes).coerceAtLeast(0))))
        } catch (_: Exception) {
        }
        m.put("uptime", SystemClock.elapsedRealtime() / 1000)
        m.put("cores", Runtime.getRuntime().availableProcessors())
        val rx = TrafficStats.getTotalRxBytes()
        val tx = TrafficStats.getTotalTxBytes()
        val now = SystemClock.elapsedRealtime()
        if (rx >= 0 && tx >= 0) {
            lastNet?.let { prev ->
                val seconds = (now - prev[0]) / 1000.0
                if (seconds in 1.0..1800.0 && rx >= prev[1] && tx >= prev[2]) {
                    m.put("net_rx", ((rx - prev[1]) / seconds).toLong()).put("net_tx", ((tx - prev[2]) / seconds).toLong())
                }
            }
            lastNet = longArrayOf(now, rx, tx)
        }
        return m
    }

    /** Niveau de batterie (0-100) et charge en cours, pour les appareils qui en ont une (rien pour un boîtier TV sans
     *  batterie) : affiché sur la fiche de l'appareil. Lu sur l'état collant ACTION_BATTERY_CHANGED, sans permission. */
    private fun battery(context: Context): JSONObject? {
        val intent = try {
            context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        } catch (_: Exception) {
            null
        } ?: return null
        if (!intent.getBooleanExtra(BatteryManager.EXTRA_PRESENT, true)) return null
        val level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1)
        val scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, -1)
        if (level < 0 || scale <= 0) return null
        val status = intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1)
        return JSONObject()
            .put("percent", (level * 100 / scale).coerceIn(0, 100))
            .put("charging", status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL)
    }

    fun deviceName(context: Context): String {
        val n = Settings.Global.getString(context.contentResolver, "device_name")
        return if (!n.isNullOrBlank()) n else "${Build.MANUFACTURER} ${Build.MODEL}".trim()
    }

    fun osName(): String = "Android ${Build.VERSION.RELEASE} · ${modelName()}"

    /** Propriétés où les constructeurs publient le nom commercial de l'appareil (Xiaomi, Honor et Huawei, OnePlus et Oppo,
     *  Vivo…). Build.MODEL n'en donne que le code (« ABR-NX1 » pour le HONOR 400 Lite), le même pour toute une gamme. */
    private val MARKETING_KEYS = listOf("ro.product.marketname", "ro.config.marketing_name", "ro.product.vendor.marketname",
        "ro.product.odm.marketname", "ro.vendor.oplus.market.name", "ro.oppo.market.name", "ro.vivo.market.name")

    /** Nom commercial quand l'appareil le publie et qu'Android le laisse lire, sinon le code du modèle (Build.MODEL). */
    fun modelName(): String {
        for (key in MARKETING_KEYS) {
            val value = systemProperty(key).trim()
            if (value.isNotEmpty() && value.length <= 60 && value.all { it >= ' ' }) return value
        }
        return Build.MODEL
    }

    private fun systemProperty(key: String): String = try {
        val get = Class.forName("android.os.SystemProperties").getMethod("get", String::class.java)
        (get.invoke(null, key) as? String).orEmpty()
    } catch (e: Throwable) {
        ""
    }

    private fun addresses(): List<String> {
        val out = ArrayList<String>()
        try {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                for (a in ni.inetAddresses) {
                    if (a.isLoopbackAddress || a.isLinkLocalAddress) continue
                    a.hostAddress?.let { out.add(it) }
                }
            }
        } catch (_: Exception) {
        }
        return out.distinct().take(16)
    }

    /** Cartes réseau en service et leurs adresses (avec la longueur du préfixe) : loco y reconnaît le Wi-Fi, les données
     *  mobiles et un VPN comme Tailscale (interface tun). */
    private fun interfaces(): JSONArray {
        val out = JSONArray()
        try {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                val list = JSONArray()
                for (ia in ni.interfaceAddresses) {
                    val a = ia.address ?: continue
                    if (a.isLoopbackAddress || a.isLinkLocalAddress) continue
                    val text = a.hostAddress?.substringBefore('%') ?: continue
                    list.put(if (ia.networkPrefixLength > 0) "$text/${ia.networkPrefixLength}" else text)
                    if (list.length() >= 16) break
                }
                if (list.length() == 0) continue
                val name = ni.name ?: ""
                val type = when {
                    name.startsWith("wlan") || name.startsWith("swlan") || name.startsWith("ap") -> "wifi"
                    name.startsWith("rmnet") || name.startsWith("ccmni") || name.startsWith("v4-rmnet") || name.startsWith("seth") || name.startsWith("pdp") -> "mobile"
                    name.startsWith("tun") || name.startsWith("ppp") || name.startsWith("ipsec") || name.startsWith("wg") -> "tunnel"
                    name.startsWith("eth") -> "ethernet"
                    else -> ""
                }
                out.put(JSONObject().put("name", name).put("type", type).put("addresses", list))
                if (out.length() >= 16) break
            }
        } catch (_: Exception) {
        }
        return out
    }

    /** Application qui a installé le paquet (Google Play, F-Droid, loco…) : loco ne met à jour que les siennes. */
    private fun installer(pm: android.content.pm.PackageManager, pkg: String): String? = try {
        if (Build.VERSION.SDK_INT >= 30) pm.getInstallSourceInfo(pkg).installingPackageName
        else @Suppress("DEPRECATION") pm.getInstallerPackageName(pkg)
    } catch (_: Exception) {
        null
    }

    private fun apps(context: Context): JSONArray {
        val pm = context.packageManager
        val arr = JSONArray()
        for (p in pm.getInstalledPackages(0).sortedBy { it.packageName }) {      // ordre stable : même liste, même empreinte
            val label = try {
                pm.getApplicationLabel(p.applicationInfo).toString()
            } catch (_: Exception) {
                p.packageName
            }
            val app = JSONObject().put("name", label).put("version", p.versionName ?: "").put("publisher", p.packageName)
                .put("code", Apps.code(p))
            installer(pm, p.packageName)?.let { app.put("installer", it) }
            val flags = p.applicationInfo?.flags ?: 0
            if (flags and android.content.pm.ApplicationInfo.FLAG_SYSTEM != 0) app.put("system", true)
            arr.put(app)
            if (arr.length() >= 2000) break
        }
        return arr
    }
}
