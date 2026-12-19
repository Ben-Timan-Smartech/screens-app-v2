# Screens on busy store Wi-Fi: plan

Written 16/12/2026 after a call with Ben. Read this before any work on how
screens use the network, so nothing agreed here gets lost.

## The problem

Some screens struggle on store Wi-Fi, and hotspotting didn't help much. The
players only do 2.4 GHz, and in the stores many screens sit close together (the
NYC store map has up to 28 display slots in one zone). 2.4 GHz has only three
channels that don't overlap, so a crowded cluster shares a small amount of air
with each other and with every neighbouring network.

Playback is not the problem. The player keeps every video on the screen, resumes
broken downloads and plays offline. The network matters for:

1. **Getting content on.** Each screen downloads every video itself, the moment
   it sees a change, during trading. A cluster of screens downloading the same
   new video at once is what fills the air.
2. **Check-ins.** Small, but constant: a heartbeat every 10 s and a playlist
   check every 60 s (Normal mode) from every screen.
3. **Setup.** Phone setup (the QR code) needs the screen online first.
4. **Locked-down host networks** that only allow our CMS address.

Ideas ruled out on 16/12, and why:

- **Bluetooth for content.** Far too slow for video. Still worth it for setup and
  control from an iPhone app (parked, see below).
- **Mesh nodes or a local server per store as the fix for crowding.** More nodes
  improve signal, but nodes in one room still share the same three 2.4 GHz
  channels. A local server saves the store's internet line, not the air: each
  screen still pulls the same bytes over Wi-Fi.

## Built (this PR)

Player changes reach screens with the next app release. Server and CMS changes
go live when merged.

- **Lighter heartbeats.** Screens heartbeat every 30 s instead of 10 s, except
  screens in a sync group (their coordinated starts arrive on the heartbeat
  reply) and screens in Fast mode (the CMS shows them offline after 30 s). The
  CMS offline window for Normal (150 s) and Slow (750 s) still covers several
  missed beats, so nothing shows offline that wouldn't today.
- **The cached-video list only when it changes.** Every heartbeat carried the
  full list of stored videos (hundreds of ids). It is now sent when it changes
  and in full every 5 minutes. The server keeps the last list when a beat leaves
  it out.
- **Connection on every heartbeat.** Wired or Wi-Fi, signal (dBm), band (from
  the frequency) and link speed. Shown as **Connection** on the screen's status
  panel in the CMS, amber when the signal is weak (below -75 dBm). Until now
  this only showed when someone ran the network test on the screen itself.

Draft release notes for the next version:

> - **Screens check in less often.** A screen not in a sync group now checks in
>   every 30 seconds instead of every 10, and stops resending its list of stored
>   videos when nothing has changed. Less traffic on busy store Wi-Fi; playlist
>   changes still arrive within 30 seconds. (App update.)
> - **See each screen's connection in the CMS.** The status panel shows whether a
>   screen is wired or on Wi-Fi, which band, how strong the signal is and the
>   link speed, so a weak spot shows up without visiting the screen. (App update
>   and server.)

## Corrections from the call

- The heartbeat reply **already** carries the playlist version, and a screen
  checks its playlist straight away when it changes (`onHeartbeatReply`,
  v0.2.25). The separate timed playlist check is now mostly a backstop.
- A Normal-mode screen shows offline after 150 s without a heartbeat, not 15 s.
  The 15 s figure was an old code comment.

## Next, after the 17/12 diagnostics session

Ben decides the order. Claude builds each as a PR. Each one waits for a week of
the new connection data where noted.

1. **Playlist check becomes a slow backstop** (every 10 to 15 minutes), with the
   heartbeat reply as the main trigger. Two things must move first:
   - CMS commands (restart, clear cache, screenshot) are only delivered on the
     playlist check today. The heartbeat reply needs a "commands waiting" flag so
     they still arrive within one heartbeat.
   - Sync groups measure their clock offset on the playlist check. Keep the
     current cadence for screens in a sync group, or move the clock samples to
     the heartbeat.
   Owner: Claude to build, Ben to approve. Next step: PR. Target: PR open by
   19/12/2026.
2. **Download content overnight by default**, staggered so a cluster doesn't
   download at once (screens in one sync group take turns), with a **Push now**
   option in the CMS for urgent changes. App updates already wait for 22:00 to
   06:00 local time (`Updater.kt`); content doesn't. Owner: Claude to build, Ben
   to approve. Next step: agree the default window and how Push now looks at the
   17/12 session. Target: PR open by 23/12/2026.
3. **USB Ethernet for the London screens with no Ethernet port.** (Replaces
   USB seeding, which Ben dropped on 17/12.) The A64 boxes already load drivers
   for Realtek RTL8152/8153 and ASIX adapters, and the player has no Wi-Fi-only
   code paths: it uses whatever network Android makes the default. Ben tried an
   adapter before and it didn't work reliably, so the problem is in the box or
   the adapter set-up, not the app. Owner: Claude to diagnose over adb with the
   adapter plugged in, Ben to supply the adapter and a cable. Next step: read the
   kernel log, `ip link` and `dumpsys ethernet` / `dumpsys connectivity` with the
   adapter in, then decide between a settings fix, a different adapter (powered
   hub if it's a power drop-out) or a small player change. Target: diagnosis by
   19/12/2026.
4. **Store layouts for London and Toronto.** The dashboard's AI connection only
   returns the NYC store map. Raised as **GSD-0057** (store selector for the
   Store Map). Until then, pull screen positions from the Screens CMS. Owner:
   dashboard team. Next step: follow GSD-0057.

Parked until the connection data says otherwise:

- **A box per store** (mini PC on Ethernet that caches content for local
  screens). Helps a store whose internet line is the bottleneck, not a crowded
  room.
- **iPhone app over Bluetooth** for setup (Wi-Fi details, location, server
  address) and control while a screen is offline, and later for loading content
  from the phone over its hotspot.

## 17/12/2026 09:00 session checklist

- Plug an old London screen into Ben's PC by USB. Read its full hardware and
  Wi-Fi details: bands supported (confirm 2.4 GHz only), Ethernet port, USB
  storage support, Android version.
- Pull the screen list with locations from the Screens CMS to map clusters per
  store.
- Agree the order of "Next" above.

## 17/12/2026 session: findings from an old London screen

Read over adb from Ben's PC by the Screens - Main session. Nothing was changed
on the device.

| | Result |
|---|---|
| Model | ADSA_OCT156V_T, Allwinner A64, 64-bit ARM |
| Android | 6.0.1 (SDK 23), so the `legacy` build |
| Player | 0.2.27-legacy (version code 227), the current release |
| Memory | about 1 GB, **90 MB free** |
| Storage | 3.3 GB free of 4.1 GB |
| Ethernet | no built-in port. Drivers for USB Ethernet adapters (Realtek RTL8152/8153, ASIX) are loaded. Untested |
| Wi-Fi chip | Realtek RTL8723BS, **2.4 GHz only** (confirmed) |
| Link | ORBI20, channel 9 (2452 MHz), signal -45 to -49 dBm (strong), 72 Mbps |
| Nearby networks | channel 1: 3, channel 6: 8, channel 9: 4 (ours included), channel 11: 4 |
| USB stick | none seen (only internal storage listed) |
| Video decoding | H.264 and HEVC in hardware up to 4096x2048. Fast enough for 1080p at 60 fps, but 4K only at about 15 fps. H.264 1080p measured at 56 fps |

What it means:

- **The signal is fine. The air is crowded.** At -45 dBm, coverage isn't the
  problem. Channel 9 overlaps channels 6 and 11, so this screen shares airtime
  with 15 other networks. Channel 1 has 3. 72 Mbps is the most this 1x1 chip
  can manage on a 20 MHz channel, so link speed won't get better. Only less
  contention will help.
- **The scan above is from the office, not a store.** So it shows the
  method, not the store answer. The fix will be the same kind (move the store
  AP to the least-crowded of channels 1, 6 and 11, fixed rather than auto, at
  20 MHz width), but needs each store's own scan first. Owner: Ben (in-store
  scan with a screen, or a phone Wi-Fi analyser app). Next step: one scan per
  store. Target: before the overnight-downloads PR (23/12/2026).
- **USB Ethernet adapters are a real option for the London screens.** The
  drivers are already on the box. Test with an RTL8153 adapter: check that
  `eth0` appears and that the CMS Connection line (PR #256) shows "Wired".
- **The 4K splash is confirmed as a problem on these boxes** (player review
  finding 1). The decoder only manages about 15 fps at 4K, and with 90 MB of
  RAM free, a 4K buffer is costly. Fixed in PR #257 (player quick wins), with
  review findings 2, 5, 8, 9 and 10.
- **Storage is not a risk.** The cache stops downloading when free space falls
  to 300 MB (`VideoCache.MIN_FREE_BYTES`), so the 8 GB cap never applies here.
- **Check the box's clock.** The player's "last updated 17/12 17:53" is later
  than the time of the session. Either the clock is wrong or the reading was.
  A wrong clock would move the overnight app-update window, and the overnight
  content downloads planned in step 2, into trading hours.
- **USB seeding dropped** (Ben, 17/12). USB Ethernet is step 3 instead.
- **Clock is right, time zone is Asia/Tokyo** (auto time zone can't work
  without a mobile network). App updates already use the store's city zone
  (v0.2.19); overnight content downloads (step 2) must do the same. A screen
  with no city in the CMS falls back to the box's zone.
