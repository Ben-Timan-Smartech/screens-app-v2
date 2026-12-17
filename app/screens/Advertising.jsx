/* eslint-disable */
// Advertising: brands booked on our screens, and proof they played.
//
// A placement is a set of screens we sell time on (the Holt columns). Each day
// the server stitches whatever's booked into one loop and puts it on them:
// see advertising.py. The Times Square billboard is listed here too, but its
// bookings stay in the Billboard Scheduler.
//
//   #/advertising                    placements and bookings
//   #/advertising/proof/<booking>    one booking's proof of play, with photos
//                                    and videos filmed in store
//   #/advertising/billboard          the billboard's

const adCall = async (method, path, body) => {
  const r = await fetch(path, {
    method, cache: 'no-store',
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  const out = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(out.detail || (r.status === 403 ? 'You don\'t have access to that.' : `It didn't work (${r.status}).`));
  return out;
};

// ── Words ────────────────────────────────────────────────────

const AD_CITIES = { TOR: 'Toronto', NYC: 'New York', LDN: 'London', BER: 'Berlin', ROM: 'Rome' };

const adDay = (d, year) => d ? new Date(`${d}T12:00:00`).toLocaleDateString('en-GB', {
  day: 'numeric', month: 'short', ...(year ? { year: 'numeric' } : {}),
}) : '';

const adDates = (a, b) => a === b ? adDay(a, true) : `${adDay(a, a.slice(0, 4) !== b.slice(0, 4))} to ${adDay(b, true)}`;

// In the store's own time zone when it's known.
const adWhen = (ts, zone) => new Date(ts * 1000).toLocaleString('en-GB', {
  day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit', ...(zone ? { timeZone: zone } : {}),
});

const adLong = (sec) => {
  const m = Math.round(sec / 60);
  if (sec && !m) return 'under a minute';
  return m >= 60 ? `${Math.floor(m / 60).toLocaleString('en-GB')} h ${m % 60} min` : `${m} min`;
};

const adClock = (sec) => `${Math.floor(sec / 60)}:${String(Math.round(sec % 60)).padStart(2, '0')}`;

const adCount = (n, one, many) => `${n.toLocaleString('en-GB')} ${n === 1 ? one : (many || `${one}s`)}`;

// ── Colours: ours is neutral, and a brand keeps its colour everywhere ──

const AD_LIGHT = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2'];
const AD_DARK = ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef'];

const AdColours = () => (
  <style>{[
    '.ad-c0{background:var(--ink-3)}',
    ...AD_LIGHT.map((c, i) => `.ad-c${i + 1}{background:${c}}`),
    ...AD_DARK.map((c, i) => `[data-theme="dark"] .ad-c${i + 1}{background:${c}}`),
  ].join('')}</style>
);

const adColour = (bookings, key, brand) => {
  if (key === 'house') return 'ad-c0';
  const order = [...new Set((bookings || []).map((b) => b.brand))];
  const at = order.indexOf(brand);
  return `ad-c${((at < 0 ? order.length : at) % AD_LIGHT.length) + 1}`;
};

// ── Pieces ───────────────────────────────────────────────────

const AdNote = ({ tone, children }) => (
  <div style={{ fontSize: 13, lineHeight: 1.5, color: tone ? `var(--${tone})` : 'var(--ink-3)', overflowWrap: 'anywhere' }}>{children}</div>
);

const AdLabel = ({ label, children, style }) => (
  <label style={{ display: 'block', minWidth: 0, ...style }}>
    <div style={{ fontSize: 12, color: 'var(--ink-3)', marginBottom: 4 }}>{label}</div>
    {children}
  </label>
);

const adBox = {
  width: '100%', height: 32, padding: '0 8px', fontSize: 13, borderRadius: 2,
  background: 'var(--ink-10)', border: 'var(--border-strong)', color: 'var(--ink-1)', colorScheme: 'inherit',
};

// Who plays when in a loop, and what share each brand really gets.
const AdLoop = ({ plan, bookings }) => (
  <div>
    <div style={{ display: 'flex', gap: 2, height: 16 }} role="img"
         aria-label={`The loop in order: ${plan.slots.map((s) => s.brand).join(', ')}`}>
      {plan.slots.map((s, i) => (
        <div key={i} className={adColour(bookings, s.key, s.brand)}
             title={`${s.brand}, ${adClock(s.start)} to ${adClock(s.start + s.seconds)}`}
             style={{ flex: `${s.seconds} 0 0`, minWidth: 0, borderRadius: 2 }} />
      ))}
    </div>
    <div style={{ display: 'flex', flexWrap: 'wrap', gap: '4px 18px', marginTop: 8 }}>
      {plan.brands.map((b) => (
        <div key={b.key} style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 12, color: 'var(--ink-3)', whiteSpace: 'nowrap' }}>
          <span className={adColour(bookings, b.key, b.brand)} style={{ width: 9, height: 9, borderRadius: 2, flexShrink: 0 }} />
          <span style={{ color: 'var(--ink-1)' }}>{b.brand}</span>
          <span className="tnum">{b.share}%</span>
          {Math.abs(b.share - b.wanted) > 1 && <span style={{ color: 'var(--warn)' }}>(booked {b.wanted}%)</span>}
          <span className="tnum" style={{ color: 'var(--ink-4)' }}>{adCount(b.plays, 'play')}, {adClock(b.seconds)}</span>
        </div>
      ))}
      <div className="tnum" style={{ fontSize: 12, color: 'var(--ink-4)' }}>Loop {adClock(plan.seconds)}</div>
    </div>
  </div>
);

const AdModal = ({ title, width = 620, onClose, children, footer, keepOpen }) => {
  React.useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape' && !keepOpen) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, keepOpen]);
  return (
    <div style={{
      position: 'fixed', inset: 0, zIndex: 110, background: 'rgba(7, 9, 11, 0.6)',
      display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 16,
    }}>
      <div role="dialog" aria-modal="true" aria-label={title} style={{
        width: `min(${width}px, 100%)`, maxHeight: '92vh', display: 'flex', flexDirection: 'column',
        background: 'var(--ink-10)', border: 'var(--border-strong)', borderRadius: 8,
        boxShadow: '0 24px 64px -12px rgba(0,0,0,0.5)', overflow: 'hidden',
      }}>
        <div style={{ padding: '14px 18px', borderBottom: 'var(--border)', display: 'flex', alignItems: 'center', gap: 10 }}>
          <h2 style={{ margin: 0, fontSize: 15, fontWeight: 500, color: 'var(--ink-1)', flex: 1 }}>{title}</h2>
          <Button variant="ghost" size="sm" icon={<Icon.close size={14} />} onClick={onClose} title="Close" />
        </div>
        <div style={{ padding: 18, overflow: 'auto', display: 'flex', flexDirection: 'column', gap: 14 }}>{children}</div>
        <div style={{ padding: '12px 18px', borderTop: 'var(--border)', display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>{footer}</div>
      </div>
    </div>
  );
};

// The videos a brand plays, with a button that opens the library.
const AdVideos = ({ videos, onPick }) => (
  <div style={{ display: 'flex', flexDirection: 'column', gap: 6, alignItems: 'flex-start' }}>
    {videos.map((v) => (
      <div key={v.url} style={{ fontSize: 13, color: 'var(--ink-1)', overflowWrap: 'anywhere' }}>{v.title || v.url}</div>
    ))}
    <Button size="sm" icon={videos.length ? null : <Icon.plus size={12} />} onClick={onPick}>
      {videos.length ? 'Change videos' : 'Choose videos'}
    </Button>
  </div>
);

const AdPicker = ({ brand, orientation, videos, onPick, onClose }) => {
  const initial = videos.map((v) => {
    const inLibrary = (window.MOCK_VIDEOS || []).find((x) => (x.mediaUrl || x.url) === v.url);
    return inLibrary ? eventsItemFromVideo(inLibrary) : { id: v.url, title: v.title, url: v.url };
  });
  return (
    <EventsContentPicker
      title={brand ? `Videos for ${brand}` : 'Videos'} orientation={orientation} initial={initial}
      videosOnly emptyText="No videos chosen" emptySave="Save"
      onSave={(items) => onPick(items.map((i) => ({ url: i.url, title: i.title })))}
      onClose={onClose}
    />
  );
};

// ── Booking editor ───────────────────────────────────────────

const AdBookingEditor = ({ data, booking, onClose, onSaved }) => {
  const [b, setB] = React.useState(booking || {
    placementId: data.placements[0].id, brand: '', share: 25, videos: [], startDate: '', endDate: '', notes: '', status: 'draft',
  });
  const [picking, setPicking] = React.useState(false);
  const [preview, setPreview] = React.useState(null);
  const [asking, setAsking] = React.useState('');      // 'confirm', 'off' or 'delete'
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState('');
  const set = (k, v) => { setB((old) => ({ ...old, [k]: v })); setError(''); setAsking(''); };

  const place = data.placements.find((p) => p.id === b.placementId) || data.placements[0];
  const confirmed = booking && booking.status === 'confirmed';
  const over = booking && booking.state === 'done';
  const enough = b.brand.trim() && b.videos.length && b.startDate && b.endDate && b.share >= 1;
  const sent = { placementId: b.placementId, brand: b.brand, share: Number(b.share), videos: b.videos, startDate: b.startDate, endDate: b.endDate, notes: b.notes };

  // The loop this would make, worked out by the server as you type.
  const asked = JSON.stringify(sent);
  React.useEffect(() => {
    if (!enough) { setPreview(null); return; }
    let stale = false;
    const t = setTimeout(async () => {
      try {
        const got = await adCall('POST', '/api/ads/plan', { ...JSON.parse(asked), id: booking ? booking.id : undefined });
        if (!stale) setPreview(got);
      } catch (e) {
        if (!stale) setPreview({ problem: e.message });
      }
    }, 350);
    return () => { stale = true; clearTimeout(t); };
  }, [asked, enough]);

  const run = async (method, path, body, done) => {
    setBusy(true);
    try {
      const got = await adCall(method, path, body);
      showToast(done, 'ok');
      onSaved(got);
    } catch (e) {
      setError(e.message);
      setAsking('');
    } finally {
      setBusy(false);
    }
  };
  const save = (status, done) => run(booking ? 'PATCH' : 'POST', booking ? `/api/ads/bookings/${booking.id}` : '/api/ads/bookings', { ...sent, status }, done);

  const when = b.startDate && b.endDate ? adDates(b.startDate, b.endDate) : '';
  const ask = {
    confirm: {
      text: `${b.brand} goes on all ${place.screens.length} ${place.name} screens, ${when}. They change over by themselves.`,
      go: 'Confirm booking', act: () => save('confirmed', `${b.brand} is booked`),
    },
    off: { text: `${b.brand} comes off the ${place.name} screens and goes back to being a draft.`, go: 'Take it off', act: () => save('draft', `${b.brand} is off the schedule`) },
    delete: { text: `Delete the ${b.brand} booking? It can't be brought back.`, go: 'Delete', act: () => run('DELETE', `/api/ads/bookings/${booking.id}`, null, 'Booking deleted') },
  }[asking];

  return (
    <AdModal
      title={booking ? `${booking.brand} booking` : 'New booking'} onClose={onClose} keepOpen={picking}
      footer={asking ? (
        <React.Fragment>
          <div style={{ flex: '1 1 240px', fontSize: 13, color: 'var(--ink-1)' }}>{ask.text}</div>
          <Button size="sm" onClick={() => setAsking('')}>Go back</Button>
          <Button size="sm" variant={asking === 'confirm' ? 'primary' : 'danger'} disabled={busy} onClick={ask.act}>{busy ? 'Saving…' : ask.go}</Button>
        </React.Fragment>
      ) : (
        <React.Fragment>
          {booking && !booking.firstOnAt && <Button size="sm" variant="ghost" onClick={() => setAsking('delete')}>Delete</Button>}
          {confirmed && !over && <Button size="sm" variant="danger" onClick={() => setAsking('off')}>Take it off</Button>}
          <div style={{ flex: 1 }} />
          <Button size="sm" onClick={onClose}>Cancel</Button>
          {confirmed
            ? <Button size="sm" variant="primary" disabled={busy || !enough} onClick={() => save('confirmed', 'Booking saved')}>{busy ? 'Saving…' : 'Save changes'}</Button>
            : <React.Fragment>
                <Button size="sm" disabled={busy || !b.brand.trim() || !b.startDate || !b.endDate} onClick={() => save('draft', 'Draft saved')}>Save as draft</Button>
                <Button size="sm" variant="primary" disabled={busy || !enough || !preview || !preview.plan} onClick={() => setAsking('confirm')}>Confirm</Button>
              </React.Fragment>}
        </React.Fragment>
      )}
    >
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 12 }}>
        <AdLabel label="Brand">
          <input style={adBox} value={b.brand} list="ad-brands" autoFocus={!booking} maxLength={60} onChange={(e) => set('brand', e.target.value)} />
          <datalist id="ad-brands">{(window.MOCK_BRANDS || []).map((x) => <option key={x.id} value={x.name} />)}</datalist>
        </AdLabel>
        <AdLabel label="Where">
          <select style={adBox} value={b.placementId} onChange={(e) => set('placementId', e.target.value)}>
            {data.placements.map((p) => <option key={p.id} value={p.id}>{p.name}</option>)}
          </select>
        </AdLabel>
        <AdLabel label="First day"><input style={adBox} type="date" value={b.startDate} onChange={(e) => set('startDate', e.target.value)} /></AdLabel>
        <AdLabel label="Last day"><input style={adBox} type="date" value={b.endDate} min={b.startDate || undefined} onChange={(e) => set('endDate', e.target.value)} /></AdLabel>
        <AdLabel label="Share of the loop (%)">
          <input style={adBox} type="number" min="1" max="100" value={b.share} onChange={(e) => set('share', e.target.value === '' ? '' : Number(e.target.value))} />
        </AdLabel>
      </div>
      <div>
        <div style={{ fontSize: 12, color: 'var(--ink-3)', marginBottom: 6 }}>Videos</div>
        <AdVideos videos={b.videos} onPick={() => setPicking(true)} />
      </div>
      <AdLabel label="Notes">
        <textarea style={{ ...adBox, height: 56, padding: 8, resize: 'vertical' }} value={b.notes || ''} maxLength={500} onChange={(e) => set('notes', e.target.value)} />
      </AdLabel>
      {preview && preview.plan && (
        <div>
          <div style={{ fontSize: 12, color: 'var(--ink-3)', marginBottom: 6 }}>The loop on {adDay(preview.day)}</div>
          <AdLoop plan={preview.plan} bookings={data.bookings} />
        </div>
      )}
      {(error || (preview && preview.problem)) && <AdNote tone="err">{error || preview.problem}</AdNote>}
      {picking && (
        <AdPicker brand={b.brand} orientation={place.orientation} videos={b.videos}
                  onPick={(v) => { set('videos', v); setPicking(false); }} onClose={() => setPicking(false)} />
      )}
    </AdModal>
  );
};

// ── Placement editor ─────────────────────────────────────────

const AdPlacementEditor = ({ data, placement, onClose, onSaved }) => {
  const [p, setP] = React.useState(placement || { name: '', group: '', city: 'TOR', orientation: 'portrait', house: { brand: 'tm:rw', videos: [] } });
  const [picking, setPicking] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const [error, setError] = React.useState('');
  const set = (k, v) => { setP((old) => ({ ...old, [k]: v })); setError(''); };
  const taken = data.placements.filter((x) => x.id !== p.id).map((x) => x.group);
  const groups = data.groups.filter((g) => !taken.includes(g.id));
  if (p.group && !groups.some((g) => g.id === p.group)) groups.unshift({ id: p.group, screens: 0 });

  const run = async (method, path, body, done) => {
    setBusy(true);
    try {
      const got = await adCall(method, path, body);
      showToast(done, 'ok');
      onSaved(got);
    } catch (e) {
      setError(e.message);
    } finally {
      setBusy(false);
    }
  };
  const save = () => run(placement ? 'PATCH' : 'POST', placement ? `/api/ads/placements/${placement.id}` : '/api/ads/placements',
    { name: p.name, group: p.group, city: p.city, orientation: p.orientation, house: p.house }, 'Saved');
  const unused = placement && !data.bookings.some((b) => b.placementId === placement.id);

  return (
    <AdModal
      title={placement ? placement.name : 'New placement'} width={540} onClose={onClose} keepOpen={picking}
      footer={<React.Fragment>
        {unused && <Button size="sm" variant="ghost" disabled={busy} onClick={() => run('DELETE', `/api/ads/placements/${placement.id}`, null, 'Placement removed')}>Remove</Button>}
        <div style={{ flex: 1 }} />
        <Button size="sm" onClick={onClose}>Cancel</Button>
        <Button size="sm" variant="primary" disabled={busy || !p.name.trim() || !p.group} onClick={save}>{busy ? 'Saving…' : 'Save'}</Button>
      </React.Fragment>}
    >
      <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))', gap: 12 }}>
        <AdLabel label="Name"><input style={adBox} value={p.name} maxLength={60} onChange={(e) => set('name', e.target.value)} /></AdLabel>
        <AdLabel label="Screens (sync group)">
          <select style={adBox} value={p.group} onChange={(e) => set('group', e.target.value)}>
            <option value="">Choose…</option>
            {groups.map((g) => <option key={g.id} value={g.id}>{g.id} ({adCount(g.screens, 'screen')})</option>)}
          </select>
        </AdLabel>
        <AdLabel label="City">
          <select style={adBox} value={p.city} onChange={(e) => set('city', e.target.value)}>
            {data.cities.map((c) => <option key={c} value={c}>{AD_CITIES[c] || c}</option>)}
          </select>
        </AdLabel>
        <AdLabel label="Shape">
          <select style={adBox} value={p.orientation} onChange={(e) => set('orientation', e.target.value)}>
            <option value="portrait">Portrait</option>
            <option value="landscape">Landscape</option>
          </select>
        </AdLabel>
        <AdLabel label="Our name in reports">
          <input style={adBox} value={p.house.brand} maxLength={60} onChange={(e) => set('house', { ...p.house, brand: e.target.value })} />
        </AdLabel>
      </div>
      <div>
        <div style={{ fontSize: 12, color: 'var(--ink-3)', marginBottom: 6 }}>Our videos, for the part of the loop that isn't booked</div>
        <AdVideos videos={p.house.videos} onPick={() => setPicking(true)} />
      </div>
      {error && <AdNote tone="err">{error}</AdNote>}
      {picking && (
        <AdPicker brand={p.house.brand} orientation={p.orientation} videos={p.house.videos}
                  onPick={(v) => { set('house', { ...p.house, videos: v }); setPicking(false); }} onClose={() => setPicking(false)} />
      )}
    </AdModal>
  );
};

// ── Cards ────────────────────────────────────────────────────

const AdCardTitle = ({ title, sub, children }) => (
  <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, flexWrap: 'wrap' }}>
    <div style={{ flex: '1 1 180px', minWidth: 0 }}>
      <div style={{ fontSize: 16, fontWeight: 600, color: 'var(--ink-0)' }}>{title}</div>
      <div style={{ fontSize: 12, color: 'var(--ink-4)', marginTop: 2 }}>{sub}</div>
    </div>
    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>{children}</div>
  </div>
);

// How a day's loop is coming along.
const AdLoopState = ({ day, canEdit, act }) => {
  if (day.problem) return <AdNote tone="err">{day.problem}</AdNote>;
  const { state, error, key, url } = day.loop;
  if (state === 'failed') return (
    <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
      <AdNote tone="err">The loop couldn't be made. {error}</AdNote>
      {canEdit && <Button size="sm" onClick={() => act('POST', `/api/ads/loops/${key}/retry`, {}, 'Trying again')}>Try again</Button>}
    </div>
  );
  if (state === 'ready') return <a href={url} target="_blank" rel="noreferrer" style={{ fontSize: 12, color: 'var(--ink-3)', textDecoration: 'underline' }}>Watch the loop</a>;
  return <AdNote>{state === 'building' ? 'The loop is being made.' : 'The loop will be made in a moment.'}</AdNote>;
};

const AdPlacementCard = ({ p, data, act, onEdit }) => {
  const [asking, setAsking] = React.useState(false);
  const off = p.liveSince ? p.screens.filter((s) => !s.on) : [];
  const offline = p.screens.filter((s) => !s.online).length;
  const wrong = (d) => d && (d.problem || d.loop.state === 'failed');
  const status = p.paused ? ['warn', 'Paused']
    : wrong(p.today) || p.coming.some(wrong) ? ['err', 'Needs attention']
    : !p.today ? ['neutral', 'Nothing booked today']
    : p.liveSince ? ['ok', 'Playing'] : ['warn', 'Getting ready'];
  return (
    <Card padding={18} style={{ display: 'flex', flexDirection: 'column', gap: 12, minWidth: 0 }}>
      <AdCardTitle title={p.name} sub={`${AD_CITIES[p.city] || p.city}, ${adCount(p.screens.length, 'screen')}${offline ? `, ${offline} offline` : ''}`}>
        <Chip tone={status[0]}>{status[1]}</Chip>
      </AdCardTitle>

      {p.today && !p.paused && (
        <React.Fragment>
          {p.today.plan && <AdLoop plan={p.today.plan} bookings={data.bookings} />}
          <AdLoopState day={p.today} canEdit={data.canEdit} act={act} />
        </React.Fragment>
      )}
      {!p.paused && p.coming.map((d) => (
        <div key={d.day} style={{ borderTop: 'var(--border-faint)', paddingTop: 10, display: 'flex', flexDirection: 'column', gap: 4 }}>
          <div style={{ fontSize: 13, color: 'var(--ink-1)' }}>
            From {adDay(d.day)}: {d.brands.map((b) => `${b.brand} ${b.share}%`).join(', ')}
          </div>
          {(d.problem || d.loop.state !== 'waiting') && <AdLoopState day={d} canEdit={data.canEdit} act={act} />}
        </div>
      ))}
      {p.paused && <AdNote>The screens are on their own playlists. Bookings start again when you restart it.</AdNote>}
      {off.length > 0 && (
        <div style={{ display: 'flex', gap: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <AdNote tone="warn">{off.length} of {p.screens.length} playing something else: {off.map((s) => s.name).join(', ')}</AdNote>
          {data.canEdit && <Button size="sm" onClick={() => act('POST', `/api/ads/placements/${p.id}/retake`, {}, 'The loop goes back on within 15 seconds')}>Put the loop back</Button>}
        </div>
      )}
      {!p.house.videos.length && <AdNote tone="warn">Choose our own videos for the part of the loop that isn't booked.</AdNote>}

      {data.canEdit && (
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 'auto', alignItems: 'center' }}>
          {asking ? (
            <React.Fragment>
              <span style={{ fontSize: 13, color: 'var(--ink-1)', flex: '1 1 200px' }}>Take the ads off all {p.screens.length} screens?</span>
              <Button size="sm" onClick={() => setAsking(false)}>Go back</Button>
              <Button size="sm" variant="danger" onClick={() => { setAsking(false); act('PATCH', `/api/ads/placements/${p.id}`, { paused: true }, 'Paused'); }}>Pause</Button>
            </React.Fragment>
          ) : (
            <React.Fragment>
              <Button size="sm" onClick={onEdit}>Screens and our videos</Button>
              <Button size="sm" icon={p.paused ? <Icon.play size={11} /> : <Icon.pause size={11} />}
                      onClick={() => p.paused || !p.liveSince ? act('PATCH', `/api/ads/placements/${p.id}`, { paused: !p.paused }, p.paused ? 'Restarted' : 'Paused') : setAsking(true)}>
                {p.paused ? 'Restart' : 'Pause'}
              </Button>
            </React.Fragment>
          )}
        </div>
      )}
    </Card>
  );
};

const AdBillboardCard = () => (
  <Card padding={18} style={{ display: 'flex', flexDirection: 'column', gap: 12, minWidth: 0 }}>
    <AdCardTitle title="Times Square" sub="New York, LED billboard"><BetaTag /></AdCardTitle>
    <AdNote>Still being tested, so it isn't showing bookings from here yet. They're in the Billboard Scheduler.</AdNote>
    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 'auto' }}>
      <Button size="sm" onClick={() => navigate('/billboard')}>Open billboard</Button>
      <Button size="sm" onClick={() => navigate('/advertising/billboard')}>Proof of play</Button>
    </div>
  </Card>
);

const AD_STATES = [['on', 'On now'], ['coming', 'Coming up'], ['draft', 'Drafts'], ['done', 'Finished']];

const AdBookings = ({ data, onEdit }) => {
  const places = Object.fromEntries(data.placements.map((p) => [p.id, p.name]));
  if (!data.bookings.length) return <Card padding={20}><AdNote>No bookings yet.</AdNote></Card>;
  return (
    <Card padding={0}>
      {AD_STATES.map(([state, label]) => {
        const rows = data.bookings.filter((b) => b.state === state)
          .sort((a, b) => state === 'done' ? b.endDate.localeCompare(a.endDate) : a.startDate.localeCompare(b.startDate));
        if (!rows.length) return null;
        return (
          <div key={state}>
            <div style={{ padding: '10px 16px 6px', fontSize: 12, fontWeight: 500, color: 'var(--ink-4)' }}>{label}</div>
            {rows.map((b) => (
              <div key={b.id} style={{ display: 'flex', flexWrap: 'wrap', alignItems: 'center', gap: '4px 14px', padding: '10px 16px', borderTop: 'var(--border-faint)' }}>
                <div style={{ flex: '2 1 200px', minWidth: 0, display: 'flex', alignItems: 'center', gap: 8 }}>
                  <span className={adColour(data.bookings, b.id, b.brand)} style={{ width: 9, height: 9, borderRadius: 2, flexShrink: 0 }} />
                  <span style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-0)' }}>{b.brand}</span>
                  <span style={{ fontSize: 13, color: 'var(--ink-4)' }}>{places[b.placementId]}</span>
                </div>
                <div className="tnum" style={{ flex: '2 1 180px', fontSize: 13, color: 'var(--ink-2)' }}>{adDates(b.startDate, b.endDate)}</div>
                <div className="tnum" style={{ flex: '1 1 110px', fontSize: 13, color: 'var(--ink-3)' }}>{b.share}%, {adCount(b.videos.length, 'video')}</div>
                <div style={{ flex: '0 0 138px', display: 'flex', gap: 6, justifyContent: 'flex-end' }}>
                  {(b.firstOnAt || state === 'on' || state === 'done') && <Button size="sm" onClick={() => navigate(`/advertising/proof/${b.id}`)}>Proof of play</Button>}
                  {data.canEdit && <Button size="sm" variant="ghost" icon={<Icon.edit size={12} />} title={`Edit the ${b.brand} booking`} onClick={() => onEdit(b)} />}
                </div>
              </div>
            ))}
          </div>
        );
      })}
    </Card>
  );
};

// ── Pages ────────────────────────────────────────────────────

const AdMain = () => {
  const vp = useViewport();
  const { user } = useAuth();
  useLibrary();                                   // the picker reads the library
  const [data, setData] = React.useState(null);
  const [error, setError] = React.useState('');
  const [editing, setEditing] = React.useState(null);      // { booking } or { placement }

  const load = React.useCallback(async () => {
    try {
      setData(await adCall('GET', '/api/ads'));
      setError('');
    } catch (e) {
      setError(e.message);
    }
  }, []);
  React.useEffect(() => {
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, [load]);

  const act = async (method, path, body, done) => {
    try {
      setData(await adCall(method, path, body));
      showToast(done, 'ok');
    } catch (e) {
      showToast(e.message, 'err');
    }
  };
  const saved = (got) => { setData(got); setEditing(null); };
  const close = React.useCallback(() => setEditing(null), []);

  return (
    <AppShell current="advertising">
      <AdColours />
      <PageHeader
        title="Advertising"
        subtitle="Brands booked on our screens, and proof they played."
        actions={data && data.canEdit && (
          <React.Fragment>
            <Button size="sm" onClick={() => setEditing({ placement: null })}>New placement</Button>
            <Button size="sm" variant="primary" icon={<Icon.plus size={12} />} disabled={!data.placements.length} onClick={() => setEditing({ booking: null })}>New booking</Button>
          </React.Fragment>
        )}
      />
      <div style={{ flex: 1, overflow: 'auto', padding: vp.isCompact ? 14 : 24, display: 'flex', flexDirection: 'column', gap: 20 }}>
        {error && <Card padding={16}><AdNote tone="err">{error}</AdNote></Card>}
        {!data && !error && <Card padding={20}><AdNote>Loading…</AdNote></Card>}
        {data && (
          <React.Fragment>
            <div style={{ display: 'grid', gridTemplateColumns: vp.isCompact ? 'minmax(0, 1fr)' : 'repeat(auto-fit, minmax(340px, 1fr))', gap: 14 }}>
              {data.placements.map((p) => <AdPlacementCard key={p.id} p={p} data={data} act={act} onEdit={() => setEditing({ placement: p })} />)}
              {can(user, 'billboard.view') && <AdBillboardCard />}
            </div>
            <div>
              <h2 style={{ margin: '0 0 10px', fontSize: 15, fontWeight: 600, color: 'var(--ink-0)' }}>Bookings</h2>
              <AdBookings data={data} onEdit={(b) => setEditing({ booking: b })} />
            </div>
          </React.Fragment>
        )}
      </div>
      {editing && 'booking' in editing && <AdBookingEditor data={data} booking={editing.booking} onClose={close} onSaved={saved} />}
      {editing && 'placement' in editing && <AdPlacementEditor data={data} placement={editing.placement} onClose={close} onSaved={saved} />}
    </AppShell>
  );
};

const AdTable = ({ head, rows }) => (
  <Card padding={0} style={{ overflowX: 'auto' }}>
    <table className="tnum" style={{ width: '100%', borderCollapse: 'collapse', fontSize: 13 }}>
      <thead><tr>{head.map((h, i) => (
        <th key={h} style={{ padding: '9px 16px', textAlign: i ? 'right' : 'left', fontWeight: 400, fontSize: 12, color: 'var(--ink-4)', whiteSpace: 'nowrap' }}>{h}</th>
      ))}</tr></thead>
      <tbody>{rows.map((r, n) => (
        <tr key={n}>{r.map((c, i) => (
          <td key={i} style={{ padding: '8px 16px', textAlign: i ? 'right' : 'left', borderTop: 'var(--border-faint)', color: i ? 'var(--ink-2)' : 'var(--ink-1)', whiteSpace: i ? 'nowrap' : 'normal' }}>{c}</td>
        ))}</tr>
      ))}</tbody>
    </table>
  </Card>
);

const AdPage = ({ children }) => {
  const vp = useViewport();
  return (
    <div style={{ flex: 1, overflow: 'auto', padding: vp.isCompact ? 14 : 24 }}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 14, maxWidth: 1000 }}>{children}</div>
    </div>
  );
};

const AdHeading = ({ children }) => <h2 style={{ margin: '6px 0 -4px', fontSize: 15, fontWeight: 600, color: 'var(--ink-0)' }}>{children}</h2>;

const AdPictures = ({ pics, onRemove, onCaption, zone }) => (
  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(180px, 1fr))', gap: 12 }}>
    {pics.map((p) => (
      <div key={p.src} style={{ minWidth: 0 }}>
        <a href={p.src} target="_blank" rel="noreferrer"><img src={p.src} alt="" loading="lazy" style={{ width: '100%', aspectRatio: '4 / 3', objectFit: 'cover', borderRadius: 4, display: 'block', background: 'var(--ink-8)' }} /></a>
        <div style={{ display: 'flex', alignItems: 'center', gap: 2, marginTop: 4 }}>
          <span style={{ fontSize: 12, color: 'var(--ink-4)', flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{p.caption || adWhen(p.at, zone)}</span>
          {onCaption && <Button size="sm" variant="ghost" icon={<Icon.edit size={12} />} title="Change the caption" onClick={() => onCaption(p)} />}
          {onRemove && <Button size="sm" variant="ghost" icon={<Icon.trash size={12} />} title="Remove this photo" onClick={() => onRemove(p)} />}
        </div>
      </div>
    ))}
  </div>
);

// A video filmed in store. It plays where it is; the brand's link plays
// without signing in to the CMS.
const AdVideo = ({ v, zone, edit, onChange }) => {
  const [playing, setPlaying] = React.useState(false);
  const [cant, setCant] = React.useState(false);
  const ready = v.state === 'ready';
  const label = v.caption || (v.filmedAt ? `Filmed ${adWhen(v.filmedAt, zone)}` : `Added ${adWhen(v.at, zone)}`);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(v.link);
      showToast('Link copied. Anyone with it can watch this video.', 'ok');
    } catch (e) { window.prompt('The brand\'s link to this video:', v.link); }
  };
  const cantPlay = (el) => { if (el) el.pause(); setPlaying(false); setCant(true); };
  const box = { width: '100%', aspectRatio: '4 / 3', borderRadius: 4, display: 'block', background: '#0a0a0a' };
  return (
    <div style={{ minWidth: 0 }}>
      {playing
        ? <video src={v.src} poster={v.poster || undefined} controls autoPlay playsInline style={{ ...box, objectFit: 'contain' }}
                 onError={() => cantPlay(null)}
                 // A browser without HEVC plays the sound over a blank picture and says nothing.
                 onLoadedMetadata={(e) => { if (!e.target.videoWidth) cantPlay(e.target); }} />
        : (
          <button type="button" onClick={() => { setCant(false); setPlaying(true); }} title="Play it here"
                  style={{ ...box, position: 'relative', border: 0, padding: 0, cursor: 'pointer', overflow: 'hidden' }}>
            {v.poster && <img src={v.poster} alt="" loading="lazy" style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block' }} />}
            <span style={{ position: 'absolute', left: '50%', top: '50%', width: 44, height: 44, margin: '-22px 0 0 -22px', borderRadius: '50%', background: 'rgba(255,255,255,.9)', color: '#0a0a0a', display: 'flex', alignItems: 'center', justifyContent: 'center' }}><Icon.play size={16} /></span>
            {v.seconds > 0 && <span className="tnum" style={{ position: 'absolute', right: 6, bottom: 6, padding: '1px 6px', borderRadius: 2, fontSize: 11, background: 'rgba(0,0,0,.7)', color: '#fff' }}>{adClock(v.seconds)}</span>}
          </button>
        )}
      {cant && !ready && <AdNote tone="warn">This browser can't play the phone's own file. It will play here once it's converted.</AdNote>}
      {!ready && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, marginTop: 4 }}>
          <AdNote tone={v.state === 'failed' ? 'err' : null}>
            {v.state === 'failed' ? `Couldn't convert it: ${v.error || 'no reason given'}` : 'Converting it so it plays anywhere. That takes a few minutes.'}
          </AdNote>
          {v.state === 'failed' && edit && <Button size="sm" onClick={() => onChange('POST', `${v.src}/retry`)}>Try again</Button>}
        </div>
      )}
      <div style={{ display: 'flex', alignItems: 'center', gap: 2, marginTop: 4 }}>
        <span style={{ fontSize: 12, color: 'var(--ink-4)', flex: 1, minWidth: 0, overflowWrap: 'anywhere' }}>{label}</span>
        <Button size="sm" variant="ghost" icon={<Icon.globe size={12} />} title="Copy the brand's link to this video" onClick={copy} />
        <Button size="sm" variant="ghost" icon={<Icon.download size={12} />} title="Download the phone's own file" onClick={() => { window.location.href = v.original; }} />
        {edit && <Button size="sm" variant="ghost" icon={<Icon.edit size={12} />} title="Change the caption" onClick={() => onChange('caption', v)} />}
        {edit && <Button size="sm" variant="ghost" icon={<Icon.trash size={12} />} title="Remove this video" onClick={() => onChange('DELETE', v.src)} />}
      </div>
    </div>
  );
};

// Phone photos are 5 MB and up: this is plenty for a report.
const adShrink = async (file) => {
  const img = await createImageBitmap(file, { imageOrientation: 'from-image' });
  const k = Math.min(1, 2000 / Math.max(img.width, img.height));
  const c = document.createElement('canvas');
  c.width = Math.round(img.width * k);
  c.height = Math.round(img.height * k);
  c.getContext('2d').drawImage(img, 0, 0, c.width, c.height);
  const out = await new Promise((done) => c.toBlob(done, 'image/jpeg', 0.85));
  if (!out) throw new Error('That photo couldn\'t be read.');
  return out;
};

// One piece of a video, with how much of it has gone so far.
const adSendPiece = (url, blob, onSent) => new Promise((done, fail) => {
  const x = new XMLHttpRequest();
  x.upload.onprogress = (e) => { if (e.lengthComputable) onSent(e.loaded); };
  x.onload = () => {
    let body = {};
    try { body = JSON.parse(x.responseText); } catch (e) { /* not JSON */ }
    done({ status: x.status, body });
  };
  x.onerror = () => fail(new Error('network'));
  x.open('POST', url);
  x.setRequestHeader('Content-Type', 'application/octet-stream');
  x.send(blob);
});

// A phone video is 25 MB and up, more than one request can carry: it goes up
// in pieces, each passed straight on to storage. The server says where to
// carry on from, so a dropped piece is just sent again.
const AD_VIDEO_MAX = 2 * 1024 ** 3;
const adSendVideo = async (booking, file, caption, onProgress) => {
  const { upload, piece } = await adCall('POST', '/api/ads/videos', { booking, name: file.name, size: file.size, caption });
  let at = 0;
  let misses = 0;
  for (;;) {
    let got = null;
    try {
      got = await adSendPiece(`/api/ads/videos/uploads/${upload}?offset=${at}`, file.slice(at, at + piece),
        (n) => onProgress(Math.min(1, (at + n) / file.size)));
    } catch (e) { got = null; }
    if (got && got.body.done) return got.body.videos;
    if (got && got.status === 200) { at = got.body.received; misses = 0; continue; }
    if (got && got.status === 404) throw new Error(got.body.detail || 'That upload has expired. Add the video again.');
    if (got && typeof got.body.received === 'number') at = got.body.received;
    if (got && ![409, 502, 503, 504].includes(got.status)) throw new Error(got.body.detail || `The upload stopped (${got.status}).`);
    if (++misses > 5) throw new Error('The connection kept dropping. Try again on better Wi-Fi.');
    await new Promise((d) => setTimeout(d, 1000 * misses));
  }
};

const AdProof = ({ id }) => {
  const { user } = useAuth();
  const edit = can(user, 'ads.edit');
  const [got, setGot] = React.useState(null);
  const [error, setError] = React.useState('');
  const [busy, setBusy] = React.useState(false);
  const [caption, setCaption] = React.useState('');
  const [sending, setSending] = React.useState(null);         // {name, done} while a video goes up
  const file = React.useRef(null);
  const clip = React.useRef(null);
  const base = `/api/ads/bookings/${encodeURIComponent(id)}/proof`;

  const load = React.useCallback(async () => {
    try { setGot(await adCall('GET', base)); setError(''); } catch (e) { setError(e.message); }
  }, [base]);
  React.useEffect(() => { load(); }, [load]);
  // While a video converts, look again now and then.
  const converting = !!(got && got.videos.some((v) => v.state === 'waiting' || v.state === 'converting'));
  React.useEffect(() => {
    if (!converting) return undefined;
    const t = setInterval(load, 10000);
    return () => clearInterval(t);
  }, [converting, load]);

  const addPhotos = async (files) => {
    setBusy(true);
    try {
      for (const f of files) {
        const r = await fetch(`/api/ads/photos?booking=${encodeURIComponent(id)}&caption=${encodeURIComponent(caption)}`, { method: 'POST', headers: { 'Content-Type': 'image/jpeg' }, body: await adShrink(f) });
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'That photo couldn\'t be added.');
      }
      setCaption('');
      showToast(files.length === 1 ? 'Photo added' : `${files.length} photos added`, 'ok');
    } catch (e) {
      showToast(e.name === 'InvalidStateError' ? 'That file isn\'t a photo this browser can read.' : e.message, 'err');
    } finally {
      setBusy(false);
      load();
    }
  };
  const removePhoto = async (p) => {
    if (!window.confirm('Remove this photo?')) return;
    try { await adCall('DELETE', p.src); load(); } catch (e) { showToast(e.message, 'err'); }
  };
  const addVideos = async (files) => {
    const big = files.find((f) => f.size > AD_VIDEO_MAX);
    if (big) { showToast(`${big.name} is over 2 GB. Send a shorter one.`, 'err'); return; }
    try {
      for (const f of files) {
        setSending({ name: f.name, done: 0 });
        await adSendVideo(id, f, caption, (done) => setSending({ name: f.name, done }));
      }
      setCaption('');
      showToast(files.length === 1 ? 'Video added. It\'s being converted so it plays anywhere.' : `${files.length} videos added`, 'ok');
    } catch (e) {
      showToast(e.message, 'err');
    } finally {
      setSending(null);
      load();
    }
  };
  const editCaption = async (thing) => {
    const text = window.prompt('Caption: when and where it was taken', thing.caption || '');
    if (text === null) return;
    try { await adCall('PATCH', thing.src, { caption: text }); load(); } catch (e) { showToast(e.message, 'err'); }
  };
  const changeVideo = async (what, arg) => {
    if (what === 'caption') { editCaption(arg); return; }
    if (what === 'DELETE' && !window.confirm('Remove this video? The brand\'s link to it stops working.')) return;
    try { await adCall(what, arg, what === 'POST' ? {} : undefined); load(); } catch (e) { showToast(e.message, 'err'); }
  };

  const b = got && got.booking;
  const r = got && got.report;
  return (
    <AppShell current="advertising">
      <PageHeader
        crumbs={[{ label: 'Advertising', href: '/advertising' }, { label: 'Proof of play' }]}
        title={b ? `${b.brand} at ${got.place}` : 'Proof of play'}
        subtitle={b ? `${adDates(b.startDate, b.endDate)}${b.state === 'on' ? '. Still running.' : ''}` : ''}
        actions={b && (
          <React.Fragment>
            <Button size="sm" icon={<Icon.download size={12} />} onClick={() => { window.location.href = `${base}.csv`; }}>Spreadsheet</Button>
            <Button size="sm" variant="primary" onClick={() => window.open(`${base}.html`, '_blank', 'noopener')}>Report for the brand</Button>
          </React.Fragment>
        )}
      />
      <AdPage>
        {error && <Card padding={16}><AdNote tone="err">{error}</AdNote></Card>}
        {!got && !error && <Card padding={20}><AdNote>Loading…</AdNote></Card>}
        {got && (
          <React.Fragment>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 1fr))', gap: 12 }}>
              <StatCard label="Plays" value={r.plays.toLocaleString('en-GB')} />
              <StatCard label="On screen" value={adLong(r.seconds)} />
              <StatCard label="Screens" value={r.screens.length} />
              <StatCard label="Share of the loop" value={r.share == null ? '0%' : `${r.share}%`} sub={`${b.share}% booked`} />
            </div>
            <AdHeading>Day by day</AdHeading>
            {r.days.length
              ? <AdTable head={['Date', 'Screens', 'Plays', 'On screen']} rows={[...r.days].reverse().map((d) => [adDay(d.date, true), d.screens, d.plays.toLocaleString('en-GB'), adLong(d.seconds)])} />
              : <Card padding={16}><AdNote>It hasn't started yet.</AdNote></Card>}
            {r.screens.length > 0 && (
              <React.Fragment>
                <AdHeading>Screen by screen</AdHeading>
                <AdTable head={['Screen', 'Days', 'Plays', 'On screen']} rows={r.screens.map((s) => [s.name, s.days, s.plays.toLocaleString('en-GB'), adLong(s.seconds)])} />
              </React.Fragment>
            )}
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 6, flexWrap: 'wrap' }}>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 600, color: 'var(--ink-0)', flex: 1 }}>Photos and videos</h2>
              {edit && <Button size="sm" icon={<Icon.plus size={12} />} disabled={busy || !!sending} onClick={() => file.current.click()}>{busy ? 'Adding…' : 'Add photos'}</Button>}
              {edit && <Button size="sm" icon={<Icon.video size={12} />} disabled={busy || !!sending} onClick={() => clip.current.click()}>Add video</Button>}
              <input ref={file} type="file" accept="image/*" multiple style={{ display: 'none' }}
                     onChange={(e) => { const f = [...e.target.files]; e.target.value = ''; if (f.length) addPhotos(f); }} />
              <input ref={clip} type="file" accept="video/*,.mov,.mp4,.m4v" multiple style={{ display: 'none' }}
                     onChange={(e) => { const f = [...e.target.files]; e.target.value = ''; if (f.length) addVideos(f); }} />
            </div>
            {edit && (
              <AdLabel label="Caption for what you add next">
                <input style={adBox} value={caption} maxLength={160} disabled={busy || !!sending}
                       placeholder="When and where it was taken, e.g. Mon 15 Dec, 2 pm, by the entrance"
                       onChange={(e) => setCaption(e.target.value)} />
              </AdLabel>
            )}
            {sending && (
              <Card padding={12}>
                <AdNote>Sending {sending.name}: {Math.round(sending.done * 100)}%. Keep this page open until it's done.</AdNote>
                <div style={{ height: 4, background: 'var(--ink-8)', borderRadius: 2, marginTop: 8, overflow: 'hidden' }}>
                  <div style={{ height: '100%', width: `${Math.round(sending.done * 100)}%`, background: 'var(--accent)', transition: 'width .2s' }} />
                </div>
              </Card>
            )}
            {got.photos.length > 0 && <AdPictures pics={got.photos} zone={got.zone} onRemove={edit ? removePhoto : null} onCaption={edit ? editCaption : null} />}
            {got.videos.length > 0 && (
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(220px, 1fr))', gap: 12 }}>
                {got.videos.map((v) => <AdVideo key={v.id} v={v} zone={got.zone} edit={edit} onChange={changeVideo} />)}
              </div>
            )}
            {!got.photos.length && !got.videos.length && <AdNote>Photos and videos of the screens in store go in the brand's report.</AdNote>}
            <AdNote>Counted from what each screen reports it's playing. Time a screen is off or offline isn't counted, and neither is today's last couple of minutes.</AdNote>
          </React.Fragment>
        )}
      </AdPage>
    </AppShell>
  );
};

const AdBillboardProof = () => {
  const day = (n) => new Date(Date.now() - n * 864e5).toLocaleDateString('en-CA', { timeZone: 'America/New_York' });
  const [q, setQ] = React.useState({ from: day(6), to: day(0), brand: '' });
  const [got, setGot] = React.useState(null);
  const [error, setError] = React.useState('');
  const args = `from=${q.from}&to=${q.to}`;
  React.useEffect(() => {
    let stale = false;
    adCall('GET', `/api/ads/billboard/proof?${args}`)
      .then((x) => { if (!stale) { setGot(x); setError(''); } }, (e) => { if (!stale) setError(e.message); });
    return () => { stale = true; };
  }, [args]);
  const set = (k) => (e) => setQ({ ...q, [k]: e.target.value });
  const ran = got && got.days.some((d) => d.seconds || d.pictures);
  return (
    <AppShell current="advertising">
      <PageHeader
        crumbs={[{ label: 'Advertising', href: '/advertising' }, { label: 'Proof of play' }]}
        title="Times Square" subtitle="When the billboard was running, with a picture an hour from the Mac that drives it."
        actions={<Button size="sm" variant="primary" disabled={!ran} onClick={() => window.open(`/api/ads/billboard/proof.html?${args}&brand=${encodeURIComponent(q.brand)}`, '_blank', 'noopener')}>Report for the brand</Button>}
      />
      <AdPage>
        <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(150px, 220px))', gap: 12 }}>
          <AdLabel label="First day"><input style={adBox} type="date" value={q.from} max={q.to} onChange={set('from')} /></AdLabel>
          <AdLabel label="Last day"><input style={adBox} type="date" value={q.to} onChange={set('to')} /></AdLabel>
          <AdLabel label="Brand, for the report"><input style={adBox} value={q.brand} maxLength={60} onChange={set('brand')} /></AdLabel>
        </div>
        {error && <AdNote tone="err">{error}</AdNote>}
        {got && !ran && !error && <Card padding={16}><AdNote>Nothing recorded on these days. It starts once Creator is playing the billboard page, and pictures start once the Mac has its watcher installed.</AdNote></Card>}
        {ran && (
          <React.Fragment>
            <AdTable head={['Date', 'Running', 'Pictures']} rows={[...got.days].reverse().map((d) => [adDay(d.date, true), adLong(d.seconds), d.pictures])} />
            {got.pictures.length > 0 && <React.Fragment><AdHeading>Pictures</AdHeading><AdPictures pics={got.pictures} /></React.Fragment>}
          </React.Fragment>
        )}
      </AdPage>
    </AppShell>
  );
};

const Advertising = ({ view, id }) => view === 'proof' && id ? <AdProof id={id} />
  : view === 'billboard' ? <AdBillboardProof /> : <AdMain />;
