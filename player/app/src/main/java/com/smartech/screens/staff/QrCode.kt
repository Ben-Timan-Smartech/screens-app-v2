package com.smartech.screens.staff

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.Dp
import androidx.compose.ui.unit.dp
import com.google.zxing.BarcodeFormat
import com.google.zxing.EncodeHintType
import com.google.zxing.common.BitMatrix
import com.google.zxing.qrcode.QRCodeWriter
import com.google.zxing.qrcode.decoder.ErrorCorrectionLevel

/**
 * A QR code for [content], drawn black on white with a quiet zone around it
 * (phone cameras need the white border to find the code). Used by the
 * first-run setup screen for phone setup. Encoding a short URL takes well
 * under a millisecond, and it's remembered per [content].
 */
@Composable
fun QrCode(content: String, size: Dp, modifier: Modifier = Modifier) {
    val matrix: BitMatrix? = remember(content) {
        runCatching {
            QRCodeWriter().encode(
                content, BarcodeFormat.QR_CODE, 0, 0,
                mapOf(
                    // We draw our own quiet zone with padding below.
                    EncodeHintType.MARGIN to 0,
                    // M survives a smudged or glare-y screen without making
                    // the code dense.
                    EncodeHintType.ERROR_CORRECTION to ErrorCorrectionLevel.M,
                ),
            )
        }.getOrNull()
    }
    Box(
        modifier
            .clip(RoundedCornerShape(8.dp))
            .background(Color.White)
            .padding(size / 14),
    ) {
        Canvas(Modifier.size(size)) {
            val m = matrix ?: return@Canvas
            val cell = this.size.width / m.width
            for (y in 0 until m.height) {
                var x = 0
                while (x < m.width) {
                    if (!m.get(x, y)) { x++; continue }
                    // Draw each horizontal run as one rect: fewer draw calls
                    // and no hairline seams between neighbouring modules.
                    val start = x
                    while (x < m.width && m.get(x, y)) x++
                    drawRect(
                        color = Color.Black,
                        topLeft = Offset(start * cell, y * cell),
                        size = Size((x - start) * cell, cell + 0.5f),
                    )
                }
            }
        }
    }
}
