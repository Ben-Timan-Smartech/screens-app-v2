/* eslint-disable */
// Content Library — brand view with upload flow as interactive sub-state.

// Friendly aspect-ratio label. Approximates common ratios; falls back to
// raw "WxH" when nothing matches.
const aspectLabel = (w, h) => {
  if (!w || !h) return null;
  const r = w / h;
  const close = (a, b) => Math.abs(a - b) < 0.02;
  if (close(r, 16 / 9))  return '16:9';
  if (close(r, 9 / 16))  return '9:16';
  if (close(r, 4 / 3))   return '4:3';
  if (close(r, 3 / 4))   return '3:4';
  if (close(r, 1))       return '1:1';
  if (close(r, 21 / 9))  return '21:9';
  return null;
};

// Small standardisation so common dimensions render with the canonical label
// (e.g. 1920x1080 → "1080p"). Anything non-canonical falls through to raw px.
const dimensionLabel = (w, h) => {
  if (!w || !h) return null;
  if (w === 1920 && h === 1080) return '1080p';
  if (w === 1080 && h === 1920) return '1080p · vertical';
  if (w === 1280 && h === 720)  return '720p';
  if (w === 3840 && h === 2160) return '4K';
  return `${w}×${h}`;
};

// v0.1.71: orientation + resolution resolvers for the list-view columns.
// Prefer the scanned MP4 dimensions (exact); fall back to the tm:rw-
// supplied orientation/resolution strings — the only source for
// pending-sync videos that aren't in the Drive scan yet.
const orientationLabel = (v) => {
  if (v.width && v.height) {
    if (v.width > v.height) return 'Landscape';
    if (v.height > v.width) return 'Portrait';
    return 'Square';
  }
  const o = (v.tmrwOrientation || '').toLowerCase();
  if (o.startsWith('land')) return 'Landscape';
  if (o.startsWith('port')) return 'Portrait';
  if (o.startsWith('sq'))   return 'Square';
  return v.tmrwOrientation || '—';
};
const resolutionLabel = (v) => {
  if (v.width && v.height) return dimensionLabel(v.width, v.height);
  return v.tmrwResolution || '—';
};

// isHeavy / heavyReasons / heavyBadge are defined in data.jsx and attached to
// window (shared with ScreenDetail so the "needs re-encoding" logic lives in one
// place). Referenced here as globals.

// v0.1.71: shared column template for the list-view header + rows so they
// stay aligned. Columns: Product Name · Size · Length · Orientation ·
// Resolution · SKU Name · (selection check).
const LIST_GRID = 'minmax(160px, 1.6fr) 76px 72px 104px 120px minmax(120px, 1fr) 28px';

// ─────────────────────────────────────────────────────────────
// v0.1.77: product packshot. When a video's product (tm:rw SKU) has a main
// image, the server hands us `packshotUrl` (a small public Drive thumbnail).
// Show it as the Content Library thumbnail; on no image or a load error fall
// straight back to the generated <Thumbnail> so the cell is never empty.
// `fit="contain"` + white backing reads like a proper on-white packshot.
const ProductThumb = ({ v, fit = 'contain', ...thumbProps }) => {
  const [failed, setFailed] = React.useState(false);
  // v0.2.14: a still-image content item IS its own thumbnail — render the
  // image (served via the same /media route the player uses). `cover` fills
  // the 16/9 cell; on a load error fall back to the generated thumbnail.
  if (v && v.type === 'image' && v.mediaUrl && !failed) {
    return (
      <img
        src={v.mediaUrl}
        alt={v.title || 'image'}
        loading="lazy"
        onError={() => setFailed(true)}
        style={{ width: '100%', height: '100%', objectFit: 'cover', background: '#0a0a0a', display: 'block' }}
      />
    );
  }
  if (v && v.packshotUrl && !failed) {
    return (
      <img
        src={v.packshotUrl}
        alt={v.productLine || v.title || 'product'}
        loading="lazy"
        onError={() => setFailed(true)}
        style={{ width: '100%', height: '100%', objectFit: fit, background: '#fff', display: 'block' }}
      />
    );
  }
  return <Thumbnail {...thumbProps} />;
};

// Video tile — real first-frame thumbnail + click-to-preview.
//
// Behaviour:
//   • Click the thumbnail (or play button) → open preview modal.
//   • Click anywhere below the thumbnail (or the checkmark) → toggle selection.
// Falls back to the generated text thumbnail if the video has no mediaUrl
// (legacy mock data).
// ─────────────────────────────────────────────────────────────
const VideoTile = ({ v, selected, onToggle, onPreview }) => {
  const [hover, setHover] = React.useState(false);
  // Prefer server-emitted dimensions (from scan-videos.py's MP4 atom parser);
  // fall back to browser probe via loadedmetadata if absent for some reason.
  const initialDims = (v.width && v.height) ? { w: v.width, h: v.height } : null;
  const [dims, setDims] = React.useState(initialDims);
  // Lazy-load: don't create the <video> element (and the network request it
  // implies) until the tile is in or near the viewport. Hundreds of
  // simultaneous video metadata fetches is what was killing the page.
  const [inView, setInView] = React.useState(false);
  const tileRef = React.useRef(null);
  const videoRef = React.useRef(null);
  const showCheck = selected || hover;
  const hasMedia = !!v.mediaUrl;

  React.useEffect(() => {
    if (!tileRef.current) return;
    const obs = new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          setInView(true);
          obs.disconnect();   // load once; once visible, keep it.
        }
      },
      { rootMargin: '200px' },   // start loading shortly before the tile scrolls in
    );
    obs.observe(tileRef.current);
    return () => obs.disconnect();
  }, []);

  React.useEffect(() => {
    if (!hasMedia || !videoRef.current) return;
    const el = videoRef.current;
    const onLoaded = () => {
      try { el.currentTime = 0.1; } catch (_) {}
      if (!dims && el.videoWidth && el.videoHeight) {
        const next = { w: el.videoWidth, h: el.videoHeight };
        setDims(next);
        v._dims = next;
      }
    };
    el.addEventListener('loadedmetadata', onLoaded);
    return () => el.removeEventListener('loadedmetadata', onLoaded);
  }, [hasMedia, dims, inView]);

  return (
    <div
      ref={tileRef}
      onMouseEnter={() => setHover(true)} onMouseLeave={() => setHover(false)}
      style={{
        position: 'relative',
        border: selected ? '1.5px solid var(--ink-1)' : 'var(--border)',
        borderRadius: 8, padding: 6,
        background: 'var(--ink-10)',
        transform: hover && !selected ? 'translateY(-1px)' : 'none',
        transition: 'transform .12s, border-color .12s',
      }}>
      {/* Thumbnail area — click opens preview */}
      <div
        onClick={(e) => { e.stopPropagation(); onPreview && onPreview(v); }}
        style={{ position: 'relative', cursor: hasMedia ? 'pointer' : 'default', borderRadius: 8, overflow: 'hidden', aspectRatio: '16/9', background: '#0a0a0a' }}>
        {/* v0.1.56: dropped the inline `<video preload=metadata>` —
            it kept hitting the Drive proxy from every visible tile,
            which is heavy on slow links and rendered black more often
            than it rendered a real first-frame. Generated thumbnail
            is cheap and always renders correctly. Click still opens
            the detail panel where the operator can open the file in
            Drive natively. */}
        <ProductThumb v={v} title={v.title} brand={v.brand} duration={v.duration} />

        {/* Play overlay. Icon color is hardcoded #141414 (not var(--ink-0))
            so the dark-mode token flip doesn't render a white play
            icon on the white circle background. */}
        {hasMedia && hover && (
          <div style={{
            position: 'absolute', inset: 0,
            background: 'rgba(0,0,0,0.25)',
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            transition: 'background .12s',
          }}>
            <div style={{
              width: 48, height: 48, borderRadius: '50%',
              background: 'rgba(255,255,255,0.92)',
              display: 'flex', alignItems: 'center', justifyContent: 'center',
              color: '#141414',
            }}>
              <Icon.play size={20} />
            </div>
          </div>
        )}

        {/* Selection checkbox — separate hit target */}
        {showCheck && (
          <div
            onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}
            style={{
              position: 'absolute', top: 8, left: 8,
              width: 22, height: 22, borderRadius: 4,
              background: selected ? 'var(--ink-0)' : 'rgba(255,255,255,0.92)',
              border: selected ? 'none' : '1.5px solid rgba(255,255,255,0.92)',
              color: selected ? 'var(--on-accent)' : 'transparent',
              display: 'flex', alignItems: 'center', justifyContent: 'center',
              cursor: 'pointer',
            }}>
            {selected && <Icon.check size={13} />}
          </div>
        )}

        {/* Duration badge */}
        {v.duration && (
          <div style={{ position: 'absolute', bottom: 6, right: 6,
            background: 'rgba(0,0,0,0.5)', color: '#fff',
            fontSize: 10, padding: '1px 5px', borderRadius: 3,
            fontVariantNumeric: 'tabular-nums', fontWeight: 500,
          }}>{v.duration}</div>
        )}
      </div>

      {/* Metadata — clicking here selects */}
      <div onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }} style={{ padding: '8px 4px 2px', cursor: 'pointer' }}>
        <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 4, lineHeight: 1.3, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{v.title}</div>
        <div style={{ display: 'flex', gap: 4, alignItems: 'center', flexWrap: 'wrap', overflow: 'hidden' }}>
          <Chip>{v.brand}</Chip>
          {dims && (
            <Chip tone="outline" style={{ fontFamily: 'var(--font-mono)' }}>
              {dimensionLabel(dims.w, dims.h)}
            </Chip>
          )}
          {isHeavy(v) && (
            <Chip tone="warn" title="Too heavy for the older screens — needs re-encoding">
              {heavyBadge(v)}
            </Chip>
          )}
          {/* Registered in tm:rw but the file isn't in the Drive folder yet,
              so it can't go on a screen (the tick is disabled). */}
          {v.pendingSync && (
            <span title="Set up in tm:rw but the video file hasn't synced yet. Once it's in the brand's Drive folder, the CMS picks it up within about 10 minutes. Click the video to see what it's waiting for.">
              <Chip tone="info">Not synced yet</Chip>
            </span>
          )}
        </div>
      </div>
    </div>
  );
};

// A video can go on a screen only once it has a streamable file. tm:rw
// videos that haven't synced from Drive (pendingSync) have mediaUrl=null;
// pushing one used to take the whole screen down (B2/C1/E6, Nov 2026).
const canGoOnScreen = (v) => !!(v && v.mediaUrl && !v.pendingSync);

// ─────────────────────────────────────────────────────────────
// AddContentModal — the content picker used from the Screen detail page.
// v0.2.27: a light list on every screen size (was a grid of big tiles).
// The library is ~1,700 videos; the old grid drew every one as a tile with
// its own generated thumbnail, blur layer and scroll observer, which froze
// phones. Now:
//   • rows are small and memoised, so ticking one doesn't redraw the rest;
//   • only the first PICKER_PAGE rows are drawn, and more as you scroll;
//   • thumbnails are the product packshot (lazy) or a plain brand block;
//   • on a phone it fills the screen, with a brand dropdown instead of
//     the side rail, and a 16px search box so iOS doesn't zoom in.
// On confirm it appends to the target screen and closes; the screen
// detail's playlist updates on the next live poll.
// ─────────────────────────────────────────────────────────────
const PICKER_PAGE = 50;

const pickerLength = (v) => {
  if (v.duration) return v.duration;
  if (!v.durationSec) return null;
  const s = Math.round(v.durationSec);
  return s < 60 ? `${s}s` : `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
};

const PickerThumb = React.memo(({ v }) => {
  const [failed, setFailed] = React.useState(false);
  const box = {
    width: 64, height: 36, borderRadius: 4, overflow: 'hidden', flexShrink: 0,
    display: 'flex', alignItems: 'center', justifyContent: 'center',
  };
  const src = !failed && (v.packshotUrl || (v.type === 'image' && v.mediaUrl) || null);
  if (src) {
    return (
      <div style={{ ...box, background: v.packshotUrl ? '#fff' : '#0a0a0a' }}>
        <img src={src} alt="" loading="lazy" decoding="async" width={64} height={36}
          onError={() => setFailed(true)}
          style={{ width: '100%', height: '100%', objectFit: v.packshotUrl ? 'contain' : 'cover', display: 'block' }} />
      </div>
    );
  }
  // No picture: a flat block with the brand's initials. No generated
  // thumbnail, no blur, so a long list stays cheap to draw.
  const initials = String(v.brand || v.title || '?').replace(/[^A-Za-z0-9 ]/g, '').trim()
    .split(/\s+/).slice(0, 2).map((w) => w[0]).join('').toUpperCase() || '?';
  return (
    <div style={{ ...box, background: 'var(--ink-9)', border: 'var(--border-faint)', boxSizing: 'border-box', color: 'var(--ink-4)', fontSize: 11, fontWeight: 500, letterSpacing: 0.5 }}>
      {initials}
    </div>
  );
});

const PickerRow = React.memo(({ v, selected, disabled, onToggle, onPreview }) => {
  const res = resolutionLabel(v);
  const meta = [v.brand, pickerLength(v), res !== '—' ? res : null, v.sizeMb ? `${v.sizeMb} MB` : null]
    .filter(Boolean).join(' · ');
  const badge = { flexShrink: 0, fontSize: 9, fontWeight: 500, padding: '1px 5px', borderRadius: 3, textTransform: 'uppercase', letterSpacing: 0.4 };
  const title = v.productLine || v.title || v.filename || '—';
  return (
    <div
      role="checkbox" aria-checked={selected} aria-disabled={disabled}
      tabIndex={disabled ? -1 : 0}
      onClick={() => { if (!disabled) onToggle(v.id); }}
      onKeyDown={(e) => {
        if (disabled || (e.key !== ' ' && e.key !== 'Enter')) return;
        e.preventDefault();
        onToggle(v.id);
      }}
      style={{
        display: 'flex', alignItems: 'center', gap: 10,
        minHeight: 56, padding: '6px 10px',
        borderBottom: 'var(--border-faint)',
        background: selected ? 'var(--ink-8)' : 'transparent',
        cursor: disabled ? 'default' : 'pointer',
        opacity: disabled ? 0.55 : 1,
        WebkitTapHighlightColor: 'transparent',
      }}>
      <div style={{
        width: 20, height: 20, borderRadius: 4, flexShrink: 0,
        background: selected ? 'var(--ink-0)' : 'var(--ink-10)',
        border: selected ? 'none' : '1.5px solid var(--ink-6)',
        color: selected ? 'var(--on-accent)' : 'transparent',
        display: 'flex', alignItems: 'center', justifyContent: 'center',
      }}>
        {selected && <Icon.check size={12} />}
      </div>
      <PickerThumb v={v} />
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, minWidth: 0 }}>
          <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{title}</span>
          {v.pendingSync && (
            <span style={{ ...badge, color: 'var(--info)', background: 'var(--info-bg)' }}
              title="Set up in tm:rw but the file hasn't synced yet, so it can't go on a screen">Not synced yet</span>
          )}
          {isHeavy(v) && (
            <span style={{ ...badge, color: 'var(--warn)', background: 'var(--warn-bg)' }}
              title="Too heavy for the older screens. Needs re-encoding">{heavyBadge(v).replace('⚠ ', '')}</span>
          )}
        </div>
        <div className="tnum" style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
          {meta}
        </div>
      </div>
      {v.mediaUrl && (
        <button
          type="button" title="Preview" aria-label={`Preview ${title}`}
          onClick={(e) => { e.stopPropagation(); onPreview(v); }}
          style={{
            width: 36, height: 36, flexShrink: 0, borderRadius: 18,
            display: 'flex', alignItems: 'center', justifyContent: 'center',
            background: 'transparent', color: 'var(--ink-3)', border: 'var(--border)', cursor: 'pointer',
          }}>
          <Icon.play size={14} />
        </button>
      )}
    </div>
  );
});

const AddContentModal = ({ targetDeviceId, targetName, onClose }) => {
  const [activeBrand, setActiveBrand] = React.useState('all');
  const [selected, setSelected] = React.useState(() => new Set());
  const [previewVideo, setPreviewVideo] = React.useState(null);
  const [busy, setBusy] = React.useState(false);
  const [query, setQuery] = React.useState('');
  const [brandQuery, setBrandQuery] = React.useState('');
  const [limit, setLimit] = React.useState(PICKER_PAGE);
  const scrollRef = React.useRef(null);
  const sentinelRef = React.useRef(null);
  const vp = useViewport();
  const isMobile = vp.tier === 'mobile';
  // Typing stays responsive: the list catches up with the search box a
  // beat later instead of re-filtering on every key press.
  const deferredQuery = React.useDeferredValue(query);

  const isAll = activeBrand === 'all';
  const brand = isAll ? null : MOCK_BRANDS.find(b => b.id === activeBrand);

  // Lower-cased search text per video, built once per library load.
  // MOCK_VIDEOS is refilled in place when the library reloads, so key the
  // index on the same count + first/last id signature the loader uses.
  const libSig = `${MOCK_VIDEOS.length}:${MOCK_VIDEOS[0]?.id || ''}:${MOCK_VIDEOS[MOCK_VIDEOS.length - 1]?.id || ''}`;
  const indexed = React.useMemo(() => MOCK_VIDEOS.map((v) => ({
    v,
    hay: [v.title, v.productLine, v.product, v.brand, v.filename, v.sku]
      .filter(Boolean).join(' ').toLowerCase(),
  })), [libSig]);

  // Every word typed has to match somewhere. Videos that can go on a screen
  // come first; ones still waiting to sync go to the bottom.
  const visibleVideos = React.useMemo(() => {
    const words = deferredQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
    const ready = [];
    const waiting = [];
    for (const { v, hay } of indexed) {
      if (brand && v.brand !== brand.name) continue;
      if (words.length && !words.every((w) => hay.includes(w))) continue;
      (canGoOnScreen(v) ? ready : waiting).push(v);
    }
    return ready.concat(waiting);
  }, [indexed, brand, deferredQuery]);

  // New brand or search: back to the top, first page only.
  React.useEffect(() => {
    setLimit(PICKER_PAGE);
    if (scrollRef.current) scrollRef.current.scrollTop = 0;
  }, [activeBrand, deferredQuery]);

  // Draw more rows as the end of the list comes into view. Re-observing
  // after each page means a short page that's still in view loads the next.
  React.useEffect(() => {
    const el = sentinelRef.current;
    if (!el || typeof IntersectionObserver === 'undefined') return undefined;
    const obs = new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting) setLimit((n) => n + PICKER_PAGE);
    }, { root: scrollRef.current, rootMargin: '400px 0px' });
    obs.observe(el);
    return () => obs.disconnect();
  }, [limit, visibleVideos.length]);

  const toggle = React.useCallback((id) => {
    setSelected((prev) => {
      const n = new Set(prev);
      n.has(id) ? n.delete(id) : n.add(id);
      return n;
    });
  }, []);
  const openPreview = React.useCallback((v) => setPreviewVideo(v), []);

  React.useEffect(() => {
    const onKey = (e) => {
      if (e.key !== 'Escape') return;
      // A preview is layered on top — let PreviewModal's own Escape handler
      // close just the preview. Closing the whole Add-content modal here
      // would throw away the operator's in-progress selection.
      if (previewVideo) return;
      onClose(false);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, previewVideo]);

  const confirm = async () => {
    if (selected.size === 0 || busy) return;
    setBusy(true);
    try {
      const chosen = MOCK_VIDEOS.filter((v) => selected.has(v.id) && canGoOnScreen(v));
      if (chosen.length === 0) { showToast('None of those videos has synced yet', 'err'); return; }
      const res = await setScreenPlaylist(targetDeviceId, chosen, 'append');
      showToast(syncPushToast(res, `Added ${chosen.length} to ${targetName}`), 'ok');
      onClose(true);
    } catch (e) {
      showToast(`Add failed: ${e.message}`, 'err');
    } finally {
      setBusy(false);
    }
  };

  const shown = visibleVideos.slice(0, limit);
  const field = {
    minHeight: isMobile ? 40 : 32, padding: '4px 10px',
    border: 'var(--border)', borderRadius: 6,
    background: 'var(--ink-10)', color: 'var(--ink-1)',
    // 16px on phones: iOS zooms the whole page into anything smaller.
    fontSize: isMobile ? 16 : 13, boxSizing: 'border-box', minWidth: 0,
  };

  return (
    <div onClick={() => onClose(false)} style={{
      position: 'fixed', inset: 0, zIndex: 110,
      background: 'rgba(9,9,11,0.45)',
      display: 'flex', alignItems: isMobile ? 'stretch' : 'center', justifyContent: 'center',
      padding: isMobile ? 0 : 24,
    }}>
      <div onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true" aria-label="Add content"
        className="scr-modal-panel" style={{
          width: isMobile ? '100%' : 'min(960px, 100%)',
          height: isMobile ? '100%' : 'min(720px, 100%)',
          background: 'var(--ink-10)',
          borderRadius: isMobile ? 0 : 14, border: isMobile ? 'none' : 'var(--border)',
          display: 'flex', flexDirection: 'column',
          boxShadow: isMobile ? 'none' : '0 24px 64px rgba(9,9,11,0.24)',
          overflow: 'hidden',
        }}>
        {/* Header */}
        <div style={{ display: 'flex', alignItems: 'center', padding: isMobile ? '10px 8px 10px 14px' : '14px 20px', borderBottom: 'var(--border)' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)' }}>Add content</div>
            <div style={{ fontSize: 12, color: 'var(--ink-4)', marginTop: 2, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              Adding to <span style={{ fontWeight: 500, color: 'var(--ink-1)' }}>{targetName}</span>
            </div>
          </div>
          <Button variant="ghost" size={isMobile ? 'md' : 'sm'} icon={<Icon.close size={isMobile ? 18 : 14} />} onClick={() => onClose(false)} title="Close" />
        </div>

        {/* Body — brand rail | list on wider screens; on a phone the rail
            becomes a dropdown above the list. */}
        <div style={{ flex: 1, display: 'flex', minHeight: 0, flexDirection: isMobile ? 'column' : 'row' }}>
          {!isMobile && (
            <div style={{ width: 220, borderRight: 'var(--border)', padding: '14px 10px', background: 'var(--ink-9)', overflow: 'auto', flexShrink: 0 }}>
              <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-4)', textTransform: 'uppercase', letterSpacing: 0.5, padding: '2px 10px 6px' }}>Brands</div>
              <div style={{ padding: '0 4px 8px' }}>
                <Input
                  placeholder="Filter brands…"
                  value={brandQuery}
                  onChange={(e) => setBrandQuery(e.target.value)}
                  leadingIcon={<Icon.search size={12} />}
                  size="sm"
                />
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                {!brandQuery && (
                  <BrandNavRow brand={{ id: 'all', name: 'All', videos: MOCK_VIDEOS.length }} active={isAll} onClick={() => setActiveBrand('all')} />
                )}
                {MOCK_BRANDS
                  .filter(b => !brandQuery || b.name.toLowerCase().includes(brandQuery.toLowerCase()))
                  .map(b => <BrandNavRow key={b.id} brand={b} active={b.id === activeBrand} onClick={() => setActiveBrand(b.id)} />)}
              </div>
            </div>
          )}

          <div style={{ flex: 1, minWidth: 0, minHeight: 0, display: 'flex', flexDirection: 'column' }}>
            <div style={{
              display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap',
              padding: isMobile ? '10px 12px' : '12px 16px', borderBottom: 'var(--border-faint)',
            }}>
              {isMobile && (
                <select value={activeBrand} onChange={(e) => setActiveBrand(e.target.value)}
                  aria-label="Brand" style={{ ...field, flex: '1 1 100%' }}>
                  <option value="all">All brands ({MOCK_VIDEOS.length})</option>
                  {MOCK_BRANDS.map(b => (
                    <option key={b.id} value={b.id}>{b.name} ({b.videos})</option>
                  ))}
                </select>
              )}
              <input type="search" value={query} onChange={(e) => setQuery(e.target.value)}
                placeholder={isAll ? 'Search videos…' : `Search ${brand?.name || ''}…`}
                aria-label="Search videos" enterKeyHint="search"
                style={{ ...field, flex: '1 1 160px', maxWidth: isMobile ? 'none' : 320 }} />
              <span className="tnum" style={{ fontSize: 12, color: 'var(--ink-4)', marginLeft: isMobile ? 0 : 'auto', whiteSpace: 'nowrap' }}>
                {visibleVideos.length} video{visibleVideos.length === 1 ? '' : 's'}
              </span>
            </div>

            <div ref={scrollRef} style={{ flex: 1, minHeight: 0, overflow: 'auto', WebkitOverflowScrolling: 'touch', overscrollBehavior: 'contain' }}>
              {visibleVideos.length === 0 ? (
                <div style={{ padding: '40px 16px', textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>
                  No videos match.
                </div>
              ) : (
                <>
                  {shown.map(v => (
                    <PickerRow key={v.id} v={v}
                      selected={selected.has(v.id)}
                      disabled={!canGoOnScreen(v)}
                      onToggle={toggle}
                      onPreview={openPreview} />
                  ))}
                  {shown.length < visibleVideos.length && (
                    <div ref={sentinelRef} style={{ padding: 14, textAlign: 'center' }}>
                      <Button variant="ghost" size="sm" onClick={() => setLimit((n) => n + PICKER_PAGE)}>
                        Show more ({visibleVideos.length - shown.length} left)
                      </Button>
                    </div>
                  )}
                </>
              )}
            </div>
          </div>
        </div>

        {/* Footer — the selection count is enough on a phone; the target
            name is already in the header. */}
        <div style={{
          padding: isMobile ? '10px 12px' : '14px 20px',
          paddingBottom: isMobile ? 'calc(10px + env(safe-area-inset-bottom))' : 14,
          borderTop: 'var(--border)', display: 'flex', alignItems: 'center', gap: 10,
        }}>
          <div style={{ flex: 1, fontSize: 12, color: 'var(--ink-4)', minWidth: 0, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
            <span className="tnum" style={{ color: 'var(--ink-1)', fontWeight: 500 }}>{selected.size}</span> selected
            {selected.size > 0 && (
              <button type="button" onClick={() => setSelected(new Set())}
                style={{ marginLeft: 8, fontSize: 12, color: 'var(--ink-3)', background: 'none', border: 'none', padding: 0, cursor: 'pointer', textDecoration: 'underline' }}>
                Clear
              </button>
            )}
          </div>
          <Button variant="secondary" size={isMobile ? 'md' : 'sm'} onClick={() => onClose(false)}>Cancel</Button>
          <Button variant="primary" size={isMobile ? 'md' : 'sm'} disabled={selected.size === 0 || busy} onClick={confirm} icon={<Icon.arrowR size={12} />}>
            {busy ? 'Adding…' : isMobile ? `Add${selected.size ? ` (${selected.size})` : ''}` : `Add ${selected.size} to ${targetName}`}
          </Button>
        </div>

        {/* Preview overlay sits inside the modal so ESC still works. */}
        <PreviewModal video={previewVideo} onClose={() => setPreviewVideo(null)} />
      </div>
    </div>
  );
};

// ─────────────────────────────────────────────────────────────
// VideoListRow — single-line row used by the list view.
// v0.1.71: columns are Product Name (with a 48×28 thumbnail + status
// badges) · Size · Length · Orientation · Resolution · SKU Name, plus
// the Push selection checkbox at the far right. Same selection
// semantics as VideoTile. Clicking the row opens the detail panel.
// ─────────────────────────────────────────────────────────────
const VideoListRow = ({ v, selected, onToggle, onPreview, divider }) => {
  const lengthLabel = (() => {
    if (!v.durationSec) return '—';
    const s = Math.round(v.durationSec);
    if (s < 60) return `${s}s`;
    return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
  })();
  // Product Name column: the tm:rw product line for assigned product
  // videos; brand-global / orphan videos have no product, so fall back to
  // the video's own title so the cell is never empty.
  const productName = v.productLine || v.product || v.title || '—';
  // Secondary muted line under the name — the actual file, so operators
  // can still tell two videos for the same product apart. Suppressed when
  // it would just duplicate the product name.
  const subtitle = v.title && v.title !== productName ? v.title : (v.filename || null);
  const cell = { fontSize: 12, color: 'var(--ink-3)' };
  return (
    <div
      onClick={(e) => { e.stopPropagation(); onPreview && onPreview(v); }}
      style={{
        display: 'grid',
        gridTemplateColumns: LIST_GRID,
        alignItems: 'center', gap: 12,
        padding: '10px 12px',
        borderBottom: divider ? 'var(--border-faint)' : 'none',
        background: selected ? 'var(--ink-8)' : 'transparent',
        cursor: 'pointer',
      }}>
      {/* Product Name (thumbnail + name + status badges) */}
      <div style={{ display: 'flex', alignItems: 'center', gap: 10, minWidth: 0 }}>
        <div style={{ width: 48, height: 28, borderRadius: 4, overflow: 'hidden', flexShrink: 0, background: '#0a0a0a' }}>
          <ProductThumb v={v} title={v.title} brand={v.brand} aspect="16/9" size="sm" />
        </div>
        <div style={{ minWidth: 0 }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <span style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{productName}</span>
            {/* v0.1.64/65: tm:rw status. Orphan = in the Drive folder but
                not registered. Pending = registered in the asset manager
                but not in the Drive folder yet, so not pushable. We only
                flag the exceptions so a healthy list isn't noisy. */}
            {v.pendingSync ? (
              <span style={{ flexShrink: 0, fontSize: 9, fontWeight: 500, color: 'var(--info)', background: 'var(--info-bg)', padding: '1px 5px', borderRadius: 3, textTransform: 'uppercase', letterSpacing: 0.4 }} title="Registered in the asset manager but not in the Drive folder yet, so it can't go on a screen. Picked up within about 10 minutes of the file landing. Click it to see what it's waiting for.">Pending</span>
            ) : v.tmrwAssigned === false && (
              <span style={{ flexShrink: 0, fontSize: 9, fontWeight: 500, color: 'var(--warn)', background: 'var(--warn-bg)', padding: '1px 5px', borderRadius: 3, textTransform: 'uppercase', letterSpacing: 0.4 }}>Orphan</span>
            )}
            {/* v0.2.x: heavy = 4K/above-1080p or too large — won't play on the
                older retail boxes; needs re-encoding. */}
            {isHeavy(v) && (
              <span style={{ flexShrink: 0, fontSize: 9, fontWeight: 500, color: 'var(--warn)', background: 'var(--warn-bg)', padding: '1px 5px', borderRadius: 3, textTransform: 'uppercase', letterSpacing: 0.4 }} title="Too heavy for the older screens — needs re-encoding">{heavyBadge(v).replace('⚠ ', '')}</span>
            )}
          </div>
          {subtitle && (
            <div style={{ fontSize: 11, color: 'var(--ink-4)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
              {subtitle}
            </div>
          )}
        </div>
      </div>
      {/* Size */}
      <div className="tnum" style={{ ...cell, textAlign: 'right' }}>{v.sizeMb ? `${v.sizeMb} MB` : '—'}</div>
      {/* Length */}
      <div className="tnum" style={{ ...cell, textAlign: 'right' }}>{lengthLabel}</div>
      {/* Orientation */}
      <div style={cell}>{orientationLabel(v)}</div>
      {/* Resolution */}
      <div className="tnum" style={cell}>{resolutionLabel(v)}</div>
      {/* SKU Name */}
      <div className="tnum" style={{ ...cell, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }} title={v.sku || ''}>{v.sku || '—'}</div>
      {/* Selection check */}
      <div
        onClick={(e) => { e.stopPropagation(); onToggle && onToggle(); }}
        style={{
          width: 18, height: 18, borderRadius: 4,
          background: selected ? 'var(--ink-0)' : 'var(--ink-10)',
          border: selected ? 'none' : '1.5px solid var(--ink-6)',
          color: selected ? 'var(--on-accent)' : 'transparent',
          display: 'flex', alignItems: 'center', justifyContent: 'center',
          flexShrink: 0, justifySelf: 'end',
        }}>
        {selected && <Icon.check size={11} />}
      </div>
    </div>
  );
};

// v0.1.56: column header bar shown above the list-view rows.
// v0.1.71: columns are Product Name · Size · Length · Orientation ·
// Resolution · SKU Name (per the asset-manager list spec).
const VideoListHeader = () => (
  <div style={{
    display: 'grid',
    gridTemplateColumns: LIST_GRID,
    gap: 12, padding: '8px 12px',
    borderBottom: 'var(--border)',
    background: 'var(--ink-9)',
    fontSize: 10, fontWeight: 500,
    color: 'var(--ink-4)', letterSpacing: 0.5, textTransform: 'uppercase',
  }}>
    <span>Product Name</span>
    <span style={{ textAlign: 'right' }}>Size</span>
    <span style={{ textAlign: 'right' }}>Length</span>
    <span>Orientation</span>
    <span>Resolution</span>
    <span>SKU Name</span>
    <span />
  </div>
);

// ─────────────────────────────────────────────────────────────
// v0.2.26: PriceEditor — prices typed in by hand for the product card, one
// city at a time. Saved against the video's file; an empty box shows the
// tm:rw index's price as before. Screens showing the video's card get it at
// their next check-in (the server bumps their playlist revision).
// ─────────────────────────────────────────────────────────────
const PRICE_CURRENCIES = [
  { key: 'cad', label: 'Toronto', symbol: 'CA$' },
  { key: 'gbp', label: 'London', symbol: '£' },
  { key: 'usd', label: 'New York', symbol: 'US$' },
  { key: 'berlinEur', label: 'Berlin', symbol: '€' },
  { key: 'romeEur', label: 'Rome', symbol: '€' },
];

const fetchPriceSheet = async (mediaUrl) => {
  const res = await fetch(`/api/library/prices?mediaUrl=${encodeURIComponent(mediaUrl)}`);
  if (!res.ok) throw new Error(`couldn't load prices (${res.status})`);
  return res.json();
};

const saveVideoPrices = async (mediaUrl, prices, products) => {
  const res = await fetch('/api/library/prices', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mediaUrl, prices, products }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `save failed (${res.status})`);
  return data;
};

// v0.2.26: show a library video's product card on this one (an upload a Drive
// re-scan has dropped has no card of its own). Empty `from` removes the link.
const linkVideoCard = async (mediaUrl, from) => {
  const res = await fetch('/api/library/card-link', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mediaUrl, from }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `save failed (${res.status})`);
  return data;
};

// v0.2.29: add or remove one promotion from a video's price box. A promotion
// counts in the city picked above the prices.
const PROMO_CITY = { cad: 'TOR', gbp: 'LDN', usd: 'NYC', berlinEur: 'BER', romeEur: 'ROM' };
const PROMO_SYMBOL = { cad: 'CA$', usd: 'US$', gbp: '£', eur: '€', berlinEur: '€', romeEur: '€' };
const promoMoney = (cur, n) => `${PROMO_SYMBOL[cur] || ''}${Number(n) % 1 === 0 ? Number(n) : Number(n).toFixed(2)}`;
const promoDay = (d) => new Date(`${d}T12:00:00`).toLocaleDateString(undefined, { day: 'numeric', month: 'short' });
const EMPTY_PROMO = { row: null, name: '', start: '', end: '', price: '', was: '', wasConfirmed: false };

const postPromotion = async (path, body) => {
  const res = await fetch(path, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `save failed (${res.status})`);
  return data;
};

const promoBox = {
  width: '100%', height: 30, padding: '0 8px', fontSize: 12, borderRadius: 4,
  background: 'var(--ink-10)', border: 'var(--border)', color: 'var(--ink-1)', colorScheme: 'inherit',
};

const PromoField = ({ label, children, style }) => (
  <label style={{ display: 'block', minWidth: 0, ...style }}>
    <div style={{ fontSize: 11, color: 'var(--ink-3)', marginBottom: 3 }}>{label}</div>
    {children}
  </label>
);

// rowKey '' is the video's own price; anything else is a product's name.
const priceDraftFromSheet = (sheet) => {
  const d = {};
  for (const row of sheet?.rows || []) {
    const typed = row.product == null
      ? (sheet.manual?.prices || {})
      : ((sheet.manual?.products || {})[row.product] || {});
    d[row.product == null ? '' : row.product] =
      Object.fromEntries(Object.entries(typed).map(([k, v]) => [k, String(v)]));
  }
  return d;
};

const PriceEditor = ({ mediaUrl, brand }) => {
  const auth = useAuth();
  const canEdit = can(auth.user || { permissions: [] }, 'prices.edit');
  const [sheet, setSheet] = React.useState(null);
  const [error, setError] = React.useState(null);
  const [draft, setDraft] = React.useState({});
  const [saving, setSaving] = React.useState(false);
  const [linkTo, setLinkTo] = React.useState('');
  const [promo, setPromo] = React.useState(null);     // the add form, open when set
  // Library videos this one could take its card from: the same brand's, or
  // every one if the brand has none.
  const cardChoices = React.useMemo(() => {
    const lib = (window.MOCK_VIDEOS || []).filter((v) => (v.mediaUrl || '').startsWith('/media/'));
    const same = lib.filter((v) => (v.brand || '').toLowerCase() === (brand || '').toLowerCase());
    return (same.length ? same : lib)
      .map((v) => ({ mediaUrl: v.mediaUrl, label: v.productLine || v.title || v.mediaUrl }))
      .sort((a, b) => a.label.localeCompare(b.label));
  }, [brand, sheet]);

  const saveLink = async (from) => {
    setSaving(true);
    try {
      const res = await linkVideoCard(mediaUrl, from);
      setSheet(res.sheet);
      setDraft(priceDraftFromSheet(res.sheet));
      setLinkTo('');
      const screens = res.screens || [];
      showToast(
        (from ? 'Product card linked.' : 'Product card link removed.')
          + (screens.length ? ` ${screens.join(', ')} will show it at ${screens.length === 1 ? 'its' : 'their'} next check-in` : ''),
        'ok',
      );
    } catch (e) {
      showToast(`Couldn't change the product card: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };
  const [cur, setCur] = React.useState(() => {
    try { return localStorage.getItem('scr.priceCurrency') || 'cad'; } catch { return 'cad'; }
  });

  React.useEffect(() => {
    if (!mediaUrl) return undefined;
    let live = true;
    setSheet(null); setError(null);
    fetchPriceSheet(mediaUrl)
      .then((s) => { if (live) { setSheet(s); setDraft(priceDraftFromSheet(s)); } })
      .catch((e) => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [mediaUrl]);

  const pickCur = (k) => {
    setCur(k);
    try { localStorage.setItem('scr.priceCurrency', k); } catch {}
  };
  const symbol = (PRICE_CURRENCIES.find((c) => c.key === cur) || {}).symbol || '';
  const fmt = (n) => `${symbol}${Number(n) % 1 === 0 ? Number(n) : Number(n).toFixed(2)}`;
  const dirty = !!sheet && JSON.stringify(draft) !== JSON.stringify(priceDraftFromSheet(sheet));

  const save = async () => {
    const products = {};
    for (const row of sheet.rows) {
      if (row.product != null) products[row.product] = draft[row.product] || {};
    }
    setSaving(true);
    try {
      const res = await saveVideoPrices(mediaUrl, draft[''] || {}, products);
      setSheet(res.sheet);
      setDraft(priceDraftFromSheet(res.sheet));
      const screens = res.screens || [];
      showToast(
        screens.length
          ? `Price saved. ${screens.join(', ')} will show it at ${screens.length === 1 ? 'its' : 'their'} next check-in`
          : "Price saved. No screen is showing this video's product card right now",
        'ok',
      );
    } catch (e) {
      showToast(`Couldn't save the price: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };

  // Products a promotion can be for: the ones with a SKU in the index.
  const skuRows = (sheet?.rows || []).filter((r) => r.sku);
  const city = PROMO_CITY[cur];
  const cityLabel = (PRICE_CURRENCIES.find((c) => c.key === cur) || {}).label || '';
  const promoProblem = (() => {
    if (!promo) return null;
    if (!promo.start || !promo.end) return 'Pick the first and last day.';
    if (promo.end < promo.start) return 'The last day is before the first.';
    if (!(Number(promo.price) > 0)) return 'Type the offer price.';
    if (promo.was !== '' && !(Number(promo.was) > Number(promo.price))) return 'The was price must be more than the offer price.';
    if (promo.was !== '' && !promo.wasConfirmed) return 'Tick the box to confirm the was price.';
    return null;
  })();

  const savePromo = async () => {
    const row = skuRows.find((r) => r.product === promo.row) || skuRows[0];
    setSaving(true);
    try {
      const res = await postPromotion('/api/promotions/add', {
        mediaUrl, sku: row.sku, city, currency: cur,
        name: promo.name.trim() || 'Offer', start: promo.start, end: promo.end,
        price: promo.price, was: promo.was, wasConfirmed: promo.wasConfirmed,
      });
      if (res.sheet) setSheet(res.sheet);
      setPromo(null);
      const screens = res.screens || [];
      showToast(
        !res.on ? `Promotion saved. It starts on ${promoDay(promo.start)}`
          : screens.length ? `Promotion on now. ${screens.join(', ')} will show it at ${screens.length === 1 ? 'its' : 'their'} next check-in`
          : "Promotion on now. No screen in that city is showing this product's card",
        'ok',
      );
    } catch (e) {
      showToast(`Couldn't save the promotion: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };

  const removePromo = async (p) => {
    if (!window.confirm(`Remove "${p.name}" (${p.city})? Screens go back to the normal price.`)) return;
    setSaving(true);
    try {
      const res = await postPromotion('/api/promotions/remove', { id: p.id, mediaUrl });
      if (res.sheet) setSheet(res.sheet);
      showToast('Promotion removed.', 'ok');
    } catch (e) {
      showToast(`Couldn't remove the promotion: ${e.message}`, 'err');
    } finally {
      setSaving(false);
    }
  };

  const note = { fontSize: 11, color: 'var(--ink-4)' };
  return (
    <div style={{
      padding: '12px 16px', borderBottom: 'var(--border)',
      display: 'flex', flexDirection: 'column', gap: 10,
    }}>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 10, flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 200px', minWidth: 0 }}>
          <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Price on screens</div>
          <div style={{ ...note, marginTop: 2 }}>
            Shown on the product card. Leave a box empty to use the price from the index.
          </div>
        </div>
        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
          {PRICE_CURRENCIES.map((c) => (
            <button key={c.key} onClick={() => pickCur(c.key)} style={{
              padding: '4px 8px', borderRadius: 4, fontSize: 11,
              background: cur === c.key ? 'var(--ink-0)' : 'var(--ink-8)',
              color: cur === c.key ? 'var(--on-accent)' : 'var(--ink-2)',
            }}>{c.label}</button>
          ))}
        </div>
      </div>
      {error && <div style={{ fontSize: 12, color: 'var(--ink-2)' }}>Couldn't load the prices: {error}</div>}
      {!sheet && !error && <div style={note}>Loading…</div>}
      {sheet && sheet.cardFrom && (
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <div style={{ ...note, flex: '1 1 200px' }}>
            Shows the product card of “{sheet.cardFrom.title}”. A price typed here is set on that video too.
          </div>
          {canEdit && (
            <Button variant="ghost" size="sm" disabled={saving} onClick={() => saveLink('')}>
              Unlink
            </Button>
          )}
        </div>
      )}
      {sheet && !sheet.known && !sheet.cardFrom && (
        <>
          <div style={note}>
            This file isn't in the library, so it has no product card.
            {canEdit && cardChoices.length > 0 ? ' You can show the card of a library video instead.' : ''}
          </div>
          {canEdit && cardChoices.length > 0 && (
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
              <select
                value={linkTo}
                onChange={(e) => setLinkTo(e.target.value)}
                disabled={saving}
                style={{
                  flex: '1 1 200px', minWidth: 0, padding: '6px 8px', fontSize: 12,
                  border: 'var(--border)', borderRadius: 6,
                  background: 'var(--ink-10)', color: 'var(--ink-1)',
                }}>
                <option value="">Pick a library video</option>
                {cardChoices.map((c) => (
                  <option key={c.mediaUrl} value={c.mediaUrl}>{c.label}</option>
                ))}
              </select>
              <Button variant="primary" size="sm" disabled={!linkTo || saving} onClick={() => saveLink(linkTo)}>
                {saving ? 'Saving…' : 'Use its card'}
              </Button>
            </div>
          )}
        </>
      )}
      {sheet && sheet.known && sheet.rows.map((row) => {
        const k = row.product == null ? '' : row.product;
        const idx = (row.index || {})[cur];
        return (
          <div key={k || '(video)'} style={{
            display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) 130px', gap: 10, alignItems: 'center',
          }}>
            <div style={{ minWidth: 0 }}>
              <div style={{
                fontSize: 13, color: 'var(--ink-1)',
                overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap',
              }}>{row.name || 'This video'}</div>
              <div style={note}>{idx != null ? `Index: ${fmt(idx)}` : 'No price in the index'}</div>
            </div>
            <Input
              size="sm"
              placeholder={idx != null ? String(idx) : 'No price'}
              value={(draft[k] || {})[cur] ?? ''}
              leadingIcon={<span style={{ fontSize: 12 }}>{symbol}</span>}
              onChange={(e) => {
                const v = e.target.value;
                setDraft((d) => ({ ...d, [k]: { ...(d[k] || {}), [cur]: v } }));
              }}
            />
          </div>
        );
      })}
      {sheet && sheet.known && ((sheet.promos || []).length > 0 || (canEdit && skuRows.length > 0)) && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6, paddingTop: 4 }}>
          <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Promotions</div>
          {(sheet.promos || []).map((p) => (
            <div key={p.id} style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <div style={{ flex: '1 1 auto', minWidth: 0, fontSize: 12, color: p.active ? 'var(--ink-1)' : 'var(--ink-3)' }}>
                {p.name} · {p.city} · {promoDay(p.start)}{p.end !== p.start ? ` to ${promoDay(p.end)}` : ''} · {promoMoney(p.currency, p.price)}
                {p.was ? ` (was ${promoMoney(p.currency, p.was)})` : ''}{p.active ? ' · on now' : ''}
                <div style={note}>
                  {p.removable ? (p.by ? `Added in the CMS by ${p.by}` : 'Added in the CMS') : 'From the New York Square till. Change it in Square'}
                  {p.removable && p.source && p.source !== 'CMS' ? ` (sheet "${p.source}")` : ''}
                </div>
              </div>
              {canEdit && p.removable && (
                <Button variant="ghost" size="sm" disabled={saving} onClick={() => removePromo(p)}>Remove</Button>
              )}
            </div>
          ))}
          {canEdit && skuRows.length > 0 && !promo && (
            <div>
              <Button variant="ghost" size="sm" disabled={saving}
                onClick={() => setPromo({ ...EMPTY_PROMO, row: skuRows[0].product })}>
                Add a promotion in {cityLabel}
              </Button>
            </div>
          )}
          {promo && (
            <div style={{
              display: 'flex', flexDirection: 'column', gap: 8, padding: 10,
              border: 'var(--border)', borderRadius: 6, background: 'var(--ink-9)',
            }}>
              <div style={{ fontSize: 12, color: 'var(--ink-1)' }}>
                New promotion in {cityLabel}. Pick another city above to change it.
              </div>
              {skuRows.length > 1 && (
                <PromoField label="Product">
                  <select style={promoBox} value={promo.row ?? ''}
                    onChange={(e) => setPromo({ ...promo, row: e.target.value })}>
                    {skuRows.map((r) => <option key={r.product ?? ''} value={r.product ?? ''}>{r.name}</option>)}
                  </select>
                </PromoField>
              )}
              <PromoField label="Offer name on screens">
                <input style={promoBox} maxLength={40} placeholder="Christmas offer" value={promo.name}
                  onChange={(e) => setPromo({ ...promo, name: e.target.value })} />
              </PromoField>
              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(2, minmax(0, 1fr))', gap: 8 }}>
                <PromoField label="First day">
                  <input style={promoBox} type="date" value={promo.start}
                    onChange={(e) => setPromo({ ...promo, start: e.target.value })} />
                </PromoField>
                <PromoField label="Last day">
                  <input style={promoBox} type="date" value={promo.end} min={promo.start || undefined}
                    onChange={(e) => setPromo({ ...promo, end: e.target.value })} />
                </PromoField>
                <PromoField label={`Offer price (${symbol})`}>
                  <input style={promoBox} inputMode="decimal" value={promo.price}
                    onChange={(e) => setPromo({ ...promo, price: e.target.value.trim() })} />
                </PromoField>
                <PromoField label={`Was price (${symbol}), optional`}>
                  <input style={promoBox} inputMode="decimal" value={promo.was}
                    onChange={(e) => setPromo({ ...promo, was: e.target.value.trim(), wasConfirmed: false })} />
                </PromoField>
              </div>
              {promo.was !== '' && (
                <label style={{ display: 'flex', gap: 8, alignItems: 'flex-start', fontSize: 12, color: 'var(--ink-2)' }}>
                  <input type="checkbox" checked={promo.wasConfirmed} style={{ marginTop: 2 }}
                    onChange={(e) => setPromo({ ...promo, wasConfirmed: e.target.checked })} />
                  <span>
                    The store charged {promoMoney(cur, promo.was)} for this before the offer. Screens show it
                    crossed out, and a was price that was never charged is against the law.
                  </span>
                </label>
              )}
              <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                <Button variant="primary" size="sm" disabled={!!promoProblem || saving} onClick={savePromo}>
                  {saving ? 'Saving…' : 'Save promotion'}
                </Button>
                <Button variant="ghost" size="sm" disabled={saving} onClick={() => setPromo(null)}>Cancel</Button>
                {promoProblem && <span style={note}>{promoProblem}</span>}
              </div>
            </div>
          )}
          <div style={note}>
            During a promotion, its price replaces the one typed here. Screens change at midnight in the store's city.
          </div>
        </div>
      )}
      {sheet?.manual?.updatedAt && (
        <div style={note}>
          Last set by {sheet.manual.updatedBy || 'someone'}, {new Date(sheet.manual.updatedAt).toLocaleString()}
        </div>
      )}
      {sheet && sheet.known && (canEdit ? (
        <div style={{ display: 'flex', gap: 8 }}>
          <Button variant="primary" size="sm" disabled={!dirty || saving} onClick={save}>
            {saving ? 'Saving…' : 'Save price'}
          </Button>
          {dirty && (
            <Button variant="ghost" size="sm" disabled={saving}
              onClick={() => setDraft(priceDraftFromSheet(sheet))}>
              Undo
            </Button>
          )}
        </div>
      ) : (
        <div style={note}>Only managers and admins can change prices.</div>
      ))}
    </div>
  );
};

// ─────────────────────────────────────────────────────────────
// Preview modal — full-bleed video player with native controls.
// ESC closes; clicking the dark backdrop closes; close button top-right.
// ─────────────────────────────────────────────────────────────
// v0.2.27: a tm:rw video whose file hasn't synced says why: the file name
// tm:rw expects, the folder the CMS looked in and the other files there, so
// a misnamed file is easy to spot. The CMS checks Drive every 10 minutes by
// itself; "Look again now" is for someone who has just put the file in.
const PendingSyncBox = ({ video, onFound }) => {
  const auth = useAuth();
  const canSync = can(auth.user || { permissions: [] }, 'library.sync');
  const [state, setState] = React.useState('idle');   // idle | looking | missing | busy
  const folder = video.expectedFolder;
  const files = video.folderFiles || [];
  const mono = { fontFamily: 'var(--font-mono)', fontWeight: 500, wordBreak: 'break-all' };

  const lookAgain = async () => {
    if (state === 'looking') return;
    setState('looking');
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const info = async () => (await fetch('/api/library/info', { cache: 'no-store' })).json();
    try {
      const before = (await info()).lastRunAt;
      const r = await fetch('/api/library/refresh-folder', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ brand: folder || video.brand }),
      });
      if (!r.ok) throw new Error(`HTTP ${r.status}`);
      let done = false;
      for (const t0 = Date.now(); Date.now() - t0 < 180000;) {
        await sleep(2500);
        const i = await info();
        if (!i.running && i.lastRunAt !== before) { done = true; break; }
      }
      if (!done) { setState('busy'); return; }
      const lib = await (await fetch('/api/library?_ts=' + Date.now(), { cache: 'no-store' })).json();
      const fn = (video.filename || '').toLowerCase();
      const found = (lib.videos || []).some((v) => v.mediaUrl && !v.pendingSync
        && ((v.filename || '').toLowerCase() === fn || (v.tmrwFilename || '').toLowerCase() === fn));
      window.dispatchEvent(new CustomEvent('library-refresh'));
      if (found) {
        showToast('Found it. The video can go on screens now.', 'ok');
        onFound && onFound();
      } else {
        setState('missing');
      }
    } catch (e) {
      showToast(`Couldn't look again: ${e.message}`, 'err');
      setState('idle');
    }
  };

  return (
    <div style={{ margin: '16px 20px 0', padding: 14, border: 'var(--border)', borderRadius: 8, background: 'var(--info-bg)' }}>
      <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', marginBottom: 6 }}>
        Not synced yet, so it can't go on a screen
      </div>
      <div style={{ fontSize: 12, color: 'var(--ink-2)', lineHeight: 1.5 }}>
        {folder
          ? <>tm:rw expects a file called <span style={mono}>{video.filename}</span> in the <b>{folder}</b> folder in Brand Content, and there isn't one.</>
          : <>Brand Content has no <b>{video.brand}</b> folder with files in it. Put <span style={mono}>{video.filename}</span> in a folder called <b>{video.brand}</b>.</>}
        {' '}The CMS checks Drive every 10 minutes and picks the file up by itself.
      </div>
      {folder && files.length > 0 && (
        <div style={{ fontSize: 12, color: 'var(--ink-3)', marginTop: 8 }}>
          Other files in that folder. If one of them is this video, rename it to the name above:
          <ul style={{ margin: '4px 0 0', paddingLeft: 18, fontFamily: 'var(--font-mono)', fontSize: 11, wordBreak: 'break-all' }}>
            {files.map((f) => <li key={f}>{f}</li>)}
          </ul>
        </div>
      )}
      {state === 'missing' && (
        <div style={{ fontSize: 12, color: 'var(--warn)', marginTop: 8 }}>Looked again just now: it still isn't there.</div>
      )}
      {state === 'busy' && (
        <div style={{ fontSize: 12, color: 'var(--warn)', marginTop: 8 }}>Drive is still being scanned. Try again in a minute.</div>
      )}
      {canSync && (
        <div style={{ marginTop: 10 }}>
          <Button variant="secondary" size="sm" icon={<Icon.refresh size={12} />}
            disabled={state === 'looking'} onClick={lookAgain}>
            {state === 'looking' ? 'Looking…' : 'Look again now'}
          </Button>
        </div>
      )}
    </div>
  );
};

const PreviewModal = ({ video, onClose }) => {
  // Prefer server-emitted, then cached browser probe, then null.
  const initialDims = video
    ? (video.width && video.height
        ? { w: video.width, h: video.height }
        : video._dims || null)
    : null;
  const [dims, setDims] = React.useState(initialDims);
  // Per-video "default to unmute" flag. Reads from MOCK_VIDEOS so it
  // reflects whatever /api/library last returned; flipping the toggle
  // PATCHes the server and optimistically mutates the in-memory entry.
  const [defaultUnmute, setDefaultUnmute] = React.useState(!!video?.defaultUnmute);
  const [unmuteBusy, setUnmuteBusy] = React.useState(false);
  const [testing, setTesting] = React.useState(false);
  React.useEffect(() => { setDefaultUnmute(!!video?.defaultUnmute); setTesting(false); }, [video]);
  const onToggleUnmute = async (next) => {
    if (!video || unmuteBusy) return;
    setUnmuteBusy(true);
    const prev = defaultUnmute;
    setDefaultUnmute(next);
    try {
      await setVideoDefaultUnmute(video.id, next);
      // Optimistic in-memory update so the change is visible without
      // waiting for the next /api/library poll.
      video.defaultUnmute = next;
      showToast(
        next ? 'Will play with sound by default' : 'Reverted to muted by default',
        'ok',
      );
    } catch (e) {
      setDefaultUnmute(prev);
      showToast(`Failed: ${e.message}`, 'err');
    } finally {
      setUnmuteBusy(false);
    }
  };
  const videoRef = React.useRef(null);

  React.useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape' && !testing) onClose(); };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose, testing]);

  React.useEffect(() => {
    if (!video) return setDims(null);
    if (video.width && video.height) setDims({ w: video.width, h: video.height });
    else setDims(video._dims || null);
  }, [video]);

  // If the tile didn't capture dims yet (modal opened before metadata
  // load finished), grab them off the modal's own player.
  React.useEffect(() => {
    if (dims || !videoRef.current) return;
    const el = videoRef.current;
    const onLoaded = () => {
      if (el.videoWidth && el.videoHeight) {
        const next = { w: el.videoWidth, h: el.videoHeight };
        setDims(next);
        if (video) video._dims = next;
      }
    };
    el.addEventListener('loadedmetadata', onLoaded);
    return () => el.removeEventListener('loadedmetadata', onLoaded);
  }, [dims, video]);

  if (!video) return null;
  return (
    <>
    {testing && <TestOnScreenModal videos={[video]} onClose={() => setTesting(false)} />}
    <div
      onClick={onClose}
      style={{
        position: 'absolute', inset: 0, zIndex: 30,
        background: 'rgba(9,9,11,0.72)', backdropFilter: 'blur(4px)',
        display: 'flex', alignItems: 'center', justifyContent: 'center', padding: 24,
      }}>
      <div
        onClick={(e) => e.stopPropagation()}
        className="scr-modal-panel"
        style={{
          width: 'min(960px, 90%)', maxHeight: '90%',
          background: 'var(--ink-10)', border: 'var(--border)', borderRadius: 12,
          overflow: 'hidden', display: 'flex', flexDirection: 'column',
          boxShadow: '0 24px 64px rgba(0,0,0,0.5)',
        }}>
        <div style={{ display: 'flex', alignItems: 'center', padding: '12px 16px', borderBottom: 'var(--border)' }}>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{video.title}</div>
            <div style={{ fontSize: 11, color: 'var(--ink-4)' }}>
              <Chip style={{ marginRight: 6 }}>{video.brand}</Chip>
              {video.product && <Chip style={{ marginRight: 6 }}>{video.product}</Chip>}
              {dims && (
                <Chip tone="outline" style={{ marginRight: 6, fontFamily: 'var(--font-mono)' }}>
                  {dimensionLabel(dims.w, dims.h)}
                  {aspectLabel(dims.w, dims.h) && ` · ${aspectLabel(dims.w, dims.h)}`}
                </Chip>
              )}
              {isHeavy(video) && (
                <Chip tone="warn" style={{ marginRight: 6 }} title="Too heavy for the older screens — needs re-encoding">
                  {heavyBadge(video)}
                </Chip>
              )}
              <span className="tnum">{video.sizeMb ? `${video.sizeMb} MB · ` : ''}{video.filename || ''}</span>
            </div>
          </div>
          <Button variant="ghost" size="sm" icon={<Icon.close size={14} />} onClick={onClose} />
        </div>
        {/* v0.1.56: in-page <video> playback dropped. Streaming
            through the Drive proxy in a 1080p modal was flaky on most
            office wifi setups — the buffer-then-stall behaviour made
            the preview feel broken. Replaced with a metadata sheet
            plus a "Open in Drive" button so the operator can confirm
            the right file is in the library and view it natively in
            Drive if they need to. */}
        {/* v0.2.26: the price editor goes first, so it's in view without
            scrolling past the placeholder; the whole body now scrolls. */}
        <div style={{ overflowY: 'auto', minHeight: 0, flex: '1 1 auto' }}>
        {video.mediaUrl && !video.pendingSync && <PriceEditor mediaUrl={video.mediaUrl} brand={video.brand} />}
        {video.pendingSync && <PendingSyncBox video={video} onFound={onClose} />}
        {(() => {
          // mediaUrl is "/media/<driveId>" for Drive-synced videos,
          // "/uploaded/<filename>" for direct CMS uploads. Only the
          // Drive case has an external link to surface.
          const driveId = video.mediaUrl?.startsWith('/media/')
            ? decodeURIComponent(video.mediaUrl.slice('/media/'.length))
            : null;
          const driveLink = driveId && !driveId.includes('/')
            ? `https://drive.google.com/file/d/${driveId}/view`
            : null;
          const isUpload = video.mediaUrl?.startsWith('/uploaded/');
          return (
            <div style={{ padding: '20px 20px 24px', display: 'flex', flexDirection: 'column', gap: 16 }}>
              {/* Hero. For a still we can show the real image (small + reliable,
                  unlike the flaky video streaming we dropped in v0.1.56); for a
                  video, the brand mark stands in for the dropped player. */}
              <div style={{
                width: '100%', aspectRatio: '16 / 9',
                background: 'var(--ink-9)', borderRadius: 8,
                display: 'flex', alignItems: 'center', justifyContent: 'center',
                color: 'var(--ink-3)', fontSize: 13, gap: 10,
                position: 'relative', overflow: 'hidden',
              }}>
                {video.type === 'image' && video.mediaUrl
                  ? <img src={video.mediaUrl} alt={video.title}
                         style={{ width: '100%', height: '100%', objectFit: 'contain', display: 'block' }} />
                  : <Thumbnail title={video.title} brand={video.brand} aspect="16/9" size="lg" />}
              </div>

              {/* Two-column property sheet. */}
              <div style={{
                display: 'grid', gridTemplateColumns: '120px 1fr', gap: '10px 16px',
                fontSize: 13,
              }}>
                <span style={{ color: 'var(--ink-4)' }}>Filename</span>
                <span style={{ color: 'var(--ink-2)', fontFamily: 'var(--font-mono)', wordBreak: 'break-all' }}>
                  {video.filename || '—'}
                </span>
                <span style={{ color: 'var(--ink-4)' }}>Resolution</span>
                <span className="tnum" style={{ color: 'var(--ink-2)' }}>
                  {dims ? `${dimensionLabel(dims.w, dims.h)}${aspectLabel(dims.w, dims.h) ? ` · ${aspectLabel(dims.w, dims.h)}` : ''}` : 'Unknown'}
                </span>
                <span style={{ color: 'var(--ink-4)' }}>Length</span>
                <span className="tnum" style={{ color: 'var(--ink-2)' }}>
                  {video.durationSec
                    ? `${Math.floor(video.durationSec / 60)}:${String(Math.round(video.durationSec % 60)).padStart(2, '0')}`
                    : 'Unknown'}
                </span>
                <span style={{ color: 'var(--ink-4)' }}>File size</span>
                <span className="tnum" style={{ color: 'var(--ink-2)' }}>
                  {video.sizeMb ? `${video.sizeMb} MB` : 'Unknown'}
                </span>
                <span style={{ color: 'var(--ink-4)' }}>Source</span>
                <span style={{ color: 'var(--ink-2)' }}>
                  {isUpload ? 'Uploaded directly to CMS' : driveId ? 'Google Drive' : 'Unknown'}
                </span>
              </div>

              <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
                {driveLink && (
                  <a href={driveLink} target="_blank" rel="noopener noreferrer"
                     style={{
                       display: 'inline-flex', alignItems: 'center', gap: 8,
                       padding: '8px 14px', borderRadius: 6,
                       background: 'var(--ink-0)', color: 'var(--on-accent)',
                       fontSize: 13, fontWeight: 500, textDecoration: 'none',
                     }}>
                    <Icon.drive size={14} />
                    <span>Open in Google Drive</span>
                  </a>
                )}
                {video.mediaUrl && !video.pendingSync && (
                  <Button variant="secondary" size="md" icon={<Icon.play size={11} />}
                    onClick={() => setTesting(true)}
                    title="Play this on one real screen for a short time, then put it back">
                    Test on a screen
                  </Button>
                )}
              </div>
            </div>
          );
        })()}
        </div>
        {/* Unmute toggle is video-only — a still has no audio. */}
        {video.type !== 'image' && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: 12,
          padding: '12px 16px', borderTop: 'var(--border)',
          background: 'var(--ink-9)',
        }}>
          <div style={{ flex: 1 }}>
            <div style={{ fontSize: 12, fontWeight: 500, color: 'var(--ink-1)' }}>Default to unmute</div>
            <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 2 }}>
              When the screen is muted, this video still plays with sound.
            </div>
          </div>
          <button
            disabled={unmuteBusy}
            onClick={() => onToggleUnmute(!defaultUnmute)}
            style={{
              position: 'relative',
              width: 38, height: 22, borderRadius: 999,
              background: defaultUnmute ? 'var(--ink-0)' : 'var(--ink-6)',
              transition: 'background .15s',
              cursor: unmuteBusy ? 'wait' : 'pointer',
              opacity: unmuteBusy ? 0.6 : 1,
            }}>
            <span style={{
              position: 'absolute', top: 2, left: defaultUnmute ? 18 : 2,
              width: 18, height: 18, borderRadius: '50%',
              background: '#fff', transition: 'left .15s',
              boxShadow: '0 1px 3px rgba(0,0,0,0.2)',
            }} />
          </button>
        </div>
        )}
      </div>
    </div>
    </>
  );
};

const BrandNavRow = ({ brand, active, onClick }) => (
  <button onClick={onClick} style={{
    display: 'flex', alignItems: 'center', gap: 10,
    width: '100%', padding: '7px 10px', borderRadius: 6,
    background: active ? 'var(--ink-8)' : 'transparent',
    textAlign: 'left',
  }}>
    <BrandMark brand={brand.name} size={18} logoUrl={brand.logoUrl} />
    <span style={{ flex: 1, fontSize: 13, fontWeight: active ? 500 : 400, color: active ? 'var(--ink-1)' : 'var(--ink-2)' }}>{brand.name}</span>
    <span className="tnum" style={{ fontSize: 11, color: 'var(--ink-4)' }}>{brand.videos}</span>
  </button>
);

// v0.1.64: product-line row in the brand's Products rail. Shows the
// line name, total count, and (when some are active in tm:rw) a small
// "N active" hint. `tone="warn"` styles the Orphans entry.
const ProductNavRow = ({ label, count, activeCount = 0, active, onClick, tone, title }) => (
  <button onClick={onClick} title={title} style={{
    display: 'flex', alignItems: 'center', gap: 8,
    width: '100%', padding: '6px 10px', borderRadius: 6,
    background: active ? 'var(--ink-8)' : 'transparent',
    textAlign: 'left', fontSize: 12,
    fontWeight: active ? 500 : 400,
    color: tone === 'warn' ? 'var(--warn)' : active ? 'var(--ink-1)' : 'var(--ink-3)',
  }}>
    <span style={{ flex: 1, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{label}</span>
    {activeCount > 0 && (
      <span className="tnum" style={{ fontSize: 10, color: 'var(--ok)' }}>{activeCount} active</span>
    )}
    <span className="tnum" style={{ color: 'var(--ink-4)' }}>{count}</span>
  </button>
);

// Upload panel — slide-over on the right when open. v0.1.20: real
// upload, replacing the v0.1.6 "Coming soon" placeholder. Posts
// multipart/form-data to /api/library/upload, streams progress via
// XHR upload events, and triggers a library-refresh so the new
// video appears in the grid immediately instead of waiting for the
// 60-second useLibrary tick.
const UploadPanel = ({ open, onClose }) => {
  const vp = useViewport();
  const compact = vp.isCompact;
  // Phone / small tablet: full-width sheet that takes the whole pane.
  // Laptop+: 420 px slide-over from the right.
  const panelWidth = compact ? '100%' : 420;

  // Form state
  const [file, setFile] = React.useState(null);
  const [brand, setBrand] = React.useState('');
  const [title, setTitle] = React.useState('');
  const [product, setProduct] = React.useState('');
  // Upload state
  const [uploading, setUploading] = React.useState(false);
  const [progress, setProgress] = React.useState(0);    // 0..1
  const [error, setError] = React.useState(null);
  // After a successful upload the panel stays open on a "test it first?" step
  // instead of closing, so a new clip can be checked on real hardware before
  // it is pushed anywhere.
  const [uploaded, setUploaded] = React.useState(null);
  const [testingUpload, setTestingUpload] = React.useState(false);
  const inflightRef = React.useRef(null);
  const fileInputRef = React.useRef(null);

  // Brand options sourced from the live library. Falls back to the
  // bare MOCK_BRANDS array if useLibrary hasn't synced yet. New
  // brands can still be created from the typed-text field below the
  // dropdown — useful when uploading the first asset for an asset-
  // free brand.
  const brands = (window.MOCK_BRANDS || []).map(b => ({
    id: b.id || b.name,
    name: b.name || b.id,
  }));

  // Reset state when the panel closes so re-opening starts fresh.
  React.useEffect(() => {
    if (!open) {
      if (inflightRef.current) try { inflightRef.current.abort(); } catch (_) {}
      inflightRef.current = null;
      setFile(null); setBrand(''); setTitle(''); setProduct('');
      setUploading(false); setProgress(0); setError(null);
      setUploaded(null); setTestingUpload(false);
    }
  }, [open]);

  const startAnother = () => {
    setFile(null); setTitle(''); setProduct('');
    setProgress(0); setError(null); setUploaded(null);
  };

  const onPickFile = (f) => {
    setFile(f);
    setError(null);
    // Default the title from the filename stem if the user hasn't
    // typed something. They can still edit afterwards.
    if (f && !title) {
      const stem = f.name.replace(/\.[^.]+$/, '');
      setTitle(stem);
    }
  };

  const handleSubmit = async () => {
    if (!file || !brand) {
      setError(!file ? 'Pick a video file first.' : 'Pick or type a brand.');
      return;
    }
    setUploading(true);
    setProgress(0);
    setError(null);
    try {
      const promise = uploadVideo({
        file, brand, title, product,
        onProgress: (frac) => setProgress(frac),
      });
      inflightRef.current = promise;
      const result = await promise;
      // Optimistic insert: hand the new entry to useLibrary in the
      // event detail. It pushes the row into MOCK_VIDEOS straight
      // away and bumps the version counter, so the grid re-renders
      // *immediately* with no /api/library round-trip on the
      // critical path. The next interval tick reconciles with the
      // server. Previously we dispatched a bare event and waited
      // for the round-trip — perceptibly slow on a 450 kB library.
      window.dispatchEvent(new CustomEvent('library-refresh', {
        detail: { video: result?.video },
      }));
      showToast(`Uploaded "${result?.video?.title || file.name}"`, 'ok');
      if (result?.video?.mediaUrl) setUploaded(result.video);
      else onClose();
    } catch (e) {
      setError(e.message || 'Upload failed.');
    } finally {
      setUploading(false);
      inflightRef.current = null;
    }
  };

  return (
  <div style={{
    position: 'absolute', top: 0, right: 0, bottom: 0, left: compact && open ? 0 : 'auto',
    width: open ? panelWidth : 0,
    background: 'var(--ink-10)', borderLeft: open && !compact ? 'var(--border)' : 'none',
    overflow: 'hidden',
    transition: 'width .2s ease',
    display: 'flex', flexDirection: 'column',
    zIndex: 25,
  }}>
    <div style={{ width: panelWidth, maxWidth: '100%', display: 'flex', flexDirection: 'column', height: '100%' }}>
      <div style={{ display: 'flex', alignItems: 'center', padding: '14px 20px', borderBottom: 'var(--border)' }}>
        <div style={{ flex: 1 }}>
          <div style={{ fontSize: 14, fontWeight: 500, color: 'var(--ink-1)' }}>Upload video</div>
          <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 1 }}>
            MP4 / MOV / WebM · up to 1 GB
          </div>
        </div>
        <Button variant="ghost" size="sm" icon={<Icon.close size={14} />} onClick={onClose} disabled={uploading} />
      </div>

      {uploaded ? (
        <>
          <div style={{ flex: 1, overflow: 'auto', padding: 20, display: 'flex', flexDirection: 'column', gap: 12 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, fontSize: 15, fontWeight: 500, color: 'var(--ink-1)' }}>
              <span style={{ color: 'var(--ok)', display: 'flex' }}><Icon.check size={16} /></span>
              Uploaded
            </div>
            <div style={{ fontSize: 13, color: 'var(--ink-2)', lineHeight: 1.5 }}>
              <b style={{ fontWeight: 500, color: 'var(--ink-1)' }}>{uploaded.title}</b> is in the library
              {uploaded.sizeMb ? <span className="tnum" style={{ color: 'var(--ink-4)' }}> · {uploaded.sizeMb} MB</span> : null}.
            </div>
            <div style={{ fontSize: 13, color: 'var(--ink-3)', lineHeight: 1.5 }}>
              Test it on one screen before it goes anywhere else. It plays for a minute or two, then the screen goes back to its own playlist.
            </div>
          </div>
          <div style={{ padding: '14px 20px', borderTop: 'var(--border)', display: 'flex', gap: 8, alignItems: 'center' }}>
            <Button variant="ghost" size="sm" onClick={startAnother}>Upload another</Button>
            <div style={{ flex: 1 }} />
            <Button variant="secondary" size="sm" onClick={onClose}>Done</Button>
            <Button variant="primary" size="sm" icon={<Icon.play size={11} />} onClick={() => setTestingUpload(true)}>
              Test on a screen
            </Button>
          </div>
          {testingUpload && (
            <TestOnScreenModal videos={[uploaded]} onClose={() => setTestingUpload(false)} />
          )}
        </>
      ) : (
      <>
      <div style={{ flex: 1, overflow: 'auto', padding: 20, display: 'flex', flexDirection: 'column', gap: 14 }}>
        {/* File picker — visual dropzone with hidden native input. */}
        <div
          onClick={() => !uploading && fileInputRef.current?.click()}
          onDragOver={(e) => { e.preventDefault(); }}
          onDrop={(e) => {
            e.preventDefault();
            if (uploading) return;
            const f = e.dataTransfer?.files?.[0];
            if (f) onPickFile(f);
          }}
          style={{
            border: '1.5px dashed var(--ink-6)', borderRadius: 10,
            padding: 22, textAlign: 'center',
            background: file ? 'var(--ink-9)' : 'transparent',
            cursor: uploading ? 'not-allowed' : 'pointer',
            opacity: uploading ? 0.6 : 1,
          }}>
          <input
            ref={fileInputRef}
            type="file"
            accept="video/mp4,video/quicktime,video/webm,video/*"
            style={{ display: 'none' }}
            onChange={(e) => {
              const f = e.target.files?.[0];
              if (f) onPickFile(f);
            }}
          />
          {file ? (
            <>
              <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', wordBreak: 'break-all' }}>
                {file.name}
              </div>
              <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 4 }}>
                {(file.size / 1_000_000).toFixed(1)} MB · click to change
              </div>
            </>
          ) : (
            <>
              <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>
                Drop a video here, or click to browse
              </div>
              <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 4 }}>
                MP4 / MOV / WebM / MKV
              </div>
            </>
          )}
        </div>

        {/* Brand — dropdown of known brands, plus a free-type field
            so the operator can create one on the fly for a casual
            upload. Server auto-registers any new brand id. */}
        <div>
          <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-2)', marginBottom: 6 }}>
            Brand
          </div>
          {brands.length > 0 && (
            <select
              value={brand}
              onChange={(e) => setBrand(e.target.value)}
              disabled={uploading}
              style={{
                width: '100%', padding: '8px 10px', fontSize: 13,
                border: 'var(--border)', borderRadius: 6,
                background: 'var(--ink-10)', color: 'var(--ink-1)',
                marginBottom: 6,
              }}>
              <option value="">— pick a brand —</option>
              {brands.map(b => (
                <option key={b.id} value={b.id}>{b.name}</option>
              ))}
              <option value="__new__">+ Or type a new brand below</option>
            </select>
          )}
          <Input
            placeholder={brands.length ? 'Or type a brand id (lowercase, no spaces)' : 'Brand id (e.g. sonos)'}
            value={brand === '__new__' ? '' : brand}
            onChange={(e) => setBrand(e.target.value.trim().toLowerCase().replace(/\s+/g, '-'))}
            disabled={uploading}
          />
        </div>

        {/* Title — pre-filled from filename, editable. */}
        <div>
          <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-2)', marginBottom: 6 }}>
            Title
          </div>
          <Input
            placeholder="What this video is called in the library"
            value={title}
            onChange={(e) => setTitle(e.target.value)}
            disabled={uploading}
          />
        </div>

        {/* Product — optional sub-category. */}
        <div>
          <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-2)', marginBottom: 6 }}>
            Product <span style={{ color: 'var(--ink-4)', fontWeight: 400 }}>· optional</span>
          </div>
          <Input
            placeholder="e.g. Arc Ultra, Era 300"
            value={product}
            onChange={(e) => setProduct(e.target.value)}
            disabled={uploading}
          />
        </div>

        {/* Progress + error */}
        {uploading && (
          <div>
            <div style={{ height: 6, borderRadius: 3, background: 'var(--ink-8)', overflow: 'hidden' }}>
              <div style={{
                width: `${Math.round(progress * 100)}%`,
                height: '100%',
                background: 'var(--ink-0)',
                transition: 'width .1s linear',
              }} />
            </div>
            <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 6, textAlign: 'right', fontFamily: 'ui-monospace, monospace' }}>
              {Math.round(progress * 100)}%
            </div>
          </div>
        )}
        {error && (
          <div style={{
            padding: 10, borderRadius: 6,
            background: 'rgba(166, 56, 36, 0.08)',
            color: '#A63824', fontSize: 12,
          }}>
            {error}
          </div>
        )}
      </div>

      {/* Footer: cancel + submit. */}
      <div style={{ padding: '14px 20px', borderTop: 'var(--border)', display: 'flex', gap: 8, alignItems: 'center' }}>
        <div style={{ flex: 1 }} />
        <Button variant="ghost" size="sm" onClick={onClose} disabled={uploading}>
          Cancel
        </Button>
        <Button
          variant="primary" size="sm"
          icon={<Icon.upload size={13} />}
          onClick={handleSubmit}
          disabled={uploading || !file || !brand}>
          {uploading ? 'Uploading…' : 'Upload'}
        </Button>
      </div>
      </>
      )}
    </div>
  </div>
  );
};

// v0.1.97: Experiences — guided brand experiences (interactive HTML the tablet
// caches and runs offline). Its own section in the content library because it
// isn't a video: you don't push it to a playlist, you point a screen at it from
// the screen's page.
//
// Upload is admin/owner only (experiences.edit). The server refuses any page
// that isn't fully self-contained; we surface that refusal verbatim, because
// "why was my file rejected" is exactly what the uploader needs to know.
// Local size formatter — ScreenDetail's formatBytes is module-scoped there and
// isn't on window, so it isn't reachable from this file. Experiences are tens
// of KB, so KB/MB is all we need.
const formatExpSize = (n) => {
  if (n == null) return '—';
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  if (n >= 1024) return `${Math.round(n / 1024)} KB`;
  return `${n} B`;
};

// Rail key for the Experiences pseudo-brand. Namespaced so it can't collide
// with a real brand id from the library.
const EXPERIENCES_KEY = '__experiences__';

const ExperiencesPane = ({ canManage, isMobile }) => {
  const { experiences, loading, error, reload } = useExperiences();
  const [busy, setBusy] = React.useState(false);
  const [uploadErr, setUploadErr] = React.useState(null);
  const [uploadWarn, setUploadWarn] = React.useState(null);
  const fileRef = React.useRef(null);

  const onPick = async (e) => {
    const file = e.target.files && e.target.files[0];
    e.target.value = '';              // let the same file be re-picked after a fix
    if (!file) return;
    setUploadErr(null);
    setBusy(true);
    try {
      const res = await uploadExperience({ file, name: file.name.replace(/\.html?$/i, '') });
      // v0.2.6: the upload succeeded, but the page may use CSS the oldest
      // screens can't render. Inline and persistent, like the reject above —
      // a toast would vanish, and vanishing is how this class of bug gets
      // discovered from a shop floor instead of from here.
      setUploadWarn(
        (res.warnings && res.warnings.length)
          ? { name: res.experience?.name || file.name, list: res.warnings, chrome: res.legacyChrome }
          : null
      );
      showToast(`Uploaded “${res.experience?.name || file.name}”`, 'ok');
      reload();
    } catch (err) {
      setUploadErr(err.message);      // inline, not a toast — it's long + actionable
    } finally {
      setBusy(false);
    }
  };

  const onDelete = async (exp) => {
    if (!window.confirm(`Delete “${exp.name}”?\n\nAny screen using it falls back to its video loop.`)) return;
    try {
      await deleteExperience(exp.id);
      showToast(`Deleted “${exp.name}”`, 'ok');
      reload();
    } catch (err) {
      showToast(`Failed: ${err.message}`, 'err');
    }
  };

  return (
    <div>
      <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap', marginBottom: 16 }}>
        <div style={{ flex: 1, minWidth: 220 }}>
          <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)' }}>Guided experiences</div>
          <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 2, maxWidth: 560 }}>
            Interactive pages a customer can tap through on a screen. The screen downloads it
            once and runs it from its own storage, so it keeps working with no wifi. Point a
            screen at one from that screen’s page → Display &amp; playback → Guided experience.
          </div>
        </div>
        {canManage && (
          <>
            <input
              ref={fileRef}
              type="file"
              accept=".html,text/html"
              onChange={onPick}
              style={{ display: 'none' }}
            />
            <Button
              variant="primary" size="sm"
              icon={<Icon.upload size={13} />}
              disabled={busy}
              onClick={() => fileRef.current && fileRef.current.click()}>
              {busy ? 'Uploading…' : 'Upload experience'}
            </Button>
          </>
        )}
      </div>

      {uploadErr && (
        <div style={{
          border: '1px solid var(--err, #b3261e)', borderRadius: 8,
          background: 'var(--ink-9)', padding: '12px 14px', marginBottom: 16,
          fontSize: 12, color: 'var(--ink-1)', lineHeight: 1.5,
        }}>
          <div style={{ fontWeight: 600, marginBottom: 4 }}>That file wasn’t accepted</div>
          <div style={{ color: 'var(--ink-3)' }}>{uploadErr}</div>
          <div style={{ marginTop: 8 }}>
            <Button variant="ghost" size="sm" onClick={() => setUploadErr(null)}>Dismiss</Button>
          </div>
        </div>
      )}

      {/* v0.2.6: uploaded fine, but won't render right on the oldest screens.
          Amber not red — the file is in the library and usable; this is a
          "know before you put it on a legacy box" notice, not a failure. */}
      {uploadWarn && (
        <div style={{
          border: '1px solid var(--warn, #e8a33d)', borderRadius: 8,
          background: 'var(--ink-9)', padding: '12px 14px', marginBottom: 16,
          fontSize: 12, color: 'var(--ink-1)', lineHeight: 1.5,
        }}>
          <div style={{ fontWeight: 600, marginBottom: 4 }}>
            “{uploadWarn.name}” uploaded — but it won’t render correctly on your oldest screens
          </div>
          <div style={{ color: 'var(--ink-3)', marginBottom: 6 }}>
            Those run Chrome {uploadWarn.chrome}, which silently ignores newer CSS: the rule is
            dropped, nothing errors, and the layout just breaks on the screen. Modern screens are
            unaffected.
          </div>
          <ul style={{ margin: '0 0 0 16px', padding: 0, color: 'var(--ink-3)' }}>
            {uploadWarn.list.map((w, i) => <li key={i} style={{ marginBottom: 4 }}>{w}</li>)}
          </ul>
          <div style={{ marginTop: 8 }}>
            <Button variant="ghost" size="sm" onClick={() => setUploadWarn(null)}>Dismiss</Button>
          </div>
        </div>
      )}

      {loading ? (
        <div style={{ padding: '40px 16px', textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>Loading experiences…</div>
      ) : error ? (
        <div style={{ padding: '40px 16px', textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>Couldn’t load experiences ({error}).</div>
      ) : experiences.length === 0 ? (
        <div style={{ padding: '40px 16px', textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>
          No guided experiences yet.{canManage ? ' Upload a self-contained HTML file to add one.' : ''}
        </div>
      ) : (
        <div style={{
          display: 'grid',
          gridTemplateColumns: isMobile ? '1fr' : 'repeat(auto-fill, minmax(280px, 1fr))',
          gap: 12,
        }}>
          {experiences.map((e) => (
            <div key={e.id} style={{
              border: 'var(--border)', borderRadius: 10, background: 'var(--ink-10)',
              padding: '14px 16px', display: 'flex', flexDirection: 'column', gap: 8,
            }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                <div style={{ flex: 1, minWidth: 0 }}>
                  <div style={{ fontSize: 13, fontWeight: 500, color: 'var(--ink-1)', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>{e.name}</div>
                  <div style={{ fontSize: 11, color: 'var(--ink-4)', marginTop: 2 }}>
                    {e.brand ? `${e.brand} · ` : ''}{formatExpSize(e.sizeBytes)}
                    {!e.builtin && e.uploadedBy ? ` · ${e.uploadedBy}` : ''}
                  </div>
                </div>
                {e.builtin && (
                  <Chip tone="outline" size="sm">Built in</Chip>
                )}
              </div>
              <div style={{ display: 'flex', gap: 6, marginTop: 2 }}>
                <a href={e.url} target="_blank" rel="noopener noreferrer" style={{ textDecoration: 'none' }}>
                  <Button variant="secondary" size="sm">Preview ↗</Button>
                </a>
                {canManage && !e.builtin && (
                  <Button variant="ghost" size="sm" onClick={() => onDelete(e)}>Delete</Button>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </div>
  );
};

const ContentLibrary = () => {
  // 'all' = show every brand. Otherwise, brand id (e.g. 'sonos').
  const [activeBrand, setActiveBrand] = React.useState('all');
  // v0.1.64: product-line filter within a brand. null = all products;
  // a productLine string filters to that line; '__orphans__' shows
  // only videos tm:rw doesn't recognise as assigned. Driven by the
  // Products rail. Picking a real product line also auto-selects its
  // active videos (see pickProduct).
  const [activeProduct, setActiveProduct] = React.useState(null);
  const [selected, setSelected] = React.useState(new Set());
  const [uploadOpen, setUploadOpen] = React.useState(false);
  // v0.2.x: "needs re-encoding" cross-brand filter — narrows the grid to
  // videos flagged too heavy for the older screens (4K / >1080p / oversized).
  const [heavyOnly, setHeavyOnly] = React.useState(false);
  // v0.1.86: the server upload endpoint requires library.edit, so only show
  // "Upload content" to users who actually have it — a viewer used to see the
  // button and hit a 403. Everyone from `user` up (owner/super_admin/admin/
  // manager/user/brand_partner) can upload; viewers can't.
  const auth = useAuth();
  const canUpload = can(auth.user || { permissions: [] }, 'library.edit');
  // v0.1.97: uploading a guided experience is admin/owner only — arbitrary
  // HTML+JS fullscreen on a shop-floor screen, tighter than library.edit.
  const canManageExperiences = can(auth.user || { permissions: [] }, 'experiences.edit');
  // v0.1.27: command palette can fire `open-upload-panel` to pop
  // the panel from anywhere — registered here because the panel
  // state lives in this component. Listener only attaches while
  // the library page is mounted, so dispatching from another
  // page after the palette navigates here works.
  React.useEffect(() => {
    const open = () => setUploadOpen(true);
    window.addEventListener('open-upload-panel', open);
    return () => window.removeEventListener('open-upload-panel', open);
  }, []);
  const [previewVideo, setPreviewVideo] = React.useState(null);
  // Command palette "Open a video…" navigates here then fires
  // `open-video-preview` with the chosen id; pop the preview modal.
  // Listener only attaches while the library is mounted, so the palette
  // navigating in first (plus its deferred dispatch) is what reaches it.
  React.useEffect(() => {
    const onPreview = (e) => {
      const id = e?.detail?.videoId;
      const vid = (window.MOCK_VIDEOS || []).find((v) => v.id === id);
      if (vid) setPreviewVideo(vid);
    };
    window.addEventListener('open-video-preview', onPreview);
    return () => window.removeEventListener('open-video-preview', onPreview);
  }, []);
  const [pushPickerOpen, setPushPickerOpen] = React.useState(false);
  const [testSelectedOpen, setTestSelectedOpen] = React.useState(false);
  // Brand sidebar search + grid/list view toggle + pagination.
  const [brandQuery, setBrandQuery] = React.useState('');
  // Main library search — filters the visible videos by title / brand /
  // product, case-insensitive. Mirrors AddContentModal's in-modal search.
  const [videoQuery, setVideoQuery] = React.useState('');
  // v0.1.56: list view is now the default and the choice persists
  // across sessions. List view shows the columns operators actually
  // need (resolution, length, file size) more clearly than the grid.
  const [view, setView] = React.useState(() => {
    try { return localStorage.getItem('library.viewMode') || 'list'; } catch { return 'list'; }
  });
  const setViewMode = (m) => {
    setView(m);
    try { localStorage.setItem('library.viewMode', m); } catch {}
  };
  const [page, setPage] = React.useState(0);
  // Mobile collapses the brand sidebar into a slide-down panel
  // toggled by a chip in the toolbar; this tracks the open/closed
  // state. On tablet+ the sidebar is always visible and this is
  // ignored.
  const [brandsOpenMobile, setBrandsOpenMobile] = React.useState(false);
  const vp = useViewport();
  const compact = vp.isCompact;
  const isMobile = vp.tier === 'mobile';
  const PAGE_SIZE = isMobile ? 12 : 24;

  // When navigated here from a screen detail page (Add content), the URL
  // carries ?target=<deviceId>. In that mode the Push button skips the
  // multi-screen PushPicker and goes straight to /api/screens/<id>/playlist.
  const route = useRoute();
  const targetDeviceId = route.params?.target || null;
  const live = useLiveScreens();
  const targetScreen = targetDeviceId
    ? live.screens?.find((s) => s.deviceId === targetDeviceId)
    : null;

  const toggle = (id) => {
    // v0.1.65: pendingSync videos (assigned in tm:rw but not yet in the
    // Drive folder) have no streamable file, so they can't be pushed —
    // ignore attempts to tick them.
    const vid = MOCK_VIDEOS.find(v => v.id === id);
    if (vid && vid.pendingSync) return;
    const n = new Set(selected);
    n.has(id) ? n.delete(id) : n.add(id);
    setSelected(n);
  };

  const isAll = activeBrand === 'all';
  // v0.1.97: Experiences is a pseudo-brand in the rail — selecting it swaps the
  // main pane for the guided-experience library instead of a video grid.
  const isExperiences = activeBrand === EXPERIENCES_KEY;
  const brand = (isAll || isExperiences) ? null : MOCK_BRANDS.find(b => b.id === activeBrand);
  // Videos for the current brand (or all). Product filtering applies on
  // top of this.
  const brandVideos = isAll
    ? MOCK_VIDEOS
    : MOCK_VIDEOS.filter(v => v.brand === brand?.name);
  const totalCount = MOCK_VIDEOS.length;
  // v0.2.x: fleet-wide count of videos that can't play on the older screens.
  const heavyCount = MOCK_VIDEOS.filter(isHeavy).length;

  // v0.1.69: the brand's video set is sectioned by the tm:rw tags the
  // server merges into each record (tmrwScope / productLine / tmrwActive
  // / tmrwAssigned):
  //   • Brand global — scope "brand": apply to the whole brand.
  //   • Products      — scope "family"/"product", grouped by productLine.
  //   • Orphans       — in Screens/Brand Content/{brand} but unknown to
  //                     the asset manager (tmrwAssigned === false).
  //   • All           — the flat set.
  // Only meaningful inside one brand; the rail hides sections in "All
  // brands".
  const ORPHAN = '__orphans__';
  const BRAND_GLOBAL = '__brand_global__';
  // v0.1.71: a single "Products" entry (replacing the per-product-line
  // rows) that lists every product/family-scope video for the brand.
  const PRODUCTS = '__products__';
  const isBrandGlobal = (v) => v.tmrwAssigned !== false && v.tmrwScope === 'brand';
  const isProductVid = (v) => v.tmrwAssigned !== false && v.tmrwScope !== 'brand' && !!v.productLine;
  const brandGlobalCount = isAll ? 0 : brandVideos.filter(isBrandGlobal).length;
  const productLines = React.useMemo(() => {
    if (isAll) return [];
    const byLine = new Map();
    for (const v of brandVideos) {
      if (!isProductVid(v)) continue;
      const cur = byLine.get(v.productLine) || { name: v.productLine, count: 0, active: 0 };
      cur.count += 1;
      if (v.tmrwActive) cur.active += 1;
      byLine.set(v.productLine, cur);
    }
    return [...byLine.values()].sort((a, b) => a.name.localeCompare(b.name));
  }, [brandVideos, isAll]);
  // "Products" nav count = how many distinct products the brand has;
  // its active-hint sums the per-line active counts.
  const productCount = productLines.length;
  const productActiveCount = productLines.reduce((s, p) => s + p.active, 0);
  const orphanCount = isAll ? 0 : brandVideos.filter(v => v.tmrwAssigned === false).length;
  // Whether tm:rw tagging is present at all for this brand. When the
  // asset manager has no videos for the brand yet, every record is an
  // orphan — we soften the empty-state copy in that case rather than
  // implying something's broken.
  const hasTmrwData = !isAll && brandVideos.some(v => v.tmrwAssigned === true);

  const visibleVideos = React.useMemo(() => {
    let base;
    if (isAll || !activeProduct) base = brandVideos;
    else if (activeProduct === ORPHAN) base = brandVideos.filter(v => v.tmrwAssigned === false);
    else if (activeProduct === BRAND_GLOBAL) base = brandVideos.filter(isBrandGlobal);
    else if (activeProduct === PRODUCTS) base = brandVideos.filter(isProductVid);
    else base = brandVideos.filter(v => isProductVid(v) && v.productLine === activeProduct);
    if (heavyOnly) base = base.filter(isHeavy);
    const q = videoQuery.trim().toLowerCase();
    if (!q) return base;
    return base.filter(v =>
      [v.title, v.brand, v.product].some(f => (f || '').toLowerCase().includes(q)),
    );
  }, [brandVideos, isAll, activeProduct, videoQuery, heavyOnly]);

  // Selecting a nav entry filters the list. Brand-global videos are a
  // small, coherent set, so we also auto-tick the active, pushable ones
  // for a one-click "push the brand video". Products / Orphans / All are
  // too broad to auto-select — the operator picks rows themselves.
  const pickProduct = (line) => {
    setActiveProduct(line);
    setBrandsOpenMobile(false);
    if (line === BRAND_GLOBAL) {
      const next = new Set();
      for (const v of brandVideos) {
        // Skip pendingSync — assigned in tm:rw but no streamable file yet.
        if (isBrandGlobal(v) && v.tmrwActive && !v.pendingSync) next.add(v.id);
      }
      setSelected(next);
    }
  };

  // Brand sidebar filter — case-insensitive substring on display name.
  const filteredBrands = brandQuery.trim()
    ? MOCK_BRANDS.filter(b => b.name.toLowerCase().includes(brandQuery.toLowerCase()))
    : MOCK_BRANDS;

  // Reset pagination whenever the visible-set changes shape.
  React.useEffect(() => { setPage(0); }, [activeBrand, view, activeProduct, videoQuery, heavyOnly]);
  // v0.1.64: switching brand clears the product filter + selection so
  // we don't carry one brand's product line / ticks into another.
  React.useEffect(() => { setActiveProduct(null); setSelected(new Set()); }, [activeBrand]);
  // If the active brand vanishes from MOCK_BRANDS (a Drive rescan via
  // useLibrary rewrites the array each poll), fall back to 'all' rather
  // than dereferencing an undefined brand and whitescreening.
  //
  // v0.1.99: Experiences is a PSEUDO-brand — it's deliberately not in
  // MOCK_BRANDS, so `brand` is null for it by design. Without this exemption
  // the guard fired on every click and bounced straight back to All, which
  // read as "clicking Experiences does nothing".
  React.useEffect(() => {
    if (!isAll && !isExperiences && !brand) setActiveBrand('all');
  }, [isAll, isExperiences, brand]);

  const totalPages = Math.max(1, Math.ceil(visibleVideos.length / PAGE_SIZE));
  const safePage = Math.min(page, totalPages - 1);
  const pagedVideos = visibleVideos.slice(safePage * PAGE_SIZE, (safePage + 1) * PAGE_SIZE);
  const startIdx = visibleVideos.length === 0 ? 0 : safePage * PAGE_SIZE + 1;
  const endIdx = Math.min((safePage + 1) * PAGE_SIZE, visibleVideos.length);

  return (
    <AppShell current="library">
      <PageHeader
        crumbs={isExperiences
          ? ['Content library', 'Experiences']
          : isAll ? ['Content library', 'All brands'] : ['Content library', brand?.name || activeBrand]}
        title={isExperiences ? 'Experiences' : (isAll ? 'All brands' : (brand?.name || activeBrand))}
        actions={
          // Experiences has its own header + upload button inside the pane —
          // the Drive-sync note and video upload don't apply to it.
          isExperiences ? null : (
          <>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, fontSize: 11, color: 'var(--ink-4)', marginRight: 6 }}>
              <Icon.drive size={13} />
              <span>Drive synced · 2 min ago</span>
            </div>
            {/* v0.2.x: "needs re-encoding" filter — real filter logic now, so
                the old "no filtering wired up" note no longer applies. Only
                shown when the fleet actually has heavy videos. */}
            {heavyCount > 0 && (
              <Button
                variant={heavyOnly ? 'primary' : 'ghost'}
                size="sm"
                icon={<Icon.warning size={13} />}
                onClick={() => setHeavyOnly(v => !v)}
                title="Show only videos too heavy for the older screens (4K / above 1080p / oversized) — these need re-encoding"
                style={heavyOnly ? undefined : { color: 'var(--warn)' }}
              >
                {heavyCount} need re-encoding
              </Button>
            )}
            {canUpload && (
              <Button variant="primary" size="sm" icon={<Icon.upload size={13} />} onClick={() => setUploadOpen(true)}>Upload content</Button>
            )}
          </>
          )
        }
      />
      {/* Scoped-push banner — appears only when ?target= is in the URL.
          Push button behaviour (below) sends straight to that screen,
          skipping the multi-screen tickbox picker. */}
      {targetDeviceId && (
        <div style={{
          display: 'flex', alignItems: 'center', gap: 12,
          padding: '10px 24px', background: 'var(--ink-9)',
          borderBottom: 'var(--border)',
        }}>
          <StatusDot status={targetScreen?.online ? 'online' : 'offline'} />
          <div style={{ flex: 1, fontSize: 12, color: 'var(--ink-2)' }}>
            Adding to <span style={{ fontWeight: 500, color: 'var(--ink-1)' }}>{targetScreen?.name || targetDeviceId}</span>
            {!targetScreen && ' (not currently registered)'}
          </div>
          <Button variant="ghost" size="sm" onClick={() => navigate('/library')}>Push to multiple instead</Button>
        </div>
      )}
      <div style={{ flex: 1, display: 'flex', position: 'relative', minHeight: 0 }}>
        {/* Left pane — brand + product nav. On compact viewports
            (tablet / mobile) this is hidden by default and exposed
            via a "Brands" chip in the toolbar that slides it down
            from the top of the main pane. */}
        <div style={{
          // On compact viewports, render as an overlay slide-down
          // panel instead of a column. On laptop+ it's always
          // visible as a left rail.
          width: compact ? '100%' : 220,
          borderRight: compact ? 'none' : 'var(--border)',
          borderBottom: compact ? 'var(--border)' : 'none',
          padding: '14px 10px', background: 'var(--ink-9)',
          overflow: 'auto', flexShrink: 0,
          display: compact && !brandsOpenMobile ? 'none' : 'block',
          position: compact ? 'absolute' : 'static',
          top: 0, left: 0, right: 0,
          maxHeight: compact ? '60%' : 'none',
          zIndex: compact ? 20 : 'auto',
          boxShadow: compact ? '0 12px 32px -8px rgba(20,20,20,0.18)' : 'none',
        }}>
          <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-4)', textTransform: 'uppercase', letterSpacing: 0.5, padding: '2px 10px 6px' }}>Brands</div>
          <div style={{ padding: '0 4px 8px' }}>
            <Input
              placeholder="Filter brands…"
              value={brandQuery}
              onChange={(e) => setBrandQuery(e.target.value)}
              leadingIcon={<Icon.search size={12} />}
              size="sm"
            />
          </div>
          <div style={{ display: 'flex', flexDirection: 'column', gap: 1, marginBottom: 16 }}>
            {!brandQuery && (
              <BrandNavRow brand={{ id: 'all', name: 'All', videos: totalCount }} active={isAll} onClick={() => { setActiveBrand('all'); setBrandsOpenMobile(false); }} />
            )}
            {/* v0.1.97: Experiences gets its own rail entry rather than sitting
                among the brands — it isn't a video library, it's the set of
                interactive pages a screen can be pointed at. */}
            {!brandQuery && (
              <BrandNavRow
                brand={{ id: EXPERIENCES_KEY, name: 'Experiences' }}
                active={isExperiences}
                onClick={() => { setActiveBrand(EXPERIENCES_KEY); setBrandsOpenMobile(false); }}
              />
            )}
            {filteredBrands.map(b => <BrandNavRow key={b.id} brand={b} active={b.id === activeBrand} onClick={() => { setActiveBrand(b.id); setBrandsOpenMobile(false); }} />)}
            {brandQuery && filteredBrands.length === 0 && (
              <div style={{ padding: '12px 10px', fontSize: 11, color: 'var(--ink-4)', fontStyle: 'italic' }}>
                No brands match "{brandQuery}"
              </div>
            )}
          </div>
          {brand && (
            <>
              {/* v0.1.71: brand content sectioned into four lists — All /
                  Products / Brand videos / Orphans (Unassigned) — derived
                  from the tm:rw asset-manager tags the server merges into
                  each video. Each opens the same columned list view. */}
              <div style={{ fontSize: 11, fontWeight: 500, color: 'var(--ink-4)', textTransform: 'uppercase', letterSpacing: 0.5, padding: '2px 10px 8px' }}>{brand.name}</div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 1 }}>
                <ProductNavRow
                  label="All" count={brandVideos.length}
                  active={activeProduct === null}
                  onClick={() => { setActiveProduct(null); setBrandsOpenMobile(false); }}
                />
                {productCount > 0 && (
                  <ProductNavRow
                    label="Products" count={productCount}
                    activeCount={productActiveCount}
                    title="Videos assigned to a specific product or product family"
                    active={activeProduct === PRODUCTS}
                    onClick={() => pickProduct(PRODUCTS)}
                  />
                )}
                {brandGlobalCount > 0 && (
                  <ProductNavRow
                    label="Brand videos" count={brandGlobalCount}
                    title="Brand-scope videos — apply to the whole brand"
                    active={activeProduct === BRAND_GLOBAL}
                    onClick={() => pickProduct(BRAND_GLOBAL)}
                  />
                )}
                {orphanCount > 0 && (
                  <ProductNavRow
                    label="Orphans (Unassigned)" count={orphanCount} tone="warn"
                    title="Files in Screens/Brand Content that aren't matched to any assigned video"
                    active={activeProduct === ORPHAN}
                    onClick={() => pickProduct(ORPHAN)}
                  />
                )}
                {!hasTmrwData && orphanCount > 0 && (
                  <div style={{ fontSize: 10, color: 'var(--ink-4)', padding: '8px 10px 2px', lineHeight: 1.4 }}>
                    No assigned videos in the asset manager for {brand.name} yet — everything shows as an orphan until they're registered.
                  </div>
                )}
              </div>
            </>
          )}
        </div>

        {/* Main grid */}
        <div style={{
          flex: 1, minWidth: 0, overflow: 'auto',
          padding: isMobile ? '14px 12px 100px' : compact ? '16px 18px 100px' : '20px 24px 100px',
        }}>
          {/* v0.1.99: the Brands chip is the ONLY way to reopen the rail on a
              compact viewport (the rail is hidden there), so it has to render
              for the Experiences pane too — otherwise picking Experiences on a
              phone/tablet strands you with no way back to the brands. Hoisted
              out of the video-only branch below. */}
          {compact && (
            <div style={{ marginBottom: 12 }}>
              <button
                onClick={() => setBrandsOpenMobile((v) => !v)}
                style={{
                  display: 'inline-flex', alignItems: 'center', gap: 6,
                  height: 30, padding: '0 12px',
                  border: 'var(--border-strong)', borderRadius: 6,
                  background: brandsOpenMobile ? 'var(--ink-8)' : 'var(--ink-10)',
                  color: 'var(--ink-1)', fontSize: 12, fontWeight: 500,
                  cursor: 'pointer',
                }}>
                <Icon.library size={13} />
                <span>{isExperiences ? 'Experiences' : (isAll ? 'All brands' : (brand?.name || activeBrand))}</span>
                <Icon.chevD size={11} />
              </button>
            </div>
          )}
          {/* v0.1.97: Experiences owns the whole pane — it has no video grid,
              search, or grid/list toggle, so we render it instead of the
              video toolbar rather than trying to share one. */}
          {isExperiences ? (
            <ExperiencesPane canManage={canManageExperiences} isMobile={isMobile} />
          ) : (
          <>
          <div style={{
            display: 'flex',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: 10,
            marginBottom: 16,
          }}>
            <Input placeholder={isAll ? 'Search all videos…' : `Search ${brand?.name || ''} videos…`} value={videoQuery} onChange={(e) => setVideoQuery(e.target.value)} leadingIcon={<Icon.search size={13} />} size="sm" style={{ flex: 1, minWidth: 140, maxWidth: 280 }} />
            <span style={{ flex: 1 }} className="scr-mobile-hide" />
            <span style={{ fontSize: 12, color: 'var(--ink-4)' }} className="scr-mobile-hide">{visibleVideos.length} video{visibleVideos.length === 1 ? '' : 's'} · sorted by recent</span>
            <Button
              variant={view === 'grid' ? 'secondary' : 'ghost'}
              size="sm"
              icon={<Icon.grid size={13} />}
              onClick={() => setViewMode('grid')}
              title="Grid view"
            />
            <Button
              variant={view === 'list' ? 'secondary' : 'ghost'}
              size="sm"
              icon={<Icon.list size={13} />}
              onClick={() => setViewMode('list')}
              title="List view"
            />
          </div>
          {visibleVideos.length === 0 ? (
            <div style={{ padding: '40px 16px', textAlign: 'center', color: 'var(--ink-4)', fontSize: 13 }}>
              No videos for this brand yet.
            </div>
          ) : view === 'grid' ? (
            <div style={{
              display: 'grid',
              // Smaller minmax on phones so we get 2 columns rather than
              // 1 huge tile per row. minmax handles the wrap from 2 → 3
              // → 4+ as the viewport grows.
              gridTemplateColumns: isMobile
                ? 'repeat(auto-fill, minmax(140px, 1fr))'
                : 'repeat(auto-fill, minmax(200px, 1fr))',
              gap: isMobile ? 8 : 10,
            }}>
              {pagedVideos.map(v => (
                <VideoTile
                  key={v.id} v={v}
                  selected={selected.has(v.id)}
                  onToggle={() => toggle(v.id)}
                  onPreview={(vid) => setPreviewVideo(vid)}
                />
              ))}
            </div>
          ) : (
            <div style={{ border: 'var(--border)', borderRadius: 8, overflow: 'hidden', background: 'var(--ink-10)' }}>
              {/* v0.1.71: six data columns don't fit narrow panes, so the
                  table scrolls horizontally under a min width rather than
                  squashing the Product Name / SKU columns to nothing. */}
              <div style={{ overflowX: 'auto' }}>
                <div style={{ minWidth: 760 }}>
                  <VideoListHeader />
                  {pagedVideos.map((v, i) => (
                    <VideoListRow
                      key={v.id} v={v} divider={i < pagedVideos.length - 1}
                      selected={selected.has(v.id)}
                      onToggle={() => toggle(v.id)}
                      onPreview={(vid) => setPreviewVideo(vid)}
                    />
                  ))}
                </div>
              </div>
            </div>
          )}

          {visibleVideos.length > PAGE_SIZE && (
            <div style={{
              display: 'flex', alignItems: 'center', gap: 12,
              padding: '20px 4px 8px',
              fontSize: 12, color: 'var(--ink-4)',
            }}>
              <span className="tnum">
                Showing {startIdx}–{endIdx} of {visibleVideos.length}
              </span>
              <span style={{ flex: 1 }} />
              <Button
                variant="ghost" size="sm"
                icon={<Icon.chevL size={12} />}
                disabled={safePage === 0}
                onClick={() => setPage(p => Math.max(0, p - 1))}>
                Prev
              </Button>
              <span className="tnum" style={{ fontSize: 12, color: 'var(--ink-2)', minWidth: 80, textAlign: 'center' }}>
                Page {safePage + 1} of {totalPages}
              </span>
              <Button
                variant="ghost" size="sm"
                iconRight={<Icon.chevR size={12} />}
                disabled={safePage >= totalPages - 1}
                onClick={() => setPage(p => Math.min(totalPages - 1, p + 1))}>
                Next
              </Button>
            </div>
          )}
          </>
          )}
        </div>

        {/* Selection action bar */}
        {selected.size > 0 && (
          <div style={{
            position: 'absolute', bottom: 20, left: '50%', transform: 'translateX(-50%)',
            background: 'var(--ink-0)', color: 'var(--on-accent)',
            borderRadius: 10, padding: '8px 8px 8px 16px',
            display: 'flex', alignItems: 'center', gap: 12,
            boxShadow: '0 8px 24px rgba(9,9,11,0.18), 0 2px 4px rgba(9,9,11,0.1)',
            zIndex: 5,
          }}>
            <span style={{ fontSize: 12, fontWeight: 500 }} className="tnum">{selected.size} selected</span>
            <span style={{ width: 1, height: 16, background: 'currentColor', opacity: 0.2 }} />
            <button onClick={() => setSelected(new Set())} style={{ fontSize: 12, color: 'var(--on-accent)', opacity: 0.7, padding: '4px 6px' }}>Clear</button>
            {(() => {
              // Only clips that have actually landed can be tested; Drive
              // items still syncing have nothing for a screen to fetch yet.
              const testable = MOCK_VIDEOS.filter((v) => selected.has(v.id) && v.mediaUrl && !v.pendingSync);
              return (
                <button
                  onClick={() => setTestSelectedOpen(true)}
                  disabled={testable.length === 0}
                  title={testable.length === 0 ? 'None of these have finished syncing yet' : 'Play on one screen for a minute or two, then it goes back to its playlist'}
                  style={{
                    display: 'inline-flex', alignItems: 'center', gap: 6,
                    fontSize: 12, color: 'var(--on-accent)', padding: '6px 10px', borderRadius: 6,
                    border: '1px solid currentColor', background: 'transparent',
                    opacity: testable.length === 0 ? 0.35 : 0.85,
                    cursor: testable.length === 0 ? 'default' : 'pointer',
                  }}>
                  <Icon.play size={10} />
                  Test on a screen
                </button>
              );
            })()}
            {/* "Add to schedule" removed in v0.1.6 — scheduling lands in
                v0.1.7. Hidden rather than disabled to keep the action bar
                short. */}
            <button
              onClick={async () => {
                // Direct path when scoped to one screen — no multi-screen picker.
                // The server queues per deviceId, so an offline tablet just
                // picks the push up on its next poll.
                if (targetDeviceId) {
                  try {
                    const chosen = MOCK_VIDEOS.filter((v) => selected.has(v.id) && canGoOnScreen(v));
                    if (chosen.length === 0) { showToast('None of those videos has synced yet', 'err'); return; }
                    await setScreenPlaylist(targetDeviceId, chosen, 'append');
                    const name = targetScreen?.name || 'screen';
                    showToast(
                      targetScreen?.online
                        ? `Added ${chosen.length} to ${name}`
                        : `Queued ${chosen.length} for ${name} — applies on reconnect`,
                      'ok',
                    );
                    setSelected(new Set());
                  } catch (e) {
                    showToast(`Push failed: ${e.message}`, 'err');
                  }
                } else {
                  setPushPickerOpen(true);
                }
              }}
              style={{
                display: 'inline-flex', alignItems: 'center', gap: 6,
                background: 'var(--ink-10)', color: 'var(--ink-0)',
                padding: '6px 12px', borderRadius: 6,
                fontSize: 12, fontWeight: 500, cursor: 'pointer',
              }}>
              <Icon.arrowR size={12} />
              {targetDeviceId
                ? `Add ${selected.size} to ${targetScreen?.name || 'this screen'}`
                : `Push ${selected.size} to screens`}
            </button>
          </div>
        )}

        <UploadPanel open={uploadOpen} onClose={() => setUploadOpen(false)} />
        <PreviewModal video={previewVideo} onClose={() => setPreviewVideo(null)} />
        {pushPickerOpen && (
          <PushPicker
            videos={MOCK_VIDEOS.filter((v) => selected.has(v.id))}
            onClose={(success) => {
              setPushPickerOpen(false);
              if (success) setSelected(new Set());
            }}
          />
        )}
        {testSelectedOpen && (
          <TestOnScreenModal
            videos={MOCK_VIDEOS.filter((v) => selected.has(v.id) && v.mediaUrl && !v.pendingSync)}
            deviceId={targetDeviceId || undefined}
            onClose={() => setTestSelectedOpen(false)}
          />
        )}
      </div>
    </AppShell>
  );
};

Object.assign(window, { ContentLibrary, AddContentModal });
