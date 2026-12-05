package com.smartech.screens.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class SleepScheduleTest {
    private val h = 3_600_000L
    // Awake 09:30-20:30 on day 0 and day 1 (times as ms from midnight day 0).
    private val block = SleepBlock(
        awakeWindows = listOf(listOf(9 * h + h / 2, 20 * h + h / 2), listOf(33 * h + h / 2, 44 * h + h / 2)),
        coverUntilMs = 48 * h,
    )

    @Test fun no_block_never_sleeps() {
        assertFalse(SleepSchedule.isAsleep(null, 3 * h))
    }

    @Test fun follows_the_windows() {
        assertTrue(SleepSchedule.isAsleep(block, 9 * h))
        assertFalse(SleepSchedule.isAsleep(block, 9 * h + h / 2))          // window start is awake
        assertFalse(SleepSchedule.isAsleep(block, 20 * h))
        assertTrue(SleepSchedule.isAsleep(block, 20 * h + h / 2))          // window end is asleep
        assertTrue(SleepSchedule.isAsleep(block, 26 * h))
        assertFalse(SleepSchedule.isAsleep(block, 40 * h))
    }

    @Test fun stays_awake_past_the_coverage() {
        assertTrue(SleepSchedule.isAsleep(block, 47 * h))
        assertFalse(SleepSchedule.isAsleep(block, 48 * h))
        assertFalse(SleepSchedule.isAsleep(block, 500 * h))
    }

    @Test fun a_tap_wake_beats_everything() {
        assertFalse(SleepSchedule.isAsleep(block, 22 * h, wokenUntilMs = 22 * h + 1))
        assertTrue(SleepSchedule.isAsleep(block, 22 * h, wokenUntilMs = 22 * h))
        val sleepNow = block.copy(override = SleepOverride("sleep", 30 * h))
        assertFalse(SleepSchedule.isAsleep(sleepNow, 12 * h, wokenUntilMs = 13 * h))
    }

    @Test fun cms_overrides_until_they_end() {
        val wake = block.copy(override = SleepOverride("wake", 23 * h))
        assertFalse(SleepSchedule.isAsleep(wake, 22 * h))
        assertTrue(SleepSchedule.isAsleep(wake, 23 * h))
        val sleep = block.copy(override = SleepOverride("sleep", 33 * h + h / 2))
        assertTrue(SleepSchedule.isAsleep(sleep, 12 * h))
        assertFalse(SleepSchedule.isAsleep(sleep, 34 * h))
    }

    @Test fun messages_and_touch_wake() {
        assertEquals("Sleeping. Tap to wake.", SleepSchedule.message(null, hasTouch = true))
        assertEquals("Sleeping. Press any button to wake.", SleepSchedule.message(null, hasTouch = false))
        assertEquals("Hi", SleepSchedule.message(block.copy(message = "Hi"), hasTouch = true))
        assertEquals(10 * 60_000L, SleepSchedule.touchWakeMs(null))
        assertEquals(5 * 60_000L, SleepSchedule.touchWakeMs(block.copy(touchWakeMin = 5)))
        assertEquals(10 * 60_000L, SleepSchedule.touchWakeMs(block.copy(touchWakeMin = 0)))
    }

    @Test fun stored_copy_round_trips_and_signature_ignores_coverage() {
        val withOv = block.copy(override = SleepOverride("wake", 23 * h), message = "Sleeping. Tap to wake.")
        assertEquals(withOv, SleepSchedule.decode(SleepSchedule.encode(withOv)))
        assertEquals(
            SleepSchedule.signature(withOv),
            SleepSchedule.signature(withOv.copy(coverUntilMs = 99 * h, asleep = true)),
        )
        assertNull(SleepSchedule.decode("not json"))
        assertNull(SleepSchedule.decode(""))
        val fromServer = SleepSchedule.decode(
            """{"asleep":true,"awakeWindows":[[1,2]],"coverUntilMs":3,"override":null,""" +
                """"message":"Sleeping. Tap to wake.","messageRemote":"x","touchWakeMin":10,"extra":1}""",
        )
        assertEquals(listOf(listOf(1L, 2L)), fromServer?.awakeWindows)
    }
}
