package org.loco.admin

import android.content.Context
import org.json.JSONObject
import java.io.RandomAccessFile

/** Réglages que loco grave dans l'APK téléchargé depuis son portail (route /app/android/loco-admin.apk) : les adresses
 *  du serveur et son autorité. Ils sont posés dans le « bloc de signature » de l'APK, sans toucher à sa signature (voir
 *  portal/loco/apksign.py) ; l'APK générique (publié sur GitHub) n'en a pas, et l'application demande l'adresse. */
class Stamp(val servers: List<String>, val caPem: String, val digest: String)

object Stamps {
    private const val LOCO_ID = 0x6C6F636FL                       // « loco »
    private val MAGIC = "APK Sig Block 42".toByteArray(Charsets.US_ASCII)

    fun read(context: Context): Stamp? = try {
        RandomAccessFile(context.applicationInfo.sourceDir, "r").use { locoBlock(it) }?.let { parse(it) }
    } catch (_: Exception) {
        null
    }

    /** Le tampon est refusé s'il est incohérent : adresses autres que https, ou autorité qui n'est pas celle de
     *  l'empreinte annoncée (APK abîmé ou modifié en route). */
    fun parse(raw: ByteArray): Stamp? {
        val o = JSONObject(String(raw, Charsets.UTF_8))
        val list = o.optJSONArray("servers")
        val servers = (if (list == null) listOf(o.optString("server")) else (0 until list.length()).map { list.optString(it) })
            .map { it.trimEnd('/') }.filter { it.startsWith("https://") && Config.origin(it) != null }.distinct().take(4)
        if (servers.isEmpty()) return null
        val pem = o.optString("pem")
        val ca = o.optString("ca")
        if (pem.isEmpty() != ca.isEmpty()) return null
        if (ca.isNotEmpty() && !Trust.fingerprintOfFirst(pem).equals(ca, ignoreCase = true)) return null
        return Stamp(servers, pem, Trust.sha256(raw))
    }

    /** Valeur de la paire loco du bloc de signature de l'APK, ou null. Même lecture que apksign.py (et que l'agent). */
    private fun locoBlock(f: RandomAccessFile): ByteArray? {
        val len = f.length()
        // EOCD : signature « PK\x05\x06 » cherchée depuis la fin (nos APK n'ont pas de commentaire ZIP).
        val scan = minOf(len, 22L + 0xFFFF).toInt()
        val tail = ByteArray(scan)
        f.seek(len - scan); f.readFully(tail)
        var eocd = tail.size - 22
        while (eocd >= 0 && !(tail[eocd] == 0x50.toByte() && tail[eocd + 1] == 0x4b.toByte() &&
                    tail[eocd + 2] == 0x05.toByte() && tail[eocd + 3] == 0x06.toByte())) eocd--
        if (eocd < 0) return null
        val cdOff = u32(tail, eocd + 16)
        if (cdOff < 24 || cdOff > len) return null
        val magic = ByteArray(16); f.seek(cdOff - 16); f.readFully(magic)
        if (!magic.contentEquals(MAGIC)) return null
        val sizeBuf = ByteArray(8); f.seek(cdOff - 24); f.readFully(sizeBuf)
        val blockStart = cdOff - 8 - u64(sizeBuf, 0)
        if (blockStart < 0) return null
        var pos = blockStart + 8
        val end = cdOff - 24
        while (pos < end) {
            val lb = ByteArray(8); f.seek(pos); f.readFully(lb)
            val length = u64(lb, 0)
            if (length < 4 || pos + 8 + length > end) return null
            val idb = ByteArray(4); f.seek(pos + 8); f.readFully(idb)
            if (u32(idb, 0) == LOCO_ID) {
                if (length - 4 > 256 * 1024) return null
                val value = ByteArray((length - 4).toInt()); f.seek(pos + 12); f.readFully(value)
                return value
            }
            pos += 8 + length
        }
        return null
    }

    private fun u32(b: ByteArray, o: Int): Long =
        (b[o].toLong() and 0xFF) or ((b[o + 1].toLong() and 0xFF) shl 8) or
        ((b[o + 2].toLong() and 0xFF) shl 16) or ((b[o + 3].toLong() and 0xFF) shl 24)

    private fun u64(b: ByteArray, o: Int): Long {
        var v = 0L; for (k in 7 downTo 0) v = (v shl 8) or (b[o + k].toLong() and 0xFF); return v
    }
}
