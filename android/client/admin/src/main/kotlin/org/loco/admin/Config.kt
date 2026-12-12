package org.loco.admin

import android.content.Context
import android.net.Uri
import org.json.JSONArray

/** Serveur loco de l'application : ses adresses, essayées dans l'ordre (nom du portail, puis IP), celle qui a répondu
 *  en dernier, et son autorité épinglée (vide : certificat déjà reconnu par Android). */
class Config(context: Context) {
    private val prefs = context.getSharedPreferences("loco-admin", Context.MODE_PRIVATE)

    val servers: List<String>
        get() = try {
            JSONArray(prefs.getString("servers", "[]")).let { a -> (0 until a.length()).map { a.getString(it) } }
        } catch (_: Exception) {
            emptyList()
        }

    var current: Int
        get() = prefs.getInt("current", 0).coerceIn(0, (servers.size - 1).coerceAtLeast(0))
        set(v) = prefs.edit().putInt("current", v).apply()

    val caPem: String get() = prefs.getString("ca", "") ?: ""

    /** Empreinte du tampon déjà appliqué : un autre tampon (APK d'un autre serveur, adresses changées) le remplace. */
    val stamp: String get() = prefs.getString("stamp", "") ?: ""

    val configured get() = servers.isNotEmpty()

    fun server(): String = servers.getOrNull(current) ?: ""

    fun save(servers: List<String>, caPem: String, stamp: String = "") {
        prefs.edit().putString("servers", JSONArray(servers).toString()).putInt("current", 0).putString("ca", caPem)
            .putString("stamp", stamp).apply()
    }

    /** Index de l'adresse du serveur qui sert cette page, ou -1 (autre site). */
    fun indexOf(url: String): Int {
        val o = origin(url) ?: return -1
        return servers.indexOfFirst { origin(it) == o }
    }

    fun isLoco(url: String) = indexOf(url) >= 0

    companion object {
        /** « hôte:port » d'une adresse https, ou null. */
        fun origin(url: String): String? {
            val uri = Uri.parse(url)
            if (uri.scheme != "https" || uri.host.isNullOrEmpty()) return null
            return uri.host!!.lowercase() + ":" + (if (uri.port > 0) uri.port else 443)
        }

        /** Adresse saisie par la personne, ramenée à « https://hôte[:port] » ; null si elle n'en est pas une. */
        fun normalize(input: String): String? {
            var text = input.trim()
            if (text.isEmpty() || text.any { it.isWhitespace() }) return null
            if (text.startsWith("http://", ignoreCase = true)) text = "https://" + text.substring(7)
            if (!text.startsWith("https://", ignoreCase = true)) text = "https://$text"
            val uri = Uri.parse(text)
            val host = uri.host?.takeIf { it.isNotEmpty() } ?: return null
            val shown = if (host.contains(':')) "[$host]" else host
            return "https://" + shown.lowercase() + (if (uri.port > 0) ":${uri.port}" else "")
        }
    }
}
