/* Echogram waterfall + A-scan + time axis. */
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

  /* offscreen 1-px column used for zoomed scrolling */
  const colCanvas = document.createElement("canvas");
  colCanvas.width = 1; colCanvas.height = H;
  const colCtx = colCanvas.getContext("2d");

  /* ── colour palettes ───────────────────────────────── */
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

  let maxDepth = 12;
  let shrinkVotes = 0;
  let colWidth = 1;               // px advanced per ping (zoom)
  let timeMode = "elapsed";       // elapsed | clock
  let currentPalette = "sonar";
  let gain = 1.0;                 // display gain (amplifies faint echoes)
  let blackLevel = 0;             // noise floor subtracted before gain (0–200)
  const times = new Float64Array(W);   // per-column timestamp (s); 0 = empty
  let prefsInit = false;

  buildLUT(currentPalette);

  ctx.fillStyle = "#05070a";
  ctx.fillRect(0, 0, W, H);

  /* ── depth axis (left) ─────────────────────────────── */
  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    for (const m of [1, 2, 5, 10]) if (raw <= m * p) return m * p;
    return 10 * p;
  }
  function drawDepthAxis() {
    axc.clearRect(0, 0, ax.width, ax.height);
    axc.fillStyle = "#0d1116";
    axc.fillRect(0, 0, ax.width, ax.height);
    axc.strokeStyle = "#39424d";
    axc.fillStyle = "#8b98a5";
    axc.font = "10px Consolas, monospace";
    axc.textAlign = "right";
    const step = niceStep(maxDepth / 8);
    for (let d = 0; d <= maxDepth + 1e-6; d += step) {
      const y = d / maxDepth * H;
      if (y > H - 2) break;
      axc.beginPath();
      axc.moveTo(ax.width - 6, y);
      axc.lineTo(ax.width, y);
      axc.stroke();
      axc.fillText(d.toFixed(step < 1 ? 1 : 0), ax.width - 8, Math.max(10, y + 3));
    }
    axc.save();
    axc.translate(11, H / 2);
    axc.rotate(-Math.PI / 2);
    axc.textAlign = "center";
    axc.fillText("depth (m)", 0, 0);
    axc.restore();
  }

  /* ── time axis (bottom) ────────────────────────────── */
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
    const now = Date.now() / 1000;
    const nticks = 6;
    for (let i = 0; i <= nticks; i++) {
      const x = Math.round(i / nticks * (w - 1));
      tcx.beginPath(); tcx.moveTo(x, 0); tcx.lineTo(x, 4); tcx.stroke();
      const t = times[Math.min(w - 1, x)];
      if (!t) continue;
      let label;
      if (timeMode === "clock") {
        const d = new Date(t * 1000);
        label = d.toLocaleTimeString([], { hour12: false });
      } else {
        label = fmtElapsed(Math.max(0, now - t));
      }
      tcx.textAlign = i === 0 ? "left" : (i === nticks ? "right" : "center");
      tcx.fillText(label, x, 15);
    }
  }

  /* ── depth rescale (redraw whole echogram vertically) ─ */
  function setMaxDepth(nd) {
    const scale = maxDepth / nd;
    const tmp = document.createElement("canvas");
    tmp.width = W; tmp.height = H;
    tmp.getContext("2d").drawImage(cv, 0, 0);
    ctx.fillStyle = "#05070a";
    ctx.fillRect(0, 0, W, H);
    ctx.drawImage(tmp, 0, 0, W, H, 0, 0, W, H * scale);
    maxDepth = nd;
    drawDepthAxis();
  }

  function clearEcho() {
    ctx.fillStyle = "#05070a";
    ctx.fillRect(0, 0, W, H);
    times.fill(0);
    drawTimeAxis();
  }

  /* ── amplitude → display index ─────────────────────── */
  function scaleAmplitude(raw) {
    // Subtract noise floor then amplify. Result clamped to 0–255.
    return Math.min(255, Math.max(0, (raw - blackLevel) * gain)) | 0;
  }

  /* ── per-ping render ───────────────────────────────── */
  function onPing(p) {
    const start = p.scan_start / 1000;
    const len = p.scan_length / 1000;
    const end = start + len;
    const dist = p.distance / 1000;
    const cw = colWidth;

    if (end > maxDepth) {
      setMaxDepth(Math.ceil(end * 1.05));
      shrinkVotes = 0;
    } else if (end < maxDepth * 0.55) {
      if (++shrinkVotes > 120) { setMaxDepth(Math.max(2, Math.ceil(end * 1.15))); shrinkVotes = 0; }
    } else shrinkVotes = 0;

    /* scroll left by cw px */
    ctx.drawImage(cv, cw, 0, W - cw, H, 0, 0, W - cw, H);

    /* build the newest column */
    const col = colCtx.createImageData(1, H);
    const data = col.data;
    const prof = p.profile || [];
    const n = prof.length || 1;
    for (let r = 0; r < H; r++) {
      const depth = r / H * maxDepth;
      let v = 0;
      if (depth >= start && depth <= end && len > 0) {
        const raw = prof[Math.min(n - 1, Math.round((depth - start) / len * (n - 1)))] | 0;
        v = scaleAmplitude(raw);
      }
      const o = r * 4;
      data[o] = R[v]; data[o + 1] = G[v]; data[o + 2] = B[v]; data[o + 3] = 255;
    }
    const dr = Math.round(dist / maxDepth * H);
    const good = p.confidence >= (App.config?.min_confidence ?? 50);
    for (let k = -1; k <= 1; k++) {
      const r = dr + k;
      if (r < 0 || r >= H) continue;
      const o = r * 4;
      data[o] = good ? 63 : 248; data[o + 1] = good ? 235 : 81; data[o + 2] = good ? 80 : 73;
    }
    colCtx.putImageData(col, 0, 0);
    ctx.drawImage(colCanvas, 0, 0, 1, H, W - cw, 0, cw, H);

    /* shift column timestamps */
    const now = Date.now() / 1000;
    times.copyWithin(0, cw);
    times.fill(now, W - cw);

    drawAscan(p, start, len, end, dist);
  }

  function drawAscan(p, start, len, end, dist) {
    const w = asc.width, h = asc.height;
    ascx.fillStyle = "#05070a";
    ascx.fillRect(0, 0, w, h);
    const prof = p.profile || [];
    if (prof.length && len > 0) {
      ascx.strokeStyle = "#41b0ff";
      ascx.beginPath();
      for (let i = 0; i < prof.length; i++) {
        const depth = start + i / (prof.length - 1) * len;
        const y = depth / maxDepth * h;
        const x = 4 + (scaleAmplitude(prof[i]) / 255) * (w - 10);
        if (i === 0) ascx.moveTo(x, y); else ascx.lineTo(x, y);
      }
      ascx.stroke();
    }
    const y = dist / maxDepth * h;
    ascx.strokeStyle = p.confidence >= (App.config?.min_confidence ?? 50) ? "#3fb950" : "#f85149";
    ascx.setLineDash([4, 3]);
    ascx.beginPath(); ascx.moveTo(0, y); ascx.lineTo(w, y); ascx.stroke();
    ascx.setLineDash([]);
    ascx.fillStyle = "#dfe6ee";
    ascx.font = "11px Consolas, monospace";
    ascx.fillText(`${dist.toFixed(2)} m`, 6, Math.max(12, y - 5));
    ascx.fillStyle = "#8b98a5";
    ascx.fillText(`${p.confidence}%`, 6, Math.min(h - 4, y + 14));
  }

  /* ── echo drawer controls ──────────────────────────── */
  function updateGainDisplay() {
    $("cur-echo-gain").textContent = gain.toFixed(2) + "×";
  }
  function updateBlackDisplay() {
    $("cur-echo-black").textContent = blackLevel;
  }

  $("in-echo-palette").onchange = async (e) => {
    currentPalette = e.target.value;
    buildLUT(currentPalette);
    await App.api("/api/config", "POST", { echo_palette: currentPalette });
  };

  $("in-echo-gain").oninput = (e) => {
    gain = parseFloat(e.target.value);
    updateGainDisplay();
  };
  $("in-echo-gain").onchange = async (e) => {
    gain = parseFloat(e.target.value);
    updateGainDisplay();
    await App.api("/api/config", "POST", { echo_gain: gain });
  };

  $("in-echo-black").oninput = (e) => {
    blackLevel = parseInt(e.target.value, 10);
    updateBlackDisplay();
  };
  $("in-echo-black").onchange = async (e) => {
    blackLevel = parseInt(e.target.value, 10);
    updateBlackDisplay();
    await App.api("/api/config", "POST", { echo_black_level: blackLevel });
  };

  $("btn-echo-reset").onclick = async () => {
    gain = 1.0; blackLevel = 0; currentPalette = "sonar";
    buildLUT(currentPalette);
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value = gain;
    $("in-echo-black").value = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
    await App.api("/api/config", "POST", {
      echo_palette: currentPalette, echo_gain: gain, echo_black_level: blackLevel,
    });
  };

  /* exposed so settings.js can refresh the drawer inputs on open */
  App.loadEchoDrawer = () => {
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value = gain;
    $("in-echo-black").value = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
  };

  /* ── zoom / time-mode controls ─────────────────────── */
  $("wf-zoom").onchange = async (e) => {    colWidth = parseInt(e.target.value, 10) || 1;
    await App.api("/api/config", "POST", { echo_px_per_ping: colWidth });
  };
  $("wf-timemode").onchange = async (e) => {
    timeMode = e.target.value;
    drawTimeAxis();
    await App.api("/api/config", "POST", { echo_time_mode: timeMode });
  };
  $("btn-wf-clear").onclick = () => { clearEcho(); App.log("Echogram cleared."); };

  App.on("_status_applied", (st) => {
    const c = st.config;
    if (!c || prefsInit) return;
    prefsInit = true;
    colWidth       = c.echo_px_per_ping  || 1;
    timeMode       = c.echo_time_mode    || "elapsed";
    currentPalette = c.echo_palette      || "sonar";
    gain           = c.echo_gain         ?? 1.0;
    blackLevel     = c.echo_black_level  ?? 0;
    buildLUT(currentPalette);
    $("wf-zoom").value         = String(colWidth);
    $("wf-timemode").value     = timeMode;
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value    = gain;
    $("in-echo-black").value   = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
  });

  drawDepthAxis();
  drawTimeAxis();
  setInterval(drawTimeAxis, 500);
  App.on("ping", onPing);
})();
