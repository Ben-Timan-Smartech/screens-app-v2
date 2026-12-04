package com.smartech.screens.staff

import androidx.compose.animation.core.RepeatMode
import androidx.compose.animation.core.animateFloat
import androidx.compose.animation.core.infiniteRepeatable
import androidx.compose.animation.core.rememberInfiniteTransition
import androidx.compose.animation.core.tween
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.setValue
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.focus.onFocusChanged
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.smartech.screens.BuildConfig
import com.smartech.screens.data.LocationTaxonomy
import com.smartech.screens.data.PlayerRepository
import com.smartech.screens.update.Updater
import com.smartech.screens.util.LogBuffer
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch

private val Ink      = Color(0xFF141414)
private val Bone     = Color(0xFFF7F6F2)
private val BoneSoft = Color(0xFFEFEDE6)
private val BoneLine = Color(0xFFE2DED3)
private val Muted    = Color(0xFF6E6B62)

/**
 * First-run setup. Required before the player will register or play anything.
 * Captures the structured location, persists each field as it's chosen, and
 * triggers `ensureRegistered` once the required fields are all set.
 *
 * Shown by [com.smartech.screens.MainActivity] whenever
 * [com.smartech.screens.data.DeviceStore.isOnboarded] is false.
 */
@Composable
fun OnboardingScreen(
    repository: PlayerRepository,
    onDone: () -> Unit,
) {
    val store = repository.store
    val scope = rememberCoroutineScope()

    val region     by store.locRegion.collectAsState(initial = null)
    val city       by store.locCity.collectAsState(initial = null)
    val storeId    by store.locStoreId.collectAsState(initial = null)
    val concept    by store.locConcept.collectAsState(initial = null)
    val floor      by store.locFloor.collectAsState(initial = null)
    val table      by store.locTable.collectAsState(initial = null)
    val screenCode by store.locScreenCode.collectAsState(initial = null)
    val serverUrl  by store.liveServerUrl.collectAsState(initial = null)

    // v0.2.15: keep the store/office list fresh while setup is showing, so
    // an office added in the CMS appears without restarting the tablet.
    // Re-keyed on the server URL so editing it re-fetches straight away.
    LaunchedEffect(serverUrl) {
        while (true) {
            repository.refreshStores()
            // Every 2 minutes, not 30 s: setup can sit on slow Wi-Fi for a while.
            delay(120_000)
        }
    }

    // Phone setup: ask the server for a code to show as a QR, and keep asking
    // every few seconds. Once someone has filled the location in on their
    // phone the answer carries it; completePhoneSetup saves it, which ends
    // this screen. Null (no server, or one without phone setup) leaves just
    // the on-tablet form. Re-keyed on the server URL like the loop above.
    //
    // Built for slow store Wi-Fi: once a code is on screen each request is a
    // long-poll the server holds for up to 20 s, so the screen makes a couple
    // of tiny requests a minute and hears about the setup straight away. If
    // the server answers quickly anyway (an older server, or it's busy) we
    // wait before asking again, and failures back off to once a minute.
    var phoneSetup by remember { mutableStateOf<PlayerRepository.PhoneSetupPoll?>(null) }
    LaunchedEffect(serverUrl) {
        var failures = 0
        while (true) {
            val shown = phoneSetup?.code
            val started = android.os.SystemClock.elapsedRealtime()
            val r = repository.pollPhoneSetup(shownCode = shown, waitSec = if (shown != null) 20 else 0)
            val loc = r?.location
            val doneCode = r?.code
            if (r?.status == "done" && loc != null && doneCode != null) {
                repository.completePhoneSetup(doneCode, loc)
                break
            }
            val waiting = r?.takeIf { it.status == "waiting" && !it.code.isNullOrBlank() && !it.url.isNullOrBlank() }
            if (waiting == null) {
                failures++
                if (failures >= 3) phoneSetup = null      // hide a QR that may be stale
                delay(minOf(60_000L, 5_000L shl minOf(failures - 1, 4)))
                continue
            }
            failures = 0
            val codeChanged = waiting.code != shown
            phoneSetup = waiting
            val tookMs = android.os.SystemClock.elapsedRealtime() - started
            // A held poll comes back after ~20 s: ask again straight away. A
            // quick answer means the server didn't hold it, so don't hammer.
            if (!codeChanged && tookMs < 5_000) delay(15_000)
        }
    }

    // Fresh installs are often an older APK than the one published. Ask
    // which version is out (the same question the Update button asks, so
    // the automatic-update cap never hides it) and offer it here, before
    // the screen is set up. Re-keyed on the server URL; every 30 minutes
    // after that, since setup can sit for a while on slow Wi-Fi.
    val updater = repository.updater
    var latest by remember { mutableStateOf<Updater.LatestInfo?>(null) }
    var latestChecked by remember { mutableStateOf(false) }
    // The install address the server last gave (kept across restarts).
    var serverAddress by remember { mutableStateOf(updater?.lastDownloadAddress()) }
    LaunchedEffect(serverUrl, updater) {
        if (updater == null) return@LaunchedEffect
        // The check says which screen is asking; make sure it has its id.
        runCatching { store.ensureDeviceId() }
        while (true) {
            latest = runCatching { updater.peekLatest() }.getOrNull()
            latestChecked = true
            serverAddress = updater.lastDownloadAddress() ?: serverAddress
            // Not reached yet (no Wi-Fi, server down): try again in 2 minutes.
            delay(if (latest == null) 120_000L else 30 * 60_000L)
        }
    }
    val idleUpdater = remember { kotlinx.coroutines.flow.MutableStateFlow<Updater.State>(Updater.State.Idle) }
    val updaterState by (updater?.state ?: idleUpdater).collectAsState()
    val updateBusy = updaterState is Updater.State.Checking ||
        updaterState is Updater.State.Downloading || updaterState is Updater.State.Installing
    // The short address people type on a tablet for the install page: the
    // one the server last gave (e.g. s.smartechworld.com/d), else the
    // configured server's host + /d.
    val downloadAddress = serverAddress ?: ((serverUrl?.takeIf { it.isNotBlank() } ?: BuildConfig.API_BASE.removeSuffix("/api"))
        .substringAfter("://").substringBefore("/") + "/d")

    val ready =
        !region.isNullOrBlank() && !city.isNullOrBlank() &&
            !storeId.isNullOrBlank() &&
            // v0.2.20: concept is optional. A screen without one plays the
            // city's default splash, and it can be set later from the CMS.
            !screenCode.isNullOrBlank()

    val compact = compactPane()

    // v0.2.0: the worst instance of the 420dp-rail bug, because it's the first
    // thing a fresh install shows. On a phone held upright the rail took the
    // whole width and the form beside it was laid out at zero — a new device
    // could not be onboarded at all, only stared at.
    TwoPaneScaffold(
        railColor = Ink,
        paneColor = Bone,
        rail = {
            Column(Modifier.fillMaxSize()) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Box(
                        Modifier
                            .height(44.dp)
                            .width(44.dp)
                            .clip(RoundedCornerShape(10.dp))
                            .background(Bone),
                        contentAlignment = Alignment.Center,
                    ) { Text("S", color = Ink, fontSize = 18.sp, fontWeight = FontWeight.Medium) }
                    Spacer(Modifier.width(12.dp))
                    Column {
                        Text("Screens", color = Bone, fontSize = 16.sp, fontWeight = FontWeight.Medium)
                        Text("Smartech Group", color = Color(0x8CFFFFFF), fontSize = 13.sp)
                    }
                }
                Spacer(Modifier.height(if (compact) 20.dp else 48.dp))
                Text(
                    "First-time setup".uppercase(),
                    color = Color(0x73FFFFFF), fontSize = 11.sp, letterSpacing = 1.6.sp,
                )
                Spacer(Modifier.height(14.dp))
                Text(
                    "Tell us where this screen lives",
                    color = Bone,
                    fontSize = if (compact) 20.sp else 30.sp,
                    fontWeight = FontWeight.Medium,
                )
                Spacer(Modifier.height(14.dp))
                Text(
                    "We need the location to register this tablet on the system. " +
                        "An admin can change any of these later from device admin.",
                    color = Color(0x99FFFFFF), fontSize = if (compact) 12.sp else 14.sp,
                )
                Spacer(Modifier.weight(1f))
                Spacer(Modifier.height(if (compact) 14.dp else 0.dp))
                Text("Server", color = Color(0x66FFFFFF), fontSize = 11.sp, letterSpacing = 1.4.sp)
                Spacer(Modifier.height(6.dp))
                ServerStatusLine(repository, fallbackUrl = BuildConfig.API_BASE)
            }
        },
        pane = {
        // Right pane — scrollable form.
        LazyColumn(
            modifier = Modifier
                .fillMaxSize()
                .padding(
                    // This screen's tablet inset is 56/56 — kept exactly, so
                    // nothing moves on the fleet; only the compact case is new.
                    if (compact) PaddingValues(horizontal = 16.dp, vertical = 14.dp)
                    else PaddingValues(horizontal = 56.dp, vertical = 56.dp)
                ),
            verticalArrangement = Arrangement.spacedBy(24.dp),
        ) {
            item {
                AppUpdateCard(
                    latest = latest,
                    checked = latestChecked,
                    busy = updateBusy,
                    downloadAddress = downloadAddress,
                    compact = compact,
                    onDownload = {
                        if (updater != null && !updateBusy) {
                            LogBuffer.i("Onboarding", "Update started from the setup screen (to v${latest?.versionName})")
                            scope.launch { updater.checkAndUpdate(surfaceFailures = true) }
                        }
                    },
                )
            }

            item {
                PhoneSetupCard(setup = phoneSetup, compact = compact)
            }

            item {
                Text(
                    "Or set it up on this screen".uppercase(),
                    color = Muted, fontSize = 11.sp, letterSpacing = 1.6.sp,
                )
            }

            item {
                Text("Connect to the demo server", color = Ink, fontSize = 22.sp, fontWeight = FontWeight.Medium)
                Spacer(Modifier.height(6.dp))
                Text(
                    "Optional. Enter the LAN URL of the laptop running the CMS (printed by serve.py on startup). Leave blank to keep the offline demo loop.",
                    color = Muted, fontSize = 14.sp,
                )
            }

            item {
                Column(
                    Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(12.dp))
                        .background(Color.White)
                        .border(1.dp, BoneLine, RoundedCornerShape(12.dp)),
                ) {
                    LpEditableRow(
                        label = "Server URL",
                        // Prefill from BuildConfig (which the build pins to the
                        // hosted demo deploy by default) so a fresh-install
                        // tablet talks to the cloud without the user having
                        // to type anything. The /api suffix from API_BASE is
                        // stripped because this field is the bare URL — the
                        // player appends /api/... to paths itself.
                        value = serverUrl ?: BuildConfig.API_BASE.removeSuffix("/api"),
                        placeholder = "https://screens.smartechworld.com",
                        onSave = { v ->
                            scope.launch { store.setLiveServerUrl(v.takeIf { it.isNotBlank() }) }
                        },
                    )
                }
            }

            item {
                Spacer(Modifier.height(8.dp))
                Text("Where is this screen?", color = Ink, fontSize = 22.sp, fontWeight = FontWeight.Medium)
                Spacer(Modifier.height(6.dp))
                Text(
                    "Pick the store or office, then give this screen a name. " +
                        "Concept and floor are optional.",
                    color = Muted, fontSize = 14.sp,
                )
            }

            item {
                Column(
                    Modifier
                        .fillMaxWidth()
                        .clip(RoundedCornerShape(12.dp))
                        .background(Color.White)
                        .border(1.dp, BoneLine, RoundedCornerShape(12.dp)),
                ) {
                    LocationPicker(
                        region = region, city = city, storeId = storeId,
                        concept = concept, floor = floor, table = table, screenCode = screenCode,
                        // Region + city write happens inside setLocStoreCascade.
                        onRegion     = { /* read-only — set via onStore */ },
                        onCity       = { /* read-only — set via onStore */ },
                        onStore      = { v ->
                            val picked = LocationTaxonomy.storeById(v)
                            val cityCode = picked?.cityCode
                            val regionName = LocationTaxonomy.regionOfCity(cityCode)?.name
                            // Offices and single-concept cities carry no concept.
                            val clearConcept = cityCode != null &&
                                !LocationTaxonomy.conceptApplies(cityCode, v)
                            // Floor/Table only apply to the NYC store right now.
                            val clearFloorTable = !LocationTaxonomy.floorApplies(cityCode, v)
                            scope.launch {
                                store.setLocStoreCascade(v, cityCode, regionName, clearConcept, clearFloorTable)
                            }
                        },
                        onConcept    = { v -> scope.launch { store.setLocConcept(v) } },
                        onFloor      = { v -> scope.launch { store.setLocFloor(v) } },
                        onTable      = { v -> scope.launch { store.setLocTable(v) } },
                        onScreenCode = { v -> scope.launch { store.setLocScreenCode(v.takeIf { it.isNotBlank() }) } },
                        showRequiredMarkers = true,
                    )
                }
            }

            item {
                Row(
                    Modifier.fillMaxWidth(),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    val storeName = LocationTaxonomy.storeById(storeId)?.name
                    Text(
                        if (ready)
                            // v0.1.62: concept is optional for Test / Events
                            // stores and any single-concept retail city, so
                            // drop it from the breadcrumb when null rather
                            // than printing the literal "null".
                            "Ready: ${region}/${city}/${storeName ?: storeId}" +
                                (concept?.let { "/${it}" } ?: "") +
                                (floor?.let { "/${it}" } ?: "") +
                                (table?.let { "/${it}" } ?: "") +
                                "/${screenCode}"
                        else
                            "Pick all required fields above to continue",
                        color = if (ready) Color(0xFF2F6B3B) else Muted,
                        fontSize = 13.sp,
                        fontFamily = if (ready) FontFamily.Monospace else FontFamily.Default,
                        modifier = Modifier.weight(1f),
                    )

                    Box(
                        Modifier
                            .height(48.dp)
                            .clip(RoundedCornerShape(6.dp))
                            .background(if (ready) Ink else BoneSoft)
                            .clickable(enabled = ready) {
                                scope.launch {
                                    LogBuffer.i(
                                        "Onboarding",
                                        "Registering as ${region}/${city}/${storeId}" +
                                            (concept?.let { "/$it" } ?: "") +
                                            (floor?.let { "/$it" } ?: "") +
                                            (table?.let { "/$it" } ?: "") +
                                            "/${screenCode}",
                                    )
                                    runCatching {
                                        repository.ensureRegistered(BuildConfig.JOIN_CODE)
                                        repository.refreshSettings()
                                        repository.refreshPlaylist()
                                    }.onFailure {
                                        LogBuffer.w("Onboarding", "Initial sync failed (will retry)", it)
                                    }
                                    onDone()
                                }
                            }
                            .padding(horizontal = 24.dp),
                        contentAlignment = Alignment.Center,
                    ) {
                        Text(
                            "Register screen →",
                            color = if (ready) Bone else Color(0xFFB5B0A2),
                            fontSize = 15.sp,
                            fontWeight = FontWeight.Medium,
                        )
                    }
                }
            }

            item { Spacer(Modifier.height(40.dp)) }
        }
        },
    )
}

/**
 * App version on a fresh install, and a "Download latest update" button when
 * a newer player is published. The button runs the same download-and-install
 * as the Update button in device admin (the installer overlay shows progress
 * and Android's install prompt; the auto-confirm service taps it if it's on).
 * Reachable with a remote: the button takes focus and shows a ring when it
 * has it. When nothing newer is out it's one quiet line.
 */
@Composable
private fun AppUpdateCard(
    latest: Updater.LatestInfo?,
    checked: Boolean,
    busy: Boolean,
    downloadAddress: String,
    compact: Boolean,
    onDownload: () -> Unit,
) {
    val installed = BuildConfig.VERSION_NAME + if (BuildConfig.FLAVOR == "legacy") " (legacy)" else ""
    if (latest?.isNewer != true) {
        val status = when {
            latest != null -> "Up to date"
            checked -> "Couldn't check for updates. To install the latest app, open $downloadAddress in this screen's browser."
            else -> "Checking for updates…"
        }
        Text("App $installed · $status", color = Muted, fontSize = 13.sp)
        return
    }
    var focused by remember { mutableStateOf(false) }
    Column(
        Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(Color.White)
            .border(1.dp, BoneLine, RoundedCornerShape(12.dp))
            .padding(if (compact) 16.dp else 24.dp),
    ) {
        Text("Update available", color = Ink, fontSize = 22.sp, fontWeight = FontWeight.Medium)
        Spacer(Modifier.height(6.dp))
        Text(
            "This screen has app $installed. Version ${latest.versionName} is out. " +
                "Update first, then set the screen up.",
            color = Muted, fontSize = 14.sp,
        )
        Spacer(Modifier.height(16.dp))
        Box(
            Modifier
                .height(48.dp)
                .clip(RoundedCornerShape(6.dp))
                .background(if (busy) BoneSoft else Ink)
                .border(
                    width = if (focused) 3.dp else 0.dp,
                    color = if (focused) Color(0xFFE8A33D) else Color.Transparent,
                    shape = RoundedCornerShape(6.dp),
                )
                .onFocusChanged { focused = it.isFocused }
                .clickable(enabled = !busy, onClick = onDownload)
                .padding(horizontal = 24.dp),
            contentAlignment = Alignment.Center,
        ) {
            Text(
                if (busy) "Updating…" else "Download latest update",
                color = if (busy) Color(0xFFB5B0A2) else Bone,
                fontSize = 15.sp,
                fontWeight = FontWeight.Medium,
            )
        }
        Spacer(Modifier.height(10.dp))
        Text(
            "Or open $downloadAddress in this screen's browser.",
            color = Muted, fontSize = 13.sp,
        )
    }
}

/**
 * "Set up from your phone": the QR for the phone-setup page, plus the short
 * code and address for anyone who'd rather type it. Shown while the server
 * has handed us a code; before that (still connecting, or a server without
 * phone setup) it's a one-line note and the on-tablet form below does the job.
 */
@Composable
private fun PhoneSetupCard(setup: PlayerRepository.PhoneSetupPoll?, compact: Boolean) {
    val url = setup?.url
    val code = setup?.code
    Column(
        Modifier
            .fillMaxWidth()
            .clip(RoundedCornerShape(12.dp))
            .background(Color.White)
            .border(1.dp, BoneLine, RoundedCornerShape(12.dp))
            .padding(if (compact) 16.dp else 24.dp),
    ) {
        Text("Set up from your phone", color = Ink, fontSize = 22.sp, fontWeight = FontWeight.Medium)
        Spacer(Modifier.height(6.dp))
        if (url == null || code == null) {
            Text(
                "Connecting to the server. A QR code to scan with your phone appears here once it's reached.",
                color = Muted, fontSize = 14.sp,
            )
        } else {
            Spacer(Modifier.height(12.dp))
            PhoneSetupReady(url = url, code = code, compact = compact)
        }
    }
}

@Composable
private fun PhoneSetupReady(url: String, code: String, compact: Boolean) {
    if (compact) {
        QrCode(content = url, size = 168.dp)
        Spacer(Modifier.height(16.dp))
        PhoneSetupDetails(url = url, code = code, compact = true)
    } else {
        Row(verticalAlignment = Alignment.CenterVertically) {
            QrCode(content = url, size = 196.dp)
            Spacer(Modifier.width(28.dp))
            Box(Modifier.weight(1f)) { PhoneSetupDetails(url = url, code = code, compact = false) }
        }
    }
}

@Composable
private fun PhoneSetupDetails(url: String, code: String, compact: Boolean) {
    // "https://screens.smartechworld.com/setup/ABC234" -> "screens.smartechworld.com/setup"
    val typedAddress = url.substringAfter("://").substringBefore("/setup/") + "/setup"
    val pretty = if (code.length == 6) code.substring(0, 3) + " " + code.substring(3) else code
    Column {
        Text(
            "Scan this with your phone's camera and sign in to the CMS. " +
                "Then pick the store and give the screen a code. " +
                "This screen starts by itself a few seconds later.",
            color = Muted, fontSize = 14.sp,
        )
        Spacer(Modifier.height(16.dp))
        Text("No camera? Go to $typedAddress and enter", color = Muted, fontSize = 13.sp)
        Spacer(Modifier.height(4.dp))
        Text(
            pretty, color = Ink, fontSize = if (compact) 26.sp else 32.sp,
            fontFamily = FontFamily.Monospace, fontWeight = FontWeight.Medium,
            letterSpacing = 3.sp,
        )
        Spacer(Modifier.height(12.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            val pulse = rememberInfiniteTransition(label = "phoneSetupPulse")
            val alpha by pulse.animateFloat(
                initialValue = 0.35f, targetValue = 1f,
                animationSpec = infiniteRepeatable(tween(900), RepeatMode.Reverse),
                label = "phoneSetupPulseAlpha",
            )
            Box(
                Modifier.size(8.dp).clip(CircleShape)
                    .background(Color(0xFFB7791F).copy(alpha = alpha)),
            )
            Spacer(Modifier.width(8.dp))
            Text("Waiting for your phone", color = Muted, fontSize = 13.sp)
        }
    }
}

/**
 * Server URL display + connection status dot. Reads the live server URL from
 * DataStore (so the moment the user types it in, the rail updates) and the
 * connection status flow from the repository. The dot:
 *   • Green pulseless when reachable
 *   • Red pulseless when last fetch failed
 *   • Amber pulsing while connecting / waiting for the first response
 *   • Muted grey when no URL is configured
 *
 * Designed for use on dark rails (onboarding + device admin), so text colours
 * sit on Ink rather than Bone.
 */
@Composable
fun ServerStatusLine(
    repository: PlayerRepository,
    fallbackUrl: String,
) {
    val liveUrl by repository.store.liveServerUrl.collectAsState(initial = null)
    val status by repository.connection.collectAsState()
    val displayUrl = (liveUrl?.takeIf { it.isNotBlank() } ?: fallbackUrl)

    val baseColor = when (status) {
        PlayerRepository.ConnectionStatus.ONLINE -> Color(0xFF3D8C4B)         // ok-dot green
        PlayerRepository.ConnectionStatus.OFFLINE -> Color(0xFFA63824)         // err-dot red
        PlayerRepository.ConnectionStatus.CONNECTING -> Color(0xFFE8A33D)      // amber
        PlayerRepository.ConnectionStatus.DISCONNECTED -> Color(0x66FFFFFF)    // muted
    }
    val alpha = if (status == PlayerRepository.ConnectionStatus.CONNECTING) {
        val t = rememberInfiniteTransition(label = "connecting")
        t.animateFloat(
            initialValue = 0.25f, targetValue = 1f,
            animationSpec = infiniteRepeatable(
                animation = tween(800),
                repeatMode = RepeatMode.Reverse,
            ),
            label = "connectingPulse",
        ).value
    } else 1f
    val statusLabel = when (status) {
        PlayerRepository.ConnectionStatus.ONLINE -> "Online"
        PlayerRepository.ConnectionStatus.OFFLINE -> "Unreachable"
        PlayerRepository.ConnectionStatus.CONNECTING -> "Connecting…"
        PlayerRepository.ConnectionStatus.DISCONNECTED -> "Not configured"
    }

    androidx.compose.foundation.layout.Row(
        verticalAlignment = androidx.compose.ui.Alignment.CenterVertically,
    ) {
        Box(
            Modifier
                .size(8.dp)
                .clip(CircleShape)
                .background(baseColor.copy(alpha = alpha))
        )
        Spacer(Modifier.width(8.dp))
        Text(
            statusLabel,
            color = baseColor.copy(alpha = if (status == PlayerRepository.ConnectionStatus.CONNECTING) 1f else 1f),
            fontSize = 11.sp,
            fontWeight = FontWeight.Medium,
        )
    }
    Spacer(Modifier.height(4.dp))
    Text(
        displayUrl,
        color = Bone, fontSize = 12.sp, fontFamily = FontFamily.Monospace,
    )
}
