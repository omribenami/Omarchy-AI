package ai.omarchy.receiver

import android.app.Activity
import android.content.Intent
import android.os.Bundle

/**
 * Starts the voice link (VoiceLinkService) and closes at once, so whatever
 * was on screen comes back. Android lets a service use the microphone in the
 * background only when it started while one of the app's screens was
 * visible; this is that screen. Omarchy opens it over adb (only the shell may:
 * see the manifest), with the link's settings the first time:
 *   am start -n ai.omarchy.receiver/.VoiceLinkActivity --es host H --ei port P --es key K --es pin SHA256
 */
class VoiceLinkActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val host = intent.getStringExtra("host")
        val key = intent.getStringExtra("key")
        val pin = intent.getStringExtra("pin")
        if (!host.isNullOrBlank() && !key.isNullOrBlank() && !pin.isNullOrBlank()) {
            VoiceLinkService.save(this, host, intent.getIntExtra("port", 8766), key, pin)
        }
        if (intent.getBooleanExtra("probe", false)) {
            startForegroundService(Intent(this, VoiceLinkService::class.java).putExtra("probe", true))
        } else if (intent.getBooleanExtra("stop", false)) {
            stopService(Intent(this, VoiceLinkService::class.java))
        } else {
            startForegroundService(Intent(this, VoiceLinkService::class.java))
        }
        finish()
        overridePendingTransition(0, 0)
    }
}
