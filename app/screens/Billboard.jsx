/* eslint-disable */
// Billboard: the Times Square marquee. SEDNA Creator plays a page from this
// server (the private link below), so what's on the board changes from here
// instead of over a remote desktop.
//
// In beta: owner only (billboard.* in auth.py) until it goes live.
//
// Bookings stay in the Billboard Scheduler. The CMS reads them from there and
// keeps no copy of its own, so the two can't drift apart.

const bbAgo = (ts) => {
  if (!ts) return '';
  const s = Math.max(0, Math.round(Date.now() / 1000 - ts));
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
};

const bbWhen = (ts) => ts ? new Date(ts * 1000).toLocaleString(undefined, {
  day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit',
}) : '';

const bbPlayer = (ua) => {
  if (!ua) return 'Unknown';
  let m = ua.match(/(?:Chrome|Chromium)\/(\d+)/);
  if (m) return `Chrome ${m[1]}`;
  m = ua.match(/Version\/([\d.]+).*Safari/);
  if (m) return `Safari ${m[1]}`;
  m = ua.match(/AppleWebKit\/([\d.]+)/);
  if (m) return `WebKit ${m[1]}`;
  return ua.slice(0, 60);
};

const bbDur = (sec) => {
  if (sec == null) return '';
  const d = Math.floor(sec / 86400), h = Math.floor(sec / 3600) % 24, m = Math.floor(sec / 60) % 60;
  return d ? `${d} day${d === 1 ? '' : 's'} ${h} h` : h ? `${h} h ${m} min` : `${m} min`;
};

const bbClock = (skew) => {
  if (skew == null) return 'Unknown';
  const a = Math.abs(skew);
  if (a < 5) return 'Correct';
  return `${Math.round(a)} s ${skew > 0 ? 'fast' : 'slow'}`;
};

const BbCode = ({ children }) => (
  <div style={{
    fontFamily: 'var(--font-mono, monospace)', fontSize: 12, padding: '9px 11px', borderRadius: 6,
    background: 'var(--ink-9)', border: 'var(--border)', color: 'var(--ink-1)', overflowWrap: 'anywhere', marginBottom: 10,
  }}>{children}</div>
);

const bbYes = (answer) => answer === 'probably' ? 'Yes' : answer === 'maybe' ? 'Maybe' : 'No';

const BbRow = ({ label, children, tone }) => (
  <div style={{ display: 'flex', gap: 12, padding: '7px 0', borderBottom: 'var(--border-faint)', fontSize: 13 }}>
    <div style={{ width: 150, flexShrink: 0, color: 'var(--ink-4)' }}>{label}</div>
    <div style={{ flex: 1, minWidth: 0, color: tone === 'err' ? 'var(--err)' : tone === 'ok' ? 'var(--ok)' : 'var(--ink-1)', overflowWrap: 'anywhere' }}>{children}</div>
  </div>
);

const BbPreview = ({ link, layout }) => {
  const box = React.useRef(null);
  const [w, setW] = React.useState(0);
  React.useEffect(() => {
    const measure = () => setW(box.current ? box.current.clientWidth : 0);
    measure();
    window.addEventListener('resize', measure);
    return () => window.removeEventListener('resize', measure);
  }, []);
  const cw = (layout && layout.canvas.width) || 3840;
  const ch = (layout && layout.canvas.height) || 2160;
  const scale = w ? w / cw : 0;
  return (
    <div ref={box} style={{ width: '100%', aspectRatio: `${cw} / ${ch}`, background: '#000', borderRadius: 8, overflow: 'hidden', position: 'relative' }}>
      {scale > 0 && (
        <iframe
          title="Billboard preview"
          src={`${link}?preview=1`}
          referrerPolicy="no-referrer"
          style={{ width: cw, height: ch, border: 0, transform: `scale(${scale})`, transformOrigin: '0 0', position: 'absolute', left: 0, top: 0 }}
        />
      )}
    </div>
  );
};

const Billboard = () => {
  const vp = useViewport();
  const [data, setData] = React.useState(null);
  const [error, setError] = React.useState('');
  const [busy, setBusy] = React.useState(false);

  const load = React.useCallback(async () => {
    try {
      const r = await fetch('/api/billboard', { cache: 'no-store' });
      if (!r.ok) throw new Error(r.status === 403 ? 'You don\'t have access to the billboard.' : `HTTP ${r.status}`);
      setData(await r.json());
      setError('');
    } catch (e) {
      setError(e.message || 'Couldn\'t load the billboard.');
    }
  }, []);

  React.useEffect(() => {
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, [load]);

  const makeLink = async () => {
    if (data && data.hasLink && !window.confirm('Make a new link? The current one stops working straight away, so Creator needs the new one pasted in.')) return;
    setBusy(true);
    try {
      const r = await fetch('/api/billboard/link', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setData(await r.json());
      showToast('Billboard link ready', 'ok');
    } catch (e) {
      showToast(`Couldn't make the link: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const makeWatcherKey = async () => {
    if (data && data.watcher && data.watcher.hasKey && !window.confirm('Make a new install command? The watcher on the Mac stops checking in until the new one is run there.')) return;
    setBusy(true);
    try {
      const r = await fetch('/api/billboard/watcher-key', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      setData(await r.json());
    } catch (e) {
      showToast(`Couldn't set up the watcher: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const copy = async (text, what) => {
    try {
      await navigator.clipboard.writeText(text);
      showToast(`${what} copied`, 'ok');
    } catch (_) {
      window.prompt('Copy this link:', text);
    }
  };

  const s = data && data.summary;
  const w = (data && data.watcher) || {};
  const ws = w.summary || {};
  const wl = ws.latest;
  const eng = s && s.engine;
  const pad = vp.isCompact ? '12px 14px 32px' : '20px 24px 40px';

  return (
    <AppShell current="advertising">
      <PageHeader
        crumbs={[{ label: 'Advertising', href: '/advertising' }, { label: 'Billboard' }]}
        title={<span style={{ display: 'inline-flex', alignItems: 'center', gap: 8 }}>Billboard <BetaTag /></span>}
        subtitle="Times Square. SEDNA Creator plays a page from here, so changes don't need the remote desktop."
        actions={<Button variant="secondary" size="sm" icon={<Icon.refresh size={12} />} onClick={load}>Refresh</Button>}
      />
      <div style={{ flex: 1, overflow: 'auto', padding: pad, display: 'flex', flexDirection: 'column', gap: 14, maxWidth: 1100 }}>
        {error && (
          <Card padding={16}><div style={{ fontSize: 13, color: 'var(--err)' }}>{error}</div></Card>
        )}
        {!data && !error && (
          <Card padding={20}><div style={{ fontSize: 13, color: 'var(--ink-4)' }}>Loading…</div></Card>
        )}

        {data && (
          <Card padding={vp.isCompact ? 14 : 18}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>Link for SEDNA Creator</div>
            {!data.hasLink && (
              <>
                <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.55, marginBottom: 12 }}>
                  No link yet. Make one, then add it in Creator as an HTML asset.
                </div>
                {data.canEdit
                  ? <Button variant="primary" size="sm" disabled={busy} onClick={makeLink}>Make the link</Button>
                  : <div style={{ fontSize: 12.5, color: 'var(--ink-4)' }}>An admin can make it.</div>}
              </>
            )}
            {data.hasLink && !data.link && (
              <div style={{ fontSize: 12.5, color: 'var(--ink-3)' }}>The link is set. Only admins can see it.</div>
            )}
            {data.link && (
              <>
                <div style={{
                  fontFamily: 'var(--font-mono, monospace)', fontSize: 12, padding: '9px 11px', borderRadius: 6,
                  background: 'var(--ink-9)', border: 'var(--border)', color: 'var(--ink-1)', overflowWrap: 'anywhere', marginBottom: 10,
                }}>{data.link}</div>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', marginBottom: 12 }}>
                  <Button variant="primary" size="sm" onClick={() => copy(data.link, 'Link')}>Copy link</Button>
                  <Button variant="secondary" size="sm" onClick={() => copy(`${data.link}?bg=transparent`, 'Transparent link')}>Copy transparent version</Button>
                  <Button variant="ghost" size="sm" disabled={busy} onClick={makeLink}>Make a new link</Button>
                </div>
                <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.6 }}>
                  In Creator: Assets &gt; Media &gt; HTML, paste the link, then put it in a quiet slot.
                  The transparent version shows Creator's background through the page, to check it can sit over a video.
                  Keep the link private: anyone with it can open the page.
                </div>
                {data.linkCreatedAt && (
                  <div style={{ fontSize: 11.5, color: 'var(--ink-4)', marginTop: 8 }}>
                    Made {bbWhen(data.linkCreatedAt)}{data.linkCreatedBy ? ` by ${data.linkCreatedBy}` : ''}
                  </div>
                )}
              </>
            )}
          </Card>
        )}

        {data && data.hasLink && (
          <Card padding={vp.isCompact ? 14 : 18}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>What the billboard reports</div>
            {!s || !s.lastSeenAt ? (
              <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.55 }}>
                Nothing yet. This fills in once Creator opens the link.
              </div>
            ) : (
              <div>
                <BbRow label="Last heard">{bbAgo(s.lastSeenAt)} ({bbWhen(s.lastSeenAt)})</BbRow>
                {eng && <>
                  <BbRow label="Player">{bbPlayer(eng.ua)}</BbRow>
                  <BbRow label="Page size">
                    {eng.viewport && `${eng.viewport.w} x ${eng.viewport.h}`}{eng.dpr ? ` at ${eng.dpr}x` : ''}
                    {eng.viewport && (eng.viewport.w !== 3840 || eng.viewport.h !== 2160) ? ' (the frame is 3840 x 2160, so the page scales to fit)' : ''}
                  </BbRow>
                  <BbRow label="Frame rate" tone={eng.fps && eng.fps < 25 ? 'err' : undefined}>{eng.fps ? `${eng.fps} fps` : 'not measured yet'}</BbRow>
                  <BbRow label="4K H.264 video" tone={eng.codecs && eng.codecs.h264_4k === 'probably' ? 'ok' : 'err'}>{bbYes(eng.codecs && eng.codecs.h264_4k)}</BbRow>
                  <BbRow label="4K plays smoothly" tone={eng.decode4k && eng.decode4k.smooth ? 'ok' : undefined}>
                    {eng.decode4k && eng.decode4k.supported != null
                      ? `${eng.decode4k.smooth ? 'Yes' : 'No'}${eng.decode4k.powerEfficient ? ', hardware decoding' : ''}`
                      : 'Not reported by this player'}
                  </BbRow>
                  <BbRow label="Graphics">{eng.gpu || 'Unknown'}</BbRow>
                  <BbRow label="Opened today">{eng.loadsToday ? `${eng.loadsToday} time${eng.loadsToday === 1 ? '' : 's'}` : 'Unknown'}</BbRow>
                  <BbRow label="Background">{eng.transparent ? 'Transparent' : 'Black'}</BbRow>
                  {eng.video && (
                    <BbRow label="Test video" tone={eng.video.error ? 'err' : undefined}>
                      {eng.video.w} x {eng.video.h}, {eng.video.playing ? 'playing' : 'not playing'}, dropped {eng.video.dropped} of {eng.video.total} frames
                      {eng.video.error ? ` (${eng.video.error})` : ''}
                    </BbRow>
                  )}
                </>}
                {s.lastError && (
                  <BbRow label="Last page error" tone="err">{s.lastError.message} ({bbAgo(s.lastError.at)})</BbRow>
                )}
              </div>
            )}
          </Card>
        )}

        {data && (
          <Card padding={vp.isCompact ? 14 : 18}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>Mac watcher</div>
            {!w.hasKey && (
              <>
                <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.55, marginBottom: 12 }}>
                  A small background check on the Mac that runs SEDNA. Every minute it tells the CMS whether SEDNA is running,
                  plus the displays, free disk and the Mac's clock. Every 5 minutes it sends a screenshot of what's on screen.
                </div>
                {data.canEdit
                  ? <Button variant="primary" size="sm" disabled={busy} onClick={makeWatcherKey}>Set up the watcher</Button>
                  : <div style={{ fontSize: 12.5, color: 'var(--ink-4)' }}>An admin can set it up.</div>}
              </>
            )}
            {w.hasKey && !ws.lastSeenAt && (
              w.install ? (
                <>
                  <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.55, marginBottom: 10 }}>
                    Install it once. On the Mac (over the remote desktop), open Terminal, paste this and press Return. No admin password needed.
                  </div>
                  <BbCode>{w.install}</BbCode>
                  <Button variant="primary" size="sm" onClick={() => copy(w.install, 'Install command')}>Copy command</Button>
                </>
              ) : (
                <div style={{ fontSize: 12.5, color: 'var(--ink-3)' }}>Waiting for the Mac to check in.</div>
              )
            )}
            {wl && (
              <div>
                <BbRow label="Status" tone={ws.stale ? 'err' : 'ok'}>
                  {ws.stale ? `Not heard from the Mac for ${bbAgo(ws.lastSeenAt).replace(' ago', '')}` : 'Checking in'}
                </BbRow>
                <BbRow label="Last heard">{bbAgo(ws.lastSeenAt)} ({bbWhen(ws.lastSeenAt)})</BbRow>
                <BbRow label="SEDNA" tone={(wl.sedna || []).length ? 'ok' : 'err'}>
                  {(wl.sedna || []).length ? `Running: ${wl.sedna.join(', ')}` : 'Not running'}
                </BbRow>
                <BbRow label="Mac">{[wl.host, wl.macos && `macOS ${wl.macos}`, wl.model].filter(Boolean).join(', ') || 'Unknown'}</BbRow>
                <BbRow label="Up for">{wl.uptimeS != null ? bbDur(wl.uptimeS) : 'Unknown'}</BbRow>
                <BbRow label="Displays">{(wl.displays || []).length ? wl.displays.map((d) => `${d.name} (${d.res})`).join(', ') : 'None reported'}</BbRow>
                <BbRow label="Free disk" tone={wl.diskFreeGB != null && wl.diskFreeGB < 10 ? 'err' : undefined}>
                  {wl.diskFreeGB != null ? `${wl.diskFreeGB} GB of ${wl.diskTotalGB} GB` : 'Unknown'}
                </BbRow>
                <BbRow label="Clock" tone={wl.clockSkewS != null && Math.abs(wl.clockSkewS) >= 5 ? 'err' : undefined}>{bbClock(wl.clockSkewS)}</BbRow>
                {wl.shotError && <BbRow label="Screenshot" tone="err">{wl.shotError}</BbRow>}
              </div>
            )}
            {w.shotAt && (
              <div style={{ marginTop: 12 }}>
                <a href={`/api/billboard/watcher/shot?t=${w.shotAt}`} target="_blank" rel="noopener">
                  <img src={`/api/billboard/watcher/shot?t=${w.shotAt}`} alt="The Mac's screen"
                       style={{ width: '100%', borderRadius: 8, border: 'var(--border)', display: 'block' }} />
                </a>
                <div style={{ fontSize: 11.5, color: 'var(--ink-4)', marginTop: 6, lineHeight: 1.5 }}>
                  Screenshot {bbAgo(w.shotAt)}. If it shows only the desktop background, allow /bin/bash under
                  System Settings &gt; Privacy &amp; Security &gt; Screen Recording on the Mac.
                </div>
              </div>
            )}
            {w.install && ws.lastSeenAt && (
              <details style={{ marginTop: 12, fontSize: 12.5, color: 'var(--ink-3)' }}>
                <summary style={{ cursor: 'pointer' }}>Install again, or remove</summary>
                <div style={{ marginTop: 8 }}>Install or update:</div>
                <BbCode>{w.install}</BbCode>
                <div>Remove from the Mac:</div>
                <BbCode>{w.uninstall}</BbCode>
                <Button variant="ghost" size="sm" disabled={busy} onClick={makeWatcherKey}>Make a new install command</Button>
              </details>
            )}
          </Card>
        )}

        {data && data.link && (
          <Card padding={vp.isCompact ? 14 : 18}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 4 }}>Preview</div>
            <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.55, marginBottom: 10 }}>
              The whole 3840 x 2160 frame. Only the two coloured rows are on the sign; on the board they join into one line.
            </div>
            <BbPreview link={data.link} layout={data.layout} />
          </Card>
        )}

        {data && (
          <Card padding={vp.isCompact ? 14 : 18}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>Bookings</div>
            <div style={{ fontSize: 12.5, color: 'var(--ink-3)', lineHeight: 1.6, marginBottom: data.schedulerUrl ? 12 : 0 }}>
              Bookings and creatives stay in the Billboard Scheduler. The CMS will read them from there rather than keep its own copy,
              so a change made in the Scheduler is what plays on the board.
            </div>
            {data.schedulerUrl && (
              <Button variant="secondary" size="sm" onClick={() => window.open(data.schedulerUrl, '_blank', 'noopener')}>Open Billboard Scheduler</Button>
            )}
          </Card>
        )}
      </div>
    </AppShell>
  );
};

window.Billboard = Billboard;
