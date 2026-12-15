package com.bravebrand.posprinter

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import android.util.Log
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Prints the CS kitchen slips in the background (Android + Epson), the way
 * the old Shopster POS app's background job did: a foreground service with a
 * standing notification keeps polling and printing with the screen locked,
 * the app in the background, or the app swiped away from recent apps, and it
 * comes back after the tablet restarts ([CsSlipBootReceiver]).
 *
 * Every [intervalMs] (60 s) it asks `GET /api/cs-slips/pending?confirm=1`,
 * draws each slip ([SlipRenderer]), prints it ([EpsonJob]) and confirms it
 * (`POST /api/cs-slips/<id>/printed`).  A slip is only counted printed once
 * confirmed; one that could not print (printer off, no paper, no network) is
 * handed out again by the server a few minutes later, so nothing is lost.
 *
 * The app's till screen starts it (BravePosPrinterModule.startCsSlipService)
 * with the API address, the tablet's sign-in token and the kitchen printer,
 * kept in SharedPreferences so the service can restart without the app.
 */
class CsSlipService : Service() {

    companion object {
        private const val TAG = "BravePosCsSlips"
        const val PREFS = "bravepos_cs_slips"
        private const val CHANNEL = "bravepos_cs_slips"
        private const val ALERTS = "bravepos_cs_slips_alerts"
        private const val NOTIFY_ID = 4711
        private const val ALERT_ID = 4712

        fun configure(context: Context, apiRoot: String, token: String, printer: String,
                      rightPad: Int, intervalMs: Long) {
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit()
                .putString("apiRoot", apiRoot.trimEnd('/'))
                .putString("token", token)
                .putString("printer", printer)
                .putInt("rightPad", rightPad)
                .putLong("intervalMs", intervalMs.coerceAtLeast(15_000L))
                .putBoolean("running", true)
                .apply()
        }

        fun start(context: Context) {
            val intent = Intent(context, CsSlipService::class.java)
            if (Build.VERSION.SDK_INT >= 26) context.startForegroundService(intent) else context.startService(intent)
        }

        fun stop(context: Context) {
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).edit().putBoolean("running", false).apply()
            context.stopService(Intent(context, CsSlipService::class.java))
        }

        fun isWanted(context: Context): Boolean =
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getBoolean("running", false)

        fun lastStatus(context: Context): String =
            context.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString("status", "") ?: ""
    }

    @Volatile private var running = false
    private var worker: Thread? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (!isWanted(this)) {
            stopSelf()
            return START_NOT_STICKY
        }
        try {
            val n = notification("Waiting for kitchen slips")
            if (Build.VERSION.SDK_INT >= 29) {
                startForeground(NOTIFY_ID, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_CONNECTED_DEVICE)
            } else {
                startForeground(NOTIFY_ID, n)
            }
        } catch (t: Throwable) {
            // Android refused a foreground start (e.g. a restart from the
            // background): the app starts it again when it is next opened.
            Log.w(TAG, "could not start in the foreground", t)
            stopSelf()
            return START_NOT_STICKY
        }
        holdLocks()
        if (worker?.isAlive != true) {
            running = true
            worker = Thread({ loop() }, "cs-slips").also { it.start() }
        } else {
            worker?.interrupt()   // new settings: check now
        }
        return START_STICKY
    }

    override fun onTaskRemoved(rootIntent: Intent?) {
        // Swiped away from recent apps: keep printing — that is the point.
        super.onTaskRemoved(rootIntent)
    }

    override fun onDestroy() {
        running = false
        worker?.interrupt()
        try { wakeLock?.let { if (it.isHeld) it.release() } } catch (_: Throwable) {}
        try { wifiLock?.let { if (it.isHeld) it.release() } } catch (_: Throwable) {}
        super.onDestroy()
    }

    // A kitchen printer tablet: keep the CPU and Wi-Fi awake between polls,
    // so a locked screen does not put printing to sleep.
    private fun holdLocks() {
        try {
            if (wakeLock == null) {
                val pm = getSystemService(Context.POWER_SERVICE) as PowerManager
                wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "bravepos:cs-slips").apply {
                    setReferenceCounted(false)
                    acquire()
                }
            }
        } catch (t: Throwable) { Log.w(TAG, "no wake lock", t) }
        try {
            if (wifiLock == null) {
                val wm = applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
                wifiLock = wm.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "bravepos:cs-slips").apply {
                    setReferenceCounted(false)
                    acquire()
                }
            }
        } catch (t: Throwable) { Log.w(TAG, "no wifi lock", t) }
    }

    private fun prefs() = getSharedPreferences(PREFS, Context.MODE_PRIVATE)

    private fun loop() {
        while (running) {
            try {
                tick()
            } catch (t: Throwable) {
                Log.w(TAG, "check failed", t)
                status("Could not check for slips (${t.javaClass.simpleName}); trying again")
            }
            try { Thread.sleep(prefs().getLong("intervalMs", 60_000L)) } catch (_: InterruptedException) {}
        }
    }

    private fun tick() {
        val p = prefs()
        val apiRoot = p.getString("apiRoot", "") ?: ""
        val token = p.getString("token", "") ?: ""
        val printer = p.getString("printer", "") ?: ""
        val rightPad = p.getInt("rightPad", 170)
        if (apiRoot.isEmpty() || token.isEmpty()) {
            status("Not signed in: open BravePOS and sign in")
            return
        }
        if (printer.isEmpty()) {
            status("No kitchen printer set on this tablet")
            return
        }
        val (code, body) = http("GET", "$apiRoot/cs-slips/pending?confirm=1", token, null)
        if (code == 401) {
            signedOut()
            return
        }
        if (code !in 200..299) {
            status("The server answered $code; trying again")
            return
        }
        val slips = JSONArray(body)
        var printed = 0
        for (i in 0 until slips.length()) {
            if (!running) return
            val slip = slips.getJSONObject(i)
            val error = EpsonJob.printBitmap(this, printer, SlipRenderer.render(linesOf(slip), rightPad, boldOf(slip)))
            if (error != null) {
                // Not confirmed, so the server hands these out again shortly.
                status("Printer problem: $error. ${slip.optString("reference")} will print when it is fixed")
                alert("Kitchen printer problem", "$error. Slips will print when it is fixed.")
                return
            }
            printed++
            confirm(apiRoot, token, slip)
        }
        clearAlert()
        val time = SimpleDateFormat("HH:mm", Locale.US).format(Date())
        status(if (printed > 0) "Printed $printed slip${if (printed > 1) "s" else ""} at $time" else "Waiting for kitchen slips · checked $time")
    }

    /** Tell the server the slip printed.  Retried a few times: if it never
     *  gets through, the slip is printed again later — a copy, never a loss. */
    private fun confirm(apiRoot: String, token: String, slip: JSONObject) {
        val body = JSONObject().put("claim", slip.optString("claim")).toString()
        for (attempt in 1..3) {
            try {
                val (code, _) = http("POST", "$apiRoot/cs-slips/${slip.getString("id")}/printed", token, body)
                if (code in 200..299 || code == 400) return
            } catch (t: Throwable) {
                Log.w(TAG, "confirm failed", t)
            }
            try { Thread.sleep(2_000L) } catch (_: InterruptedException) {}
        }
    }

    /** The entries of `lines` the server wants in bold (none from an older server). */
    private fun boldOf(slip: JSONObject): Set<Int> {
        val arr = slip.optJSONArray("bold_lines") ?: return emptySet()
        return (0 until arr.length()).map { arr.optInt(it, -1) }.toSet()
    }

    private fun linesOf(slip: JSONObject): List<String> {
        val arr = slip.optJSONArray("lines")
        if (arr != null && arr.length() > 0) return List(arr.length()) { arr.optString(it) }
        // A server without `lines` (never expected): the essentials.
        val out = mutableListOf(slip.optString("reference"), slip.optString("when"), "Items:")
        val items = slip.optJSONArray("items") ?: JSONArray()
        for (i in 0 until items.length()) {
            val item = items.getJSONObject(i)
            out.add((if (item.optBoolean("addon")) "  --- " else "\u2022 ${item.optInt("qty", 1)}x - ") + item.optString("name"))
        }
        out.add("========================")
        return out
    }

    private fun http(method: String, url: String, token: String, body: String?): Pair<Int, String> {
        val conn = URL(url).openConnection() as HttpURLConnection
        try {
            conn.requestMethod = method
            conn.connectTimeout = 15_000
            conn.readTimeout = 20_000
            conn.setRequestProperty("Authorization", "Bearer $token")
            conn.setRequestProperty("Accept", "application/json")
            if (body != null) {
                conn.doOutput = true
                conn.setRequestProperty("Content-Type", "application/json")
                conn.outputStream.use { it.write(body.toByteArray(Charsets.UTF_8)) }
            }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else conn.errorStream
            val text = stream?.bufferedReader(Charsets.UTF_8)?.use { it.readText() } ?: ""
            return code to text
        } finally {
            conn.disconnect()
        }
    }

    /** The tablet's sign-in ended (PIN reset, signed out elsewhere): stop, and
     *  leave a notification that says so instead of failing quietly. */
    private fun signedOut() {
        running = false
        prefs().edit().putBoolean("running", false).apply()
        status("Stopped: this tablet was signed out")
        alert("Kitchen slips stopped", "This tablet was signed out. Open BravePOS and sign in to the CS branch.")
        stopSelf()
    }

    private fun status(text: String) {
        prefs().edit().putString("status", text).apply()
        try {
            (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).notify(NOTIFY_ID, notification(text))
        } catch (t: Throwable) { Log.w(TAG, "notify failed", t) }
    }

    private fun alert(title: String, text: String) {
        try {
            ensureChannels()
            val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, ALERTS) else Notification.Builder(this)
            b.setSmallIcon(applicationInfo.icon).setContentTitle(title).setContentText(text)
                .setStyle(Notification.BigTextStyle().bigText(text)).setAutoCancel(true)
            openAppIntent()?.let { b.setContentIntent(it) }
            (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).notify(ALERT_ID, b.build())
        } catch (t: Throwable) { Log.w(TAG, "alert failed", t) }
    }

    private fun clearAlert() {
        try { (getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager).cancel(ALERT_ID) } catch (_: Throwable) {}
    }

    private fun notification(text: String): Notification {
        ensureChannels()
        val b = if (Build.VERSION.SDK_INT >= 26) Notification.Builder(this, CHANNEL) else Notification.Builder(this)
        b.setSmallIcon(applicationInfo.icon)
            .setContentTitle("BravePOS kitchen slips")
            .setContentText(text)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
        openAppIntent()?.let { b.setContentIntent(it) }
        return b.build()
    }

    private fun openAppIntent(): PendingIntent? {
        val launch = packageManager.getLaunchIntentForPackage(packageName) ?: return null
        return PendingIntent.getActivity(this, 0, launch,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
    }

    private fun ensureChannels() {
        if (Build.VERSION.SDK_INT < 26) return
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        if (nm.getNotificationChannel(CHANNEL) == null) {
            nm.createNotificationChannel(NotificationChannel(CHANNEL, "Kitchen slips (running)", NotificationManager.IMPORTANCE_LOW))
        }
        if (nm.getNotificationChannel(ALERTS) == null) {
            nm.createNotificationChannel(NotificationChannel(ALERTS, "Kitchen slip problems", NotificationManager.IMPORTANCE_HIGH))
        }
    }
}

/** After the tablet restarts, carry on printing if it was printing before. */
class CsSlipBootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != Intent.ACTION_BOOT_COMPLETED && intent.action != "android.intent.action.MY_PACKAGE_REPLACED") return
        if (!CsSlipService.isWanted(context)) return
        try {
            CsSlipService.start(context)
        } catch (t: Throwable) {
            Log.w("BravePosCsSlips", "could not start after boot", t)
        }
    }
}
