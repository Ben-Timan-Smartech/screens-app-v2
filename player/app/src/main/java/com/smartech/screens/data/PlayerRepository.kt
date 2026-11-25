package com.smartech.screens.data

import android.content.Context
import android.os.SystemClock
import android.util.Log
import com.smartech.screens.util.DeviceInfo
import com.smartech.screens.util.LogBuffer
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.channels.Channel
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.Flow
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.flow.flowOf
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import okhttp3.HttpUrl.Companion.toHttpUrlOrNull
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import java.io.IOException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import kotlin.random.Random

/**
 * The seam between "what the server says" and "what the player should do right
 * now". Holds the current resolved playlist as a state flow, coordinates cache
 * reconciliation, and owns the registration / ping / settings loops.
 *
 * Single instance, constructed in [com.smartech.screens.ScreensApp].
 */
class PlayerRepository(
    private val appContext: Context,
    val store: DeviceStore,
    val api: DeviceApi,
    val cache: VideoCache,
    val httpClient: okhttp3.OkHttpClient,
    private val traffic: TrafficStats,
) {
    /** Late-bound so ScreensApp can wire Repository ↔ Updater without
     *  a circular constructor dependency. The CMS "update" command
     *  delegates to this. Null = updater not set up yet (early
     *  process boot), in which case we silently no-op. */
    var updater: com.smartech.screens.update.Updater? = null
    /** Library mirror — pulled from the live server, surfaced to staff overlay.
     *  v0.2.13: cached to disk so the picker shows the full saved catalogue on
     *  a no-network boot instead of the hardcoded fallback set. */
    val remoteLibrary: RemoteLibrary = RemoteLibrary(
        httpClient,
        cacheFile = java.io.File(appContext.filesDir, "library-cache.json"),
    )
    sealed class State {
        data object Registering : State()
        data class Playing(val items: List<LocalVideo>, val revision: String) : State()
        data class Empty(val reason: String) : State()
        data class Error(val throwable: Throwable) : State()
    }

    /** A [VideoItem] resolved to a local file path. */
    data class LocalVideo(val item: VideoItem, val file: java.io.File)

    private val _state = MutableStateFlow<State>(State.Registering)
    val state: StateFlow<State> = _state

    /** Cached in-memory copy of the last resolved playlist — the one on
     *  screen. A newer one still downloading is [syncTarget]. */
    @Volatile private var lastPlaylist: PlaylistResponse? = null

    /**
     * First-run registration. Safe to call on every launch — short-circuits if
     * we already have a device token. In demo mode (no real backend configured)
     * this is a no-op; the player uses the hardcoded demo playlist instead.
     */
    suspend fun ensureRegistered(joinCode: String) {
        if (DemoMode.isActive) {
            LogBuffer.i(TAG, "Demo mode active — skipping registration.")
            return
        }
        val existing = store.deviceToken.first()
        if (existing != null) {
            Log.d(TAG, "Device already registered — skipping.")
            return
        }
        val deviceId = store.ensureDeviceId()
        val info = DeviceInfo.snapshot(appContext)
        val location = LocationFields(
            region     = store.locRegion.first(),
            city       = store.locCity.first(),
            storeId    = store.locStoreId.first(),
            concept    = store.locConcept.first(),
            floor      = store.locFloor.first(),
            table      = store.locTable.first(),
            screenCode = store.locScreenCode.first(),
        )
        val req = RegisterRequest(
            joinCode = joinCode,
            deviceId = deviceId,
            orientation = info.orientation,
            ramMb = info.ramMb,
            width = info.widthPx,
            height = info.heightPx,
            location = location,
        )
        val resp = api.register(req)
        store.saveRegistration(resp.deviceToken, resp.screenId)
        LogBuffer.i(TAG, "Registered as screen ${resp.screenId}")
    }

    /** Revision of the live playlist on screen (fully or partly). */
    @Volatile private var lastLiveRevision: Int = -1

    /** v0.2.26: what the heartbeat reports. Same thing, except it stays -1
     *  until something from that revision is actually showing. */
    @Volatile private var reportedRevision: Int = -1

    /** v0.2.26: bumped to make the next poll apply its playlist even when the
     *  revision hasn't moved. [appliedForce] is the last value acted on. */
    private val forceSeq = AtomicInteger(0)
    private val appliedForce = AtomicInteger(0)
    private fun forceNextApply() {
        forceSeq.incrementAndGet()
    }

    // v0.1.78: the empty-items "keeping last good playlist" guard used to log
    // every poll — 58% of all shipped fleet warnings on a screen stuck in
    // that state. Log only when the revision changes so the signal survives
    // without the spam.
    private var lastEmptyItemsLoggedRev: Int = Int.MIN_VALUE

    /**
     * Pull the current playlist from the server. In live mode this only
     * decides what should play; downloads happen on [syncLoop], so a poll
     * never waits for one. Always off the main thread: the watchdog and the
     * staff screens call it from Main.
     */
    suspend fun refreshPlaylist(): Unit = kotlinx.coroutines.withContext(Dispatchers.IO) {
        // Live LAN demo wins if a server URL is configured.
        val serverUrl = store.liveServerUrl.first()
        if (!serverUrl.isNullOrBlank()) {
            refreshLivePlaylist(serverUrl)
        } else if (DemoMode.isActive) {
            refreshDemoPlaylist()
        } else {
            refreshApiPlaylist()
        }
    }

    private suspend fun refreshApiPlaylist() {
        try {
            val etag = store.playlistEtag.first()
            val resp = api.playlist(etag)
            if (resp.code() == 304) {
                Log.d(TAG, "Playlist unchanged (304).")
                // Even if unchanged, make sure current state reflects cached files.
                republish()
                return
            }
            if (!resp.isSuccessful) {
                Log.w(TAG, "Playlist fetch failed: HTTP ${resp.code()}")
                return
            }
            val playlist = resp.body() ?: return
            resp.headers()["ETag"]?.let { store.savePlaylistEtag(it) }
            lastPlaylist = playlist

            // Prefetch all videos before publishing so the player never starts on
            // something it can't actually play. Progressive download happens below.
            for (video in playlist.items) {
                try {
                    cache.ensure(video)
                } catch (t: Throwable) {
                    Log.e(TAG, "Cache download failed for ${video.id}", t)
                    runCatching { api.logEvent(DeviceEvent("ERROR", video.id, t.message)) }
                }
            }

            cache.trim()

            publish(playlist)
        } catch (t: Throwable) {
            Log.e(TAG, "refreshPlaylist failed", t)
            if (_state.value !is State.Playing) _state.value = State.Error(t)
        }
    }

    /**
     * v0.1.73: drop a corrupt cached video and re-pull a clean copy.
     * Called by the watchdog when ExoPlayer reports a bad source file
     * (truncated/corrupt MP4 → ERROR_CODE_IO_READ_POSITION_OUT_OF_RANGE).
     * Purges the bytes, immediately re-publishes WITHOUT the video so the
     * player stops hammering the bad file (publish() drops anything not
     * in the cache), then the sync queue downloads it again — once it
     * lands clean it rejoins the rotation.
     *
     * v0.2.26: the first purge of a file retries straight away. A file that
     * needs purging again is most likely bad at the source, so it waits:
     * downloading the same bytes every few minutes helps nobody.
     */
    fun invalidateCachedVideo(videoId: String) {
        liveScope.launch {
            runCatching {
                synchronized(cache.lock) {
                    val onScreen = (_state.value as? State.Playing)?.items?.firstOrNull { it.item.id == videoId }
                    val item = onScreen?.item
                        ?: lastPlaylist?.items?.firstOrNull { it.id == videoId }
                        ?: syncTarget?.playlist?.items?.firstOrNull { it.id == videoId }
                    if (item != null) {
                        cache.invalidate(onScreen?.file ?: cache.file(item))
                        val key = cache.key(item)
                        val times = (purges[key] ?: 0) + 1
                        purges[key] = times
                        if (times <= 1) {
                            retries.remove(key)
                        } else {
                            val wait = if (times == 2) RETRY_MAX_MS else PURGE_LONG_MS
                            retries[key] = Retry(times, SystemClock.elapsedRealtime() + spread(wait))
                        }
                    }
                    syncTarget?.let { it.shown = it.shown - videoId }
                }
                _downloadFailures.update { it - videoId }
                // Re-publish current playlist sans the now-missing file.
                republish()
                if (syncTarget != null) kickSync() else refreshPlaylist()
            }.onFailure { LogBuffer.w(TAG, "Re-pull after invalidate($videoId) failed: ${it.message}") }
        }
    }

    /** The playlist's items that can play now, each with its file. v0.2.26: an
     *  item whose new version is still downloading keeps the copy it's playing. */
    private fun localItems(playlist: PlaylistResponse): List<LocalVideo> {
        val onScreen = (_state.value as? State.Playing)?.items.orEmpty()
        return playlist.items.mapNotNull { v ->
            if (cache.has(v)) {
                LocalVideo(v, cache.file(v))
            } else {
                onScreen.firstOrNull { it.item.id == v.id && it.file.length() > 0L }
                    ?.let { LocalVideo(v, it.file) }
            }
        }
    }

    /** v0.2.26: put the current playlist up again (a file or a flag changed).
     *  Under the lock, so it can't overwrite a newer playlist with the old. */
    private fun republish() {
        synchronized(cache.lock) {
            lastPlaylist?.let { publish(it) }
        }
    }

    private fun publish(playlist: PlaylistResponse) {
        val local = localItems(playlist)
        // v0.1.80: drop items the watchdog has flagged as unplayable on this
        // device (stuck-buffering → too high-res/bitrate or an unsupported
        // codec) so a known-bad clip isn't re-queued and re-frozen every loop.
        // The flag is cleared once the item plays cleanly again
        // (clearPlaybackFailure, driven by onItemPlaying) — e.g. after it's
        // re-encoded and re-uploaded — so this is self-healing. Guard against
        // dropping EVERYTHING: if every cached item is failed, fall back to
        // playing them anyway rather than blanking the screen.
        val failedIds = _playbackFailures.value.keys
        val playable = local.filter { it.item.id !in failedIds }
        val toPlay = if (playable.isEmpty()) local else playable
        _state.value = when {
            toPlay.isEmpty() -> State.Empty("No cached videos yet")
            else -> State.Playing(toPlay, playlist.revision)
        }
        // Persist a copy of every successful publish() with content so a
        // cold boot can rehydrate without waiting for the network. Saved
        // on the same liveScope to keep DataStore I/O off the caller's
        // coroutine.
        if (playlist.items.isNotEmpty()) {
            liveScope.launch {
                runCatching {
                    val json = playlistJson.encodeToString(PlaylistResponse.serializer(), playlist)
                    // v0.2.26: publish() runs far more often than the playlist
                    // changes; only write when it did.
                    if (lastPlaylist === playlist && json != savedPlaylistJson) {
                        store.saveLastPlaylistJson(json)
                        savedPlaylistJson = json
                    }
                }.onFailure { LogBuffer.w(TAG, "saveLastPlaylistJson failed: ${it.message}") }
            }
        }
    }

    @Volatile private var savedPlaylistJson: String? = null

    /** Strict Json instance for persisting the last-known playlist — sticks
     *  to defaults so the on-disk format is stable across builds. */
    private val playlistJson = Json { ignoreUnknownKeys = true; encodeDefaults = true }

    /**
     * Restore the most recent successful playlist from DataStore. Called
     * once at app launch (from [com.smartech.screens.ScreensApp]) before
     * the first network round-trip lands.
     *
     * Only publishes if cached video files for the items still exist on
     * disk. If they don't (clear-cache action, eviction), we fall back
     * to the splash loop until the live poll completes.
     */
    suspend fun rehydrateFromCache() {
        val raw = runCatching { store.lastPlaylistJson() }.getOrNull() ?: return
        if (raw.isBlank()) return
        val playlist = runCatching {
            playlistJson.decodeFromString(PlaylistResponse.serializer(), raw)
        }.getOrElse {
            LogBuffer.w(TAG, "lastPlaylistJson decode failed: ${it.message}")
            return
        }
        savedPlaylistJson = raw
        // Restore lastLiveRevision so the empty-items guard in
        // refreshLivePlaylist can detect a backward jump (post-deploy wipe).
        val parsedRev = playlist.revision.removePrefix("live-").toIntOrNull()
        synchronized(cache.lock) {
            // v0.2.26: the first poll can beat us here; its playlist is newer.
            if (syncTarget != null) return
            if (parsedRev != null) lastLiveRevision = parsedRev
            lastPlaylist = playlist
            // Nothing is on screen yet, so files saved by an older player can
            // safely take their new names now.
            cache.adopt(playlist.items, inUse = emptySet())
            publish(playlist)
            // v0.2.26: anything not on disk is downloaded by the sync queue,
            // once the first poll has said whether and when it may.
            if (parsedRev != null) {
                val onScreen = _state.value is State.Playing
                syncTarget = SyncTarget(playlist, parsedRev, playlist.items.map { cache.key(it) }.toSet()).apply {
                    published = onScreen
                    shown = playlist.items.filter { cache.has(it) }.map { it.id }.toSet()
                }
                lastTargetRevision = parsedRev
                if (onScreen) reportedRevision = parsedRev
            }
        }
        // v0.1.19: also hydrate the "intended" playlist flow. publish()
        // only sets the state.Playing items (what the player can
        // actually start), but the staff overlay reads its rows from
        // `intendedPlaylist` — what the server says SHOULD be on this
        // screen, even when some items are still downloading. Before
        // this fix, a cold boot played the cached loop correctly but
        // the admin panel showed "No videos in the playlist" until
        // the next live poll landed, forcing the operator to tap
        // Refresh just to see what's running.
        _intendedPlaylist.value = playlist.items
        val playingCount = (state.value as? State.Playing)?.items?.size ?: 0
        LogBuffer.i(TAG, "Rehydrated playlist from cache — $playingCount of ${playlist.items.size} items playable")
        kickSync()
    }

    /**
     * v0.1.25: ship any new warnings + errors from LogBuffer to the
     * server. Called from the heartbeat loop. Stateful — keeps a
     * cursor of the last sequence number it shipped, ranges only
     * over entries newer than that. No-op when nothing new.
     *
     * This is the path that lets crash-adjacent warnings (decoder
     * fallback firing, drift-skip catches, "video skipped because
     * too heavy") reach `/api/logs` rather than dying inside the
     * tablet's local LogBuffer. The CrashReporter still catches
     * uncaught exceptions and ships them via `/api/crashes`; this
     * fills in everything below "process died" severity.
     */
    @Volatile
    private var lastShippedLogSeq: Long = 0L

    suspend fun shipRecentWarningsIfPending(deviceId: String) {
        val base = store.liveServerUrl.first()?.trimEnd('/') ?: return
        val (newCursor, entries) = LogBuffer.drainSinceSeq(
            sinceSeq = lastShippedLogSeq,
            minLevel = LogBuffer.Level.W,
        )
        if (entries.isEmpty()) {
            // Still advance the cursor so we don't keep re-scanning
            // the same tail. The drain returned `seq` even when
            // empty so this is monotonic.
            lastShippedLogSeq = newCursor
            return
        }
        val entriesJson = entries.joinToString(",") { e ->
            buildString {
                append("{")
                append("\"time\":${e.time},")
                append("\"level\":${q(e.level.name)},")
                append("\"tag\":${q(e.tag)},")
                append("\"message\":${q(e.message)}")
                if (e.cause != null) append(",\"cause\":${q(e.cause)}")
                append("}")
            }
        }
        val body = buildString {
            append("{")
            append("\"deviceId\":${q(deviceId)},")
            append("\"appVersion\":${q(com.smartech.screens.BuildConfig.VERSION_NAME)},")
            append("\"entries\":[")
            append(entriesJson)
            append("]")
            append("}")
        }
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/logs")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (r.isSuccessful) {
                        lastShippedLogSeq = newCursor
                    }
                    // On failure: leave the cursor so the next tick
                    // retries the same range. Avoids losing entries
                    // to a temporary network blip.
                }
            }.onFailure {
                // Silently swallow — we don't want a log-ship failure
                // to itself generate a warning and create a feedback
                // loop on the next tick.
            }
        }
    }

    /**
     * v0.1.74: ship the ENTIRE current log buffer (all levels) on demand,
     * in response to the CMS "Request logs" (sendLogs) command. The
     * heartbeat shipper only sends W+ since a cursor; this uploads the
     * full recent buffer so an operator can pull a screen's latest logs
     * without waiting for a warning to occur. Reuses POST /api/logs, so
     * the entries land in the same per-device stream the CMS already
     * reads back via GET /api/logs?deviceId=.
     */
    suspend fun shipFullLogSnapshot() {
        val base = store.liveServerUrl.first()?.trimEnd('/') ?: run {
            LogBuffer.w(TAG, "shipFullLogSnapshot skipped — no liveServerUrl set"); return
        }
        val deviceId = store.ensureDeviceId()
        val entries = LogBuffer.snapshot()
        if (entries.isEmpty()) return
        val entriesJson = entries.joinToString(",") { e ->
            buildString {
                append("{")
                append("\"time\":${e.time},")
                append("\"level\":${q(e.level.name)},")
                append("\"tag\":${q(e.tag)},")
                append("\"message\":${q(e.message)}")
                if (e.cause != null) append(",\"cause\":${q(e.cause)}")
                append("}")
            }
        }
        val body = buildString {
            append("{")
            append("\"deviceId\":${q(deviceId)},")
            append("\"appVersion\":${q(com.smartech.screens.BuildConfig.VERSION_NAME)},")
            append("\"entries\":[$entriesJson]")
            append("}")
        }
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/logs")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (r.isSuccessful) LogBuffer.i(TAG, "Shipped ${entries.size} log entries on request")
                    else LogBuffer.w(TAG, "Log snapshot POST HTTP ${r.code}")
                }
            }.onFailure { LogBuffer.w(TAG, "Log snapshot ship failed: ${it.message}") }
        }
    }

    /**
     * v0.1.21: ship any crash reports the CrashReporter spooled to
     * disk on the previous run. Runs once on launch, after the
     * server URL is known. Each report is POSTed to /api/crashes;
     * on a 2xx the local file is deleted, on anything else we stop
     * and try again next launch (avoids stampedes when the server
     * is unreachable). The body is just the JSON the reporter
     * wrote — no transformation, the server validates on its end.
     */
    suspend fun drainCrashesIfPending() {
        val base = store.liveServerUrl.first()?.trimEnd('/') ?: return
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            com.smartech.screens.util.CrashReporter.drainTo { record ->
                runCatching {
                    val body = kotlinx.serialization.json.Json.encodeToString(
                        com.smartech.screens.util.CrashReporter.CrashRecord.serializer(),
                        record,
                    )
                    val req = Request.Builder()
                        .url("$base/api/crashes")
                        .post(body.toRequestBody("application/json".toMediaType()))
                        .build()
                    httpClient.newCall(req).execute().use { r -> r.isSuccessful }
                }.getOrElse { false }
            }
        }
    }

    /** Best-effort heartbeat. Silently swallows network errors. */
    suspend fun ping(appVersion: String) {
        runCatching {
            api.ping(
                PingRequest(
                    status = when (_state.value) {
                        is State.Playing -> "ONLINE"
                        is State.Registering -> "UPDATING"
                        is State.Empty -> "ONLINE"
                        is State.Error -> "ERROR"
                    },
                    appVersion = appVersion,
                    cachedVideos = cachedItemIds(),
                    cacheBytes = cache.totalBytes(),
                    freeStorageBytes = cache.usableSpace(),   // v0.2.20: the volume the videos are on
                )
            )
        }.onFailure { Log.w(TAG, "ping failed: ${it.message}") }
    }

    suspend fun refreshSettings() {
        runCatching {
            val etag = store.settingsEtag.first()
            val resp = api.settings(etag)
            if (resp.code() == 304) return@runCatching
            val body = resp.body() ?: return@runCatching
            store.saveSettings(body, resp.headers()["ETag"])
        }.onFailure { Log.w(TAG, "settings fetch failed: ${it.message}") }
    }

    // ── Live LAN demo (laptop running serve.py) ──────────────────────────

    private val liveJson = Json { ignoreUnknownKeys = true; explicitNulls = false }

    @Serializable
    private data class LiveState(
        val revision: Int = 0,
        val items: List<LiveItem> = emptyList(),
        val mixSplash: Boolean = true,
        /** Screen-wide audio override. Default false = muted. When true,
         *  every video plays unmuted regardless of its own defaultUnmute. */
        val audioOn: Boolean = false,
        /** "fast" | "normal" | "slow" — drives the polling interval.
         *  Defaults to "normal" so tablets running against an older
         *  server that doesn't return this field still poll at a sane
         *  60-second cadence. */
        val pollMode: String = "normal",
        /** Legacy boolean kept so an older server that still emits
         *  `lowDataMode` rather than `pollMode` doesn't accidentally
         *  put the tablet into fast mode. Only read when [pollMode]
         *  is absent — see [PollMode.parse]. */
        val lowDataMode: Boolean? = null,
        /** Optional sync-group ID. When set, the server returns a
         *  [playback] block telling this tablet exactly where in the
         *  loop it should be — so every screen in the group stays
         *  aligned. */
        val syncGroup: String? = null,
        /** v0.1.35: every screen in this screen's sync group,
         *  including self. Empty when the screen isn't grouped.
         *  Surfaced in the Device admin "Sync group" card. */
        val syncGroupMembers: List<LiveGroupMember> = emptyList(),
        /** v0.1.36: every distinct sync group across the fleet, so
         *  the tablet's "Join a group" picker has something to render
         *  without making the operator type a group ID. */
        val availableSyncGroups: List<AvailableSyncGroup> = emptyList(),
        val playback: LivePlayback? = null,
        /** Server's wall-clock at response build time. We use it to
         *  correct for transit latency when seeking. */
        val serverNowMs: Long? = null,
        /** v0.1.14: per-screen HDMI mode override. Null = auto.
         *  Non-null is a modeId from this tablet's own supportedModes
         *  list (reported in heartbeat). MainActivity applies it to
         *  the Window's preferredDisplayModeId on change. */
        val displayMode: Int? = null,
        /** v0.1.15: wall-clock cutoff for the calibration overlay
         *  (giant ticking server-time clock). When this is in the
         *  future relative to `correctedNow()` the tablet renders
         *  the overlay on top of the player; otherwise it hides. */
        val calibrateUntilMs: Long? = null,
        val commands: List<LiveCommand> = emptyList(),
        val splashUrl: String? = null,
        val splashName: String? = null,
        /** Screen-wide toggle for the shopper-facing product-info card.
         *  Default false = no card. When true the player renders a card
         *  over the video with the currently-playing item's description,
         *  region price, and image. */
        val productCard: Boolean = false,
        /** v0.2.8: physical-mount display rotation in degrees (0/90/180/270).
         *  0 = none. The player rotates its whole output to match a panel
         *  mounted rotated where Android reports the wrong way up. Persisted to
         *  DeviceStore so a rotated screen renders correctly on boot. */
        val rotation: Int = 0,
        /** v0.1.92: guided brand experience. When non-null it's an https URL
         *  to a self-contained interactive HTML page the player caches +
         *  renders in a kiosk WebView (tap the attract prompt to open it,
         *  idle-returns to the video loop). Null = plain video screen. */
        val experienceUrl: String? = null,
        /** v0.1.95: where the attract prompt sits — "top" (default) or
         *  "bottom". Never a corner: those are the staff-unlock zones. */
        val experiencePromptPos: String = "top",
        /** v0.1.98: customer-facing "next video" control. The server forces
         *  this false for a screen in a sync group, so the player can trust
         *  it without re-checking group membership. */
        val tapNext: Boolean = false,
        /** v0.2.0: slim playback progress bar along the bottom of the video.
         *  Unlike [tapNext] this is NOT forced off in a sync group — it's
         *  read-only decoration and group members share a position, so their
         *  bars agree rather than fight. */
        val progressBar: Boolean = false,
        /** v0.2.16: "playlist" (default — and what an older server implies by
         *  omitting it) or "web". Web = show [web]'s URL full screen instead
         *  of the playlist. Modern flavor only. */
        val contentMode: String = "playlist",
        val web: LiveWeb? = null,
        /** v0.2.18: content for signed-off events this screen is in that
         *  start soon. A cache hint, not a playlist — see [updatePreload].
         *  An older server omits it → nothing to preload. */
        val preload: List<LivePreloadItem> = emptyList(),
        /** v0.2.26: how gently this screen should use its network. An older
         *  server omits it → no waiting, as before. */
        val sync: LiveSync? = null,
    )

    /** v0.2.26: see [applySyncConfig]. Every field optional. [hold] = don't
     *  start downloads while something is playing. The server works out the
     *  overnight hours and "Send now" itself; this box's clock can't. */
    @Serializable
    private data class LiveSync(
        val jitterSec: Int? = null,
        val hold: Boolean? = null,
        val heartbeatSec: Int? = null,
        val libraryMin: Int? = null,
    )

    /** v0.2.18: one upcoming-event item to cache ahead of time. Every field is
     *  optional on purpose, so one malformed entry can't fail the whole
     *  /api/state decode and take the playlist down with it. */
    @Serializable
    private data class LivePreloadItem(
        val id: String? = null,
        val title: String? = null,
        val type: String = "video",
        val url: String? = null,
        val sizeMb: Double? = null,
        val hash: String? = null,
        val bytes: Long? = null,
    )

    /** v0.2.16: web page mode settings. [url] carries a display token and
     *  is only sent when this poll presented the device secret; null means
     *  "keep the URL you already have". */
    @Serializable
    private data class LiveWeb(
        val url: String? = null,
        val host: String? = null,
        val reloadEveryMin: Int = WebPageConfig.DEFAULT_RELOAD_MIN,
        /** v0.2.17. An older server omits it → the 1920 default. */
        val pageWidth: Int = WebPageConfig.DEFAULT_PAGE_WIDTH,
        /** v0.2.23: "always" | "hours" | "off" — see [KeepAwakeConfig]. */
        val keepAwake: String = KeepAwakeConfig.MODE_ALWAYS,
        val awakeFrom: String = KeepAwakeConfig.DEFAULT_FROM,
        val awakeTo: String = KeepAwakeConfig.DEFAULT_TO,
    )

    /** v0.1.35: a sibling in this screen's sync group. The Device
     *  admin "Sync group" card lists these with an online dot +
     *  the screen code so the operator can see who else is in
     *  step (or isn't). `isSelf` marks the local screen so the
     *  card can render it differently. */
    @Serializable
    data class LiveGroupMember(
        val deviceId: String = "",
        val name: String? = null,
        val online: Boolean = false,
        val screenCode: String? = null,
        val storeId: String? = null,
        val isSelf: Boolean = false,
    )

    /** v0.1.36: lightweight summary of a sync group, used to populate
     *  the "Join a group" picker on the tablet. The server emits one
     *  of these per distinct `syncGroup` value across the fleet. */
    @Serializable
    data class AvailableSyncGroup(
        val id: String = "",
        val memberCount: Int = 0,
        val onlineCount: Int = 0,
    )

    /** Server-emitted group sync info. As of v0.1.12 the only field
     *  the tablet actually uses is [loopStartedAtMs] + [groupId] —
     *  everything else (itemId, position, etc.) is legacy that older
     *  clients consumed before client-side sync math. The tablet
     *  computes the rest locally from the playlist it already has. */
    @Serializable
    data class LivePlayback(
        val itemId: String = "",
        val itemIndex: Int = 0,
        val positionMs: Long = 0,
        val itemStartedAtMs: Long = 0,
        val loopDurationSec: Double = 0.0,
        val groupId: String = "",
        /** Wall-clock ms when this group's loop started. Reset on every
         *  playlist revision bump. The only field needed for sync. */
        val loopStartedAtMs: Long = 0,
    )

    @Serializable
    private data class LiveCommand(
        val command: String,
        val at: Double = 0.0,
    )

    @Serializable
    private data class LiveItem(
        val id: String,
        val title: String,
        /** v0.2.14: "video" (default) or "image" — see [VideoItem.type]. */
        val type: String = "video",
        val brand: String? = null,
        val product: String? = null,
        val url: String,
        val durationSec: Int? = null,
        val sizeMb: Double? = null,
        /** v0.2.26: file version and exact size — see [VideoItem]. */
        val hash: String? = null,
        val bytes: Long? = null,
        /** Per-video "play with audio even if screen is muted" flag.
         *  Set in the CMS Content Library. */
        val defaultUnmute: Boolean = false,
        /** Shopper-facing product-info-card fields (see [VideoItem]). */
        val description: String? = null,
        val descriptionLong: String? = null,
        val prices: Prices? = null,
        val packshotUrl: String? = null,
        val brandLogoUrl: String? = null,
    )

    /** Latest mix-splash flag from the server. Observable so the staff UI can
     *  reflect changes immediately after a toggle. PlayerController reads
     *  the snapshot via the StateFlow .value. */
    private val _mixSplash = MutableStateFlow(true)
    val mixSplashFlow: StateFlow<Boolean> = _mixSplash

    /** Latest screen-wide audio-on flag. False (default) = muted. The
     *  player applies this to ExoPlayer's volume on every item
     *  transition, OR'd with the per-video defaultUnmute flag. */
    private val _audioOn = MutableStateFlow(false)
    val audioOnFlow: StateFlow<Boolean> = _audioOn
    val audioOn: Boolean get() = _audioOn.value
    val mixSplash: Boolean get() = _mixSplash.value

    /** Latest screen-wide product-info-card flag. False (default) = no card.
     *  The player observes this and renders the currently-playing item's
     *  info card over the video when true. */
    private val _productCard = MutableStateFlow(false)
    val productCardFlow: StateFlow<Boolean> = _productCard.asStateFlow()

    /** v0.2.8: last rotation (deg) we pushed to DeviceStore, so apply() only
     *  writes on a real change instead of on every 3s poll. -1 = not yet seen,
     *  so the first poll always persists the server value. The persisted value
     *  in [DeviceStore.rotation] is what the player renders from. */
    private var _rotationApplied = -1

    /** v0.1.92: guided-experience URL for this screen (null = plain video
     *  screen). The player observes this: when set it caches the HTML and
     *  shows a "tap to explore" attract prompt over the video; a tap opens
     *  the cached experience in a kiosk WebView. */
    private val _experienceUrl = MutableStateFlow<String?>(null)
    val experienceUrlFlow: StateFlow<String?> = _experienceUrl.asStateFlow()

    /** v0.1.95: attract-prompt placement for the guided experience —
     *  "top" (default) or "bottom". Operator-selectable per screen. */
    private val _experiencePromptPos = MutableStateFlow("top")
    val experiencePromptPosFlow: StateFlow<String> = _experiencePromptPos.asStateFlow()

    /** v0.1.98: show the customer-facing "next video" control. Already
     *  sync-group-aware: the server sends false for group members. */
    private val _tapNext = MutableStateFlow(false)
    val tapNextFlow: StateFlow<Boolean> = _tapNext.asStateFlow()

    /** v0.2.0: show the slim playback progress bar along the bottom of the
     *  video. Independent of [_tapNext] — a screen can have either, both, or
     *  neither. */
    private val _progressBar = MutableStateFlow(false)
    val progressBarFlow: StateFlow<Boolean> = _progressBar.asStateFlow()

    // ── v0.2.16: web page mode ───────────────────────────────────────────
    // One live URL full screen instead of the playlist (first use: the London
    // office board). The config is persisted in DeviceStore and rendered from
    // there, so a reboot comes straight back to the page even offline. Modern
    // build only: on legacy the flow is always null and the playlist plays.

    /** What MainActivity renders: non-null = show this page, null = playlist. */
    val webPageFlow: Flow<WebPageConfig?> =
        if (WEB_MODE_SUPPORTED) store.webPage else flowOf(null)

    /** v0.2.23: when to hold a web page screen awake and over the lock screen.
     *  Only acted on while [webPageFlow] is non-null — playlist screens keep
     *  their plain keep-screen-on behaviour. */
    val keepAwakeFlow: Flow<KeepAwakeConfig> = store.keepAwake

    /** v0.2.23: true while ScreenAwake is holding the box awake. Heartbeat only. */
    @Volatile var awakeHeld: Boolean = false

    /** Signature of the last content mode we persisted, so the 3s poll only
     *  writes DataStore on a real change (same idea as _rotationApplied). */
    private var _contentModeApplied: String? = null

    private fun applyContentMode(mode: String, web: LiveWeb?) {
        val m = if (mode == "web") "web" else "playlist"
        val sig = "$m|${web?.url?.hashCode()}|${web?.reloadEveryMin}|${web?.pageWidth}|" +
            "${web?.keepAwake}|${web?.awakeFrom}|${web?.awakeTo}|${web == null}"
        if (sig == _contentModeApplied) return
        _contentModeApplied = sig
        liveScope.launch {
            store.setContentMode(
                mode = m,
                url = web?.url,
                reloadEveryMin = web?.reloadEveryMin ?: WebPageConfig.DEFAULT_RELOAD_MIN,
                pageWidth = web?.pageWidth ?: WebPageConfig.DEFAULT_PAGE_WIDTH,
                keepAwake = web?.let { KeepAwakeConfig(it.keepAwake, it.awakeFrom, it.awakeTo) }
                    ?: KeepAwakeConfig(),
                // No web block at all = the server holds no URL for us.
                // A block with url=null = it couldn't verify our secret;
                // keep what we have rather than blanking the board.
                clearUrl = web == null,
            )
        }
        // Host only — the URL carries a display token.
        LogBuffer.i(TAG, "Content mode → $m${web?.host?.let { " ($it)" } ?: ""}")
        if (m == "web" && web?.url == null) {
            LogBuffer.w(TAG, "Web page mode without a URL in the state response — using the stored one, if any")
        }
    }

    /** Health of the web page, written by WebPageScreen, read by the heartbeat. */
    data class WebHealth(
        val showing: Boolean = false,
        /** "loading" | "showing" | "offline" | "reconnecting"; null when not showing. */
        val status: String? = null,
        val loadedHost: String? = null,
        val lastLoadAtMs: Long? = null,
        val lastError: String? = null,
        val lastErrorAtMs: Long? = null,
        /** v0.2.17: what the page sees after page-width scaling, "1920x1080". */
        val viewport: String? = null,
    )
    private val _webHealth = MutableStateFlow(WebHealth())
    val webHealthFlow: StateFlow<WebHealth> = _webHealth.asStateFlow()

    fun reportWebShowing(showing: Boolean) {
        _webHealth.value = _webHealth.value.copy(showing = showing)
    }

    fun reportWebStatus(status: String?) {
        _webHealth.value = _webHealth.value.copy(status = status)
    }

    fun reportWebLoaded(host: String) {
        _webHealth.value = _webHealth.value.copy(loadedHost = host, lastLoadAtMs = System.currentTimeMillis())
    }

    fun reportWebViewport(viewport: String) {
        if (_webHealth.value.viewport != viewport) _webHealth.value = _webHealth.value.copy(viewport = viewport)
    }

    /** [message] must not contain the page URL (it carries a token) — the
     *  caller passes error codes/descriptions only. */
    fun reportWebError(message: String) {
        _webHealth.value = _webHealth.value.copy(lastError = message, lastErrorAtMs = System.currentTimeMillis())
    }

    /** Bumped by the CMS "Refresh" command (reload the page) and "Restart
     *  player" (tear the WebView down and build a fresh one). WebPageScreen
     *  watches these; they're inert in playlist mode. */
    private val _webReloadRequests = MutableStateFlow(0)
    val webReloadRequests: StateFlow<Int> = _webReloadRequests.asStateFlow()
    private val _webRebuildRequests = MutableStateFlow(0)
    val webRebuildRequests: StateFlow<Int> = _webRebuildRequests.asStateFlow()

    /** Poll cadence the server has assigned to this screen. The polling
     *  loop reads this on every tick. SLOW also skips the per-location
     *  splash download to save data. Cached videos are unaffected.
     *
     *  v0.1.37: SLOW dropped from 10 min → 5 min. 10 min meant pushed
     *  playlist changes could lag visibly for staff watching the wall;
     *  5 min is still slow enough to be cellular-friendly. Wire value
     *  unchanged so an older server still maps "slow" → SLOW. */
    enum class PollMode(val intervalMs: Long, val wire: String) {
        FAST(10_000L, "fast"),
        NORMAL(60_000L, "normal"),
        SLOW(300_000L, "slow");

        companion object {
            fun parse(wire: String?, legacyLowDataMode: Boolean?): PollMode {
                if (wire != null) {
                    values().firstOrNull { it.wire.equals(wire, ignoreCase = true) }
                        ?.let { return it }
                }
                // Pre-pollMode server response — derive from the boolean.
                return if (legacyLowDataMode == true) SLOW else NORMAL
            }
        }
    }

    // v0.1.37: legacy build starts in SLOW (5 min) by default. Legacy
    // targets old Android 6/7 hardware that's usually on stretched
    // wifi at events — fast polling for those is overkill. Modern
    // build keeps NORMAL (60 s). The server overrides on first
    // heartbeat for a never-seen device based on the same `appFlavor`
    // signal, so this stays in sync if the operator never touches
    // the CMS poll-mode picker.
    private val _pollMode = MutableStateFlow(
        if (com.smartech.screens.BuildConfig.FLAVOR == "legacy") PollMode.SLOW
        else PollMode.NORMAL
    )
    val pollModeFlow: StateFlow<PollMode> = _pollMode
    val pollMode: PollMode get() = _pollMode.value

    /** Latest sync-group ID for the staff UI to surface. Null = not
     *  in a group, so no sync corrections are applied. */
    private val _syncGroup = MutableStateFlow<String?>(null)
    val syncGroupFlow: StateFlow<String?> = _syncGroup

    /** v0.1.35: rest of the screens in this screen's sync group,
     *  with online state. Device admin renders this list. Empty
     *  when not grouped. */
    private val _syncGroupMembers = MutableStateFlow<List<LiveGroupMember>>(emptyList())
    val syncGroupMembersFlow: StateFlow<List<LiveGroupMember>> = _syncGroupMembers

    /** v0.1.36: every distinct sync group on the fleet. Drives the
     *  "Join a group" picker on the tablet's content + admin pages. */
    private val _availableSyncGroups = MutableStateFlow<List<AvailableSyncGroup>>(emptyList())
    val availableSyncGroupsFlow: StateFlow<List<AvailableSyncGroup>> = _availableSyncGroups

    /** v0.1.14: per-screen HDMI mode override pushed from the CMS.
     *  Null = auto (don't touch the box's mode). Non-null is a modeId
     *  that the host tablet previously reported in `supportedModes`
     *  on its heartbeat. MainActivity collects this flow and applies
     *  the modeId to its Window.LayoutParams.preferredDisplayModeId
     *  — Android then asks the HDMI sink to switch at the next
     *  surface attach. The TX3 Mini (boots at 720p but the panel
     *  supports 1080p) is the canonical case for needing this. */
    private val _displayMode = MutableStateFlow<Int?>(null)
    val displayModeFlow: StateFlow<Int?> = _displayMode

    /** v0.1.15: wall-clock cutoff for the calibration overlay. The
     *  PlayerScreen collects this + the corrected server clock and
     *  renders a full-screen giant-time overlay when this is in the
     *  future. Null or past = no overlay. */
    private val _calibrateUntilMs = MutableStateFlow<Long?>(null)
    val calibrateUntilMsFlow: StateFlow<Long?> = _calibrateUntilMs

    /** v0.1.15: latency-corrected server offset, surfaced so the
     *  calibration overlay can render correctedNow() = local + offset.
     *  Mirrors ClockSync.bestOffsetMs but as an observable. */
    private val _serverOffsetMs = MutableStateFlow(0L)
    val serverOffsetMsFlow: StateFlow<Long> = _serverOffsetMs

    /** Group sync anchor — just the loop's wall-clock epoch + the
     *  groupId. The tablet computes "which item should I be on?"
     *  locally using this + its own playlist + durations.
     *
     *  Replaces the v0.1.6-v0.1.11 server-driven `PlaybackSyncHint`
     *  approach (where the server computed the per-tablet "you
     *  should be at item X position Y" block on every poll). The
     *  client-side approach lets sync corrections happen ONLY at
     *  natural item transitions (invisible) instead of every poll
     *  (visible buffer flash). Server poll frequency no longer
     *  affects sync quality. */
    data class GroupSyncAnchor(
        val groupId: String,
        /** Loop epoch in wall-clock ms. Tablet computes its position
         *  in the loop as `(SystemClock.elapsedRealtime() + serverOffsetRtMs - loopStartedAtMs) mod totalDurationMs`. */
        val loopStartedAtMs: Long,
        /** Server clock minus SystemClock.elapsedRealtime(). Not the wall
         *  clock: Android can step that by seconds when it corrects itself,
         *  which would throw a screen out of step. Updated on every poll. */
        val serverOffsetRtMs: Long,
    )

    /** v0.2.25: the sync engine reports through this, for the heartbeat. Set
     *  by PlayerScreen while it's showing. */
    @Volatile
    var syncReportProvider: (() -> com.smartech.screens.player.SyncReport?)? = null

    /** A new anchor held back until just before its start time, so the old
     *  loop keeps playing meanwhile (see [refreshLivePlaylistLocked]). */
    @Volatile private var stagedAnchor: GroupSyncAnchor? = null

    /** A group start that came with a new playlist. It goes on screen with
     *  that playlist, once its files are here, and not before just ahead of
     *  the start, so the old loop keeps playing meanwhile (see [applyTarget]).
     *  v0.2.26: downloads run in the background now, so this replaces holding
     *  the poll until they'd finished. */
    private class PendingStart(val revision: Int, val anchor: GroupSyncAnchor)
    @Volatile private var pendingStart: PendingStart? = null
    private val refreshMutex = Mutex()
    private var lastServerItemCount = 0
    @Volatile private var lastFastRefreshAtMs = 0L
    private val _groupSync = MutableStateFlow<GroupSyncAnchor?>(null)
    val groupSyncFlow: StateFlow<GroupSyncAnchor?> = _groupSync

    /**
     * NTP-style clock synchronization. Every /api/state response gives
     * us three timestamps:
     *   t1 = local clock just before we send the request
     *   t3 = server clock when the response was built (`serverNowMs`)
     *   t4 = local clock just after the response body arrived
     * Round-trip time RTT = t4 - t1. Assuming the upstream and
     * downstream legs took roughly equal time, the server's clock at
     * the moment t4 happened was `t3 + RTT/2`, so:
     *   offset = (t3 + RTT/2) - t4
     * Adding this offset to `System.currentTimeMillis()` reconstructs
     * the server's wall-clock with the half-RTT bias removed.
     *
     * v0.1.12 used `serverOffsetMs = serverNow - localNow` — a single
     * sample with no latency correction at all. That attributed the
     * entire response transit to clock skew, so two tablets on
     * different network paths landed on different offsets and
     * disagreed about "where in the loop we should be" by the
     * difference of their one-way latencies. The symptom was the ~1 s
     * drift the user reported on v0.1.12.
     *
     * Best-of-N: we keep a small rolling window and use the sample
     * with the smallest RTT as the canonical offset. The classic NTP
     * heuristic — a low-RTT sample tightens the symmetric-latency
     * assumption (the worst-case error in the offset is bounded by
     * ±RTT/2), so the lowest-RTT recent sample is the one we trust.
     * Outlier samples (Wi-Fi retransmit, GC pause, captive-portal
     * redirect, etc.) get ignored automatically.
     */
    private class ClockSync(private val capacity: Int = 8) {
        private data class Sample(val offsetMs: Long, val rttMs: Long)
        private val samples = ArrayDeque<Sample>()

        @Volatile var bestOffsetMs: Long = 0L
            private set
        @Volatile var bestRttMs: Long = Long.MAX_VALUE
            private set
        @Volatile var sampleCount: Int = 0
            private set

        @Synchronized
        fun record(t1Local: Long, t3Server: Long, t4Local: Long): Long {
            // Sanity guards: clock went backwards mid-call, or the
            // server timestamp is obviously wrong (zero / pre-2000).
            if (t4Local < t1Local) return bestOffsetMs
            if (t3Server <= 0L) return bestOffsetMs
            val rtt = (t4Local - t1Local).coerceAtLeast(0L)
            val offset = t3Server + rtt / 2L - t4Local
            samples.addLast(Sample(offset, rtt))
            while (samples.size > capacity) samples.removeFirst()
            // Pick the sample with the smallest RTT in the window.
            var bestOffset = offset
            var bestRtt = rtt
            for (s in samples) {
                if (s.rttMs < bestRtt) {
                    bestRtt = s.rttMs
                    bestOffset = s.offsetMs
                }
            }
            bestOffsetMs = bestOffset
            bestRttMs = bestRtt
            sampleCount = samples.size
            return bestOffset
        }

        @Synchronized
        fun clear() {
            samples.clear()
            bestOffsetMs = 0L
            bestRttMs = Long.MAX_VALUE
            sampleCount = 0
        }
    }
    private val clockSync = ClockSync()

    /** Per-video download progress. Cleared when a download finishes. */
    data class DownloadProgress(
        val videoId: String,
        val bytes: Long,
        val totalBytes: Long?,         // null if Content-Length wasn't sent
        val bytesPerSec: Double,       // rolling average over ~last second
    ) {
        val fraction: Float? get() = totalBytes?.let { if (it > 0) (bytes.toFloat() / it).coerceIn(0f, 1f) else null }
    }
    private val _downloads = MutableStateFlow<Map<String, DownloadProgress>>(emptyMap())
    val downloads: StateFlow<Map<String, DownloadProgress>> = _downloads

    /** Video IDs whose most recent download attempt threw. Cleared when
     *  the same ID later succeeds. Drives the red-X badge in the
     *  on-tablet staff playlist view so the operator can tell a real
     *  failure apart from a still-pending download at a glance. */
    // v0.1.79: was Set<String> (just the ids). Now id → human-readable
    // reason, so the playlist view can show WHY a download failed instead
    // of a bare red ✕.
    private val _downloadFailures = MutableStateFlow<Map<String, String>>(emptyMap())
    val downloadFailures: StateFlow<Map<String, String>> = _downloadFailures

    // v0.1.80: items the watchdog gave up on — downloaded fine but the device
    // can't actually play them (stuck buffering → too high-res/bitrate or an
    // unsupported codec). id → human reason. Shown per-row in the playlist
    // view; cleared once the item plays cleanly again (watchdog onItemPlaying)
    // — e.g. after it's re-encoded and re-uploaded.
    private val _playbackFailures = MutableStateFlow<Map<String, String>>(emptyMap())
    val playbackFailures: StateFlow<Map<String, String>> = _playbackFailures

    /** v0.1.80: flag a video as unplayable on this device (from the watchdog
     *  when it skips an item that buffered through repeated kicks). */
    fun markPlaybackFailure(videoId: String, reason: String) {
        _playbackFailures.update { it + (videoId to reason) }
        LogBuffer.w(TAG, "Unplayable on this device — $videoId: $reason")
    }

    /** v0.1.80: clear the unplayable flag once the item plays fine again. */
    fun clearPlaybackFailure(videoId: String) {
        if (_playbackFailures.value.containsKey(videoId)) {
            _playbackFailures.update { it - videoId }
            LogBuffer.i(TAG, "Playback recovered for $videoId — cleared unplayable flag")
        }
    }

    /**
     * The user's *intended* playlist — what the server says is on this
     * screen, even when some items are still downloading. Distinct from the
     * `state.Playing.items` flow, which only reports what the player can
     * actually start playing right now.
     */
    private val _intendedPlaylist = MutableStateFlow<List<VideoItem>>(emptyList())
    val intendedPlaylist: StateFlow<List<VideoItem>> = _intendedPlaylist

    /**
     * Local file for a remote splash chosen by the server (per-location
     * resolution). When null, [PlayerController] falls back to the bundled
     * `res/raw/splash.mp4`. PlayerScreen observes this and forwards to the
     * controller on change.
     */
    private val _remoteSplashFile = MutableStateFlow<java.io.File?>(null)
    val remoteSplashFile: StateFlow<java.io.File?> = _remoteSplashFile
    @Volatile private var lastSplashUrl: String? = null

    /** v0.2.26: the splash still to be downloaded by [syncLoop], or null. */
    private data class SplashWanted(val url: String, val file: java.io.File)
    @Volatile private var splashWanted: SplashWanted? = null

    /** Connection state for the live demo server. Surfaced to onboarding +
     *  device admin rails so the user can see at a glance whether they're
     *  reaching the laptop. */
    enum class ConnectionStatus { DISCONNECTED, CONNECTING, ONLINE, OFFLINE }
    private val _connection = MutableStateFlow(ConnectionStatus.DISCONNECTED)
    val connection: StateFlow<ConnectionStatus> = _connection

    /**
     * Fetch /api/state?screenId=<deviceId> from the LAN server. Drains any
     * pending commands the CMS queued and hands a new playlist to [setTarget],
     * which plays it once its files are here. Downloads nothing itself.
     */
    private suspend fun refreshLivePlaylist(serverUrl: String) {
        // One poll at a time: the fast refresh after a heartbeat can overlap
        // the regular one.
        refreshMutex.withLock { refreshLivePlaylistLocked(serverUrl) }
    }

    /** How long until [anchor]'s start window opens; 0 or less = open. */
    private fun msUntilStartWindow(anchor: GroupSyncAnchor): Long =
        anchor.loopStartedAtMs - (SystemClock.elapsedRealtime() + anchor.serverOffsetRtMs) - START_WINDOW_MS

    /** How long [t] has to wait for a group start before it goes on screen,
     *  0 if it doesn't. */
    private fun startWaitMs(t: SyncTarget): Long {
        val p = pendingStart ?: return 0L
        if (p.revision != t.revision) return 0L
        val wait = msUntilStartWindow(p.anchor)
        return if (wait < 100L) 0L else wait.coerceAtMost(60_000L)
    }

    /** A group start was waiting for a playlist this screen isn't putting up
     *  (nothing in it this screen can play, or the poll failed part way). Let
     *  it go out by itself, as a restart's would, so the start isn't lost. */
    private fun releaseOrphanStart(revision: Int) {
        val p = pendingStart ?: return
        if (p.revision != revision || syncTarget?.revision == revision) return
        pendingStart = null
        val wait = msUntilStartWindow(p.anchor)
        if (wait in 1L..60_000L) {
            launchAnchorAt(p.anchor, wait)
        } else if (stagedAnchor == p.anchor) {
            _groupSync.value = p.anchor
            stagedAnchor = null
        }
    }

    /** A restart with no new playlist: publish its anchor just before the
     *  start, unless something newer has replaced it. */
    private fun launchAnchorAt(anchor: GroupSyncAnchor, waitMs: Long) {
        liveScope.launch {
            delay(waitMs)
            if (stagedAnchor == anchor) {
                _groupSync.value = anchor
                stagedAnchor = null
            }
        }
    }

    private suspend fun refreshLivePlaylistLocked(serverUrl: String) {
        val base = serverUrl.trimEnd('/')
        val deviceId = store.ensureDeviceId()
        // Taken before the request: a force that arrives while it's in flight
        // belongs to the next poll.
        val forceSeen = forceSeq.get()
        val pollNo = pollSeq.incrementAndGet()
        // Capture t1/t4 around the round-trip so we can debias the
        // server-clock offset for one-way latency. See [ClockSync].
        // t1 is taken as late as possible before the byte goes on the
        // wire; t4 as soon as possible after the body has been read.
        var t1Local = 0L
        var t4Local = 0L
        // OkHttp's execute() + body read is blocking network I/O. This
        // method is called from the watchdog REBUILD rung and the admin
        // "Refresh playlist now" button, both on the Main dispatcher —
        // running it inline throws NetworkOnMainThreadException, which
        // runCatching would swallow and flip the connection to OFFLINE.
        // Do the fetch on IO; the StateFlow updates below stay on the
        // caller's context. (Mirrors pushPlaylistToServer.)
        val resp = runCatching {
            kotlinx.coroutines.withContext(Dispatchers.IO) {
                // v0.2.16: the modern build presents its device secret on the
                // state poll — the server only includes a web page mode URL
                // (which carries a display token) for the screen itself.
                val req = Request.Builder().url("$base/api/state?screenId=$deviceId")
                    .apply { if (WEB_MODE_SUPPORTED) withDeviceSecret() }
                    .build()
                t1Local = SystemClock.elapsedRealtime()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) throw IllegalStateException("HTTP ${r.code}")
                    val body = r.body?.string() ?: ""
                    t4Local = SystemClock.elapsedRealtime()
                    body
                }
            }
        }.getOrElse {
            LogBuffer.throttledW(TAG, "live-state-fail", "Live state fetch failed: ${it.message}")
            _connection.value = ConnectionStatus.OFFLINE
            return
        }
        val state = runCatching { liveJson.decodeFromString<LiveState>(resp) }
            .getOrElse {
                LogBuffer.w(TAG, "Live state parse failed: ${it.message}")
                _connection.value = ConnectionStatus.OFFLINE
                return
            }

        // Feed the round-trip into the clock-sync helper. Best-of-N
        // smoothing happens inside; we just hand it the three
        // timestamps and pull the latency-corrected offset out
        // wherever we need it (below, in the GroupSyncAnchor).
        state.serverNowMs?.let { t3 ->
            clockSync.record(t1Local = t1Local, t3Server = t3, t4Local = t4Local)
        }
        // Reachable + parseable. Flag online.
        _connection.value = ConnectionStatus.ONLINE

        // v0.2.26: how gently to use the network (before anything below that
        // could queue a download).
        applySyncConfig(state.sync)

        // Update splash flag — observable so the staff UI reflects it instantly.
        if (state.mixSplash != _mixSplash.value) {
            _mixSplash.value = state.mixSplash
            LogBuffer.i(TAG, "Mix splash → ${state.mixSplash}")
            // Re-publish current playlist so the controller picks up the new flag.
            republish()
        }

        // Screen-wide audio flag. Updated silently — no re-publish
        // because PlayerController re-evaluates volume on each item
        // transition via the audioOn flow + the per-item flag, so a
        // change here picks up on the next video without restarting
        // playback.
        if (state.audioOn != _audioOn.value) {
            _audioOn.value = state.audioOn
            LogBuffer.i(TAG, "Audio → ${if (state.audioOn) "on" else "off"}")
        }

        // Product-info-card flag. Updated silently — the card overlay
        // observes this flow and renders/hides on the next recomposition;
        // no re-publish needed because it doesn't affect the queue.
        if (state.productCard != _productCard.value) {
            _productCard.value = state.productCard
            LogBuffer.i(TAG, "Product card → ${if (state.productCard) "on" else "off"}")
        }

        // v0.2.8: physical-mount display rotation. Persist to DeviceStore (the
        // player renders from the stored value, so a rotated screen is correct
        // on boot before the first poll). Only write on a real change — apply()
        // runs every poll and we don't want a DataStore write every 3s.
        if (state.rotation != _rotationApplied) {
            _rotationApplied = state.rotation
            liveScope.launch { store.setRotation(state.rotation) }
            LogBuffer.i(TAG, "Display rotation → ${state.rotation}°")
        }

        // v0.1.92: guided-experience URL. Same silent-update pattern — the
        // experience overlay observes the flow and shows/hides itself; it
        // doesn't touch the video queue, which keeps playing as the attract
        // loop underneath.
        if (state.experienceUrl != _experienceUrl.value) {
            _experienceUrl.value = state.experienceUrl
            LogBuffer.i(TAG, "Guided experience → ${state.experienceUrl ?: "off"}")
        }
        // v0.1.95: attract-prompt placement. Defensive: an unexpected value from
        // an older/newer server falls back to "top" rather than breaking layout.
        val pos = if (state.experiencePromptPos.lowercase() == "bottom") "bottom" else "top"
        if (pos != _experiencePromptPos.value) {
            _experiencePromptPos.value = pos
            LogBuffer.i(TAG, "Experience prompt position → $pos")
        }

        // v0.2.16: content mode (playlist | web page). Modern build only —
        // the legacy build ignores it and keeps playing its playlist.
        if (WEB_MODE_SUPPORTED) applyContentMode(state.contentMode, state.web)

        // v0.1.98: customer-facing tap-to-skip control. The server already
        // forces this false for a screen in a sync group, so no extra check
        // here — trust the flag.
        if (state.tapNext != _tapNext.value) {
            _tapNext.value = state.tapNext
            LogBuffer.i(TAG, "Tap-next → ${if (state.tapNext) "on" else "off"}")
        }

        // v0.2.0: playback progress bar.
        if (state.progressBar != _progressBar.value) {
            _progressBar.value = state.progressBar
            LogBuffer.i(TAG, "Progress bar → ${if (state.progressBar) "on" else "off"}")
        }

        // Poll mode. The polling loop reads this on every tick to pick
        // the sleep interval; SLOW also skips the per-location splash
        // download below. No re-publish — the change picks up on the
        // next tick.
        val nextPollMode = PollMode.parse(state.pollMode, state.lowDataMode)
        if (nextPollMode != _pollMode.value) {
            _pollMode.value = nextPollMode
            LogBuffer.i(TAG, "Poll mode → ${nextPollMode.wire} (${nextPollMode.intervalMs / 1000}s)")
        }

        // Sync group ID. Surface to the staff UI so admins can confirm
        // membership at a glance. Null = standalone playback.
        if (state.syncGroup != _syncGroup.value) {
            _syncGroup.value = state.syncGroup
            LogBuffer.i(TAG, "Sync group → ${state.syncGroup ?: "(none)"}")
        }
        // v0.1.35: full member list for the Device admin Sync group
        // card. Update unconditionally — list contents may shift even
        // when the group id doesn't (a sibling came online, etc.).
        _syncGroupMembers.value = state.syncGroupMembers
        // v0.1.36: fleet-wide list of groups for the Join picker.
        _availableSyncGroups.value = state.availableSyncGroups

        // Display mode override. MainActivity collects this flow and
        // applies preferredDisplayModeId on change. We only mutate
        // the flow on a real change so MainActivity's collector
        // doesn't churn the window attributes every poll.
        if (state.displayMode != _displayMode.value) {
            _displayMode.value = state.displayMode
            LogBuffer.i(TAG, "Display mode → ${state.displayMode ?: "(auto)"}")
        }

        // v0.1.15: calibration overlay window. Pushed straight through
        // — the PlayerScreen collects this flow + a ticker and hides
        // the overlay automatically the moment the wall-clock catches
        // up to the cutoff, so we don't need to write null back here.
        if (state.calibrateUntilMs != _calibrateUntilMs.value) {
            _calibrateUntilMs.value = state.calibrateUntilMs
            if (state.calibrateUntilMs != null) {
                LogBuffer.i(TAG, "Calibrate until ${state.calibrateUntilMs}")
            }
        }

        // Expose the latency-corrected offset so the calibration
        // overlay can render correctedNow(). Only updates when the
        // offset actually moves, which is rarely — keeps observers
        // cheap.
        // The overlay adds this to the wall clock, so convert from the
        // monotonic base the samples use.
        val freshOffset = if (clockSync.sampleCount > 0) {
            clockSync.bestOffsetMs + (SystemClock.elapsedRealtime() - System.currentTimeMillis())
        } else 0L
        if (freshOffset != _serverOffsetMs.value) {
            _serverOffsetMs.value = freshOffset
        }
        // v0.2.26: the daily network totals run on the store's clock.
        runCatching { traffic.setClock(LocationTaxonomy.timeZoneOfCity(store.locCity.first()), freshOffset) }

        // Group sync anchor. The tablet does all "which item should I
        // be on right now?" math locally using this epoch + the items
        // it already has. The legacy `playback` block also carries an
        // explicit itemId/position from the server — we ignore that
        // here and rely on local computation triggered at media-item
        // transitions, which is when seeks are invisible.
        val playback = state.playback
        if (playback != null && state.syncGroup != null && playback.loopStartedAtMs > 0) {
            // Pull the latency-corrected offset out of the clock-sync
            // helper. `bestOffsetMs` is the smallest-RTT sample in the
            // recent window — the one whose symmetric-latency
            // assumption (the math assumes upstream and downstream
            // legs took equal time) is tightest. Falls back to a
            // single-sample compute when we don't have any clock-sync
            // history yet (very first poll after launch).
            val serverOffsetRtMs = if (clockSync.sampleCount > 0) {
                clockSync.bestOffsetMs
            } else {
                val sn = state.serverNowMs
                if (sn != null) sn - SystemClock.elapsedRealtime() else 0L
            }
            val prev = _groupSync.value
            val next = GroupSyncAnchor(
                groupId = playback.groupId.ifEmpty { state.syncGroup },
                loopStartedAtMs = playback.loopStartedAtMs,
                serverOffsetRtMs = serverOffsetRtMs,
            )
            // v0.2.25: a start that's still ahead (a push or a restart) is
            // held back until just before it, so the old loop keeps playing
            // instead of freezing on the first frame for the whole wait.
            // v0.2.26: a push also brings a new playlist, which may still be
            // downloading in the background. Its start goes on screen with it
            // (applyTarget), so the old playlist isn't moved to the new start
            // meanwhile.
            val msUntilStart = next.loopStartedAtMs - (SystemClock.elapsedRealtime() + serverOffsetRtMs)
            val contentOnTheWay = state.revision != lastLiveRevision
            when {
                prev == null || prev.loopStartedAtMs == next.loopStartedAtMs -> {
                    _groupSync.value = next
                    stagedAnchor = null
                    pendingStart = null
                }
                contentOnTheWay -> {
                    stagedAnchor = next
                    pendingStart = PendingStart(state.revision, next)
                }
                msUntilStart > START_WINDOW_MS && msUntilStart <= 60_000L -> {
                    stagedAnchor = next
                    pendingStart = null
                    launchAnchorAt(next, msUntilStart - START_WINDOW_MS)
                }
                else -> {
                    _groupSync.value = next
                    stagedAnchor = null
                    pendingStart = null
                }
            }
            // One concise diagnostic line per poll so we can see if
            // sync is healthy without scraping logs. RTT under ~80 ms
            // on Wi-Fi is normal; if best-RTT stays high something is
            // off (CDN cold path, congested AP, etc.).
            if (prev == null || prev.serverOffsetRtMs != next.serverOffsetRtMs) {
                LogBuffer.i(
                    TAG,
                    "Clock sync — offset=${serverOffsetRtMs}ms, best-rtt=${clockSync.bestRttMs}ms, samples=${clockSync.sampleCount}",
                )
            }
        } else {
            _groupSync.value = null
            stagedAnchor = null
            pendingStart = null
        }

        // Per-location splash. Download (or clear) when the URL changes.
        // Skipped in SLOW poll mode — the per-location splash is ~70 MB
        // for the Smartech 4K asset; the APK-bundled splash is shown
        // instead so a cellular / metered install doesn't burn data on
        // it. FAST and NORMAL fetch as usual.
        if (_pollMode.value != PollMode.SLOW) {
            runCatching { updateSplash(base, state.splashUrl) }
                .onFailure { LogBuffer.w(TAG, "Splash update failed: ${it.message}") }
        }

        // Execute any pending commands the CMS queued. The server already
        // drained them in the GET response so we won't see them twice.
        for (cmd in state.commands) executeCommand(cmd.command)

        // v0.2.18: cache upcoming-event content in the background. Runs every
        // poll (the list changes without a playlist revision bump).
        runCatching { updatePreload(state.preload, base) }
            .onFailure { LogBuffer.w(TAG, "Preload update failed: ${it.message}") }

        // v0.2.26: the first answer from the server says whether downloads may
        // start. Spread out, so a store's screens don't all begin together
        // after a power cut. Nothing starts before the playlist is queued: it
        // goes ahead of the splash and event content set up above.
        val first = !haveServerState
        if (first) startJitter()
        try {
            applyServerPlaylist(state, base, forceSeen, pollNo)
        } finally {
            if (first) {
                haveServerState = true
                firstServerState.complete(Unit)
            }
            releaseOrphanStart(state.revision)
            kickSync()
        }
        // Heartbeats fire on their own loop (startHeartbeatLoop); no need to
        // piggy-back one here.
    }

    /** The playlist half of a poll: what should be on this screen? */
    private suspend fun applyServerPlaylist(state: LiveState, base: String, forceSeen: Int, pollNo: Long) {
        // No change to playlist? Bail — the sync queue is already working on
        // it, or it's all on screen.
        val forced = forceSeen != appliedForce.get()
        val target = syncTarget
        val knownRevision = target?.revision ?: lastLiveRevision
        if (!forced && state.revision == knownRevision &&
            (target != null || _state.value is State.Playing) &&
            !versionsChanged(state.items)
        ) {
            return
        }

        // v0.1.23: filter out videos that would overwhelm this device's
        // decoder. An uncompressed 202 MB / 30 s clip is ~54 Mbps — way
        // past what a 1 GB Amlogic box (TX3 Mini) can chew. Crashes the
        // activity hard. Better to skip the offending item with a
        // visible warning than die mid-playback.
        //
        // Filter ranges over LiveItem because that's where sizeMb +
        // durationSec come from the server. Items without size info
        // (legacy library entries, freshly-uploaded videos before the
        // probe runs) pass through — we'd rather attempt-and-watchdog
        // than refuse-and-blank.
        val deviceInfo = com.smartech.screens.util.DeviceInfo.snapshot(appContext)
        val safeMbps = deviceInfo.safeBitrateMbps.toDouble()
        val rawItems = state.items
        lastServerItemCount = rawItems.size
        val safeRaw = mutableListOf<LiveItem>()
        val skipped = mutableListOf<Pair<LiveItem, Double>>()
        for (li in rawItems) {
            // v0.2.14: stills aren't decoded like H.264, so the Mbps ceiling
            // (sizeMb × 8 / durationSec) is meaningless for them — a 20 MB
            // image on a 10 s dwell would read as "16 Mbps" and get wrongly
            // skipped. Images always pass the bitrate gate; an oversized one
            // is flagged "hires" server-side for the CMS warning instead.
            if (li.type == "image") {
                safeRaw += li
                continue
            }
            val sizeMb = li.sizeMb
            val durSec = li.durationSec?.toDouble()
            if (sizeMb == null || durSec == null || durSec <= 0.0) {
                safeRaw += li
                continue
            }
            // Bits per second = bytes-per-second × 8, and a "megabit"
            // is 1_000_000 bits (decimal); sizeMb here is decimal MB
            // (per scan-videos.py + the upload endpoint). So
            // bitrate_Mbps = sizeMb * 8 / durationSec exactly.
            val mbps = (sizeMb * 8.0) / durSec
            if (mbps <= safeMbps) {
                safeRaw += li
            } else {
                skipped += li to mbps
            }
        }
        if (skipped.isNotEmpty()) {
            for ((li, mbps) in skipped) {
                LogBuffer.w(
                    TAG,
                    "Skipped heavy video '${li.title}' — " +
                        "${"%.1f".format(mbps)} Mbps exceeds ${deviceInfo.safeBitrateMbps} Mbps " +
                        "safe ceiling for ${deviceInfo.decoderTier}-tier device " +
                        "(RAM ${deviceInfo.ramMb} MB). Compress the source or push to a higher-spec screen.",
                )
            }
        }

        val items = safeRaw.map { it.toVideoItem(base) }

        // Prune failure flags for videos that have left the playlist so the
        // maps don't grow unbounded across playlist churn (and a stale flag
        // can't linger if the same id is re-added later). Only prune when we
        // have a real (non-empty) playlist — the empty-items branch below keeps
        // the last-good playlist, so its ids are still live.
        if (items.isNotEmpty()) {
            val liveIds = items.map { it.id }.toSet()
            _downloadFailures.update { m -> m.filterKeys { it in liveIds } }
            _playbackFailures.update { m -> m.filterKeys { it in liveIds } }
        }

        if (items.isEmpty()) {
            // Distinguish "the server has actively cleared this screen"
            // from "the server lost its state" (e.g. a Cloud Run redeploy
            // before /data/per_screen.json persistence shipped — see
            // serve.py's _load_state_from_disk). The first warrants
            // dropping to splash; the second should keep playing what we
            // have until the server confirms a real change.
            //
            // Heuristic: an empty playlist is only trusted when the
            // server's revision is BOTH >0 AND strictly greater than the
            // last revision we acted on. Revision 0 = fresh in-memory
            // state; a non-monotonic step backwards means state was lost.
            val lastRevision = if (forced) -1 else lastLiveRevision
            val trustsTheClear =
                state.revision > 0 && state.revision > lastRevision
            appliedForce.set(forceSeen)
            if (trustsTheClear) {
                // Genuine clear — wipe the intent flow too so the staff
                // overlay shows the empty state.
                synchronized(cache.lock) {
                    _intendedPlaylist.value = emptyList()
                    _state.value = State.Empty("Waiting for content from the CMS")
                    lastPlaylist = null
                    syncTarget = null          // stops any download for the old one
                    lastLiveRevision = state.revision
                    reportedRevision = state.revision
                    lastTargetRevision = state.revision
                }
                runCatching {
                    store.clearLastPlaylistJson()
                    savedPlaylistJson = null
                }
            } else {
                if (state.revision != lastEmptyItemsLoggedRev) {
                    LogBuffer.w(
                        TAG,
                        "Server returned empty items at rev ${state.revision} " +
                            "(local rev $lastLiveRevision) — keeping last good playlist",
                    )
                    lastEmptyItemsLoggedRev = state.revision
                }
                // Re-publish whatever we last had so the player doesn't
                // accidentally fall through to splash on a subsequent
                // state-flow recomposition. Restore the intent flow too
                // — without this, the staff overlay's playlist view
                // would show empty even while the player keeps looping
                // the cached items, and the user could then accidentally
                // push that empty list back to the server.
                republish()
                val cached = syncTarget?.playlist ?: lastPlaylist
                if (cached != null) _intendedPlaylist.value = cached.items
            }
            return
        }

        LogBuffer.i(TAG, "Live revision ${state.revision} — ${items.size} items")
        val playlist = PlaylistResponse(
            screenId = store.locScreenCode.first() ?: "live",
            revision = "live-${state.revision}",
            tier = "MID_720P",
            items = items,
        )
        setTarget(playlist, state.revision, pollNo)
        appliedForce.set(forceSeen)
    }

    // ── Tablet → server: staff overlay actions ──────────────────────────

    /**
     * Replace the live server's playlist for THIS device with [items].
     * Used by the on-tablet staff overlay's playlist editor — delete a video,
     * reorder, etc. Body sent verbatim is the new full playlist.
     */
    suspend fun pushPlaylistToServer(items: List<VideoItem>, mode: String = "replace") {
        LogBuffer.i(TAG, "pushPlaylistToServer mode=$mode items=${items.size}")
        // v0.1.48: optimistic local update for the on-tablet Add-content
        // flow. As soon as the staff picks a video, surface it in the
        // playlist view with the existing download-progress badge —
        // staff get "added → downloading" feedback within one frame
        // instead of waiting up to a full poll interval for the server
        // round-trip + /api/state response. Replace mode mirrors the
        // server's contract (full overwrite). The next /api/state poll
        // reconciles either way; if the push failed server-side we just
        // re-render whatever the server says.
        if (mode == "append" && items.isNotEmpty()) {
            val existingIds = _intendedPlaylist.value.map { it.id }.toSet()
            val fresh = items.filter { it.id !in existingIds }
            if (fresh.isNotEmpty()) {
                _intendedPlaylist.value = _intendedPlaylist.value + fresh
                // v0.2.26: the download starts as soon as the server has
                // accepted the push (see the poll below), when the file's
                // version is known. Starting it here could fetch a file
                // that's already on disk under that version.
            }
        } else if (mode == "replace") {
            _intendedPlaylist.value = items
        }

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "pushPlaylistToServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val itemsJson = items.joinToString(",") { v ->
            buildString {
                append("{")
                append("\"id\":${q(v.id)},")
                append("\"title\":${q(v.title)},")
                v.brand?.let { append("\"brand\":${q(it)},") }
                v.product?.let { append("\"product\":${q(it)},") }
                v.durationSec?.let { append("\"durationSec\":$it,") }
                append("\"url\":${q(v.url)}")
                append("}")
            }
        }
        val body = """{"items":[$itemsJson],"mode":"$mode"}"""
        val url = "$base/api/screens/${urlEncode(deviceId)}/playlist"
        // Force IO — call sites are often Compose's main-thread scope, where
        // `execute()` would throw NetworkOnMainThreadException (with a null
        // message — that's the Android quirk that masked this earlier).
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url(url)
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) {
                        LogBuffer.w(TAG, "pushPlaylistToServer HTTP ${r.code} from $url")
                    } else {
                        LogBuffer.i(TAG, "pushPlaylistToServer OK")
                    }
                }
                forceNextApply()
                // Someone is standing at the screen: fetch what they added now.
                if (mode == "append") refreshNow(skipWait = true)
            }.onFailure {
                LogBuffer.w(TAG, "pushPlaylistToServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** Toggle the per-screen splash flag on the server. */
    suspend fun setMixSplashOnServer(value: Boolean) {
        LogBuffer.i(TAG, "setMixSplashOnServer → $value")
        // Optimistic local update so the toggle's visual flips instantly,
        // before the next polling tick.
        _mixSplash.value = value
        liveScope.launch { runCatching { republish() } }

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setMixSplashOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"mixSplash":$value}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/mix-splash")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setMixSplashOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setMixSplashOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setMixSplashOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** Toggle the per-screen product-info-card flag on the server. When on,
     *  /api/state enriches the playing item with its price + description so
     *  the on-screen card can render. Same write-through path as the CMS
     *  ScreenDetail toggle — the next poll pulls the enriched item back. */
    suspend fun setProductCardOnServer(value: Boolean) {
        LogBuffer.i(TAG, "setProductCardOnServer → $value")
        // Optimistic local flip so the toggle + overlay gate react instantly.
        // The card's price/description only arrive once the server sees the
        // flag on (they're attached in /api/state), so force a re-fetch below.
        _productCard.value = value

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setProductCardOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"productCard":$value}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/product-card")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setProductCardOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setProductCardOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setProductCardOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** v0.2.0: toggle the per-screen playback-progress-bar flag on the server.
     *  Same write-through path as [setProductCardOnServer]; the bar itself
     *  reads position straight off ExoPlayer, so nothing needs re-fetching —
     *  the optimistic flip is all the overlay needs to appear. */
    suspend fun setProgressBarOnServer(value: Boolean) {
        LogBuffer.i(TAG, "setProgressBarOnServer → $value")
        _progressBar.value = value

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setProgressBarOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"progressBar":$value}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/progress-bar")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setProgressBarOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setProgressBarOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setProgressBarOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** Toggle the per-screen audio mute/unmute flag on the server. The
     *  global flag overrides "default to mute"; if it's off the player
     *  falls back to the per-video defaultUnmute setting from the
     *  Content Library. */
    suspend fun setAudioOnServer(value: Boolean) {
        LogBuffer.i(TAG, "setAudioOnServer → $value")
        // Optimistic local update — UI + player react instantly.
        _audioOn.value = value
        liveScope.launch { runCatching { republish() } }

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setAudioOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"audioOn":$value}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/audio")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setAudioOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setAudioOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setAudioOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** Set this screen's poll cadence on the server. Optimistic local
     *  update means the next tick already uses the new interval; the
     *  POST also persists the choice so it survives a reboot. */
    suspend fun setPollModeOnServer(mode: PollMode) {
        LogBuffer.i(TAG, "setPollModeOnServer → ${mode.wire}")
        _pollMode.value = mode

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setPollModeOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"pollMode":${q(mode.wire)}}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/poll-mode")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setPollModeOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setPollModeOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setPollModeOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** v0.1.38: pull custom stores from `/api/stores` and merge them
     *  into [LocationTaxonomy]. Called once on startLiveSync — failures
     *  leave the built-in list intact. The endpoint is unauthenticated
     *  so this works pre-login too. */
    private suspend fun refreshStoresFromServer(base: String) {
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder().url("$base/api/stores").build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) {
                        LogBuffer.w(TAG, "refreshStoresFromServer HTTP ${r.code}")
                        return@use
                    }
                    val raw = r.body?.string().orEmpty()
                    val parsed = liveJson.decodeFromString(StoresEnvelope.serializer(), raw)
                    val mapped = parsed.stores.mapNotNull { s ->
                        val id = s.id ?: return@mapNotNull null
                        val name = s.name ?: return@mapNotNull null
                        val city = s.city ?: return@mapNotNull null
                        LocationTaxonomy.Store(
                            id = id,
                            name = name,
                            address = s.address.orEmpty(),
                            cityCode = city,
                            kind = if (s.kind.equals(LocationTaxonomy.KIND_OFFICE, ignoreCase = true))
                                LocationTaxonomy.KIND_OFFICE else LocationTaxonomy.KIND_RETAIL,
                        )
                    }
                    // Only log a change — the setup screen re-polls this.
                    if (LocationTaxonomy.setCustomStores(mapped)) {
                        LogBuffer.i(TAG, "Loaded ${mapped.size} custom stores from server " +
                            "(${mapped.count { it.isOffice }} offices)")
                    }
                }
            }.onFailure {
                LogBuffer.w(TAG, "refreshStoresFromServer failed: ${it.message}")
            }
        }
    }

    @Serializable
    private data class StoresEnvelope(val stores: List<RemoteStore> = emptyList())

    @Serializable
    private data class RemoteStore(
        val id: String? = null,
        val name: String? = null,
        val address: String? = null,
        val city: String? = null,
        val kind: String? = null,
    )

    /** v0.2.15: re-pull the store/office list on demand. The setup screen
     *  calls this while it's open, so a location added in the CMS shows up
     *  without restarting the tablet. */
    suspend fun refreshStores() {
        val base = store.liveServerUrl.first()?.takeIf { it.isNotBlank() }
            ?: com.smartech.screens.BuildConfig.API_BASE.removeSuffix("/api")
        refreshStoresFromServer(base.trimEnd('/'))
    }

    /** v0.1.29: tablet-driven calibration trigger for the on-device
     *  command palette. Hits the server's own
     *  `/api/sync-groups/<deviceId>/calibrate` endpoint as if from
     *  the CMS — the server treats a lone deviceId as a one-screen
     *  "group" and writes `calibrateUntilMs` straight onto the
     *  per-screen record. The next poll surfaces it in /api/state
     *  and [calibrateUntilMsFlow] flips. No new server code; this
     *  is just a tablet-local convenience caller.
     *
     *  Best-effort — failures log but don't throw, since this is
     *  fired from a UI button and the user can just press it again.
     */
    suspend fun triggerLocalCalibration(durationSec: Int) {
        val base = store.liveServerUrl.first()?.trimEnd('/') ?: return
        // v0.2.25: the whole group's clock test when this screen is in one
        // (the server lets a member test its own group); just this screen
        // otherwise.
        val target = _syncGroup.value ?: store.ensureDeviceId()
        val body = """{"durationSec":$durationSec}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/sync-groups/${urlEncode(target)}/calibrate")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()          // v0.2.9.1: self-calibrate needs the secret too
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) {
                        LogBuffer.w(TAG, "triggerLocalCalibration HTTP ${r.code}")
                    } else {
                        LogBuffer.i(TAG, "Local calibration triggered (${durationSec}s)")
                    }
                }
                // Force the next refresh past the unchanged-revision
                // short-circuit.
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "triggerLocalCalibration failed: ${it.message}")
            }
        }
        // Force a poll right now so the new calibrateUntilMs lands
        // without waiting for the next scheduled tick. refreshNow
        // pumps the live-sync loop's coroutine.
        refreshNow()
    }

    /** Trigger an immediate playlist refresh from any UI surface
     *  (staff overlay's "Refresh now" button or the CMS-side refresh
     *  command). Fires off the live polling loop's queue so it doesn't
     *  wait for the next sleep tick — useful when the tablet is in
     *  Slow mode (5 min between regular polls) and someone wants to
     *  see their push land right now.
     *
     *  v0.2.26: [skipWait] is for a person asking: downloads start at once,
     *  without the spread-out wait and even while the server is holding them. */
    fun refreshNow(skipWait: Boolean = false) {
        LogBuffer.i(TAG, "refreshNow() requested")
        if (skipWait) {
            urgentUntilMs = SystemClock.elapsedRealtime() + URGENT_MS
            retries.clear()
        }
        // Treat the response as new even when the server returns the same
        // revision — useful for the CMS-side "Refresh now" command flow where
        // the change may already have landed in a previous poll.
        forceNextApply()
        liveScope.launch {
            runCatching { refreshPlaylist() }
                .onFailure { LogBuffer.w(TAG, "refreshNow() tick failed: ${it.message}") }
            kickSync()
        }
    }

    /**
     * v0.1.76: "Restart the video player" — the light recovery step.
     *
     * A screen can end up sitting on the bundled splash even though the
     * server has pushed content that's already downloaded — e.g. the
     * first push right after setup didn't flip the player off the splash.
     * This forces a fresh re-apply so it switches to the cached content
     * WITHOUT tearing the activity down: re-publish the cached playlist
     * with a bumped revision (so PlayerScreen's state collector re-fires
     * and PlayerController.apply()'s source-key guard rebuilds the queue),
     * then re-pull from the server in case the local copy is stale.
     *
     * Fired by the CMS "Restart player" command and as the first rung of
     * the watchdog's stuck-on-splash recovery ladder. If it doesn't take,
     * the watchdog escalates to scheduleSelfRestart() (a full reboot).
     */
    fun restartPlayer() {
        LogBuffer.w(TAG, "Restart player — forcing a fresh re-apply + re-pull")
        forceReapply()
        refreshNow()
    }

    /** Re-publish the last-known playlist with a bumped revision so the
     *  player rebuilds its queue even when the revision itself is
     *  unchanged. No-op until at least one item is cached — the splash is
     *  the right thing to show while downloads are still in flight. */
    private var reapplyNonce = 0
    private fun forceReapply() {
        synchronized(cache.lock) {
            val pl = lastPlaylist ?: return
            val local = localItems(pl)
            if (local.isEmpty()) {
                LogBuffer.i(TAG, "forceReapply — nothing cached yet; leaving the splash up")
                return
            }
            reapplyNonce += 1
            _state.value = State.Playing(local, "${pl.revision}#r$reapplyNonce")
            LogBuffer.i(TAG, "forceReapply — re-published ${local.size} item(s) (nonce $reapplyNonce)")
        }
    }

    /** v0.1.76: true when the server has pushed a non-empty playlist AND
     *  every item is already cached on disk — i.e. the player *ought* to
     *  be showing content, not the splash. The watchdog uses this to tell
     *  "genuinely stuck on the splash" (recoverable by restart/reboot)
     *  apart from "still downloading" (where the splash is the correct
     *  fallback and a reboot would be pointless — and risk a reboot loop). */
    fun hasPlayableContentPending(): Boolean {
        val intended = _intendedPlaylist.value
        return intended.isNotEmpty() && intended.all { cache.has(it) }
    }

    /** v0.1.66: manual content-library (brands + videos) re-pull, fired
     *  from the staff overlay's "Refresh content library" button. The
     *  same pull also runs automatically on every app startup (see
     *  [startLiveSync]) so a relaunch — including the one after an APK
     *  update — always lands the latest library. */
    fun refreshLibraryNow() {
        LogBuffer.i(TAG, "refreshLibraryNow() requested")
        liveScope.launch {
            val url = store.liveServerUrl.first()?.trimEnd('/')
            runCatching { remoteLibrary.refresh(url) }
                .onFailure { LogBuffer.w(TAG, "refreshLibraryNow() failed: ${it.message}") }
        }
    }

    /** v0.2.26: the staff menu opened. Bring the library up to date unless
     *  it was checked in the last few minutes. */
    fun refreshLibraryIfOld() {
        if (remoteLibrary.isOlderThan(LIBRARY_STALE_MS)) refreshLibraryNow()
    }

    /** Push a new HDMI mode override to the server. `null` clears
     *  the override (== auto). Non-null must match one of the modeIds
     *  this tablet reported in supportedModes — the server stores
     *  whatever it's given but the tablet itself validates against
     *  the current supportedModes list when applying. Optimistic
     *  local update means MainActivity's collector fires immediately,
     *  before the next poll round-trips. */
    suspend fun setDisplayModeOnServer(modeId: Int?) {
        LogBuffer.i(TAG, "setDisplayModeOnServer → ${modeId ?: "(auto)"}")
        _displayMode.value = modeId

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setDisplayModeOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val bodyValue = modeId?.toString() ?: "null"
        val body = """{"displayMode":$bodyValue}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/display-mode")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setDisplayModeOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setDisplayModeOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setDisplayModeOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    /** Set this screen's sync-group membership on the server. Null or
     *  blank string detaches the screen from any group. Returns whether the
     *  server took it: the screen only shows the new group once it has (it
     *  used to show it straight away, even when the request then failed). */
    suspend fun setSyncGroupOnServer(value: String?): Boolean {
        val normalised = value?.trim()?.ifBlank { null }
        LogBuffer.i(TAG, "setSyncGroupOnServer → ${normalised ?: "(none)"}")

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setSyncGroupOnServer skipped — no liveServerUrl set")
            return false
        }
        var ok = false
        val deviceId = store.ensureDeviceId()
        // null encodes as JSON null so the server clears the field.
        val bodyValue = if (normalised == null) "null" else q(normalised)
        val body = """{"syncGroup":$bodyValue}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/sync-group")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setSyncGroupOnServer HTTP ${r.code}")
                    else {
                        ok = true
                        LogBuffer.i(TAG, "setSyncGroupOnServer OK")
                    }
                }
                if (ok) forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setSyncGroupOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
        if (ok) _syncGroup.value = normalised
        return ok
    }

    /** v0.2.9: set this screen's display rotation from the tablet (Device
     *  admin). Posts to the same per-screen `rotation` endpoint the CMS uses,
     *  so the server stays the single source of truth and the setting survives
     *  reboots. Applies locally first so the screen turns immediately. */
    suspend fun setRotationOnServer(degrees: Int) {
        val norm = if (degrees in intArrayOf(90, 180, 270)) degrees else 0
        LogBuffer.i(TAG, "setRotationOnServer → $norm")
        // Optimistic local apply — RotatedRoot rotates on the next frame, before
        // the poll echoes the server value back. Bump _rotationApplied so the
        // echo doesn't trigger a redundant store write.
        _rotationApplied = norm
        store.setRotation(norm)

        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) {
            LogBuffer.w(TAG, "setRotationOnServer skipped — no liveServerUrl set")
            return
        }
        val deviceId = store.ensureDeviceId()
        val body = """{"rotation":$norm}"""
        kotlinx.coroutines.withContext(Dispatchers.IO) {
            runCatching {
                val req = Request.Builder()
                    .url("$base/api/screens/${urlEncode(deviceId)}/rotation")
                    .post(body.toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()          // v0.2.9.1: server ENFORCEs it → 403 without
                    .build()
                httpClient.newCall(req).execute().use { r ->
                    if (!r.isSuccessful) LogBuffer.w(TAG, "setRotationOnServer HTTP ${r.code}")
                    else LogBuffer.i(TAG, "setRotationOnServer OK")
                }
                forceNextApply()
            }.onFailure {
                LogBuffer.w(TAG, "setRotationOnServer failed: ${it.javaClass.simpleName}: ${it.message ?: "(no message)"}", it)
            }
        }
    }

    private fun urlEncode(s: String) = java.net.URLEncoder.encode(s, "UTF-8")

    /**
     * Attach the server-issued device secret as `X-Device-Secret` to a
     * self-edit request when we have one. The tablet's own no-login
     * self-edit POSTs (playlist/audio/poll-mode/sync-group/display-mode/
     * mix-splash) carry this, and since v0.2.16 so does the modern build's
     * /api/state poll (the server gates the web page mode URL on it) —
     * NOT heartbeat/register. If the
     * secret is null/blank the header is omitted (the server currently
     * grace-allows a missing header). Reads the stored secret via a suspend
     * flow, so call from inside the existing IO coroutine of each sender.
     */
    private suspend fun okhttp3.Request.Builder.withDeviceSecret(): okhttp3.Request.Builder {
        val secret = store.deviceSecret.first()
        if (!secret.isNullOrBlank()) header("X-Device-Secret", secret)
        return this
    }

    /**
     * Restart the player. Old implementation used AlarmManager.set +
     * killProcess, but on Android 11+ pending alarms get cancelled
     * when the scheduling app's process dies and the bundled-OS
     * "background activity launch" restrictions kept the alarm from
     * actually firing on some TV boxes. Result: the CMS Reboot
     * button looked like it killed the app but the app never came
     * back.
     *
     * New implementation: launch a fresh MainActivity with
     * CLEAR_TASK + NEW_TASK before the old one dies. The activity
     * stack is wiped, ExoPlayer / repository state is rebuilt; the
     * JVM keeps running so the relaunch is reliable. For a "true"
     * process restart, use Clear cache + Reboot.
     */
    /** Public form for the playback watchdog (and any other nuclear-
     *  option recovery path that needs to bounce the activity without
     *  killing the JVM). */
    fun scheduleSelfRestart() = doScheduleSelfRestart()

    private fun doScheduleSelfRestart() {
        val intent = android.content.Intent(appContext, com.smartech.screens.MainActivity::class.java).apply {
            flags = android.content.Intent.FLAG_ACTIVITY_NEW_TASK or
                android.content.Intent.FLAG_ACTIVITY_CLEAR_TASK
        }
        try {
            appContext.startActivity(intent)
        } catch (e: Throwable) {
            LogBuffer.w(TAG, "scheduleSelfRestart startActivity failed: ${e.message}", e)
        }
    }

    /**
     * Resolve the per-screen splash, kept at `<filesDir>/splash/<hash>.mp4`.
     * Setting [_remoteSplashFile] to null tells the player to use the bundled
     * splash instead. v0.2.26: only decides which one is wanted; [syncLoop]
     * downloads it, so a slow splash can't hold up the playlist.
     */
    private fun updateSplash(base: String, relativeOrAbsoluteUrl: String?) {
        val absUrl = relativeOrAbsoluteUrl?.let { url ->
            when {
                url.startsWith("http://") || url.startsWith("https://") -> url
                url.startsWith("/") -> base + url
                else -> "$base/$url"
            }
        }
        if (absUrl == null) {
            splashWanted = null
            if (lastSplashUrl != null) {
                lastSplashUrl = null
                _remoteSplashFile.value = null
                LogBuffer.i(TAG, "Splash → bundled (no remote URL)")
            }
            return
        }
        // Stable filename from URL hash so we can detect cache hits. The
        // server appends ?v=<size> so a replaced splash gets a new hash.
        val splashRoot = java.io.File(appContext.filesDir, "splash").apply { mkdirs() }
        val safeName = absUrl.hashCode().toUInt().toString(16) + ".mp4"
        val target = java.io.File(splashRoot, safeName)
        if (absUrl != lastSplashUrl) {
            // New splash URL → reset the retry backoff and point at it.
            lastSplashUrl = absUrl
            retries.remove(SPLASH_RETRY_KEY)
        }
        if (target.length() > 0L) {
            splashWanted = null
            if (_remoteSplashFile.value != target) {
                // First splash of this run: nothing is using an older one.
                if (_remoteSplashFile.value == null) {
                    splashRoot.listFiles()?.forEach { if (it != target) it.delete() }
                }
                _remoteSplashFile.value = target
                LogBuffer.i(TAG, "Splash → cached $safeName")
            }
            return
        }
        if (_remoteSplashFile.value == null) {
            // v0.2.26: show the last one we had until the new one is here.
            splashRoot.listFiles { f -> f.isFile && f.name.endsWith(".mp4") && f.length() > 0L }
                ?.maxByOrNull { it.lastModified() }
                ?.let { _remoteSplashFile.value = it }
        }
        if (splashWanted?.url != absUrl) splashWanted = SplashWanted(absUrl, target)
    }

    /** v0.2.26: own client for the same reason as VideoCache's: a splash can
     *  be 70 MB, and the shared client gives up on any call after 60 s. */
    private val splashHttp: okhttp3.OkHttpClient by lazy {
        httpClient.newBuilder()
            .connectTimeout(15, java.util.concurrent.TimeUnit.SECONDS)
            .readTimeout(45, java.util.concurrent.TimeUnit.SECONDS)
            .callTimeout(0, java.util.concurrent.TimeUnit.MILLISECONDS)
            .retryOnConnectionFailure(true)
            .build()
    }

    /** Download the wanted splash — resumable: append to the .part on a 206,
     *  restart on a 200. One attempt; [syncLoop] retries for as long as it's
     *  wanted, and stops it if a playlist video is waiting. */
    private suspend fun downloadSplash(wanted: SplashWanted) {
        val target = wanted.file
        val partial = java.io.File(target.parentFile, target.name + ".part")
        val before = partial.length()
        try {
            val reqB = Request.Builder().url(wanted.url)
            if (before > 0L) reqB.header("Range", "bytes=$before-")
            splashHttp.newCall(reqB.build()).execute().use { r ->
                if (r.code == 416) {
                    // Our partial is as long as the file, or longer. Exactly as
                    // long = finished but never renamed.
                    val real = r.header("Content-Range")?.substringAfterLast('/', "")?.trim()?.toLongOrNull()
                    if (real == null || real != before) {
                        partial.delete()
                        throw IOException("Splash changed on the server")
                    }
                    return@use
                }
                if (r.code == 404 || r.code == 410) throw DownloadRefusedException("HTTP ${r.code}")
                if (!r.isSuccessful) throw IOException("HTTP ${r.code}")
                val body = r.body ?: throw IOException("Empty splash body")
                val append = before > 0L && r.code == 206
                // Bytes the server says are in THIS body (remaining range on
                // a 206, whole file on a 200). Used for the premature-EOF
                // guard below — a midstream socket close often surfaces as a
                // clean read()==-1 with no exception, and without this check
                // we'd rename a truncated .part into .mp4 and hand a broken
                // splash to the player. Mirrors VideoCache/Updater.
                val expectedBodyBytes = body.contentLength()
                var bytesFromBody = 0L
                var lastCheckNs = System.nanoTime()
                java.io.FileOutputStream(partial, append).use { out ->
                    val buf = ByteArray(64 * 1024)
                    body.byteStream().use { input ->
                        while (true) {
                            val read = input.read(buf)
                            if (read == -1) break
                            out.write(buf, 0, read)
                            bytesFromBody += read
                            val now = System.nanoTime()
                            if (now - lastCheckNs >= 2_000_000_000L) {
                                lastCheckNs = now
                                if (splashWanted?.url != wanted.url || playlistWaiting()) {
                                    throw DownloadCancelledException()
                                }
                            }
                        }
                    }
                    runCatching { out.fd.sync() }
                }
                if (expectedBodyBytes > 0 && bytesFromBody < expectedBodyBytes) {
                    throw IOException("Premature EOF on splash: got $bytesFromBody of $expectedBodyBytes body bytes")
                }
                // Over 32 MB the server sends no length, so a cut connection
                // looks like the end. The address says how long it should be.
                val size = wanted.url.toHttpUrlOrNull()?.queryParameter("v")?.toLongOrNull() ?: 0L
                if (expectedBodyBytes < 0 && partial.length() < size) {
                    throw IOException("Splash cut short: got ${partial.length()} of $size bytes")
                }
            }
            if (!partial.renameTo(target)) {
                partial.delete()
                throw IOException("Could not save splash file")
            }
            retries.remove(SPLASH_RETRY_KEY)
            traffic.addDownloaded()
            if (splashWanted?.url == wanted.url) {
                splashWanted = null
                val previous = _remoteSplashFile.value
                _remoteSplashFile.value = target
                // Each splash URL (server appends ?v=<size> so a replaced
                // splash gets a new hash → a new <hash>.mp4) otherwise leaves
                // the old file behind forever. Keep the one that was showing:
                // a queue with the splash mixed in still points at it.
                target.parentFile?.listFiles()?.forEach { f ->
                    if (f != target && f != previous) f.delete()
                }
                LogBuffer.i(TAG, "Splash → downloaded ${target.name}")
            }
        } catch (c: CancellationException) {
            throw c
        } catch (c: DownloadCancelledException) {
            LogBuffer.i(TAG, "Splash download paused")
            delay(CANCELLED_PAUSE_MS)
        } catch (t: Throwable) {
            val wait = noteFailure(SPLASH_RETRY_KEY, t, madeProgress = partial.length() > before)
            LogBuffer.w(TAG, "Splash download failed: ${t.message}; retry in ${wait / 1000}s")
        }
    }

    /** Apply a CMS-issued command. Best-effort; logs on success and failure. */
    private suspend fun executeCommand(command: String) {
        LogBuffer.w(TAG, "Command received: $command")
        when (command) {
            "reboot" -> {
                LogBuffer.w(TAG, "Reboot — restarting activity")
                // Let the heartbeat ack flush before we yank the
                // activity. 200ms is enough for the OkHttp call to
                // commit; longer than 200ms isn't worth a stuck UI.
                kotlinx.coroutines.delay(200)
                scheduleSelfRestart()
                // No more killProcess. On Android 11+ alarms scheduled
                // by the dying process get cancelled, so the old
                // "kill + relaunch via AlarmManager" pattern was leaving
                // tablets dark. CLEAR_TASK in the new activity intent
                // resets the back stack; the JVM continues, repository
                // singletons get garbage-collected when the activity
                // finishes, ExoPlayer is rebuilt fresh.
            }
            "clearCache" -> {
                clearCache()
                LogBuffer.i(TAG, "Cache cleared")
            }
            "unregister" -> {
                store.clearRegistration()
                store.setLocRegion(null); store.setLocCity(null); store.setLocStoreId(null)
                store.setLocConcept(null); store.setLocFloor(null); store.setLocTable(null)
                store.setLocScreenCode(null)
                store.setLiveServerUrl(null)
                LogBuffer.w(TAG, "Unregistered — onboarding will reappear")
            }
            "update" -> {
                // CMS asked us to self-update right now. Updater
                // handles "already up to date" silently — no overlay
                // flash if the latest release is what we're running.
                LogBuffer.i(TAG, "Update command received — checking for newer release")
                // v0.2.26: on its own coroutine, so the polls don't stop while
                // the app downloads.
                val u = updater
                if (u == null) LogBuffer.w(TAG, "Updater not wired — ignoring command")
                else liveScope.launch { runCatching { u.checkAndUpdate(surfaceFailures = true) } }
            }
            "refresh" -> {
                // CMS pressed "Refresh now" — the latest /api/state we
                // just received already contained any newly-pushed
                // playlist, so the bulk of the work is already done.
                // Still call refreshNow() to be defensive: it resets
                // the last-known revision so any change we somehow
                // missed gets re-applied on the very next tick.
                LogBuffer.i(TAG, "Refresh command — kicking next poll")
                refreshNow(skipWait = true)
                // v0.2.16: in web page mode "Refresh" also reloads the page.
                if (_webHealth.value.showing) _webReloadRequests.value += 1
            }
            "restartPlayer" -> {
                // CMS "Restart player" — the light recovery for a screen
                // stuck on the splash with content already downloaded.
                // Re-applies the cached playlist in-process; if it stays
                // stuck, the watchdog escalates to a full reboot.
                LogBuffer.i(TAG, "Restart-player command — re-applying the player")
                restartPlayer()
                // v0.2.16: in web page mode, rebuild the WebView from scratch.
                if (_webHealth.value.showing) _webRebuildRequests.value += 1
            }
            "sendLogs" -> {
                // CMS "Request logs" — upload the full current log buffer
                // so the operator can read this screen's latest logs.
                LogBuffer.i(TAG, "Send-logs command — uploading current log buffer")
                shipFullLogSnapshot()
            }
            else -> LogBuffer.w(TAG, "Unknown command: $command")
        }
    }

    /** Build the structured location JSON snippet sent in heartbeat + register. */
    private suspend fun locationJson(): String {
        val region     = store.locRegion.first()
        val city       = store.locCity.first()
        val storeId    = store.locStoreId.first()
        val concept    = store.locConcept.first()
        val floor      = store.locFloor.first()
        val table      = store.locTable.first()
        val screenCode = store.locScreenCode.first()
        return buildString {
            append("{")
            val parts = mutableListOf<String>()
            region?.let     { parts += "\"region\":${q(it)}" }
            city?.let       { parts += "\"city\":${q(it)}" }
            storeId?.let    { parts += "\"storeId\":${q(it)}" }
            concept?.let    { parts += "\"concept\":${q(it)}" }
            floor?.let      { parts += "\"floor\":${q(it)}" }
            table?.let      { parts += "\"table\":${q(it)}" }
            screenCode?.let { parts += "\"screenCode\":${q(it)}" }
            append(parts.joinToString(","))
            append("}")
        }
    }

    private suspend fun sendHeartbeat(base: String, currentRevision: Int) {
        val deviceId = store.ensureDeviceId()
        val info = DeviceInfo.snapshot(appContext)
        val locationName = listOfNotNull(
            store.locStoreId.first(),
            store.locFloor.first(),
            store.locTable.first(),
            store.locScreenCode.first(),
        ).joinToString(" · ")
        val cachedIds = cachedItemIds().joinToString(",") { "\"$it\"" }
        // v0.2.26: the day's network totals; left out until the time is known.
        val trafficField = traffic.heartbeatJson()?.let { ",\n              \"traffic\": $it" } ?: ""
        val tier = if (info.ramMb >= 3000) "1080p" else "720p"
        // Enumerate supported HDMI modes so the CMS resolution picker
        // has something to render. Returns [] on devices where the
        // Display API doesn't cooperate, which the CMS handles by
        // hiding the picker entirely (auto = no override).
        val modes = com.smartech.screens.util.DisplayModes.supported(appContext)
        val supportedModesJson = modes.joinToString(",") { m ->
            """{"id":${m.id},"w":${m.width},"h":${m.height},"hz":${m.refreshHz}}"""
        }
        val activeModeId = com.smartech.screens.util.DisplayModes.active(appContext)
        // v0.2.16: OS + WebView versions (reported by every screen — it's how
        // we check a box can run web page mode) and web page health.
        val webView = com.smartech.screens.util.WebViewInfo.current(appContext)
        val web = _webHealth.value
        // v0.2.23: is the screen on and is the lock screen up — how the CMS
        // tells whether a dashboard box is awake and unlocked.
        val power = appContext.getSystemService(android.content.Context.POWER_SERVICE) as? android.os.PowerManager
        val keyguard = appContext.getSystemService(android.content.Context.KEYGUARD_SERVICE) as? android.app.KeyguardManager
        val body = """
            {
              "deviceId": "$deviceId",
              "name": ${q(locationName.ifBlank { "Demo tablet" })},
              "location": ${locationJson()},
              "currentRevision": $currentRevision,
              "status": "ONLINE",
              "deviceModel": ${q(android.os.Build.MANUFACTURER + " " + android.os.Build.MODEL)},
              "ramMb": ${info.ramMb},
              "screenWidth": ${info.widthPx},
              "screenHeight": ${info.heightPx},
              "orientation": ${q(info.orientation)},
              "tier": ${q(tier)},
              "decoderTier": ${q(info.decoderTier)},
              "safeBitrateMbps": ${info.safeBitrateMbps},
              "appVersion": ${q(com.smartech.screens.BuildConfig.VERSION_NAME)},
              "appFlavor": ${q(com.smartech.screens.BuildConfig.FLAVOR)},
              "cacheBytes": ${cache.totalBytes()},
              "freeStorageBytes": ${cache.usableSpace()},
              "cachedVideoIds": [${cachedIds}],
              "supportedModes": [${supportedModesJson}],
              "activeDisplayMode": ${activeModeId},
              "androidVersion": ${q(android.os.Build.VERSION.RELEASE ?: "")},
              "androidSdk": ${android.os.Build.VERSION.SDK_INT},
              "webViewPackage": ${qOrNull(webView?.packageName)},
              "webViewVersion": ${qOrNull(webView?.versionName)},
              "playerContentMode": ${q(if (web.showing) "web" else "playlist")},
              "webStatus": ${qOrNull(web.status)},
              "webLoadedHost": ${qOrNull(web.loadedHost)},
              "webLastLoadAt": ${web.lastLoadAtMs?.let { it / 1000.0 } ?: "null"},
              "webLastError": ${qOrNull(web.lastError)},
              "webLastErrorAt": ${web.lastErrorAtMs?.let { it / 1000.0 } ?: "null"},
              "webViewport": ${qOrNull(web.viewport)},
              "autoConfirmEnabled": ${com.smartech.screens.update.InstallAutoConfirm.isServiceEnabled(appContext)},
              "screenOn": ${power?.isInteractive ?: "null"},
              "keyguardLocked": ${keyguard?.isKeyguardLocked ?: "null"},
              "awakeHeld": $awakeHeld,
              "sync": ${syncReportJson()}$trafficField
            }
        """.trimIndent()
        runCatching {
            val req = Request.Builder()
                .url("$base/api/screens/heartbeat")
                .post(body.toRequestBody("application/json".toMediaType()))
                .build()
            httpClient.newCall(req).execute().use { r ->
                if (r.isSuccessful) onHeartbeatReply(r.body?.string().orEmpty())
            }
        }.onFailure { LogBuffer.throttledW(TAG, "heartbeat-fail", "Heartbeat failed: ${it.message}") }
    }

    /** v0.2.25: the reply to each heartbeat carries the screen's revision and
     *  its group's loop start. If either isn't what this screen has, check the
     *  playlist now rather than waiting up to a minute for the next poll: a
     *  push to a group is only a start "together" if every screen sees it. */
    @Serializable
    private data class HeartbeatReply(
        val revision: Int? = null,
        val syncLoopStartedAtMs: Long? = null,
    )

    private fun onHeartbeatReply(body: String) {
        val reply = runCatching { liveJson.decodeFromString(HeartbeatReply.serializer(), body) }.getOrNull() ?: return
        // v0.2.26: the revision this screen knows about, including one still
        // downloading. Not the one on screen: during a long download that
        // would re-check the playlist on every heartbeat.
        val known = syncTarget?.revision ?: lastLiveRevision
        val anchor = _groupSync.value
        val staged = stagedAnchor
        val revisionNew = reply.revision != null && known >= 0 && reply.revision != known
        val loopMs = reply.syncLoopStartedAtMs
        val loopNew = loopMs != null &&
            loopMs != anchor?.loopStartedAtMs && loopMs != staged?.loopStartedAtMs
        if (!revisionNew && !loopNew) return
        val now = SystemClock.elapsedRealtime()
        if (now - lastFastRefreshAtMs < 4_000L) return
        lastFastRefreshAtMs = now
        LogBuffer.i(TAG, "Heartbeat says revision ${reply.revision} / loop $loopMs: checking the playlist now")
        liveScope.launch {
            runCatching { refreshPlaylist() }
                .onFailure { LogBuffer.w(TAG, "Fast refresh failed: ${it.message}") }
        }
    }

    /** The "sync" part of the heartbeat, or null when not in a group. */
    private fun syncReportJson(): String {
        val group = _groupSync.value ?: return "null"
        val r = syncReportProvider?.invoke() ?: return "null"
        val playable = (_state.value as? State.Playing)?.items?.size ?: 0
        val total = maxOf(lastServerItemCount, r.items)
        val missing = (lastServerItemCount - playable).coerceAtLeast(0)
        val rtt = if (clockSync.sampleCount > 0) clockSync.bestRttMs.toString() else "null"
        return """{"group": ${q(group.groupId)}, "anchorMs": ${r.anchorMs}, "itemIndex": ${r.itemIndex}, """ +
            """"itemId": ${qOrNull(r.itemId)}, "positionMs": ${r.positionMs}, """ +
            """"driftMs": ${r.driftMs?.toString() ?: "null"}, "offsetMs": ${_serverOffsetMs.value}, "rttMs": $rtt, """ +
            """"samples": ${clockSync.sampleCount}, "speed": ${r.speed}, "seeks": ${r.seeks}, """ +
            """"items": $total, "missing": $missing, "state": ${q(r.state)}}"""
    }

    /** Minimal view of POST /api/screens/register's JSON response — we only
     *  need the server-issued device secret (used for self-edit auth). */
    @Serializable
    private data class RegisterLiveResponse(
        val deviceSecret: String? = null,
    )

    /** First-time-seen handshake. Cheap to call repeatedly. */
    private suspend fun registerLive(base: String) {
        val deviceId = store.ensureDeviceId()
        // The screen's name is its screen code (the server and CMS treat them
        // as one value).
        val name = store.locScreenCode.first()?.takeIf { it.isNotBlank() } ?: "Demo tablet"
        val body = """
            {
              "deviceId": "$deviceId",
              "name": ${q(name)},
              "location": ${locationJson()},
              "appVersion": "${com.smartech.screens.BuildConfig.VERSION_NAME}",
              "appFlavor": "${com.smartech.screens.BuildConfig.FLAVOR}"
            }
        """.trimIndent()
        runCatching {
            val req = Request.Builder()
                .url("$base/api/screens/register")
                .post(body.toRequestBody("application/json".toMediaType()))
                .build()
            httpClient.newCall(req).execute().use { r ->
                // Persist the server-issued device secret so subsequent
                // self-edit POSTs (playlist/audio/poll-mode/etc.) can carry
                // the X-Device-Secret header. Stable across re-registrations,
                // so it's fine to re-read (and re-save) on every handshake.
                val secret = runCatching {
                    val raw = r.body?.string().orEmpty()
                    liveJson.decodeFromString(RegisterLiveResponse.serializer(), raw).deviceSecret
                }.getOrNull()
                if (!secret.isNullOrBlank()) {
                    store.setDeviceSecret(secret)
                }
            }
            LogBuffer.i(TAG, "Registered against live server")
        }.onFailure { LogBuffer.w(TAG, "Register failed: ${it.message}") }
    }

    // ── Phone setup ────────────────────────────────────────────────
    // The first-run setup screen shows a QR. Someone signed in to the CMS
    // scans it, picks the store and screen code on their phone, and we pick
    // that up here. The server holds the code in memory; see /api/setup/poll.

    @Serializable
    data class PhoneSetupLocation(
        val region: String? = null,
        val city: String? = null,
        val storeId: String? = null,
        val concept: String? = null,
        val floor: String? = null,
        val table: String? = null,
        val screenCode: String? = null,
    )

    /** POST /api/setup/poll's answer: "waiting" with a code and URL for the
     *  QR, or "done" with the location entered on the phone. */
    @Serializable
    data class PhoneSetupPoll(
        val status: String = "",
        val code: String? = null,
        val url: String? = null,
        val expiresIn: Int? = null,
        val location: PhoneSetupLocation? = null,
    )

    @Serializable
    private data class PhoneSetupError(val error: String? = null)

    /** Last time a failed setup poll made us re-register. Registering saves
     *  the screens file on the server, so it must never run on every poll. */
    @Volatile private var lastSetupReRegisterMs = 0L

    /**
     * One round of phone setup. Pass the code already on screen and a
     * [waitSec] (up to 20) and the server holds the request until someone
     * finishes the setup on their phone or the wait runs out: on slow store
     * Wi-Fi that's a couple of tiny requests a minute, and the setup lands the
     * moment it's saved. Without a code (first call, or after a failure) it
     * answers at once so the QR shows quickly.
     * Returns null when there's no server, it can't be reached, or it doesn't
     * offer phone setup; the setup screen then just shows the on-tablet form.
     * The poll itself writes nothing on the server.
     */
    suspend fun pollPhoneSetup(shownCode: String? = null, waitSec: Int = 0): PhoneSetupPoll? = kotlinx.coroutines.withContext(Dispatchers.IO) {
        if (DemoMode.isActive) return@withContext null
        val base = store.liveServerUrl.first()?.trimEnd('/')
        if (base.isNullOrBlank()) return@withContext null
        // Registration at startup issues the device secret this call needs.
        // If that failed (offline at boot), try again, at most once a minute.
        if (store.deviceSecret.first().isNullOrBlank()) {
            maybeReRegisterForSetup(base)
            if (store.deviceSecret.first().isNullOrBlank()) return@withContext null
        }
        val deviceId = store.ensureDeviceId()
        var reRegister = false
        val result = runCatching {
            val req = Request.Builder()
                .url("$base/api/setup/poll")
                .post(
                    ("""{"deviceId": ${q(deviceId)}, "code": ${qOrNull(shownCode)}, "waitSec": $waitSec}""")
                        .toRequestBody("application/json".toMediaType()),
                )
                .withDeviceSecret()
                .build()
            httpClient.newCall(req).execute().use { r ->
                val raw = r.body?.string().orEmpty()
                if (r.isSuccessful) {
                    liveJson.decodeFromString(PhoneSetupPoll.serializer(), raw)
                } else {
                    // Only these two mean "the server doesn't recognise us";
                    // anything else (an older server's 404 page, a 5xx) is not
                    // fixed by registering again.
                    val err = runCatching {
                        liveJson.decodeFromString(PhoneSetupError.serializer(), raw).error
                    }.getOrNull()
                    reRegister = err == "not_registered" || err == "bad_device_secret"
                    null
                }
            }
        }.getOrNull()
        if (reRegister) maybeReRegisterForSetup(base)
        result
    }

    private suspend fun maybeReRegisterForSetup(base: String) {
        val now = SystemClock.elapsedRealtime()
        if (lastSetupReRegisterMs != 0L && now - lastSetupReRegisterMs < 60_000) return
        lastSetupReRegisterMs = now
        registerLive(base)
    }

    /**
     * Save a location entered on a phone and get playing. Runs on the
     * repository's own scope: saving the location ends the setup screen, which
     * cancels anything running in its composition.
     */
    fun completePhoneSetup(code: String, loc: PhoneSetupLocation) {
        liveScope.launch {
            LogBuffer.i(
                TAG,
                "Phone setup: ${loc.region}/${loc.city}/${loc.storeId}" +
                    (loc.concept?.let { "/$it" } ?: "") +
                    (loc.floor?.let { "/$it" } ?: "") +
                    (loc.table?.let { "/$it" } ?: "") +
                    "/${loc.screenCode}",
            )
            store.applySetupLocation(
                region = loc.region, city = loc.city, storeId = loc.storeId,
                concept = loc.concept, floor = loc.floor, table = loc.table,
                screenCode = loc.screenCode,
            )
            // Tell the server we have it, so it drops the code. Best-effort:
            // unacknowledged, it expires by itself in 10 minutes.
            runCatching {
                val base = store.liveServerUrl.first()?.trimEnd('/') ?: return@runCatching
                val deviceId = store.ensureDeviceId()
                val req = Request.Builder()
                    .url("$base/api/setup/poll")
                    .post("""{"deviceId": ${q(deviceId)}, "ack": ${q(code)}}""".toRequestBody("application/json".toMediaType()))
                    .withDeviceSecret()
                    .build()
                httpClient.newCall(req).execute().close()
            }.onFailure { LogBuffer.w(TAG, "Phone setup ack failed: ${it.message}") }
            // Same follow-up as the on-tablet Register button, so the splash
            // for the new location turns up straight away rather than at the
            // next poll.
            runCatching {
                refreshSettings()
                refreshPlaylist()
            }.onFailure { LogBuffer.w(TAG, "Initial sync after phone setup failed (will retry)", it) }
        }
    }

    /**
     * Continuous polling loop. Started once from [com.smartech.screens.ScreensApp].
     * Sleep cadence reads from [pollMode] on every tick — values are
     * 10 s (FAST) / 60 s (NORMAL, default) / 600 s (SLOW). v0.2.26: the
     * library and downloads run on their own loops ([libraryLoop],
     * [syncLoop]), started from here.
     *
     * The heartbeat is NOT fired from this loop — see
     * [startHeartbeatLoop] for that, decoupled so a long download
     * doesn't make the CMS think the screen has gone offline.
     */
    fun startLiveSync() {
        cache.pinned = { pinnedNames() }
        liveScope.launch { syncLoop() }
        // v0.2.9: keep the cache's cap in sync with the operator's setting so
        // the download-time free-space + cap guard always uses the current
        // value, on every refresh path. Runs for the process lifetime.
        liveScope.launch {
            store.cacheCapBytes.collect { cache.maxCacheBytes = it }
        }
        liveScope.launch {
            // v0.2.13: hydrate the brand/video picker from the on-disk library
            // cache first, so a boot with no network shows the full saved
            // catalogue instead of the hardcoded fallback. No-op once a live
            // refresh lands (it only fills an empty in-memory library).
            kotlinx.coroutines.withContext(Dispatchers.IO) { remoteLibrary.loadCache() }
            liveScope.launch { libraryLoop() }
            // v0.1.41: pre-seed the live server URL BEFORE the polling
            // loop reads it. Without this, a fresh first boot raced the
            // pre-seed coroutine in ScreensApp.onCreate — the polling
            // loop ran first, saw null, set ConnectionStatus to
            // DISCONNECTED, and the UI sat on "Not configured" until the
            // next tick (5 min on the legacy Slow default). Pre-seeding
            // here makes the state flow flip straight to CONNECTING and
            // then ONLINE on the first network round-trip.
            if (store.liveServerUrl.first().isNullOrBlank()) {
                val default = com.smartech.screens.BuildConfig.API_BASE.removeSuffix("/api")
                runCatching { store.setLiveServerUrl(default) }
                    .onSuccess { LogBuffer.i(TAG, "Pre-seeded liveServerUrl=$default") }
                    .onFailure { LogBuffer.w(TAG, "Pre-seed failed: ${it.message}") }
            }
            _connection.value = ConnectionStatus.CONNECTING

            // Register once (best-effort, logs on failure).
            store.liveServerUrl.first()?.let { registerLive(it.trimEnd('/')) }
            // v0.1.38: pull custom stores once on startup so any
            // additions from the CMS land in the on-tablet picker
            // without needing an APK update. Fire-and-forget.
            store.liveServerUrl.first()?.let { refreshStoresFromServer(it.trimEnd('/')) }
            while (true) {
                val url = store.liveServerUrl.first()
                if (url.isNullOrBlank()) {
                    _connection.value = ConnectionStatus.DISCONNECTED
                } else if (_connection.value == ConnectionStatus.DISCONNECTED) {
                    // First poll after a URL was set — show connecting until the
                    // tick below confirms reachability.
                    _connection.value = ConnectionStatus.CONNECTING
                }
                runCatching { refreshPlaylist() }
                    .onFailure { LogBuffer.w(TAG, "Live tick failed: ${it.message}") }
                // v0.2.26: a long download can't hold up the "been trying for
                // half an hour" rule.
                runCatching { serviceTarget() }
                    .onFailure { LogBuffer.w(TAG, "Playlist check failed: ${it.message}") }
                delay(_pollMode.value.intervalMs)
            }
        }
    }

    /**
     * v0.2.26: the brand/video library, refreshed every [libraryMin] minutes.
     * Also pulled on every startup (v0.1.66: covers a normal relaunch AND the
     * relaunch after an APK update, so the list is current straight away):
     * after a random wait when there's a saved copy to show meanwhile, so a
     * store's screens don't all ask at once.
     */
    private suspend fun libraryLoop() {
        // The first answer from the server says how long the wait may be.
        withTimeoutOrNull(LIBRARY_FIRST_WAIT_MS) { firstServerState.await() }
        if (remoteLibrary.loadedFromDisk) {
            delay((Random.nextDouble() * minOf(jitterSec, LIBRARY_MAX_JITTER_SEC) * 1000.0).toLong())
        }
        while (true) {
            val started = SystemClock.elapsedRealtime()
            val ok = runCatching { remoteLibrary.refresh(store.liveServerUrl.first()) }
                .onFailure { LogBuffer.w(TAG, "Library refresh failed: ${it.message}") }
                .getOrDefault(false)
            // Short steps, so a changed interval counts straight away. After a
            // failure don't sit out a long one.
            while (true) {
                val everyMin = if (ok) libraryMin else minOf(libraryMin, LIBRARY_DEFAULT_MIN)
                if (SystemClock.elapsedRealtime() - started >= everyMin * 60_000L) break
                delay(LIBRARY_STEP_MS)
            }
        }
    }

    /**
     * Heartbeat loop — decoupled from [startLiveSync] so a slow poll
     * doesn't block the heartbeat and flip the screen to "offline" in the
     * CMS. Fires every [heartbeatSec] regardless of poll mode.
     */
    fun startHeartbeatLoop() {
        liveScope.launch {
            // Same warmup as the playlist loop — give first-launch
            // registration a moment to land.
            delay(2_000L)
            while (true) {
                val base = store.liveServerUrl.first()?.trimEnd('/')
                if (!base.isNullOrBlank()) {
                    runCatching { sendHeartbeat(base, reportedRevision) }
                        .onFailure { LogBuffer.w(TAG, "Heartbeat tick failed: ${it.message}") }
                    // v0.1.25: piggyback the log-shipper on the
                    // heartbeat cadence. Sends warnings + errors
                    // accumulated since the last shipped sequence
                    // number; no-op if there's nothing new. Failure
                    // path is silent — see the body for why.
                    val deviceId = runCatching { store.ensureDeviceId() }.getOrNull()
                    if (deviceId != null) {
                        runCatching { shipRecentWarningsIfPending(deviceId) }
                    }
                }
                runCatching { traffic.saveIfDue() }
                delay(heartbeatSec * 1000L)
            }
        }
    }

    private val liveScope = CoroutineScope(SupervisorJob() + Dispatchers.IO)

    // ── v0.2.26: sync queue ──────────────────────────────────────────────
    //
    // Deciding what to play and fetching it are separate. A poll hands over the
    // playlist the server wants ([setTarget]); [syncLoop] downloads whatever is
    // missing, one file at a time (playlist, then splash, then upcoming-event
    // content), and [serviceTarget] puts the playlist up when its files are
    // here. Until then whatever is on screen keeps playing.

    /** A playlist the server wants on this screen. Guarded by [VideoCache.lock]
     *  apart from the fields set at construction. */
    private class SyncTarget(
        val playlist: PlaylistResponse,
        val revision: Int,
        /** File keys of its items, see [VideoCache.key]. */
        val keys: Set<String>,
    ) {
        /** Some or all of it is on screen. */
        var published = false
        /** Ids that were on disk when it was last put up. */
        var shown: Set<String> = emptySet()
        var appliedAtMs = 0L
        /** Time spent allowed to download with something still missing. */
        var triedMs = 0L
        var tickAtMs = 0L
        var trying = false
    }

    @Volatile private var syncTarget: SyncTarget? = null
    /** Revision of the last target, including one that isn't on screen yet. */
    private var lastTargetRevision = -1
    /** Polls can overlap; a late answer must not undo a newer one. */
    private val pollSeq = AtomicLong(0)
    private var appliedPoll = 0L

    private class Retry(val failures: Int, val notBeforeMs: Long)
    /** File key → when a failed download may be tried again. */
    private val retries = ConcurrentHashMap<String, Retry>()
    /** File key → how often the player has thrown the file away as bad. */
    private val purges = ConcurrentHashMap<String, Int>()

    private val syncKick = Channel<Unit>(Channel.CONFLATED)
    private fun kickSync() {
        syncKick.trySend(Unit)
    }

    /** True once /api/state has answered in this run. Nothing is downloaded
     *  before that: the answer says whether this box should wait. */
    @Volatile private var haveServerState = false
    private val firstServerState = CompletableDeferred<Unit>()

    @Volatile private var jitterSec = 0
    @Volatile private var syncHold = false
    @Volatile private var heartbeatSec = HEARTBEAT_DEFAULT_SEC
    @Volatile private var libraryMin = LIBRARY_DEFAULT_MIN
    /** Until then a person has asked for the content now. 0 = nobody has. */
    @Volatile private var urgentUntilMs = 0L

    /** When the current spread-out wait began, and what share of the longest
     *  wait this box drew. */
    @Volatile private var jitterFromMs = 0L
    @Volatile private var jitterShare = 0.0

    private fun applySyncConfig(sync: LiveSync?) {
        jitterSec = (sync?.jitterSec ?: 0).coerceIn(0, JITTER_MAX_SEC)
        heartbeatSec = (sync?.heartbeatSec ?: HEARTBEAT_DEFAULT_SEC).coerceIn(HEARTBEAT_DEFAULT_SEC, HEARTBEAT_MAX_SEC)
        libraryMin = (sync?.libraryMin ?: LIBRARY_DEFAULT_MIN).coerceIn(1, LIBRARY_MAX_MIN)
        val hold = sync?.hold == true
        if (hold != syncHold) {
            syncHold = hold
            LogBuffer.i(TAG, if (hold) "Downloads on hold" else "Downloads may start")
            if (!hold) startJitter()
            kickSync()
        }
    }

    /** Draw a new random wait before the next download. One already running is
     *  kept, so frequent pushes can't put downloads off for ever. */
    private fun startJitter() {
        if (jitterLeftMs(SystemClock.elapsedRealtime()) > 0L) return
        jitterShare = Random.nextDouble()
        jitterFromMs = SystemClock.elapsedRealtime()
    }

    private fun jitterLeftMs(now: Long): Long {
        val longest = if (somethingOnScreen()) jitterSec else minOf(jitterSec, JITTER_EMPTY_SEC)
        if (longest <= 0) return 0L
        return (jitterFromMs + (longest * 1000.0 * jitterShare).toLong() - now).coerceAtLeast(0L)
    }

    /** Playlist content is up, from files that still exist. */
    private fun playlistOnScreen(): Boolean =
        (_state.value as? State.Playing)?.items?.any { it.file.length() > 0L } == true

    private fun somethingOnScreen(): Boolean = playlistOnScreen() || _webHealth.value.showing

    private fun held(): Boolean = syncHold && somethingOnScreen()

    private fun downloadsAllowed(now: Long): Boolean =
        haveServerState && (now < urgentUntilMs || (!held() && jitterLeftMs(now) == 0L))

    /** Server time, as best we know it. */
    private fun serverNowMs(): Long = System.currentTimeMillis() + _serverOffsetMs.value

    private fun filesOnScreen(): Set<java.io.File> =
        (_state.value as? State.Playing)?.items.orEmpty().map { it.file }.toSet()

    /** Files the cache must keep: on screen, current playlist, the one being
     *  synced, the staff overlay's, and upcoming events. */
    private fun pinnedNames(): Set<String> {
        val names = HashSet<String>()
        filesOnScreen().forEach { names += it.name }
        val lists = listOf(
            lastPlaylist?.items.orEmpty(),
            syncTarget?.playlist?.items.orEmpty(),
            _intendedPlaylist.value,
            preloadWanted.map { it.first },
        )
        for (list in lists) for (v in list) names += cache.file(v).name
        return names
    }

    /** Ids of the items whose current version is on disk, plus the ids of any
     *  older files still saved under their id. Reported in the heartbeat. */
    private fun cachedItemIds(): List<String> {
        // Newest first: the same id can be in both the playlist on screen and
        // the one being synced, as different versions.
        val known = (
            syncTarget?.playlist?.items.orEmpty() +
                preloadWanted.map { it.first } +
                _intendedPlaylist.value +
                lastPlaylist?.items.orEmpty()
            ).distinctBy { it.id }
        val knownIds = known.map { it.id }.toSet()
        return known.filter { cache.has(it) }.map { it.id } +
            cache.legacyIds().filter { it !in knownIds }
    }

    /** A version we've been told for [id] before, for when the server has none. */
    private fun knownVersion(id: String): VideoItem? {
        val lists = listOf(
            syncTarget?.playlist?.items.orEmpty(),
            lastPlaylist?.items.orEmpty(),
            preloadWanted.map { it.first },
        )
        return lists.firstNotNullOfOrNull { list -> list.firstOrNull { it.id == id && !it.hash.isNullOrBlank() } }
    }

    /** True when the server names a different version of an item we already
     *  have on the list: a video was replaced without a new playlist revision,
     *  or this is the first time it has told us. */
    private fun versionsChanged(items: List<LiveItem>): Boolean {
        val known = (syncTarget?.playlist ?: lastPlaylist)?.items?.associateBy { it.id } ?: return false
        return items.any { li ->
            val mine = known[li.id]
            mine != null && !li.hash.isNullOrBlank() && li.hash != mine.hash
        }
    }

    /** The server wants [playlist]. Put it up now if its files are here, else
     *  queue them. */
    private fun setTarget(playlist: PlaylistResponse, revision: Int, pollNo: Long) {
        synchronized(cache.lock) {
            if (pollNo < appliedPoll) return
            appliedPoll = pollNo
            // Surface to the staff overlay immediately so the new playlist is
            // visible before the bytes finish downloading.
            _intendedPlaylist.value = playlist.items
            val old = syncTarget
            // A replaced video gets a fresh chance on this screen.
            val before = (old?.playlist ?: lastPlaylist)?.items.orEmpty().associateBy { it.id }
            val replaced = playlist.items.filter { v ->
                val was = before[v.id]?.hash
                was != null && v.hash != null && was != v.hash
            }.map { it.id }.toSet()
            if (replaced.isNotEmpty()) _playbackFailures.update { m -> m.filterKeys { it !in replaced } }

            cache.adopt(playlist.items, filesOnScreen())
            val next = SyncTarget(playlist, revision, playlist.items.map { cache.key(it) }.toSet())
            val onDisk = playlist.items.filter { cache.has(it) }
            val newRevision = revision != lastTargetRevision
            if (newRevision) {
                lastTargetRevision = revision
                // "Refresh" covers the playlist it was pressed for, not later ones.
                if (forceSeq.get() == appliedForce.get()) urgentUntilMs = 0L
                retries.clear()
                purges.clear()
                traffic.addFromDisk(onDisk.size)
            }
            val sameFiles = old != null && old.keys == next.keys
            if (old != null && sameFiles) {
                next.published = old.published
                next.shown = old.shown
                next.triedMs = old.triedMs
                next.tickAtMs = old.tickAtMs
                next.trying = old.trying
            }
            syncTarget = next
            if (onDisk.size < playlist.items.size && (newRevision || !sameFiles)) startJitter()
            // Same files, new details (a price, a product card): what's on
            // screen can take them now, even if an item is still missing.
            // A group start waiting for this revision is left to serviceTarget.
            if (next.published && onDisk.isNotEmpty() && pendingStart?.revision != revision) {
                applyTarget(next, onDisk.map { it.id }.toSet())
            }
        }
        serviceTarget()
    }

    /**
     * Put the wanted playlist on screen if it's time:
     *  - everything is on disk: now;
     *  - nothing is playing: whatever is here, and more as it arrives;
     *  - otherwise what's on keeps playing, until half an hour of trying has
     *    gone by and the rest would be better than waiting.
     */
    private fun serviceTarget() {
        synchronized(cache.lock) {
            val t = syncTarget ?: return
            val now = SystemClock.elapsedRealtime()
            val ready = t.playlist.items.filter { cache.has(it) }.map { it.id }.toSet()
            val complete = t.playlist.items.all { it.id in ready }
            if (t.trying) t.triedMs += (now - t.tickAtMs).coerceAtLeast(0L)
            t.tickAtMs = now
            t.trying = !complete && downloadsAllowed(now)

            if (ready.isEmpty()) return
            val playing = playlistOnScreen()
            // v0.2.25: a group start that came with this playlist and hasn't
            // gone out yet.
            val startPending = pendingStart?.revision == t.revision
            if (!startPending && t.published && playing && ready == t.shown) return
            val due = when {
                complete -> true
                !playing -> true
                t.published -> startPending ||
                    ((ready - t.shown).isNotEmpty() && now - t.appliedAtMs >= PARTIAL_REPUBLISH_MS)
                else -> t.triedMs >= PARTIAL_AFTER_MS
            }
            // Not before just ahead of that start: what's on keeps playing
            // until then. syncLoop wakes up for it.
            if (due && startWaitMs(t) == 0L) applyTarget(t, ready)
        }
    }

    /** Call with [VideoCache.lock] held and at least one item on disk. */
    private fun applyTarget(t: SyncTarget, ready: Set<String>) {
        if (!t.published) {
            LogBuffer.i(TAG, "Playing revision ${t.revision} — ${ready.size} of ${t.playlist.items.size} items ready")
        }
        // v0.2.25: a group start that was waiting for this playlist goes out
        // with it.
        pendingStart?.takeIf { it.revision == t.revision }?.let { p ->
            _groupSync.value = p.anchor
            if (stagedAnchor == p.anchor) stagedAnchor = null
            pendingStart = null
        }
        lastPlaylist = t.playlist
        publish(t.playlist)
        t.published = true
        t.shown = ready
        t.appliedAtMs = SystemClock.elapsedRealtime()
        if (t.revision >= 0) {
            lastLiveRevision = t.revision
            reportedRevision = t.revision
        }
        val files = filesOnScreen()
        val stampMs = if (clockSync.sampleCount > 0) serverNowMs() else 0L
        liveScope.launch {
            runCatching {
                if (stampMs > 0L) files.forEach { cache.touch(it, stampMs) }
                cache.trim()
            }.onFailure { LogBuffer.w(TAG, "Cache tidy failed: ${it.message}") }
        }
    }

    /** Clear cache (CMS command or push): delete every saved video and start
     *  again. The player goes to the splash rather than a queue of files that
     *  are gone; with nothing on screen the downloads start at once. */
    suspend fun clearCache() {
        cache.reconcile(keep = emptySet(), capBytes = 0L)
        synchronized(cache.lock) {
            syncTarget?.let { it.shown = emptySet() }
            retries.clear()
            republish()
        }
        forceNextApply()
        kickSync()
    }

    /** Runs for the life of the process; the only thing that downloads. */
    private suspend fun syncLoop() {
        while (true) {
            val waitMs = try {
                syncStep()
            } catch (c: CancellationException) {
                throw c
            } catch (t: Throwable) {
                LogBuffer.throttledW(TAG, "sync-step", "Sync step failed: ${t.javaClass.simpleName}: ${t.message}")
                SYNC_IDLE_MS
            }
            // v0.2.25: wake up in time for a group start that's waiting to go
            // out with the playlist (see serviceTarget).
            val startIn = syncTarget?.let { startWaitMs(it) } ?: 0L
            val sleepMs = if (startIn > 0L && waitMs > 0L) minOf(waitMs, startIn) else waitMs
            if (sleepMs > 0L) withTimeoutOrNull(sleepMs) { syncKick.receive() }
        }
    }

    /** Do one thing, or say how long to wait (0 = look again now). */
    private suspend fun syncStep(): Long {
        serviceTarget()
        if (!haveServerState) return SYNC_IDLE_MS
        val now = SystemClock.elapsedRealtime()
        val urgent = now < urgentUntilMs
        val jitterLeft = jitterLeftMs(now)
        val waiting = held() || jitterLeft > 0L
        if (waiting && !urgent) {
            return if (held()) SYNC_IDLE_MS else jitterLeft.coerceAtMost(SYNC_IDLE_MS)
        }
        // The wait is over until the next one is drawn: it's measured longer
        // once something is playing, and mustn't come back half way through.
        if (!waiting) jitterShare = 0.0
        val item = duePlaylistItem(now)
        if (item != null) {
            downloadPlaylistItem(item)
            return 0L
        }
        val splash = splashWanted
        if (splash != null && _pollMode.value != PollMode.SLOW && isDue(SPLASH_RETRY_KEY, now)) {
            downloadSplash(splash)
            return 0L
        }
        if (urgent) {
            // Got what was asked for? Then the normal rules apply again.
            val missing = syncTarget?.playlist?.items?.any { !cache.has(it) } == true
            if (!missing && splashWanted == null) urgentUntilMs = 0L
            if (waiting) return nextRetryMs(now)
        }
        val preload = preloadWanted.firstOrNull { (v, _) -> !cache.has(v) && isDue(cache.key(v), now) }
        if (preload != null) {
            downloadPreload(preload.first, preload.second)
            return 0L
        }
        return nextRetryMs(now)
    }

    private fun isDue(key: String, now: Long): Boolean = now >= (retries[key]?.notBeforeMs ?: 0L)

    private fun duePlaylistItem(now: Long): VideoItem? =
        syncTarget?.playlist?.items?.firstOrNull { !cache.has(it) && isDue(cache.key(it), now) }

    /** A playlist video could be downloading right now; the splash and preload
     *  step aside for it. */
    private fun playlistWaiting(): Boolean {
        val now = SystemClock.elapsedRealtime()
        return downloadsAllowed(now) && duePlaylistItem(now) != null
    }

    private fun nextRetryMs(now: Long): Long {
        val next = retries.values.map { it.notBeforeMs }.filter { it > now }.minOrNull() ?: return SYNC_IDLE_MS
        return (next - now).coerceIn(1_000L, SYNC_IDLE_MS)
    }

    /** ±20%, so a store's screens don't all come back at the same moment. */
    private fun spread(ms: Long): Long = (ms * (0.8 + Random.nextDouble() * 0.4)).toLong()

    /** Remember a failed download and return how long until the next try. One
     *  that got some of the file starts the waits over: it's getting there. */
    private fun noteFailure(key: String, t: Throwable, madeProgress: Boolean): Long {
        traffic.addFailed()
        val failures = if (madeProgress) 1 else (retries[key]?.failures ?: 0) + 1
        val wait = spread(
            if (t is DownloadRefusedException) RETRY_MAX_MS
            else (RETRY_BASE_MS shl (failures - 1).coerceIn(0, 5)).coerceAtMost(RETRY_MAX_MS)
        )
        retries[key] = Retry(failures, SystemClock.elapsedRealtime() + wait)
        return wait
    }

    private suspend fun downloadPlaylistItem(v: VideoItem) {
        val key = cache.key(v)
        LogBuffer.i(TAG, "Downloading ${v.id}")
        val before = cache.partialBytes(v)
        val startNs = System.nanoTime()
        var lastReportNs = startNs
        var lastReportBytes = 0L
        var rollingBps = 0.0
        try {
            val file = cache.ensure(
                v,
                // Stops when a newer playlist has dropped it.
                stillWanted = { syncTarget?.keys?.contains(key) == true },
            ) { bytes, total ->
                val now = System.nanoTime()
                val elapsedSec = (now - lastReportNs) / 1e9
                // Smooth the speed reading — instantaneous values
                // bounce wildly with chunked reads. Update once a
                // second and exponentially smooth.
                if (elapsedSec >= 0.5) {
                    val instantBps = (bytes - lastReportBytes) / elapsedSec
                    rollingBps = if (rollingBps == 0.0) instantBps
                                 else rollingBps * 0.5 + instantBps * 0.5
                    lastReportNs = now
                    lastReportBytes = bytes
                }
                _downloads.update { map ->
                    map + (v.id to DownloadProgress(
                        videoId     = v.id,
                        bytes       = bytes,
                        totalBytes  = total,
                        bytesPerSec = rollingBps,
                    ))
                }
            }
            if (!cache.has(v)) throw IOException("File missing after download")
            retries.remove(key)
            traffic.addDownloaded()
            cache.touch(file, serverNowMs())
            // Cleared on success — drop any earlier failure flag.
            _downloadFailures.update { it - v.id }
            LogBuffer.i(TAG, "Cached ${v.id}")
        } catch (c: CancellationException) {
            throw c
        } catch (c: DownloadCancelledException) {
            LogBuffer.i(TAG, "Stopped downloading ${v.id}: no longer on the playlist")
            delay(CANCELLED_PAUSE_MS)
        } catch (t: Throwable) {
            val wait = noteFailure(key, t, madeProgress = cache.partialBytes(v) > before)
            LogBuffer.w(TAG, "Live download failed for ${v.id}: ${t.message}; retry in ${wait / 1000}s")
            _downloadFailures.update { it + (v.id to (t.message ?: "Download failed")) }
        } finally {
            // Drop progress entry once the file is on disk, or isn't coming.
            _downloads.update { it - v.id }
        }
    }

    // ── v0.2.18: upcoming-event preload ──────────────────────────────────

    /** The server's current preload list, with the sizes it gave. Pinned in
     *  the cache (except by an explicit Clear cache) so upcoming-event files
     *  aren't evicted before the event starts. Empty for almost every screen
     *  almost all the time. */
    @Volatile private var preloadWanted: List<Pair<VideoItem, Double?>> = emptyList()
    private var lastPreloadLogSig: String? = null

    /** Pin the preload list; [syncLoop] downloads anything not cached yet.
     *  Cheap when there's nothing to do. */
    private fun updatePreload(raw: List<LivePreloadItem>, base: String) {
        val wanted = raw.mapNotNull { p ->
            val id = p.id?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            val url = p.url?.takeIf { it.isNotBlank() } ?: return@mapNotNull null
            LiveItem(
                id = id, title = p.title ?: id, type = p.type, url = url, sizeMb = p.sizeMb,
                hash = p.hash, bytes = p.bytes,
            ).toVideoItem(base) to p.sizeMb
        }.distinctBy { it.first.id }
        preloadWanted = wanted
        if (wanted.isEmpty()) {
            lastPreloadLogSig = null
            return
        }
        val have = wanted.count { cache.has(it.first) }
        val sig = "$have/${wanted.size}"
        if (sig != lastPreloadLogSig) {
            lastPreloadLogSig = sig
            LogBuffer.i(TAG, "Preload: $sig cached for upcoming event")
        }
    }

    /** Lowest priority: stops when a playlist video needs the connection, and
     *  skips anything that wouldn't fit under the cache cap (so preload can
     *  never squeeze out what's playing now). */
    private suspend fun downloadPreload(v: VideoItem, sizeMb: Double?) {
        val key = cache.key(v)
        fun tryLater() {
            retries[key] = Retry(1, SystemClock.elapsedRealtime() + PRELOAD_RETRY_AFTER_MS)
        }
        try {
            val cap = store.cacheCapBytes.first()
            val needBytes = v.bytes ?: ((sizeMb ?: PRELOAD_UNKNOWN_SIZE_MB) * 1_000_000).toLong()
            cache.makeRoom(needBytes)
            if (cache.completedBytes() + needBytes > cap ||
                cache.usableSpace() - needBytes <= VideoCache.MIN_FREE_BYTES
            ) {
                LogBuffer.w(TAG, "Preload: skipping ${v.id} — no room under the cache cap without squeezing the current playlist")
                tryLater()
                return
            }
            LogBuffer.i(TAG, "Preload: downloading ${v.id}")
            val file = cache.ensure(
                v,
                stillWanted = { preloadWanted.any { cache.key(it.first) == key } && !playlistWaiting() },
            )
            if (!cache.has(v)) throw IOException("File missing after download")
            retries.remove(key)
            traffic.addDownloaded()
            cache.touch(file, serverNowMs())
            LogBuffer.i(TAG, "Preload: cached ${v.id}")
        } catch (c: CancellationException) {
            throw c
        } catch (c: DownloadCancelledException) {
            LogBuffer.i(TAG, "Preload: ${v.id} paused")
            delay(CANCELLED_PAUSE_MS)
        } catch (t: Throwable) {
            traffic.addFailed()
            tryLater()
            LogBuffer.w(TAG, "Preload: ${v.id} failed (${t.message}); retrying later")
        }
    }

    private fun LiveItem.toVideoItem(base: String): VideoItem {
        val absoluteUrl = if (url.startsWith("http://") || url.startsWith("https://")) url
        else if (url.startsWith("/")) base + url
        else "$base/$url"
        // v0.2.26: a server that has lost track of a file's version for a
        // moment must not make us download it again.
        val known = if (hash.isNullOrBlank()) knownVersion(id) else null
        return VideoItem(
            id = id, title = title, type = type, brand = brand, product = product,
            url = absoluteUrl, durationSec = durationSec,
            hash = hash?.takeIf { it.isNotBlank() } ?: known?.hash,
            bytes = bytes ?: known?.bytes,
            defaultUnmute = defaultUnmute,
            description = description,
            descriptionLong = descriptionLong,
            prices = prices,
            packshotUrl = packshotUrl,
            brandLogoUrl = brandLogoUrl,
        )
    }

    /** Cheap JSON-string quoter — avoids pulling kotlinx.serialization for trivial bodies. */
    private fun q(s: String) = "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"") + "\""

    /** [q] for an optional, free-text value: null → JSON null, and control
     *  characters (newlines in a WebView error description) flattened so the
     *  hand-built heartbeat JSON stays valid. */
    private fun qOrNull(s: String?) =
        if (s == null) "null" else q(s.replace(Regex("[\\u0000-\\u001f]"), " "))

    // ── Demo mode (Cloudflare sample clips) ──────────────────────────────

    /**
     * No-backend smoke test: fetch three small public sample videos, cache
     * them, publish. Lets you `adb install` the APK and immediately confirm
     * end-to-end playback (download → cache → ExoPlayer) works on the tablet.
     */
    private suspend fun refreshDemoPlaylist() {
        LogBuffer.i(TAG, "Demo playlist refresh — ${DemoMode.items.size} items")
        val playlist = PlaylistResponse(
            screenId = "demo",
            revision = "demo-1",
            tier = "MID_720P",
            items = DemoMode.items,
        )
        lastPlaylist = playlist
        for (video in playlist.items) {
            runCatching {
                if (!cache.has(video)) {
                    LogBuffer.i(TAG, "Downloading ${video.id}")
                    cache.ensure(video)
                    LogBuffer.i(TAG, "Cached ${video.id}")
                }
            }.onFailure { LogBuffer.w(TAG, "Demo download failed for ${video.id}", it) }
        }
        cache.trim()
        publish(playlist)
    }

    companion object {
        private const val TAG = "PlayerRepository"

        /** v0.2.18 preload tuning: how long before a failed preload is
         *  retried, and the size assumed when the server didn't send one. */
        private const val PRELOAD_RETRY_AFTER_MS = 10 * 60_000L
        private const val PRELOAD_UNKNOWN_SIZE_MB = 150.0

        /** Heartbeat fires on its own coroutine independent of the
         *  playlist-refresh loop, so the CMS can see the screen as online
         *  even mid-download. 10 s is well under the server's 15 s "online"
         *  window. v0.2.26: the server can ask for less often. */
        private const val HEARTBEAT_DEFAULT_SEC = 10
        private const val HEARTBEAT_MAX_SEC = 300
        /** A coordinated start is applied this long before it happens. */
        private const val START_WINDOW_MS = 1_500L

        // ── v0.2.26: sync queue ──
        /** A failed download waits this long, doubling to the maximum, for as
         *  long as it's wanted. */
        private const val RETRY_BASE_MS = 30_000L
        private const val RETRY_MAX_MS = 10 * 60_000L
        /** Wait before fetching a file the player has had to throw away more
         *  than twice. */
        private const val PURGE_LONG_MS = 60 * 60_000L
        private const val SPLASH_RETRY_KEY = "splash:"

        /** Trying for this long with some items still missing → play the rest. */
        private const val PARTIAL_AFTER_MS = 30 * 60_000L
        /** Adding items one by one restarts the loop each time, so not more
         *  often than this. */
        private const val PARTIAL_REPUBLISH_MS = 30_000L

        private const val JITTER_MAX_SEC = 6 * 60 * 60
        /** Longest spread-out wait while nothing is playing. */
        private const val JITTER_EMPTY_SEC = 120
        /** How long a "Refresh" goes on skipping the waits. */
        private const val URGENT_MS = 6 * 60 * 60_000L
        private const val SYNC_IDLE_MS = 60_000L
        private const val CANCELLED_PAUSE_MS = 500L

        private const val LIBRARY_DEFAULT_MIN = 5
        private const val LIBRARY_MAX_MIN = 24 * 60
        private const val LIBRARY_MAX_JITTER_SEC = 300
        private const val LIBRARY_FIRST_WAIT_MS = 5 * 60_000L
        private const val LIBRARY_STEP_MS = 15_000L
        private const val LIBRARY_STALE_MS = 5 * 60_000L

        /** v0.2.16: web page mode ships on the modern build only. */
        val WEB_MODE_SUPPORTED = com.smartech.screens.BuildConfig.FLAVOR != "legacy"
    }
}

/**
 * Demo mode is active whenever [com.smartech.screens.BuildConfig.API_BASE] is
 * still pointing at the placeholder host. Override it at build time:
 *   ./gradlew assembleDebug -PapiBase=https://api.smartech.group/api
 */
object DemoMode {
    val isActive: Boolean get() = com.smartech.screens.BuildConfig.API_BASE.contains("example.com")

    val items: List<VideoItem> = listOf(
        VideoItem(
            id = "demo-arc",
            title = "Arc Ultra — hero reveal",
            brand = "SONOS",
            product = "Arc",
            durationSec = 15,
            url = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerEscapes.mp4",
        ),
        VideoItem(
            id = "demo-era",
            title = "Era 300 — spatial demo",
            brand = "SONOS",
            product = "Era 300",
            durationSec = 15,
            url = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
        ),
        VideoItem(
            id = "demo-move",
            title = "Move 2 — outdoor lifestyle",
            brand = "SONOS",
            product = "Move",
            durationSec = 15,
            url = "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerFun.mp4",
        ),
    )
}
