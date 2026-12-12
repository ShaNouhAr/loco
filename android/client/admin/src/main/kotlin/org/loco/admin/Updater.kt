package org.loco.admin

import android.app.PendingIntent
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.IntentSender
import android.content.pm.PackageInfo
import android.content.pm.PackageInstaller
import android.os.Build
import android.widget.Toast
import org.json.JSONObject
import java.io.File

/** Mise à jour de l'application depuis son serveur loco : quand loco passe à une version plus récente, l'application
 *  le propose, télécharge l'APK préconfiguré de cette version (même clé de signature, vérifiée par Android) et le
 *  confie à l'installateur d'Android, qui demande la confirmation de la personne. */
object Updater {
    /** Version de loco annoncée par le serveur, ou null (injoignable, serveur trop ancien). */
    fun latest(server: String, pem: String): String? = try {
        val conn = Trust.open("$server/app/android/version", pem)
        try {
            if (conn.responseCode != 200) null
            else JSONObject(conn.inputStream.use { it.readBytes().decodeToString() }).optString("version").ifEmpty { null }
        } finally {
            conn.disconnect()
        }
    } catch (_: Exception) {
        null
    }

    /** a plus récent que b (versions « 2.230.0 ») ? */
    fun newer(a: String, b: String): Boolean {
        fun parts(v: String) = v.split('.', '-').map { it.toIntOrNull() ?: 0 } + listOf(0, 0, 0)
        val x = parts(a)
        val y = parts(b)
        for (i in 0 until 3) if (x[i] != y[i]) return x[i] > y[i]
        return false
    }

    @Suppress("DEPRECATION")
    private fun code(info: PackageInfo): Long = if (Build.VERSION.SDK_INT >= 28) info.longVersionCode else info.versionCode.toLong()

    /** Télécharge et confie la nouvelle version à Android ; null si l'installateur a pris la main, sinon le message. */
    fun install(context: Context, server: String, pem: String): String? {
        val file = File(context.cacheDir, "loco-admin-update.apk")
        try {
            val conn = Trust.open("$server/app/android/loco-admin.apk", pem)
            conn.readTimeout = 120000
            try {
                if (conn.responseCode != 200) return context.getString(R.string.update_failed_download)
                conn.inputStream.use { input -> file.outputStream().use { input.copyTo(it, 1 shl 16) } }
            } finally {
                conn.disconnect()
            }
            val pm = context.packageManager
            val archive = pm.getPackageArchiveInfo(file.path, 0)
            val self = pm.getPackageInfo(context.packageName, 0)
            if (archive == null || archive.packageName != context.packageName || code(archive) <= code(self))
                return context.getString(R.string.update_failed_invalid)
            val installer = pm.packageInstaller
            val params = PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL)
            params.setAppPackageName(context.packageName)
            params.setSize(file.length())
            if (Build.VERSION.SDK_INT >= 31) params.setRequireUserAction(PackageInstaller.SessionParams.USER_ACTION_NOT_REQUIRED)
            val session = installer.createSession(params)
            installer.openSession(session).use { s ->
                file.inputStream().use { input ->
                    s.openWrite("base.apk", 0, file.length()).use { out -> input.copyTo(out, 1 shl 16); s.fsync(out) }
                }
                s.commit(UpdateReceiver.sender(context, session))
            }
            return null
        } catch (e: Exception) {
            return context.getString(R.string.update_failed, e.message ?: e.javaClass.simpleName)
        } finally {
            file.delete()
        }
    }
}

/** Réponse d'Android à la mise à jour : sa fenêtre de confirmation s'ouvre ; un échec est dit (l'annulation non). */
class UpdateReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        when (val status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, PackageInstaller.STATUS_FAILURE)) {
            PackageInstaller.STATUS_PENDING_USER_ACTION -> {
                @Suppress("DEPRECATION")
                val confirm = intent.getParcelableExtra<Intent>(Intent.EXTRA_INTENT) ?: return
                try {
                    context.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                } catch (_: Exception) {
                    Toast.makeText(context, context.getString(R.string.update_failed, "confirmation"), Toast.LENGTH_LONG).show()
                }
            }
            PackageInstaller.STATUS_SUCCESS, PackageInstaller.STATUS_FAILURE_ABORTED -> {}
            else -> {
                val message = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE) ?: status.toString()
                Toast.makeText(context, context.getString(R.string.update_failed, message), Toast.LENGTH_LONG).show()
            }
        }
    }

    companion object {
        private const val ACTION = "org.loco.admin.UPDATE_STATUS"

        fun sender(context: Context, session: Int): IntentSender {
            val i = Intent(context, UpdateReceiver::class.java).setAction(ACTION)
            // Modifiable : Android y ajoute l'état de l'installation. Intention explicite, vers ce seul récepteur.
            val flags = PendingIntent.FLAG_UPDATE_CURRENT or (if (Build.VERSION.SDK_INT >= 31) PendingIntent.FLAG_MUTABLE else 0)
            return PendingIntent.getBroadcast(context, session, i, flags).intentSender
        }
    }
}
