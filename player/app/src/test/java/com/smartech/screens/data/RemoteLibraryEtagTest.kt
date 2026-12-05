package com.smartech.screens.data

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

/** v0.2.27: the library refresh sends If-None-Match only when it's safe to
 *  keep the copy we hold. */
class RemoteLibraryEtagTest {
    private val base = "https://screens.smartechworld.com"

    @Test fun sends_the_etag_for_a_library_from_the_same_server() {
        assertEquals("\"lib-abc\"", RemoteLibrary.ifNoneMatchFor(base, true, base, "\"lib-abc\""))
    }

    @Test fun downloads_in_full_when_it_has_nothing_to_keep() {
        assertNull(RemoteLibrary.ifNoneMatchFor(base, false, base, "\"lib-abc\""))   // no library yet
        assertNull(RemoteLibrary.ifNoneMatchFor(base, true, base, null))             // no ETag
        assertNull(RemoteLibrary.ifNoneMatchFor(base, true, base, " "))
        assertNull(RemoteLibrary.ifNoneMatchFor(base, true, null, "\"lib-abc\""))
    }

    @Test fun a_library_from_another_server_is_downloaded_again() {
        // Its video links point at the other server.
        assertNull(RemoteLibrary.ifNoneMatchFor(base, true, "https://old.example", "\"lib-abc\""))
    }

    @Test fun the_saved_etag_round_trips() {
        val text = RemoteLibrary.formatSaved(base, "\"lib-abc\"")
        assertEquals(base to "\"lib-abc\"", RemoteLibrary.parseSaved(text))
        assertEquals(base to "\"lib-abc\"", RemoteLibrary.parseSaved(text + System.lineSeparator()))
    }

    @Test fun a_damaged_saved_etag_is_ignored() {
        assertNull(RemoteLibrary.parseSaved(""))
        assertNull(RemoteLibrary.parseSaved(base))
        assertNull(RemoteLibrary.parseSaved(listOf(base, "\"a\"", "extra").joinToString(System.lineSeparator())))
    }
}
