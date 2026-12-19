/* eslint-disable */
// Screen detail — single screen view. Live status when the demo slot is
// connected; falls back to mock placeholders for offline slots.

// PlaylistItem — single row in the screen-detail playlist.
//
//   • Clicking the thumbnail or title opens the preview modal.
//   • Right-edge ⋯ opens a small popover with Remove (destructive).
//   • The whole row is an HTML5 drag source — drag onto another row to
//     reorder. Only the grip handle has the grab cursor; the row itself
//     stays normal pointer so clicks still feel right.
//
// `onRemove` / `onReorder` are nulled out when the screen is offline so the
// affordances visibly disable rather than failing silently.

// Whether a video is cached on the screen. `cache` is from videoCache().
const CACHE_PILL = {
  cached:  { tone: 'ok',   label: 'Cached',      icon: 'check' },
  loading: { tone: 'info', label: 'Downloading', icon: 'download' },
  missing: { tone: 'err',  label: 'Not cached',  icon: 'warning' },
};
// The short reason on the row, for a video that isn't cached.
const CACHE_WHY = {
  offline: () => "downloads when it's back online",
  space:   (noun) => `no space left on this ${noun}`,
  heavy:   (noun) => `too heavy for this ${noun}`,
  event:   () => 'downloads after the event',
  test:    () => 'downloads after the test',
  trying:  () => 'still trying to download',
};
const CachePill = ({ cache, noun, isWeb }) => {
  const p = CACHE_PILL[cache.state];
  const PillIcon = Icon[p.icon];
  const title = cache.state === 'cached' ? `Stored on this ${noun}, so it plays without internet.`
    : isWeb ? `Not stored on this ${noun} yet, so it plays over the internet.`
    : `Not stored on this ${noun} yet, so it can't play.`;
  return (
    <span title={title} style={{ flexShrink: 0 }}>
      <Chip tone={p.tone}><PillIcon size={11} /> {p.label}</Chip>
    </span>
  );
};

const PlaylistItem = ({
  v, i, isCurrent, cache, noun, isWeb, onRemove, onPreview,
  draggable, isDragging, isDropTargetAbove, onDragStart, onDragOver, onDragLeave, onDrop, onDragEnd,
}) => {
  const [menuOpen, setMenuOpen] = React.useState(false);
  // No url = a tm:rw video whose file never synced. The server doesn't send
  // it to the screen, so say so instead of letting it look like it plays.
  const noFile = !(typeof v.url === 'string' && v.url.trim());
  return (
    <div
      draggable={draggable}
      onDragStart={onDragStart}
      onDragOver={onDragOver}
      onDragLeave={onDragLeave}
      onDrop={onDrop}
      onDragEnd={onDragEnd}
      style={{
        display: 'flex', alignItems: 'center', gap: 10,
        padding: '8px 10px 8px 4px',
        border: 'var(--border)', borderRadius: 8,
        background: isCurrent ? 'var(--ink-8)' : 'var(--ink-10)',
        position: 'relative',
        opacity: isDragging ? 0.35 : 1,
        // Drop indicator above the row.
        boxShadow: isDropTargetAbove ? 'inset 0 2px 0 0 var(--ink-1)' : 'none',
        transition: 'opacity .12s, box-shadow .08s',
      }}>
      <span style={{ color: 'var(--ink-5)', display: 'flex', padding: '4px 2px', cursor: draggable ? 'grab' : 'default' }}>
        <Icon.grip size={14} />
      </span>
      <span className="tnum" style={{ fontSize: 11, color: 'var(--ink-4)', width: 18, textAlign: 'right' }}>{i + 1}</span>
      <div
        onClick={(e) => { e.stopPropagation(); onPreview && onPreview(); }}
        style={{ width: 56, height: 32, borderRadius: 4, overflow: 'hidden', flexShrink: 0, cursor: onPreview ? 'pointer' : 'default', opacity: cache?.state === 'missing' ? 0.45 : 1 }}>
        <Thumbnail title={v.title} brand={v.brand} size="sm" aspect="16/9" />
      </div>
      <div
        onClick={(e) => { e.stopPropagation(); onPreview && onPreview(); }}
        style={{ flex: 1, minWidth: 0, cursor: onPreview ? 'pointer' : 'default' }}>
        <div style={{ fontSize: 12.5, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v.title}</div>
        <div style={{ fontSize: 11, color: 'var(--ink-4)', display: 'flex', flexWrap: 'wrap', columnGap: 6 }}>
          {v.brand && <span>{v.brand}</span>}
          {v.brand && <span>·</span>}
          <span className="tnum">{v.durationSec ? `${v.durationSec}s` : (v.duration || '—')}</span>
          {noFile && <><span>·</span><span style={{ color: 'var(--warn)' }} title="This video hasn't synced from tm:rw yet, so the screen skips it. Remove it, or it plays once the file is in the brand's Drive folder and re-added.">No video file yet: skipped</span></>}
          {isCurrent && !noFile && <><span>·</span><span style={{ color: 'var(--ok)' }}>Now playing</span></>}
          {CACHE_WHY[cache?.why] && <><span>·</span><span style={{ color: 'var(--err)' }}>{CACHE_WHY[cache.why](noun)}</span></>}
        </div>
      </div>
      {cache && <CachePill cache={cache} noun={noun} isWeb={isWeb} />}
      <Button variant="ghost" size="sm" icon={<Icon.more size={14} />} onClick={() => setMenuOpen((m) => !m)} />
      {menuOpen && (
        <>
          <div onClick={() => setMenuOpen(false)} style={{ position: 'fixed', inset: 0, zIndex: 10 }} />
          <div style={{
            position: 'absolute', right: 8, top: '100%', marginTop: 4, zIndex: 11,
            background: 'var(--ink-10)', border: 'var(--border)', borderRadius: 8,
            boxShadow: '0 12px 32px -8px rgba(20,20,20,0.18)',
            minWidth: 180, padding: 4,
          }}>
            <button
              onClick={() => { setMenuOpen(false); onRemove && onRemove(); }}
              disabled={!onRemove}
              style={{
                width: '100%', textAlign: 'left',
                padding: '8px 12px', borderRadius: 6,
                fontSize: 12, color: onRemove ? 'var(--err)' : 'var(--ink-4)',
                cursor: onRemove ? 'pointer' : 'not-allowed',
                background: 'transparent',
              }}>
              {onRemove ? 'Remove from playlist' : 'Remove (offline)'}
            </button>
          </div>
        </>
      )}
    </div>
  );
};

const StatusLine = ({ label, value, mono, tone }) => (
  <div style={{ display: 'flex', alignItems: 'center', padding: '8px 0', borderBottom: 'var(--border-faint)', gap: 8 }}>
    <span style={{ fontSize: 12, color: 'var(--ink-4)', flex: 1 }}>{label}</span>
    <span className={mono ? 'tnum' : ''} style={{ fontSize: 12, fontWeight: 500, color: tone === 'ok' ? 'var(--ok)' : tone === 'err' ? 'var(--err)' : tone === 'warn' ? 'var(--warn)' : 'var(--ink-1)', textAlign: 'right' }}>{value}</span>
  </div>
);

// PollModeRow — three discrete poll cadences replacing the old binary
// Low Data Mode toggle. Visual is a segmented control so it reads as
// a single choice rather than a stack of options. Slow also skips the
// per-location splash download.
// DisplayResolutionCard — v0.1.14. HDMI mode picker for boxes like
// the TX3 Mini that boot at 720p but support 1080p. Lists every mode
// the tablet's heartbeat reported in supportedModes + an "Auto" row
// at the top. Selected mode is the override the CMS most recently
// pushed (screen.displayMode); the radio next to "Auto" highlights
// when no override is set. We also show the tablet's currently
// active mode as a chip so the user can see whether the override
// has actually taken effect yet.
//
// Hidden entirely when the tablet hasn't reported any supportedModes
// (older app version, or a device whose Display API doesn't expose
// them). That way the picker doesn't appear with one greyed "Auto"
// row that does nothing.
// v0.1.76: collapsible rail card. Header row (title + optional one-line
// summary + chevron) that toggles its body. Collapsed by default so the
// right rail reads as a short list of sections the operator expands only
// when they need to change something. Mirrors the old danger-zone toggle.
const CollapsibleCard = ({ title, summary, defaultOpen = false, padding = 16, children }) => {
  const [open, setOpen] = React.useState(defaultOpen);
  return (
    <Card padding={padding}>
      <div
        onClick={() => setOpen((v) => !v)}
        style={{
          display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer',
          padding: 2, marginBottom: open ? 10 : 0,
        }}>
        <div style={{ flex: 1, fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>{title}</div>
        {!open && summary && (
          <span style={{
            fontSize: 11, color: 'var(--ink-4)',
            whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis', maxWidth: 170,
          }}>{summary}</span>
        )}
        <span style={{
          display: 'inline-flex', color: 'var(--ink-3)',
          transform: open ? 'rotate(180deg)' : 'none', transition: 'transform 120ms ease',
        }}>
          <Icon.chevD size={14} />
        </span>
      </div>
      {open && children}
    </Card>
  );
};

const DisplayResolutionCard = ({ screen, onSetMode, canEdit, isLive }) => {
  const noun = deviceTypeOf(screen?.deviceType).noun;
  const modes = Array.isArray(screen?.supportedModes) ? screen.supportedModes : [];
  if (modes.length === 0) return null;
  const override = screen?.displayMode ?? null;        // null = auto
  const active = screen?.activeDisplayMode || 0;       // 0 = unknown
  // Cluster duplicate resolutions (same w×h different refresh) but
  // keep distinct refresh rates so the user can pick e.g. 1080p@60
  // vs 1080p@50 if the panel cares.
  const sortedModes = [...modes].sort((a, b) =>
    (b.w * b.h) - (a.w * a.h) || (b.hz || 0) - (a.hz || 0)
  );
  const labelFor = (m) => {
    const hz = m.hz ? `${Math.round(m.hz)}Hz` : '';
    return `${m.w}×${m.h}${hz ? ` · ${hz}` : ''}`;
  };
  const activeMode = active > 0 ? modes.find((m) => m.id === active) : null;
  const summary = activeMode ? labelFor(activeMode) : (override === null ? 'Auto' : 'Override set');
  return (
    <CollapsibleCard title="Display resolution" summary={summary} padding={16}>
      <div style={{ fontSize: 11, color: 'var(--ink-4)', marginBottom: 10 }}>
        {isLive
          ? `Switches the ${noun}'s video output to the selected mode. Some boxes (TX3 Mini, generic Android TV sticks) start at 720p even when the TV supports more: pick a higher mode here.`
          : `Saves now; the ${noun} applies it when it reconnects.`}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <ResolutionRow
          label="Auto"
          sub={`Let the ${noun} keep its current mode.`}
          selected={override === null}
          disabled={!canEdit}
          onClick={() => override !== null && onSetMode(null)}
        />
        {sortedModes.map(m => (
          <ResolutionRow
            key={m.id}
            label={labelFor(m)}
            sub={m.id === active ? `Currently active on the ${noun}.` : null}
            selected={override === m.id}
            disabled={!canEdit}
            onClick={() => override !== m.id && onSetMode(m.id)}
          />
        ))}
      </div>
    </CollapsibleCard>
  );
};

const ResolutionRow = ({ label, sub, selected, disabled, onClick }) => (
  <button
    onClick={onClick}
    disabled={disabled}
    style={{
      display: 'flex', alignItems: 'center', gap: 10,
      padding: '8px 10px', textAlign: 'left',
      background: selected ? 'var(--ink-9)' : 'transparent',
      border: selected ? 'var(--border-strong)' : '1px solid transparent',
      borderRadius: 6,
      cursor: disabled ? 'not-allowed' : (selected ? 'default' : 'pointer'),
      opacity: disabled ? 0.5 : 1,
    }}>
    <span style={{
      width: 14, height: 14, borderRadius: '50%',
      border: 'var(--border-strong)',
      display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
      flexShrink: 0,
    }}>
      {selected && (
        <span style={{
          width: 6, height: 6, borderRadius: '50%',
          background: 'var(--ink-1)',
        }} />
      )}
    </span>
    <div style={{ flex: 1 }}>
      <div style={{ fontSize: 12, fontWeight: selected ? 600 : 500, color: 'var(--ink-1)' }}>{label}</div>
      {sub && <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>{sub}</div>}
    </div>
  </button>
);

// v0.2.8: physical-mount display rotation. For a panel turned in its mount so
// the picture comes out sideways / upside-down. Reuses the same radio rows as
// the resolution picker. 0° (default) = no rotation.
const ROTATION_OPTIONS = [
  { deg: 0,   label: 'None',          sub: 'Default. Shown the way the device reports it.' },
  { deg: 90,  label: 'Rotate 90°',    sub: 'Quarter-turn clockwise.' },
  { deg: 180, label: 'Rotate 180°',   sub: 'Upside-down mount.' },
  { deg: 270, label: 'Rotate 270°',   sub: 'Quarter-turn anticlockwise.' },
];

const DisplayRotationCard = ({ screen, onSetRotation, canEdit, isLive }) => {
  const noun = deviceTypeOf(screen?.deviceType).noun;
  const current = Number(screen?.rotation) || 0;
  const summary = current === 0 ? 'None' : `${current}°`;
  return (
    <CollapsibleCard title="Display rotation" summary={summary} padding={16}>
      <div style={{ fontSize: 11, color: 'var(--ink-4)', marginBottom: 10 }}>
        {isLive
          ? 'Rotates the whole screen output. Use when the panel is physically mounted turned and the picture comes out sideways or upside-down.'
          : `Saves now; the ${noun} applies it when it reconnects.`}
      </div>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        {ROTATION_OPTIONS.map((o) => (
          <ResolutionRow
            key={o.deg}
            label={o.label}
            sub={o.sub}
            selected={current === o.deg}
            disabled={!canEdit}
            onClick={() => current !== o.deg && onSetRotation(o.deg)}
          />
        ))}
      </div>
    </CollapsibleCard>
  );
};

// v0.2.16: web page mode. A screen shows either its playlist or one live web
// page full screen (first use: the London office board). The URL carries a
// display token, so it's write-only here: pasted into a masked field, sent
// once, and from then on the server only returns its host + a short tail
// hint. Switching back to the playlist leaves the playlist untouched. Modern
// player (v0.2.16+) only.
const WEB_MIN_APP = '0.2.16';
const WEB_RELOAD_OPTIONS = [
  { min: 60,   label: 'Every hour' },
  { min: 120,  label: 'Every 2 hours' },
  { min: 240,  label: 'Every 4 hours (default)' },
  { min: 480,  label: 'Every 8 hours' },
  { min: 720,  label: 'Every 12 hours' },
  { min: 1440, label: 'Once a day' },
  { min: 0,    label: 'Never — only to recover' },
];
// v0.2.17: the width the page is laid out at, then scaled to fit the screen.
// Android otherwise uses the box's density-adjusted width (960 px on many
// 1080p boxes), which crops a page built for a 1920 × 1080 TV.
const WEB_PAGE_WIDTH_MIN_APP = '0.2.17';
const WEB_PAGE_WIDTH_OPTIONS = [
  { px: 1280, label: '1280 px' },
  { px: 1440, label: '1440 px' },
  { px: 1600, label: '1600 px' },
  { px: 1920, label: '1920 px — Full HD (default)' },
  { px: 2560, label: '2560 px' },
  { px: 3840, label: '3840 px — 4K' },
  { px: 0,    label: "The screen's own width (no scaling)" },
];
// v0.2.23: dashboard boxes (the office Elo) fell to Android's lock screen
// after a while. The player can hold the box awake and show the page over the
// lock screen — always, or only between set hours (store time).
const KEEP_AWAKE_MIN_APP = '0.2.23';
const WEB_KEEP_AWAKE_OPTIONS = [
  { key: 'always', label: 'Always (default)' },
  { key: 'hours',  label: 'During set hours' },
  { key: 'off',    label: "Off — the box's own settings" },
];
const lockScreenLabel = (s) => {
  if (s?.screenOn == null) return null;
  if (!s.screenOn) return { label: s.awakeHeld ? 'Screen off — waking it' : 'Screen off (asleep)' };
  if (s.keyguardLocked) return { label: 'On, page showing over the lock screen', tone: 'ok' };
  return { label: 'On and unlocked', tone: 'ok' };
};
const WEB_STATUS = {
  showing:      { label: 'Showing', tone: 'ok' },
  loading:      { label: 'Loading…' },
  offline:      { label: 'Network down — page kept up', tone: 'err' },
  reconnecting: { label: 'Reconnecting', tone: 'err' },
};
const atLeastVersion = (v, min) => {
  const a = String(v || '').replace(/-.*$/, '').split('.').map((n) => parseInt(n, 10) || 0);
  const b = min.split('.').map(Number);
  for (let i = 0; i < 3; i++) if ((a[i] || 0) !== b[i]) return (a[i] || 0) > b[i];
  return true;
};
const webViewLabel = (s) => {
  if (!s?.webViewPackage) return null;
  const name = ({
    'com.google.android.webview': 'Google WebView',
    'com.android.webview': 'AOSP WebView',
    'com.android.chrome': 'Chrome',
  })[s.webViewPackage] || s.webViewPackage;
  return s.webViewVersion ? `${name} ${s.webViewVersion}` : name;
};
// v0.2.28: the connection a v0.2.28+ player reports on every heartbeat.
// "Wi-Fi 2.4 GHz · -71 dBm (fair) · 72 Mbps". Weak signal reads as a warning.
const networkStatus = (s) => {
  const n = s?.network;
  if (!n || !n.type) return { label: '—' };
  if (n.type === 'WIRED') return { label: 'Wired (Ethernet)', tone: 'ok' };
  if (n.type === 'CELLULAR') return { label: 'Mobile data' };
  if (n.type === 'OFFLINE') return { label: 'No network', tone: 'warn' };
  if (n.type !== 'WIRELESS') return { label: 'Unknown' };
  const parts = [n.freqMhz ? `Wi-Fi ${n.freqMhz < 3000 ? '2.4' : n.freqMhz < 5900 ? '5' : '6'} GHz` : 'Wi-Fi'];
  let tone;
  if (n.rssiDbm != null) {
    const r = n.rssiDbm;
    const word = r >= -55 ? 'excellent' : r >= -67 ? 'good' : r >= -75 ? 'fair' : 'weak';
    parts.push(`${r} dBm (${word})`);
    if (r < -75) tone = 'warn';
  }
  if (n.linkMbps) parts.push(`${n.linkMbps} Mbps`);
  return { label: parts.join(' · '), tone };
};
const agoFromEpoch = (at) => (at ? formatSecondsAgo(Date.now() / 1000 - at) : 'never');

const ContentModeCard = ({ screen, canEdit, isLive, onSave, onReload }) => {
  const mode = screen?.contentMode || 'playlist';
  const savedReload = screen?.webReloadEveryMin ?? 240;
  const savedWidth = screen?.webPageWidth ?? 1920;
  const savedAwake = screen?.webKeepAwake ?? 'always';
  const savedFrom = screen?.webAwakeFrom ?? '08:00';
  const savedTo = screen?.webAwakeTo ?? '19:00';
  const [tab, setTab] = React.useState(mode);
  const [url, setUrl] = React.useState('');
  const [reload, setReload] = React.useState(savedReload);
  const [pageWidth, setPageWidth] = React.useState(savedWidth);
  const [keepAwake, setKeepAwake] = React.useState(savedAwake);
  const [awakeFrom, setAwakeFrom] = React.useState(savedFrom);
  const [awakeTo, setAwakeTo] = React.useState(savedTo);
  const [saving, setSaving] = React.useState(false);
  const [reloading, setReloading] = React.useState(false);
  // Follow the server when the mode moves (our save landing, or another
  // operator) — but never yank the operator off a half-typed URL.
  React.useEffect(() => { if (!url) setTab(mode); }, [mode]); // eslint-disable-line
  React.useEffect(() => { setReload(savedReload); }, [savedReload]);
  React.useEffect(() => { setPageWidth(savedWidth); }, [savedWidth]);
  React.useEffect(() => { setKeepAwake(savedAwake); }, [savedAwake]);
  React.useEffect(() => { setAwakeFrom(savedFrom); }, [savedFrom]);
  React.useEffect(() => { setAwakeTo(savedTo); }, [savedTo]);

  const legacy = screen?.appFlavor === 'legacy';
  const appTooOld = !!screen?.appVersion && !atLeastVersion(screen.appVersion, WEB_MIN_APP);
  const blockedWhy = legacy
    ? 'Web page mode needs the modern player — this screen runs the legacy build.'
    : appTooOld
      ? `Needs player v${WEB_MIN_APP} or later (this screen is on v${screen.appVersion}). Update it first.`
      : null;
  const typed = url.trim();
  const typedBad = !!typed && !/^https:\/\/[^\s/?#]+/i.test(typed);
  const hasStored = !!screen?.webUrlHint;
  const hoursBad = keepAwake === 'hours' && (!awakeFrom || !awakeTo || awakeFrom === awakeTo);
  const canSubmitWeb = canEdit && !blockedWhy && !saving && !typedBad && !hoursBad && (!!typed || hasStored);
  const webDirty = !!typed || Number(reload) !== Number(savedReload)
    || Number(pageWidth) !== Number(savedWidth)
    || keepAwake !== savedAwake || awakeFrom !== savedFrom || awakeTo !== savedTo;
  const widthNeedsUpdate = !!screen?.appVersion && !atLeastVersion(screen.appVersion, WEB_PAGE_WIDTH_MIN_APP);
  const awakeNeedsUpdate = !!screen?.appVersion && !atLeastVersion(screen.appVersion, KEEP_AWAKE_MIN_APP);
  const lockScreen = lockScreenLabel(screen);

  const submit = async (patch) => {
    setSaving(true);
    try {
      if (await onSave(patch)) setUrl('');
    } finally { setSaving(false); }
  };
  const submitWeb = () => submit({
    mode: 'web',
    ...(typed ? { url: typed } : {}),
    reloadEveryMin: Number(reload),
    pageWidth: Number(pageWidth),
    keepAwake,
    awakeFrom,
    awakeTo,
  });
  const backToPlaylist = () => submit({ mode: 'playlist' });
  const reloadNow = async () => {
    setReloading(true);
    try { await onReload(); } finally { setReloading(false); }
  };

  const onScreen = screen?.playerContentMode === 'web'
    ? (WEB_STATUS[screen?.webStatus] || WEB_STATUS.showing)
    : { label: isLive ? 'Switching…' : 'Switches when the screen reconnects' };
  const summary = mode === 'web' ? `Web page · ${screen?.webHost || 'no URL'}` : 'Playlist';
  const hint = { fontSize: 11, color: 'var(--ink-4)', lineHeight: 1.45 };

  return (
    <CollapsibleCard title="Content" summary={summary} defaultOpen={mode === 'web'}>
      <div style={{
        display: 'flex', border: 'var(--border-strong)', borderRadius: 6,
        overflow: 'hidden', marginBottom: 12, opacity: canEdit ? 1 : 0.5,
      }}>
        {[['playlist', 'Playlist'], ['web', 'Web page']].map(([key, label], i) => {
          const selected = tab === key;
          return (
            <button key={key} disabled={!canEdit} onClick={() => setTab(key)}
              style={{
                flex: 1, padding: '7px 10px', fontSize: 12,
                fontWeight: selected ? 600 : 500,
                background: selected ? 'var(--ink-0)' : 'var(--ink-10)',
                color: selected ? 'var(--on-accent)' : 'var(--ink-2)',
                borderLeft: i === 0 ? 'none' : '1px solid var(--ink-7)',
                cursor: !canEdit ? 'not-allowed' : (selected ? 'default' : 'pointer'),
              }}>
              {label}{mode === key && <span style={{ opacity: 0.7, fontWeight: 400 }}> · live</span>}
            </button>
          );
        })}
      </div>

      {tab === 'playlist' ? (
        mode === 'web' ? (
          <>
            <div style={{ ...hint, marginBottom: 10 }}>
              This screen is showing a web page. Switching back brings its playlist
              straight back — nothing in it was changed.
            </div>
            <Button variant="primary" size="sm" disabled={!canEdit || saving} onClick={backToPlaylist}>
              {saving ? 'Switching…' : 'Switch back to playlist'}
            </Button>
          </>
        ) : (
          <div style={hint}>
            Plays the playlist. Choose Web page to show one live page full screen
            instead, such as an office dashboard.
          </div>
        )
      ) : (
        <>
          {blockedWhy && (
            <div style={{ ...hint, color: 'var(--err)', marginBottom: 10 }}>{blockedWhy}</div>
          )}
          <LocField
            label="Page URL"
            hint={hasStored
              ? `Saved: ${screen.webUrlHint}. Paste a new URL only to replace it.`
              : 'Paste the full https:// link. It includes the display token, so it stays hidden here and only the screen ever receives it.'}>
            {/* Masked like a password: the link carries the board's display
                token. data-*-ignore keep password managers from offering to
                save it. Never echoed back — the server only returns a hint. */}
            <input type="password" value={url} disabled={!canEdit || saving || !!blockedWhy}
              onChange={(e) => setUrl(e.target.value)}
              placeholder={hasStored ? 'Keep saved URL' : 'https://…'}
              autoComplete="new-password" spellCheck={false}
              data-lpignore="true" data-1p-ignore="true" data-form-type="other"
              style={{ ...LOC_SELECT_STYLE }} />
            {typedBad && (
              <div style={{ fontSize: 10.5, color: 'var(--err)', marginTop: 4 }}>
                Must be a full https:// link.
              </div>
            )}
          </LocField>
          <LocField label="Full reload" hint="A clean reload on a timer, on top of the automatic reconnects.">
            <select style={LOC_SELECT_STYLE} value={reload} disabled={!canEdit || saving || !!blockedWhy}
              onChange={(e) => setReload(Number(e.target.value))}>
              {WEB_RELOAD_OPTIONS.map((o) => <option key={o.min} value={o.min}>{o.label}</option>)}
            </select>
          </LocField>
          <LocField label="Page width"
            hint={widthNeedsUpdate
              ? `Applies once this screen runs player v${WEB_PAGE_WIDTH_MIN_APP} or later.`
              : 'The page is laid out this wide, then scaled to fit the screen. Use the width the page was built for — most TV dashboards are 1920.'}>
            <select style={LOC_SELECT_STYLE} value={pageWidth} disabled={!canEdit || saving || !!blockedWhy}
              onChange={(e) => setPageWidth(Number(e.target.value))}>
              {WEB_PAGE_WIDTH_OPTIONS.map((o) => <option key={o.px} value={o.px}>{o.label}</option>)}
            </select>
          </LocField>
          <LocField label="Keep awake and unlocked"
            hint={awakeNeedsUpdate
              ? `Applies once this screen runs player v${KEEP_AWAKE_MIN_APP} or later.`
              : keepAwake === 'hours'
                ? "Store local time. Outside these hours the box sleeps and locks after its own timeout; it wakes with the page up when they start."
                : keepAwake === 'off'
                  ? "The box sleeps and locks on its own settings, like any Android device."
                  : 'Holds the screen on and shows the page over the lock screen, so the box never drops to it.'}>
            <select style={LOC_SELECT_STYLE} value={keepAwake} disabled={!canEdit || saving || !!blockedWhy}
              onChange={(e) => setKeepAwake(e.target.value)}>
              {WEB_KEEP_AWAKE_OPTIONS.map((o) => <option key={o.key} value={o.key}>{o.label}</option>)}
            </select>
            {keepAwake === 'hours' && (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 8 }}>
                <input type="time" value={awakeFrom} disabled={!canEdit || saving || !!blockedWhy}
                  onChange={(e) => setAwakeFrom(e.target.value)}
                  aria-label="Awake from" style={{ ...LOC_SELECT_STYLE, flex: 1, minWidth: 0 }} />
                <span style={hint}>to</span>
                <input type="time" value={awakeTo} disabled={!canEdit || saving || !!blockedWhy}
                  onChange={(e) => setAwakeTo(e.target.value)}
                  aria-label="Awake until" style={{ ...LOC_SELECT_STYLE, flex: 1, minWidth: 0 }} />
              </div>
            )}
            {hoursBad && (
              <div style={{ fontSize: 10.5, color: 'var(--err)', marginTop: 4 }}>
                Pick a different start and end time.
              </div>
            )}
          </LocField>
          <div style={{ display: 'flex', gap: 8, marginTop: 4, flexWrap: 'wrap' }}>
            {mode === 'web' ? (
              <Button variant="primary" size="sm" disabled={!canSubmitWeb || !webDirty} onClick={submitWeb}>
                {saving ? 'Saving…' : 'Save'}
              </Button>
            ) : (
              <Button variant="primary" size="sm" disabled={!canSubmitWeb} onClick={submitWeb}>
                {saving ? 'Switching…' : 'Show web page'}
              </Button>
            )}
            {mode === 'web' && (
              <Button variant="ghost" size="sm" disabled={!canEdit || saving} onClick={backToPlaylist}>
                Back to playlist
              </Button>
            )}
          </div>
        </>
      )}

      {(mode === 'web' || screen?.playerContentMode === 'web') && (
        <div style={{ marginTop: 14 }}>
          <StatusLine label="On screen" value={onScreen.label} tone={onScreen.tone} />
          {lockScreen && <StatusLine label="Display" value={lockScreen.label} tone={lockScreen.tone} />}
          <StatusLine label="Host" value={screen?.webLoadedHost || screen?.webHost || '—'} mono />
          <StatusLine label="Last good load" value={agoFromEpoch(screen?.webLastLoadAt)} mono />
          {screen?.webViewport && (
            <StatusLine label="Page sees" value={String(screen.webViewport).replace('x', ' × ')} mono />
          )}
          {screen?.webLastError && (
            <StatusLine label="Last problem"
              value={`${screen.webLastError} · ${agoFromEpoch(screen.webLastErrorAt)}`} />
          )}
          <StatusLine label="WebView" value={webViewLabel(screen) || '—'} mono />
          {/* Manual reload — rides the refresh command, which a v0.2.16+
              player in web page mode answers by reloading the page (skipping
              any reconnect backoff). Restart player rebuilds the WebView. */}
          {mode === 'web' && (
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 10, flexWrap: 'wrap' }}>
              <Button variant="secondary" size="sm" icon={<Icon.refresh size={12} />}
                disabled={!canEdit || reloading || !!blockedWhy} onClick={reloadNow}>
                {reloading ? 'Reloading…' : 'Reload page'}
              </Button>
              <span style={hint}>Loads a fresh copy of the page on the screen now.</span>
            </div>
          )}
        </div>
      )}
    </CollapsibleCard>
  );
};

const PollModeRow = ({ value, onChange, disabled, isLive, noun }) => {
  const modes = [
    { key: 'fast',   label: 'Fast',   detail: '10 s'   },
    { key: 'normal', label: 'Normal', detail: '60 s'   },
    { key: 'slow',   label: 'Slow',   detail: '5 min'  },
  ];
  const sub = ({
    fast:   `The ${noun} checks the server every 10 s. Use for install / debugging.`,
    normal: `The ${noun} checks the server every 60 s. Default for most screens.`,
    slow:   `The ${noun} checks every 10 min and skips the per-location splash. Use for cellular / metered installs.`,
  })[value] || '';
  return (
    <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, padding: '8px 0' }}>
      <div style={{ flex: 1 }}>
        <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Poll mode</div>
        <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>
          {sub}
          {!isLive && ` Saves now, applies when the ${noun} reconnects.`}
        </div>
      </div>
      <div style={{
        display: 'inline-flex',
        border: 'var(--border-strong)', borderRadius: 6, overflow: 'hidden',
        opacity: disabled ? 0.5 : 1,
      }}>
        {modes.map((m, i) => {
          const selected = value === m.key;
          return (
            <button
              key={m.key}
              disabled={disabled}
              onClick={() => { if (!selected) onChange(m.key); }}
              style={{
                padding: '6px 12px',
                background: selected ? 'var(--ink-0)' : 'var(--ink-10)',
                color: selected ? 'var(--on-accent)' : 'var(--ink-2)',
                fontSize: 12,
                fontWeight: selected ? 600 : 500,
                cursor: disabled ? 'not-allowed' : (selected ? 'default' : 'pointer'),
                borderLeft: i === 0 ? 'none' : '1px solid var(--ink-7)',
                minWidth: 60,
              }}>
              {m.label}
              <div style={{ fontSize: 10, fontWeight: 400, opacity: 0.7, marginTop: 1 }}>{m.detail}</div>
            </button>
          );
        })}
      </div>
    </div>
  );
};

// Toggle row — used for "Mix splash into playlist".
const ToggleRow = ({ label, sub, value, onChange, disabled }) => (
  <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 0' }}>
    <div style={{ flex: 1 }}>
      <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>{label}</div>
      {sub && <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>{sub}</div>}
    </div>
    <button
      onClick={() => !disabled && onChange(!value)}
      disabled={disabled}
      style={{
        width: 32, height: 18, borderRadius: 999,
        background: value ? 'var(--ink-1)' : 'var(--ink-7)',
        position: 'relative', flexShrink: 0,
        cursor: disabled ? 'not-allowed' : 'pointer',
        opacity: disabled ? 0.4 : 1,
        transition: 'background .12s',
      }}>
      <span style={{
        position: 'absolute', top: 2, left: value ? 16 : 2,
        width: 14, height: 14, borderRadius: '50%',
        background: 'var(--ink-10)',
        transition: 'left .12s',
      }} />
    </button>
  </div>
);

// v0.1.92: known guided experiences (self-contained interactive HTML served
// from the CMS at /interactive/<name>.html and cached on the tablet). Add a
// row here when a new brand experience is vendored into interactive/.
// Experience picker — points a screen at a guided brand experience (offline
// interactive HTML) or clears it back to a plain video screen. A tap on the
// screen opens it; it idles back to the video loop.
//
// v0.2.4: the options come from /api/experiences (the same list the Content
// library's Experiences pane shows), not a hard-coded array. This used to be a
// literal `KNOWN_EXPERIENCES = [{ whoop-demo }]`, which meant the upload
// feature shipped in v0.1.96 was only half-connected: you could upload an
// experience and see it in the library, but it could never appear here, so
// there was no way to actually put it on a screen short of pasting a URL. It
// didn't even list the second built-in.
const ExperienceRow = ({ value, onChange, position, onPositionChange, disabled, isLive, noun }) => {
  const { experiences, loading: expLoading } = useExperiences();
  const current = value || '';
  // Match on the absolute URL the server reports. While the list is still
  // loading we can't know whether `current` is a known experience, so hold the
  // select on the current value rather than briefly flashing "Custom:".
  const known = experiences.find((e) => e.url === current);
  const selectVal = current === ''
    ? ''
    : (known ? known.url : (expLoading ? current : '__custom__'));
  // v0.1.95: top/bottom only — a corner would sit under the staff-unlock zones
  // and swallow the customer's tap, so those aren't offered.
  const pos = position === 'bottom' ? 'bottom' : 'top';
  return (
    <div style={{ padding: '8px 0' }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10 }}>
        <div style={{ flex: 1 }}>
          <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Guided experience</div>
          <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>
            {current
              ? 'Video plays as the attract loop; a tap opens this interactive experience, which idles back to the loop. Runs offline once cached.'
              : 'Off — plain video screen. Set an interactive brand experience the customer can tap into.'}
            {!isLive && ` Saves now, applies when the ${noun} reconnects.`}
            {current && (
              <>
                {' '}
                <a href={current} target="_blank" rel="noopener noreferrer" style={{ color: 'var(--accent, #2563eb)' }}>Preview ↗</a>
              </>
            )}
          </div>
        </div>
        {/* v0.2.5: NOT disabled on an unknown value. It used to be
            `disabled || selectVal === '__custom__'`, which locked the control
            for any URL not in the list — including one whose experience had
            just been deleted. That left the screen stuck on a dead experience
            with no way to change it from the CMS: the one control that could
            fix it disabled itself precisely when it was needed. An unknown
            value is still shown (so you can see what's set), it just no longer
            takes the picker hostage. */}
        <select
          value={selectVal}
          disabled={disabled}
          onChange={(e) => {
            const v = e.target.value;
            if (v === '' || v === '__custom__') { if (v === '') onChange(null); return; }
            // The API already reports an absolute URL on this origin, so it
            // goes to the tablet as-is.
            onChange(v);
          }}
          style={{
            fontSize: 12, padding: '6px 8px', borderRadius: 6,
            border: 'var(--border-strong)', background: 'var(--ink-10)', color: 'var(--ink-1)',
            opacity: disabled ? 0.5 : 1, maxWidth: 200,
          }}>
          <option value="">Off (plain video)</option>
          {experiences.map((e) => (
            <option key={e.id} value={e.url}>
              {e.name}{e.builtin ? '' : ' (uploaded)'}
            </option>
          ))}
          {/* Keep the current value selectable while the list loads, so the
              picker never momentarily reads as though nothing is set. */}
          {expLoading && current !== '' && !known && (
            <option value={current}>{current.split('/').pop()}</option>
          )}
          {/* A URL that isn't in the library: either hand-set, or one whose
              experience has been deleted. Shown so the current state is
              visible and pickable-away-from, and flagged as missing rather
              than "custom" when the library has loaded and doesn't have it. */}
          {selectVal === '__custom__' && (
            <option value="__custom__">
              {'⚠ Not in library: ' + current.split('/').pop()}
            </option>
          )}
        </select>
      </div>
      {current && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginTop: 10 }}>
          <div style={{ flex: 1, fontSize: 11, color: 'var(--ink-4)' }}>
            Where the “Tap to explore” prompt sits over the attract video. Always
            centred horizontally — the screen corners are reserved for the staff
            unlock gesture.
          </div>
          <div style={{
            display: 'inline-flex',
            border: 'var(--border-strong)', borderRadius: 6, overflow: 'hidden',
            opacity: disabled ? 0.5 : 1, flexShrink: 0,
          }}>
            {[{ key: 'top', label: 'Top' }, { key: 'bottom', label: 'Bottom' }].map((p, i) => {
              const selected = pos === p.key;
              return (
                <button
                  key={p.key}
                  disabled={disabled}
                  onClick={() => { if (!selected) onPositionChange(p.key); }}
                  style={{
                    padding: '6px 14px',
                    background: selected ? 'var(--ink-0)' : 'var(--ink-10)',
                    color: selected ? 'var(--on-accent)' : 'var(--ink-2)',
                    fontSize: 12,
                    fontWeight: selected ? 600 : 500,
                    cursor: disabled ? 'not-allowed' : (selected ? 'default' : 'pointer'),
                    borderLeft: i === 0 ? 'none' : '1px solid var(--ink-7)',
                  }}>
                  {p.label}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
};

// Format helpers shared across the panel.
const formatBytes = (n) => {
  if (n == null) return '—';
  if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(1)} GB`;
  if (n >= 1024 ** 2) return `${(n / 1024 ** 2).toFixed(0)} MB`;
  if (n >= 1024)      return `${(n / 1024).toFixed(0)} KB`;
  return `${n} B`;
};
const formatSecondsAgo = (s) => {
  if (s == null) return 'never';
  if (s < 5)   return 'now';
  if (s < 60)  return `${Math.round(s)}s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return `${Math.round(s / 3600)} hr ago`;
};
// How long a PC has been running: "3 days 4 hr", "5 hr 12 min", "8 min".
const formatUptime = (s) => {
  if (s == null) return '—';
  const d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
  if (d) return `${d} day${d === 1 ? '' : 's'} ${h} hr`;
  if (h) return `${h} hr ${m} min`;
  return `${m} min`;
};

// v0.1.74: device-logs viewer. Shows the per-device log stream the server
// already stores (GET /api/logs?deviceId=) and lets the operator request
// the screen's latest FULL buffer on demand (the `sendLogs` command),
// polling a few times so the freshly-uploaded entries appear by themselves.
const LOG_LEVEL_TONE = {
  E: { fg: '#EF4444', bg: 'rgba(239,68,68,0.12)' },
  W: { fg: 'var(--warn)', bg: 'var(--warn-bg)' },
  I: { fg: 'var(--ink-3)', bg: 'var(--ink-8)' },
  D: { fg: 'var(--ink-4)', bg: 'var(--ink-9)' },
};

const LogsModal = ({ deviceId, screenName, isLive, canEdit, onClose }) => {
  const [entries, setEntries] = React.useState(null);   // null = loading
  const [err, setErr] = React.useState(null);
  const [requesting, setRequesting] = React.useState(false);
  const [level, setLevel] = React.useState('all');
  const pollRef = React.useRef(null);

  const load = React.useCallback(async () => {
    try {
      const res = await fetch(`/api/logs?deviceId=${encodeURIComponent(deviceId)}&limit=400`);
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      setEntries(data.entries || []);
      setErr(null);
    } catch (e) { setErr(e.message); setEntries([]); }
  }, [deviceId]);

  React.useEffect(() => { load(); }, [load]);
  React.useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => {
      window.removeEventListener('keydown', onKey);
      if (pollRef.current) clearInterval(pollRef.current);
    };
  }, [onClose]);

  const requestFresh = async () => {
    if (requesting) return;
    setRequesting(true);
    try {
      await sendScreenCommand(deviceId, 'sendLogs');
      showToast(
        isLive
          ? 'Requested — the screen uploads its logs within a few seconds'
          : 'Requested — logs upload when the screen reconnects',
        'ok',
      );
      // Poll a handful of times so the freshly-uploaded buffer shows up
      // without the operator hitting Refresh.
      if (pollRef.current) clearInterval(pollRef.current);
      let tries = 0;
      pollRef.current = setInterval(async () => {
        tries++;
        await load();
        if (tries >= 8) { clearInterval(pollRef.current); pollRef.current = null; }
      }, 2500);
    } catch (e) {
      showToast(`Request failed: ${e.message}`, 'err');
    } finally {
      setRequesting(false);
    }
  };

  const fmtTime = (ms) => {
    if (!ms) return '—';
    try {
      return new Date(ms).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
    } catch { return '—'; }
  };

  const shown = (entries || []).filter((e) => level === 'all' || (e.level || '').toUpperCase() === level);

  return (
    <div onClick={onClose} style={{
      position: 'fixed', inset: 0, zIndex: 40,
      background: 'rgba(9,9,11,0.5)', backdropFilter: 'blur(2px)',
      display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24,
    }}>
      <div onClick={(e) => e.stopPropagation()} style={{
        width: 'min(820px, 94%)', height: 'min(640px, 88%)',
        background: 'var(--ink-10)', border: 'var(--border)', borderRadius: 14,
        display: 'flex', flexDirection: 'column', overflow: 'hidden',
        boxShadow: '0 24px 64px rgba(9,9,11,0.24)',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '12px 16px', borderBottom: 'var(--border)' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>Device logs</div>
            <div style={{ fontSize: 11, color: 'var(--ink-4)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{screenName || deviceId}</div>
          </div>
          <Button variant="secondary" size="sm" icon={<Icon.refresh size={12} />} onClick={load}>Refresh</Button>
          <Button variant="primary" size="sm" icon={<Icon.download size={12} />} disabled={!canEdit || requesting} onClick={requestFresh}
            title="Tells the screen to upload its current full log buffer now">
            {requesting ? 'Requesting…' : 'Request latest'}
          </Button>
          <Button variant="ghost" size="sm" icon={<Icon.close size={14} />} onClick={onClose} />
        </div>
        <div style={{ display: 'flex', gap: 6, padding: '8px 16px', borderBottom: 'var(--border-faint)', alignItems: 'center' }}>
          {['all', 'E', 'W', 'I', 'D'].map((l) => (
            <button key={l} onClick={() => setLevel(l)} style={{
              fontSize: 11, padding: '3px 9px', borderRadius: 999,
              border: level === l ? 'none' : 'var(--border)',
              background: level === l ? 'var(--ink-0)' : 'transparent',
              color: level === l ? 'var(--on-accent)' : 'var(--ink-3)', cursor: 'pointer',
            }}>{l === 'all' ? 'All' : l}</button>
          ))}
          <span style={{ flex: 1 }} />
          <span style={{ fontSize: 11, color: 'var(--ink-4)' }}>{shown.length} {shown.length === 1 ? 'entry' : 'entries'}</span>
        </div>
        <div style={{ flex: 1, overflow: 'auto', padding: '2px 0', fontFamily: 'var(--font-mono)', fontSize: 11.5 }}>
          {entries === null ? (
            <div style={{ padding: 24, textAlign: 'center', color: 'var(--ink-4)' }}>Loading…</div>
          ) : err ? (
            <div style={{ padding: 24, textAlign: 'center', color: '#EF4444' }}>Couldn't load logs: {err}</div>
          ) : shown.length === 0 ? (
            <div style={{ padding: 24, textAlign: 'center', color: 'var(--ink-4)', lineHeight: 1.5 }}>
              No logs stored for this screen yet.
              {canEdit && <><br />Tap <span style={{ color: 'var(--ink-2)' }}>Request latest</span> to pull its current buffer.</>}
            </div>
          ) : shown.map((e, i) => {
            const lv = (e.level || 'I').toUpperCase();
            const tone = LOG_LEVEL_TONE[lv] || LOG_LEVEL_TONE.I;
            return (
              <div key={i} style={{ display: 'flex', gap: 8, padding: '4px 16px', borderBottom: 'var(--border-faint)', alignItems: 'baseline' }}>
                <span className="tnum" style={{ color: 'var(--ink-4)', flexShrink: 0 }}>{fmtTime(e.time)}</span>
                <span style={{ flexShrink: 0, fontSize: 9, fontWeight: 600, color: tone.fg, background: tone.bg, padding: '0 5px', borderRadius: 3 }}>{lv}</span>
                <span style={{ flexShrink: 0, color: 'var(--ink-3)' }}>{e.tag}</span>
                <span style={{ color: 'var(--ink-1)', wordBreak: 'break-word', whiteSpace: 'pre-wrap' }}>
                  {e.message}{e.cause ? ` — ${e.cause}` : ''}
                </span>
              </div>
            );
          })}
        </div>
      </div>
    </div>
  );
};

// LocationCard — v0.1.81. Edit a screen's location (region/city/store/concept)
// from the CMS. The screen code isn't here: it IS the screen's name, edited in
// the page title (renaming updates both), so there's one place to change it. Concept drives splash selection, so this is the
// CMS-side fix for a screen pulling the wrong splash. Saving flags the screen
// locationSetByOperator server-side so the tablet's heartbeat can't overwrite
// it. Cascading selects mirror onboarding (city filtered by region, store by
// city); concept lists the taxonomy (tm:rw pinned first in data.jsx).
const LOC_SELECT_STYLE = {
  width: '100%', height: 32, fontSize: 13, color: 'var(--ink-1)',
  background: 'var(--ink-10)', border: 'var(--border-strong)',
  borderRadius: 2, padding: '0 8px', boxSizing: 'border-box',
};
const LocField = ({ label, hint, children }) => (
  <div style={{ marginBottom: 10 }}>
    <div style={{ fontSize: 11, color: 'var(--ink-4)', marginBottom: 4 }}>{label}</div>
    {children}
    {hint && <div style={{ fontSize: 10.5, color: 'var(--ink-4)', marginTop: 4, lineHeight: 1.4 }}>{hint}</div>}
  </div>
);
// What this screen is (tablet, Android box, TV, PC...). Worked out from what it
// reports; staff can set it here when that's wrong or unknown.
const DeviceTypeCard = ({ screen, canEdit, onSet }) => {
  const saved = screen?.deviceTypeOverride || '';
  const [pick, setPick] = React.useState(null);   // what was just chosen, until the server has it
  React.useEffect(() => { setPick(null); }, [saved]);
  const value = pick != null ? pick : saved;
  const type = deviceTypeOf(value || screen?.deviceTypeDetected);
  const choose = async (id) => {
    setPick(id);
    if (!await onSet(id || null)) setPick(null);
  };
  return (
    <CollapsibleCard title="Device type" summary={type.label}
      defaultOpen={!!screen && !saved && screen.deviceTypeDetected === 'android'}>
      <LocField label="This screen is" hint={type.hint}>
        <select style={LOC_SELECT_STYLE} value={value} disabled={!canEdit}
          onChange={(e) => choose(e.target.value)}>
          <option value="">Automatic ({deviceTypeOf(screen?.deviceTypeDetected).label})</option>
          {DEVICE_TYPES.filter((t) => t.id !== 'android').map((t) => <option key={t.id} value={t.id}>{t.label}</option>)}
        </select>
      </LocField>
    </CollapsibleCard>
  );
};

const LocationCard = ({ location, canEdit, onSave }) => {
  const tax = (typeof LOCATION_TAXONOMY !== 'undefined')
    ? LOCATION_TAXONOMY : { regions: [], cities: [], stores: [], concepts: [] };
  const init = {
    region:     location?.region || '',
    city:       location?.city || '',
    storeId:    location?.storeId || '',
    concept:    location?.concept || '',
  };
  const initKey = JSON.stringify(init);
  const [draft, setDraft] = React.useState(init);
  const [saving, setSaving] = React.useState(false);
  // `baseline` is the location we last seeded/saved from — the reference
  // for both "is the draft dirty?" and "has the server moved on?". Held in
  // a ref so the re-seed effect can read the *current* draft/baseline
  // without a stale closure re-triggering it. We only re-seed from a fresh
  // poll when the operator hasn't touched the form (draft === baseline);
  // an in-progress edit is left alone so a background poll can't wipe it.
  const baselineRef = React.useRef(init);
  const draftRef = React.useRef(draft);
  draftRef.current = draft;
  React.useEffect(() => {
    const clean = JSON.stringify(draftRef.current) === JSON.stringify(baselineRef.current);
    if (clean) {
      baselineRef.current = init;
      setDraft(init);
    }
  }, [initKey]); // eslint-disable-line

  const cities = tax.cities.filter(c => !draft.region || c.region === draft.region);
  const stores = tax.stores.filter(s => !draft.city || s.city === draft.city);

  const set = (patch) => setDraft(d => {
    const next = { ...d, ...patch };
    if (patch.region !== undefined && next.city &&
        !tax.cities.some(c => c.code === next.city && c.region === next.region)) {
      next.city = ''; next.storeId = '';
    }
    if (patch.city !== undefined && next.storeId &&
        !tax.stores.some(s => s.id === next.storeId && s.city === next.city)) {
      next.storeId = '';
    }
    return next;
  });

  // v0.2.15: offices have no concept, so the field is hidden and any old
  // value is cleared when the screen is saved against an office.
  const atOffice = isOfficeStore(draft.storeId);
  // A leftover concept on an office screen counts as unsaved, so Save is
  // offered and clears it.
  const dirty = JSON.stringify(atOffice ? { ...draft, concept: '' } : draft)
    !== JSON.stringify(baselineRef.current);
  const save = async () => {
    setSaving(true);
    try {
      await onSave(atOffice ? { ...draft, concept: '' } : { ...draft });
      // Adopt the just-saved values as the new baseline so the form is no
      // longer "dirty" and Reset returns here — not to stale pre-save
      // values that only disappear once the poll catches up.
      baselineRef.current = atOffice ? { ...draft, concept: '' } : { ...draft };
      if (atOffice) setDraft(baselineRef.current);
    }
    finally { setSaving(false); }
  };

  const summary = [draft.city, atOffice ? 'Office' : draft.concept].filter(Boolean).join(' · ') || 'Not set';
  return (
    <CollapsibleCard title="Location" summary={summary}>
      <LocField label="Region">
        <select style={LOC_SELECT_STYLE} value={draft.region} disabled={!canEdit || saving}
          onChange={e => set({ region: e.target.value })}>
          <option value="">—</option>
          {tax.regions.map(r => <option key={r} value={r}>{r}</option>)}
        </select>
      </LocField>
      <LocField label="City">
        <select style={LOC_SELECT_STYLE} value={draft.city} disabled={!canEdit || saving}
          onChange={e => set({ city: e.target.value })}>
          <option value="">—</option>
          {cities.map(c => <option key={c.code} value={c.code}>{c.code}</option>)}
        </select>
      </LocField>
      <LocField label="Store">
        <select style={LOC_SELECT_STYLE} value={draft.storeId} disabled={!canEdit || saving}
          onChange={e => set({ storeId: e.target.value })}>
          <option value="">—</option>
          {stores.map(s => <option key={s.id} value={s.id}>{s.kind === 'office' ? `${s.name} · Office` : s.name}</option>)}
        </select>
      </LocField>
      {!atOffice && (
        <LocField label="Concept" hint="Sets the splash. A concept with no splash uploaded falls back to the city's default.">
          <select style={LOC_SELECT_STYLE} value={draft.concept} disabled={!canEdit || saving}
            onChange={e => set({ concept: e.target.value })}>
            <option value="">None (use city default)</option>
            {tax.concepts.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </LocField>
      )}
      <div style={{ display: 'flex', gap: 8, marginTop: 4 }}>
        <Button variant="primary" size="sm" disabled={!canEdit || !dirty || saving} onClick={save}>
          {saving ? 'Saving…' : 'Save location'}
        </Button>
        {dirty && !saving && (
          <Button variant="ghost" size="sm" onClick={() => setDraft(baselineRef.current)}>Reset</Button>
        )}
      </div>
    </CollapsibleCard>
  );
};

// EditableTitle — v0.1.81. The screen name in the page header, renamable in
// place. Click the pencil → inline input with Save/Cancel (Enter saves, Esc
// cancels). onSave returns a promise; errors surface as a toast and keep the
// editor open. Falls back to plain text when the operator can't edit (e.g.
// the slot has never registered a tablet).
const EditableTitle = ({ name, editSeed, canEdit, onSave }) => {
  // `name` is what's shown as the title; `editSeed` is what the input
  // pre-fills with when you click the pencil. They differ for a screen that
  // hasn't been renamed yet: the title shows "code · concept" but the editor
  // seeds with just the code, so you edit that rather than the composite.
  const seed = editSeed != null ? editSeed : name;
  const [editing, setEditing] = React.useState(false);
  const [draft, setDraft] = React.useState(seed);
  const [saving, setSaving] = React.useState(false);
  const inputRef = React.useRef(null);

  React.useEffect(() => { if (!editing) setDraft(seed); }, [seed, editing]);
  React.useEffect(() => {
    if (editing && inputRef.current) { inputRef.current.focus(); inputRef.current.select(); }
  }, [editing]);

  const cancel = () => { setEditing(false); setDraft(seed); };
  const commit = async () => {
    const next = (draft || '').trim();
    if (!next || next === name) { cancel(); return; }
    setSaving(true);
    try {
      await onSave(next);
      setEditing(false);
    } catch (e) {
      showToast(`Rename failed: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };

  if (!editing) {
    return (
      <span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>
        <span>{name}</span>
        {canEdit && (
          <button
            onClick={() => setEditing(true)}
            title="Rename screen (this is also its screen code)"
            style={{
              display: 'inline-flex', alignItems: 'center', justifyContent: 'center',
              width: 24, height: 24, borderRadius: 4, color: 'var(--ink-4)',
              cursor: 'pointer', background: 'transparent', border: 'none',
            }}>
            <Icon.edit size={13} />
          </button>
        )}
      </span>
    );
  }
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
      <input
        ref={inputRef}
        value={draft}
        disabled={saving}
        maxLength={40}
        onChange={(e) => setDraft(e.target.value)}
        onKeyDown={(e) => {
          if (e.key === 'Enter') { e.preventDefault(); commit(); }
          if (e.key === 'Escape') { e.preventDefault(); cancel(); }
        }}
        style={{
          fontFamily: 'var(--font-display)', fontSize: 16, fontWeight: 600,
          color: 'var(--ink-0)', background: 'var(--ink-10)',
          border: 'var(--border-strong)', borderRadius: 4, padding: '4px 8px',
          outline: 'none', minWidth: 160, maxWidth: 320,
        }}
      />
      <Button variant="primary" size="sm" icon={<Icon.check size={12} />} disabled={saving} onClick={commit}>
        {saving ? 'Saving…' : 'Save'}
      </Button>
      <Button variant="secondary" size="sm" disabled={saving} onClick={cancel}>Cancel</Button>
    </span>
  );
};

const ScreenDetail = ({ onOpenSync, storeId, screenId }) => {
  const vp = useViewport();
  const live = useLiveScreens();
  // The screenId in the URL is the tablet's deviceId. Look it up directly.
  const lastKnown = (live.screens || []).find((s) => s.deviceId === screenId) || null;
  // v0.1.60: split "online" (recently heartbeated — status pill stays
  // green) from "live" (currently polling — commands will land on the
  // next cycle without a long queue). Old servers don't emit `live`;
  // fall back to `online` so this code keeps working pre-upgrade.
  const isOnline = !!lastKnown?.online;
  const isLive = lastKnown?.live != null ? !!lastKnown.live : isOnline;
  const liveScreen = isOnline ? lastKnown : null;
  const hasHistory = !!lastKnown;
  // What to call it ("this TV", "the box"), and whether it's the website
  // rather than an app: a Samsung TV, a PC or a browser.
  const noun = deviceTypeOf(lastKnown?.deviceType).noun;
  const isWeb = lastKnown?.appFlavor === 'web';
  // The line under its name. A PC and a browser report their type as their
  // model ("Windows PC (Chromium 158)"), so don't say it twice.
  const modelDetail = lastKnown?.windows?.edition
    || String(lastKnown?.deviceModel || '').replace(/^(?:Windows PC|Web browser) \((.+)\)$/, '$1');

  // allStores() includes CMS-added stores and offices; MOCK_STORES alone
  // made their breadcrumb fall back to the first built-in store.
  const store = allStores().find(s => s.id === storeId) || MOCK_STORES[0];
  // Build a screen-row from the live record, or stub a placeholder when the
  // tablet has been removed from the registry entirely (URL still old).
  const screen = lastKnown
    ? liveScreenToRow(lastKnown)
    : { id: screenId, name: 'Screen not found', orient: 'landscape' };

  // v0.1.81: optimistic rename. The live-screens poll lags a rename by a few
  // seconds, so we show the new name immediately and clear the override once
  // the server's polled value catches up. `renameBaseline` records the polled
  // name at the moment we renamed; if the poll later returns anything other
  // than that baseline the server has moved on (our rename applied, or another
  // operator / a tablet re-register changed it), so we drop the override
  // instead of pinning the stale value forever.
  const [nameOverride, setNameOverride] = React.useState(null);
  const renameBaselineRef = React.useRef(null);
  const displayName = nameOverride || screen.name;
  React.useEffect(() => {
    if (nameOverride && screen.name !== renameBaselineRef.current) setNameOverride(null);
  }, [screen.name, nameOverride]);

  // The server persists `currentItems` per deviceId regardless of whether the
  // tablet is currently online — that's what the tablet picks up next poll.
  // Use it for offline screens too so the CMS shows the queued playlist.
  const playlist = hasHistory ? (lastKnown.currentItems || []) : [];
  // "Now playing" only makes sense when the tablet is actually online.
  // During a content test the screen is playing the test clip, not the list;
  // during an event it's playing the event.
  const current = isLive
    ? ((lastKnown?.previewRemainingSec > 0 && lastKnown?.previewItems?.[0])
       || lastKnown?.event?.items?.[0]
       || playlist[0])
    : null;
  const totalDurationSec = playlist.reduce((a, v) => a + (v.durationSec || 15), 0);
  // Which of them are cached on the screen. The Android app skips the rest.
  const cacheSum = playlistCache(lastKnown);
  const firstPlaying = playlist.findIndex((v) => typeof v.url === 'string' && v.url.trim()
    && (isWeb || (videoCache(lastKnown, v)?.state || 'cached') === 'cached'));
  // v0.2.x: which playlist items are too heavy for the older screens. Prefer the
  // library record (carries the scanned dims + heavy flag) and fall back to the
  // pushed item itself. isHeavy is a global from data.jsx.
  const heavyInPlaylist = playlist
    .map(it => (window.MOCK_VIDEOS || []).find(x => x.id === it.id) || it)
    .filter(isHeavy);

  // Status panel values. We use lastKnown (registry record, online or not) so
  // the device info stays visible after a disconnect — only Health and Last
  // seen change. Pre-registration slots fall through to the "—" placeholders.
  const statusValues = hasHistory ? {
    health:        isLive
      ? { label: 'Online', tone: 'ok' }
      : { label: 'Offline', tone: 'err' },
    lastSeen:      formatSecondsAgo(lastKnown.secondsSinceHeartbeat),
    device:        lastKnown.deviceModel || '—',
    tier:          lastKnown.tier || (lastKnown.ramMb ? `${lastKnown.ramMb >= 3000 ? '1080p' : '720p'} (${(lastKnown.ramMb / 1024).toFixed(1)}GB RAM)` : '—'),
    // As mounted: the tablet reports the panel's own way up and doesn't know
    // about a 90/270 display rotation, so swap it here (matches the server).
    orientation:   lastKnown.orientation
      ? (() => {
          const o = lastKnown.orientation.toLowerCase().startsWith('port') ? 'Portrait' : 'Landscape';
          const rot = Number(lastKnown.rotation) || 0;
          if (rot !== 90 && rot !== 270) return o;
          return `${o === 'Portrait' ? 'Landscape' : 'Portrait'} (rotated ${rot}°)`;
        })()
      : '—',
    storage:       lastKnown.cacheBytes != null
      ? `${formatBytes(lastKnown.cacheBytes)} cached`
      : '—',
    free:          lastKnown.freeStorageBytes != null ? formatBytes(lastKnown.freeStorageBytes) : '—',
    // Web players name their version "web-1.3.2", so no "v" in front.
    appVersion:    lastKnown.appVersion
      ? (String(lastKnown.appVersion).startsWith('web-') ? lastKnown.appVersion : `v${lastKnown.appVersion}`)
      : '—',
    revision:      `rev ${lastKnown.currentRevision || 0}`,
    // v0.2.16: reported by v0.2.16+ players — "—" until the screen updates.
    android:       lastKnown.androidVersion
      ? `Android ${lastKnown.androidVersion}${lastKnown.androidSdk ? ` · API ${lastKnown.androidSdk}` : ''}`
      : '—',
    webView:       webViewLabel(lastKnown) || '—',
    network:       networkStatus(lastKnown),
    // A PC running tm:rw Screens for Windows reports these instead of
    // Android and WebView. Uptime only while it's checking in.
    pc:            lastKnown.windows ? {
      edition: lastKnown.windows.edition || '—',
      // Flight sticks and gamepads. Null when the app doesn't report them.
      controllers: Array.isArray(lastKnown.windows.controllers)
        ? (lastKnown.windows.controllers.join(', ') || 'None plugged in') : null,
      gpu:     lastKnown.windows.gpu || '—',
      app:     `v${lastKnown.windows.app}`,
      uptime:  isLive && lastKnown.windows.uptimeSec != null
        ? formatUptime(lastKnown.windows.uptimeSec + (lastKnown.secondsSinceHeartbeat || 0))
        : '—',
    } : null,
    // v0.2.22: only screens that can finish an update unattended get
    // automatic (overnight) updates.
    autoUpdate:    lastKnown.autoUpdate === 'on'
      ? { label: 'On', tone: 'ok' }
      : lastKnown.autoUpdate === 'off'
        ? { label: 'Off: turn on in Device admin', tone: 'warn' }
        : { label: `Off: needs v${lastKnown.autoUpdateMinApp || '0.2.22'}`, tone: 'warn' },
  } : {
    // Truly never-registered slot — keep the original "pending" copy.
    health: { label: 'Offline', tone: 'err' },
    lastSeen: 'never',
    device: 'Pending registration',
    tier: '—', orientation: screen.orient || '—',
    storage: '—', free: '—', appVersion: '—', revision: '—',
    android: '—', webView: '—', network: { label: '—' }, pc: null,
    autoUpdate: { label: '—' },
  };

  // Any tablet that has ever registered has a deviceId on the server, even
  // if it's currently offline. The server's command queue + per-screen
  // playlist state are both keyed on deviceId, so we can dispatch
  // edits/commands and the tablet picks them up next time it polls.
  const targetDeviceId = lastKnown?.deviceId || null;
  const canEdit = !!targetDeviceId;

  const [busy, setBusy] = React.useState(null);
  const handleRename = async (next) => {
    if (!targetDeviceId) throw new Error('Nothing is registered for this screen yet');
    // Capture the name the poll is currently reporting so the effect above
    // knows when the server has moved past it.
    renameBaselineRef.current = screen.name;
    await setScreenName(targetDeviceId, next);
    setNameOverride(next);
    showToast(`Renamed to “${next}”`, 'ok');
  };
  const handleSetLocation = async (fields) => {
    if (!targetDeviceId) { showToast('Nothing is registered for this screen yet', 'err'); return; }
    try {
      await setScreenLocation(targetDeviceId, fields);
      showToast(
        isLive ? 'Location updated. The splash refreshes on the next poll.'
               : `Location saved. Applies when the ${noun} reconnects.`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };
  const handleSetDeviceType = async (id) => {
    if (!targetDeviceId) return false;
    try {
      await setDeviceType([targetDeviceId], id);
      showToast(`Device type: ${deviceTypeOf(id || lastKnown?.deviceTypeDetected).label}`, 'ok');
      return true;
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
      return false;
    }
  };
  // `ask` starts the question ("Clear the cache on" this TV?), `label` is the
  // short name for the message after.
  const handleCommand = async (command, ask, label = ask) => {
    if (!targetDeviceId) {
      showToast('Nothing is registered for this screen yet', 'err');
      return;
    }
    // v0.1.57: unregister is now a server-side delete. The confirm
    // copy + success toast are tailored to that — there's no "queued"
    // step to wait through.
    const isUnregister = command === 'unregister';
    const note = isUnregister
      ? `Unregister ${liveScreen?.name || 'this screen'}?\n\nThis removes it from the CMS immediately. ` +
        `If it's still online it goes back to setup the next time it checks in.`
      : `${ask} this ${noun}?`
        + (command === 'reboot' && isWeb && !lastKnown?.windows
            ? `\n\nA website can't restart the ${noun} itself, so this reloads the player.` : '')
        + (isLive ? '' : `\n\nIt's offline, so this runs when it reconnects.`);
    if (!confirm(note)) return;
    setBusy(command);
    try {
      await sendScreenCommand(targetDeviceId, command);
      if (isUnregister) {
        showToast(`Removed ${liveScreen?.name || 'screen'} from the CMS`, 'ok');
        // Navigate back to the store view — this screen is gone.
        setTimeout(() => navigate(`/screens/${storeId}`), 600);
        return;
      }
      showToast(
        isLive
          ? `${label} sent. The ${noun} picks it up when it next checks in.`
          : `${label} queued. Runs when the ${noun} reconnects.`,
        'ok',
      );
    } catch (e) {
      showToast(`Command failed: ${e.message}`, 'err');
    } finally {
      setBusy(null);
    }
  };

  const handleMixSplashToggle = async (next) => {
    if (!targetDeviceId) return;
    try {
      await setMixSplash(targetDeviceId, next);
      showToast(
        isLive
          ? (next ? 'Splash mixed into playlist' : 'Splash removed from playlist')
          : (next ? 'Splash will mix on next reconnect' : 'Splash will be removed on next reconnect'),
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  const handleAudioToggle = async (next) => {
    if (!targetDeviceId) return;
    try {
      await setScreenAudio(targetDeviceId, next);
      showToast(
        isLive
          ? (next ? 'Audio enabled — all videos play with sound' : 'Audio muted — only library-flagged videos play sound')
          : (next ? 'Audio will turn on next reconnect' : 'Audio will mute on next reconnect'),
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  const handleProductCardToggle = async (next) => {
    if (!targetDeviceId) return;
    try {
      await setScreenProductCard(targetDeviceId, next);
      showToast(
        isLive
          ? (next ? 'Product info card on' : 'Product info card off')
          : `Product card will turn ${next ? 'on' : 'off'} when the ${noun} reconnects`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.2.8: physical-mount display rotation (0/90/180/270).
  const handleSetRotation = async (deg) => {
    if (!targetDeviceId) return;
    try {
      await setScreenRotation(targetDeviceId, deg);
      showToast(
        isLive
          ? (deg === 0 ? 'Display rotation cleared' : `Display rotated ${deg}°`)
          : (deg === 0 ? `Rotation will clear when the ${noun} reconnects` : `Rotation (${deg}°) will apply when the ${noun} reconnects`),
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.2.16: playlist vs web page. Resolves true on success so the card can
  // clear its masked URL field (and keep it on failure for a retry).
  const handleSetContentMode = async (patch) => {
    if (!targetDeviceId) return false;
    const wasWeb = lastKnown?.contentMode === 'web';
    const later = isLive ? '' : ' when the screen reconnects';
    try {
      const res = await setScreenContentMode(targetDeviceId, patch);
      showToast(
        patch.mode === 'web'
          ? (wasWeb ? 'Web page settings saved' : `Switching to web page (${res.webHost})${later}`)
          : (wasWeb ? `Switching back to the playlist${later}` : 'Saved'),
        'ok',
      );
      return true;
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
      return false;
    }
  };

  // Content card "Reload page": the same refresh command as "Refresh now",
  // which the player answers in web page mode by reloading the page.
  const handleReloadWebPage = async () => {
    if (!targetDeviceId) return;
    try {
      await sendScreenCommand(targetDeviceId, 'refresh');
      const mode = hasHistory ? lastKnown.pollMode : 'normal';
      const eta = { fast: '~10 s', normal: '~60 s', slow: '~10 min' }[mode] || '~60 s';
      showToast(
        isLive
          ? `Page reload queued — the screen picks it up in ${eta}`
          : 'Page reload queued — runs when the screen reconnects',
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.1.98: show/hide the customer-facing "next video" control.
  const handleTapNextToggle = async (next) => {
    if (!targetDeviceId) return;
    try {
      await setScreenTapNext(targetDeviceId, next);
      showToast(
        isLive
          ? (next ? 'Next-video button on' : 'Next-video button off')
          : `Next-video button will ${next ? 'show' : 'hide'} when the ${noun} reconnects`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.2.0: show/hide the slim playback progress bar on the video.
  const handleProgressBarToggle = async (next) => {
    if (!targetDeviceId) return;
    try {
      await setScreenProgressBar(targetDeviceId, next);
      showToast(
        isLive
          ? (next ? 'Progress bar on' : 'Progress bar off')
          : `Progress bar will ${next ? 'show' : 'hide'} when the ${noun} reconnects`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.1.95: move the attract prompt without touching the experience URL
  // (the endpoint takes partial updates).
  const handleExperiencePosition = async (pos) => {
    if (!targetDeviceId) return;
    try {
      await setScreenExperience(targetDeviceId, { promptPosition: pos });
      showToast(
        isLive ? `Prompt moved to the ${pos}` : `Prompt will move to the ${pos} when the ${noun} reconnects`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // v0.1.92: point this screen at a guided brand experience, or clear it.
  const handleSetExperience = async (url) => {
    if (!targetDeviceId) return;
    try {
      await setScreenExperience(targetDeviceId, { experienceUrl: url || null });
      showToast(
        url
          ? (isLive ? `Guided experience set. The ${noun} downloads it, then shows it.` : `Guided experience set. Applies when the ${noun} reconnects.`)
          : (isLive ? 'Guided experience cleared. Back to video.' : `Guided experience cleared. Applies when the ${noun} reconnects.`),
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  const handlePollModeChange = async (mode) => {
    if (!targetDeviceId) return;
    try {
      await setScreenPollMode(targetDeviceId, mode);
      const label = { fast: 'Fast (10 s)', normal: 'Normal (60 s)', slow: 'Slow (5 min)' }[mode] || mode;
      showToast(
        isLive
          ? `Poll mode → ${label}`
          : `Poll mode will switch to ${label} on reconnect`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  const handleRefreshNow = async () => {
    if (!targetDeviceId) return;
    try {
      await sendScreenCommand(targetDeviceId, 'refresh');
      // ETA depends on current poll mode — be honest about how long
      // the tablet might take to pick up the refresh command.
      const mode = hasHistory ? lastKnown.pollMode : 'normal';
      const eta = { fast: '~10 s', normal: '~60 s', slow: '~10 min' }[mode] || '~60 s';
      showToast(
        isLive
          ? `Refresh queued. The ${noun} picks it up in ${eta}.`
          : `Refresh queued. Runs when the ${noun} reconnects.`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  // Fire the calibration overlay on every group member (or just this
  // screen if it's solo). Targets the group when there is one — falls
  // back to the deviceId so the staff can eye-check a single tablet
  // against their own watch. 60-second window: long enough to walk to
  // each screen, short enough that the overlay doesn't get stuck if
  // the staff forgets to dismiss it (it auto-hides on the tablet
  // when correctedNow() passes the cutoff).
  // Push a new HDMI mode override. `modeId` is an int from the
  // screen's supportedModes list, or null to clear (== auto). The
  // tablet re-validates against its supportedModes before touching
  // the window, so a stale modeId here can't lock the box into
  // something it can't render.
  const handleSetDisplayMode = async (modeId) => {
    if (!targetDeviceId) return;
    try {
      await setScreenDisplayMode(targetDeviceId, modeId);
      // Build a readable label for the toast — works even when the
      // tablet's most recent supportedModes hasn't been re-fetched
      // (it sticks around in lastKnown until the next heartbeat).
      const modes = lastKnown?.supportedModes || [];
      const m = modeId == null ? null : modes.find(x => x.id === modeId);
      const label = !m
        ? `Auto (let the ${noun} decide)`
        : `${m.w}×${m.h}${m.hz ? ` @ ${Math.round(m.hz)}Hz` : ''}`;
      showToast(
        isLive ? `Resolution → ${label}` : `Resolution will switch to ${label} on reconnect`,
        'ok',
      );
    } catch (e) {
      showToast(`Failed: ${e.message}`, 'err');
    }
  };

  const handleClearAll = async () => {
    if (!targetDeviceId) return;
    const len = playlist.length;
    if (len === 0) return;
    const where = groupSize > 1 ? `all ${groupSize} screens in ${syncGroupLabel(inGroup)}` : screen.name;
    const note = isLive
      ? `Remove all ${len} video${len === 1 ? '' : 's'} from ${where}? ${groupSize > 1 ? 'They' : 'The screen'} will fall back to the splash loop.`
      : `Clear the playlist for ${where}? The screen is offline, so the change runs when it reconnects.`;
    if (!confirm(note)) return;
    try {
      const res = await setScreenPlaylist(targetDeviceId, [], 'replace');
      showToast(
        isLive ? syncPushToast(res, `Cleared ${groupSize > 1 ? 'the playlist' : screen.name}`)
          : `Cleared ${groupSize > 1 ? syncPushToast(res, 'the playlist') : screen.name} — applies on reconnect`,
        'ok',
      );
    } catch (e) {
      showToast(`Clear failed: ${e.message}`, 'err');
    }
  };

  const [addOpen, setAddOpen] = React.useState(false);
  const [testOpen, setTestOpen] = React.useState(false);
  const [endingTest, setEndingTest] = React.useState(false);
  // A content test is running when the server reports time left on it. The
  // server keeps `currentItems` as the real playlist during a test, so the
  // list below stays correct; this just drives the banner.
  const testRemainingSec = lastKnown?.previewRemainingSec || 0;
  // v0.2.18: an event holding this screen. The server reports the screen's
  // own playlist as currentItems and the event's content in event.items.
  const runningEvent = lastKnown?.event || null;
  const testItems = testRemainingSec > 0 ? (lastKnown?.previewItems || []) : [];
  const handleEndTest = async () => {
    setEndingTest(true);
    try {
      await endPreviewOnScreen(targetDeviceId);
      showToast(`${displayName} is back on its playlist`, 'ok');
    } catch (e) {
      showToast(`Couldn't end the test: ${e.message}`, 'err');
    } finally {
      setEndingTest(false);
    }
  };
  const [previewVideo, setPreviewVideo] = React.useState(null);
  // v0.1.74: device-logs viewer modal.
  const [logsOpen, setLogsOpen] = React.useState(false);
  // Drag-to-reorder state. dragIndex = the row being dragged; overIndex =
  // the row currently being hovered (drop indicator renders above it).
  const [dragIndex, setDragIndex] = React.useState(null);
  const [overIndex, setOverIndex] = React.useState(null);
  const auth = useAuth();
  const user = auth.user || { permissions: [] };
  const canPush = can(user, 'screens.push');
  const canCommand = can(user, 'screens.command');
  const inGroup = targetDeviceId ? syncEffectiveGroup(lastKnown || {}) : null;
  const groupSize = inGroup ? (live.screens || []).filter((x) => syncEffectiveGroup(x) === inGroup).length : 0;

  const handleReorder = async (from, to) => {
    if (from === to || from == null || to == null || !canEdit) return;
    const next = [...playlist];
    const [moved] = next.splice(from, 1);
    // When dragging downward and dropping onto a row, the row's "above"
    // marker points at index `to` in the original list; after removing the
    // dragged row, the destination index shifts left by 1 if from < to.
    const insertAt = from < to ? to - 1 : to;
    next.splice(insertAt, 0, moved);
    try {
      const res = await setScreenPlaylist(targetDeviceId, next, 'replace');
      showToast(
        isLive ? syncPushToast(res, `Reordered "${moved.title}"`) : `Reordered "${moved.title}" — applies on reconnect`,
        'ok',
      );
    } catch (e) {
      showToast(`Reorder failed: ${e.message}`, 'err');
    }
  };

  // The push payload uses `url`; the PreviewModal expects `mediaUrl`. Normalise
  // when opening so the same modal works from the library and from here.
  const openPreview = (item) => {
    if (!item?.url && !item?.mediaUrl) return;
    setPreviewVideo({
      ...item,
      mediaUrl: item.mediaUrl || item.url,
    });
  };

  return (
    <AppShell current="screens">
      <PageHeader
        crumbs={[
          { label: 'Screens', href: '/screens' },
          { label: store.name, href: `/screens/${store.id}` },
          displayName,
        ]}
        title={<EditableTitle
          name={displayName}
          editSeed={(nameOverride || screen.nameSetByOperator) ? displayName : (screen.screenCode || displayName)}
          canEdit={canEdit}
          onSave={handleRename}
        />}
        subtitle={hasHistory && (
          <>
            <DeviceTypeTag id={lastKnown.deviceType} size={13} style={{ fontSize: 12, verticalAlign: 'bottom' }} />
            {modelDetail && ` · ${modelDetail}`}
          </>
        )}
        actions={
          <>
            <Button variant="secondary" size="sm" icon={<Icon.play size={12} />}
              disabled={!canEdit || busy === 'restartPlayer'}
              onClick={() => handleCommand('restartPlayer', 'Restart the player on', 'Restart')}>
              {busy === 'restartPlayer' ? 'Restarting…' : 'Restart player'}
            </Button>
            <Button variant="secondary" size="sm" icon={<Icon.refresh size={12} />}
              disabled={!canEdit || busy === 'reboot'}
              onClick={() => handleCommand('reboot', 'Reboot')}>
              {busy === 'reboot' ? 'Rebooting…' : 'Reboot'}
            </Button>
            <Button variant="secondary" size="sm" icon={<Icon.download size={12} />}
              disabled={!canEdit || busy === 'update'}
              onClick={() => handleCommand('update', 'Update')}>
              {busy === 'update' ? 'Updating…' : 'Update'}
            </Button>
            <Button variant="secondary" size="sm" icon={<Icon.trash size={12} />}
              disabled={!canEdit || busy === 'clearCache'}
              onClick={() => handleCommand('clearCache', 'Clear the cache on', 'Clear cache')}>
              {busy === 'clearCache' ? 'Clearing…' : 'Clear cache'}
            </Button>
            <Button variant="danger" size="sm" icon={<Icon.close size={12} />}
              disabled={!canEdit || busy === 'unregister'}
              onClick={() => handleCommand('unregister', 'Unregister')}>
              {busy === 'unregister' ? 'Unregistering…' : 'Unregister'}
            </Button>
          </>
        }
      />
      {addOpen && canEdit && (
        <AddContentModal
          targetDeviceId={targetDeviceId}
          targetName={displayName}
          onClose={() => setAddOpen(false)}
        />
      )}
      {testOpen && canEdit && (
        <TestOnScreenModal deviceId={targetDeviceId} onClose={() => setTestOpen(false)} />
      )}
      <PreviewModal video={previewVideo} onClose={() => setPreviewVideo(null)} />
      <div style={{
        flex: 1, overflow: 'auto',
        padding: vp.isCompact ? '16px 14px 32px' : '20px 24px 40px',
      }}>
        <div style={{
          display: 'grid',
          // Two-column (main playlist + status/config rail) on tablet and
          // up so the controls fit one page; single stacked column only on
          // phones. v0.1.76: tablet moved from stacked → two-column now that
          // the rail collapses to short rows. Rail narrows a touch on tablet.
          // minmax(0, …) instead of 1fr so the flexible track can shrink
          // below its content's min-content — without this a long playlist
          // title forced the column (and the whole page) wider than a phone
          // viewport, clipping everything on the right edge.
          gridTemplateColumns: vp.tier === 'mobile' ? 'minmax(0, 1fr)' : (vp.tier === 'tablet' ? 'minmax(0, 1fr) 260px' : 'minmax(0, 1fr) 300px'),
          gap: vp.tier === 'mobile' ? 16 : 20, alignItems: 'start',
        }}>
          {/* Main column */}
          <div style={{ minWidth: 0 }}>
            {lastKnown && <PcRefusedBanner screen={lastKnown} />}
            {/* Now playing preview */}
            <div style={{ marginBottom: 22 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
                {/* v0.1.60: three states. Live = polling actively right
                    now; Online = recently heartbeated, expected back
                    soon; Offline = past the online threshold. The dot
                    pulses only while live so the page reads "active"
                    at a glance. */}
                <StatusDot status={isOnline ? 'online' : 'offline'} pulse={isLive} />
                <span style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-2)' }}>
                  {isLive && current ? 'Now playing'
                   : isLive            ? 'Connected, idle'
                   : isOnline && current ? 'Last seen playing'
                   : isOnline           ? 'Online'
                   : 'Offline'}
                </span>
                <span style={{ fontSize: 11, color: 'var(--ink-4)' }}>· last seen {statusValues.lastSeen}</span>
              </div>
              {/* v0.1.76: removed the 16:9 "now playing" preview box — it
                  was an old content preview that duplicated the library's
                  preview and pushed the real controls below the fold. The
                  live-status line above is kept as the at-a-glance state. */}
            </div>

            {/* Playlist */}
            <div>
              {hasHistory && <SyncPlaylistBanner screen={lastKnown} screens={live.screens || []} />}
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', marginBottom: 10 }}>
                <div style={{ flex: 1, minWidth: 140 }}>
                  <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 8, fontSize: 14, fontWeight: 500, color: 'var(--ink-1)' }}>
                    Playlist
                    {cacheSum && (
                      <Chip tone={cacheSum.missing ? 'err' : cacheSum.loading ? 'info' : 'ok'}>
                        {cacheSum.cached === cacheSum.total
                          ? <><Icon.check size={11} /> {cacheSum.total === 1 ? 'Cached' : 'All cached'}</>
                          : `${cacheSum.cached} of ${cacheSum.total} cached`}
                      </Chip>
                    )}
                  </div>
                  <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>
                    {playlist.length} video{playlist.length === 1 ? '' : 's'}
                    {totalDurationSec > 0 && ` · ${totalDurationSec}s loop`}
                    {isLive && ` · revision ${liveScreen.currentRevision || 0}`}
                  </div>
                </div>
                <Button
                  variant="secondary" size="sm" icon={<Icon.refresh size={12} />}
                  disabled={!canEdit}
                  onClick={handleRefreshNow}
                  title={`Tells the ${noun} to check in now. Useful in Slow mode, when you want a push to land sooner.`}>
                  Refresh now
                </Button>
                <Button
                  variant="secondary" size="sm" icon={<Icon.trash size={12} />}
                  disabled={!canEdit || playlist.length === 0}
                  onClick={handleClearAll}>
                  Clear all
                </Button>
                <Button
                  variant="secondary" size="sm" icon={<Icon.plus size={12} />}
                  disabled={!canEdit}
                  onClick={() => canEdit && setAddOpen(true)}>
                  Add content
                </Button>
                <Button
                  variant="secondary" size="sm" icon={<Icon.play size={11} />}
                  disabled={!canEdit || !isLive || !!runningEvent}
                  onClick={() => canEdit && isLive && !runningEvent && setTestOpen(true)}
                  title={runningEvent
                    ? 'An event is running on this screen. Test once it ends.'
                    : isLive
                      ? 'Play a clip here for a minute or two, then go back to this playlist'
                      : 'Available once the screen reconnects.'}>
                  Test content
                </Button>
              </div>
              {runningEvent && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8, borderRadius: 8,
                  border: '1px solid var(--accent-signal, var(--warn))', background: 'var(--ink-9)',
                  display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
                  fontSize: 11.5, color: 'var(--ink-2)', lineHeight: 1.45,
                }}>
                  <span style={{
                    width: 7, height: 7, borderRadius: '50%', flexShrink: 0,
                    background: 'var(--accent-signal, var(--warn))',
                    animation: 'sidebar-live-pulse 1.6s ease-in-out infinite',
                  }} />
                  <span style={{ flex: 1, minWidth: 180 }}>
                    <span style={{ fontWeight: 600, color: 'var(--ink-1)' }}>
                      Event "{runningEvent.name || 'Event'}" is on this screen
                      {runningEvent.endAt ? <> until {new Date(runningEvent.endAt).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })}</> : null}.
                    </span>{' '}
                    The list below is this screen's own playlist. Changes you make here are saved and play when the event ends.
                  </span>
                  <Button variant="secondary" size="sm" onClick={() => navigate('/events')}>
                    Open Events
                  </Button>
                </div>
              )}
              {testRemainingSec > 0 && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8, borderRadius: 8,
                  border: '1px solid var(--accent)', background: 'var(--ink-9)',
                  display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap',
                  fontSize: 11.5, color: 'var(--ink-2)', lineHeight: 1.45,
                }}>
                  <span style={{
                    width: 7, height: 7, borderRadius: '50%', background: 'var(--accent)', flexShrink: 0,
                    animation: 'sidebar-live-pulse 1.6s ease-in-out infinite',
                  }} />
                  <span style={{ flex: 1, minWidth: 180 }}>
                    <span style={{ fontWeight: 600, color: 'var(--ink-1)' }}>Test running.</span>{' '}
                    {testItems.length > 0
                      ? <>Playing {testItems.map((v) => `"${v.title || v.id}"`).join(', ')}. </>
                      : null}
                    Back to this playlist in <span className="tnum">{testOnScreenClock(testRemainingSec)}</span>.
                    Any edit here ends the test first.
                  </span>
                  <Button variant="secondary" size="sm" disabled={!canEdit || endingTest} onClick={handleEndTest}>
                    {endingTest ? 'Ending…' : 'End test now'}
                  </Button>
                </div>
              )}
              {!isLive && hasHistory && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8,
                  border: 'var(--border)', borderRadius: 8,
                  background: 'var(--ink-9)',
                  display: 'flex', alignItems: 'center', gap: 8,
                  fontSize: 11.5, color: 'var(--ink-3)',
                }}>
                  <Icon.warning size={13} />
                  <span>Screen offline. Edits are saved and apply when the {noun} reconnects.</span>
                </div>
              )}
              {/* v0.2.x: heavy-video warning. Amber, mirrors the SyncPicker
                  conflict panel. Shows which items won't play on the older
                  retail boxes (4K / above 1080p / oversized). */}
              {/* v0.2.16: web page mode — the playlist is kept, just not shown. */}
              {lastKnown?.contentMode === 'web' && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8, borderRadius: 8,
                  border: 'var(--border)', fontSize: 11.5,
                  color: 'var(--ink-3)', lineHeight: 1.45,
                }}>
                  <span style={{ fontWeight: 600, color: 'var(--ink-1)' }}>
                    Showing a web page ({lastKnown.webHost || 'no URL'}).
                  </span>{' '}
                  This playlist is kept and comes back when you switch the screen to Playlist in the Content card.
                </div>
              )}
              {/* Videos that should be playing here and aren't, because the
                  screen hasn't managed to store them. */}
              {isLive && !isWeb && lastKnown?.contentMode !== 'web' && !runningEvent && testRemainingSec <= 0 && cacheSum?.missing > 0 && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8, borderRadius: 8,
                  background: 'var(--err-bg)', display: 'flex',
                  alignItems: 'flex-start', gap: 8, fontSize: 11.5,
                  color: 'var(--err)', lineHeight: 1.45,
                }}>
                  <span style={{ marginTop: 1, flexShrink: 0 }}><Icon.warning size={13} /></span>
                  <span>
                    <span style={{ fontWeight: 600 }}>
                      {cacheSum.missing === cacheSum.total
                        ? (cacheSum.total === 1 ? "This video isn't" : 'None of these videos are')
                        : `${cacheSum.missing} video${cacheSum.missing === 1 ? " isn't" : "s aren't"}`} cached on this {noun}, so {cacheSum.missing === 1 ? "it isn't" : "they aren't"} playing.
                    </span>{' '}
                    {cacheSum.why === 'space'
                      ? `It has ${formatBytes(lastKnown.freeStorageBytes)} free and needs more than ${formatBytes(CACHE_MIN_FREE_BYTES)} before it downloads anything. Free up space on the ${noun}.`
                      : cacheSum.why === 'heavy'
                        ? `${cacheSum.missing === 1 ? "It's" : "They're"} too heavy for this ${noun}. Re-encode to 1080p in the content library.`
                        : `The ${noun} keeps trying to download ${cacheSum.missing === 1 ? 'it' : 'them'}. If this doesn't clear, check its Wi-Fi.`}
                  </span>
                </div>
              )}
              {heavyInPlaylist.length > 0 && cacheSum?.why !== 'heavy' && (
                <div style={{
                  padding: '10px 12px', marginBottom: 8, borderRadius: 8,
                  background: 'var(--warn-bg)', display: 'flex',
                  alignItems: 'flex-start', gap: 8, fontSize: 11.5,
                  color: 'var(--warn)', lineHeight: 1.45,
                }}>
                  <span style={{ marginTop: 1, flexShrink: 0 }}><Icon.warning size={13} /></span>
                  <span>
                    <span style={{ fontWeight: 600 }}>
                      {heavyInPlaylist.length} video{heavyInPlaylist.length === 1 ? '' : 's'} may not play on this screen.
                    </span>{' '}
                    {heavyInPlaylist.map(v => v.title).join(', ')} — too high-resolution or too large for the older retail boxes. Re-encode to 1080p in the content library.
                  </span>
                </div>
              )}
              {playlist.length === 0 ? (
                <div style={{ padding: '24px', border: 'var(--border)', borderRadius: 8, textAlign: 'center', color: 'var(--ink-4)', fontSize: 12 }}>
                  Playlist is empty. Push from the content library.
                </div>
              ) : (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {playlist.map((v, i) => (
                    <PlaylistItem
                      key={v.id || i} v={v} i={i} isCurrent={isLive && testRemainingSec <= 0 && !runningEvent
                        && i === firstPlaying}
                      cache={videoCache(lastKnown, v)} noun={noun} isWeb={isWeb}
                      onPreview={() => openPreview(v)}
                      draggable={canEdit}
                      isDragging={dragIndex === i}
                      isDropTargetAbove={overIndex === i && dragIndex !== null && dragIndex !== i}
                      onDragStart={(e) => {
                        if (!canEdit) return;
                        setDragIndex(i);
                        // Required for Firefox to start a drag.
                        try { e.dataTransfer.setData('text/plain', String(i)); } catch (_) {}
                        e.dataTransfer.effectAllowed = 'move';
                      }}
                      onDragOver={(e) => {
                        if (dragIndex == null) return;
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (overIndex !== i) setOverIndex(i);
                      }}
                      onDragLeave={() => {
                        if (overIndex === i) setOverIndex(null);
                      }}
                      onDrop={(e) => {
                        e.preventDefault();
                        const from = dragIndex;
                        const to = i;
                        setDragIndex(null);
                        setOverIndex(null);
                        handleReorder(from, to);
                      }}
                      onDragEnd={() => { setDragIndex(null); setOverIndex(null); }}
                      onRemove={canEdit ? async () => {
                        try {
                          const next = playlist.filter((x, idx) => idx !== i);
                          const res = await setScreenPlaylist(targetDeviceId, next, 'replace');
                          // The server also strips any other videos with no
                          // file when it saves, so say so.
                          const alsoGone = (res?.skipped || []).length;
                          const extra = alsoGone ? ` (and ${alsoGone} with no video file)` : '';
                          showToast(
                            isLive ? syncPushToast(res, `Removed "${v.title}"${extra}`) : `Removed "${v.title}"${extra} — applies on reconnect`,
                            'ok',
                          );
                        } catch (e) {
                          showToast(`Remove failed: ${e.message}`, 'err');
                        }
                      } : null}
                    />
                  ))}
                  {/* Trailing drop zone — lets a drag target the very end of the
                      list. Per-row drops only insert *above* a row, so without
                      this you couldn't move an item to the bottom. Uses the
                      sentinel overIndex === playlist.length to show its marker;
                      handleReorder(from, playlist.length) resolves to the last
                      slot (insertAt = playlist.length - 1 since from < length). */}
                  {canEdit && dragIndex !== null && (
                    <div
                      onDragOver={(e) => {
                        e.preventDefault();
                        e.dataTransfer.dropEffect = 'move';
                        if (overIndex !== playlist.length) setOverIndex(playlist.length);
                      }}
                      onDragLeave={() => {
                        if (overIndex === playlist.length) setOverIndex(null);
                      }}
                      onDrop={(e) => {
                        e.preventDefault();
                        const from = dragIndex;
                        setDragIndex(null);
                        setOverIndex(null);
                        handleReorder(from, playlist.length);
                      }}
                      style={{
                        height: 28,
                        borderRadius: 8,
                        boxShadow: overIndex === playlist.length ? 'inset 0 2px 0 0 var(--ink-1)' : 'none',
                        transition: 'box-shadow .08s',
                      }}
                    />
                  )}
                </div>
              )}
            </div>
          </div>

          {/* Right sidebar */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, minWidth: 0 }}>
            <CollapsibleCard title="Status" summary={`${statusValues.health.label} · ${statusValues.lastSeen}`}>
              <div>
                <StatusLine label="Health" value={
                  <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                    <StatusDot status={isLive ? 'online' : 'offline'} /> {statusValues.health.label}
                  </span>
                } tone={statusValues.health.tone} />
                <StatusLine label="Last seen" value={statusValues.lastSeen} mono />
                <StatusLine label="Model" value={statusValues.device} />
                {!isWeb && <StatusLine label="Tier" value={statusValues.tier} mono />}
                <StatusLine label="Orientation" value={statusValues.orientation} />
                <StatusLine label="Cache" value={statusValues.storage} mono />
                {!isWeb && <StatusLine label="Free disk" value={statusValues.free} mono />}
                {statusValues.pc && <StatusLine label="Windows app" value={statusValues.pc.app} mono />}
                <StatusLine label={isWeb ? 'Web player' : 'App version'} value={statusValues.appVersion} mono />
                <StatusLine label="Auto-update" value={statusValues.autoUpdate.label} tone={statusValues.autoUpdate.tone} />
                {statusValues.pc ? (
                  <>
                    <StatusLine label="Windows" value={statusValues.pc.edition} />
                    <StatusLine label="Graphics" value={statusValues.pc.gpu} />
                    {statusValues.pc.controllers && <StatusLine label="Controllers" value={statusValues.pc.controllers} />}
                    <StatusLine label="Up for" value={statusValues.pc.uptime} mono />
                  </>
                ) : !isWeb && (
                  <>
                    <StatusLine label="Android" value={statusValues.android} mono />
                    <StatusLine label="WebView" value={statusValues.webView} mono />
                    <StatusLine label="Connection" value={statusValues.network.label} tone={statusValues.network.tone} mono />
                  </>
                )}
                <StatusLine label="Playlist" value={statusValues.revision} mono />
              </div>
            </CollapsibleCard>

            {/* In-store Windows PCs: remote console (PcConsole.jsx). Owner and
                Super Admins only; the server checks the same permission. */}
            {lastKnown?.windows && targetDeviceId && can(user, 'console.use') && (
              <PcConsoleCard deviceId={targetDeviceId} screenName={liveScreen?.name || lastKnown?.name} />
            )}

            {hasHistory && (
              <DeviceTypeCard screen={lastKnown} canEdit={canEdit && canPush} onSet={handleSetDeviceType} />
            )}

            {/* v0.2.16: playlist vs web page (one live URL full screen).
                The web player (TVs, PCs, browsers) can't show one, so it's
                left out there, unless it's already on and needs undoing.
                Keyed on the mode so it remounts once the screen record
                loads (or the mode changes) and defaultOpen re-evaluates:
                open on a web screen, collapsed on a playlist one. */}
            {!(isWeb && lastKnown.contentMode !== 'web') && <ContentModeCard
              key={lastKnown?.contentMode || 'pending'}
              screen={lastKnown}
              canEdit={canEdit}
              isLive={isLive}
              onSave={handleSetContentMode}
              onReload={handleReloadWebPage}
            />}

            {/* v0.1.81: edit region/city/store/concept/screen code from the
                CMS. Concept drives the splash, so this is where you fix a
                screen pulling the wrong one (overrides the tablet). */}
            <LocationCard
              location={lastKnown?.location}
              canEdit={canEdit}
              onSave={handleSetLocation}
            />

            {/* Splash mix toggle — only meaningful when live.
                v0.1.33: locked off when the screen is in a sync group.
                The server forces mixSplash=false in /api/state for any
                screen with a syncGroup (the splash's extra duration
                breaks the loop math), so flipping it here would just
                bounce back on the next poll. Greyed out + explainer. */}
            {(() => {
              const inGroup = hasHistory && !!lastKnown.syncGroup;
              const audioOn = hasHistory ? !!lastKnown.audioOn : false;
              const pm = hasHistory ? (lastKnown.pollMode || 'normal') : 'normal';
              return (
                <CollapsibleCard title="Display & playback" summary={`${audioOn ? 'Audio on' : 'Muted'} · ${pm} poll`}>
                  {/* The web player (TVs, PCs, browsers) has no splash mix,
                      product card, next button, progress bar or guided
                      experience, so those rows are left out there. */}
                  {!isWeb && <ToggleRow
                    label="Mix splash with playlist"
                    sub={inGroup
                      ? `Disabled — screen is in sync group '${lastKnown.syncGroup}'. Mix splash breaks the group's loop math; leave the group to enable.`
                      : (canEdit
                          ? (isLive
                              ? 'Plays the bundled splash between videos. Default on.'
                              : `Plays the bundled splash between videos. Saves now, applies when the ${noun} reconnects.`)
                          : 'Plays the bundled splash between videos. Default on.')}
                    value={inGroup ? false : (hasHistory ? !!lastKnown.mixSplash : true)}
                    onChange={handleMixSplashToggle}
                    disabled={!canEdit || inGroup}
                  />}
              <ToggleRow
                label="Audio"
                sub={canEdit
                  ? (isLive
                    ? 'Off (default): muted; videos can opt in via the Content Library. On: every video plays with sound.'
                    : `Off (default): muted; videos can opt in via the Content Library. On: every video plays with sound. Applies when the ${noun} reconnects.`)
                  : 'Off by default; videos can opt in via the Content Library.'}
                value={hasHistory ? !!lastKnown.audioOn : false}
                onChange={handleAudioToggle}
                disabled={!canEdit}
              />
              {!isWeb && <ToggleRow
                label="Product info card"
                sub={canEdit
                  ? (isLive
                    ? 'Shows a tappable price + description card over the video, for products that have tm:rw price/description data.'
                    : `Shows a price + description card over the video. Applies when the ${noun} reconnects.`)
                  : 'Shows a price + description card over the video for products with tm:rw data.'}
                value={hasHistory ? !!lastKnown.productCard : false}
                onChange={handleProductCardToggle}
                disabled={!canEdit}
              />}
              {/* v0.1.98: locked off in a sync group — the server forces it
                  false for members, because one screen skipping ahead would
                  visibly break the lockstep the group exists for. Same
                  greyed-out-and-explain pattern as Mix splash above. */}
              {!isWeb && (() => {
                const inGroup = hasHistory && !!lastKnown.syncGroup;
                return (
                  <ToggleRow
                    label="Next-video button"
                    sub={inGroup
                      ? `Disabled — screen is in sync group '${lastKnown.syncGroup}'. Skipping one screen would break the group's timing. Leave the group to use it.`
                      : (canEdit
                        ? (isLive
                          ? 'Shows a tappable “Next ›” on the screen so a customer can skip to the next video.'
                          : `Shows a tappable “Next ›” on the screen. Applies when the ${noun} reconnects.`)
                        : 'Lets a customer skip to the next video from the screen.')}
                    value={hasHistory ? (!!lastKnown.tapNext && !inGroup) : false}
                    onChange={handleTapNextToggle}
                    disabled={!canEdit || inGroup}
                  />
                );
              })()}
              {/* v0.2.0: sits directly under Next-video because the two are the
                  screen's customer-facing playback chrome — but it's an
                  independent flag, and deliberately NOT sync-group-locked the
                  way Next-video is: the bar doesn't drive playback, and group
                  members share a position, so their bars agree. */}
              {!isWeb && <ToggleRow
                label="Progress bar"
                sub={canEdit
                  ? (isLive
                    ? 'Shows a slim bar along the bottom of the video with how far through it is.'
                    : `Shows a slim bar along the bottom of the video. Applies when the ${noun} reconnects.`)
                  : 'Shows how far through the current video the screen is.'}
                value={hasHistory ? !!lastKnown.progressBar : false}
                onChange={handleProgressBarToggle}
                disabled={!canEdit}
              />}
              {!isWeb && <ExperienceRow
                value={hasHistory ? (lastKnown.experienceUrl || '') : ''}
                onChange={handleSetExperience}
                position={hasHistory ? (lastKnown.experiencePromptPos || 'top') : 'top'}
                onPositionChange={handleExperiencePosition}
                disabled={!canEdit}
                isLive={isLive}
                noun={noun}
              />}
              <PollModeRow
                value={hasHistory ? (lastKnown.pollMode || 'normal') : 'normal'}
                onChange={handlePollModeChange}
                disabled={!canEdit}
                isLive={isLive}
                noun={noun}
              />
            </CollapsibleCard>
              );
            })()}

            {/* Sync group: a summary card; "Manage" opens the group's panel. */}
            {hasHistory && (
              <SyncGroupCard
                screen={lastKnown}
                screens={live.screens || []}
                canPush={canPush && canEdit}
                canCommand={canCommand}
              />
            )}

            {/* HDMI mode override. Auto-hides on screens whose tablet
                hasn't reported supportedModes yet (older app version,
                or a device whose Display API doesn't expose them). */}
            {hasHistory && (
              <DisplayResolutionCard
                screen={lastKnown}
                onSetMode={handleSetDisplayMode}
                canEdit={canEdit}
                isLive={isLive}
              />
            )}

            {/* v0.2.8: physical-mount display rotation. Always available (no
                tablet-capability gate like resolution) — it's a pure output
                transform. */}
            {hasHistory && (
              <DisplayRotationCard
                screen={lastKnown}
                onSetRotation={handleSetRotation}
                canEdit={canEdit}
                isLive={isLive}
              />
            )}

            {/* v0.1.74: device logs — request the tablet's latest log
                buffer on demand + read what it's already shipped. The web
                player doesn't send any. */}
            {!isWeb && <Card padding={14}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Device logs</div>
                  <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>
                    Read recent logs, or pull this screen's latest buffer for troubleshooting.
                  </div>
                </div>
                <Button variant="secondary" size="sm" icon={<Icon.list size={12} />}
                  disabled={!targetDeviceId}
                  onClick={() => setLogsOpen(true)}>
                  View logs
                </Button>
              </div>
            </Card>}

            {/* v0.1.76: the Restart player / Reboot / Update / Clear cache /
                Unregister commands live in the page header as plain buttons,
                so the rail no longer carries a "More actions" card. Each
                still confirms (and, when offline, queues) via handleCommand. */}
            {canEdit && !isLive && (
              <div style={{ fontSize: 11, color: 'var(--ink-4)', padding: '0 2px' }}>
                Screen offline. The buttons at the top run when the {noun} reconnects.
              </div>
            )}
          </div>
        </div>
      </div>
      {logsOpen && (
        <LogsModal
          deviceId={targetDeviceId}
          screenName={liveScreen?.name || lastKnown?.name}
          isLive={isLive}
          canEdit={canEdit}
          onClose={() => setLogsOpen(false)}
        />
      )}
    </AppShell>
  );
};

Object.assign(window, { ScreenDetail });
