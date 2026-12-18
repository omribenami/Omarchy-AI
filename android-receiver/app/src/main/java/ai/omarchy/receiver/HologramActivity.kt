package ai.omarchy.receiver

import android.annotation.SuppressLint
import android.app.Activity
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.util.Log
import android.view.View
import android.view.WindowManager
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient

/**
 * A page on this TV's own screen, full screen: Forge's projector holograms
 * without Fully Kiosk or a mirror of the desktop. Omarchy sends the page over
 * the voice link (VoiceLinkService, U frames), so the microphone and her
 * replies keep running while it shows. A new page replaces the old one in
 * place; {"close": true} or Back closes it.
 */
class HologramActivity : Activity() {
    private var web: WebView? = null
    private var shown: String? = null

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        isOpen = true
        window.addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        @Suppress("DEPRECATION")
        window.decorView.systemUiVisibility = (View.SYSTEM_UI_FLAG_FULLSCREEN or View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
            or View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY or View.SYSTEM_UI_FLAG_LAYOUT_STABLE)
        val view = WebView(this).apply {
            setBackgroundColor(Color.BLACK)
            settings.javaScriptEnabled = true
            settings.domStorageEnabled = true
            settings.mediaPlaybackRequiresUserGesture = false
            settings.loadWithOverviewMode = true
            settings.useWideViewPort = true
            webChromeClient = WebChromeClient()
            webViewClient = object : WebViewClient() {
                override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                    if (request.isForMainFrame) {
                        Log.w(TAG, "page did not load: ${error.description}; retrying")
                        view.postDelayed({ shown?.let { view.loadUrl(it) } }, 3_000)
                    }
                }
            }
        }
        web = view
        setContentView(view)
        show(intent)
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        show(intent)
    }

    private fun show(intent: Intent?) {
        if (intent?.getBooleanExtra(EXTRA_CLOSE, false) == true) {
            finish()
            return
        }
        val url = intent?.getStringExtra(EXTRA_URL) ?: return
        if (url == shown) return
        shown = url
        Log.i(TAG, "showing ${url.substringBefore('?')}")
        web?.loadUrl(url)
    }

    override fun onDestroy() {
        isOpen = false
        web?.destroy()
        web = null
        super.onDestroy()
    }

    companion object {
        private const val TAG = "OmarchyHologram"
        private const val EXTRA_URL = "url"
        private const val EXTRA_CLOSE = "close"

        @Volatile private var isOpen = false

        /** Show `url`, or close the screen when `url` is null. */
        fun open(context: Context, url: String?) {
            if (url == null && !isOpen) return
            val intent = Intent(context, HologramActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP)
            if (url == null) intent.putExtra(EXTRA_CLOSE, true) else intent.putExtra(EXTRA_URL, url)
            context.startActivity(intent)
        }
    }
}
