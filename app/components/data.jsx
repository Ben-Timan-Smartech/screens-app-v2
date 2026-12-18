/* eslint-disable */
// Mock data used across all screens. Keeps artboards consistent.

const MOCK_BRANDS = [
  { id: 'dvx', name: 'DVX', videos: 42, products: ['Aurora', 'Core', 'Lumen'] },
  { id: 'sonos', name: 'SONOS', videos: 128, products: ['Arc', 'Era 300', 'Move', 'Ray', 'Sub Mini'] },
  { id: 'motorola', name: 'Motorola', videos: 67, products: ['Razr 50', 'Edge 50', 'G Stylus'] },
  { id: 'foreo', name: 'Foreo', videos: 54, products: ['Luna 4', 'Bear', 'UFO 3'] },
  { id: 'bose', name: 'Bose', videos: 183, products: ['QC Ultra', 'SoundLink Max', 'Smart Soundbar'] },
  { id: 'ember', name: 'Ember', videos: 21, products: ['Travel Mug', 'Cup², Tumbler'] },
];

// Demo fleet \u2014 IDs MUST match LOCATION_TAXONOMY.stores below, because the
// tablet's onboarding writes those IDs to its location and the CMS resolves
// registered tablets back to their store via this same id. Counts are
// derived dynamically from the live registry, so the static numbers here
// are placeholders.
const MOCK_STORES = [
  { id: 'tmrw-times-square',   name: 'tm:rw Times Square',         city: 'New York', country: 'US',  region: 'NYC',     total: 0, online: 0, warn: 0, offline: 0 },
  { id: 'smartech-selfridges', name: 'Smartech \u00b7 Selfridges LDN', city: 'London',   country: 'UK',  region: 'UK/EU',   total: 0, online: 0, warn: 0, offline: 0 },
  { id: 'smartech-kadewe',     name: 'Smartech \u00b7 KaDeWe',          city: 'Berlin',   country: 'DE',  region: 'EU',      total: 0, online: 0, warn: 0, offline: 0 },
  { id: 'tmrw-rinascente',     name: 'tm:rw \u00b7 La Rinascente',      city: 'Rome',     country: 'IT',  region: 'EU',      total: 0, online: 0, warn: 0, offline: 0 },
  { id: 'tmrw-holt-yorkdale',  name: 'tm:rw \u00b7 Holt Renfrew Yorkdale', city: 'Toronto', country: 'CA', region: 'Canada', total: 0, online: 0, warn: 0, offline: 0 },
  // v0.1.62: ad-hoc stores. Mirrored from LOCATION_TAXONOMY.stores
  // (and from the tablet's LocationTaxonomy.builtIn) \u2014 every screen
  // registered with storeId='events' / 'test' needs a matching entry
  // here, or the Stores index won't list it and ScreenDetail falls
  // back to the wrong store header. Region 'Global' so they sort
  // beneath the four real-retail rows.
  { id: 'events',              name: 'Events',                     city: 'Global',   country: '\u2014', region: 'Global', total: 0, online: 0, warn: 0, offline: 0 },
  { id: 'test',                name: 'Test',                       city: 'Global',   country: '\u2014', region: 'Global', total: 0, online: 0, warn: 0, offline: 0 },
];

const MOCK_VIDEOS = [
  { id: 'v1', title: 'Arc Ultra — hero reveal', brand: 'SONOS', product: 'Arc', duration: '0:32', screens: 14 },
  { id: 'v2', title: 'Arc Ultra — room ambience', brand: 'SONOS', product: 'Arc', duration: '1:04', screens: 8 },
  { id: 'v3', title: 'Era 300 — spatial demo', brand: 'SONOS', product: 'Era 300', duration: '0:45', screens: 12 },
  { id: 'v4', title: 'Era 300 — Dolby Atmos explainer', brand: 'SONOS', product: 'Era 300', duration: '1:12', screens: 6 },
  { id: 'v5', title: 'Move 2 — outdoor lifestyle', brand: 'SONOS', product: 'Move', duration: '0:24', screens: 0 },
  { id: 'v6', title: 'Ray — dialogue demo', brand: 'SONOS', product: 'Ray', duration: '0:38', screens: 9 },
  { id: 'v7', title: 'Sub Mini — basslines', brand: 'SONOS', product: 'Sub Mini', duration: '0:28', screens: 11 },
  { id: 'v8', title: 'Arc — film suite', brand: 'SONOS', product: 'Arc', duration: '1:30', screens: 4 },
  { id: 'v9', title: 'Era 100 — small room', brand: 'SONOS', product: 'Era 300', duration: '0:22', screens: 7 },
  { id: 'v10', title: 'Sonos app — control center', brand: 'SONOS', duration: '0:52', screens: 18 },
  { id: 'v11', title: 'Beam Gen 2 — soundbar close-up', brand: 'SONOS', duration: '0:40', screens: 15 },
  { id: 'v12', title: 'Sonos Pro — installer loop', brand: 'SONOS', duration: '2:10', screens: 2 },
];

const MOCK_ACTIVITY = [
  { id: 'a1', kind: 'push', who: 'Alex Mendez', text: 'pushed Arc Ultra — hero reveal to 14 screens at Saks Fifth Avenue', time: '2 min ago', icon: 'upload' },
  { id: 'a2', kind: 'schedule', who: 'Jordan Park', text: 'activated schedule Holiday window, Selfridges London', time: '18 min ago', icon: 'schedule' },
  { id: 'a3', kind: 'offline', who: null, text: 'Screen Bose · Main floor went offline', time: '42 min ago', icon: 'offline', tone: 'err' },
  { id: 'a4', kind: 'upload', who: 'Mia Chen', text: 'uploaded 4 videos to Foreo / Luna 4', time: '1 hr ago', icon: 'upload' },
  { id: 'a5', kind: 'back', who: null, text: 'Screen Sonos · Era wall came back online', time: '1 hr ago', icon: 'check', tone: 'ok' },
  { id: 'a6', kind: 'sync', who: 'Alex Mendez', text: 'synced Motorola playlist to 6 screens across 3 stores', time: '3 hr ago', icon: 'sync' },
  { id: 'a7', kind: 'schedule', who: 'Jordan Park', text: 'created schedule Morning coffee window (9–12)', time: '5 hr ago', icon: 'schedule' },
  { id: 'a8', kind: 'upload', who: 'Mia Chen', text: 'uploaded 2 videos to Ember / Travel Mug', time: 'Yesterday', icon: 'upload' },
];

// Empty by design — every screen in the CMS now comes from live registered
// tablets via `/api/screens`. The list is built dynamically by `useFleet()`
// in ui.jsx. Leave this in place so any code still importing it doesn't
// blow up; it just means "no demo placeholders, only real tablets".
const MOCK_SCREENS_STORE = [];

// What kind of device each screen is. The server works it out from what the
// device reports (DEVICE_TYPES in serve.py, same ids) or takes what staff set
// on the screen's page; this is only how the CMS shows it. `noun` is what to
// call one device in a sentence, for types where that's plain.
const DEVICE_TYPES = [
  { id: 'tablet',         label: 'Tablet',         one: 'tablet',         many: 'tablets',         noun: 'tablet', icon: 'tablet',  hint: 'A touchscreen running our Android app.' },
  { id: 'android-box',    label: 'Android box',    one: 'Android box',    many: 'Android boxes',   noun: 'box',    icon: 'box',     hint: 'A small box, usually plugged into a TV.' },
  { id: 'samsung-tv',     label: 'Samsung TV',     one: 'Samsung TV',     many: 'Samsung TVs',     noun: 'TV',     icon: 'tv',      hint: 'A TV showing our website in its own browser.' },
  { id: 'windows-pc',     label: 'Windows PC',     one: 'Windows PC',     many: 'Windows PCs',     noun: 'PC',     icon: 'pc',      hint: 'A PC running our Windows app.' },
  { id: 'windows-laptop', label: 'Windows laptop', one: 'Windows laptop', many: 'Windows laptops', noun: 'laptop', icon: 'laptop',  hint: 'A laptop running our Windows app.' },
  { id: 'web',            label: 'Web browser',    one: 'web browser',    many: 'web browsers',    noun: 'screen', icon: 'globe',   hint: 'Our website, open in a browser.' },
  { id: 'android',        label: 'Android device', one: 'Android device', many: 'Android devices', noun: 'screen', icon: 'device',  hint: "We don't recognise this model. Pick what it is." },
];
const deviceTypeOf = (id) => DEVICE_TYPES.find((t) => t.id === id) || DEVICE_TYPES[DEVICE_TYPES.length - 1];

// [{ type, n }] for a list of screen rows, most common first.
const countDeviceTypes = (rows) => DEVICE_TYPES
  .map((type) => ({ type, n: rows.filter((r) => r.deviceType === type.id).length }))
  .filter((c) => c.n > 0)
  .sort((a, b) => b.n - a.n);

// "65 tablets · 9 Android boxes". Only breaks over a line between the two.
const deviceTypeSummary = (rows) => countDeviceTypes(rows)
  .map(({ type, n }) => `${n} ${n === 1 ? type.one : type.many}`.replaceAll(' ', '\u00a0')).join(' · ');

/**
 * Convert a live screen record (from /api/screens) into the screen-row
 * shape the CMS views expect. Used everywhere a fleet view is rendered.
 *
 * `id` is the tablet's deviceId — that's also what the route at
 * `/screens/<storeId>/<id>` carries, so no separate mapping needed.
 */
const liveScreenToRow = (ls) => {
  const loc = ls.location || {};
  const items = ls.currentItems || [];
  const now = playingNow(ls);
  // v0.1.81: an operator rename (POST /api/screens/<id>/name, flagged
  // nameSetByOperator on the server) is authoritative — it overrides the
  // auto name. The auto name is now just the screen code; the concept is
  // surfaced as its own column + filter in the store view rather than glued
  // onto the name. (Without the override the rename appeared not to save —
  // the server stored `name` but this row kept re-deriving the auto label.)
  return {
    id:         ls.deviceId,
    deviceId:   ls.deviceId,
    storeId:    loc.storeId || 'unassigned',
    screenCode: loc.screenCode || ls.deviceId.slice(0, 6),
    concept:    loc.concept || null,
    nameSetByOperator: !!ls.nameSetByOperator,
    name:       (ls.nameSetByOperator && ls.name) ? ls.name
                  : (loc.screenCode || ls.name || 'Unnamed screen'),
    appVersion: ls.appVersion || null,
    deviceType: deviceTypeOf(ls.deviceType).id,
    // A PC running tm:rw Screens for Windows: {app, edition, gpu, uptimeSec}.
    windows:    ls.windows || null,
    // v0.2.22: 'on' | 'off' (accessibility setting off) | 'old' (player too
    // old to finish an update unattended). Only 'on' gets automatic updates.
    autoUpdate: ls.autoUpdate || 'old',
    autoUpdateMinApp: ls.autoUpdateMinApp || null,
    registeredAt: ls.registeredAt || 0,
    secondsSinceHeartbeat: ls.secondsSinceHeartbeat != null ? ls.secondsSinceHeartbeat : null,
    // v0.2.16: a screen in web page mode shows a live page, not its playlist.
    contentMode: ls.contentMode || 'playlist',
    webHost:    ls.webHost || null,
    playing:    ls.contentMode === 'web'
                  ? `Web page · ${ls.webHost || 'no URL'}`
                  : (now.item?.title || null),
    // Said instead when it has a playlist but none of it is cached.
    notPlaying: now.note,
    brand:      ls.contentMode === 'web' ? null : ((now.item || items[0])?.brand || null),
    status:     ls.online ? 'online' : 'offline',
    // v0.1.60: server now emits a stricter `live` flag — true when the
    // tablet is currently polling actively (within ~1.25× its poll
    // interval). Used by ScreenDetail to decide whether commands run
    // now vs queue. Falls back to `online` for old servers.
    live:       ls.live != null ? !!ls.live : !!ls.online,
    lastSeen:   ls.secondsSinceHeartbeat != null
                  ? (ls.secondsSinceHeartbeat < 60
                      ? `${Math.round(ls.secondsSinceHeartbeat)}s`
                      : `${Math.round(ls.secondsSinceHeartbeat / 60)}m`)
                  : 'never',
    // 'landscape' | 'portrait' as mounted: a 90/270 rotation turns the panel's
    // own orientation on its side (the tablet doesn't know it's rotated).
    orient:     (() => {
      const o = (ls.orientation || 'LANDSCAPE').toLowerCase().startsWith('port') ? 'portrait' : 'landscape';
      return [90, 270].includes(Number(ls.rotation)) ? (o === 'portrait' ? 'landscape' : 'portrait') : o;
    })(),
    tier:       ls.tier || '—',
    location:   loc,
    raw:        ls,
  };
};

// ── Is a playlist video cached (stored) on the screen? ───────────────────
// Every screen lists the ids of the videos it has stored (`cachedVideoIds`).
// The Android app only plays stored videos; the web player streams one until
// it's stored.

// The Android app stops downloading once less than this is free
// (MIN_FREE_BYTES in VideoCache.kt).
const CACHE_MIN_FREE_BYTES = 300 * 1024 * 1024;

// One video on one screen: { state, why }, or null when there's nothing to
// say (the screen hasn't reported yet, or the video has no file).
//   state: 'cached' | 'loading' (on its way) | 'missing'
//   why:   for 'missing': 'offline' | 'space' | 'heavy' | 'event' | 'test' | 'trying'
const videoCache = (ls, v) => {
  if (!ls || !Array.isArray(ls.cachedVideoIds)) return null;
  if (!(typeof v?.url === 'string' && v.url.trim())) return null;
  if (ls.cachedVideoIds.includes(v.id)) return { state: 'cached' };
  if (!(ls.live ?? ls.online)) return { state: 'missing', why: 'offline' };
  const web = ls.appFlavor === 'web';
  if (!web) {
    if (ls.freeStorageBytes != null && ls.freeStorageBytes <= CACHE_MIN_FREE_BYTES) return { state: 'missing', why: 'space' };
    // Same sum as the app's own check before it downloads.
    if (v.type !== 'image' && v.sizeMb && v.durationSec > 0 && ls.safeBitrateMbps
        && (v.sizeMb * 8) / v.durationSec > ls.safeBitrateMbps) return { state: 'missing', why: 'heavy' };
  }
  if (ls.event) return { state: 'missing', why: 'event' };
  if (ls.previewRemainingSec > 0) return { state: 'missing', why: 'test' };
  // It hasn't caught up with the newest playlist, so it's still fetching it.
  if (web || (ls.deviceRevision != null && ls.deviceRevision < (ls.currentRevision || 0))) return { state: 'loading' };
  return { state: 'missing', why: 'trying' };
};

// The whole playlist: how many videos are cached, on their way and missing.
// Null when there's nothing to say.
const playlistCache = (ls) => {
  const states = (ls?.currentItems || []).map((v) => videoCache(ls, v)).filter(Boolean);
  if (!states.length) return null;
  const count = (state) => states.filter((c) => c.state === state).length;
  return {
    total: states.length, cached: count('cached'), loading: count('loading'), missing: count('missing'),
    // Why they're missing, when it's the same for all of them.
    why: [...new Set(states.map((c) => c.why).filter(Boolean))].join() || null,
  };
};

// Which of these videos the screen plays first, as an index (-1 for none).
// The Android app leaves out the ones that aren't cached.
const firstPlayable = (ls, items) => (items || []).findIndex((v) =>
  typeof v?.url === 'string' && v.url.trim()
  && (ls?.appFlavor === 'web' || (videoCache(ls, v)?.state || 'cached') === 'cached'));

// What the lists say the screen is playing: { item, note }. A content test or
// an event plays its own videos. `note` says why there's no item, when there
// are videos but none of them is cached.
const playingNow = (ls) => {
  const items = (ls.previewRemainingSec > 0 && ls.previewItems?.length && ls.previewItems)
    || (ls.event?.items?.length && ls.event.items)
    || ls.currentItems || [];
  const item = items[firstPlayable(ls, items)] || null;
  if (item || !items.length) return { item, note: null };
  const asList = { ...ls, event: null, previewRemainingSec: 0 };
  return { item, note: items.some((v) => videoCache(asList, v)?.state === 'loading') ? 'Downloading new videos' : 'Nothing playing' };
};

// Schedules cleared until the user creates one. The Schedules screen still
// works — it just renders the empty state.
const MOCK_SCHEDULES = [];

// ─────────────────────────────────────────────────────────────
// Users — used by Settings → Users and by the on-tablet PIN check.
// PINs are 4-digit. Roles drive what each user can do on the tablet:
//   USER         — swap content only
//   ADMIN        — swap content + manage screens, schedules
//   SUPER_ADMIN  — full access incl. device logs and config
// ─────────────────────────────────────────────────────────────
// v0.1.56: trimmed to the real users; previous list was synthetic
// placeholder data. The CMS Users page now reads these as the seed
// fallback when /api/users is unreachable, and the tablet's
// UserDirectory mirrors the same three IDs/PINs.
const MOCK_USERS = [
  { id: 'u-owner',      name: 'Ben Timan',              initials: 'BT', email: 'ben@smartechworld.com', role: 'SUPER_ADMIN', pin: '9999', scope: 'All brands',         status: 'active'  },
  { id: 'u-store-team', name: 'Store Team',             initials: 'ST', email: '—',                     role: 'USER',        pin: '1111', scope: 'In-store swap only', status: 'active'  },
  { id: 'u-chris',      name: 'Chris',                  initials: 'CH', email: '—',                     role: 'ADMIN',       pin: '',     scope: 'All brands',         status: 'active'  },
];

const ROLE_LABEL = {
  SUPER_ADMIN:   'Super admin',
  ADMIN:         'Admin',
  BRAND_MANAGER: 'Brand manager',
  USER:          'In-store user',
  VIEWER:        'Viewer',
};

// ─────────────────────────────────────────────────────────────
// Location taxonomy — drives the cascading dropdowns on the
// tablet's Device admin screen and on every CMS form that needs
// to pin a screen to a specific physical location.
//
// Levels (top → bottom): region → city → store → concept → floor → table
// Screen Code is free text (e.g. "GF.A.1", "A1"), the only non-dropdown.
//
// Cascade rules:
//   city.region    must match the selected region
//   store.city     must match the selected city
//   table.floor    must match the selected floor (table id is "<floor>.<letter>")
//
// Concepts and floors are per-store in real life; for now they're
// global lists. Constrain per-store in a follow-up if needed.
// ─────────────────────────────────────────────────────────────
// v0.1.37: GLOBAL region + GLB city carry stores that aren't tied to
// a retail location — pop-up events, dev fixtures, anything ad-hoc.
// Custom stores added via Settings → Locations also land here unless
// the operator picks a real city.
const LOCATION_TAXONOMY = {
  regions: ['USA', 'UK', 'EU', 'CANADA', 'GLOBAL'],
  cities: [
    { code: 'NYC', region: 'USA' },
    { code: 'LDN', region: 'UK'  },
    { code: 'BER', region: 'EU'  },
    { code: 'ROM', region: 'EU'  },
    { code: 'TOR', region: 'CANADA' },   // v0.2.24: Holt Renfrew Yorkdale
    { code: 'GLB', region: 'GLOBAL' },
  ],
  stores: [
    { id: 'tmrw-times-square',   name: 'tm:rw Times Square',          address: '220W 42nd Street, 10036',                                  city: 'NYC' },
    { id: 'smartech-selfridges', name: 'Smartech · Selfridges LDN',   address: '400 Oxford St, Marylebone, Selfridges, London W1A 1AB',   city: 'LDN' },
    { id: 'smartech-kadewe',     name: 'Smartech · KaDeWe',           address: 'Tauentzienstraße 21–24, 10789 Berlin',                     city: 'BER' },
    { id: 'tmrw-rinascente',     name: 'tm:rw · La Rinascente',       address: 'Galleria Alberto Sordi, 00187 Roma',                       city: 'ROM' },
    { id: 'tmrw-holt-yorkdale',  name: 'tm:rw · Holt Renfrew Yorkdale', address: 'Yorkdale Shopping Centre, 3401 Dufferin St, Toronto, ON M6A 2T9', city: 'TOR' },
    { id: 'events',             name: 'Events',                      address: 'Pop-up + event installations',                              city: 'GLB' },
    { id: 'test',                name: 'Test',                        address: 'Development & QA fixtures',                                 city: 'GLB' },
  ],
  // v0.1.81: 'tmrw' is pinned first — it maps to the tm:rw splash (server
  // SPLASH_FOLDERS). Keep it at the head so it's the top of the concept picker.
  concepts: ['tmrw', 'Smartech', 'Playhouse', 'Sanctuary', 'Bikeshop', 'The Track', '7EVN', 'Cornershop', 'tm:rw Cafe'],
  floors: ['GF', 'MEZ', 'TF'],
  tables: ['GF.A', 'MEZ.A', 'TF.A', 'GF.B'],  // table id encodes floor as prefix
};

// allStores — union of the built-in MOCK_STORES and any custom stores
// merged into LOCATION_TAXONOMY.stores by refreshStoresFromServer().
// Deduped by id (built-ins win). Custom taxonomy rows only carry
// {id,name,address,city}, so we pad the display fields the store list
// expects (country/region + zeroed counts) to keep consumers happy.
// Used by StoresIndex, the store-view lookup, and PushPicker so a
// server-added store is reachable, listable, and pushable.
const allStores = () => {
  const seen = new Set(MOCK_STORES.map(s => s.id));
  const extra = (LOCATION_TAXONOMY.stores || [])
    .filter(s => s.id && !seen.has(s.id))
    .map(s => ({
      id: s.id, name: s.name || s.id,
      city: s.city || 'Global', country: '—', region: 'Global',
      kind: s.kind || 'retail',
      total: 0, online: 0, warn: 0, offline: 0,
    }));
  return [...MOCK_STORES, ...extra];
};

// v0.2.15: offices are locations with no in-store concept. Built-ins are
// all retail; only CMS-added locations can be offices.
const isOfficeStore = (storeId) =>
  !!storeId && (LOCATION_TAXONOMY.stores || []).some(s => s.id === storeId && s.kind === 'office');

// v0.2.x: flag videos that can choke a screen. Two independent problems, both
// meaning the clip needs re-encoding before it's safe on the fleet:
//   • resolution above 1080p — the legacy retail boxes can't hardware-decode it
//     (→ freeze / "format unknown");
//   • file too large — won't download intact over a flaky store link (→ truncated
//     cache → won't play). loona-1 was 366 MB / 4K and hit both.
// The server's Drive scan already computes this into `v.heavy` (a list of reason
// tags); prefer that and only re-derive for records scanned before the flag
// existed. Null-safe: unknown dims/size are treated as "not flagged" so a
// just-uploaded clip (dims not yet processed by Drive) doesn't cry wolf.
const HEAVY_MAX_LONG_EDGE = 1920; // 1080p's long edge
const HEAVY_MAX_SIZE_MB = 200;
const heavyReasons = (v) => {
  if (!v) return [];
  if (Array.isArray(v.heavy)) return v.heavy;
  const out = [];
  if (v.width && v.height) {
    const longEdge = Math.max(v.width, v.height);
    if (longEdge >= 3840) out.push('4k');
    else if (longEdge > HEAVY_MAX_LONG_EDGE) out.push('hires');
  }
  if (v.sizeMb && v.sizeMb > HEAVY_MAX_SIZE_MB) out.push('large');
  return out;
};
const isHeavy = (v) => heavyReasons(v).length > 0;
// Short badge label for a heavy video (worst reason first).
const heavyBadge = (v) => {
  const r = heavyReasons(v);
  if (r.includes('4k')) return '⚠ 4K';
  if (r.includes('hires')) return '⚠ >1080p';
  if (r.includes('large')) return '⚠ Large';
  return null;
};

Object.assign(window, { MOCK_BRANDS, MOCK_STORES, MOCK_VIDEOS, MOCK_ACTIVITY, MOCK_SCREENS_STORE, MOCK_SCHEDULES, MOCK_USERS, ROLE_LABEL, LOCATION_TAXONOMY, DEVICE_TYPES, deviceTypeOf, countDeviceTypes, deviceTypeSummary, videoCache, playlistCache, firstPlayable, playingNow, CACHE_MIN_FREE_BYTES, liveScreenToRow, allStores, isOfficeStore, heavyReasons, isHeavy, heavyBadge });
