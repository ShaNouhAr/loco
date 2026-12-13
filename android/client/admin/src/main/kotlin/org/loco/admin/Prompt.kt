package org.loco.admin

import android.annotation.TargetApi
import android.app.Activity
import android.hardware.biometrics.BiometricManager
import android.hardware.biometrics.BiometricPrompt
import android.os.Build
import android.os.CancellationSignal
import javax.crypto.Cipher

/** Fenêtre d'authentification d'Android (BiometricPrompt, Android 9 et après) qui débloque une opération de la clé du
 *  coffre (Vault) : biométrie forte seulement, ou verrouillage de l'appareil seulement (Android 11 et après). */
@TargetApi(28)
object Prompt {
    /** Fermée par la personne (annulation, retour, « Saisir le mot de passe ») : rien à dire. */
    private val QUIET = setOf(
        BiometricPrompt.BIOMETRIC_ERROR_CANCELED,
        BiometricPrompt.BIOMETRIC_ERROR_USER_CANCELED,
        13,                                                    // BIOMETRIC_ERROR_NEGATIVE_BUTTON
    )

    interface Result {
        fun ok(cipher: Cipher)
        /** Abandon : message vide si la personne a simplement fermé la fenêtre. */
        fun cancelled(message: CharSequence)
    }

    fun show(activity: Activity, kind: Vault.Kind, cipher: Cipher, title: String, subtitle: String, description: String,
             negative: String, result: Result): CancellationSignal {
        val builder = BiometricPrompt.Builder(activity).setTitle(title).setSubtitle(subtitle).setDescription(description)
        if (Build.VERSION.SDK_INT >= 29) builder.setConfirmationRequired(false)
        if (kind == Vault.Kind.DEVICE && Build.VERSION.SDK_INT >= 30) {
            // Code, schéma ou mot de passe de l'appareil : Android affiche lui-même le moyen de revenir.
            builder.setAllowedAuthenticators(BiometricManager.Authenticators.DEVICE_CREDENTIAL)
        } else {
            if (Build.VERSION.SDK_INT >= 30) builder.setAllowedAuthenticators(BiometricManager.Authenticators.BIOMETRIC_STRONG)
            builder.setNegativeButton(negative, activity.mainExecutor) { _, _ -> result.cancelled("") }
        }
        val signal = CancellationSignal()
        builder.build().authenticate(BiometricPrompt.CryptoObject(cipher), signal, activity.mainExecutor,
            object : BiometricPrompt.AuthenticationCallback() {
                override fun onAuthenticationSucceeded(r: BiometricPrompt.AuthenticationResult) {
                    val unlocked = r.cryptoObject?.cipher
                    if (unlocked != null) result.ok(unlocked) else result.cancelled(activity.getString(R.string.vault_error, "crypto"))
                }

                override fun onAuthenticationError(code: Int, message: CharSequence) {
                    result.cancelled(if (code in QUIET) "" else message)
                }
            })
        return signal
    }
}
