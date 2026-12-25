package com.example.brady_mobile

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import androidx.core.app.ActivityCompat
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import io.flutter.embedding.android.FlutterActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

class MainActivity : FlutterActivity() {
    private val prefsChannelName = "com.example.brady_mobile/prefs"
    private val notifyChannelName = "com.example.brady_mobile/notifications"
    private val reminderChannelId = "brady_reminders"
    private val keystoreAlias = "brady_api_token_aes_gcm"
    private val encPrefix = "enc:v1:"

    private fun getOrCreateTokenKey(): SecretKey {
        val ks = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        val existing = ks.getKey(keystoreAlias, null)
        if (existing is SecretKey) return existing
        val gen = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, "AndroidKeyStore")
        val spec = KeyGenParameterSpec.Builder(
            keystoreAlias,
            KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
        )
            .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
            .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
            .setKeySize(256)
            .build()
        gen.init(spec)
        return gen.generateKey()
    }

    private fun encryptSecret(plain: String): String {
        if (plain.isEmpty()) return ""
        return try {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, getOrCreateTokenKey())
            val iv = cipher.iv
            val ct = cipher.doFinal(plain.toByteArray(Charsets.UTF_8))
            val combined = ByteArray(iv.size + ct.size)
            System.arraycopy(iv, 0, combined, 0, iv.size)
            System.arraycopy(ct, 0, combined, iv.size, ct.size)
            encPrefix + Base64.encodeToString(combined, Base64.NO_WRAP)
        } catch (_: Exception) {
            ""
        }
    }

    private fun decryptSecret(stored: String?): String? {
        if (stored.isNullOrEmpty()) return stored
        if (!stored.startsWith(encPrefix)) return stored
        return try {
            val raw = Base64.decode(stored.removePrefix(encPrefix), Base64.NO_WRAP)
            if (raw.size <= 12) return null
            val iv = raw.copyOfRange(0, 12)
            val ct = raw.copyOfRange(12, raw.size)
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, getOrCreateTokenKey(), GCMParameterSpec(128, iv))
            String(cipher.doFinal(ct), Charsets.UTF_8)
        } catch (_: Exception) {
            null
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        ensureNotificationChannel()
    }

    private fun ensureNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val mgr = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
            val existing = mgr.getNotificationChannel(reminderChannelId)
            if (existing == null) {
                val channel = NotificationChannel(
                    reminderChannelId,
                    "Brady Reminders",
                    NotificationManager.IMPORTANCE_HIGH,
                ).apply {
                    description = "Alerts when Brady scheduled reminders are due"
                    enableVibration(true)
                }
                mgr.createNotificationChannel(channel)
            }
        }
    }

    private fun requestPostNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                ActivityCompat.requestPermissions(
                    this,
                    arrayOf(Manifest.permission.POST_NOTIFICATIONS),
                    1007,
                )
            }
        }
    }

    private fun showReminderNotification(id: Int, title: String, body: String, unreadCount: Int): Boolean {
        ensureNotificationChannel()
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                return false
            }
        }
        val intent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP
            putExtra("open_tab", "reminders")
        }
        val piFlags = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        } else {
            PendingIntent.FLAG_UPDATE_CURRENT
        }
        val pendingIntent = PendingIntent.getActivity(this, id, intent, piFlags)
        val badgeTitle = if (unreadCount > 1) "$title ($unreadCount due)" else title
        val notif = NotificationCompat.Builder(this, reminderChannelId)
            .setSmallIcon(R.mipmap.ic_launcher)
            .setContentTitle(badgeTitle)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_REMINDER)
            .setAutoCancel(true)
            .setNumber(unreadCount.coerceAtLeast(1))
            .setContentIntent(pendingIntent)
            .build()
        val mgr = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        mgr.notify(if (id > 0) id else 9001, notif)
        return true
    }

    override fun configureFlutterEngine(flutterEngine: FlutterEngine) {
        super.configureFlutterEngine(flutterEngine)
        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, prefsChannelName)
            .setMethodCallHandler { call, result ->
                val prefs = getSharedPreferences("brady_prefs", Context.MODE_PRIVATE)
                when (call.method) {
                    "loadConnection" -> {
                        val rawTok = prefs.getString("api_token_enc", null)
                            ?: prefs.getString("api_token", null)
                        val token = decryptSecret(rawTok)
                        // Transparently migrate legacy plaintext token into Android Keystore AES-GCM
                        if (!rawTok.isNullOrEmpty() && !rawTok.startsWith(encPrefix) && !token.isNullOrEmpty()) {
                            val encrypted = encryptSecret(token)
                            if (encrypted.isNotEmpty()) {
                                prefs.edit()
                                    .putString("api_token_enc", encrypted)
                                    .remove("api_token")
                                    .apply()
                            }
                        }
                        result.success(
                            mapOf(
                                "baseUrl" to prefs.getString("base_url", null),
                                "apiToken" to token,
                                "encrypted" to true,
                            )
                        )
                    }
                    "saveConnection" -> {
                        val baseUrl = call.argument<String>("baseUrl") ?: ""
                        val apiToken = call.argument<String>("apiToken") ?: ""
                        val editor = prefs.edit().putString("base_url", baseUrl)
                        if (apiToken.isEmpty()) {
                            editor.remove("api_token_enc").remove("api_token")
                        } else {
                            val encrypted = encryptSecret(apiToken)
                            if (encrypted.isNotEmpty()) {
                                editor.putString("api_token_enc", encrypted).remove("api_token")
                            } else {
                                result.error("KEYSTORE_ERROR", "Could not encrypt API token with Android Keystore.", null)
                                return@setMethodCallHandler
                            }
                        }
                        editor.apply()
                        result.success(true)
                    }
                    else -> result.notImplemented()
                }
            }

        MethodChannel(flutterEngine.dartExecutor.binaryMessenger, notifyChannelName)
            .setMethodCallHandler { call, result ->
                when (call.method) {
                    "requestPermission" -> {
                        requestPostNotificationPermissionIfNeeded()
                        result.success(true)
                    }
                    "showReminderNotification" -> {
                        val id = call.argument<Int>("id") ?: 9001
                        val title = call.argument<String>("title") ?: "Brady Reminder"
                        val body = call.argument<String>("body") ?: ""
                        val unreadCount = call.argument<Int>("unreadCount") ?: 1
                        result.success(showReminderNotification(id, title, body, unreadCount))
                    }
                    else -> result.notImplemented()
                }
            }
    }
}
