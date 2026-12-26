package com.unleash.mobile

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.facebook.react.bridge.Arguments
import com.facebook.react.bridge.Promise
import com.facebook.react.bridge.ReactApplicationContext
import com.facebook.react.bridge.ReactContextBaseJavaModule
import com.facebook.react.bridge.ReactMethod
import com.facebook.react.modules.core.DeviceEventManagerModule
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import org.json.JSONObject
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter

class UnleashCallModule(private val reactCtx: ReactApplicationContext) :
  ReactContextBaseJavaModule(reactCtx) {

  override fun getName(): String = "UnleashCall"

  init {
    UnleashCallService.eventListener = { action, eventId ->
      emitToJs(action, eventId)
    }
    UnleashCallService.stateListener = { phase, transcript, reply ->
      emitStateToJs(phase, transcript, reply)
    }
    UnleashMessagingService.tokenListener = { token ->
      emitFcmTokenToJs(token)
    }
    installLocalCrashLogger()
  }

  private fun installLocalCrashLogger() {
    try {
      val prev = Thread.getDefaultUncaughtExceptionHandler()
      if (prev != null && prev.javaClass.name.contains("UnleashCallModule")) return
      Thread.setDefaultUncaughtExceptionHandler { thread, throwable ->
        try {
          val sw = StringWriter()
          throwable.printStackTrace(PrintWriter(sw))
          val obj = JSONObject().apply {
            put("message", (throwable.message ?: throwable.javaClass.simpleName).take(800))
            put("stack", sw.toString().take(7500))
            put("device_model", "${Build.MANUFACTURER} ${Build.MODEL}".trim())
            put("android_sdk", Build.VERSION.SDK_INT)
          }
          File(reactCtx.cacheDir, "unleash_last_crash.json").writeText(obj.toString(), Charsets.UTF_8)
        } catch (_: Throwable) {
          // Never mask original crash
        }
        prev?.uncaughtException(thread, throwable)
      }
    } catch (_: Throwable) {
      // ignore
    }
  }

  private fun emitFcmTokenToJs(token: String) {
    try {
      val map = Arguments.createMap().apply {
        putString("token", token)
      }
      reactCtx
        .getJSModule(DeviceEventManagerModule.RCTDeviceEventEmitter::class.java)
        .emit("UnleashFcmToken", map)
    } catch (_: Exception) {
      // ignore if JS isn't active
    }
  }

  private fun emitToJs(action: String, eventId: String) {
    try {
      val map = Arguments.createMap().apply {
        putString("action", action)
        putString("eventId", eventId)
      }
      reactCtx
        .getJSModule(DeviceEventManagerModule.RCTDeviceEventEmitter::class.java)
        .emit("UnleashCallAction", map)
    } catch (_: Exception) {
      UnleashCallService.pendingAction = action
      UnleashCallService.pendingEventId = eventId
    }
  }

  private fun emitStateToJs(phase: String, transcript: String, reply: String) {
    try {
      val map = Arguments.createMap().apply {
        putString("phase", phase)
        putString("transcript", transcript)
        putString("reply", reply)
      }
      reactCtx
        .getJSModule(DeviceEventManagerModule.RCTDeviceEventEmitter::class.java)
        .emit("UnleashCallState", map)
    } catch (_: Exception) {
      // JS might be paused in background — service keeps running natively!
    }
  }

  @ReactMethod
  fun addListener(eventName: String) {
    // Required for NativeEventEmitter
  }

  @ReactMethod
  fun removeListeners(count: Int) {
    // Required for NativeEventEmitter
  }

  @ReactMethod
  fun showIncomingCall(eventId: String, title: String, body: String) {
    UnleashCallService.startIncoming(reactCtx, eventId, title, body)
  }

  @ReactMethod
  fun startOngoingCall(title: String) {
    UnleashCallService.startOngoing(reactCtx, title)
  }

  @ReactMethod
  fun startLiveCall(
    title: String,
    serverUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    speakerOn: Boolean
  ) {
    UnleashCallService.startOngoing(reactCtx, title, serverUrl, token, deviceId, deviceName, speakerOn)
  }

  @ReactMethod
  fun setMicMuted(muted: Boolean) {
    UnleashCallService.micMuted = muted
  }

  @ReactMethod
  fun setSpeaker(enabled: Boolean) {
    UnleashCallService.applySpeaker(reactCtx, enabled)
  }

  @ReactMethod
  fun interruptCall() {
    UnleashCallService.requestInterrupt()
  }

  @ReactMethod
  fun sendNow() {
    UnleashCallService.requestSendNow()
  }

  @ReactMethod
  fun endCall() {
    UnleashCallService.stopAll(reactCtx)
  }

  @ReactMethod
  fun consumePendingAction(promise: Promise) {
    val act = UnleashCallService.pendingAction
    val eid = UnleashCallService.pendingEventId ?: ""
    UnleashCallService.pendingAction = null
    UnleashCallService.pendingEventId = null
    if (act.isNullOrEmpty()) {
      promise.resolve(null)
    } else {
      val map = Arguments.createMap().apply {
        putString("action", act)
        putString("eventId", eid)
      }
      promise.resolve(map)
    }
  }

  @ReactMethod
  fun getFcmToken(promise: Promise) {
    try {
      val apps = FirebaseApp.getApps(reactCtx)
      if (apps.isNullOrEmpty()) {
        promise.resolve(UnleashMessagingService.getCachedToken(reactCtx))
        return
      }
      FirebaseMessaging.getInstance().token
        .addOnSuccessListener { token ->
          if (!token.isNullOrBlank()) {
            UnleashMessagingService.cacheToken(reactCtx, token)
            promise.resolve(token)
          } else {
            promise.resolve(UnleashMessagingService.getCachedToken(reactCtx))
          }
        }
        .addOnFailureListener {
          promise.resolve(UnleashMessagingService.getCachedToken(reactCtx))
        }
    } catch (_: Throwable) {
      promise.resolve(UnleashMessagingService.getCachedToken(reactCtx))
    }
  }

  @ReactMethod
  fun consumePendingCrash(promise: Promise) {
    try {
      val f = File(reactCtx.cacheDir, "unleash_last_crash.json")
      if (!f.exists()) {
        promise.resolve(null)
        return
      }
      val raw = f.readText(Charsets.UTF_8)
      f.delete()
      val obj = JSONObject(raw)
      val map = Arguments.createMap().apply {
        putString("message", obj.optString("message", "Unknown crash"))
        putString("stack", obj.optString("stack", ""))
        putString("device_model", obj.optString("device_model", ""))
        putInt("android_sdk", obj.optInt("android_sdk", Build.VERSION.SDK_INT))
      }
      promise.resolve(map)
    } catch (_: Throwable) {
      promise.resolve(null)
    }
  }

  @ReactMethod
  fun isIgnoringBatteryOptimizations(promise: Promise) {
    try {
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) {
        promise.resolve(true)
        return
      }
      val pm = reactCtx.getSystemService(android.content.Context.POWER_SERVICE) as? PowerManager
      promise.resolve(pm?.isIgnoringBatteryOptimizations(reactCtx.packageName) ?: false)
    } catch (_: Throwable) {
      promise.resolve(false)
    }
  }

  @ReactMethod
  fun requestIgnoreBatteryOptimizations() {
    try {
      if (Build.VERSION.SDK_INT < Build.VERSION_CODES.M) return
      val pm = reactCtx.getSystemService(android.content.Context.POWER_SERVICE) as? PowerManager
      if (pm?.isIgnoringBatteryOptimizations(reactCtx.packageName) == true) return
      val intent = Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS).apply {
        data = Uri.parse("package:${reactCtx.packageName}")
        flags = Intent.FLAG_ACTIVITY_NEW_TASK
      }
      reactCtx.startActivity(intent)
    } catch (_: Throwable) {
      // Fallback: open general battery optimization list
      try {
        val fallback = Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS).apply {
          flags = Intent.FLAG_ACTIVITY_NEW_TASK
        }
        reactCtx.startActivity(fallback)
      } catch (_: Throwable) {}
    }
  }

  @ReactMethod
  fun requestNotificationPermission(promise: Promise) {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) {
      promise.resolve(true)
      return
    }
    val granted = ContextCompat.checkSelfPermission(
      reactCtx,
      Manifest.permission.POST_NOTIFICATIONS
    ) == PackageManager.PERMISSION_GRANTED
    if (granted) {
      promise.resolve(true)
      return
    }
    val act = currentActivity
    if (act != null) {
      ActivityCompat.requestPermissions(act, arrayOf(Manifest.permission.POST_NOTIFICATIONS), 9103)
    }
    promise.resolve(false)
  }
}
