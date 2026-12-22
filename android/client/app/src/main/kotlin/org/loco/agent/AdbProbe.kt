package org.loco.agent

import android.content.Context
import android.content.pm.PackageManager
import android.database.ContentObserver
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import android.provider.Settings
import org.json.JSONObject
import java.net.Inet4Address
import java.net.NetworkInterface

/** Ce que loco doit savoir pour ouvrir un terminal adb : options pour les développeurs, débogage sans fil, et le port
 *  de connexion que l'appareil annonce sur le réseau local (il change à chaque activation). C'est la personne qui
 *  active le débogage et qui appaire loco, sur l'appareil ; ensuite seulement, [keep] le rallume quand il se coupe. */
object AdbProbe {
    private const val SERVICE = "_adb-tls-connect._tcp"
    @Volatile private var port = 0
    @Volatile private var host = ""
    private var listener: NsdManager.DiscoveryListener? = null

    fun snapshot(context: Context): JSONObject {
        val cr = context.contentResolver
        val developer = Settings.Global.getInt(cr, Settings.Global.DEVELOPMENT_SETTINGS_ENABLED, 0) == 1
        val wireless = Settings.Global.getInt(cr, "adb_wifi_enabled", 0) == 1
        if (wireless) start(context) else stop(context)
        return JSONObject().put("developer", developer).put("wireless", wireless)
            .put("port", if (wireless) port else 0).put("ip", if (wireless) host else "")
    }

    /** Rallume le débogage sans fil coupé par Android (redémarrage, Wi-Fi perdu puis retrouvé), pour que loco garde
     *  l'accès que la personne lui a donné en l'appairant. Possible seulement avec le droit que loco reçoit par adb à
     *  l'appairage (WRITE_SECURE_SETTINGS), en Wi-Fi, et tant que les options pour les développeurs restent activées.
     *  Sur un réseau Wi-Fi nouveau, Android demande encore de confirmer sur l'appareil. */
    fun keep(context: Context) {
        try {
            if (context.checkSelfPermission("android.permission.WRITE_SECURE_SETTINGS") != PackageManager.PERMISSION_GRANTED) return
            val cr = context.contentResolver
            if (Settings.Global.getInt(cr, Settings.Global.DEVELOPMENT_SETTINGS_ENABLED, 0) != 1) return
            if (Settings.Global.getInt(cr, "adb_wifi_enabled", 0) == 1 || !onWifi(context)) return
            Settings.Global.putInt(cr, "adb_wifi_enabled", 1)
        } catch (_: Exception) {
        }
    }

    private fun onWifi(context: Context): Boolean {
        val cm = context.getSystemService(Context.CONNECTIVITY_SERVICE) as ConnectivityManager
        val caps = cm.getNetworkCapabilities(cm.activeNetwork ?: return false) ?: return false
        return caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
    }

    private const val SEARCH = 30_000L            // recherche du port : trente secondes au plus
    private const val AGAIN = 30 * 60_000L        // port connu : revérifié toutes les demi-heures
    private var foundAt = 0L                      // instant où le port a été trouvé (horloge continue), 0 : à chercher
    private var told = 0                          // port déjà dit à loco
    private var observing = false
    private val main = Handler(Looper.getMainLooper())

    /** Débogage sans fil coupé puis rallumé : son port a changé, même si l'état est le même au contact suivant. */
    private fun observe(context: Context) {
        if (observing) return
        observing = true
        try {
            context.applicationContext.contentResolver.registerContentObserver(Settings.Global.getUriFor("adb_wifi_enabled"), false,
                object : ContentObserver(main) {
                    override fun onChange(self: Boolean) = synchronized(this@AdbProbe) { foundAt = 0L }
                })
        } catch (_: Exception) {
        }
    }

    /** Toujours celui de l'application : Android en donne un par contexte (service, écran), et une recherche ne s'arrête
     *  que par celui qui l'a lancée. */
    private fun manager(context: Context) = context.applicationContext.getSystemService(Context.NSD_SERVICE) as NsdManager

    /** Cherche le port annoncé par cet appareil, le temps de le trouver : une recherche laissée ouverte garde le Wi-Fi à
     *  l'écoute de tout le réseau, écran éteint compris. */
    @Synchronized private fun start(context: Context) {
        observe(context)
        told = port
        if (listener != null) return
        val mine = ownAddresses()
        if (foundAt > 0 && port > 0 && host in mine && SystemClock.elapsedRealtime() - foundAt < AGAIN) return
        val app = context.applicationContext
        val nsd = manager(app)
        val l = object : NsdManager.DiscoveryListener {
            override fun onServiceFound(info: NsdServiceInfo) {
                @Suppress("DEPRECATION")
                nsd.resolveService(info, object : NsdManager.ResolveListener {
                    override fun onServiceResolved(resolved: NsdServiceInfo) {
                        val address = resolved.host?.hostAddress ?: return
                        // Seulement le service de cet appareil : un autre appareil du réseau peut aussi l'annoncer.
                        if (address in mine || resolved.host?.isLoopbackAddress == true) found(app, resolved.port, address.takeIf { resolved.host is Inet4Address })
                    }
                    override fun onResolveFailed(info: NsdServiceInfo, code: Int) {}
                })
            }
            override fun onServiceLost(info: NsdServiceInfo) {}
            override fun onDiscoveryStarted(type: String) {}
            override fun onDiscoveryStopped(type: String) {}
            override fun onStartDiscoveryFailed(type: String, code: Int) { synchronized(this@AdbProbe) { listener = null } }
            override fun onStopDiscoveryFailed(type: String, code: Int) {}
        }
        listener = l
        try {
            nsd.discoverServices(SERVICE, NsdManager.PROTOCOL_DNS_SD, l)
            main.postDelayed({ halt(app, l) }, SEARCH)
        } catch (_: Exception) {
            listener = null
        }
    }

    /** Port trouvé : la recherche s'arrête, et loco l'apprend tout de suite s'il a changé. */
    private fun found(context: Context, number: Int, address: String?) {
        val news = synchronized(this) {
            port = number
            if (address != null) host = address
            if (host.isEmpty()) return                       // adresse IPv4 pas encore vue : la recherche continue
            foundAt = SystemClock.elapsedRealtime()
            listener?.let { halt(context, it) }
            (port != told).also { told = port }
        }
        if (news) LocoService.checkNow(context)
    }

    @Synchronized private fun halt(context: Context, l: NsdManager.DiscoveryListener) {
        if (listener !== l) return                          // déjà arrêtée
        listener = null
        try {
            manager(context).stopServiceDiscovery(l)
        } catch (e: Exception) {
            android.util.Log.w("loco", "recherche du port adb non arrêtée : $e")
        }
    }

    @Synchronized private fun stop(context: Context) {
        port = 0; host = ""; foundAt = 0L; told = 0
        listener?.let { halt(context, it) }
    }

    internal fun ownAddresses(): Set<String> = try {
        NetworkInterface.getNetworkInterfaces().toList().flatMap { it.inetAddresses.toList() }
            .mapNotNull { it.hostAddress?.substringBefore('%') }.toSet()
    } catch (_: Exception) {
        emptySet()
    }
}
