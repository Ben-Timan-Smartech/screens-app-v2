// Remote console for in-store Windows PCs (tm:rw Screens for Windows), on a
// PC's screen page. Owner and Super Admins. The card shows whether the PC's
// console is allowed; the window shows a live screenshot, one-click checks, a
// PowerShell box and the audit log. While the window is open it asks the
// server every 2 s with ?watch=1, which makes the PC hold a request (commands
// land in about a second) and send a screenshot every 3 s. Server side:
// pc_console.py and the /api/console routes in serve.py.

const PC_CONSOLE_CHECKS = [
  { check: 'system', label: 'System info' },
  { check: 'logs', label: 'App log' },
  { check: 'events', label: 'Windows errors' },
  { check: 'updates', label: 'Windows Update' },
];

const PC_CONSOLE_STATUS = {
  queued:  { label: 'Waiting',  fg: 'var(--ink-3)', bg: 'var(--ink-8)' },
  sent:    { label: 'Running',  fg: 'var(--warn)',  bg: 'var(--warn-bg)' },
  done:    { label: 'Done',     fg: 'var(--ok, #16A34A)', bg: 'rgba(22,163,74,0.12)' },
  failed:  { label: 'Failed',   fg: '#EF4444', bg: 'rgba(239,68,68,0.12)' },
  timeout: { label: 'Timed out', fg: '#EF4444', bg: 'rgba(239,68,68,0.12)' },
  lost:    { label: 'No answer', fg: 'var(--ink-3)', bg: 'var(--ink-8)' },
};

const pcConsoleAgo = (sec) => {
  if (!sec) return 'never';
  const d = Math.max(0, Date.now() / 1000 - sec);
  if (d < 60) return 'just now';
  if (d < 3600) return `${Math.round(d / 60)} min ago`;
  if (d < 86400) return `${Math.round(d / 3600)} h ago`;
  return new Date(sec * 1000).toLocaleDateString();
};

const pcConsoleTime = (sec) => {
  if (!sec) return '—';
  try {
    return new Date(sec * 1000).toLocaleString([], { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit' });
  } catch { return '—'; }
};

const pcConsoleFetch = async (url, body) => {
  const res = await fetch(url, body === undefined ? undefined : {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error || `HTTP ${res.status}`);
  return data;
};

const PcConsoleCard = ({ deviceId, screenName }) => {
  const [state, setState] = React.useState(null);
  const [err, setErr] = React.useState(null);
  const [open, setOpen] = React.useState(false);
  const [busy, setBusy] = React.useState(false);
  const base = `/api/console/${encodeURIComponent(deviceId)}`;

  const load = React.useCallback(async () => {
    try { setState(await pcConsoleFetch(base)); setErr(null); }
    catch (e) { setErr(e.message); }
  }, [base]);

  React.useEffect(() => {
    load();
    const t = setInterval(load, 15000);
    return () => clearInterval(t);
  }, [load]);

  const allow = async (fingerprint) => {
    setBusy(true);
    try {
      await pcConsoleFetch(`${base}/pairing`, { action: 'allow', fingerprint });
      showToast(`Console allowed (code ${fingerprint})`, 'ok');
      await load();
    } catch (e) { showToast(`Couldn't allow: ${e.message}`, 'err'); }
    finally { setBusy(false); }
  };

  const forget = async () => {
    if (!window.confirm('Switch off the console for this PC? It will have to be allowed again.')) return;
    setBusy(true);
    try {
      await pcConsoleFetch(`${base}/pairing`, { action: 'forget' });
      showToast('Console switched off for this PC', 'ok');
      await load();
    } catch (e) { showToast(`Couldn't switch off: ${e.message}`, 'err'); }
    finally { setBusy(false); }
  };

  const line = { fontSize: 12, color: 'var(--ink-2)', lineHeight: 1.5 };
  const hint = { fontSize: 11, color: 'var(--ink-4)', lineHeight: 1.45, marginTop: 6 };

  return (
    <Card padding={16}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 10 }}>
        <div style={{ flex: 1, fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Remote console</div>
        {state?.paired && (
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 11, color: 'var(--ink-3)' }}>
            <StatusDot status={state.online ? 'online' : 'offline'} /> {state.online ? 'Online' : 'Offline'}
          </span>
        )}
      </div>
      {!state ? (
        <div style={line}>{err ? `Couldn't load: ${err}` : 'Loading…'}</div>
      ) : state.paired ? (
        <>
          <div style={line}>On, code <span className="mono">{state.fingerprint}</span></div>
          <div style={hint}>
            Allowed by {state.pairedBy || '?'} on {pcConsoleTime(state.pairedAt)}.
            {' '}Last checked in {pcConsoleAgo(state.lastPollAt)}.
          </div>
          <div style={{ display: 'flex', gap: 8, marginTop: 10, alignItems: 'center' }}>
            <Button variant="primary" size="sm" onClick={() => setOpen(true)}>Open console</Button>
            <span style={{ flex: 1 }} />
            <button onClick={forget} disabled={busy} style={{
              fontSize: 11, color: 'var(--ink-4)', background: 'none', border: 'none', cursor: 'pointer', padding: 0,
            }}>Switch off</button>
          </div>
          {state.pending?.length > 0 && (
            <div style={{ ...hint, color: 'var(--warn)' }}>
              Another key is asking for this PC (code {state.pending.map((p) => p.fingerprint).join(', ')}). Ignore it unless the PC's app was reinstalled. If it was, switch off, then allow the new code.
            </div>
          )}
        </>
      ) : state.pending?.length ? (
        <>
          {state.pending.length > 1 && (
            <div style={{ ...hint, marginTop: 0, marginBottom: 8, color: 'var(--warn)' }}>
              More than one key is asking. Allow only the code this PC's staff menu shows.
            </div>
          )}
          {state.pending.map((p) => (
            <div key={p.fingerprint} style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}>
              <div style={{ flex: 1, minWidth: 0 }}>
                <div style={line}>Asking for access, code <span className="mono">{p.fingerprint}</span></div>
                <div style={{ ...hint, marginTop: 0 }}>App {p.appVersion || '?'} · {pcConsoleAgo(p.lastSeen)}</div>
              </div>
              <Button variant="primary" size="sm" disabled={busy} onClick={() => allow(p.fingerprint)}>Allow</Button>
            </div>
          ))}
          <div style={hint}>Check the code matches the one in the PC's staff menu (Ctrl+Alt+Shift+S) before you allow it.</div>
        </>
      ) : (
        <>
          <div style={line}>Not set up yet.</div>
          <div style={hint}>The PC asks for access once its app has the console switched on. Its code then shows here to allow.</div>
        </>
      )}
      {open && <PcConsoleModal deviceId={deviceId} screenName={screenName} onClose={() => { setOpen(false); load(); }} />}
    </Card>
  );
};

const PcConsoleModal = ({ deviceId, screenName, onClose }) => {
  const [state, setState] = React.useState(null);
  const [err, setErr] = React.useState(null);
  const [command, setCommand] = React.useState('');
  const [sending, setSending] = React.useState(false);
  const [selected, setSelected] = React.useState(null);
  const [full, setFull] = React.useState({});
  const base = `/api/console/${encodeURIComponent(deviceId)}`;

  const load = React.useCallback(async () => {
    try { setState(await pcConsoleFetch(`${base}?watch=1`)); setErr(null); }
    catch (e) { setErr(e.message); }
  }, [base]);

  React.useEffect(() => {
    load();
    const t = setInterval(load, 2000);
    const onKey = (e) => { if (e.key === 'Escape') onClose(); };
    window.addEventListener('keydown', onKey);
    return () => { clearInterval(t); window.removeEventListener('keydown', onKey); };
  }, [load, onClose]);

  const send = async (payload, confirmText) => {
    if (confirmText && !window.confirm(confirmText)) return;
    setSending(true);
    try {
      const res = await pcConsoleFetch(`${base}/run`, payload);
      setSelected(res.entry.id);
      if (payload.command) setCommand('');
      await load();
    } catch (e) { showToast(`Couldn't send: ${e.message}`, 'err'); }
    finally { setSending(false); }
  };

  const entries = state?.entries || [];
  const current = entries.find((e) => e.id === selected) || entries.find((e) => e.kind !== 'pairing') || null;

  const loadFull = async (entry) => {
    try {
      const res = await pcConsoleFetch(`${base}/output/${entry.id}`);
      setFull((f) => ({ ...f, [entry.id]: res.output }));
    } catch (e) { showToast(`Couldn't load the full output: ${e.message}`, 'err'); }
  };

  const online = !!state?.online;
  const shotUrl = state?.screenshotAt ? `${base}/screenshot?t=${state.screenshotAt}` : null;
  const outputText = current ? (full[current.id] ?? current.output ?? '') : '';
  const chip = (status) => PC_CONSOLE_STATUS[status] || PC_CONSOLE_STATUS.queued;

  return (
    <div onClick={onClose} style={{
      position: 'fixed', inset: 0, zIndex: 40,
      background: 'rgba(9,9,11,0.5)', backdropFilter: 'blur(2px)',
      display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24,
    }}>
      <div onClick={(e) => e.stopPropagation()} style={{
        width: 'min(1240px, 96%)', height: 'min(820px, 92%)',
        background: 'var(--ink-10)', border: 'var(--border)', borderRadius: 14,
        display: 'flex', flexDirection: 'column', overflow: 'hidden',
        boxShadow: '0 24px 64px rgba(9,9,11,0.24)',
      }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '12px 16px', borderBottom: 'var(--border)' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>Remote console</div>
            <div style={{ fontSize: 11, color: 'var(--ink-4)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {screenName || deviceId} · runs as the PC's kiosk account · every command is logged
            </div>
          </div>
          <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 11, color: 'var(--ink-3)' }}>
            <StatusDot status={online ? 'online' : 'offline'} />
            {!state ? 'Connecting…' : online ? 'Online' : `Offline, last checked in ${pcConsoleAgo(state.lastPollAt)}`}
          </span>
          <Button variant="ghost" size="sm" title="Close" icon={<Icon.close size={14} />} onClick={onClose} />
        </div>

        <div style={{ flex: 1, display: 'grid', gridTemplateColumns: 'minmax(0, 1.25fr) minmax(0, 1fr)', minHeight: 0 }}>
          {/* Left: what the PC's screen shows, and the one-click checks. */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 12, padding: 16, borderRight: 'var(--border)', minWidth: 0, overflow: 'auto' }}>
            <div style={{
              aspectRatio: '16 / 9', width: '100%', background: '#09090B', borderRadius: 8,
              display: 'flex', alignItems: 'center', justifyContent: 'center', overflow: 'hidden',
            }}>
              {shotUrl ? (
                <img src={shotUrl} alt="The PC's screen" style={{ width: '100%', height: '100%', objectFit: 'contain' }} />
              ) : (
                <span style={{ fontSize: 12, color: '#A1A1AA', padding: 16, textAlign: 'center' }}>
                  {err ? `Couldn't reach the server: ${err}`
                    : !state?.paired ? 'The console is switched off for this PC.'
                    : online ? 'Waiting for the first screenshot. It can take up to 30 seconds after opening.'
                    : 'The PC is offline, so there is no screenshot.'}
                </span>
              )}
            </div>
            {state?.screenshotAt && (
              <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: -6 }}>Screenshot from {pcConsoleTime(state.screenshotAt)}</div>
            )}
            <div>
              <div style={{ fontSize: 11, color: 'var(--ink-4)', marginBottom: 6 }}>Checks</div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                {PC_CONSOLE_CHECKS.map((c) => (
                  <Button key={c.check} variant="secondary" size="sm" disabled={sending || !state?.paired}
                    onClick={() => send({ check: c.check })}>{c.label}</Button>
                ))}
              </div>
            </div>
            <div>
              <div style={{ fontSize: 11, color: 'var(--ink-4)', marginBottom: 6 }}>Restart</div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6 }}>
                <Button variant="secondary" size="sm" disabled={sending || !state?.paired}
                  onClick={() => send({ action: 'restartApp' }, 'Restart the tm:rw Screens app on this PC? The screen goes blank for a few seconds.')}>Restart app</Button>
                <Button variant="secondary" size="sm" disabled={sending || !state?.paired}
                  onClick={() => send({ action: 'reboot' }, 'Restart this PC? It is off the screen for a minute or two.')}>Restart PC</Button>
              </div>
            </div>
          </div>

          {/* Right: PowerShell, the output and the audit log. */}
          <div style={{ display: 'flex', flexDirection: 'column', minWidth: 0, minHeight: 0 }}>
            <div style={{ padding: 16, borderBottom: 'var(--border)' }}>
              <textarea
                value={command}
                onChange={(e) => setCommand(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter' && (e.ctrlKey || e.metaKey) && command.trim()) {
                    e.preventDefault(); send({ command });
                  }
                }}
                placeholder="PowerShell, e.g. Get-Process | Sort-Object CPU -Descending | Select-Object -First 10"
                spellCheck={false}
                rows={3}
                style={{
                  width: '100%', boxSizing: 'border-box', resize: 'vertical', fontFamily: 'var(--font-mono)',
                  fontSize: 12, padding: 8, borderRadius: 6, border: 'var(--border-strong)',
                  background: 'var(--ink-10)', color: 'var(--ink-1)',
                }}
              />
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginTop: 8 }}>
                <span style={{ flex: 1, fontSize: 11, color: 'var(--ink-4)' }}>Ctrl+Enter runs it. 60 second limit.</span>
                <Button variant="primary" size="sm" disabled={sending || !command.trim() || !state?.paired}
                  onClick={() => send({ command })}>{sending ? 'Sending…' : 'Run'}</Button>
              </div>
            </div>

            <div style={{ flex: '1 1 55%', minHeight: 0, display: 'flex', flexDirection: 'column', borderBottom: 'var(--border)' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, padding: '8px 16px', borderBottom: 'var(--border-faint)' }}>
                <span style={{ flex: 1, fontSize: 11, color: 'var(--ink-3)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                  {current ? current.text : 'Output'}
                </span>
                {current && current.exitCode != null && (
                  <span className="mono" style={{ fontSize: 11, color: 'var(--ink-4)' }}>exit {current.exitCode}</span>
                )}
                {current && current.shortened && current.hasFull && full[current.id] == null && (
                  <button onClick={() => loadFull(current)} style={{ fontSize: 11, color: 'var(--ink-2)', background: 'none', border: 'none', cursor: 'pointer', textDecoration: 'underline' }}>Show all</button>
                )}
              </div>
              <pre style={{
                flex: 1, margin: 0, overflow: 'auto', padding: '10px 16px', fontFamily: 'var(--font-mono)',
                fontSize: 11.5, lineHeight: 1.45, color: 'var(--ink-1)', whiteSpace: 'pre-wrap', wordBreak: 'break-word',
              }}>
                {!current ? 'Run a check or a command to see its output here.'
                  : current.status === 'queued' ? 'Waiting for the PC to pick it up…'
                  : current.status === 'sent' ? 'Running on the PC…'
                  : [current.error, outputText].filter(Boolean).join('\n\n') || '(no output)'}
                {current && current.truncated && '\n\n[Output cut at 64 KB]'}
              </pre>
            </div>

            <div style={{ flex: '1 1 45%', minHeight: 0, overflow: 'auto' }}>
              <div style={{ fontSize: 11, color: 'var(--ink-4)', padding: '8px 16px 4px' }}>Audit log</div>
              {entries.length === 0 ? (
                <div style={{ fontSize: 12, color: 'var(--ink-4)', padding: '6px 16px' }}>Nothing run yet.</div>
              ) : entries.map((e) => {
                const c = chip(e.status);
                const isSel = current && current.id === e.id;
                return (
                  <div key={e.id} onClick={() => e.kind !== 'pairing' && setSelected(e.id)} style={{
                    display: 'flex', alignItems: 'baseline', gap: 8, padding: '5px 16px',
                    borderBottom: 'var(--border-faint)', cursor: e.kind === 'pairing' ? 'default' : 'pointer',
                    background: isSel ? 'var(--ink-9)' : 'transparent',
                  }}>
                    <span className="tnum" style={{ fontSize: 11, color: 'var(--ink-4)', flexShrink: 0 }}>{pcConsoleTime(e.at)}</span>
                    <span style={{ fontSize: 11, color: 'var(--ink-3)', flexShrink: 0, maxWidth: 110, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{e.by}</span>
                    <span className={e.kind === 'run' ? 'mono' : undefined} style={{ flex: 1, minWidth: 0, fontSize: 11.5, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{e.text}</span>
                    {e.kind !== 'pairing' && (
                      <span style={{ flexShrink: 0, fontSize: 10, fontWeight: 600, color: c.fg, background: c.bg, padding: '1px 6px', borderRadius: 4 }}>{c.label}</span>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        </div>
      </div>
    </div>
  );
};

// A PC turned down the last Reboot, Restart player or Update, and why
// ("it only started 45 seconds ago"). Gone 10 minutes after.
const PC_REFUSED = {
  reboot: "The PC didn't reboot",
  restartPlayer: "The PC didn't restart the app",
  update: "The PC didn't look for an update",
};
const PcRefusedBanner = ({ screen }) => {
  const no = screen?.windows?.refused;
  if (!no || !PC_REFUSED[no.command]) return null;
  const ago = no.agoSec + (screen.secondsSinceHeartbeat || 0);
  if (ago > 600) return null;
  const when = ago < 60 ? 'Just now' : `${Math.round(ago / 60)} min ago`;
  return (
    <div role="status" style={{ padding: '9px 12px', borderRadius: 6, background: '#FEF3C7', fontSize: 11.5, color: '#92400E', lineHeight: 1.5, marginBottom: 10 }}>
      <strong>{PC_REFUSED[no.command]}:</strong> {no.why} <span style={{ opacity: 0.7, whiteSpace: 'nowrap' }}>· {when}</span>
    </div>
  );
};

Object.assign(window, { PcConsoleCard, PcConsoleModal, PcRefusedBanner });
