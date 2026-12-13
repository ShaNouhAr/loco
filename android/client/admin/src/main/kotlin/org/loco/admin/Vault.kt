package org.loco.admin

import android.app.KeyguardManager
import android.content.Context
import android.hardware.biometrics.BiometricManager
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyPermanentlyInvalidatedException
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONArray
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

/** Mot de passe de loco enregistré dans l'application, pour se connecter par biométrie.
 *
 *  Il est chiffré (AES-GCM) par une clé du magasin de clés d'Android qui ne sert qu'après une authentification de la
 *  personne, à chaque usage : biométrie « forte » (empreinte, ou visage qu'Android juge sûr) ; sur un appareil sans
 *  biométrie sûre, son verrouillage (code, schéma ou mot de passe, Android 11 et après). Une empreinte ajoutée ou
 *  retirée rend la clé inutilisable (quelqu'un qui connaît le code de l'appareil ne peut pas ajouter la sienne pour
 *  ouvrir le mot de passe) : il est alors oublié. Le mot de passe ne sort jamais de l'application, sauf vers le
 *  formulaire de connexion du serveur qui l'a vu enregistrer ; l'application n'est pas sauvegardée (allowBackup).
 *
 *  Un seul compte, lié au serveur configuré (ses adresses). Deux alias de clé alternent : enregistrer un nouveau mot
 *  de passe crée l'autre clé, et l'ancienne ne part qu'une fois le nouveau confirmé (une annulation ne perd rien). */
class Vault(context: Context) {
    enum class Kind(val key: String) { BIOMETRIC("biometric"), DEVICE("device") }

    /** Mot de passe enregistré : pour quel compte, ouvert comment, et pour quelles adresses du serveur (hôte:port). */
    class Entry(val user: String, val kind: Kind, val origins: Set<String>)

    /** Chiffrement en attente de l'authentification de la personne (BiometricPrompt), avec la clé neuve qu'il utilise. */
    class Sealing(val cipher: Cipher, val kind: Kind, internal val alias: String)

    /** La clé ne sert plus : biométrie de l'appareil changée, ou verrouillage retiré. Le mot de passe est oublié. */
    class Invalidated : Exception()

    private val app = context.applicationContext
    private val prefs = app.getSharedPreferences("loco-admin-vault", Context.MODE_PRIVATE)

    fun entry(): Entry? {
        val user = prefs.getString("user", null) ?: return null
        if (prefs.getString("data", null).isNullOrEmpty()) return null
        val kind = Kind.values().firstOrNull { it.key == prefs.getString("kind", "") } ?: return null
        val origins = try {
            JSONArray(prefs.getString("origins", "[]")).let { a -> (0 until a.length()).map { a.getString(it) }.toSet() }
        } catch (_: Exception) {
            emptySet()
        }
        return Entry(user, kind, origins)
    }

    /** Le mot de passe enregistré, s'il vaut pour cette adresse (« hôte:port », voir Config.origin). */
    fun usable(origin: String?): Entry? = entry()?.takeIf { origin != null && origin in it.origins }

    /** La personne a choisi « Ne plus proposer » : plus d'offre après une connexion, jusqu'à ce qu'elle le redemande. */
    var declined: Boolean
        get() = prefs.getBoolean("declined", false)
        set(v) { prefs.edit().putBoolean("declined", v).apply() }

    /** « Activer » (paramètres ou présentation) : le prochain mot de passe accepté est enregistré sans le redemander. */
    var enroll: Boolean
        get() = prefs.getBoolean("enroll", false)
        set(v) { prefs.edit().putBoolean("enroll", v).apply() }

    /** La présentation de la connexion biométrique a été faite (une seule fois). */
    var introduced: Boolean
        get() = prefs.getBoolean("introduced", false)
        set(v) { prefs.edit().putBoolean("introduced", v).apply() }

    /** Pourquoi l'appareil ne permet pas l'enregistrement : « android » (Android 8), « lock » (ni biométrie sûre, ni,
     *  avant Android 11, d'autre moyen). null s'il le permet. */
    fun unavailableReason(): String? = when {
        Build.VERSION.SDK_INT < 28 -> "android"
        capability() == null -> "lock"
        else -> null
    }

    /** Ce que l'appareil permet maintenant : biométrie forte, sinon (Android 11+) son verrouillage, sinon rien. */
    fun capability(): Kind? {
        if (Build.VERSION.SDK_INT < 28) return null
        val keyguard = app.getSystemService(KeyguardManager::class.java) ?: return null
        if (!keyguard.isDeviceSecure) return null
        return when {
            Build.VERSION.SDK_INT >= 30 -> {
                val manager = app.getSystemService(BiometricManager::class.java)
                val strong = manager?.canAuthenticate(BiometricManager.Authenticators.BIOMETRIC_STRONG) == BiometricManager.BIOMETRIC_SUCCESS
                if (strong) Kind.BIOMETRIC else Kind.DEVICE
            }
            Build.VERSION.SDK_INT == 29 -> {
                @Suppress("DEPRECATION")
                val ok = app.getSystemService(BiometricManager::class.java)?.canAuthenticate() == BiometricManager.BIOMETRIC_SUCCESS
                if (ok) Kind.BIOMETRIC else null
            }
            else -> {
                @Suppress("DEPRECATION")
                val fingerprints = app.getSystemService(android.hardware.fingerprint.FingerprintManager::class.java)
                @Suppress("DEPRECATION")
                if (fingerprints != null && fingerprints.isHardwareDetected && fingerprints.hasEnrolledFingerprints()) Kind.BIOMETRIC else null
            }
        }
    }

    private fun keystore(): KeyStore = KeyStore.getInstance(STORE).apply { load(null) }

    /** Clé neuve sous l'alias libre, à débloquer à chaque usage. */
    fun seal(kind: Kind): Sealing {
        val alias = if (prefs.getString("alias", ALIASES[0]) == ALIASES[0]) ALIASES[1] else ALIASES[0]
        val store = keystore()
        if (store.containsAlias(alias)) store.deleteEntry(alias)
        val spec = KeyGenParameterSpec.Builder(alias, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .setUserAuthenticationRequired(true)
            .setInvalidatedByBiometricEnrollment(kind == Kind.BIOMETRIC)
        if (Build.VERSION.SDK_INT >= 30) {
            spec.setUserAuthenticationParameters(0,
                if (kind == Kind.BIOMETRIC) KeyProperties.AUTH_BIOMETRIC_STRONG else KeyProperties.AUTH_DEVICE_CREDENTIAL)
        }
        val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, STORE)
        generator.init(spec.build())
        val cipher = Cipher.getInstance(TRANSFORMATION)
        cipher.init(Cipher.ENCRYPT_MODE, generator.generateKey())
        return Sealing(cipher, kind, alias)
    }

    /** Clé neuve abandonnée (personne qui annule) : l'ancien mot de passe enregistré reste. */
    fun abandon(sealing: Sealing) {
        if (prefs.getString("alias", null) != sealing.alias) {
            try { keystore().deleteEntry(sealing.alias) } catch (_: Exception) {}
        }
    }

    /** Chiffre et garde le mot de passe, une fois la personne authentifiée (le chiffrement est alors autorisé). */
    fun store(sealing: Sealing, user: String, password: String, origins: Set<String>) {
        val cipher = sealing.cipher
        cipher.updateAAD(user.toByteArray(Charsets.UTF_8))       // le compte fait partie du message authentifié
        val data = cipher.doFinal(password.toByteArray(Charsets.UTF_8))
        val previous = prefs.getString("alias", null)
        prefs.edit()
            .putString("user", user)
            .putString("kind", sealing.kind.key)
            .putString("alias", sealing.alias)
            .putString("iv", Base64.encodeToString(cipher.iv, Base64.NO_WRAP))
            .putString("data", Base64.encodeToString(data, Base64.NO_WRAP))
            .putString("origins", JSONArray(origins.toList()).toString())
            .putBoolean("declined", false)
            .putBoolean("enroll", false)
            .commit()
        if (previous != null && previous != sealing.alias) {
            try { keystore().deleteEntry(previous) } catch (_: Exception) {}
        }
    }

    /** Déchiffrement prêt à être débloqué par la personne. Invalidated si la clé ne sert plus (le mot de passe est
     *  alors oublié) ; null s'il n'y a rien d'enregistré. */
    fun open(): Cipher? {
        entry() ?: return null
        val alias = prefs.getString("alias", null)
        val iv = Base64.decode(prefs.getString("iv", "") ?: "", Base64.NO_WRAP)
        val key = alias?.let { keystore().getKey(it, null) as? SecretKey }
        if (key == null || iv.isEmpty()) {
            forget()
            throw Invalidated()
        }
        val cipher = Cipher.getInstance(TRANSFORMATION)
        try {
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv))
        } catch (_: KeyPermanentlyInvalidatedException) {
            forget()
            throw Invalidated()
        }
        return cipher
    }

    /** Le mot de passe, une fois la personne authentifiée. Un contenu altéré (ou un autre compte) : oublié. */
    fun reveal(cipher: Cipher, user: String): String {
        val data = Base64.decode(prefs.getString("data", "") ?: "", Base64.NO_WRAP)
        return try {
            cipher.updateAAD(user.toByteArray(Charsets.UTF_8))
            String(cipher.doFinal(data), Charsets.UTF_8)
        } catch (e: javax.crypto.AEADBadTagException) {
            forget()
            throw Invalidated()
        }
    }

    /** Oublie le mot de passe et ses clés (le choix « Ne plus proposer » reste). */
    fun forget() {
        prefs.edit().remove("user").remove("kind").remove("alias").remove("iv").remove("data").remove("origins").commit()
        try {
            val store = keystore()
            ALIASES.forEach { if (store.containsAlias(it)) store.deleteEntry(it) }
        } catch (_: Exception) {}
    }

    /** Le serveur configuré change : un mot de passe enregistré pour un autre serveur est oublié. */
    fun keepOnly(origins: Set<String>) {
        val entry = entry() ?: return
        if (entry.origins.none { it in origins }) forget()
    }

    companion object {
        private const val STORE = "AndroidKeyStore"
        private const val TRANSFORMATION = "AES/GCM/NoPadding"
        private val ALIASES = listOf("loco-admin-login-a", "loco-admin-login-b")
    }
}
