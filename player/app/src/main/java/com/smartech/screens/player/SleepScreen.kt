package com.smartech.screens.player

import androidx.compose.animation.core.Animatable
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.BoxWithConstraints
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.layout.Layout
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.delay
import kotlin.math.roundToInt
import kotlin.random.Random

/**
 * v0.2.28: what a screen shows while its store is shut. Black, with the
 * message fading in for a few seconds every few minutes at a new spot each
 * time, so nothing sits still long enough to mark the panel. Same timing as
 * the web player (app/tv/player.js).
 *
 * Sits inside RotatedRoot, so the message is upright on a rotated mount.
 */
@Composable
fun SleepScreen(message: String) {
    val alpha = remember { Animatable(0f) }
    // Where the message sits, as a share of the free space across and down.
    var spot by remember { mutableStateOf(Offset(0.3f, 0.4f)) }

    LaunchedEffect(Unit) {
        delay(FIRST_SHOW_MS)
        while (true) {
            spot = Offset(Random.nextFloat() * 0.9f + 0.05f, Random.nextFloat() * 0.9f + 0.05f)
            alpha.animateTo(1f, tween(FADE_MS))
            delay(SHOW_MS)
            alpha.animateTo(0f, tween(FADE_MS))
            delay(Random.nextLong(GAP_MIN_MS, GAP_MAX_MS))
        }
    }

    BoxWithConstraints(Modifier.fillMaxSize().background(Color.Black)) {
        // 2.4% of the shorter side, like the web player's 2.4vmin.
        val shorter = if (maxWidth < maxHeight) maxWidth else maxHeight
        val size = with(LocalDensity.current) { (shorter * 0.024f).toSp() }
        val fontSize = if (size.value < 16f) 16.sp else size
        Layout(
            content = {
                Text(
                    text = message,
                    color = Color.White.copy(alpha = 0.5f),
                    fontSize = fontSize,
                    modifier = Modifier.graphicsLayer { this.alpha = alpha.value },
                )
            },
            modifier = Modifier.fillMaxSize(),
        ) { measurables, constraints ->
            val text = measurables.first().measure(constraints.copy(minWidth = 0, minHeight = 0))
            layout(constraints.maxWidth, constraints.maxHeight) {
                val x = ((constraints.maxWidth - text.width) * spot.x).roundToInt().coerceAtLeast(0)
                val y = ((constraints.maxHeight - text.height) * spot.y).roundToInt().coerceAtLeast(0)
                text.place(x, y)
            }
        }
    }
}

private const val FIRST_SHOW_MS = 5_000L
private const val FADE_MS = 2_000
private const val SHOW_MS = 10_000L
private const val GAP_MIN_MS = 150_000L
private const val GAP_MAX_MS = 240_000L
