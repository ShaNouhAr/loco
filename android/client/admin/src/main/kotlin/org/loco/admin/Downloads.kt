package org.loco.admin

import android.Manifest
import android.content.ContentValues
import android.content.pm.PackageManager
import android.media.MediaScannerConnection
import android.net.Uri
import android.os.Build
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import android.webkit.CookieManager
import android.webkit.MimeTypeMap
import java.io.File
import java.io.FileOutputStream
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.URL
import java.net.URLDecoder
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import kotlin.concurrent.thread

/** Téléchargements du portail (installeurs, exports, fichiers des postes et des partages), enregistrés dans
 *  « Téléchargements » de l'appareil. Le WebView ne les fait pas lui-même : un lien part de l'application, avec la
 *  session du portail (ses cookies) et la même confiance (autorité épinglée) ; un fichier assemblé par la page (blob)
 *  arrive par morceaux depuis la page, par le pont LocoAdmin. */
class Downloads(private val activity: MainActivity) {
    class Saved(val name: String, val uri: Uri?, val mime: String)

    /** Échec à montrer tel quel. */
    class Failure(message: String) : IOException(message)

    /** Fichier en cours d'écriture dans Téléchargements : rendu visible à la fin, effacé sur un échec. */
    private inner class Sink(val name: String, val mime: String) {
        private var uri: Uri? = null
        private var file: File? = null
        val out: OutputStream

        init {
            val resolver = activity.contentResolver
            if (Build.VERSION.SDK_INT >= 29) {
                val values = ContentValues().apply {
                    put(MediaStore.MediaColumns.DISPLAY_NAME, name)
                    put(MediaStore.MediaColumns.MIME_TYPE, mime)
                    put(MediaStore.MediaColumns.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS)
                    put(MediaStore.MediaColumns.IS_PENDING, 1)
                }
                val created = resolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values)
                    ?: throw Failure(activity.getString(R.string.download_storage))
                uri = created
                out = resolver.openOutputStream(created) ?: throw Failure(activity.getString(R.string.download_storage))
            } else {
                @Suppress("DEPRECATION")
                val dir = Environment.getExternalStoragePublicDirectory(Environment.DIRECTORY_DOWNLOADS).apply { mkdirs() }
                val target = unique(dir, name)
                file = target
                out = FileOutputStream(target)
            }
        }

        fun commit(): Saved {
            out.close()
            uri?.let { u ->
                activity.contentResolver.update(u, ContentValues().apply { put(MediaStore.MediaColumns.IS_PENDING, 0) }, null, null)
                return Saved(name, u, mime)
            }
            val f = file!!
            // Avant Android 10 : le fichier est annoncé à la médiathèque, qui donne l'adresse pour l'ouvrir.
            var scanned: Uri? = null
            val done = CountDownLatch(1)
            MediaScannerConnection.scanFile(activity, arrayOf(f.path), arrayOf(mime)) { _, u -> scanned = u; done.countDown() }
            done.await(5, TimeUnit.SECONDS)
            return Saved(f.name, scanned, mime)
        }

        fun abort() {
            try { out.close() } catch (_: Exception) {}
            uri?.let { try { activity.contentResolver.delete(it, null, null) } catch (_: Exception) {} }
            file?.delete()
        }
    }

    /** Fichier d'une page (blob) reçu morceau par morceau. */
    private class Transfer(val sink: Sink, val size: Long) {
        var done = 0L
    }

    private val transfers = ConcurrentHashMap<Int, Transfer>()
    private val ids = AtomicInteger(1)

    /** Avant Android 10, écrire dans Téléchargements demande une permission : demandée au premier téléchargement. */
    private fun ready(): Boolean {
        if (Build.VERSION.SDK_INT >= 29 ||
            activity.checkSelfPermission(Manifest.permission.WRITE_EXTERNAL_STORAGE) == PackageManager.PERMISSION_GRANTED) return true
        activity.runOnUiThread {
            activity.requestPermissions(arrayOf(Manifest.permission.WRITE_EXTERNAL_STORAGE), MainActivity.STORAGE_PERMISSION)
            activity.notice(activity.getString(R.string.download_permission))
        }
        return false
    }

    /** Lien de téléchargement (https) : demandé par l'application, avec les cookies du portail pour cette adresse. */
    fun fetch(url: String, userAgent: String, disposition: String?, mime: String?) {
        if (!ready()) return
        val guess = clean(fileName(disposition) ?: lastSegment(url))
        activity.progress(guess, 0, -1)
        thread(name = "loco-download") {
            try {
                val conn = open(url, userAgent)
                try {
                    val code = conn.responseCode
                    // 405 : réponse d'un formulaire envoyé (POST), qu'on ne peut pas redemander.
                    if (code == 405) throw Failure(activity.getString(R.string.download_form))
                    if (code !in 200..299) throw Failure(activity.getString(R.string.download_http, code))
                    if (conn.url.path.startsWith("/login")) throw Failure(activity.getString(R.string.download_session))
                    val name = clean(fileName(conn.getHeaderField("Content-Disposition")) ?: guess)
                    val type = mimeOf(name, conn.contentType?.substringBefore(';')?.trim() ?: mime)
                    val total = conn.contentLengthLong
                    write(name, type) { out -> conn.inputStream.use { copy(it, out) { done -> activity.progress(name, done, total) } } }
                } finally {
                    conn.disconnect()
                }
            } catch (e: Exception) {
                activity.failedDownload(describe(e))
            }
        }
    }

    /** Connexion avec les cookies de chaque adresse : les redirections sont suivies à la main (5 au plus, https
     *  seulement), pour ne jamais porter les cookies d'un site vers un autre. */
    private fun open(start: String, userAgent: String): javax.net.ssl.HttpsURLConnection {
        var url = start
        repeat(6) {
            val conn = Trust.open(url, activity.config.caPem)
            conn.instanceFollowRedirects = false
            conn.readTimeout = 120000
            conn.setRequestProperty("User-Agent", userAgent)
            CookieManager.getInstance().getCookie(url)?.let { conn.setRequestProperty("Cookie", it) }
            val code = conn.responseCode
            val next = conn.getHeaderField("Location")
            if (code !in 300..399 || next == null) return conn
            conn.disconnect()
            url = URL(URL(url), next).toString()
            if (!url.startsWith("https://")) throw Failure(activity.getString(R.string.download_http, code))
        }
        throw Failure(activity.getString(R.string.download_http, 310))
    }

    /** Adresse data: (rare : petite image, texte). */
    fun saveData(url: String, mime: String?) {
        if (!ready()) return
        thread(name = "loco-download") {
            try {
                val comma = url.indexOf(',')
                if (comma < 0) throw Failure(activity.getString(R.string.download_unsupported))
                val meta = url.substring(5, comma)
                val payload = url.substring(comma + 1)
                val bytes = if (meta.endsWith(";base64")) Base64.decode(payload, Base64.DEFAULT)
                    else URLDecoder.decode(payload, "UTF-8").toByteArray()
                val type = meta.substringBefore(';').ifEmpty { mime ?: "application/octet-stream" }
                val ext = MimeTypeMap.getSingleton().getExtensionFromMimeType(type)
                val name = clean(activity.getString(R.string.download_default_name) + (ext?.let { ".$it" } ?: ""))
                write(name, type) { it.write(bytes) }
            } catch (e: Exception) {
                activity.failedDownload(describe(e))
            }
        }
    }

    /** Écrit un fichier dans Téléchargements : rendu visible s'il est complet, effacé sinon. */
    private fun write(name: String, type: String, fill: (OutputStream) -> Unit) {
        val sink = Sink(name, type)
        val saved = try {
            fill(sink.out)
            sink.commit()
        } catch (e: Exception) {
            sink.abort()
            throw e
        }
        activity.saved(saved)
    }

    // --- Fichiers d'une page (pont LocoAdmin) ----------------------------------
    fun begin(name: String, type: String, size: Long): Int {
        if (!ready()) return -1
        return try {
            val clean = clean(name)
            val sink = Sink(clean, mimeOf(clean, type))
            val id = ids.getAndIncrement()
            transfers[id] = Transfer(sink, size)
            activity.progress(clean, 0, size)
            id
        } catch (e: Exception) {
            activity.failedDownload(describe(e))
            -1
        }
    }

    fun chunk(id: Int, data: String): Boolean {
        val t = transfers[id] ?: return false
        return try {
            val bytes = Base64.decode(data, Base64.DEFAULT)
            t.sink.out.write(bytes)
            t.done += bytes.size
            activity.progress(t.sink.name, t.done, t.size)
            true
        } catch (e: Exception) {
            transfers.remove(id)
            t.sink.abort()
            activity.failedDownload(describe(e))
            false
        }
    }

    fun end(id: Int, ok: Boolean) {
        val t = transfers.remove(id) ?: return
        if (!ok) {
            t.sink.abort()
            activity.failedDownload(activity.getString(R.string.download_cancelled))
            return
        }
        try {
            activity.saved(t.sink.commit())
        } catch (e: Exception) {
            t.sink.abort()
            activity.failedDownload(describe(e))
        }
    }

    private fun describe(e: Exception) = if (e is Failure) e.message ?: "" else
        activity.getString(R.string.download_failed, e.message ?: e.javaClass.simpleName)

    private fun copy(input: InputStream, out: OutputStream, onProgress: (Long) -> Unit) {
        val buf = ByteArray(1 shl 16)
        var done = 0L
        while (true) {
            val n = input.read(buf)
            if (n < 0) break
            out.write(buf, 0, n)
            done += n
            onProgress(done)
        }
    }

    companion object {
        /** Nom du fichier d'un en-tête Content-Disposition (filename* d'abord, encodé en UTF-8). */
        fun fileName(disposition: String?): String? {
            if (disposition.isNullOrBlank()) return null
            Regex("""filename\*\s*=\s*([^']*)'[^']*'([^;]+)""", RegexOption.IGNORE_CASE).find(disposition)?.let { m ->
                try {
                    return URLDecoder.decode(m.groupValues[2].trim().replace("+", "%2B"), m.groupValues[1].ifEmpty { "UTF-8" })
                } catch (_: Exception) {}
            }
            Regex("""filename\s*=\s*"([^"]*)"""", RegexOption.IGNORE_CASE).find(disposition)?.let { return it.groupValues[1] }
            Regex("""filename\s*=\s*([^;\s]+)""", RegexOption.IGNORE_CASE).find(disposition)?.let { return it.groupValues[1] }
            return null
        }

        fun lastSegment(url: String): String = try {
            Uri.parse(url).lastPathSegment ?: ""
        } catch (_: Exception) {
            ""
        }

        /** Nom sans chemin ni caractère interdit, 120 caractères au plus. */
        fun clean(name: String): String {
            val base = name.substringAfterLast('/').substringAfterLast('\\')
                .filter { it >= ' ' && it !in "<>:\"|?*" }.trim().trimStart('.')
            return base.take(120).ifEmpty { "loco" }
        }

        /** Type du fichier : celui de son extension quand Android la connaît (sinon Téléchargements renomme le fichier
         *  pour accorder les deux), sinon celui annoncé. */
        fun mimeOf(name: String, announced: String?): String {
            val ext = name.substringAfterLast('.', "").lowercase()
            val known = if (ext.isEmpty()) null else MimeTypeMap.getSingleton().getMimeTypeFromExtension(ext)
            return known ?: announced?.takeIf { it.contains('/') } ?: "application/octet-stream"
        }

        private fun unique(dir: File, name: String): File {
            var f = File(dir, name)
            val stem = name.substringBeforeLast('.', name)
            val ext = name.substringAfterLast('.', "").let { if (it.isEmpty() || it == name) "" else ".$it" }
            var n = 1
            while (f.exists()) f = File(dir, "$stem (${n++})$ext")
            return f
        }
    }
}
