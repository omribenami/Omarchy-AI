package ai.omarchy.receiver

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioManager
import android.media.AudioFormat
import android.media.AudioRecord
import android.media.AudioTrack
import android.media.MediaRecorder
import android.media.audiofx.AcousticEchoCanceler
import android.os.Build
import android.os.IBinder
import android.os.SystemClock
import android.util.Log
import java.io.DataInputStream
import java.io.OutputStream
import java.net.InetSocketAddress
import java.net.Socket
import java.security.MessageDigest
import java.security.cert.X509Certificate
import javax.net.ssl.SSLContext
import javax.net.ssl.SSLSocket
import javax.net.ssl.X509TrustManager
import kotlin.concurrent.thread
import kotlin.math.sqrt

/**
 * The voice link outside a cast (Omarchy's voice/tv_voice.py): this TV's
 * microphone goes to the desktop, which listens for the wake word, and her
 * replies come back and play here. Whatever is on screen (Fully Kiosk with
 * Forge, another app) stays there, unless Omarchy sends a page of its own
 * (U frames: HologramActivity, which needs "display over other apps",
 * granted by adb appops, to open from this background service).
 *
 * Settings come once from Omarchy over adb (VoiceLinkActivity extras) and
 * stay in preferences: host, port, key, and pin, the SHA-256 of the desktop's
 * TLS public key. The link reconnects by itself.
 *
 * Half duplex: while her reply plays (and a moment after) the microphone
 * sends silence, so she does not hear herself through this speaker.
 */
class VoiceLinkService : Service() {
    @Volatile private var running = false
    @Volatile private var socket: Socket? = null
    @Volatile private var playingUntil = 0L
    private var track: AudioTrack? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        startForeground(NOTIFICATION_ID, notification(), foregroundTypes())
        if (intent?.getBooleanExtra("probe", false) == true) {
            thread(name = "voice-link-probe", isDaemon = true) { probe() }
            return START_NOT_STICKY
        }
        if (!running) {
            running = true
            thread(name = "voice-link", isDaemon = true) { loop() }
        }
        return START_STICKY
    }

    override fun onDestroy() {
        running = false
        runCatching { socket?.close() }
        super.onDestroy()
    }

    private fun foregroundTypes(): Int =
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R) {
            ServiceInfo.FOREGROUND_SERVICE_TYPE_MICROPHONE or ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PLAYBACK
        } else 0

    private fun notification(): Notification {
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Omarchy voice", NotificationManager.IMPORTANCE_MIN))
        return Notification.Builder(this, CHANNEL)
            .setSmallIcon(android.R.drawable.ic_btn_speak_now)
            .setContentTitle("Omarchy is listening for her name")
            .setOngoing(true)
            .build()
    }

    private fun loop() {
        var backoff = 2_000L
        while (running) {
            val s = settings(this)
            if (s == null) {
                Log.w(TAG, "no voice link settings yet; waiting")
                SystemClock.sleep(30_000)
                continue
            }
            try {
                session(s)
                backoff = 2_000L
            } catch (e: Exception) {
                Log.w(TAG, "voice link to ${s.host}:${s.port} ended: ${e.message}")
            }
            runCatching { socket?.close() }
            socket = null
            SystemClock.sleep(backoff)
            backoff = minOf(backoff * 2, 30_000L)
        }
    }

    private fun session(s: Settings) {
        val ssl = SSLContext.getInstance("TLS").apply { init(null, arrayOf(PinnedTrust(s.pin)), null) }
        val raw = Socket().apply { connect(InetSocketAddress(s.host, s.port), 5_000) }
        val sock = ssl.socketFactory.createSocket(raw, s.host, s.port, true) as SSLSocket
        sock.soTimeout = 10_000
        sock.startHandshake()
        socket = sock
        val out = sock.getOutputStream()
        out.write(("GET /tv-voice HTTP/1.1\r\nHost: ${s.host}:${s.port}\r\nX-Omarchy-TV-Key: ${s.key}\r\n" +
            "Connection: Upgrade\r\nUpgrade: omarchy-tv-voice\r\n\r\n").toByteArray())
        out.flush()
        val input = DataInputStream(sock.getInputStream().buffered())
        val status = readHeaders(input)
        if (!status.contains(" 101")) throw IllegalStateException("desktop answered: $status")
        sock.soTimeout = 0
        Log.i(TAG, "voice link up to ${s.host}:${s.port}")
        val lock = Any()
        fun send(kind: Char, payload: ByteArray, len: Int = payload.size) {
            synchronized(lock) {
                out.write(kind.code)
                out.write(byteArrayOf((len ushr 24).toByte(), (len ushr 16).toByte(), (len ushr 8).toByte(), len.toByte()))
                out.write(payload, 0, len)
                out.flush()
            }
        }
        send('H', """{"device":"${Build.MODEL.replace("\"", "")}"}""".toByteArray())
        val mic = thread(name = "voice-link-mic", isDaemon = true) { microphone(sock, ::send) }
        try {
            speaker(input)
        } finally {
            runCatching { sock.close() }
            mic.join(2_000)
        }
    }

    /** Diagnostics: the level of each capture source in turn (10 s each), logged, nothing played. */
    @Suppress("MissingPermission")
    private fun probe() {
        val sources = listOf("MIC" to MediaRecorder.AudioSource.MIC, "CAMCORDER" to MediaRecorder.AudioSource.CAMCORDER,
            "VOICE_RECOGNITION" to MediaRecorder.AudioSource.VOICE_RECOGNITION,
            "VOICE_COMMUNICATION" to MediaRecorder.AudioSource.VOICE_COMMUNICATION,
            "UNPROCESSED" to MediaRecorder.AudioSource.UNPROCESSED, "DEFAULT" to MediaRecorder.AudioSource.DEFAULT)
        for ((name, source) in sources) for (rate in listOf(16_000, 48_000)) for (channels in listOf(AudioFormat.CHANNEL_IN_MONO, AudioFormat.CHANNEL_IN_STEREO)) {
            val tag = "$name ${rate / 1000}k ${if (channels == AudioFormat.CHANNEL_IN_MONO) "mono" else "stereo"}"
            val min = AudioRecord.getMinBufferSize(rate, channels, AudioFormat.ENCODING_PCM_16BIT)
            if (min <= 0) { Log.i(TAG, "probe $tag: unsupported"); continue }
            val rec = runCatching { AudioRecord(source, rate, channels, AudioFormat.ENCODING_PCM_16BIT, min * 4) }.getOrNull()
            if (rec == null || rec.state != AudioRecord.STATE_INITIALIZED) { Log.i(TAG, "probe $tag: did not open"); rec?.release(); continue }
            rec.startRecording()
            val buf = ShortArray(rate / 10 * (if (channels == AudioFormat.CHANNEL_IN_MONO) 1 else 2))
            val end = SystemClock.elapsedRealtime() + 5_000
            var sum = 0.0; var n = 0L; var peak = 0
            while (SystemClock.elapsedRealtime() < end) {
                val got = rec.read(buf, 0, buf.size)
                for (i in 0 until maxOf(got, 0)) { val v = buf[i].toInt(); sum += v.toDouble() * v; n++; if (kotlin.math.abs(v) > peak) peak = kotlin.math.abs(v) }
            }
            Log.i(TAG, "probe $tag: rms=${sqrt(sum / maxOf(n, 1)).toInt()} peak=$peak device=${rec.routedDevice?.type}")
            rec.stop(); rec.release()
        }
        Log.i(TAG, "probe done")
    }

    private fun readHeaders(input: DataInputStream): String {
        val sb = StringBuilder()
        while (!sb.endsWith("\r\n\r\n")) {
            val b = input.read()
            if (b < 0) throw IllegalStateException("closed during the handshake")
            sb.append(b.toChar())
            if (sb.length > 8192) throw IllegalStateException("headers too long")
        }
        return sb.lineSequence().first()
    }

    /** The microphone, 20 ms frames of 48 kHz mono PCM; silence while her reply plays. */
    @Suppress("MissingPermission")
    private fun microphone(sock: Socket, send: (Char, ByteArray, Int) -> Unit) {
        val rate = 48_000
        val frame = rate / 50 * 2
        val min = AudioRecord.getMinBufferSize(rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT)
        val rec = AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, rate, AudioFormat.CHANNEL_IN_MONO,
            AudioFormat.ENCODING_PCM_16BIT, maxOf(min, frame * 8))
        if (rec.state != AudioRecord.STATE_INITIALIZED) {
            Log.w(TAG, "microphone did not open")
            runCatching { sock.close() }
            return
        }
        val input = pluggedInput(this)
        if (input != null) rec.preferredDevice = input
        Log.i(TAG, "microphone: ${input?.let { "${it.productName} (type ${it.type})" } ?: "built-in"}")
        if (AcousticEchoCanceler.isAvailable()) runCatching { AcousticEchoCanceler.create(rec.audioSessionId)?.enabled = true }
        // A mic plugged in or pulled out: start over on the new one.
        val audio = getSystemService(AudioManager::class.java)
        val known = audio.getDevices(AudioManager.GET_DEVICES_INPUTS).map { it.id }.toSet()
        val watch = object : AudioDeviceCallback() {
            override fun onAudioDevicesAdded(added: Array<out AudioDeviceInfo>) {
                if (added.any { it.isSource && it.id !in known }) runCatching { sock.close() }
            }
            override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) {
                if (removed.any { it.isSource && it.id == input?.id }) runCatching { sock.close() }
            }
        }
        audio.registerAudioDeviceCallback(watch, android.os.Handler(android.os.Looper.getMainLooper()))
        val buf = ByteArray(frame)
        val silent = ByteArray(frame)
        var sum = 0.0
        var count = 0
        var peak = 0
        var nextLog = SystemClock.elapsedRealtime() + 10_000
        rec.startRecording()
        try {
            while (running && !sock.isClosed) {
                val n = rec.read(buf, 0, frame)
                if (n <= 0) continue
                for (i in 0 until n / 2) {
                    val v = (buf[2 * i].toInt() and 0xff) or (buf[2 * i + 1].toInt() shl 8)
                    sum += v.toDouble() * v; count++
                    if (kotlin.math.abs(v) > peak) peak = kotlin.math.abs(v)
                }
                val quiet = SystemClock.elapsedRealtime() < playingUntil
                send('M', if (quiet) silent else buf, n)
                if (SystemClock.elapsedRealtime() >= nextLog) {
                    Log.i(TAG, "microphone rms=${sqrt(sum / maxOf(count, 1)).toInt()} peak=$peak")
                    sum = 0.0; count = 0; peak = 0
                    nextLog = SystemClock.elapsedRealtime() + 10_000
                }
            }
        } catch (e: Exception) {
            Log.i(TAG, "microphone stopped: ${e.message}")
            runCatching { sock.close() }
        } finally {
            audio.unregisterAudioDeviceCallback(watch)
            rec.stop()
            rec.release()
        }
    }

    /** Her speech: A frames are 24 kHz mono PCM, F drops what is queued. */
    private fun speaker(input: DataInputStream) {
        val rate = 24_000
        val t = AudioTrack.Builder()
            .setAudioAttributes(AudioAttributes.Builder()
                .setUsage(AudioAttributes.USAGE_ASSISTANT)
                .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build())
            .setAudioFormat(AudioFormat.Builder().setSampleRate(rate)
                .setChannelMask(AudioFormat.CHANNEL_OUT_MONO)
                .setEncoding(AudioFormat.ENCODING_PCM_16BIT).build())
            .setBufferSizeInBytes(rate * 2 * 2)
            .setTransferMode(AudioTrack.MODE_STREAM)
            .build()
        track = t
        t.play()
        var queuedUntil = 0L
        try {
            while (running) {
                val kind = input.readUnsignedByte().toChar()
                val len = input.readInt()
                if (len < 0 || len > 1 shl 20) throw IllegalStateException("frame of $len bytes")
                val payload = ByteArray(len)
                input.readFully(payload)
                when (kind) {
                    'A' -> {
                        val now = SystemClock.elapsedRealtime()
                        queuedUntil = maxOf(queuedUntil, now) + len * 1000L / (rate * 2)
                        playingUntil = queuedUntil + ECHO_TAIL_MS
                        t.write(payload, 0, payload.size)
                    }
                    'F' -> {
                        t.pause(); t.flush(); t.play()
                        queuedUntil = 0L
                        playingUntil = SystemClock.elapsedRealtime() + ECHO_TAIL_MS
                    }
                    'U' -> runCatching {
                        // A page on this screen (HologramActivity), or {"close": true}.
                        val page = org.json.JSONObject(String(payload, Charsets.UTF_8))
                        HologramActivity.open(this, if (page.optBoolean("close")) null else page.getString("url"))
                    }.onFailure { Log.w(TAG, "page frame not shown: ${it.message}") }
                }
            }
        } finally {
            t.stop()
            t.release()
            track = null
        }
    }

    private class PinnedTrust(private val pin: String) : X509TrustManager {
        override fun checkClientTrusted(chain: Array<out X509Certificate>?, authType: String?) =
            throw java.security.cert.CertificateException("no client certificates")

        override fun checkServerTrusted(chain: Array<out X509Certificate>?, authType: String?) {
            val leaf = chain?.firstOrNull() ?: throw java.security.cert.CertificateException("no certificate")
            val got = MessageDigest.getInstance("SHA-256").digest(leaf.publicKey.encoded)
                .joinToString("") { "%02x".format(it) }
            if (!got.equals(pin, ignoreCase = true)) {
                throw java.security.cert.CertificateException("the desktop's key is not the pinned one")
            }
        }

        override fun getAcceptedIssuers(): Array<X509Certificate> = emptyArray()
    }

    data class Settings(val host: String, val port: Int, val key: String, val pin: String)

    companion object {
        private const val TAG = "OmarchyVoiceLink"
        private const val CHANNEL = "voice-link"
        private const val NOTIFICATION_ID = 7
        private const val ECHO_TAIL_MS = 400L
        private const val PREFS = "voice_link"

        /** A microphone someone plugged in (USB, headset, line in), which beats the built-in one. */
        fun pluggedInput(context: Context): AudioDeviceInfo? {
            val order = listOf(AudioDeviceInfo.TYPE_USB_DEVICE, AudioDeviceInfo.TYPE_USB_HEADSET,
                AudioDeviceInfo.TYPE_WIRED_HEADSET, AudioDeviceInfo.TYPE_LINE_ANALOG, AudioDeviceInfo.TYPE_LINE_DIGITAL)
            val inputs = context.getSystemService(AudioManager::class.java).getDevices(AudioManager.GET_DEVICES_INPUTS)
            return order.firstNotNullOfOrNull { type -> inputs.firstOrNull { it.type == type } }
        }

        fun settings(context: Context): Settings? {
            val p = context.getSharedPreferences(PREFS, Context.MODE_PRIVATE)
            val host = p.getString("host", null) ?: return null
            val key = p.getString("key", null) ?: return null
            val pin = p.getString("pin", null) ?: return null
            return Settings(host, p.getInt("port", 8766), key, pin)
        }

        fun save(context: Context, host: String, port: Int, key: String, pin: String) {
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putString("host", host).putInt("port", port).putString("key", key).putString("pin", pin).apply()
        }
    }
}
