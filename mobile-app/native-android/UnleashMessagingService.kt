package com.unleash.mobile

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.os.Build
import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage

/**
 * Handles high-priority Firebase Cloud Messaging (FCM) data pushes so Unleash
 * can ring the phone or deliver urgent messages even when the app is completely
 * swiped away or killed.
 */
class UnleashMessagingService : FirebaseMessagingService() {

  companion object {
    const val PREFS_NAME = "unleash_fcm"
    const val KEY_FCM_TOKEN = "fcm_token"
    const val CHANNEL_MESSAGES = "unleash_messages"
    private const val NOTIF_ID_BASE = 9200

    @Volatile var tokenListener: ((token: String) -> Unit)? = null

    fun getCachedToken(ctx: Context): String? {
      return try {
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
          .getString(KEY_FCM_TOKEN, null)
          ?.takeIf { it.isNotBlank() }
      } catch (_: Throwable) {
        null
      }
    }

    fun cacheToken(ctx: Context, token: String) {
      try {
        ctx.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
          .edit()
          .putString(KEY_FCM_TOKEN, token)
          .apply()
      } catch (_: Throwable) {
        // ignore
      }
    }
  }

  override fun onNewToken(token: String) {
    super.onNewToken(token)
    cacheToken(applicationContext, token)
    try {
      tokenListener?.invoke(token)
    } catch (_: Throwable) {
      // JS bridge may not be running in background; cached token will be sent on next launch.
    }
  }

  override fun onMessageReceived(remoteMessage: RemoteMessage) {
    super.onMessageReceived(remoteMessage)
    val data = remoteMessage.data
    val kind = (data["kind"] ?: remoteMessage.notification?.let { "message" } ?: "message").lowercase()
    val eventId = data["event_id"] ?: "fcm_${System.currentTimeMillis()}"
    val title = data["title"] ?: remoteMessage.notification?.title ?: if (kind == "call") "Unleash Call" else "Unleash"
    val body = data["body"] ?: remoteMessage.notification?.body ?: ""

    if (kind == "call") {
      // High-priority FCM data message grants Android 12+/14+ temporary exemption
      // to wake the incoming CallStyle service even from a killed app state.
      UnleashCallService.startIncoming(applicationContext, eventId, title, body)
      return
    }

    showMessageNotification(eventId, title, body)
  }

  private fun showMessageNotification(eventId: String, title: String, body: String) {
    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as? NotificationManager ?: return
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      val ch = NotificationChannel(
        CHANNEL_MESSAGES,
        "Unleash Messages",
        NotificationManager.IMPORTANCE_HIGH
      ).apply {
        description = "Urgent alerts and messages from your Unleash laptop agent"
        enableLights(true)
        lightColor = Color.WHITE
        enableVibration(true)
      }
      nm.createNotificationChannel(ch)
    }

    val openIntent = Intent(this, MainActivity::class.java).apply {
      flags = Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP
      putExtra("event_id", eventId)
    }
    val pi = PendingIntent.getActivity(
      this,
      eventId.hashCode(),
      openIntent,
      PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
    )

    val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      Notification.Builder(this, CHANNEL_MESSAGES)
    } else {
      @Suppress("DEPRECATION")
      Notification.Builder(this)
    }

    val notif = builder
      .setSmallIcon(R.mipmap.ic_launcher)
      .setContentTitle(title)
      .setContentText(body)
      .setStyle(Notification.BigTextStyle().bigText(body))
      .setAutoCancel(true)
      .setContentIntent(pi)
      .build()

    nm.notify(NOTIF_ID_BASE + (eventId.hashCode() and 0xFF), notif)
  }
}
