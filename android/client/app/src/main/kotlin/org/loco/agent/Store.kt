package org.loco.agent

import android.content.Context
import java.security.SecureRandom

/** Réglages persistants de l'agent, dans les préférences privées de l'application. */
class Store(context: Context) {
    private val prefs = context.getSharedPreferences("loco", Context.MODE_PRIVATE)

    var server: String
        get() = prefs.getString("server", "") ?: ""
        set(v) = prefs.edit().putString("server", v).apply()

    /** Jeton « uid.secret » rendu par l'inscription ; porté dans l'en-tête Authorization. */
    var token: String
        get() = prefs.getString("token", "") ?: ""
        set(v) = prefs.edit().putString("token", v).apply()

    /** Autorité (CA) de loco épinglée à l'inscription : seul certificat de confiance ensuite. */
    var caPem: String
        get() = prefs.getString("ca", "") ?: ""
        set(v) = prefs.edit().putString("ca", v).apply()

    /** Identifiant stable de cet appareil (32 hex), généré une fois ; le serveur peut en attribuer un autre à
     *  l'inscription (identifiant déjà pris par une fiche dont on n'a pas le jeton). */
    var uid: String
        get() {
            prefs.getString("uid", null)?.let { return it }
            val b = ByteArray(16); SecureRandom().nextBytes(b)
            val u = b.joinToString("") { "%02x".format(it) }
            prefs.edit().putString("uid", u).apply()
            return u
        }
        set(v) = prefs.edit().putString("uid", v).apply()

    /** Empreinte (SHA-256) du dernier jeton reçu, gardée quand l'appareil quitte loco : s'il s'y réinscrit, elle lui
     *  permet de prouver que c'est bien lui, et il retrouve sa fiche. Elle ne permet pas de contacter le serveur. */
    val proof: String get() = prefs.getString("proof", "") ?: ""

    /** Dernière mise à jour de l'application tentée (empreinte, instant) : pas de nouvel essai avant un jour. */
    var updateTried: String
        get() = prefs.getString("update_sha", "") ?: ""
        set(v) = prefs.edit().putString("update_sha", v).apply()
    var updateTriedAt: Long
        get() = prefs.getLong("update_at", 0L)
        set(v) = prefs.edit().putLong("update_at", v).apply()
    /** La mise à jour en cours a été demandée dans l'application : une fois installée, l'application le dit.
     *  Écrit tout de suite : Android arrête l'application pour la remplacer. */
    var updateAsked: Boolean
        get() = prefs.getBoolean("update_asked", false)
        set(v) { prefs.edit().putBoolean("update_asked", v).commit() }

    /** loco a appairé cet appareil par adb et demande de garder son débogage sans fil joignable (dernière consigne reçue). */
    var keepAdb: Boolean
        get() = prefs.getBoolean("keep_adb", false)
        set(v) = prefs.edit().putBoolean("keep_adb", v).apply()
    /** loco gère cet appareil par adb (dernière consigne reçue) : l'application rallume seule son contrôle à distance. */
    var adbManaged: Boolean
        get() = prefs.getBoolean("adb_managed", false)
        set(v) = prefs.edit().putBoolean("adb_managed", v).apply()
    /** Le contrôle à distance a été vu en marche depuis la dernière alerte : s'il s'arrête, une notification le dit (une fois). */
    var controlWasOn: Boolean
        get() = prefs.getBoolean("control_was_on", false)
        set(v) = prefs.edit().putBoolean("control_was_on", v).apply()

    /** Liste d'applications que loco a confirmé avoir : son empreinte et l'instant du dernier envoi complet (voir
     *  Inventory). Tant qu'elle ne change pas, elle n'est renvoyée qu'une fois par jour. */
    var inventoryRev: String
        get() = prefs.getString("inventory_rev", "") ?: ""
        set(v) = prefs.edit().putString("inventory_rev", v).apply()
    var inventoryAt: Long
        get() = prefs.getLong("inventory_at", 0L)
        set(v) = prefs.edit().putLong("inventory_at", v).apply()

    /** Joignable en permanence même sur batterie : processeur tenu éveillé (sinon : seulement sur secteur, et réveil
     *  toutes les cinq minutes sur batterie). Au choix de la personne, dans l'application. */
    var awakeAlways: Boolean
        get() = prefs.getBoolean("awake_always", false)
        set(v) = prefs.edit().putBoolean("awake_always", v).apply()
    /** Version de l'application pour laquelle la levée de l'optimisation de la batterie a déjà été demandée. */
    var batteryAsked: Long
        get() = prefs.getLong("battery_asked", 0L)
        set(v) = prefs.edit().putLong("battery_asked", v).apply()

    /** Réseaux où l'agent est actif, au choix de la personne : partout, hors données mobiles, ou Wi-Fi nommés (voir Networks). */
    var netMode: String
        get() = prefs.getString("net_mode", Networks.ALL) ?: Networks.ALL
        set(v) = prefs.edit().putString("net_mode", v).apply()
    var trustedWifi: Set<String>
        get() = HashSet(prefs.getStringSet("trusted_wifi", emptySet()) ?: emptySet())
        set(v) = prefs.edit().putStringSet("trusted_wifi", HashSet(v)).apply()
    /** Tailscale a déjà été vu allumé sur cet appareil : l'option « Aussi par Tailscale » est alors proposée. */
    var tailscaleSeen: Boolean
        get() = prefs.getBoolean("tailscale_seen", false)
        set(v) = prefs.edit().putBoolean("tailscale_seen", v).apply()
    /** Actif aussi partout quand Tailscale est allumé : le choix de la personne, sinon oui dès que Tailscale a été vu. */
    var viaTailscale: Boolean
        get() = if (prefs.contains("via_tailscale")) prefs.getBoolean("via_tailscale", false) else tailscaleSeen
        set(v) = prefs.edit().putBoolean("via_tailscale", v).apply()

    val enrolled: Boolean get() = token.isNotEmpty() && server.isNotEmpty() && caPem.isNotEmpty()

    fun clear() {
        val edit = prefs.edit()
        val secret = token.substringAfter('.', "")
        if (secret.isNotEmpty()) edit.putString("proof", Apps.sha256(secret.toByteArray()))
        edit.remove("server").remove("token").remove("ca").remove("keep_adb").remove("inventory_rev").remove("inventory_at").apply()
    }
}
