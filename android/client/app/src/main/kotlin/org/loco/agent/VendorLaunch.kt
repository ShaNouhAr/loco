package org.loco.agent

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Build
import android.provider.Settings

/**
 * Honor et Huawei : leur gestionnaire d'énergie arrête l'application écran verrouillé, même quand Android la dispense
 * d'optimisation de la batterie — loco ne répond plus (terminal, écran, fichiers) jusqu'à ce qu'on rouvre l'application.
 * Seul le réglage « Lancement des applications » du fabricant l'empêche, et aucune application ne peut le régler pour
 * elle-même : on ouvre le bon écran et on dit quoi faire. Repli : la fiche de l'application dans les réglages.
 */
object VendorLaunch {
    fun needed(): Boolean = Build.MANUFACTURER.lowercase() in setOf("honor", "huawei")

    private val screens = listOf(
        ComponentName("com.hihonor.systemmanager", "com.hihonor.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
        ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity"),
        ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.optimize.process.ProtectActivity"),
    )

    fun open(context: Context) {
        for (screen in screens) {
            try {
                context.startActivity(Intent().setComponent(screen).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
                return
            } catch (_: Exception) {
            }
        }
        try {
            context.startActivity(Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS, Uri.parse("package:" + context.packageName))
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
        } catch (_: Exception) {
        }
    }
}
