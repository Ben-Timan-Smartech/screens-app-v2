// PhoneSetup: set up a new screen from a phone.
//
// A tablet on its first-run setup screen shows a QR for /setup/<code>, which
// the server redirects to #/setup/<code>. Signing in happens on the page
// (Google Identity Services), so the hash route survives it. The page shows
// which tablet the code belongs to, asks for the store and screen code, and
// POSTs them to /api/setup/<code>. The tablet collects them on its next poll
// (every few seconds) and starts playing. #/setup with no code asks for the
// code, for when the camera won't scan or you're on a laptop.
//
// Built for a phone first: one column, full-width controls, nothing that
// needs the sidebar. The last store / concept / floor are kept for the
// session, so setting up a row of screens at one store is just the code each
// time.

const SETUP_LAST_KEY = 'screens.setup.last';
const MULTI_CONCEPT_CITIES = ['NYC', 'LDN'];   // mirrors LocationTaxonomy.kt

const setupLoadLast = () => {
  try { return JSON.parse(sessionStorage.getItem(SETUP_LAST_KEY) || 'null') || {}; }
  catch (_) { return {}; }
};
const setupSaveLast = (v) => {
  try { sessionStorage.setItem(SETUP_LAST_KEY, JSON.stringify(v)); } catch (_) { /* private mode */ }
};
const normaliseSetupCode = (raw) => (raw || '').replace(/[^A-Za-z0-9]/g, '').toUpperCase();

const SETUP_FIELD = {
  width: '100%', height: 44, fontSize: 16, color: 'var(--ink-1)',
  background: 'var(--ink-10)', border: 'var(--border-strong)',
  borderRadius: 4, padding: '0 12px', boxSizing: 'border-box',
};

const SetupPage = ({ children }) => (
  <div style={{ height: '100%', overflowY: 'auto', background: 'var(--bone)' }}>
    <div style={{ maxWidth: 480, margin: '0 auto', padding: '20px 16px 48px', boxSizing: 'border-box' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, marginBottom: 24 }}>
        <div style={{
          width: 32, height: 32, borderRadius: 8, background: 'var(--ink-1)', color: 'var(--bone)',
          display: 'flex', alignItems: 'center', justifyContent: 'center', fontSize: 15, fontWeight: 500,
        }}>S</div>
        <div style={{ fontSize: 14, color: 'var(--ink-3)' }}>Screens · Smartech Group</div>
      </div>
      {children}
    </div>
  </div>
);

const SetupTitle = ({ children, sub }) => (
  <div style={{ marginBottom: 20 }}>
    <div style={{ fontSize: 24, fontWeight: 500, color: 'var(--ink-1)', letterSpacing: -0.2 }}>{children}</div>
    {sub && <div style={{ fontSize: 14, color: 'var(--ink-3)', marginTop: 6, lineHeight: 1.45 }}>{sub}</div>}
  </div>
);

const SetupField = ({ label, hint, warn, children }) => (
  <label style={{ display: 'block', marginBottom: 16 }}>
    <div style={{ fontSize: 13, color: 'var(--ink-3)', marginBottom: 6 }}>{label}</div>
    {children}
    {warn && <div style={{ fontSize: 13, color: 'var(--warn)', marginTop: 6, lineHeight: 1.4 }}>{warn}</div>}
    {!warn && hint && <div style={{ fontSize: 13, color: 'var(--ink-4)', marginTop: 6, lineHeight: 1.4 }}>{hint}</div>}
  </label>
);

const SetupBigButton = ({ children, onClick, disabled, variant = 'primary' }) => (
  <Button variant={variant} size="lg" onClick={onClick} disabled={disabled}
    style={{ width: '100%', height: 48, fontSize: 16 }}>
    {children}
  </Button>
);

const SetupNote = ({ tone = 'info', children }) => {
  const tones = {
    info: ['var(--info-bg)', 'var(--ink-2)'],
    ok:   ['var(--ok-bg)', 'var(--ink-1)'],
    warn: ['var(--warn-bg)', 'var(--ink-1)'],
    err:  ['var(--err-bg)', 'var(--ink-1)'],
  };
  const [bg, fg] = tones[tone] || tones.info;
  return (
    <div style={{ background: bg, color: fg, borderRadius: 6, padding: '12px 14px', fontSize: 14, lineHeight: 1.45, marginBottom: 16 }}>
      {children}
    </div>
  );
};

// Code entry: #/setup with no code, or after a dead code.
const SetupCodeEntry = ({ initial = '' }) => {
  const [code, setCode] = React.useState(initial);
  const clean = normaliseSetupCode(code);
  const go = () => { if (clean.length >= 4) navigate('/setup/' + clean); };
  return (
    <div>
      <SetupField label="Code on the screen" hint="Six letters and numbers, shown under the QR on the screen's setup page.">
        <input type="text" value={code} autoFocus autoCapitalize="characters" autoComplete="off"
          spellCheck={false} maxLength={12} inputMode="text"
          onChange={e => setCode(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') go(); }}
          style={{ ...SETUP_FIELD, fontFamily: 'var(--font-mono)', letterSpacing: 3, textTransform: 'uppercase' }} />
      </SetupField>
      <SetupBigButton onClick={go} disabled={clean.length < 4}>Continue</SetupBigButton>
    </div>
  );
};

const PhoneSetup = ({ code: rawCode }) => {
  const { user } = useAuth();
  const code = normaliseSetupCode(rawCode);
  const [info, setInfo] = React.useState(null);      // GET /api/setup/<code>
  const [error, setError] = React.useState(null);    // 'unknown' | 'forbidden' | 'network'
  const [done, setDone] = React.useState(null);      // { name } after a successful POST
  const [saving, setSaving] = React.useState(false);
  const [saveError, setSaveError] = React.useState(null);
  const [, bump] = React.useState(0);

  const last = React.useMemo(setupLoadLast, []);
  const [storeId, setStoreId] = React.useState(last.storeId || '');
  const [concept, setConcept] = React.useState(last.concept || '');
  const [floor, setFloor] = React.useState(last.floor || '');
  const [table, setTable] = React.useState('');
  const [screenCode, setScreenCode] = React.useState('');

  // Custom stores arrive after first paint (refreshStoresFromServer).
  React.useEffect(() => {
    const h = () => bump(n => n + 1);
    window.addEventListener('stores-refresh', h);
    return () => window.removeEventListener('stores-refresh', h);
  }, []);

  React.useEffect(() => {
    if (!code) return;
    let alive = true;
    setInfo(null); setError(null); setDone(null); setSaveError(null);
    fetch(`/api/setup/${encodeURIComponent(code)}`, { credentials: 'include' })
      .then(async r => {
        const data = await r.json().catch(() => ({}));
        if (!alive) return;
        if (r.status === 404) setError('unknown');
        else if (r.status === 403) setError('forbidden');
        else if (!r.ok) setError('network');
        else setInfo(data);
      })
      .catch(() => { if (alive) setError('network'); });
    return () => { alive = false; };
  }, [code]);

  if (!code) {
    return (
      <SetupPage>
        <SetupTitle sub="Turn on the new screen and it shows a QR code. Scan it with your phone's camera, or type the code underneath it here.">
          Set up a screen
        </SetupTitle>
        <SetupCodeEntry />
      </SetupPage>
    );
  }

  if (!can(user, 'screens.push') || error === 'forbidden') {
    return (
      <SetupPage>
        <SetupTitle>Set up a screen</SetupTitle>
        <SetupNote tone="warn">
          Your account can't set up screens. Ask an admin to give you a role that can push to screens, then scan the code again.
        </SetupNote>
      </SetupPage>
    );
  }

  if (error === 'unknown') {
    return (
      <SetupPage>
        <SetupTitle>Set up a screen</SetupTitle>
        <SetupNote tone="warn">
          Code {code} has expired or doesn't exist. Codes last 30 minutes and the screen shows a new one by itself, so scan it again or type the new code.
        </SetupNote>
        <SetupCodeEntry />
      </SetupPage>
    );
  }

  if (error === 'network') {
    return (
      <SetupPage>
        <SetupTitle>Set up a screen</SetupTitle>
        <SetupNote tone="err">Couldn't reach the server. Check your phone's connection and try again.</SetupNote>
        <SetupBigButton variant="secondary" onClick={() => window.location.reload()}>Try again</SetupBigButton>
      </SetupPage>
    );
  }

  if (!info) {
    return (
      <SetupPage>
        <SetupTitle>Set up a screen</SetupTitle>
        <div style={{ fontSize: 14, color: 'var(--ink-3)' }}>Looking up code {code}…</div>
      </SetupPage>
    );
  }

  if (done || info.status === 'done') {
    const name = done ? done.name
      : [info.location?.storeId, info.location?.screenCode].filter(Boolean).join(' · ');
    return (
      <SetupPage>
        <SetupTitle>{done ? 'Screen set up' : 'Already set up'}</SetupTitle>
        <SetupNote tone="ok">
          {done
            ? <>{name} is set up. The screen picks this up within a few seconds and starts playing its splash. Add content to it from the CMS.</>
            : <>This screen was set up as {name}{info.doneBy ? ` by ${info.doneBy}` : ''}. It starts playing within a few seconds of being set up.</>}
        </SetupNote>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
          <SetupBigButton onClick={() => navigate('/setup')}>Set up another screen</SetupBigButton>
          <SetupBigButton variant="secondary" onClick={() => navigate('/dashboard')}>Go to the CMS</SetupBigButton>
        </div>
      </SetupPage>
    );
  }

  // ── The form ──────────────────────────────────────────────
  const tax = (typeof LOCATION_TAXONOMY !== 'undefined')
    ? LOCATION_TAXONOMY : { regions: [], cities: [], stores: [], concepts: [], floors: [], tables: [] };
  const store = tax.stores.find(s => s.id === storeId) || null;
  const city = store ? store.city : '';
  const region = (tax.cities.find(c => c.code === city) || {}).region || '';
  const atOffice = !!store && store.kind === 'office';
  const conceptApplies = !!store && MULTI_CONCEPT_CITIES.includes(city) && !atOffice;
  const floorApplies = !!store && city === 'NYC' && !atOffice;
  const tables = (tax.tables || []).filter(t => floor && t.startsWith(floor + '.'));

  const taken = (info.takenCodes || {})[storeId] || [];
  const duplicate = screenCode.trim() &&
    taken.some(c => c.toLowerCase() === screenCode.trim().toLowerCase());

  // Group the store list by city so a long list stays scannable on a phone.
  const byCity = tax.cities
    .map(c => ({ city: c.code, stores: tax.stores.filter(s => s.city === c.code) }))
    .filter(g => g.stores.length);
  const orphan = tax.stores.filter(s => !tax.cities.some(c => c.code === s.city));

  const ready = !!store && !!region && !!city && screenCode.trim().length > 0 && !saving;

  const submit = async () => {
    if (!ready) return;
    setSaving(true); setSaveError(null);
    const body = {
      region, city, storeId,
      concept: conceptApplies ? concept : '',
      floor: floorApplies ? floor : '',
      table: floorApplies ? table : '',
      screenCode: screenCode.trim(),
    };
    try {
      const r = await apiPost(`/api/setup/${encodeURIComponent(code)}`, body);
      if (r.ok) {
        setupSaveLast({ storeId, concept: body.concept, floor: body.floor });
        setDone({ name: r.data.name || `${storeId} · ${body.screenCode}` });
      } else if (r.status === 404) {
        setError('unknown');
      } else if (r.status === 409) {
        setInfo({ ...info, status: 'done', location: body });
      } else if (r.status === 403) {
        setError('forbidden');
      } else {
        setSaveError(r.data?.detail || r.data?.error || `Error ${r.status}`);
      }
    } catch (_) {
      setSaveError("Couldn't reach the server. Try again.");
    } finally {
      setSaving(false);
    }
  };

  const scr = info.screen || {};
  const device = [
    scr.deviceModel,
    scr.appVersion && `app ${scr.appVersion}${scr.appFlavor === 'legacy' ? ' (legacy)' : ''}`,
    scr.screenWidth && scr.screenHeight && `${scr.screenWidth}×${scr.screenHeight}`,
  ].filter(Boolean).join(' · ');

  return (
    <SetupPage>
      <SetupTitle sub="Pick where this screen is and give it a code. You can change any of this later from the CMS.">
        Set up a screen
      </SetupTitle>

      <div style={{
        border: 'var(--border)', borderRadius: 6, background: 'var(--paper)',
        padding: '12px 14px', marginBottom: 20, display: 'flex', alignItems: 'center', gap: 12,
      }}>
        <StatusDot status={scr.online ? 'online' : 'offline'} />
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: 14, color: 'var(--ink-1)' }}>
            Code <span style={{ fontFamily: 'var(--font-mono)', letterSpacing: 1.5 }}>{code}</span>
          </div>
          <div style={{ fontSize: 12.5, color: 'var(--ink-4)', marginTop: 2, overflowWrap: 'anywhere' }}>
            {device || 'Screen details not reported yet'}
          </div>
        </div>
      </div>

      <SetupField label="Store or office">
        <select style={SETUP_FIELD} value={storeId} disabled={saving}
          onChange={e => { setStoreId(e.target.value); setTable(''); }}>
          <option value="">Choose…</option>
          {byCity.map(g => (
            <optgroup key={g.city} label={g.city}>
              {g.stores.map(s => (
                <option key={s.id} value={s.id}>{s.kind === 'office' ? `${s.name} · Office` : s.name}</option>
              ))}
            </optgroup>
          ))}
          {orphan.map(s => <option key={s.id} value={s.id}>{s.name}</option>)}
        </select>
      </SetupField>

      {conceptApplies && (
        <SetupField label="Concept" hint="Sets the splash. Optional: with none, the screen plays the city's default.">
          <select style={SETUP_FIELD} value={concept} disabled={saving} onChange={e => setConcept(e.target.value)}>
            <option value="">None (city default)</option>
            {tax.concepts.map(c => <option key={c} value={c}>{c}</option>)}
          </select>
        </SetupField>
      )}

      {floorApplies && (
        <div style={{ display: 'grid', gridTemplateColumns: 'minmax(0,1fr) minmax(0,1fr)', gap: 10 }}>
          <SetupField label="Floor (optional)">
            <select style={SETUP_FIELD} value={floor} disabled={saving}
              onChange={e => { setFloor(e.target.value); setTable(''); }}>
              <option value="">None</option>
              {(tax.floors || []).map(f => <option key={f} value={f}>{f}</option>)}
            </select>
          </SetupField>
          <SetupField label="Table (optional)">
            <select style={SETUP_FIELD} value={table} disabled={saving || !floor} onChange={e => setTable(e.target.value)}>
              <option value="">None</option>
              {tables.map(t => <option key={t} value={t}>{t}</option>)}
            </select>
          </SetupField>
        </div>
      )}

      <SetupField
        label="Screen code"
        hint={taken.length ? `Already used at this store: ${taken.join(', ')}` : 'How the team refers to this screen, e.g. B2 or gf.cs.L.'}
        warn={duplicate ? `${screenCode.trim()} is already used by another screen at this store. You can still use it, but the two will be hard to tell apart.` : null}>
        <input type="text" value={screenCode} disabled={saving} maxLength={40}
          autoCapitalize="none" autoComplete="off" spellCheck={false}
          onChange={e => setScreenCode(e.target.value)}
          onKeyDown={e => { if (e.key === 'Enter') submit(); }}
          style={SETUP_FIELD} />
      </SetupField>

      {saveError && <SetupNote tone="err">{saveError}</SetupNote>}

      <SetupBigButton onClick={submit} disabled={!ready}>
        {saving ? 'Setting up…' : 'Set up screen'}
      </SetupBigButton>
    </SetupPage>
  );
};

Object.assign(window, { PhoneSetup });
