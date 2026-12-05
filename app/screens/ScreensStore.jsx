/* eslint-disable */
// Screens — store view. Grid of screen cards with health + currently playing.

// v0.2.22: flag screens that won't get automatic (overnight) updates — the
// accessibility setting is off, or the player is too old to finish one alone.
const AutoUpdateFlag = ({ s }) => {
  if (s.autoUpdate === 'on') return null;
  const why = s.autoUpdate === 'off'
    ? 'The auto-update accessibility setting is off on this tablet. Turn it on in Device admin.'
    : `This player can't finish an update by itself. Update it to v${s.autoUpdateMinApp || '0.2.22'} or later from the CMS.`;
  return (
    <span title={`No automatic updates. ${why}`} style={{ flexShrink: 0 }}>
      <Chip tone="warn">Auto-update off</Chip>
    </span>
  );
};

// Store sleep (05/12/2026): an asleep screen is online but showing black.
const dotStatus = (s) => (s.status === 'warn' ? 'warn' : s.status === 'offline' ? 'offline'
  : s.status === 'updating' ? 'updating' : s.asleep ? 'asleep' : 'online');

const ScreenCard = ({ s, selected, onToggle, onOpen }) => {
  const [hover, setHover] = React.useState(false);
  const statusLabel = s.asleep && s.status === 'online' ? 'Asleep'
    : { online: 'Online', offline: 'Offline', warn: 'Needs attention', updating: 'Updating' }[s.status];
  const handleClick = (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey) { onToggle && onToggle(); return; }
    onOpen && onOpen();
  };
  return (
    <div onClick={handleClick}
      onContextMenu={(e) => { e.preventDefault(); onToggle && onToggle(); }}
      onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}
      style={{
        border: selected ? '1.5px solid var(--ink-1)' : 'var(--border)',
        borderRadius: 10, padding: 10, cursor: 'pointer',
        background: 'var(--ink-10)',
        transform: hover && !selected ? 'translateY(-1px)' : 'none',
        transition: 'transform .12s, border-color .12s',
      }}>
      <div style={{ position: 'relative', marginBottom: 10 }}>
        {/* Always render the card thumbnail at 16:9 so the grid stays
            visually consistent regardless of physical device orientation.
            Portrait devices are still indicated by the device icon badge
            at the top-right of this card. */}
        {s.playing ? (
          <Thumbnail title={s.playing} brand={s.brand} aspect="16/9" size="sm" />
        ) : (
          <div className="placeholder-tile" style={{ aspectRatio: '16/9', borderRadius: 8, display: 'flex', alignItems: 'center', justifyContent: 'center' }}>
            <span style={{ fontSize: 11, color: 'var(--ink-4)' }}>No content</span>
          </div>
        )}
        {s.status === 'updating' && (
          <div style={{ position: 'absolute', inset: 0, background: 'rgba(9,9,11,0.55)', borderRadius: 8, display: 'flex', flexDirection: 'column', alignItems: 'center', justifyContent: 'center', gap: 6, color: '#fff' }}>
            <Icon.sync size={16} />
            <span style={{ fontSize: 11, fontWeight: 500 }} className="tnum">Updating · {s.progress}%</span>
          </div>
        )}
        <div style={{ position: 'absolute', top: 8, right: 8, display: 'flex', gap: 4 }}>
          {s.appVersion && (
            <div className="tnum" title="App version" style={{ background: 'rgba(9,9,11,0.55)', color: '#fff', borderRadius: 4, padding: '2px 6px', fontSize: 10, display: 'inline-flex', alignItems: 'center' }}>
              v{s.appVersion}
            </div>
          )}
          <div style={{ background: 'rgba(9,9,11,0.55)', color: '#fff', borderRadius: 4, padding: '2px 6px', fontSize: 10, display: 'inline-flex', alignItems: 'center', gap: 4 }}>
            {s.orient === 'portrait' ? <Icon.device size={10} /> : <Icon.deviceLand size={10} />}
            <span>{s.tier}</span>
          </div>
        </div>
      </div>
      <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginBottom: 4 }}>
        <StatusDot status={dotStatus(s)} />
        <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{s.name}</span>
        <AutoUpdateFlag s={s} />
      </div>
      <div style={{ fontSize: 11, color: 'var(--ink-4)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {s.asleep ? 'Asleep' : s.playing ? `Playing · ${s.playing}` : statusLabel}
        {s.status !== 'online' && s.status !== 'updating' && ` · ${s.lastSeen}`}
      </div>
      {/* v0.1.81: concept shown as its own line (removed from the name). */}
      {s.concept && (
        <div style={{ fontSize: 10.5, color: 'var(--ink-4)', marginTop: 3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {s.concept}
        </div>
      )}
    </div>
  );
};

// Just the screens that live in this store, filtered straight off the live
// registry. Returns an empty array when no tablet has registered there yet.
const useScreensInStore = (storeId) => {
  const fleet = useFleet();
  return React.useMemo(
    () => fleet.filter(s => !storeId || s.storeId === storeId),
    [storeId, fleet],
  );
};

// Roll up status counts so the store header reflects reality.
const rollupStore = (screens) => {
  const total = screens.length;
  const online = screens.filter(s => s.status === 'online' && !s.asleep).length;
  const asleep = screens.filter(s => s.status === 'online' && s.asleep).length;
  const warn = screens.filter(s => s.status === 'warn').length;
  const offline = screens.filter(s => s.status === 'offline').length;
  return { total, online, asleep, warn, offline };
};

// v0.1.56: row layout for the new default list view. Same data as
// ScreenCard, presented as a dense table-style row so an operator
// can scan 20+ screens without scrolling through a sparse grid.
const ScreenRow = ({ s, selected, onToggle, onOpen }) => {
  const statusLabel = s.asleep && s.status === 'online' ? 'Asleep'
    : { online: 'Online', offline: 'Offline', warn: 'Needs attention', updating: `Updating ${s.progress || 0}%` }[s.status] || s.status;
  const handleClick = (e) => {
    if (e.metaKey || e.ctrlKey || e.shiftKey) { onToggle && onToggle(); return; }
    onOpen && onOpen();
  };
  return (
    <button onClick={handleClick}
      onContextMenu={(e) => { e.preventDefault(); onToggle && onToggle(); }}
      style={{
        display: 'flex', alignItems: 'center', gap: 12, width: '100%',
        padding: '12px 16px', textAlign: 'left', cursor: 'pointer',
        background: selected ? 'var(--ink-9)' : 'transparent',
        borderBottom: 'var(--border-faint)',
        borderLeft: selected ? '2px solid var(--ink-1)' : '2px solid transparent',
      }}>
      <StatusDot status={dotStatus(s)} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
          <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', minWidth: 0 }}>
            {s.name}
          </span>
          <AutoUpdateFlag s={s} />
        </div>
        <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {s.asleep ? 'Asleep' : s.playing ? `Playing · ${s.playing}` : statusLabel}
          {s.status !== 'online' && s.status !== 'updating' && s.lastSeen ? ` · ${s.lastSeen}` : ''}
        </div>
      </div>
      {/* v0.1.81: concept as its own column (no longer glued onto the name). */}
      <span className="scr-mobile-hide" title="Concept" style={{ fontSize: 11, color: 'var(--ink-3)', width: 96, textAlign: 'right', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
        {s.concept || '—'}
      </span>
      <div className="scr-mobile-hide" style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11, color: 'var(--ink-4)' }}>
        {s.orient === 'portrait' ? <Icon.device size={11} /> : <Icon.deviceLand size={11} />}
        <span className="tnum">{s.tier}</span>
      </div>
      {/* v0.1.81: app version per screen, so you can spot which boxes are
          behind without opening each one. '—' until the tablet has checked in. */}
      <span className="tnum scr-mobile-hide" title="App version"
        style={{ fontSize: 11, color: 'var(--ink-3)', width: 52, textAlign: 'right' }}>
        {s.appVersion ? `v${s.appVersion}` : '—'}
      </span>
      <span className="tnum scr-mobile-hide" style={{ fontSize: 11, color: 'var(--ink-3)', width: 70, textAlign: 'right' }}>{s.brand || '—'}</span>
      <Icon.chevR size={13} />
    </button>
  );
};

// ─────────────────────────────────────────────────────────────
// Store sleep (05/12/2026). Opening hours per store; screens go black 30 min
// after closing and wake 30 min before opening. A tap wakes one screen; this
// card wakes or sleeps the whole store. Times are the store's own.
// ─────────────────────────────────────────────────────────────
const SLEEP_DAYS = [['mon', 'Mon'], ['tue', 'Tue'], ['wed', 'Wed'], ['thu', 'Thu'], ['fri', 'Fri'], ['sat', 'Sat'], ['sun', 'Sun']];

const sleepFmt = (ms, tz) => {
  if (!ms) return '';
  const d = new Date(ms);
  const zone = tz || undefined;
  const day = (x) => new Intl.DateTimeFormat('en-CA', { timeZone: zone }).format(x);
  const time = new Intl.DateTimeFormat('en-GB', { timeZone: zone, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).format(d);
  if (day(d) === day(new Date())) return time;
  if (day(d) === day(new Date(Date.now() + 864e5))) return `tomorrow ${time}`;
  const wd = new Intl.DateTimeFormat('en-GB', { timeZone: zone, weekday: 'short', day: 'numeric', month: 'short' }).format(d);
  return `${wd} ${time}`;
};

// "Mon-Sat 10:00-20:00 · Sun 12:00-18:00" from the week table.
const sleepWeekSummary = (week) => {
  const label = (h) => (h ? `${h.open}-${h.close}` : 'closed');
  const runs = [];
  SLEEP_DAYS.forEach(([k, name]) => {
    const l = label((week || {})[k]);
    const last = runs[runs.length - 1];
    if (last && last.l === l) last.to = name; else runs.push({ from: name, to: name, l });
  });
  return runs.map(r => `${r.from === r.to ? r.from : `${r.from}-${r.to}`} ${r.l}`).join(' · ');
};

const emptyWeek = () => Object.fromEntries(SLEEP_DAYS.map(([k]) => [k, { open: '10:00', close: '20:00' }]));

const StoreSleepCard = ({ store, screens, canEdit, isMobile }) => {
  const [data, setData] = React.useState(null);      // this store's /api/store-sleep entry
  const [meta, setMeta] = React.useState(null);      // defaults + wake choices
  const [busy, setBusy] = React.useState(false);
  const [ask, setAsk] = React.useState(null);        // 'wake' | 'sleep' while choosing
  const [draft, setDraft] = React.useState(null);    // hours being edited
  const [err, setErrRaw] = React.useState('');
  const setErr = (m) => setErrRaw(m ? m.charAt(0).toUpperCase() + m.slice(1) : '');

  const load = React.useCallback(() => {
    apiGet('/api/store-sleep').then((j) => {
      if (!j || !j.stores) return;
      setData(j.stores[store.id] || {});
      setMeta(j);
    }).catch(() => {});
  }, [store.id]);
  React.useEffect(() => {
    load();
    const t = setInterval(load, 60000);
    return () => clearInterval(t);
  }, [load]);

  if (!data || !meta) return null;
  const tz = data.tz;
  const st = data.state;
  const ov = data.override;
  const browserTz = (() => { try { return Intl.DateTimeFormat().resolvedOptions().timeZone; } catch { return tz; } })();
  const zoneNote = tz && browserTz !== tz ? ` (${store.city} time)` : '';
  const hasHours = data.week && Object.values(data.week).some(Boolean);

  let line;
  if (!tz) line = "This store's city has no time zone yet, so its screens can't sleep.";
  else if (!data.enabled || !st) line = hasHours ? 'Sleep is off. Screens stay on.' : 'No hours set. Screens stay on.';
  else if (st.asleep && st.reason === 'sleep') line = `Put to sleep${ov && ov.by ? ` by ${ov.by}` : ''}. Wakes ${sleepFmt(st.untilMs, tz)}${zoneNote}.`;
  else if (st.asleep) line = `Asleep. Wakes ${sleepFmt(st.untilMs, tz)}${zoneNote}.`;
  else if (st.reason === 'wake') line = `Woken${ov && ov.by ? ` by ${ov.by}` : ''} until ${sleepFmt(st.untilMs, tz)}${zoneNote}.`;
  else line = `Awake. Sleeps ${sleepFmt(st.untilMs, tz)}${zoneNote}.`;

  // Screens that won't follow the schedule, so nobody expects them to go dark.
  const active = !!(data.enabled && st);
  const never = screens.filter(s => s.neverSleep).length;
  const old = screens.filter(s => !s.neverSleep && s.status !== 'offline' && !s.sleepSupport).length;
  const notes = [];
  if (active && never) notes.push(`${never} never sleep${never === 1 ? 's' : ''}`);
  if (active && old) notes.push(`${old} stay${old === 1 ? 's' : ''} awake (old player)`);

  const act = async (body) => {
    setBusy(true); setErr('');
    const r = await apiPost('/api/store-sleep/override', { storeId: store.id, ...body });
    setBusy(false); setAsk(null);
    if (!r.ok) { setErr((r.data && r.data.detail) || `Failed (${r.status})`); return; }
    setData(r.data.store || {});
    showToast(body.action === 'wake' ? 'Store woken' : body.action === 'sleep' ? 'Store asleep' : 'Back on schedule', 'ok');
  };

  const startEdit = () => {
    setErr(''); setAsk(null);
    setDraft({
      enabled: hasHours ? !!data.enabled : true,
      week: hasHours ? { ...data.week } : emptyWeek(),
      dates: Object.entries(data.dates || {}).map(([d, h]) => ({ date: d, closed: !!h.closed, open: h.open || '10:00', close: h.close || '20:00' })),
      sleepAfterMin: data.sleepAfterMin != null ? data.sleepAfterMin : meta.defaults.sleepAfterMin,
      wakeBeforeMin: data.wakeBeforeMin != null ? data.wakeBeforeMin : meta.defaults.wakeBeforeMin,
    });
  };

  const save = async () => {
    setBusy(true); setErr('');
    const dates = {};
    draft.dates.filter(x => x.date).forEach(x => { dates[x.date] = x.closed ? { closed: true } : { open: x.open, close: x.close }; });
    const r = await apiPost('/api/store-sleep', {
      storeId: store.id, enabled: draft.enabled, week: draft.week, dates,
      sleepAfterMin: Number(draft.sleepAfterMin), wakeBeforeMin: Number(draft.wakeBeforeMin),
    });
    setBusy(false);
    if (!r.ok) { setErr((r.data && r.data.detail) || `Save failed (${r.status})`); return; }
    setData(r.data.store || {});
    setDraft(null);
    showToast('Store hours saved', 'ok');
  };

  const timeIn = (value, onChange, disabled) => (
    <input type="time" value={value || ''} disabled={disabled} onChange={(e) => onChange(e.target.value)}
      style={{ height: 28, fontSize: 12, padding: '0 6px', border: 'var(--border-strong)', borderRadius: 2, background: 'var(--ink-10)', color: 'var(--ink-1)', opacity: disabled ? 0.4 : 1 }} />
  );
  const minIn = (value, onChange) => (
    <input type="number" min="0" max="240" step="5" value={value} onChange={(e) => onChange(e.target.value)}
      style={{ width: 56, height: 28, fontSize: 12, padding: '0 6px', border: 'var(--border-strong)', borderRadius: 2, background: 'var(--ink-10)', color: 'var(--ink-1)' }} />
  );
  const small = { fontSize: 12, color: 'var(--ink-3)' };

  return (
    <div style={{ border: 'var(--border)', borderRadius: 12, background: 'var(--ink-10)', padding: isMobile ? 12 : 16, marginBottom: 18 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
        {active && <StatusDot status={st.asleep ? 'asleep' : 'online'} />}
        <div style={{ flex: 1, minWidth: 200 }}>
          <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>Store hours and sleep</div>
          <div style={{ fontSize: 12, color: 'var(--ink-3)', marginTop: 2 }}>{line}</div>
          {hasHours && !draft && (
            <div className="tnum" style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 3 }}>
              {sleepWeekSummary(data.week)}
              {Object.keys(data.dates || {}).length > 0 && ` · ${Object.keys(data.dates).length} one-off date${Object.keys(data.dates).length === 1 ? '' : 's'}`}
            </div>
          )}
          {notes.length > 0 && <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 3 }}>{notes.join(' · ')}</div>}
        </div>
        {canEdit && !draft && (
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
            {ask === 'wake' ? (
              <>
                <span style={small}>Wake for</span>
                {(meta.wakeChoicesMin || [60, 240]).map(m => (
                  <Button key={m} size="sm" disabled={busy} onClick={() => act({ action: 'wake', minutes: m })}>{m % 60 === 0 ? `${m / 60} hour${m === 60 ? '' : 's'}` : `${m} min`}</Button>
                ))}
                <Button size="sm" disabled={busy} onClick={() => act({ action: 'wake', untilClosing: true })}>Until next closing</Button>
                <Button size="sm" variant="ghost" onClick={() => setAsk(null)}>Cancel</Button>
              </>
            ) : ask === 'sleep' ? (
              <>
                <span style={small}>Sleep every screen until the next opening?</span>
                <Button size="sm" variant="danger" disabled={busy} onClick={() => act({ action: 'sleep' })}>Sleep now</Button>
                <Button size="sm" variant="ghost" onClick={() => setAsk(null)}>Cancel</Button>
              </>
            ) : (
              <>
                {active && st.asleep && <Button size="sm" disabled={busy} onClick={() => setAsk('wake')}>Wake store</Button>}
                {active && !st.asleep && <Button size="sm" disabled={busy} onClick={() => setAsk('sleep')}>Sleep now</Button>}
                {active && ov && <Button size="sm" disabled={busy} onClick={() => act({ action: 'resume' })}>Resume schedule</Button>}
                {tz && <Button size="sm" variant="ghost" onClick={startEdit}>{hasHours ? 'Edit hours' : 'Set hours'}</Button>}
              </>
            )}
          </div>
        )}
      </div>

      {draft && (
        <div style={{ marginTop: 14, borderTop: 'var(--border-faint)', paddingTop: 14 }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 12, color: 'var(--ink-1)', marginBottom: 12, cursor: 'pointer' }}>
            <input type="checkbox" checked={draft.enabled} onChange={(e) => setDraft({ ...draft, enabled: e.target.checked })} />
            Screens sleep outside these hours
          </label>
          <div style={{ display: 'grid', gridTemplateColumns: 'auto auto auto auto', gap: '6px 10px', alignItems: 'center', justifyContent: 'start', marginBottom: 14 }}>
            <span /><span style={small}>Opens</span><span style={small}>Closes</span><span />
            {SLEEP_DAYS.map(([k, name]) => {
              const h = draft.week[k];
              const setDay = (v) => setDraft({ ...draft, week: { ...draft.week, [k]: v } });
              return (
                <React.Fragment key={k}>
                  <span style={{ fontSize: 12, color: 'var(--ink-1)', width: 34 }}>{name}</span>
                  {timeIn(h && h.open, (v) => setDay({ ...(h || {}), open: v }), !h)}
                  {timeIn(h && h.close, (v) => setDay({ ...(h || {}), close: v }), !h)}
                  <label style={{ ...small, display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                    <input type="checkbox" checked={!h} onChange={(e) => setDay(e.target.checked ? null : { open: '10:00', close: '20:00' })} />
                    Closed
                  </label>
                </React.Fragment>
              );
            })}
          </div>

          <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>One-off dates</div>
          <div style={{ ...small, marginBottom: 8 }}>Bank holidays, late nights and closures. These replace the weekly hours on that day.</div>
          {draft.dates.map((x, i) => {
            const setRow = (v) => setDraft({ ...draft, dates: draft.dates.map((y, j) => (j === i ? { ...y, ...v } : y)) });
            return (
              <div key={i} style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6, flexWrap: 'wrap' }}>
                <input type="date" value={x.date} onChange={(e) => setRow({ date: e.target.value })}
                  style={{ height: 28, fontSize: 12, padding: '0 6px', border: 'var(--border-strong)', borderRadius: 2, background: 'var(--ink-10)', color: 'var(--ink-1)' }} />
                {timeIn(x.open, (v) => setRow({ open: v }), x.closed)}
                {timeIn(x.close, (v) => setRow({ close: v }), x.closed)}
                <label style={{ ...small, display: 'flex', alignItems: 'center', gap: 4, cursor: 'pointer' }}>
                  <input type="checkbox" checked={x.closed} onChange={(e) => setRow({ closed: e.target.checked })} />
                  Closed
                </label>
                <Button size="sm" variant="ghost" onClick={() => setDraft({ ...draft, dates: draft.dates.filter((_, j) => j !== i) })}>Remove</Button>
              </div>
            );
          })}
          <Button size="sm" variant="ghost" onClick={() => setDraft({ ...draft, dates: [...draft.dates, { date: '', closed: true, open: '10:00', close: '20:00' }] })}>Add date</Button>

          <div style={{ display: 'flex', gap: 16, flexWrap: 'wrap', alignItems: 'center', marginTop: 14, ...small }}>
            <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>Sleep {minIn(draft.sleepAfterMin, (v) => setDraft({ ...draft, sleepAfterMin: v }))} min after closing</span>
            <span style={{ display: 'flex', alignItems: 'center', gap: 6 }}>Wake {minIn(draft.wakeBeforeMin, (v) => setDraft({ ...draft, wakeBeforeMin: v }))} min before opening</span>
          </div>
          <div style={{ ...small, marginTop: 8 }}>A close at or before the opening time means after midnight. Times are {store.city} time.</div>

          <div style={{ display: 'flex', gap: 8, marginTop: 14 }}>
            <Button size="sm" variant="primary" disabled={busy} onClick={save}>{busy ? 'Saving…' : 'Save hours'}</Button>
            <Button size="sm" variant="ghost" disabled={busy} onClick={() => { setDraft(null); setErr(''); }}>Cancel</Button>
          </div>
        </div>
      )}
      {err && <div style={{ fontSize: 12, color: 'var(--err)', marginTop: 10 }}>{err}</div>}
    </div>
  );
};

const ScreensStoreView = ({ storeId }) => {
  const stores = allStores();
  const baseStore = stores.find(s => s.id === storeId) || stores[0];
  const screens = useScreensInStore(baseStore.id);
  const live = useLiveScreens();
  const fleetLoading = !!live.loading;
  const counts = rollupStore(screens);
  const store = { ...baseStore, ...counts };
  const [selected, setSelected] = React.useState(new Set());
  const toggle = (id) => { const n = new Set(selected); n.has(id) ? n.delete(id) : n.add(id); setSelected(n); };
  // v0.2.15: bulk screen commands from the multi-select bar (mass update /
  // refresh / reboot). Gated on screens.command — a viewer can still select +
  // "Push content" but not fan out commands. `pendingCmd` holds a command
  // awaiting an inline confirm (Update / Reboot are disruptive); Refresh fires
  // straight away.
  const auth = useAuth();
  const canCommand = can(auth.user || {}, 'screens.command');
  const [bulkBusy, setBulkBusy] = React.useState(false);
  const [pendingCmd, setPendingCmd] = React.useState(null);
  const BULK_LABELS = { update: 'Update', refresh: 'Refresh', reboot: 'Reboot' };
  const runBulk = async (command) => {
    const ids = Array.from(selected);
    if (ids.length === 0) return;
    setBulkBusy(true);
    try {
      const res = await sendBulkScreenCommand(ids, command);
      const n = (res && typeof res.screensTargeted === 'number') ? res.screensTargeted : ids.length;
      showToast(`${BULK_LABELS[command] || command} queued for ${n} screen${n === 1 ? '' : 's'}`, 'ok');
      setSelected(new Set());
    } catch (e) {
      showToast(`${BULK_LABELS[command] || command} failed: ${e.message}`, 'err');
    } finally {
      setBulkBusy(false);
      setPendingCmd(null);
    }
  };
  // v0.1.56: list view is now the default. Persist the choice across
  // navigations so an operator who prefers the card grid doesn't get
  // bounced back to list every visit.
  const [viewMode, setViewMode] = React.useState(() => {
    try { return localStorage.getItem('screens.viewMode') || 'list'; } catch { return 'list'; }
  });
  const setView = (m) => {
    setViewMode(m);
    try { localStorage.setItem('screens.viewMode', m); } catch {}
  };
  // v0.1.81: sortable list. 'name' (A–Z), 'added' (newest registration
  // first), 'updated' (most-recently-seen first). Persisted like viewMode.
  const [sortBy, setSortBy] = React.useState(() => {
    try { return localStorage.getItem('screens.sortBy') || 'name'; } catch { return 'name'; }
  });
  const setSort = (m) => {
    setSortBy(m);
    try { localStorage.setItem('screens.sortBy', m); } catch {}
  };
  const sortedScreens = React.useMemo(() => {
    const arr = [...screens];
    if (sortBy === 'added') {
      arr.sort((a, b) => (b.registeredAt || 0) - (a.registeredAt || 0));
    } else if (sortBy === 'updated') {
      // smaller secondsSinceHeartbeat = seen more recently; never-seen last
      const r = (x) => (x.secondsSinceHeartbeat == null ? Infinity : x.secondsSinceHeartbeat);
      arr.sort((a, b) => r(a) - r(b));
    } else {
      arr.sort((a, b) => (a.name || '').localeCompare(b.name || '', undefined, { sensitivity: 'base', numeric: true }));
    }
    return arr;
  }, [screens, sortBy]);
  // v0.1.81: filter by concept. Distinct concepts present in this store drive
  // the dropdown; 'all' shows everything. Kept in-memory (resets per visit) so
  // a stale filter can't silently hide screens on a later navigation.
  const concepts = React.useMemo(() => {
    const set = new Set(screens.map(s => s.concept).filter(Boolean));
    return Array.from(set).sort((a, b) => a.localeCompare(b));
  }, [screens]);
  const [conceptFilter, setConceptFilter] = React.useState('all');
  React.useEffect(() => {
    if (conceptFilter !== 'all' && !concepts.includes(conceptFilter)) setConceptFilter('all');
  }, [concepts, conceptFilter]);
  // Free-text search over name / concept / currently-playing content.
  // Kept in-memory (resets per visit) like the concept filter above.
  const [query, setQuery] = React.useState('');
  const visibleScreens = React.useMemo(() => {
    const byConcept = conceptFilter === 'all' ? sortedScreens : sortedScreens.filter(s => s.concept === conceptFilter);
    const q = query.trim().toLowerCase();
    if (!q) return byConcept;
    return byConcept.filter(s =>
      [s.name, s.concept, s.playing].some(f => (f || '').toLowerCase().includes(q)),
    );
  }, [sortedScreens, conceptFilter, query]);
  // v0.1.57: read viewport so the in-store grid + stats strip
  // collapse on mobile (≤640 px). Previously the grid hard-coded
  // 4 columns, which produced 80-px-wide tiles on a phone.
  const vp = useViewport();
  const isMobile = vp.tier === 'mobile';

  return (
    <AppShell current="screens">
      <PageHeader
        crumbs={[{ label: 'Screens', href: '/screens' }, store.name]}
        title={store.name}
        subtitle={`${store.kind === 'office' ? 'Office · ' : ''}${store.city} · ${store.country} · ${store.region}`}
      />
      <div style={{ flex: 1, overflow: 'auto', padding: isMobile ? '14px 12px 32px' : '20px 24px 40px' }}>
        {/* Store stats strip */}
        <div style={{ display: 'flex', gap: 10, marginBottom: 18, flexWrap: 'wrap' }}>
          <div style={{ padding: '10px 14px', border: 'var(--border)', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 10 }}>
            <StatusDot status="online" />
            <span className="tnum" style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>{store.online}</span>
            <span style={{ fontSize: 12, color: 'var(--ink-4)' }}>online</span>
          </div>
          {store.asleep > 0 && (
            <div style={{ padding: '10px 14px', border: 'var(--border)', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 10 }}>
              <StatusDot status="asleep" />
              <span className="tnum" style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>{store.asleep}</span>
              <span style={{ fontSize: 12, color: 'var(--ink-4)' }}>asleep</span>
            </div>
          )}
          <div style={{ padding: '10px 14px', border: 'var(--border)', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 10 }}>
            <StatusDot status="warn" />
            <span className="tnum" style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>{store.warn}</span>
            <span style={{ fontSize: 12, color: 'var(--ink-4)' }}>attention</span>
          </div>
          <div style={{ padding: '10px 14px', border: 'var(--border)', borderRadius: 8, display: 'flex', alignItems: 'center', gap: 10 }}>
            <StatusDot status="offline" />
            <span className="tnum" style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>{store.offline}</span>
            <span style={{ fontSize: 12, color: 'var(--ink-4)' }}>offline</span>
          </div>
          <span style={{ flex: 1 }} className="scr-mobile-hide" />
          <Input placeholder="Search screens or content…" value={query} onChange={(e) => setQuery(e.target.value)} leadingIcon={<Icon.search size={13} />} size="sm" style={{ flex: 1, minWidth: 160, maxWidth: 260 }} />
          {/* v0.1.81: concept filter — only shown when this store has concepts. */}
          {concepts.length > 0 && (
            <select
              value={conceptFilter}
              onChange={(e) => setConceptFilter(e.target.value)}
              title="Filter by concept"
              style={{
                height: 28, fontSize: 12, color: 'var(--ink-1)',
                background: 'var(--ink-10)', border: 'var(--border-strong)',
                borderRadius: 2, padding: '0 8px', cursor: 'pointer', flexShrink: 0,
              }}>
              <option value="all">All concepts</option>
              {concepts.map((c) => <option key={c} value={c}>{c}</option>)}
            </select>
          )}
          {/* v0.1.81: sort control. Native select for robustness/accessibility. */}
          <select
            value={sortBy}
            onChange={(e) => setSort(e.target.value)}
            title="Sort screens"
            style={{
              height: 28, fontSize: 12, color: 'var(--ink-1)',
              background: 'var(--ink-10)', border: 'var(--border-strong)',
              borderRadius: 2, padding: '0 8px', cursor: 'pointer', flexShrink: 0,
            }}>
            <option value="name">Sort: Name (A–Z)</option>
            <option value="added">Sort: Recently added</option>
            <option value="updated">Sort: Recently updated</option>
          </select>
          {/* v0.1.56: view toggle is now functional + remembers the choice. */}
          <Button
            variant={viewMode === 'grid' ? 'secondary' : 'ghost'}
            size="sm"
            icon={<Icon.grid size={13} />}
            onClick={() => setView('grid')}
            title="Grid view"
          />
          <Button
            variant={viewMode === 'list' ? 'secondary' : 'ghost'}
            size="sm"
            icon={<Icon.list size={13} />}
            onClick={() => setView('list')}
            title="List view"
          />
          {/* v0.2.15: select-all, so an operator can grab every screen shown
              (e.g. a whole store filtered to a concept) and act on them in one
              go via the bulk bar. */}
          {visibleScreens.length > 0 && (() => {
            const allSelected = visibleScreens.every(s => selected.has(s.id));
            return (
              <Button
                variant="ghost" size="sm"
                onClick={() => setSelected(allSelected ? new Set() : new Set(visibleScreens.map(s => s.id)))}
                title={allSelected ? 'Clear selection' : 'Select every screen shown'}
              >{allSelected ? 'Clear' : 'Select all'}</Button>
            );
          })()}
        </div>

        <StoreSleepCard store={store} screens={screens} canEdit={canCommand} isMobile={isMobile} />

        {screens.length === 0 ? (
          <div style={{ padding: '60px 16px', border: 'var(--border)', borderRadius: 12, textAlign: 'center', color: 'var(--ink-4)' }}>
            {fleetLoading ? (
              <div style={{ fontSize: 13, color: 'var(--ink-3)' }}>Loading screens…</div>
            ) : (
              <>
                <div style={{ fontSize: 14, color: 'var(--ink-2)', marginBottom: 6 }}>No screens registered at this store yet</div>
                <div style={{ fontSize: 12 }}>Install the player on a tablet, point it at this server, and pick {store.name} as the store during onboarding.</div>
              </>
            )}
          </div>
        ) : visibleScreens.length === 0 ? (
          <div style={{ padding: '40px 16px', border: 'var(--border)', borderRadius: 12, textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>
            {query.trim()
              ? <>No screens match “{query.trim()}”.
                  <button onClick={() => setQuery('')} style={{ marginLeft: 8, color: 'var(--ink-2)', textDecoration: 'underline', cursor: 'pointer' }}>Clear search</button></>
              : <>No screens with concept “{conceptFilter}”.
                  <button onClick={() => setConceptFilter('all')} style={{ marginLeft: 8, color: 'var(--ink-2)', textDecoration: 'underline', cursor: 'pointer' }}>Clear filter</button></>}
          </div>
        ) : viewMode === 'list' ? (
          <div style={{ border: 'var(--border)', borderRadius: 12, background: 'var(--ink-10)', overflow: 'hidden' }}>
            {visibleScreens.map(s => (
              <ScreenRow
                key={s.id}
                s={s}
                selected={selected.has(s.id)}
                onToggle={() => toggle(s.id)}
                onOpen={() => navigate(`/screens/${store.id}/${s.id}`)}
              />
            ))}
          </div>
        ) : (
          <div style={{
            display: 'grid',
            // v0.1.57: was hard-coded 4-col which produced ~80px
            // tiles on a phone. auto-fill with a 150px minimum gives
            // 2 columns at 380 px, 4 columns at desktop.
            gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))',
            gap: 12,
          }}>
            {visibleScreens.map(s => <ScreenCard key={s.id} s={s} selected={selected.has(s.id)} onToggle={() => toggle(s.id)} onOpen={() => navigate(`/screens/${store.id}/${s.id}`)} />)}
          </div>
        )}

        {selected.size > 0 && (
          <div style={{
            // v0.1.57: sidebar collapses to a drawer at ≤1024 px,
            // so the selection bar is centred on the full viewport
            // there. Above the tablet breakpoint the original offset
            // still applies so the bar doesn't sit on top of the
            // sidebar.
            position: 'fixed', bottom: 24,
            left: vp.isCompact ? '50%' : 'calc(var(--sidebar-w) + 50%)',
            transform: 'translateX(-50%)',
            maxWidth: 'calc(100% - 24px)',
            background: 'var(--ink-0)', color: 'var(--on-accent)',
            borderRadius: 10, padding: '8px 8px 8px 16px',
            display: 'flex', alignItems: 'center', gap: 12,
            boxShadow: '0 8px 24px rgba(9,9,11,0.18)',
            zIndex: 5,
          }}>
            {(() => {
              const barBtn = { background: 'var(--ink-10)', color: 'var(--ink-0)', padding: '6px 12px', borderRadius: 6, fontSize: 12, fontWeight: 500, cursor: 'pointer' };
              const linkBtn = { fontSize: 12, color: 'inherit', opacity: 0.7, padding: '4px 6px', cursor: 'pointer' };
              const n = selected.size;
              // Awaiting confirm for a disruptive command (Update / Reboot).
              if (pendingCmd) {
                return (
                  <>
                    <span style={{ fontSize: 12, fontWeight: 500 }}>
                      {BULK_LABELS[pendingCmd]} {n} screen{n === 1 ? '' : 's'}?
                    </span>
                    <button
                      onClick={() => runBulk(pendingCmd)}
                      disabled={bulkBusy}
                      style={{ ...barBtn, fontWeight: 600, ...(pendingCmd === 'reboot' ? { background: 'var(--err)', color: '#fff' } : {}), cursor: bulkBusy ? 'wait' : 'pointer', opacity: bulkBusy ? 0.7 : 1 }}>
                      {bulkBusy ? 'Working…' : 'Confirm'}
                    </button>
                    <button onClick={() => setPendingCmd(null)} disabled={bulkBusy} style={linkBtn}>Cancel</button>
                  </>
                );
              }
              return (
                <>
                  <span style={{ fontSize: 12, fontWeight: 500 }} className="tnum">{n} selected</span>
                  <button onClick={() => setSelected(new Set())} style={linkBtn}>Clear</button>
                  {/* v0.2.15: fan a command out to every selected screen. Gated
                      on screens.command so a viewer sees only "Push content". */}
                  {canCommand && (
                    <>
                      <button onClick={() => setPendingCmd('update')} title="Update the player app to the latest build on the selected screens" style={barBtn}>Update</button>
                      <button onClick={() => runBulk('refresh')} disabled={bulkBusy} title="Force the selected screens to re-fetch their content now" style={{ ...barBtn, cursor: bulkBusy ? 'wait' : 'pointer', opacity: bulkBusy ? 0.7 : 1 }}>Refresh</button>
                      <button onClick={() => setPendingCmd('reboot')} title="Restart the player on the selected screens" style={barBtn}>Reboot</button>
                    </>
                  )}
                  {/* Content is chosen in the library, then pushed to screens via
                      the PushPicker. Jump there so the operator can tick videos. */}
                  <button onClick={() => navigate('/library')} style={barBtn}>Push content →</button>
                </>
              );
            })()}
          </div>
        )}
      </div>
    </AppShell>
  );
};

// ─────────────────────────────────────────────────────────────
// Stores index — list of all stores, drills into store view
// ─────────────────────────────────────────────────────────────
const StoresIndex = () => {
  const fleet = useFleet();
  const live = useLiveScreens();
  const stores = allStores().map((s) => {
    const inStore = fleet.filter(x => x.storeId === s.id);
    const online = inStore.filter(x => x.status === 'online').length;
    const offline = inStore.filter(x => x.status === 'offline').length;
    return { ...s, total: inStore.length, online, warn: 0, offline };
  });
  const totalScreens = fleet.length;
  // Region count comes from the actual taxonomy values present in
  // the registered fleet, not a hardcoded "2".
  const regionCount = new Set(
    (live.screens || []).map((s) => s.location?.region).filter(Boolean)
  ).size;
  const subtitleParts = [
    `${stores.length} store${stores.length === 1 ? '' : 's'}`,
    `${totalScreens} screen${totalScreens === 1 ? '' : 's'}`,
  ];
  if (regionCount > 0) {
    subtitleParts.push(`${regionCount} region${regionCount === 1 ? '' : 's'}`);
  }
  // Free-text search over store name / city / region, case-insensitive.
  const [query, setQuery] = React.useState('');
  const visibleStores = React.useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return stores;
    return stores.filter(s =>
      [s.name, s.city, s.region].some(f => (f || '').toLowerCase().includes(q)),
    );
  }, [stores, query]);
  const vp = useViewport();
  const isMobile = vp.tier === 'mobile';
  return (
    <AppShell current="screens">
      <PageHeader
        title="Screens"
        subtitle={subtitleParts.join(' · ')}
        actions={<Button variant="primary" size="sm" icon={<Icon.plus size={13} />} onClick={() => navigate('/settings?tab=locations')}>Add store</Button>}
      />
      <div style={{ flex: 1, overflow: 'auto', padding: isMobile ? '14px 12px 32px' : '20px 24px 40px' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 18, flexWrap: 'wrap' }}>
          <Input placeholder="Search stores or cities…" value={query} onChange={(e) => setQuery(e.target.value)} leadingIcon={<Icon.search size={13} />} size="sm" style={{ flex: 1, minWidth: 180, maxWidth: 300 }} />
          <span style={{ flex: 1 }} className="scr-mobile-hide" />
        </div>
        {visibleStores.length === 0 ? (
          <div style={{ padding: '40px 16px', border: 'var(--border)', borderRadius: 12, textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>
            No stores match “{query.trim()}”.
            <button onClick={() => setQuery('')} style={{ marginLeft: 8, color: 'var(--ink-2)', textDecoration: 'underline', cursor: 'pointer' }}>Clear search</button>
          </div>
        ) : (
        <div style={{ border: 'var(--border)', borderRadius: 12, background: 'var(--ink-10)', overflow: 'hidden' }}>
          {visibleStores.map((store) => {
            const health = store.offline > 0 ? 'err' : store.warn > 0 ? 'warn' : (store.online > 0 ? 'ok' : 'idle');
            const ratio = store.total > 0 ? store.online / store.total : 0;
            return (
              <button key={store.id} onClick={() => navigate(`/screens/${store.id}`)} style={{
                display: 'flex', alignItems: 'center', gap: 14, width: '100%',
                padding: '14px 20px',
                borderBottom: 'var(--border-faint)',
                textAlign: 'left', cursor: 'pointer',
              }}>
                <StatusDot status={health === 'ok' ? 'online' : health === 'warn' ? 'warn' : 'offline'} />
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>{store.name}</div>
                  <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>{store.kind === 'office' ? 'Office · ' : ''}{store.city} · {store.country} · {store.region}</div>
                </div>
                <div className="scr-mobile-hide" style={{ display: 'flex', gap: 12, fontSize: 12, color: 'var(--ink-3)' }}>
                  <span className="tnum"><span style={{ color: 'var(--ok)' }}>●</span> {store.online} online</span>
                  {store.warn > 0 && <span className="tnum"><span style={{ color: 'var(--warn)' }}>●</span> {store.warn}</span>}
                  {store.offline > 0 && <span className="tnum"><span style={{ color: 'var(--err)' }}>●</span> {store.offline}</span>}
                </div>
                <div style={{ width: 86, display: 'flex', alignItems: 'center', gap: 8, color: 'var(--ink-4)', flexShrink: 0 }}>
                  <div style={{ flex: 1, height: 3, background: 'var(--ink-8)', borderRadius: 2, overflow: 'hidden' }}>
                    <div style={{ width: `${ratio * 100}%`, height: '100%', background: health === 'err' ? 'var(--err)' : health === 'warn' ? 'var(--warn)' : 'var(--ok)' }}/>
                  </div>
                  <span className="tnum" style={{ fontSize: 11, minWidth: 28, textAlign: 'right' }}>{store.total}</span>
                </div>
                <Icon.chevR size={13} />
              </button>
            );
          })}
        </div>
        )}
      </div>
    </AppShell>
  );
};

Object.assign(window, { ScreensStoreView, StoresIndex });
