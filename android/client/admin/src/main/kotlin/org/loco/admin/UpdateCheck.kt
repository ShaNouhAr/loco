package org.loco.admin

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.os.Build
import kotlin.concurrent.thread

/** Mise à jour proposée hors de l'application : toutes les quelques heures, Android lance cette tâche, qui demande à
 *  loco sa version ; plus récente que l'application, une notification la propose (une fois par version). La toucher
 *  ouvre l'application, qui télécharge la mise à jour et la confie à Android (sa confirmation reste demandée).
 *  Dans l'application, c'est le portail qui la propose (note en haut des pages, d'après la version que l'application
 *  annonce dans son User-Agent). */
class UpdateCheck : JobService() {
    override fun onStartJob(params: JobParameters): Boolean {
        thread(name = "loco-update-job") {
            try {
                check(applicationContext)
            } finally {
                jobFinished(params, false)
            }
        }
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean = true

    companion object {
        private const val JOB = 1
        private const val CHANNEL = "updates"
        private const val NOTIFICATION = 1
        private const val EVERY_MS = 4 * 3600_000L
        /** Intention de la notification : MainActivity lance la mise à jour. */
        const val ACTION_UPDATE = "org.loco.admin.UPDATE"

        /** Programme la tâche (une seule, gardée après un redémarrage), sans repartir de zéro si elle l'est déjà. */
        fun schedule(context: Context) {
            // Jamais au point d'empêcher l'application de s'ouvrir : sans tâche, le portail propose toujours la mise à jour.
            try {
                val scheduler = context.getSystemService(JobScheduler::class.java) ?: return
                if (scheduler.getPendingJob(JOB) != null) return
                scheduler.schedule(JobInfo.Builder(JOB, ComponentName(context, UpdateCheck::class.java))
                    .setPeriodic(EVERY_MS)
                    .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                    .setPersisted(true)
                    .build())
            } catch (e: Exception) {
                android.util.Log.w("loco-admin", "vérification des mises à jour non programmée : ${e.javaClass.simpleName}")
            }
        }

        private fun check(context: Context) {
            if (MainActivity.inFront) return                  // ouverte : le portail le dit déjà, dans la page
            val config = Config(context)
            if (!config.configured) return
            val latest = config.servers.indices.asSequence()
                .map { (config.current + it) % config.servers.size }
                .mapNotNull { Updater.latest(config.servers[it], config.caPem) }
                .firstOrNull() ?: return
            if (!Updater.newer(latest, BuildConfig.VERSION_NAME) || !wanted(context)) return
            val prefs = context.getSharedPreferences("loco-admin-update", Context.MODE_PRIVATE)
            if (prefs.getString("notified", "") == latest) return
            if (notify(context, latest)) prefs.edit().putString("notified", latest).apply()
        }

        /** Notification de la mise à jour ; false si Android ne permet pas d'en afficher (autorisation refusée). */
        private fun notify(context: Context, version: String): Boolean {
            val manager = context.getSystemService(NotificationManager::class.java) ?: return false
            if (Build.VERSION.SDK_INT >= 24 && !manager.areNotificationsEnabled()) return false
            if (Build.VERSION.SDK_INT >= 26) {
                val channel = NotificationChannel(CHANNEL, context.getString(R.string.notify_channel), NotificationManager.IMPORTANCE_DEFAULT)
                channel.description = context.getString(R.string.notify_channel_desc)
                manager.createNotificationChannel(channel)
            }
            val open = Intent(context, MainActivity::class.java).setAction(ACTION_UPDATE)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP)
            val tap = PendingIntent.getActivity(context, 0, open, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
            manager.notify(NOTIFICATION, Notification.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.ic_stat_loco)
                .setContentTitle(context.getString(R.string.notify_title))
                .setContentText(context.getString(R.string.notify_text, version))
                .setContentIntent(tap)
                .setAutoCancel(true)
                .build())
            return true
        }

        /** Notifier les mises à jour (paramètres de l'application ; oui par défaut). */
        fun wanted(context: Context) =
            context.getSharedPreferences("loco-admin-update", Context.MODE_PRIVATE).getBoolean("notify", true)

        fun want(context: Context, on: Boolean) =
            context.getSharedPreferences("loco-admin-update", Context.MODE_PRIVATE).edit().putBoolean("notify", on).apply()

        /** Mise à jour lancée : la notification n'a plus lieu d'être. */
        fun clear(context: Context) {
            context.getSystemService(NotificationManager::class.java)?.cancel(NOTIFICATION)
        }

        /** Au démarrage : la version notifiée est installée (ou plus aucune n'est attendue), la notification part. */
        fun clearIfInstalled(context: Context) {
            val notified = context.getSharedPreferences("loco-admin-update", Context.MODE_PRIVATE).getString("notified", "") ?: ""
            if (notified.isEmpty() || !Updater.newer(notified, BuildConfig.VERSION_NAME)) clear(context)
        }
    }
}
