package org.loco.admin

import java.io.IOException
import javax.net.ssl.SSLException

/** Première connexion à une adresse saisie (APK générique) : le certificat est-il reconnu par Android, ou faut-il
 *  épingler l'autorité de loco après confirmation de son empreinte ? */
object Probe {
    sealed class Result
    object Trusted : Result()
    class Pin(val pem: String, val fingerprint: String) : Result()
    class Failed(val message: Int, val detail: String = "") : Result()

    fun check(server: String): Result {
        try {
            return if (answers(server, "")) Trusted else Failed(R.string.setup_not_loco)
        } catch (_: SSLException) {
            // Certificat inconnu d'Android : celui de l'autorité de loco, à épingler.
        } catch (e: IOException) {
            return Failed(R.string.setup_unreachable, e.message ?: "")
        }
        // /agent/ca.pem (portail), sinon /ca.crt (servi par nginx) : le même faisceau, autorité loco en tête.
        val pem = listOf("/agent/ca.pem", "/ca.crt").firstNotNullOfOrNull { path ->
            try { Trust.fetchCaPem(server, path).takeIf { Trust.fingerprintOfFirst(it).isNotEmpty() } } catch (_: Exception) { null }
        } ?: return Failed(R.string.setup_no_authority)
        return try {
            if (answers(server, pem)) Pin(pem, Trust.fingerprintOfFirst(pem)) else Failed(R.string.setup_not_loco)
        } catch (_: SSLException) {
            Failed(R.string.setup_wrong_authority)
        } catch (e: IOException) {
            Failed(R.string.setup_unreachable, e.message ?: "")
        }
    }

    /** La page de connexion du portail répond, avec la confiance donnée (pem vide : autorités d'Android seules). */
    private fun answers(server: String, pem: String): Boolean {
        val conn = Trust.open("$server/login", pem)
        try {
            conn.instanceFollowRedirects = false
            return conn.responseCode in 200..399
        } finally {
            conn.disconnect()
        }
    }
}
