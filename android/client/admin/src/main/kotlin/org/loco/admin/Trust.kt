package org.loco.admin

import android.net.http.SslCertificate
import android.net.http.SslError
import android.os.Build
import java.io.ByteArrayOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.KeyStore
import java.security.MessageDigest
import java.security.SecureRandom
import java.security.cert.CertificateException
import java.security.cert.CertificateFactory
import java.security.cert.X509Certificate
import javax.net.ssl.HostnameVerifier
import javax.net.ssl.HttpsURLConnection
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocketFactory
import javax.net.ssl.TrustManager
import javax.net.ssl.TrustManagerFactory
import javax.net.ssl.X509TrustManager

/** Confiance envers le serveur loco. Son certificat est signé par l'autorité propre à ce serveur, qu'Android ne connaît
 *  pas : elle est épinglée (livrée dans l'APK préconfiguré, ou confirmée par son empreinte à la première ouverture) et
 *  reconnue en plus des autorités d'Android — comme si on l'avait ajoutée à l'appareil, sans rien toucher d'autre. */
object Trust {
    fun certs(pem: String): List<X509Certificate> = if (pem.isBlank()) emptyList() else
        CertificateFactory.getInstance("X.509").generateCertificates(pem.byteInputStream()).filterIsInstance<X509Certificate>()

    fun sha256(data: ByteArray): String = MessageDigest.getInstance("SHA-256").digest(data).joinToString("") { "%02x".format(it) }

    /** Empreinte de l'autorité loco (premier certificat du faisceau), comme l'affiche le portail. */
    fun fingerprintOfFirst(pem: String): String = try {
        certs(pem).firstOrNull()?.let { sha256(it.encoded) } ?: ""
    } catch (_: Exception) {
        ""
    }

    fun grouped(hex: String) = hex.chunked(2).joinToString(":").uppercase()

    /** Certificat présenté au WebView lors d'un refus TLS. */
    private fun leaf(error: SslError): X509Certificate? {
        val ssl: SslCertificate = error.certificate ?: return null
        if (Build.VERSION.SDK_INT >= 29) ssl.x509Certificate?.let { return it }
        val der = SslCertificate.saveState(ssl).getByteArray("x509-certificate") ?: return null
        return CertificateFactory.getInstance("X.509").generateCertificate(der.inputStream()) as? X509Certificate
    }

    /** Le WebView refuse un certificat qu'Android ne reconnaît pas. Il est accepté s'il est signé par l'autorité épinglée
     *  et qu'Android n'y voit rien d'autre à redire : bon nom (adresse), dates valides. Tout autre défaut, ou une autre
     *  autorité, et la page est refusée. */
    fun acceptable(error: SslError, pem: String): Boolean {
        val authorities = try { certs(pem) } catch (_: Exception) { emptyList() }
        if (authorities.isEmpty() || !error.hasError(SslError.SSL_UNTRUSTED)) return false
        val others = intArrayOf(SslError.SSL_IDMISMATCH, SslError.SSL_EXPIRED, SslError.SSL_NOTYETVALID,
            SslError.SSL_DATE_INVALID, SslError.SSL_INVALID)
        if (others.any { error.hasError(it) }) return false
        val cert = try { leaf(error) } catch (_: Exception) { null } ?: return false
        return try {
            cert.checkValidity()
            authorities.any { ca -> signedBy(cert, ca) }
        } catch (_: Exception) {
            false
        }
    }

    private fun signedBy(cert: X509Certificate, ca: X509Certificate): Boolean = try {
        cert.issuerX500Principal == ca.subjectX500Principal && run { cert.verify(ca.publicKey); true }
    } catch (_: Exception) {
        false
    }

    private fun managerFor(store: KeyStore?): X509TrustManager {
        val tmf = TrustManagerFactory.getInstance(TrustManagerFactory.getDefaultAlgorithm())
        tmf.init(store)
        return tmf.trustManagers.filterIsInstance<X509TrustManager>().first()
    }

    @Volatile private var cached: Pair<String, SSLSocketFactory>? = null

    /** Connexions de l'application elle-même (téléchargements, mise à jour) : autorités d'Android, puis l'épinglée. */
    fun socketFactory(pem: String): SSLSocketFactory {
        cached?.let { if (it.first == pem) return it.second }
        val system = managerFor(null)
        val pinned = certs(pem).takeIf { it.isNotEmpty() }?.let { list ->
            val ks = KeyStore.getInstance(KeyStore.getDefaultType()).apply { load(null, null) }
            list.forEachIndexed { i, c -> ks.setCertificateEntry("loco$i", c) }
            managerFor(ks)
        }
        val both = object : X509TrustManager {
            override fun checkClientTrusted(chain: Array<X509Certificate>, authType: String) = system.checkClientTrusted(chain, authType)
            override fun checkServerTrusted(chain: Array<X509Certificate>, authType: String) {
                try {
                    system.checkServerTrusted(chain, authType)
                } catch (e: CertificateException) {
                    (pinned ?: throw e).checkServerTrusted(chain, authType)
                }
            }
            override fun getAcceptedIssuers(): Array<X509Certificate> = system.acceptedIssuers + (pinned?.acceptedIssuers ?: emptyArray())
        }
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, arrayOf<TrustManager>(both), SecureRandom())
        return ctx.socketFactory.also { cached = pem to it }
    }

    fun open(url: String, pem: String): HttpsURLConnection =
        (URL(url).openConnection() as HttpsURLConnection).apply {
            sslSocketFactory = socketFactory(pem)
            connectTimeout = 15000
            readTimeout = 60000
        }

    /** Autorité de loco, servie en clair (/agent/ca.pem, /ca.crt) : récupérée SANS valider la connexion. Sa confiance
     *  repose ensuite sur la confirmation de son empreinte par la personne, comparée à celle qu'affiche le portail. */
    fun fetchCaPem(server: String, path: String): String {
        val trustAll = object : X509TrustManager {
            override fun checkClientTrusted(c: Array<X509Certificate>, a: String) {}
            override fun checkServerTrusted(c: Array<X509Certificate>, a: String) {}
            override fun getAcceptedIssuers(): Array<X509Certificate> = arrayOf()
        }
        val ctx = SSLContext.getInstance("TLS")
        ctx.init(null, arrayOf<TrustManager>(trustAll), SecureRandom())
        val conn = URL(server + path).openConnection() as HttpsURLConnection
        conn.sslSocketFactory = ctx.socketFactory
        conn.hostnameVerifier = HostnameVerifier { _, _ -> true }
        conn.connectTimeout = 15000; conn.readTimeout = 15000
        try {
            if (conn.responseCode != HttpURLConnection.HTTP_OK) throw CertificateException("HTTP ${conn.responseCode}")
            val out = ByteArrayOutputStream()
            conn.inputStream.use { input ->
                val buf = ByteArray(8192)
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    out.write(buf, 0, n)
                    if (out.size() > 256 * 1024) throw CertificateException("autorité trop grosse")
                }
            }
            return out.toString("UTF-8")
        } finally {
            conn.disconnect()
        }
    }
}
