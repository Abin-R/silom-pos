package com.bravebrand.posprinter

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Color
import android.graphics.Paint
import android.graphics.Typeface
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.StaticLayout
import android.text.TextPaint
import android.text.style.StyleSpan

/**
 * Draws a CS kitchen slip — the text lines the server sends, in Shopster's
 * layout (bravepos.cs_orders.slip_lines) — into a bitmap for the Epson.
 *
 * Drawn here, not by the app screen (react-native-view-shot), so it works
 * with the screen off and the app closed.  An image and not printer text,
 * because the TM-T82X has no Thai font: Android's own fonts draw the Thai.
 * Same geometry as the till's receipts: 576 dots wide, 20 left, and the
 * tablet's right padding (default 170) where this printer clips.  The lines
 * in `bold` (the server's bold_lines: the customer's comment) draw in bold.
 */
object SlipRenderer {
    private const val WIDTH = 576
    private const val LEFT = 20
    private const val TOP = 24
    private const val TEXT_SIZE = 24f

    fun render(lines: List<String>, rightPad: Int, bold: Set<Int> = emptySet()): Bitmap {
        val textWidth = (WIDTH - LEFT - rightPad).coerceAtLeast(240)
        val paint = TextPaint(Paint.ANTI_ALIAS_FLAG).apply {
            color = Color.BLACK
            textSize = TEXT_SIZE
            typeface = Typeface.DEFAULT
        }
        // Blank lines keep their height.
        val text = SpannableStringBuilder()
        lines.forEachIndexed { i, line ->
            if (i > 0) text.append("\n")
            val start = text.length
            text.append(if (line.isEmpty()) " " else line)
            if (i in bold) text.setSpan(StyleSpan(Typeface.BOLD), start, text.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
        }
        val layout = StaticLayout.Builder.obtain(text, 0, text.length, paint, textWidth)
            .setLineSpacing(4f, 1f)
            .setIncludePad(true)
            .build()
        val bitmap = Bitmap.createBitmap(WIDTH, layout.height + TOP * 2, Bitmap.Config.ARGB_8888)
        val canvas = Canvas(bitmap)
        canvas.drawColor(Color.WHITE)
        canvas.save()
        canvas.translate(LEFT.toFloat(), TOP.toFloat())
        layout.draw(canvas)
        canvas.restore()
        return bitmap
    }
}
