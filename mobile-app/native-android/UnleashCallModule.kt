package com.unleash.mobile

import android.app.Activity
import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.provider.OpenableColumns
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.NoiseSuppressor
import android.net.Uri
import android.os.Build
import android.os.PowerManager
import android.provider.Settings
import androidx.core.app.ActivityCompat
import androidx.core.content.ContextCompat
import com.facebook.react.bridge.Arguments
import com.facebook.react.bridge.BaseActivityEventListener
import com.facebook.react.bridge.Promise
import com.facebook.react.bridge.ReactApplicationContext
import com.facebook.react.bridge.ReactContextBaseJavaModule
import com.facebook.react.bridge.ReactMethod
import com.facebook.react.modules.core.DeviceEventManagerModule
import com.google.firebase.FirebaseApp
import com.google.firebase.messaging.FirebaseMessaging
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.MultipartBody
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.BufferedSink
import okio.ByteString.Companion.toByteString
import okio.source
import org.json.JSONObject
import java.io.DataOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.PrintWriter
import java.io.StringWriter
import java.net.HttpURLConnection
import java.net.URL
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class UnleashCallModule(private val reactCtx: ReactApplicationContext) :
  ReactContextBaseJavaModule(reactCtx) {

  override fun getName(): String = "UnleashCall"

  @Volatile private var intercomRecorder: MediaRecorder? = null
  @Volatile private var intercomFile: File? = null
  private val liveIntercomActive = AtomicBoolean(false)
  @Volatile private var liveIntercomWs: WebSocket? = null
  @Volatile private var liveIntercomThread: Thread? = null
  private val laptopMicActive = AtomicBoolean(false)
  @Volatile private var laptopMicWs: WebSocket? = null
  @Volatile private var laptopMicTrack: AudioTrack? = null
  @Volatile private var pendingFilePickPromise: Promise? = null
  private val REQ_PICK_VOICE_FILE = 9214

  private val activityListener = object : BaseActivityEventListener() {
    override fun onActivityResult(activity: Activity?, requestCode: Int, resultCode: Int, data: Intent?) {
      if (requestCode != REQ_PICK_VOICE_FILE) return
      val p = pendingFilePickPromise ?: return
      pendingFilePickPromise = null
      if (resultCode != Activity.RESULT_OK || data?.data == null) {
        p.resolve(null)
        return
      }
      val uri = data.data!!
      var displayName = uri.lastPathSegment ?: "file"
      try {
        reactCtx.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
          val idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
          if (idx >= 0 && cursor.moveToFirst()) {
            displayName = cursor.getString(idx) ?: displayName
          }
        }
      } catch (_: Throwable) {}
      val map = Arguments.createMap().apply {
        putString("uri", uri.toString())
        putString("name", displayName)
      }
      p.resolve(map)
    }
  }

  init {
    reactCtx.addActivityEventListener(activityListener)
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
  fun startLiveIntercom(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    promise: Promise
  ) {
    val hasMic = ContextCompat.checkSelfPermission(
      reactCtx,
      Manifest.permission.RECORD_AUDIO
    ) == PackageManager.PERMISSION_GRANTED
    if (!hasMic) {
      promise.reject("MIC_PERMISSION", "Microphone permission is required.")
      return
    }
    stopLiveIntercomInternal()
    liveIntercomActive.set(true)

    Thread({
      try {
        val cleanBase = baseUrl.trim().trimEnd('/')
        val wsUrl = when {
          cleanBase.startsWith("https://") -> "wss://" + cleanBase.removePrefix("https://")
          cleanBase.startsWith("http://") -> "ws://" + cleanBase.removePrefix("http://")
          else -> "wss://$cleanBase"
        } + "/api/mobile/ws/intercom"

        val client = OkHttpClient.Builder()
          .connectTimeout(6, TimeUnit.SECONDS)
          .readTimeout(0, TimeUnit.MILLISECONDS)
          .build()
        val opened = AtomicBoolean(false)
        val latch = CountDownLatch(1)
        val errRef = java.util.concurrent.atomic.AtomicReference<String?>(null)

        val ws = client.newWebSocket(
          Request.Builder()
            .url(wsUrl)
            .addHeader("X-Unleash-Token", token)
            .addHeader("X-Unleash-Device-Id", deviceId)
            .addHeader("X-Unleash-Device-Name", deviceName)
            .build(),
          object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
              opened.set(true)
              latch.countDown()
            }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
              errRef.set(t.message ?: "WebSocket failed")
              liveIntercomActive.set(false)
              latch.countDown()
            }
            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
              liveIntercomActive.set(false)
            }
          }
        )
        liveIntercomWs = ws
        latch.await(6, TimeUnit.SECONDS)
        if (!opened.get()) {
          try { ws.cancel() } catch (_: Throwable) {}
          liveIntercomActive.set(false)
          promise.reject("WS_OPEN_ERR", errRef.get() ?: "Could not connect live intercom.")
          return@Thread
        }

        val sampleRate = 16000
        val frameBytes = 3200 // 100ms chunks
        val minBuf = AudioRecord.getMinBufferSize(
          sampleRate,
          AudioFormat.CHANNEL_IN_MONO,
          AudioFormat.ENCODING_PCM_16BIT
        )
        val ar = AudioRecord(
          MediaRecorder.AudioSource.VOICE_COMMUNICATION,
          sampleRate,
          AudioFormat.CHANNEL_IN_MONO,
          AudioFormat.ENCODING_PCM_16BIT,
          maxOf(minBuf, frameBytes * 4)
        )
        if (ar.state != AudioRecord.STATE_INITIALIZED) {
          ws.close(1000, "mic_init_fail")
          liveIntercomActive.set(false)
          promise.reject("MIC_INIT_ERR", "Could not open microphone.")
          return@Thread
        }
        var ns: NoiseSuppressor? = null
        try {
          if (NoiseSuppressor.isAvailable()) {
            ns = NoiseSuppressor.create(ar.audioSessionId)?.apply { enabled = true }
          }
        } catch (_: Throwable) {}

        ar.startRecording()
        promise.resolve(true)

        val buf = ByteArray(frameBytes)
        try {
          while (liveIntercomActive.get()) {
            val n = ar.read(buf, 0, frameBytes)
            if (n > 0) {
              ws.send(buf.toByteString(0, n))
            }
          }
        } finally {
          try { ns?.release() } catch (_: Throwable) {}
          try { ar.stop(); ar.release() } catch (_: Throwable) {}
          try { ws.send("{\"type\":\"stop\"}") } catch (_: Throwable) {}
          try { ws.close(1000, "stopped") } catch (_: Throwable) {}
          liveIntercomWs = null
          liveIntercomActive.set(false)
        }
      } catch (e: Throwable) {
        liveIntercomActive.set(false)
        try { promise.reject("INTERCOM_ERR", e.message ?: e.javaClass.simpleName) } catch (_: Throwable) {}
      }
    }, "UnleashLiveIntercom").also {
      liveIntercomThread = it
      it.isDaemon = true
      it.start()
    }
  }

  private fun stopLiveIntercomInternal() {
    liveIntercomActive.set(false)
    try { liveIntercomWs?.send("{\"type\":\"stop\"}") } catch (_: Throwable) {}
    try { liveIntercomWs?.close(1000, "stopped") } catch (_: Throwable) {}
    liveIntercomWs = null
    try { liveIntercomThread?.join(500) } catch (_: Throwable) {}
    liveIntercomThread = null
  }

  @ReactMethod
  fun setLaptopMicSpeaker(enabled: Boolean) {
    UnleashCallService.applySpeaker(reactCtx, enabled)
  }

  @ReactMethod
  fun startListenLaptopMic(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    promise: Promise
  ) {
    stopListenLaptopMicInternal()
    laptopMicActive.set(true)

    Thread({
      try {
        val cleanBase = baseUrl.trim().trimEnd('/')
        val wsUrl = when {
          cleanBase.startsWith("https://") -> "wss://" + cleanBase.removePrefix("https://")
          cleanBase.startsWith("http://") -> "ws://" + cleanBase.removePrefix("http://")
          else -> "wss://$cleanBase"
        } + "/api/mobile/ws/laptop-mic"

        val sampleRate = 16000
        val minBuf = AudioTrack.getMinBufferSize(
          sampleRate,
          AudioFormat.CHANNEL_OUT_MONO,
          AudioFormat.ENCODING_PCM_16BIT
        )
        val track = AudioTrack.Builder()
          .setAudioAttributes(
            AudioAttributes.Builder()
              .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
              .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
              .build()
          )
          .setAudioFormat(
            AudioFormat.Builder()
              .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
              .setSampleRate(sampleRate)
              .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
              .build()
          )
          .setBufferSizeInBytes(maxOf(minBuf, 6400))
          .setTransferMode(AudioTrack.MODE_STREAM)
          .build()
        track.play()
        laptopMicTrack = track

        val client = OkHttpClient.Builder()
          .connectTimeout(6, TimeUnit.SECONDS)
          .readTimeout(0, TimeUnit.MILLISECONDS)
          .build()
        val opened = AtomicBoolean(false)
        val latch = CountDownLatch(1)
        val errRef = java.util.concurrent.atomic.AtomicReference<String?>(null)

        val ws = client.newWebSocket(
          Request.Builder()
            .url(wsUrl)
            .addHeader("X-Unleash-Token", token)
            .addHeader("X-Unleash-Device-Id", deviceId)
            .addHeader("X-Unleash-Device-Name", deviceName)
            .build(),
          object : WebSocketListener() {
            override fun onOpen(webSocket: WebSocket, response: Response) {
              opened.set(true)
              latch.countDown()
            }
            override fun onMessage(webSocket: WebSocket, bytes: okio.ByteString) {
              if (!laptopMicActive.get()) return
              try {
                val arr = bytes.toByteArray()
                laptopMicTrack?.write(arr, 0, arr.size)
              } catch (_: Throwable) {}
            }
            override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
              errRef.set(t.message ?: "WebSocket failed")
              laptopMicActive.set(false)
              latch.countDown()
            }
            override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
              laptopMicActive.set(false)
            }
          }
        )
        laptopMicWs = ws
        latch.await(6, TimeUnit.SECONDS)
        if (!opened.get()) {
          stopListenLaptopMicInternal()
          promise.reject("WS_OPEN_ERR", errRef.get() ?: "Could not connect to laptop mic.")
          return@Thread
        }
        promise.resolve(true)
      } catch (e: Throwable) {
        stopListenLaptopMicInternal()
        try { promise.reject("MIC_LISTEN_ERR", e.message ?: e.javaClass.simpleName) } catch (_: Throwable) {}
      }
    }, "UnleashLaptopMic").apply {
      isDaemon = true
      start()
    }
  }

  private fun stopListenLaptopMicInternal() {
    laptopMicActive.set(false)
    try { laptopMicWs?.send("{\"type\":\"stop\"}") } catch (_: Throwable) {}
    try { laptopMicWs?.close(1000, "stopped") } catch (_: Throwable) {}
    laptopMicWs = null
    try { laptopMicTrack?.stop() } catch (_: Throwable) {}
    try { laptopMicTrack?.release() } catch (_: Throwable) {}
    laptopMicTrack = null
    try {
      val am = reactCtx.getSystemService(android.content.Context.AUDIO_SERVICE) as android.media.AudioManager
      if (!UnleashCallService.loopActive) {
        am.mode = android.media.AudioManager.MODE_NORMAL
        @Suppress("DEPRECATION")
        am.isSpeakerphoneOn = false
      }
    } catch (_: Throwable) {}
  }

  @ReactMethod
  fun stopListenLaptopMic(promise: Promise) {
    stopListenLaptopMicInternal()
    promise.resolve(true)
  }

  @ReactMethod
  fun stopLiveIntercom(promise: Promise) {
    stopLiveIntercomInternal()
    promise.resolve(true)
  }

  @ReactMethod
  fun startIntercomRecord(promise: Promise) {
    try {
      val hasMic = ContextCompat.checkSelfPermission(
        reactCtx,
        Manifest.permission.RECORD_AUDIO
      ) == PackageManager.PERMISSION_GRANTED
      if (!hasMic) {
        promise.reject("MIC_PERMISSION", "Microphone permission is required.")
        return
      }
      try { intercomRecorder?.stop() } catch (_: Throwable) {}
      try { intercomRecorder?.release() } catch (_: Throwable) {}
      intercomRecorder = null

      val outFile = File(reactCtx.cacheDir, "unleash_intercom.m4a")
      if (outFile.exists()) outFile.delete()
      @Suppress("DEPRECATION")
      val rec = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) MediaRecorder(reactCtx) else MediaRecorder()
      rec.setAudioSource(MediaRecorder.AudioSource.MIC)
      rec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
      rec.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
      rec.setAudioSamplingRate(16000)
      rec.setAudioChannels(1)
      rec.setAudioEncodingBitRate(64000)
      rec.setOutputFile(outFile.absolutePath)
      rec.prepare()
      rec.start()
      intercomRecorder = rec
      intercomFile = outFile
      promise.resolve(true)
    } catch (e: Throwable) {
      try { intercomRecorder?.release() } catch (_: Throwable) {}
      intercomRecorder = null
      promise.reject("REC_START_ERR", e.message ?: e.javaClass.simpleName)
    }
  }

  @ReactMethod
  fun stopAndSendIntercom(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    promise: Promise
  ) {
    val rec = intercomRecorder
    val file = intercomFile
    intercomRecorder = null
    intercomFile = null
    try { rec?.stop() } catch (_: Throwable) {}
    try { rec?.release() } catch (_: Throwable) {}

    if (file == null || !file.exists() || file.length() < 600L) {
      promise.reject("EMPTY_AUDIO", "Clip too short — hold/speak longer.")
      return
    }

    Thread({
      var conn: HttpURLConnection? = null
      try {
        val cleanBase = baseUrl.trim().trimEnd('/')
        val boundary = "----UnleashIc${UUID.randomUUID().toString().replace("-", "")}"
        val url = URL("$cleanBase/api/mobile/intercom-audio")
        conn = (url.openConnection() as HttpURLConnection).apply {
          requestMethod = "POST"
          doOutput = true
          doInput = true
          connectTimeout = 8000
          readTimeout = 30000
          setRequestProperty("X-Unleash-Token", token)
          setRequestProperty("X-Unleash-Device-Id", deviceId)
          setRequestProperty("X-Unleash-Device-Name", deviceName)
          setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
        }
        DataOutputStream(conn.outputStream).use { out ->
          out.writeBytes("--$boundary\r\n")
          out.writeBytes("Content-Disposition: form-data; name=\"audio\"; filename=\"intercom.m4a\"\r\n")
          out.writeBytes("Content-Type: audio/m4a\r\n\r\n")
          FileInputStream(file).use { fis ->
            val buf = ByteArray(8192)
            while (true) {
              val n = fis.read(buf)
              if (n <= 0) break
              out.write(buf, 0, n)
            }
          }
          out.writeBytes("\r\n--$boundary--\r\n")
          out.flush()
        }
        val code = conn.responseCode
        val stream = if (code in 200..299) conn.inputStream else conn.errorStream
        val body = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() } ?: ""
        if (code !in 200..299) {
          promise.reject("HTTP_$code", "Server HTTP $code")
          return@Thread
        }
        val obj = JSONObject(body)
        val map = Arguments.createMap().apply {
          putString("status", obj.optString("status", "success"))
          putBoolean("spoken", obj.optBoolean("spoken", false))
          putString("transcript", obj.optString("transcript", ""))
        }
        promise.resolve(map)
      } catch (e: Throwable) {
        promise.reject("UPLOAD_ERR", e.message ?: e.javaClass.simpleName)
      } finally {
        try { conn?.disconnect() } catch (_: Throwable) {}
        try { if (file.exists()) file.delete() } catch (_: Throwable) {}
      }
    }, "UnleashIntercomUpload").apply {
      isDaemon = true
      start()
    }
  }

  @ReactMethod
  fun copyToClipboard(text: String) {
    try {
      val cm = reactCtx.getSystemService(android.content.Context.CLIPBOARD_SERVICE) as? android.content.ClipboardManager
      val clip = android.content.ClipData.newPlainText("Unleash", text)
      cm?.setPrimaryClip(clip)
    } catch (_: Throwable) {
      // ignore
    }
  }

  @ReactMethod
  fun getStableDeviceId(promise: Promise) {
    try {
      val androidId = Settings.Secure.getString(
        reactCtx.contentResolver,
        Settings.Secure.ANDROID_ID
      )?.trim()
      if (!androidId.isNullOrEmpty() && androidId.length >= 8) {
        promise.resolve("unleash_android_$androidId")
      } else {
        promise.resolve(null)
      }
    } catch (_: Throwable) {
      promise.resolve(null)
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

  @ReactMethod
  fun pickDocumentFile(promise: Promise) {
    val act = currentActivity
    if (act == null) {
      promise.reject("NO_ACTIVITY", "App window not active.")
      return
    }
    try {
      pendingFilePickPromise?.resolve(null)
      pendingFilePickPromise = promise
      val intent = Intent(Intent.ACTION_OPEN_DOCUMENT).apply {
        addCategory(Intent.CATEGORY_OPENABLE)
        type = "*/*"
      }
      act.startActivityForResult(intent, REQ_PICK_VOICE_FILE)
    } catch (e: Throwable) {
      pendingFilePickPromise = null
      promise.reject("PICK_ERR", e.message ?: e.javaClass.simpleName)
    }
  }

  private fun queryUriDisplayName(uri: Uri, fallback: String): String {
    try {
      reactCtx.contentResolver.query(uri, null, null, null, null)?.use { cursor ->
        val idx = cursor.getColumnIndex(OpenableColumns.DISPLAY_NAME)
        if (idx >= 0 && cursor.moveToFirst()) {
          return cursor.getString(idx) ?: fallback
        }
      }
    } catch (_: Throwable) {}
    return fallback
  }

  private fun uriRequestBody(uri: Uri, contentType: String): RequestBody {
    val mt = contentType.toMediaType()
    return object : RequestBody() {
      override fun contentType() = mt
      override fun writeTo(sink: BufferedSink) {
        val stream = reactCtx.contentResolver.openInputStream(uri)
          ?: throw IllegalStateException("Could not open selected file.")
        stream.use { input ->
          sink.writeAll(input.source())
        }
      }
    }
  }

  @ReactMethod
  fun uploadVoicePair(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    displayName: String,
    onnxUriStr: String,
    jsonUriStr: String,
    promise: Promise
  ) {
    Thread({
      try {
        val onnxUri = Uri.parse(onnxUriStr)
        val jsonUri = Uri.parse(jsonUriStr)
        val onnxName = queryUriDisplayName(onnxUri, "voice.onnx")
        val jsonName = queryUriDisplayName(jsonUri, "voice.onnx.json")
        val cleanBase = baseUrl.trim().trimEnd('/')
        val body = MultipartBody.Builder()
          .setType(MultipartBody.FORM)
          .addFormDataPart("name", displayName.trim())
          .addFormDataPart("onnx_file", onnxName, uriRequestBody(onnxUri, "application/octet-stream"))
          .addFormDataPart("json_file", jsonName, uriRequestBody(jsonUri, "application/json"))
          .build()
        val req = Request.Builder()
          .url("$cleanBase/api/mobile/voices/upload")
          .addHeader("X-Unleash-Token", token)
          .addHeader("X-Unleash-Device-Id", deviceId)
          .addHeader("X-Unleash-Device-Name", deviceName)
          .post(body)
          .build()
        val client = OkHttpClient.Builder()
          .connectTimeout(15, TimeUnit.SECONDS)
          .writeTimeout(180, TimeUnit.SECONDS)
          .readTimeout(180, TimeUnit.SECONDS)
          .build()
        client.newCall(req).execute().use { resp ->
          val txt = resp.body?.string() ?: ""
          if (!resp.isSuccessful) {
            promise.reject("UPLOAD_HTTP_${resp.code}", txt.ifBlank { "HTTP ${resp.code}" })
            return@Thread
          }
          promise.resolve(txt)
        }
      } catch (e: Throwable) {
        promise.reject("UPLOAD_ERR", e.message ?: e.javaClass.simpleName)
      }
    }, "UnleashVoiceUpload").apply {
      isDaemon = true
      start()
    }
  }
}
