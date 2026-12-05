package com.smartech.screens.data

import com.smartech.screens.util.LogBuffer
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import okhttp3.OkHttpClient
import okhttp3.Request
import java.io.File

/**
 * Pulls the library (brands + videos) from the live demo server's
 * `/api/library`. The on-tablet staff overlay subscribes to [state] so its
 * brand picker and video picker reflect what the CMS shows.
 *
 * Refresh strategy: polled on demand from [refresh]; called from the live
 * sync loop in [PlayerRepository] every few ticks. Last good response is
 * cached in memory AND (v0.2.13) persisted to [cacheFile], so a tablet that
 * boots with no network shows the full last-saved catalogue in the picker
 * instead of the hardcoded fallback set.
 */
class RemoteLibrary(
    private val httpClient: OkHttpClient,
    // v0.2.13: on-disk cache of the last good /api/library. Null disables
    // persistence (e.g. previews / tests) — the in-memory cache still applies.
    private val cacheFile: File? = null,
) {
    @Serializable
    data class Library(
        val brands: List<RemoteBrand> = emptyList(),
        val videos: List<RemoteVideo> = emptyList(),
    )

    @Serializable
    data class RemoteBrand(
        val id: String,
        val name: String,
        val videos: Int = 0,
        val products: List<String> = emptyList(),
        // v0.1.63: tm:rw brand logo, merged server-side into /api/library.
        // Carried through now so it's available when the tablet brand grid
        // gains logo rendering (Phase 2 content-library rework). Null when
        // tm:rw has no logo for the brand or no API key is configured.
        val logoUrl: String? = null,
    )

    @Serializable
    data class RemoteVideo(
        val id: String,
        val title: String,
        // v0.2.14: "video" (default) or "image" — lets the picker badge stills.
        val type: String = "video",
        val brand: String? = null,
        val product: String? = null,
        // mediaUrl is null for tm:rw "pending" videos (assigned in the
        // asset manager but not yet in the Drive folder) — they can't be
        // pushed until the file lands, so the picker shows them disabled.
        val mediaUrl: String? = null,
        val sizeMb: Double? = null,
        val filename: String? = null,
        val durationSec: Double? = null,
        val width: Int? = null,
        val height: Int? = null,
        // v0.1.67: tm:rw asset-manager tags (server merges these into
        // /api/library). productLine groups videos in the picker;
        // tmrwActive = registered + live; tmrwAssigned = the asset
        // manager knows this file (else it's an "orphan" in the Drive
        // folder); pendingSync = assigned but no streamable file yet.
        // Defaults keep fallback/legacy payloads behaving normally.
        val productLine: String? = null,
        val tmrwActive: Boolean = false,
        val tmrwAssigned: Boolean = true,
        val pendingSync: Boolean = false,
        // v0.1.69: "brand" → Brand global videos; "family"/"product" →
        // grouped under their product; null on orphan/fallback.
        val tmrwScope: String? = null,
        // v0.1.71: extra asset-manager columns surfaced in the picker's
        // list view. sku = the product SKU; tmrwOrientation/tmrwResolution
        // are tm:rw's own values, used as a fallback for pending videos
        // that have no scanned width/height yet.
        val sku: String? = null,
        val tmrwOrientation: String? = null,
        val tmrwResolution: String? = null,
        // v0.1.77: product packshot — the tm:rw main product image, served
        // as a small public thumbnail URL. Shown in the content picker; null
        // for brand/orphan videos (falls back to the brand logo / monogram).
        val packshotUrl: String? = null,
    )

    private val json = Json { ignoreUnknownKeys = true; explicitNulls = false }

    private val _state = MutableStateFlow(Library())
    val state: StateFlow<Library> = _state

    // v0.2.27: the ETag of the library in [state] and the server it came from,
    // sent back as If-None-Match. Every screen refreshes every 5 minutes, and
    // without this each refresh downloaded the whole library (~300 KB, about
    // 23 GB a day across the fleet) even when nothing had changed. Now an
    // unchanged library is a tiny 304. Saved next to [cacheFile] so it
    // survives a restart along with the library it belongs to.
    @Volatile private var etag: String? = null
    @Volatile private var etagBase: String? = null
    private val etagFile: File? = cacheFile?.let { File(it.path + ".etag") }

    private fun haveLibrary(): Boolean =
        _state.value.brands.isNotEmpty() || _state.value.videos.isNotEmpty()

    suspend fun refresh(serverUrl: String?) {
        if (serverUrl.isNullOrBlank()) return
        val base = serverUrl.trimEnd('/')
        runCatching {
            val builder = Request.Builder().url("$base/api/library")
            ifNoneMatchFor(base, haveLibrary(), etagBase, etag)?.let { builder.header("If-None-Match", it) }
            httpClient.newCall(builder.build()).execute().use { r ->
                // Unchanged since our copy: keep it.
                if (r.code == 304) return@use
                if (!r.isSuccessful) throw IllegalStateException("HTTP ${r.code}")
                val raw = r.body?.string() ?: ""
                val lib = json.decodeFromString<Library>(raw)
                // Mirror absolute URLs so tablets can fetch directly.
                // v0.1.67: mediaUrl is now nullable (tm:rw "pending"
                // videos have none) — leave those null rather than
                // fabricating a URL.
                val items = lib.videos.map { v ->
                    val m = v.mediaUrl
                    val url = when {
                        m.isNullOrBlank() -> null
                        m.startsWith("http") -> m
                        m.startsWith("/") -> base + m
                        else -> "$base/$m"
                    }
                    v.copy(mediaUrl = url)
                }
                _state.value = lib.copy(videos = items)
                etag = r.header("ETag")?.takeIf { it.isNotBlank() }
                etagBase = base
                writeCache(_state.value)
                LogBuffer.i("RemoteLibrary", "Fetched ${items.size} videos across ${lib.brands.size} brands")
            }
        }.onFailure { LogBuffer.throttledW("RemoteLibrary", "library-refresh-fail", "Refresh failed: ${it.message}") }
    }

    /** Persist the current library to disk (best-effort) so it survives a
     *  reboot and is available to the picker before the next network fetch. */
    private fun writeCache(lib: Library) {
        val f = cacheFile ?: return
        // The saved ETag goes first and comes back last, so a crash in between
        // leaves no ETag (a full download next time), never an ETag that
        // belongs to a different library.
        etagFile?.let { side -> runCatching { side.delete() } }
        val saved = runCatching { f.writeText(json.encodeToString(Library.serializer(), lib)) }
            .onFailure { LogBuffer.throttledW("RemoteLibrary", "library-cache-write-fail", "Cache write failed: ${it.message}") }
            .isSuccess
        val e = etag
        val b = etagBase
        if (saved && e != null && b != null) {
            etagFile?.let { side -> runCatching { side.writeText(formatSaved(b, e)) } }
        }
    }

    /** Hydrate [state] from the on-disk cache when we have no live data yet.
     *  Lets the brand/video picker show the full saved catalogue on a
     *  no-network boot instead of the hardcoded fallback. No-op once a live
     *  refresh has populated [state]. Does its own file I/O — call off the
     *  main thread. */
    fun loadCache() {
        val f = cacheFile ?: return
        if (_state.value.brands.isNotEmpty() || _state.value.videos.isNotEmpty()) return
        if (!f.exists()) return
        runCatching {
            val lib = json.decodeFromString<Library>(f.readText())
            if (lib.brands.isNotEmpty() || lib.videos.isNotEmpty()) {
                _state.value = lib
                etagFile?.takeIf { it.exists() }?.let { side ->
                    parseSaved(side.readText())?.let { (b, e) -> etagBase = b; etag = e }
                }
                LogBuffer.i("RemoteLibrary", "Loaded cached library: ${lib.videos.size} videos, ${lib.brands.size} brands")
            }
        }.onFailure { LogBuffer.throttledW("RemoteLibrary", "library-cache-read-fail", "Cache read failed: ${it.message}") }
    }

    companion object {
        /** The If-None-Match to send, or null for a full download. Only when
         *  we hold a library that came from this same server with an ETag:
         *  a library from another server carries that server's video links. */
        fun ifNoneMatchFor(base: String, haveLibrary: Boolean, savedBase: String?, savedEtag: String?): String? =
            if (haveLibrary && !savedEtag.isNullOrBlank() && savedBase == base) savedEtag else null

        /** The saved ETag file: the server on the first line, the ETag on the second. */
        fun formatSaved(base: String, etag: String): String =
            listOf(base, etag).joinToString(System.lineSeparator())

        fun parseSaved(text: String): Pair<String, String>? {
            val lines = text.lines().map { it.trim() }.filter { it.isNotEmpty() }
            if (lines.size != 2) return null
            return lines[0] to lines[1]
        }
    }
}
