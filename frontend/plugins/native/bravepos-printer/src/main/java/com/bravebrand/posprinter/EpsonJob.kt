package com.bravebrand.posprinter

import android.content.Context
import android.graphics.Bitmap
import android.util.Log
import com.epson.epos2.Epos2CallbackCode
import com.epson.epos2.Epos2Exception
import com.epson.epos2.printer.Printer
import com.epson.epos2.printer.PrinterStatusInfo
import com.epson.epos2.printer.ReceiveListener

/**
 * One Epson print at a time for the whole app.  The printer takes one
 * connection at a time, so the till screen's prints (BravePosPrinterModule)
 * and the background CS kitchen-slip printer (CsSlipService) share [LOCK].
 *
 * [printBitmap] is the background printer's path: same Printer settings and
 * addImage call as BravePosPrinterModule.printImage, but blocking and without
 * React Native, so it runs with the app closed.
 */
object EpsonJob {
    val LOCK = Object()
    private const val TAG = "BravePosPrinter"
    private const val PRINT_TIMEOUT_MS = 20_000L

    /** Print [bitmap] on [target] ("TCP:192.168.1.62", "USB:…"): null when it
     *  printed, otherwise why not.  Call from a worker thread. */
    fun printBitmap(context: Context, target: String, bitmap: Bitmap): String? {
        synchronized(LOCK) {
            var printer: Printer? = null
            val callbackLock = Object()
            var resultCode = -1
            var fired = false
            try {
                val p = Printer(Printer.TM_T82, EposShim.MODEL_ANK, context.applicationContext)
                printer = p
                p.setReceiveEventListener(object : ReceiveListener {
                    override fun onPtrReceive(pr: Printer?, code: Int, status: PrinterStatusInfo?, printJobId: String?) {
                        synchronized(callbackLock) {
                            resultCode = code
                            fired = true
                            callbackLock.notifyAll()
                        }
                    }
                })
                p.addImage(
                    bitmap, 0, 0, bitmap.width, bitmap.height,
                    EposShim.COLOR_1, EposShim.MODE_MONO_HIGH_DENSITY, EposShim.HALFTONE_DITHER,
                    EposShim.PARAM_DEFAULT.toDouble(), EposShim.COMPRESS_AUTO,
                )
                p.addCut(EposShim.CUT_FEED)
                p.connect(target, EposShim.PARAM_DEFAULT)
                p.beginTransaction()
                p.sendData(EposShim.PARAM_DEFAULT)
                synchronized(callbackLock) {
                    if (!fired) {
                        try { callbackLock.wait(PRINT_TIMEOUT_MS) } catch (_: InterruptedException) {}
                    }
                }
                return when {
                    !fired -> "no answer from the printer"
                    resultCode == Epos2CallbackCode.CODE_SUCCESS -> null
                    resultCode == Epos2CallbackCode.CODE_ERR_EMPTY -> "out of paper"
                    resultCode == Epos2CallbackCode.CODE_ERR_COVER_OPEN -> "cover open"
                    else -> "printer error $resultCode"
                }
            } catch (e: Epos2Exception) {
                Log.w(TAG, "CS slip print failed (status=${e.errorStatus})", e)
                return "cannot reach the printer (Epos2 ${e.errorStatus})"
            } catch (t: Throwable) {
                Log.w(TAG, "CS slip print failed", t)
                return "${t.javaClass.simpleName}: ${t.message ?: ""}"
            } finally {
                // On this worker thread, not the SDK callback, so a direct
                // disconnect cannot deadlock; it also frees the printer before
                // the next slip connects.
                val p = printer
                if (p != null) {
                    try { p.endTransaction() } catch (_: Throwable) {}
                    try { p.disconnect() } catch (_: Throwable) {}
                    try { p.clearCommandBuffer() } catch (_: Throwable) {}
                    try { p.setReceiveEventListener(null) } catch (_: Throwable) {}
                }
            }
        }
    }
}
