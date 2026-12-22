package org.loco.agent

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.provider.Settings

/**
 * Contrôle à distance (service d'accessibilité [InputService]) gardé en marche. Android, ou l'optimiseur de batterie du
 * fabricant (Honor, Huawei, Xiaomi…), le coupe parfois. Appareil géré par adb (appairé avec loco, qui a alors donné à
 * l'application le droit d'écrire les réglages sécurisés) : l'application le rallume seule avant chaque contact. Sinon,
 * s'il était en marche, une notification le dit une fois et ouvre l'application. Rien s'il n'a jamais été activé.
 */
object ControlKeeper {
    private const val CHANNEL = "control_off"
    private const val NOTIF = 3

    private fun me(context: Context) = ComponentName(context, InputService::class.java)

    private fun services(context: Context): List<String> =
        (Settings.Secure.getString(context.contentResolver, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES) ?: "")
            .split(':').filter { it.isNotBlank() && it != "null" }

    private fun isMe(context: Context, name: String) =
        name.equals(me(context).flattenToString(), true) || name.equals(me(context).flattenToShortString(), true)

    /** Le service d'accessibilité de loco est activé dans les réglages d'Android. */
    fun enabled(context: Context): Boolean = try {
        services(context).any { isMe(context, it) }
    } catch (_: Exception) {
        false
    }

    private fun canWrite(context: Context) =
        context.checkSelfPermission("android.permission.WRITE_SECURE_SETTINGS") == PackageManager.PERMISSION_GRANTED

    /** Avant chaque contact : vrai si le contrôle à distance est en marche (ou vient d'être rallumé). */
    fun ensure(context: Context, store: Store): Boolean {
        if (enabled(context)) {
            store.controlWasOn = true
            cancel(context)
            return true
        }
        if (store.adbManaged && canWrite(context) && enable(context)) {
            store.controlWasOn = true
            cancel(context)
            android.util.Log.i("loco", "contrôle à distance coupé par le système : rallumé (appareil géré par adb)")
            return true
        }
        if (store.controlWasOn) {
            store.controlWasOn = false                   // une seule alerte, jusqu'à ce qu'il soit de nouveau en marche
            notifyOff(context)
        }
        return false
    }

    private fun enable(context: Context): Boolean = try {
        val cr = context.contentResolver
        val others = services(context).filterNot { isMe(context, it) }
        Settings.Secure.putString(cr, Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES, (others + me(context).flattenToString()).joinToString(":"))
        Settings.Secure.putInt(cr, Settings.Secure.ACCESSIBILITY_ENABLED, 1)
        enabled(context)
    } catch (_: Exception) {
        false
    }

    private fun notifyOff(context: Context) {
        shown = true
        val nm = context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (Build.VERSION.SDK_INT >= 26) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, context.getString(R.string.control_off_channel),
                NotificationManager.IMPORTANCE_DEFAULT))
        }
        val open = PendingIntent.getActivity(context, 3, Intent(context, MainActivity::class.java), PendingIntent.FLAG_IMMUTABLE)
        val builder = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(context, CHANNEL) else @Suppress("DEPRECATION") Notification.Builder(context)
        try {
            nm.notify(NOTIF, builder
                .setContentTitle(context.getString(R.string.control_off_title))
                .setContentText(context.getString(R.string.control_off_text))
                .setStyle(Notification.BigTextStyle().bigText(context.getString(R.string.control_off_text)))
                .setSmallIcon(R.drawable.ic_stat_loco)
                .setContentIntent(open)
                .setAutoCancel(true)
                .build())
        } catch (_: Exception) {
        }
    }

    private var shown = true          // alerte peut-être affichée (l'application a pu redémarrer depuis) : à retirer une fois

    private fun cancel(context: Context) {
        if (!shown) return
        shown = false
        try { (context.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(NOTIF) } catch (_: Exception) {}
    }
}
