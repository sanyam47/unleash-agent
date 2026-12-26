package com.unleash.mobile

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Person
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.graphics.Color
import android.media.AudioAttributes
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioRecord
import android.media.MediaPlayer
import android.media.MediaRecorder
import android.media.RingtoneManager
import android.media.audiofx.AcousticEchoCanceler
import android.media.audiofx.NoiseSuppressor
import android.os.Build
import android.os.IBinder
import android.util.Base64
import androidx.core.content.ContextCompat
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.WebSocket
import okhttp3.WebSocketListener
import okio.ByteString
import okio.ByteString.Companion.toByteString
import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.DataOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder
import java.util.UUID
import java.util.concurrent.CountDownLatch
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger

class UnleashCallService : Service() {

  companion object {
    const val CHANNEL_INCOMING = "unleash_call_incoming"
    const val CHANNEL_ONGOING = "unleash_call_ongoing"
    const val NOTIF_ID_INCOMING = 9101
    const val NOTIF_ID_ONGOING = 9102

    const val ACTION_SHOW_INCOMING = "com.unleash.mobile.ACTION_SHOW_INCOMING"
    const val ACTION_START_ONGOING = "com.unleash.mobile.ACTION_START_ONGOING"
    const val ACTION_ANSWER = "com.unleash.mobile.ACTION_ANSWER"
    const val ACTION_DECLINE = "com.unleash.mobile.ACTION_DECLINE"
    const val ACTION_HANGUP = "com.unleash.mobile.ACTION_HANGUP"
    const val ACTION_STOP = "com.unleash.mobile.ACTION_STOP"

    const val EXTRA_EVENT_ID = "event_id"
    const val EXTRA_TITLE = "title"
    const val EXTRA_BODY = "body"
    const val EXTRA_SERVER_URL = "server_url"
    const val EXTRA_TOKEN = "token"
    const val EXTRA_DEVICE_ID = "device_id"
    const val EXTRA_DEVICE_NAME = "device_name"
    const val EXTRA_SPEAKER_ON = "speaker_on"

    @Volatile var pendingAction: String? = null
    @Volatile var pendingEventId: String? = null
    @Volatile var eventListener: ((action: String, eventId: String) -> Unit)? = null
    @Volatile var stateListener: ((phase: String, transcript: String, reply: String) -> Unit)? = null

    @Volatile var loopActive: Boolean = false
    @Volatile var micMuted: Boolean = false
    @Volatile var speakerOn: Boolean = true
    @Volatile var interruptRequested: Boolean = false
    @Volatile var sendNowRequested: Boolean = false

    @Volatile private var activeRecorder: MediaRecorder? = null
    @Volatile private var activePlayer: MediaPlayer? = null
    @Volatile private var callThread: Thread? = null

    fun dispatchCallEvent(action: String, eventId: String) {
      val listener = eventListener
      if (listener != null) {
        listener.invoke(action, eventId)
      } else {
        pendingAction = action
        pendingEventId = eventId
      }
    }

    fun emitState(phase: String, transcript: String = "", reply: String = "") {
      try {
        stateListener?.invoke(phase, transcript, reply)
      } catch (_: Throwable) {
        // ignore
      }
    }

    fun startIncoming(ctx: Context, eventId: String, title: String, body: String) {
      val intent = Intent(ctx, UnleashCallService::class.java).apply {
        action = ACTION_SHOW_INCOMING
        putExtra(EXTRA_EVENT_ID, eventId)
        putExtra(EXTRA_TITLE, title)
        putExtra(EXTRA_BODY, body)
      }
      try {
        ctx.startService(intent)
      } catch (_: Throwable) {
        // Fallback if app is background-restricted on Android 12+
      }
    }

    fun startOngoing(
      ctx: Context,
      title: String,
      serverUrl: String = "",
      token: String = "",
      deviceId: String = "",
      deviceName: String = "",
      speaker: Boolean = true
    ) {
      speakerOn = speaker
      micMuted = false
      interruptRequested = false
      sendNowRequested = false
      val intent = Intent(ctx, UnleashCallService::class.java).apply {
        action = ACTION_START_ONGOING
        putExtra(EXTRA_TITLE, title)
        putExtra(EXTRA_SERVER_URL, serverUrl)
        putExtra(EXTRA_TOKEN, token)
        putExtra(EXTRA_DEVICE_ID, deviceId)
        putExtra(EXTRA_DEVICE_NAME, deviceName)
        putExtra(EXTRA_SPEAKER_ON, speaker)
      }
      try {
        val hasMic = ContextCompat.checkSelfPermission(
          ctx,
          Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && hasMic) {
          ctx.startForegroundService(intent)
        } else {
          ctx.startService(intent)
        }
      } catch (_: Throwable) {
        // Never crash the app
      }
    }

    fun applySpeaker(ctx: Context, enabled: Boolean) {
      speakerOn = enabled
      try {
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        am.mode = AudioManager.MODE_IN_COMMUNICATION
        @Suppress("DEPRECATION")
        am.isSpeakerphoneOn = enabled
      } catch (_: Throwable) {
        // ignore
      }
    }

    fun requestInterrupt() {
      interruptRequested = true
      try {
        activePlayer?.let {
          if (it.isPlaying) it.stop()
        }
      } catch (_: Throwable) {
        // ignore
      }
    }

    fun requestSendNow() {
      sendNowRequested = true
    }

    fun stopAll(ctx: Context) {
      loopActive = false
      interruptRequested = true
      sendNowRequested = false
      releaseRecorderSafe()
      releasePlayerSafe()
      try {
        val am = ctx.getSystemService(Context.AUDIO_SERVICE) as AudioManager
        am.mode = AudioManager.MODE_NORMAL
      } catch (_: Throwable) {
        // ignore
      }
      try {
        val nm = ctx.getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        nm.cancel(NOTIF_ID_INCOMING)
        nm.cancel(NOTIF_ID_ONGOING)
      } catch (_: Throwable) {
        // ignore
      }
      try {
        ctx.stopService(Intent(ctx, UnleashCallService::class.java))
      } catch (_: Throwable) {
        // ignore
      }
      emitState("idle")
    }

    private fun releaseRecorderSafe() {
      val r = activeRecorder
      activeRecorder = null
      if (r != null) {
        try { r.stop() } catch (_: Throwable) {}
        try { r.release() } catch (_: Throwable) {}
      }
    }

    private fun releasePlayerSafe() {
      val p = activePlayer
      activePlayer = null
      if (p != null) {
        try { if (p.isPlaying) p.stop() } catch (_: Throwable) {}
        try { p.release() } catch (_: Throwable) {}
      }
    }
  }

  override fun onBind(intent: Intent?): IBinder? = null

  override fun onCreate() {
    super.onCreate()
    ensureChannels()
  }

  override fun onDestroy() {
    loopActive = false
    releaseRecorderSafe()
    releasePlayerSafe()
    super.onDestroy()
  }

  override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
    val act = intent?.action ?: return START_NOT_STICKY
    val eventId = intent.getStringExtra(EXTRA_EVENT_ID) ?: ""
    val title = intent.getStringExtra(EXTRA_TITLE) ?: "Unleash"
    val body = intent.getStringExtra(EXTRA_BODY) ?: "Incoming voice call from your laptop"

    when (act) {
      ACTION_SHOW_INCOMING -> {
        val notif = buildIncomingNotification(eventId, title, body)
        startForegroundSafe(NOTIF_ID_INCOMING, notif, forMic = false)
      }
      ACTION_START_ONGOING -> {
        cancelNotification(NOTIF_ID_INCOMING)
        val notif = buildOngoingNotification(title)
        startForegroundSafe(NOTIF_ID_ONGOING, notif, forMic = true)
        val serverUrl = intent.getStringExtra(EXTRA_SERVER_URL) ?: ""
        val token = intent.getStringExtra(EXTRA_TOKEN) ?: ""
        val deviceId = intent.getStringExtra(EXTRA_DEVICE_ID) ?: ""
        val deviceName = intent.getStringExtra(EXTRA_DEVICE_NAME) ?: "Android Phone"
        speakerOn = intent.getBooleanExtra(EXTRA_SPEAKER_ON, speakerOn)
        if (serverUrl.startsWith("http") && token.isNotEmpty()) {
          startNativeCallLoop(serverUrl, token, deviceId, deviceName)
        }
      }
      ACTION_ANSWER -> {
        cancelNotification(NOTIF_ID_INCOMING)
        val ongoing = buildOngoingNotification(title)
        startForegroundSafe(NOTIF_ID_ONGOING, ongoing, forMic = true)
        dispatchCallEvent("answer", eventId)
        val openIntent = Intent(this, MainActivity::class.java).apply {
          addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
          putExtra("unleash_call_action", "answer")
          putExtra(EXTRA_EVENT_ID, eventId)
        }
        startActivity(openIntent)
      }
      ACTION_DECLINE -> {
        dispatchCallEvent("decline", eventId)
        stopSelfAndCancel()
      }
      ACTION_HANGUP -> {
        loopActive = false
        releaseRecorderSafe()
        releasePlayerSafe()
        dispatchCallEvent("hangup", eventId)
        stopSelfAndCancel()
      }
      ACTION_STOP -> {
        loopActive = false
        releaseRecorderSafe()
        releasePlayerSafe()
        stopSelfAndCancel()
      }
    }
    return START_NOT_STICKY
  }

  private fun startNativeCallLoop(
    serverUrl: String,
    token: String,
    deviceId: String,
    deviceName: String
  ) {
    if (loopActive && callThread?.isAlive == true) return
    val hasMic = ContextCompat.checkSelfPermission(
      this,
      Manifest.permission.RECORD_AUDIO
    ) == PackageManager.PERMISSION_GRANTED
    if (!hasMic) {
      emitState("error", "", "Microphone permission is required for background calls.")
      return
    }

    loopActive = true
    val cleanBase = serverUrl.trim().trimEnd('/')

    callThread = Thread({
      val turnFile = File(cacheDir, "unleash_bg_turn.m4a")
      val replyFile = File(cacheDir, "unleash_bg_reply.wav")

      try {
        // Primary path: full-duplex raw-PCM WebSocket with hardware AEC + instant barge-in!
        var wsFailed = false
        if (loopActive) {
          val okWs = runFullDuplexWsLoop(cleanBase, token, deviceId, deviceName)
          wsFailed = !okWs
        }

        // Seamless fallback: HTTP NDJSON streaming loop (if WebSocket unavailable on weak network/proxy)
        while (loopActive && wsFailed) {
          if (micMuted) {
            emitState("idle")
            Thread.sleep(150)
            continue
          }

          interruptRequested = false
          sendNowRequested = false
          applySpeaker(this, speakerOn)

          // 1. Record turn natively with amplitude-based silence detection (runs even with app minimized / screen locked!)
          val recorded = recordTurnWithVad(turnFile)
          if (!loopActive) break
          if (!recorded || !turnFile.exists() || turnFile.length() < 1200L) {
            continue
          }

          // 2. Stream NDJSON response so sentence 1 plays WHILE sentence 2 is still generating!
          emitState("thinking")
          val streamed = uploadAndPlayVoiceStream(cleanBase, token, deviceId, deviceName, turnFile)
          if (!loopActive) break
          if (!streamed) {
            // Fallback to legacy single-shot endpoint if talking to an older laptop server
            val respJson = uploadVoiceTurn(cleanBase, token, deviceId, deviceName, turnFile)
            if (!loopActive) break
            if (respJson == null) {
              emitState("error", "", "Could not reach your laptop.")
              Thread.sleep(1200)
              continue
            }
            val status = respJson.optString("status", "")
            val transcript = respJson.optString("transcript", "").trim()
            val reply = respJson.optString("reply", "").trim()
            if (status == "empty" || transcript.isEmpty()) {
              continue
            }
            emitState("speaking", transcript, reply)
            val b64 = if (!respJson.isNull("tts_audio_b64")) respJson.optString("tts_audio_b64", "") else ""
            val clipId = if (!respJson.isNull("tts_clip_id")) respJson.optString("tts_clip_id", "") else ""
            val wavOk = writeReplyWav(cleanBase, token, deviceId, b64, clipId, replyFile)
            if (wavOk && loopActive && !interruptRequested) {
              playWavBlocking(replyFile)
            }
          }
        }
      } catch (_: Throwable) {
        if (loopActive) emitState("error", "", "Background call loop stopped.")
      } finally {
        releaseRecorderSafe()
        releasePlayerSafe()
        try { turnFile.delete() } catch (_: Throwable) {}
        try { replyFile.delete() } catch (_: Throwable) {}
        if (loopActive) {
          loopActive = false
          emitState("idle")
        }
      }
    }, "UnleashBgCallLoop").apply {
      isDaemon = true
      start()
    }
  }

  private fun recordTurnWithVad(outFile: File): Boolean {
    releaseRecorderSafe()
    try {
      if (outFile.exists()) outFile.delete()
      @Suppress("DEPRECATION")
      val rec = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) MediaRecorder(this) else MediaRecorder()
      rec.setAudioSource(MediaRecorder.AudioSource.VOICE_COMMUNICATION)
      rec.setOutputFormat(MediaRecorder.OutputFormat.MPEG_4)
      rec.setAudioEncoder(MediaRecorder.AudioEncoder.AAC)
      rec.setAudioSamplingRate(16000)
      rec.setAudioChannels(1)
      rec.setAudioEncodingBitRate(64000)
      rec.setOutputFile(outFile.absolutePath)
      rec.prepare()
      rec.start()
      activeRecorder = rec
      emitState("listening")

      // Adaptive noise-floor VAD: tracks ambient room noise and adjusts threshold + silence cutoff dynamically
      var speechStarted = false
      var silenceMs = 0L
      var noiseFloor = 450.0
      var ticks = 0
      val startMs = System.currentTimeMillis()
      while (loopActive && !micMuted && !sendNowRequested) {
        Thread.sleep(80)
        val amp = try { rec.maxAmplitude } catch (_: Throwable) { 0 }
        val elapsed = System.currentTimeMillis() - startMs
        ticks += 1

        if (!speechStarted && ticks <= 3) {
          // Initial ambient calibration window (~240ms)
          noiseFloor = if (ticks == 1) amp.toDouble().coerceAtLeast(150.0) else (noiseFloor * 0.5 + amp * 0.5)
        }
        val speechThreshold = (noiseFloor * 2.8 + 280.0).coerceIn(700.0, 3500.0)
        val dynamicSilenceCutoff = (500.0 + ((noiseFloor - 300.0).coerceAtLeast(0.0) / 1000.0) * 250.0)
          .coerceIn(500.0, 750.0)
          .toLong()

        if (amp > speechThreshold) {
          speechStarted = true
          silenceMs = 0L
        } else if (speechStarted) {
          silenceMs += 80L
        } else {
          // Slowly adapt ambient noise floor while listening in silence
          noiseFloor = (noiseFloor * 0.90 + amp * 0.10).coerceIn(150.0, 1800.0)
        }
        if ((speechStarted && silenceMs >= dynamicSilenceCutoff) || elapsed >= 18000L) {
          break
        }
      }
      releaseRecorderSafe()
      return speechStarted || sendNowRequested
    } catch (_: Throwable) {
      releaseRecorderSafe()
      return false
    }
  }

  private fun toWsUrl(baseUrl: String): String {
    val wsBase = when {
      baseUrl.startsWith("https://") -> "wss://" + baseUrl.removePrefix("https://")
      baseUrl.startsWith("http://") -> "ws://" + baseUrl.removePrefix("http://")
      else -> "wss://$baseUrl"
    }
    return "$wsBase/api/mobile/ws/call"
  }

  private fun computeRmsAmplitude(pcmBytes: ByteArray, length: Int): Double {
    val samples = length / 2
    if (samples <= 0) return 0.0
    var sumSq = 0.0
    var i = 0
    while (i + 1 < length) {
      val lo = pcmBytes[i].toInt() and 0xFF
      val hi = pcmBytes[i + 1].toInt()
      val sample = (hi shl 8) or lo
      val s = sample.toShort().toDouble()
      sumSq += s * s
      i += 2
    }
    return kotlin.math.sqrt(sumSq / samples)
  }

  /**
   * Full-duplex raw-PCM WebSocket call loop (16 kHz mono int16):
   * - Hardware AcousticEchoCanceler (AEC) + NoiseSuppressor (speakerphone-safe)
   * - Streams 100ms PCM frames live while you speak (zero .m4a encode/decode)
   * - Instant barge-in: sustained speech during playback cancels server stream & cuts TTS immediately
   * - 300ms pre-roll ring buffer so the first syllable is never clipped
   * Returns true if the loop exited cleanly (hangup), or false if WebSocket couldn't connect (falls back to HTTP).
   */
  private fun runFullDuplexWsLoop(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String
  ): Boolean {
    val sampleRate = 16000
    val frameBytes = 3200 // 100ms @ 16kHz, 16-bit mono
    val minBuf = AudioRecord.getMinBufferSize(
      sampleRate,
      AudioFormat.CHANNEL_IN_MONO,
      AudioFormat.ENCODING_PCM_16BIT
    )
    if (minBuf <= 0) return false

    val client = OkHttpClient.Builder()
      .connectTimeout(6, TimeUnit.SECONDS)
      .readTimeout(0, TimeUnit.MILLISECONDS)
      .pingInterval(20, TimeUnit.SECONDS)
      .build()

    val connected = AtomicBoolean(false)
    val wsOpen = AtomicBoolean(false)
    val readyLatch = CountDownLatch(1)
    val isPlayingAudio = AtomicBoolean(false)
    val awaitReply = AtomicBoolean(false)
    val activeTurnId = AtomicInteger(0)
    val lastPlaybackEndMs = java.util.concurrent.atomic.AtomicLong(0L)
    val playQueue = LinkedBlockingQueue<Pair<Int, File>>()
    val sentinel = Pair(-1, File(cacheDir, "__unleash_ws_eof__"))
    val curTranscriptRef = java.util.concurrent.atomic.AtomicReference("")
    val replyAcc = StringBuilder()

    fun stopPlaybackAndClear() {
      playQueue.clear()
      try {
        activePlayer?.let { if (it.isPlaying) it.stop() }
      } catch (_: Throwable) {}
    }

    val listener = object : WebSocketListener() {
      override fun onOpen(webSocket: WebSocket, response: Response) {
        connected.set(true)
        wsOpen.set(true)
        readyLatch.countDown()
      }

      override fun onMessage(webSocket: WebSocket, text: String) {
        val ev = try { JSONObject(text) } catch (_: Throwable) { return }
        when (ev.optString("type", "")) {
          "transcript" -> {
            val tid = ev.optInt("turn_id", 0)
            activeTurnId.set(tid)
            // Always clear stale interrupt flag when a fresh turn transcript arrives
            interruptRequested = false
            val tr = ev.optString("transcript", "").trim()
            curTranscriptRef.set(tr)
            synchronized(replyAcc) { replyAcc.setLength(0) }
            if (tr.isNotEmpty()) emitState("thinking", tr, "")
          }
          "chunk" -> {
            val tid = ev.optInt("turn_id", 0)
            if (activeTurnId.get() != 0 && tid < activeTurnId.get()) return
            val idx = ev.optInt("index", 0)
            val txt = ev.optString("text", "").trim()
            if (txt.isNotEmpty()) {
              val full = synchronized(replyAcc) {
                if (replyAcc.isNotEmpty()) replyAcc.append(" ")
                replyAcc.append(txt)
                replyAcc.toString()
              }
              emitState("speaking", curTranscriptRef.get(), full)
            }
            val b64 = if (!ev.isNull("tts_audio_b64")) ev.optString("tts_audio_b64", "") else ""
            val clipId = if (!ev.isNull("tts_clip_id")) ev.optString("tts_clip_id", "") else ""
            val wavFile = File(cacheDir, "unleash_ws_${tid}_$idx.wav")
            if (writeReplyWav(baseUrl, token, deviceId, b64, clipId, wavFile)) {
              playQueue.offer(Pair(tid, wavFile))
            }
          }
          "interrupted" -> {
            awaitReply.set(false)
          }
          "done" -> {
            awaitReply.set(false)
            val status = ev.optString("status", "")
            if (status != "empty") {
              val finalReply = ev.optString("reply", "").trim()
              if (finalReply.isNotEmpty()) {
                emitState("speaking", curTranscriptRef.get(), finalReply)
              }
            } else if (!isPlayingAudio.get()) {
              emitState("listening")
            }
          }
        }
      }

      override fun onFailure(webSocket: WebSocket, t: Throwable, response: Response?) {
        wsOpen.set(false)
        readyLatch.countDown()
      }

      override fun onClosed(webSocket: WebSocket, code: Int, reason: String) {
        wsOpen.set(false)
        readyLatch.countDown()
      }
    }

    // Header-only auth keeps pairing token out of URLs & proxy logs
    val req = Request.Builder()
      .url(toWsUrl(baseUrl))
      .addHeader("X-Unleash-Token", token)
      .addHeader("X-Unleash-Device-Id", deviceId)
      .addHeader("X-Unleash-Device-Name", deviceName)
      .build()
    val ws = client.newWebSocket(req, listener)
    readyLatch.await(6, TimeUnit.SECONDS)
    if (!connected.get() || !wsOpen.get()) {
      try { ws.cancel() } catch (_: Throwable) {}
      return false
    }

    // Parallel playback worker drains queued streamed WAV sentences
    val playerWorker = Thread({
      try {
        while (loopActive && wsOpen.get()) {
          val item = playQueue.poll(120, TimeUnit.MILLISECONDS) ?: continue
          if (item.first == -1) break
          if (item.first < activeTurnId.get()) {
            try { item.second.delete() } catch (_: Throwable) {}
            continue
          }
          if (item.second.exists() && item.second.length() > 128L) {
            isPlayingAudio.set(true)
            interruptRequested = false
            playWavBlocking(item.second)
            isPlayingAudio.set(false)
            lastPlaybackEndMs.set(System.currentTimeMillis())
          }
          try { item.second.delete() } catch (_: Throwable) {}
          if (playQueue.isEmpty() && !awaitReply.get() && loopActive && !micMuted) {
            emitState("listening")
          }
        }
      } catch (_: Throwable) {
        isPlayingAudio.set(false)
      }
    }, "UnleashWsPlayer").apply {
      isDaemon = true
      start()
    }

    var audioRecord: AudioRecord? = null
    var aec: AcousticEchoCanceler? = null
    var ns: NoiseSuppressor? = null
    try {
      applySpeaker(this, speakerOn)
      audioRecord = AudioRecord(
        MediaRecorder.AudioSource.VOICE_COMMUNICATION,
        sampleRate,
        AudioFormat.CHANNEL_IN_MONO,
        AudioFormat.ENCODING_PCM_16BIT,
        maxOf(minBuf, frameBytes * 4)
      )
      if (audioRecord.state != AudioRecord.STATE_INITIALIZED) {
        return false
      }
      // Attach hardware echo cancellation + noise suppression (prevents speakerphone self-interrupt!)
      try {
        if (AcousticEchoCanceler.isAvailable()) {
          aec = AcousticEchoCanceler.create(audioRecord.audioSessionId)?.apply { enabled = true }
        }
      } catch (_: Throwable) {}
      try {
        if (NoiseSuppressor.isAvailable()) {
          ns = NoiseSuppressor.create(audioRecord.audioSessionId)?.apply { enabled = true }
        }
      } catch (_: Throwable) {}

      audioRecord.startRecording()
      emitState("listening")

      val buf = ByteArray(frameBytes)
      val preRoll = ArrayDeque<ByteArray>()
      var noiseFloor = 380.0
      var speaking = false
      var bargeStreak = 0
      val bargeFrames = ArrayList<ByteArray>()
      var silenceMs = 0L
      var turnStartMs = 0L

      while (loopActive && wsOpen.get()) {
        if (micMuted) {
          if (speaking) {
            ws.send("{\"type\":\"end_turn\"}")
            speaking = false
          }
          Thread.sleep(100)
          continue
        }

        // Manual UI interrupt button
        if (interruptRequested && (isPlayingAudio.get() || awaitReply.get())) {
          stopPlaybackAndClear()
          ws.send("{\"type\":\"interrupt\"}")
          awaitReply.set(false)
          isPlayingAudio.set(false)
          interruptRequested = false
          emitState("listening")
        }

        // Manual UI "Send Now" button
        if (sendNowRequested && speaking) {
          sendNowRequested = false
          ws.send("{\"type\":\"end_turn\"}")
          speaking = false
          awaitReply.set(true)
          emitState("thinking")
          continue
        }

        val read = audioRecord.read(buf, 0, frameBytes)
        if (read <= 0) continue
        val frameCopy = buf.copyOf(read)
        val rms = computeRmsAmplitude(frameCopy, read)
        val speechThreshold = (noiseFloor * 2.8 + 260.0).coerceIn(650.0, 3200.0)
        val dynamicSilenceCutoff = (500.0 + ((noiseFloor - 280.0).coerceAtLeast(0.0) / 1000.0) * 250.0)
          .coerceIn(500.0, 750.0)
          .toLong()
        val inEchoGuard = isPlayingAudio.get() || awaitReply.get() || (System.currentTimeMillis() - lastPlaybackEndMs.get()) < 220L

        if (!speaking) {
          if (inEchoGuard) {
            // Speakerphone-safe barge-in: higher threshold + longer confirm window when speaker is on
            // so Unleash's own voice never cuts itself off mid-sentence.
            val bargeThreshold = if (speakerOn) {
              maxOf(speechThreshold * 3.0, 4200.0)
            } else {
              maxOf(speechThreshold * 2.0, 2400.0)
            }
            val bargeFramesNeeded = if (speakerOn) 4 else 3
            if (rms > bargeThreshold) {
              bargeStreak += 1
              bargeFrames.add(frameCopy)
              if (bargeStreak >= bargeFramesNeeded) {
                // Confirmed barge-in! Cut current TTS immediately & start new turn (don't leave interruptRequested stuck!)
                activeTurnId.incrementAndGet()
                stopPlaybackAndClear()
                interruptRequested = false
                ws.send("{\"type\":\"interrupt\"}")
                awaitReply.set(false)
                ws.send("{\"type\":\"start_turn\"}")
                for (bf in bargeFrames) {
                  ws.send(bf.toByteString(0, bf.size))
                }
                bargeFrames.clear()
                bargeStreak = 0
                speaking = true
                silenceMs = 0L
                turnStartMs = System.currentTimeMillis()
                emitState("listening")
              }
            } else {
              bargeStreak = 0
              bargeFrames.clear()
            }
          } else {
            // Normal listening: maintain pre-roll (300ms) and adapt ambient noise floor
            preRoll.addLast(frameCopy)
            while (preRoll.size > 3) preRoll.removeFirst()

            if (rms > speechThreshold) {
              ws.send("{\"type\":\"start_turn\"}")
              while (preRoll.isNotEmpty()) {
                val pf = preRoll.removeFirst()
                ws.send(pf.toByteString(0, pf.size))
              }
              speaking = true
              silenceMs = 0L
              turnStartMs = System.currentTimeMillis()
              emitState("listening")
            } else {
              noiseFloor = (noiseFloor * 0.92 + rms * 0.08).coerceIn(150.0, 1600.0)
            }
          }
        } else {
          // Actively streaming user's voice frames live to laptop RAM!
          ws.send(frameCopy.toByteString(0, frameCopy.size))
          if (rms > speechThreshold * 0.85) {
            silenceMs = 0L
          } else {
            silenceMs += 100L
          }
          val turnAge = System.currentTimeMillis() - turnStartMs
          if (silenceMs >= dynamicSilenceCutoff || turnAge >= 20000L) {
            interruptRequested = false
            ws.send("{\"type\":\"end_turn\"}")
            speaking = false
            awaitReply.set(true)
            emitState("thinking")
          }
        }
      }
      return !loopActive // true if user hung up cleanly; false triggers HTTP fallback
    } catch (_: Throwable) {
      return false
    } finally {
      try { aec?.release() } catch (_: Throwable) {}
      try { ns?.release() } catch (_: Throwable) {}
      try {
        audioRecord?.stop()
        audioRecord?.release()
      } catch (_: Throwable) {}
      stopPlaybackAndClear()
      playQueue.offer(sentinel)
      try { playerWorker.join(1500L) } catch (_: Throwable) {}
      try { ws.close(1000, "call_ended") } catch (_: Throwable) {}
    }
  }

  private fun uploadAndPlayVoiceStream(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    audioFile: File
  ): Boolean {
    val boundary = "----UnleashBoundary${UUID.randomUUID().toString().replace("-", "")}"
    var conn: HttpURLConnection? = null
    val playQueue = LinkedBlockingQueue<File>()
    val sentinel = File(cacheDir, "__unleash_eof__")
    val chunkFiles = ArrayList<File>()
    var playerThread: Thread? = null
    return try {
      val url = URL("$baseUrl/api/mobile/voice-audio-stream")
      conn = (url.openConnection() as HttpURLConnection).apply {
        requestMethod = "POST"
        doOutput = true
        doInput = true
        connectTimeout = 8000
        readTimeout = 90000
        setRequestProperty("X-Unleash-Token", token)
        setRequestProperty("X-Unleash-Device-Id", deviceId)
        setRequestProperty("X-Unleash-Device-Name", deviceName)
        setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
      }
      DataOutputStream(conn.outputStream).use { out ->
        out.writeBytes("--$boundary\r\n")
        out.writeBytes("Content-Disposition: form-data; name=\"audio\"; filename=\"turn.m4a\"\r\n")
        out.writeBytes("Content-Type: audio/m4a\r\n\r\n")
        FileInputStream(audioFile).use { fis ->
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
      if (code !in 200..299) return false

      // Parallel player drains queued sentence WAVs as they stream in from the laptop
      playerThread = Thread({
        try {
          while (loopActive && !interruptRequested) {
            val next = playQueue.poll(500, TimeUnit.MILLISECONDS) ?: continue
            if (next.absolutePath == sentinel.absolutePath) break
            if (next.exists() && next.length() > 128L) {
              playWavBlocking(next)
            }
            try { next.delete() } catch (_: Throwable) {}
          }
        } catch (_: Throwable) {
          // ignore
        }
      }, "UnleashStreamPlayer").apply {
        isDaemon = true
        start()
      }

      var curTranscript = ""
      val replyAcc = StringBuilder()
      var handledAny = false
      conn.inputStream.bufferedReader(Charsets.UTF_8).use { reader ->
        while (loopActive) {
          val line = reader.readLine() ?: break
          val trimmed = line.trim()
          if (trimmed.isEmpty()) continue
          val ev = try { JSONObject(trimmed) } catch (_: Throwable) { continue }
          when (ev.optString("type", "")) {
            "transcript" -> {
              curTranscript = ev.optString("transcript", "").trim()
              if (curTranscript.isNotEmpty()) {
                handledAny = true
                emitState("thinking", curTranscript, "")
              }
            }
            "chunk" -> {
              handledAny = true
              val idx = ev.optInt("index", chunkFiles.size)
              val txt = ev.optString("text", "").trim()
              if (txt.isNotEmpty()) {
                if (replyAcc.isNotEmpty()) replyAcc.append(" ")
                replyAcc.append(txt)
                emitState("speaking", curTranscript, replyAcc.toString())
              }
              val b64 = if (!ev.isNull("tts_audio_b64")) ev.optString("tts_audio_b64", "") else ""
              val clipId = if (!ev.isNull("tts_clip_id")) ev.optString("tts_clip_id", "") else ""
              val wavFile = File(cacheDir, "unleash_chunk_${System.currentTimeMillis()}_$idx.wav")
              if (!interruptRequested && writeReplyWav(baseUrl, token, deviceId, b64, clipId, wavFile)) {
                chunkFiles.add(wavFile)
                playQueue.offer(wavFile)
              }
            }
            "done" -> {
              val status = ev.optString("status", "")
              if (status == "empty") {
                handledAny = true
              } else {
                val finalReply = ev.optString("reply", "").trim()
                if (finalReply.isNotEmpty()) {
                  emitState("speaking", curTranscript, finalReply)
                }
              }
              break
            }
          }
        }
      }
      playQueue.offer(sentinel)
      try { playerThread.join(60000L) } catch (_: Throwable) {}
      handledAny
    } catch (_: Throwable) {
      playQueue.offer(sentinel)
      try { playerThread?.join(2000L) } catch (_: Throwable) {}
      false
    } finally {
      try { conn?.disconnect() } catch (_: Throwable) {}
      for (f in chunkFiles) {
        try { if (f.exists()) f.delete() } catch (_: Throwable) {}
      }
    }
  }

  private fun uploadVoiceTurn(
    baseUrl: String,
    token: String,
    deviceId: String,
    deviceName: String,
    audioFile: File
  ): JSONObject? {
    val boundary = "----UnleashBoundary${UUID.randomUUID().toString().replace("-", "")}"
    var conn: HttpURLConnection? = null
    return try {
      val url = URL("$baseUrl/api/mobile/voice-audio")
      conn = (url.openConnection() as HttpURLConnection).apply {
        requestMethod = "POST"
        doOutput = true
        doInput = true
        connectTimeout = 8000
        readTimeout = 45000
        setRequestProperty("X-Unleash-Token", token)
        setRequestProperty("X-Unleash-Device-Id", deviceId)
        setRequestProperty("X-Unleash-Device-Name", deviceName)
        setRequestProperty("Content-Type", "multipart/form-data; boundary=$boundary")
      }
      DataOutputStream(conn.outputStream).use { out ->
        out.writeBytes("--$boundary\r\n")
        out.writeBytes("Content-Disposition: form-data; name=\"audio\"; filename=\"turn.m4a\"\r\n")
        out.writeBytes("Content-Type: audio/m4a\r\n\r\n")
        FileInputStream(audioFile).use { fis ->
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
      if (code !in 200..299) return null
      val body = conn.inputStream.bufferedReader(Charsets.UTF_8).use { it.readText() }
      JSONObject(body)
    } catch (_: Throwable) {
      null
    } finally {
      try { conn?.disconnect() } catch (_: Throwable) {}
    }
  }

  private fun writeReplyWav(
    baseUrl: String,
    token: String,
    deviceId: String,
    b64: String,
    clipId: String,
    outFile: File
  ): Boolean {
    try {
      if (b64.isNotEmpty()) {
        val bytes = Base64.decode(b64, Base64.DEFAULT)
        if (bytes.size > 128) {
          FileOutputStream(outFile).use { it.write(bytes) }
          return true
        }
      }
      if (clipId.isNotEmpty()) {
        // Header-only auth keeps pairing token out of URLs & proxy logs
        val url = URL("$baseUrl/api/mobile/tts/$clipId")
        val conn = (url.openConnection() as HttpURLConnection).apply {
          connectTimeout = 5000
          readTimeout = 10000
          setRequestProperty("X-Unleash-Token", token)
          setRequestProperty("X-Unleash-Device-Id", deviceId)
        }
        if (conn.responseCode in 200..299) {
          val bos = ByteArrayOutputStream()
          conn.inputStream.use { inp -> inp.copyTo(bos) }
          conn.disconnect()
          val bytes = bos.toByteArray()
          if (bytes.size > 128) {
            FileOutputStream(outFile).use { it.write(bytes) }
            return true
          }
        }
      }
    } catch (_: Throwable) {
      // ignore
    }
    return false
  }

  private fun playWavBlocking(wavFile: File) {
    releasePlayerSafe()
    val am = try { getSystemService(Context.AUDIO_SERVICE) as AudioManager } catch (_: Throwable) { null }
    val attrs = AudioAttributes.Builder()
      // Always use USAGE_VOICE_COMMUNICATION so Android's hardware AEC actually cancels our own TTS output!
      .setUsage(AudioAttributes.USAGE_VOICE_COMMUNICATION)
      .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
      .build()
    val focusReq = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && am != null) {
      try {
        android.media.AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
          .setAudioAttributes(attrs)
          .setAcceptsDelayedFocusGain(false)
          .setOnAudioFocusChangeListener { /* keep call alive */ }
          .build()
      } catch (_: Throwable) { null }
    } else null
    try {
      applySpeaker(this, speakerOn)
      if (am != null) {
        try {
          if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && focusReq != null) {
            am.requestAudioFocus(focusReq)
          } else {
            @Suppress("DEPRECATION")
            am.requestAudioFocus(null, AudioManager.STREAM_VOICE_CALL, AudioManager.AUDIOFOCUS_GAIN_TRANSIENT_MAY_DUCK)
          }
        } catch (_: Throwable) {}
      }
      val done = Object()
      val finished = java.util.concurrent.atomic.AtomicBoolean(false)
      val mp = MediaPlayer().apply {
        setAudioAttributes(attrs)
        setDataSource(wavFile.absolutePath)
        setOnCompletionListener {
          synchronized(done) {
            finished.set(true)
            done.notifyAll()
          }
        }
        setOnErrorListener { _, _, _ ->
          synchronized(done) {
            finished.set(true)
            done.notifyAll()
          }
          true
        }
        prepare()
        start()
      }
      activePlayer = mp
      synchronized(done) {
        val deadline = System.currentTimeMillis() + 30000L
        while (!finished.get() && loopActive && !interruptRequested && System.currentTimeMillis() < deadline) {
          done.wait(200L)
        }
      }
    } catch (_: Throwable) {
      // ignore
    } finally {
      releasePlayerSafe()
      if (am != null) {
        try {
          if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && focusReq != null) {
            am.abandonAudioFocusRequest(focusReq)
          } else {
            @Suppress("DEPRECATION")
            am.abandonAudioFocus(null)
          }
        } catch (_: Throwable) {}
      }
    }
  }

  private fun startForegroundSafe(id: Int, notif: Notification, forMic: Boolean) {
    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    try {
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && forMic) {
        val hasMic = ContextCompat.checkSelfPermission(
          this,
          Manifest.permission.RECORD_AUDIO
        ) == PackageManager.PERMISSION_GRANTED
        if (hasMic) {
          startForeground(id, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE)
          return
        }
        nm.notify(id, notif)
        stopSelf()
        return
      }
      if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.UPSIDE_DOWN_CAKE) {
        nm.notify(id, notif)
        stopSelf()
        return
      }
      startForeground(id, notif)
    } catch (_: Throwable) {
      try { nm.notify(id, notif) } catch (_: Throwable) {}
      try { stopSelf() } catch (_: Throwable) {}
    }
  }

  private fun cancelNotification(id: Int) {
    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
    nm.cancel(id)
  }

  private fun stopSelfAndCancel() {
    cancelNotification(NOTIF_ID_INCOMING)
    cancelNotification(NOTIF_ID_ONGOING)
    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
      stopForeground(STOP_FOREGROUND_REMOVE)
    } else {
      @Suppress("DEPRECATION")
      stopForeground(true)
    }
    stopSelf()
  }

  private fun ensureChannels() {
    if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
    val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager

    if (nm.getNotificationChannel(CHANNEL_INCOMING) == null) {
      val ringtone = RingtoneManager.getDefaultUri(RingtoneManager.TYPE_RINGTONE)
      val attrs = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_NOTIFICATION_RINGTONE)
        .setContentType(AudioAttributes.CONTENT_TYPE_SONIFICATION)
        .build()
      val ch = NotificationChannel(CHANNEL_INCOMING, "Incoming Unleash Calls", NotificationManager.IMPORTANCE_HIGH).apply {
        description = "Full-screen ringing notifications for incoming calls from your laptop"
        setSound(ringtone, attrs)
        enableVibration(true)
        vibrationPattern = longArrayOf(0, 600, 400, 600, 400, 600)
        lockscreenVisibility = Notification.VISIBILITY_PUBLIC
      }
      nm.createNotificationChannel(ch)
    }

    if (nm.getNotificationChannel(CHANNEL_ONGOING) == null) {
      val ch = NotificationChannel(CHANNEL_ONGOING, "Ongoing Unleash Call", NotificationManager.IMPORTANCE_HIGH).apply {
        description = "Shows the active call timer and Hang Up button in the status bar"
        setSound(null, null)
        enableVibration(false)
        lockscreenVisibility = Notification.VISIBILITY_PUBLIC
      }
      nm.createNotificationChannel(ch)
    }
  }

  private fun buildContentPendingIntent(eventId: String): PendingIntent {
    val openIntent = Intent(this, MainActivity::class.java).apply {
      addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP)
      putExtra(EXTRA_EVENT_ID, eventId)
    }
    val flags = PendingIntent.FLAG_UPDATE_CURRENT or
      (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
    return PendingIntent.getActivity(this, 10, openIntent, flags)
  }

  private fun buildServicePendingIntent(reqCode: Int, action: String, eventId: String, title: String): PendingIntent {
    val intent = Intent(this, UnleashCallService::class.java).apply {
      this.action = action
      putExtra(EXTRA_EVENT_ID, eventId)
      putExtra(EXTRA_TITLE, title)
    }
    val flags = PendingIntent.FLAG_UPDATE_CURRENT or
      (if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) PendingIntent.FLAG_IMMUTABLE else 0)
    return PendingIntent.getService(this, reqCode, intent, flags)
  }

  private fun buildIncomingNotification(eventId: String, title: String, body: String): Notification {
    val fullScreenPi = buildContentPendingIntent(eventId)
    val answerPi = buildServicePendingIntent(11, ACTION_ANSWER, eventId, title)
    val declinePi = buildServicePendingIntent(12, ACTION_DECLINE, eventId, title)

    val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      Notification.Builder(this, CHANNEL_INCOMING)
    } else {
      @Suppress("DEPRECATION")
      Notification.Builder(this)
    }

    builder
      .setSmallIcon(R.mipmap.ic_launcher)
      .setContentTitle(title)
      .setContentText(body)
      .setCategory(Notification.CATEGORY_CALL)
      .setVisibility(Notification.VISIBILITY_PUBLIC)
      .setOngoing(true)
      .setAutoCancel(false)
      .setColor(Color.parseColor("#10B981"))
      .setFullScreenIntent(fullScreenPi, true)
      .setContentIntent(fullScreenPi)

    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
      val caller = Person.Builder().setName(title).setImportant(true).build()
      builder.setStyle(Notification.CallStyle.forIncomingCall(caller, declinePi, answerPi))
    } else {
      @Suppress("DEPRECATION")
      builder.addAction(0, "Decline", declinePi)
      @Suppress("DEPRECATION")
      builder.addAction(0, "Answer", answerPi)
    }
    return builder.build()
  }

  private fun buildOngoingNotification(title: String): Notification {
    val contentPi = buildContentPendingIntent("")
    val hangupPi = buildServicePendingIntent(13, ACTION_HANGUP, "", title)

    val builder = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
      Notification.Builder(this, CHANNEL_ONGOING)
    } else {
      @Suppress("DEPRECATION")
      Notification.Builder(this)
    }

    builder
      .setSmallIcon(R.mipmap.ic_launcher)
      .setContentTitle(title)
      .setContentText("Listening in background")
      .setCategory(Notification.CATEGORY_CALL)
      .setVisibility(Notification.VISIBILITY_PUBLIC)
      .setOngoing(true)
      .setUsesChronometer(true)
      .setWhen(System.currentTimeMillis())
      .setColor(Color.parseColor("#10B981"))
      .setContentIntent(contentPi)

    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
      val caller = Person.Builder().setName(title).setImportant(true).build()
      builder.setStyle(Notification.CallStyle.forOngoingCall(caller, hangupPi))
    } else {
      @Suppress("DEPRECATION")
      builder.addAction(0, "Hang Up", hangupPi)
    }
    return builder.build()
  }
}
