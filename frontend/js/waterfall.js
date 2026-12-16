/* Echogram waterfall + A-scan + time axis.

   Live pings are kept in a history buffer, so the echogram can be redrawn
   at any vertical scale:
     Column  the whole water column, fitted to the deepest scan end in view
             (no depth limit);
     Bottom  a window around the detected bottom whose height is a % of
             the depth (Range slider: smaller = more resolution). The view
             re-centres only when the bottom leaves its middle band.
   While the view does not change, each new ping just scrolls the canvas. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const cv = $("wf");
  const ctx = cv.getContext("2d", { willReadFrequently: false });
  const ax = $("wf-axis");
  const axc = ax.getContext("2d");
  const asc = $("ascan");
  const ascx = asc.getContext("2d");
  const tcv = $("wf-time");
  const tcx = tcv.getContext("2d");
  const W = cv.width, H = cv.height;
  const BG = "#05070a";

  /* Bottom ranges of a ping (live message or playback row). The depth
     source follows the control mode: sensor distance in Default mode, our
     own leading-edge detection in dynamic mode. */
  function bottoms(p) {
    const ownMm = p.bottom_mm ?? p.bottom ?? null;
    const mode = p.ctrl_mode ?? (p.depth_source === "own" ? "dynamic" : "default");
    const useOwn = mode === "dynamic";
    const sensor = p.distance / 1000;
    const own = ownMm != null ? ownMm / 1000 : null;
    return { sensor, own, useOwn,
             primary: useOwn ? own : sensor, secondary: useOwn ? sensor : own,
             conf: useOwn ? (p.bottom_conf ?? 0) : p.confidence };
  }
  const OWN_RGB = [64, 224, 255], SENSOR_RGB = [230, 90, 230];

  /* offscreen 1-px column, stretched to the column width when drawn */
  const colCanvas = document.createElement("canvas");
  colCanvas.width = 1; colCanvas.height = H;
  const colCtx = colCanvas.getContext("2d");

  /* ── colour palettes ─────────────────────────────────── */
  const PALETTES = {
    sonar: [
      [0.00, [2, 4, 14]], [0.15, [8, 48, 107]], [0.35, [24, 100, 160]],
      [0.55, [16, 140, 90]], [0.75, [252, 216, 82]], [1.00, [255, 255, 255]],
    ],
    thermal: [
      [0.00, [2, 2, 10]], [0.20, [60, 15, 110]], [0.40, [180, 30, 30]],
      [0.60, [220, 110, 20]], [0.80, [250, 200, 40]], [1.00, [255, 255, 255]],
    ],
    viridis: [
      [0.00, [68, 1, 84]], [0.25, [59, 82, 139]], [0.50, [33, 145, 140]],
      [0.75, [94, 201, 98]], [1.00, [253, 231, 37]],
    ],
    grayscale: [
      [0.00, [5, 7, 10]], [1.00, [255, 255, 255]],
    ],
  };
  const R = new Uint8Array(256), G = new Uint8Array(256), B = new Uint8Array(256);
  function buildLUT(paletteName) {
    const stops = PALETTES[paletteName] || PALETTES.sonar;
    for (let i = 0; i < 256; i++) {
      const t = i / 255;
      let j = 0;
      while (j < stops.length - 2 && t > stops[j + 1][0]) j++;
      const [t0, c0] = stops[j], [t1, c1] = stops[j + 1];
      const f = Math.min(1, Math.max(0, (t - t0) / (t1 - t0)));
      R[i] = c0[0] + (c1[0] - c0[0]) * f;
      G[i] = c0[1] + (c1[1] - c0[1]) * f;
      B[i] = c0[2] + (c1[2] - c0[2]) * f;
    }
  }

  /* ── state ───────────────────────────────────────────── */
  let resX = 2;                   // px per ping (horizontal resolution)
  let resY = 10;                  // px per metre (set by the view)
  let panDepth = 0;               // depth at the top of the view (m)
  let viewMode = "column";        // column | bottom
  let zoomPct = 25;               // bottom view height, % of the depth
  let timeMode = "elapsed";       // elapsed | clock
  let currentPalette = "sonar";
  let gain = 1.0;                 // display gain (amplifies faint echoes)
  let blackLevel = 0;             // noise floor subtracted before gain (0-200)
  let prefsInit = false;

  const HIST_MAX = 4000;          // live pings kept (>= canvas width at 1 px/ping)
  const hist = [];                // {p, rx}: live pings, rx = browser receive time (s)
  const times = new Float64Array(W);   // per-pixel-column timestamp (s); 0 = empty

  let playback = null;            // { name, pings:[…] } while replaying a datagram
  let playXpan = 1;               // 0..1 horizontal scroll fraction

  buildLUT(currentPalette);
  ctx.fillStyle = BG;
  ctx.fillRect(0, 0, W, H);

  const leverZ = () => App.config?.waterline_sonar_z_m || 0;
  const depthToY = (d) => (d - panDepth) * resY;      // metres -> canvas y (px)
  const viewSpan = () => H / resY;                    // metres visible top -> bottom
  const liveCw = () => Math.max(1, Math.round(resX)); // live: whole pixels per ping

  /* ── view planning ───────────────────────────────────── */
  const scanEnd = (p) => (p.scan_start + p.scan_length) / 1000 + leverZ();
  function bottomDepth(p) {
    const b = bottoms(p);
    const r = b.primary ?? b.sensor;
    return r != null && r > 0 ? r + leverZ() : null;
  }
  /* robust current bottom: median of the last valid detections */
  function refBottom(list, end) {
    const v = [];
    for (let i = end; i >= 0 && v.length < 7 && end - i < 40; i--) {
      const d = bottomDepth(list[i]);
      if (d != null) v.push(d);
    }
    if (!v.length) return null;
    v.sort((a, b) => a - b);
    return v[v.length >> 1];
  }
  function columnView(pings) {
    let m = 0;
    for (const p of pings) m = Math.max(m, scanEnd(p));
    if (m < 1) m = 10;
    return { top: 0, res: H / (m * 1.03), depth: null };
  }
  function bottomView(depth) {
    const span = Math.max(0.5, depth * zoomPct / 100);
    return { top: Math.max(0, depth - 0.6 * span), res: H / span, depth };
  }
  function changed(v) {
    if (!v) return false;
    const span = viewSpan(), vspan = H / v.res;
    if (Math.abs(vspan - span) / span > (viewMode === "column" ? 0.04 : 0.15)) return true;
    if (viewMode === "column") return panDepth !== 0;
    return v.depth < panDepth + 0.25 * span || v.depth > panDepth + 0.8 * span;
  }
  const applyView = (v) => { if (v) { panDepth = v.top; resY = v.res; } };

  function liveTargetView() {
    if (!hist.length) return null;
    if (viewMode === "column") {
      const n = Math.ceil(W / liveCw());
      return columnView(hist.slice(-n).map((h) => h.p));
    }
    const d = refBottom(hist.map((h) => h.p), hist.length - 1);
    return d == null ? null : bottomView(d);
  }

  /* ── depth axis (left) ───────────────────────────────── */
  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    for (const m of [1, 2, 5, 10]) if (raw <= m * p) return m * p;
    return 10 * p;
  }
  function drawDepthAxis() {
    axc.clearRect(0, 0, ax.width, ax.height);
    axc.fillStyle = "#0d1116";
    axc.fillRect(0, 0, ax.width, ax.height);
    const lz = leverZ();
    if (lz > 0.001) {                     /* grey blind zone (surface -> transducer) */
      const y0 = Math.max(0, Math.round(depthToY(0)));
      const y1 = Math.min(ax.height, Math.round(depthToY(lz)));
      if (y1 > y0) {
        axc.fillStyle = "rgba(90,100,115,0.35)";
        axc.fillRect(0, y0, ax.width, y1 - y0);
      }
    }
    axc.strokeStyle = "#39424d";
    axc.fillStyle = "#8b98a5";
    axc.font = "10px Consolas, monospace";
    axc.textAlign = "right";
    const top = panDepth, bottom = panDepth + viewSpan();
    const step = niceStep(Math.max(0.01, (bottom - top) / 8));
    const nd = step < 0.1 ? 2 : (step < 1 ? 1 : 0);
    const first = Math.ceil(top / step) * step;
    for (let d = first; d <= bottom + 1e-6; d += step) {
      const y = depthToY(d);
      if (y < 8 || y > H - 2) continue;
      axc.beginPath(); axc.moveTo(ax.width - 6, y); axc.lineTo(ax.width, y); axc.stroke();
      axc.fillText(d.toFixed(nd), ax.width - 8, Math.max(10, y + 3));
    }
    axc.save();
    axc.translate(11, H / 2);
    axc.rotate(-Math.PI / 2);
    axc.textAlign = "center";
    axc.fillText("depth (m)", 0, 0);
    axc.restore();
  }

  /* ── time axis (bottom) ──────────────────────────────── */
  function fmtElapsed(s) {
    s = Math.round(s);
    if (s < 60) return `-${s}s`;
    const m = Math.floor(s / 60), r = s % 60;
    return `-${m}:${String(r).padStart(2, "0")}`;
  }
  function drawTimeAxis() {
    const w = tcv.width, h = tcv.height;
    tcx.clearRect(0, 0, w, h);
    tcx.fillStyle = "#0d1116";
    tcx.fillRect(0, 0, w, h);
    tcx.fillStyle = "#8b98a5";
    tcx.strokeStyle = "#39424d";
    tcx.font = "10px Consolas, monospace";
    const nticks = 6;
    const now = Date.now() / 1000;
    for (let i = 0; i <= nticks; i++) {
      const x = Math.round(i / nticks * (w - 1));
      tcx.beginPath(); tcx.moveTo(x, 0); tcx.lineTo(x, 4); tcx.stroke();
      let t, label;
      if (playback) {
        const pings = playback.pings;
        const idx = Math.min(pings.length - 1, Math.max(0, Math.round(playbackFirst() + x / resX)));
        t = pings[idx] && pings[idx].t;
        if (!t) continue;
        label = new Date(t * 1000).toLocaleTimeString([], { hour12: false });
      } else {
        t = times[Math.min(w - 1, x)];
        if (!t) continue;
        label = timeMode === "clock" ? new Date(t * 1000).toLocaleTimeString([], { hour12: false })
                                     : fmtElapsed(Math.max(0, now - t));
      }
      tcx.textAlign = i === 0 ? "left" : (i === nticks ? "right" : "center");
      tcx.fillText(label, x, 15);
    }
  }

  /* ── one ping -> one 1-px column (current view) ──────── */
  const scaleAmplitude = (raw) => Math.min(255, Math.max(0, (raw - blackLevel) * gain)) | 0;

  function buildColumnImageData(p) {
    const lz = leverZ();
    const start = p.scan_start / 1000 + lz;        // depth from surface
    const len = p.scan_length / 1000;
    const end = start + len;
    const bt = bottoms(p);
    const prof = p.profile || [];
    const n = prof.length || 1;
    const col = colCtx.createImageData(1, H);
    const data = col.data;
    for (let r = 0; r < H; r++) {
      const depth = panDepth + r / resY;
      const o = r * 4;
      if (lz > 0.001 && depth < lz) {             /* blind zone above the transducer */
        data[o] = 38; data[o + 1] = 44; data[o + 2] = 54; data[o + 3] = 255;
        continue;
      }
      let v = 0;
      if (depth >= start && depth <= end && len > 0) {
        v = scaleAmplitude(prof[Math.min(n - 1, Math.round((depth - start) / len * (n - 1)))] | 0);
      }
      data[o] = R[v]; data[o + 1] = G[v]; data[o + 2] = B[v]; data[o + 3] = 255;
    }
    if (bt.secondary != null) {                   /* reference range (1 px) */
      const r = Math.round(depthToY(bt.secondary + lz));
      const c = bt.useOwn ? SENSOR_RGB : OWN_RGB;
      if (r >= 0 && r < H) { const o = r * 4; data[o] = c[0]; data[o + 1] = c[1]; data[o + 2] = c[2]; }
    }
    if (bt.primary != null) {                     /* depth source (3 px), green/red by confidence */
      const dr = Math.round(depthToY(bt.primary + lz));
      const good = bt.conf >= (App.config?.min_confidence ?? 50);
      for (let k = -1; k <= 1; k++) {
        const r = dr + k;
        if (r < 0 || r >= H) continue;
        const o = r * 4;
        data[o] = good ? 63 : 248; data[o + 1] = good ? 235 : 81; data[o + 2] = good ? 80 : 73;
      }
    }
    return col;
  }
  function drawColumn(p, x, w) {
    colCtx.putImageData(buildColumnImageData(p), 0, 0);
    ctx.drawImage(colCanvas, 0, 0, 1, H, x, 0, w, H);
  }

  /* ── A-scan (right) ──────────────────────────────────── */
  function drawAscan(p) {
    const w = asc.width, h = asc.height;
    ascx.fillStyle = BG;
    ascx.fillRect(0, 0, w, h);
    if (!p) return;
    const lz = leverZ();
    const start = p.scan_start / 1000 + lz;
    const len = p.scan_length / 1000;
    const bt = bottoms(p);
    const prof = p.profile || [];
    if (prof.length && len > 0) {
      ascx.strokeStyle = "#41b0ff";
      ascx.beginPath();
      for (let i = 0; i < prof.length; i++) {
        const y = depthToY(start + i / (prof.length - 1) * len);
        const x = 4 + (scaleAmplitude(prof[i]) / 255) * (w - 10);
        if (i === 0) ascx.moveTo(x, y); else ascx.lineTo(x, y);
      }
      ascx.stroke();
    }
    if (bt.secondary != null) {
      const y2 = depthToY(bt.secondary + lz);
      const c = bt.useOwn ? SENSOR_RGB : OWN_RGB;
      ascx.strokeStyle = `rgb(${c[0]},${c[1]},${c[2]})`;
      ascx.setLineDash([1, 3]);
      ascx.beginPath(); ascx.moveTo(0, y2); ascx.lineTo(w, y2); ascx.stroke();
      ascx.setLineDash([]);
    }
    if (bt.primary == null) return;
    const dist = bt.primary + lz;
    const y = depthToY(dist);
    ascx.strokeStyle = bt.conf >= (App.config?.min_confidence ?? 50) ? "#3fb950" : "#f85149";
    ascx.setLineDash([4, 3]);
    ascx.beginPath(); ascx.moveTo(0, y); ascx.lineTo(w, y); ascx.stroke();
    ascx.setLineDash([]);
    ascx.fillStyle = "#dfe6ee";
    ascx.font = "11px Consolas, monospace";
    ascx.fillText(`${dist.toFixed(2)} m`, 6, Math.max(12, y - 5));
    ascx.fillStyle = "#8b98a5";
    ascx.fillText(`${bt.conf}%${bt.useOwn ? " own" : ""}`, 6, Math.min(h - 4, y + 14));
  }

  /* ── live rendering ──────────────────────────────────── */
  function renderLive() {               /* full redraw from the history */
    ctx.fillStyle = BG;
    ctx.fillRect(0, 0, W, H);
    times.fill(0);
    const cw = liveCw();
    let x = W - cw;
    for (let i = hist.length - 1; i >= 0 && x > -cw; i--, x -= cw) {
      drawColumn(hist[i].p, x, cw);
      for (let k = Math.max(0, x); k < Math.min(W, x + cw); k++) times[k] = hist[i].rx;
    }
    drawDepthAxis();
    drawTimeAxis();
    drawAscan(hist.length ? hist[hist.length - 1].p : null);
    updateZoomLabel();
  }

  function onPing(p) {
    if (Array.isArray(p.profile)) p.profile = Uint8Array.from(p.profile);   // compact history
    hist.push({ p, rx: Date.now() / 1000 });
    if (hist.length > HIST_MAX) hist.splice(0, hist.length - HIST_MAX);
    if (playback) return;                              /* replay keeps the screen */
    const v = liveTargetView();
    if (changed(v)) { applyView(v); renderLive(); return; }
    const cw = liveCw();                               /* same view: scroll + new column */
    ctx.drawImage(cv, cw, 0, W - cw, H, 0, 0, W - cw, H);
    drawColumn(p, W - cw, cw);
    times.copyWithin(0, cw);
    times.fill(Date.now() / 1000, W - cw);
    drawAscan(p);
  }

  function clearEcho() {
    hist.length = 0;
    ctx.fillStyle = BG;
    ctx.fillRect(0, 0, W, H);
    times.fill(0);
    drawTimeAxis();
    drawAscan(null);
  }

  /* ── playback rendering ──────────────────────────────── */
  function playbackFirst() {
    const n = playback.pings.length;
    return playXpan * Math.max(0, n - W / resX);
  }
  function renderPlayback() {
    if (!playback) return;
    const pings = playback.pings, n = pings.length;
    const first = playbackFirst();
    const centerIdx = Math.min(n - 1, Math.max(0, Math.round(first + (W / 2) / resX)));
    if (viewMode === "column") {
      const a = Math.max(0, Math.floor(first)), b = Math.min(n, Math.ceil(first + W / resX) + 1);
      applyView(columnView(pings.slice(a, b)));
    } else {
      const d = refBottom(pings, centerIdx);
      if (d != null) applyView(bottomView(d));
    }
    ctx.fillStyle = BG;
    ctx.fillRect(0, 0, W, H);
    let pi = Math.floor(first);
    let x = -(first - pi) * resX;
    while (x < W && pi < n) {
      drawColumn(pings[pi], Math.round(x), Math.ceil(resX) + 1);
      x += resX; pi++;
    }
    const cx = Math.round(W / 2) + 0.5;                /* cursor: ties the column to the map */
    ctx.strokeStyle = "rgba(255,204,0,0.85)";
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, H); ctx.stroke();
    const cp = pings[centerIdx];
    if (cp) {
      const bt = bottoms(cp);
      const corrDist = (bt.primary ?? bt.sensor) + leverZ();
      if (cp.lat != null && cp.lon != null)
        App.emit("echo_cursor", { lat: cp.lat, lon: cp.lon, depth: corrDist });
      drawAscan(cp);
      $("depth-readout").textContent = `${corrDist.toFixed(2)} m`;
      $("wf-pb-info").textContent = `ping ${centerIdx + 1}/${n}`
        + (cp.t ? " · " + new Date(cp.t * 1000).toLocaleTimeString([], { hour12: false }) : "");
    }
    drawDepthAxis();
    drawTimeAxis();
    updateZoomLabel();
  }

  function enterPlayback(res) {
    playback = { name: res.name, pings: res.pings || [] };
    App.echoPlayback = true;          /* panel stops writing the live depth in the header */
    playXpan = 1;                                      /* start at the most recent ping */
    $("wf-pb-name").textContent = "▶ " + res.name;
    $("wf-playbar").classList.remove("hidden");
    $("wf-xpan").value = "1000";
    renderPlayback();
    App.log(`Echogram playback: ${playback.pings.length} pings from ${res.name}.`);
  }
  function exitPlayback() {
    if (!playback) return;
    playback = null;
    App.echoPlayback = false;
    $("wf-playbar").classList.add("hidden");
    App.emit("echo_cursor", null);
    applyView(liveTargetView());
    renderLive();
  }

  const rerender = () => (playback ? renderPlayback() : (applyView(liveTargetView()), renderLive()));

  /* ── view mode + range slider ────────────────────────── */
  function updateZoomLabel() {
    const span = viewSpan();
    $("wf-zoom-val").textContent = viewMode === "bottom"
      ? `${zoomPct}% · ${span < 10 ? span.toFixed(1) : span.toFixed(0)} m`
      : `0–${(panDepth + span).toFixed(0)} m`;
  }
  function setViewMode(mode, persist = true) {
    viewMode = mode === "bottom" ? "bottom" : "column";
    $("btn-view-column").classList.toggle("active", viewMode === "column");
    $("btn-view-bottom").classList.toggle("active", viewMode === "bottom");
    $("wf-zoom").disabled = viewMode !== "bottom";
    $("wf-zoom-lbl").classList.toggle("off", viewMode !== "bottom");
    rerender();
    if (persist) App.api("/api/config", "POST", { echo_view: viewMode });
  }
  $("btn-view-column").onclick = () => setViewMode("column");
  $("btn-view-bottom").onclick = () => setViewMode("bottom");
  $("wf-zoom").oninput = (e) => { zoomPct = parseInt(e.target.value, 10) || 25; rerender(); };
  $("wf-zoom").onchange = () => App.api("/api/config", "POST", { echo_bottom_pct: zoomPct });

  /* ── time resolution ─────────────────────────────────── */
  function updateResDisplays() { $("wf-resx").value = String(resX); }
  function autoFitTime() {
    resX = playback ? Math.min(8, Math.max(0.25, W / Math.max(1, playback.pings.length)))
                    : 0.25;                            /* live: longest history (1 px/ping) */
    updateResDisplays();
    rerender();
    App.api("/api/config", "POST", { echo_res_x: resX });
  }
  $("wf-resx").oninput = (e) => { resX = parseFloat(e.target.value) || 0.25; rerender(); };
  $("wf-resx").onchange = () => App.api("/api/config", "POST", { echo_res_x: resX });
  $("btn-fit-time").onclick = autoFitTime;

  /* ── echo drawer controls ────────────────────────────── */
  const updateGainDisplay = () => { $("cur-echo-gain").textContent = gain.toFixed(2) + "×"; };
  const updateBlackDisplay = () => { $("cur-echo-black").textContent = blackLevel; };
  $("in-echo-palette").onchange = async (e) => {
    currentPalette = e.target.value;
    buildLUT(currentPalette);
    rerender();
    await App.api("/api/config", "POST", { echo_palette: currentPalette });
  };
  $("in-echo-gain").oninput = (e) => { gain = parseFloat(e.target.value); updateGainDisplay(); };
  $("in-echo-gain").onchange = async (e) => {
    gain = parseFloat(e.target.value); updateGainDisplay(); rerender();
    await App.api("/api/config", "POST", { echo_gain: gain });
  };
  $("in-echo-black").oninput = (e) => { blackLevel = parseInt(e.target.value, 10); updateBlackDisplay(); };
  $("in-echo-black").onchange = async (e) => {
    blackLevel = parseInt(e.target.value, 10); updateBlackDisplay(); rerender();
    await App.api("/api/config", "POST", { echo_black_level: blackLevel });
  };
  $("btn-echo-reset").onclick = async () => {
    gain = 1.0; blackLevel = 0; currentPalette = "sonar";
    buildLUT(currentPalette);
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value = gain;
    $("in-echo-black").value = blackLevel;
    updateGainDisplay(); updateBlackDisplay(); rerender();
    await App.api("/api/config", "POST", {
      echo_palette: currentPalette, echo_gain: gain, echo_black_level: blackLevel,
    });
  };
  App.loadEchoDrawer = () => {
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value = gain;
    $("in-echo-black").value = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
  };

  /* ── playback navigation ─────────────────────────────── */
  $("wf-xpan").oninput = (e) => {
    if (!playback) return;
    playXpan = (parseInt(e.target.value, 10) || 0) / 1000;
    renderPlayback();
  };
  $("btn-pb-exit").onclick = exitPlayback;

  /* wheel: Shift = scroll time (playback) · plain = range around the bottom */
  cv.addEventListener("wheel", (e) => {
    const delta = Math.sign(e.deltaY);
    if (playback && (e.shiftKey || viewMode !== "bottom")) {
      e.preventDefault();
      const nv = Math.min(1000, Math.max(0, parseInt($("wf-xpan").value, 10) + delta * 15));
      $("wf-xpan").value = String(nv);
      playXpan = nv / 1000;
      renderPlayback();
    } else if (viewMode === "bottom" && !e.shiftKey) {
      e.preventDefault();
      zoomPct = Math.min(100, Math.max(3, zoomPct + delta * (zoomPct < 15 ? 1 : 3)));
      $("wf-zoom").value = String(zoomPct);
      rerender();
    }
  }, { passive: false });

  /* drag (playback): scroll time under the fixed cursor */
  let dragState = null;
  cv.addEventListener("mousedown", (e) => {
    if (!playback) return;
    e.preventDefault();
    dragState = { startX: e.clientX, startPlayXpan: playXpan };
    cv.style.cursor = "ew-resize";
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragState || !playback) return;
    const maxScroll = Math.max(1, playback.pings.length - W / resX);
    playXpan = Math.min(1, Math.max(0, dragState.startPlayXpan - (e.clientX - dragState.startX) / (resX * maxScroll)));
    $("wf-xpan").value = String(Math.round(playXpan * 1000));
    renderPlayback();
  });
  window.addEventListener("mouseup", () => {
    if (dragState) { dragState = null; cv.style.cursor = "default"; }
  });

  $("wf-timemode").onchange = async (e) => {
    timeMode = e.target.value;
    drawTimeAxis();
    await App.api("/api/config", "POST", { echo_time_mode: timeMode });
  };
  $("btn-wf-clear").onclick = () => {
    if (playback) { exitPlayback(); return; }
    clearEcho(); App.log("Echogram cleared.");
  };

  /* ── datagram echogram playback (from the map data panel) ── */
  App.on("datagram_echogram", async (info) => {
    if (!info) { exitPlayback(); return; }
    if (App.status?.recording?.active) {
      App.log("Stop recording before opening echogram playback.", true); return;
    }
    const res = await App.api("/api/datagrams/echogram", "POST", { name: info.name, path: info.path });
    if (!res || !res.ok) { App.log(`Echogram load failed: ${res?.error || "unknown"}`, true); return; }
    if (!res.pings || !res.pings.length) { App.log("Datagram has no profile_data to display.", true); return; }
    enterPlayback(res);
  });

  App.on("_status_applied", (st) => {
    const c = st.config;
    if (!c || prefsInit) return;
    prefsInit = true;
    resX           = c.echo_res_x        || c.echo_px_per_ping || 2;
    timeMode       = c.echo_time_mode    || "elapsed";
    currentPalette = c.echo_palette      || "sonar";
    gain           = c.echo_gain         ?? 1.0;
    blackLevel     = c.echo_black_level  ?? 0;
    zoomPct        = c.echo_bottom_pct   || 25;
    buildLUT(currentPalette);
    updateResDisplays();
    $("wf-zoom").value         = String(zoomPct);
    $("wf-timemode").value     = timeMode;
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value    = gain;
    $("in-echo-black").value   = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
    setViewMode(c.echo_view || "column", false);
  });

  drawDepthAxis();
  drawTimeAxis();
  setInterval(drawTimeAxis, 500);
  App.on("ping", onPing);
})();
