package com.smartech.screens.data

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json

/**
 * Store sleep (v0.2.28). While a store is shut its screens go black, with
 * "Sleeping. Tap to wake." fading in now and then.
 *
 * The server's /api/state carries this block: the store's awake windows for
 * the next 8 days (epoch ms, already widened by the 30-minute margins), any
 * CMS wake/sleep override, and the message. The player decides for itself, so
 * a box that loses the network keeps to the hours; past [coverUntilMs] it
 * stays awake rather than guess. Null block = this screen never sleeps, or its
 * store has sleep off.
 *
 * Pure Kotlin so it runs in the JVM unit tests.
 */
@Serializable
data class SleepBlock(
    /** The server's view when it built the block. The player works it out itself. */
    val asleep: Boolean = false,
    /** [[startMs, endMs], ...] when screens should be awake. */
    val awakeWindows: List<List<Long>> = emptyList(),
    /** The windows cover up to here. Later than this: stay awake. */
    val coverUntilMs: Long = 0L,
    /** A CMS "Wake store" / "Sleep now", or an event holding the screen. */
    val override: SleepOverride? = null,
    val message: String? = null,
    val messageRemote: String? = null,
    /** A tap wakes the screen until this many minutes after the last touch. */
    val touchWakeMin: Int = 10,
)

@Serializable
data class SleepOverride(
    /** "wake" or "sleep". */
    val mode: String = "",
    val untilMs: Long = 0L,
)

object SleepSchedule {
    const val DEFAULT_TOUCH_WAKE_MIN = 10
    const val MESSAGE_TOUCH = "Sleeping. Tap to wake."
    const val MESSAGE_REMOTE = "Sleeping. Press any button to wake."

    private val json = Json { ignoreUnknownKeys = true; explicitNulls = false }

    /**
     * Should the screen be black at [nowMs] (server time)?
     *
     * In order: a tap wake beats everything; then a CMS override; then past
     * the coverage the screen stays awake; then the windows.
     */
    fun isAsleep(block: SleepBlock?, nowMs: Long, wokenUntilMs: Long = 0L): Boolean {
        if (block == null) return false
        if (nowMs < wokenUntilMs) return false
        val ov = block.override
        if (ov != null && nowMs < ov.untilMs) return ov.mode == "sleep"
        if (nowMs >= block.coverUntilMs) return false
        for (w in block.awakeWindows) {
            if (w.size >= 2 && nowMs >= w[0] && nowMs < w[1]) return false
        }
        return true
    }

    /** How long a tap keeps the screen awake, in ms. */
    fun touchWakeMs(block: SleepBlock?): Long =
        (block?.touchWakeMin?.takeIf { it in 1..240 } ?: DEFAULT_TOUCH_WAKE_MIN) * 60_000L

    fun message(block: SleepBlock?, hasTouch: Boolean): String =
        if (hasTouch) block?.message?.takeIf { it.isNotBlank() } ?: MESSAGE_TOUCH
        else block?.messageRemote?.takeIf { it.isNotBlank() } ?: MESSAGE_REMOTE

    /**
     * What decides whether the stored copy needs rewriting: everything but
     * [SleepBlock.coverUntilMs], which moves on every poll, and the server's
     * own [SleepBlock.asleep].
     */
    fun signature(block: SleepBlock?): String =
        if (block == null) "none" else encode(block.copy(asleep = false, coverUntilMs = 0L))

    fun encode(block: SleepBlock): String = json.encodeToString(SleepBlock.serializer(), block)

    /** Null for null, blank or unreadable input: a bad stored copy never sleeps a screen. */
    fun decode(raw: String?): SleepBlock? {
        if (raw.isNullOrBlank()) return null
        return runCatching { json.decodeFromString(SleepBlock.serializer(), raw) }.getOrNull()
    }
}
