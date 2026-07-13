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

  /* â”€â”€ colour palettes â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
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

  let resX = 2;                   // px per ping (horizontal resolution)
  let resY = 35;                  // px per metre of depth (vertical resolution)
  let panDepth = 0;               // metres of depth at the top of the view (playback pan)
  let timeMode = "elapsed";       // elapsed | clock
  let currentPalette = "sonar";
  let gain = 1.0;                 // display gain (amplifies faint echoes)
  let blackLevel = 0;             // noise floor subtracted before gain (0â€“200)
  const times    = new Float64Array(W);   // per-column timestamp (s); 0 = empty
  const scanEnds  = new Float32Array(W);   // per-column scan-end depth (m); for depth autofit
  let prefsInit = false;

  /* playback state: null when live, otherwise the loaded datagram profiles */
  let playback = null;            // { name, pings:[â€¦], totalDepth }
  let playXpan = 0;               // 0..1 horizontal scroll fraction
  let lastLivePing = null;        // last ping received in live mode (for depth autofit)
  let autoFitDepthLive = false;   // when true, depth auto-fits on every ping

  buildLUT(currentPalette);

  ctx.fillStyle = "#05070a";
  ctx.fillRect(0, 0, W, H);

  /* â”€â”€ depth <-> pixel mapping â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  const depthToY = (d) => (d - panDepth) * resY;         // metres -> canvas y (px)
  const viewDepthSpan = () => H / resY;                  // metres visible top->bottom
  const viewBottom = () => panDepth + viewDepthSpan();

  /* â”€â”€ depth axis (left) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    for (const m of [1, 2, 5, 10]) if (raw <= m * p) return m * p;
    return 10 * p;
  }
  function drawDepthAxis() {
    axc.clearRect(0, 0, ax.width, ax.height);
    axc.fillStyle = "#0d1116";
    axc.fillRect(0, 0, ax.width, ax.height);

    /* grey blind-zone band (surface â†’ lever-arm Z) */
    const leverZ = App.config?.waterline_sonar_z_m || 0;
    if (leverZ > 0.001) {
      const y0 = Math.max(0, Math.round(depthToY(0)));
      const y1 = Math.min(ax.height, Math.round(depthToY(leverZ)));
      if (y1 > y0) {
        axc.fillStyle = "rgba(90,100,115,0.35)";
        axc.fillRect(0, y0, ax.width, y1 - y0);
      }
    }

    axc.strokeStyle = "#39424d";
    axc.fillStyle = "#8b98a5";
    axc.font = "10px Consolas, monospace";
    axc.textAlign = "right";
    const top = panDepth, bottom = viewBottom();
    const step = niceStep(Math.max(0.1, (bottom - top) / 8));
    const first = Math.ceil(top / step) * step;
    for (let d = first; d <= bottom + 1e-6; d += step) {
      const y = depthToY(d);
      if (y < 8 || y > H - 2) continue;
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

  /* â”€â”€ time axis (bottom) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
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

    if (playback) {
      const pings = playback.pings, n = pings.length;
      const cw = resX;
      const first = playbackFirstPing();
      for (let i = 0; i <= nticks; i++) {
        const x = Math.round(i / nticks * (w - 1));
        tcx.beginPath(); tcx.moveTo(x, 0); tcx.lineTo(x, 4); tcx.stroke();
        const idx = Math.min(n - 1, Math.max(0, Math.round(first + x / cw)));
        const t = pings[idx] && pings[idx].t;
        if (!t) continue;
        const label = new Date(t * 1000).toLocaleTimeString([], { hour12: false });
        tcx.textAlign = i === 0 ? "left" : (i === nticks ? "right" : "center");
        tcx.fillText(label, x, 15);
      }
      return;
    }

    const now = Date.now() / 1000;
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

  /* â”€â”€ live vertical rescale (keeps existing history when resY changes) â”€ */
  function setResYLive(newResY) {
    if (newResY === resY) return;
    const scale = newResY / resY;   // top is anchored at surface (panDepth = 0 live)
    const tmp = document.createElement("canvas");
    tmp.width = W; tmp.height = H;
    tmp.getContext("2d").drawImage(cv, 0, 0);
    ctx.fillStyle = "#05070a";
    ctx.fillRect(0, 0, W, H);
    ctx.drawImage(tmp, 0, 0, W, H, 0, 0, W, H * scale);
    resY = newResY;
    drawDepthAxis();
  }

  function clearEcho() {
    ctx.fillStyle = "#05070a";
    ctx.fillRect(0, 0, W, H);
    times.fill(0);
    scanEnds.fill(0);
    drawTimeAxis();
  }

  /* â”€â”€ amplitude â†’ display index â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function scaleAmplitude(raw) {
    // Subtract noise floor then amplify. Result clamped to 0â€“255.
    return Math.min(255, Math.max(0, (raw - blackLevel) * gain)) | 0;
  }

  /* â”€â”€ build a 1-px column for a ping (uses current resY / panDepth) â”€â”€â”€ */
  function buildColumnImageData(p) {
    const leverZ = App.config?.waterline_sonar_z_m || 0;
    const start = p.scan_start / 1000 + leverZ;   // shifted to depth-from-surface
    const len = p.scan_length / 1000;
    const end = start + len;
    const dist = p.distance / 1000 + leverZ;       // sounding depth from surface
    const prof = p.profile || [];
    const n = prof.length || 1;
    const col = colCtx.createImageData(1, H);
    const data = col.data;
    for (let r = 0; r < H; r++) {
      const depth = panDepth + r / resY;
      const o = r * 4;
      if (leverZ > 0.001 && depth < leverZ) {
        /* grey blind zone: transducer is here, no acoustic data */
        data[o] = 38; data[o + 1] = 44; data[o + 2] = 54; data[o + 3] = 255;
        continue;
      }
      let v = 0;
      if (depth >= start && depth <= end && len > 0) {
        const raw = prof[Math.min(n - 1, Math.round((depth - start) / len * (n - 1)))] | 0;
        v = scaleAmplitude(raw);
      }
      data[o] = R[v]; data[o + 1] = G[v]; data[o + 2] = B[v]; data[o + 3] = 255;
    }
    const dr = Math.round(depthToY(dist));
    const good = p.confidence >= (App.config?.min_confidence ?? 50);
    for (let k = -1; k <= 1; k++) {
      const r = dr + k;
      if (r < 0 || r >= H) continue;
      const o = r * 4;
      data[o] = good ? 63 : 248; data[o + 1] = good ? 235 : 81; data[o + 2] = good ? 80 : 73;
    }
    return col;
  }

  /* â”€â”€ per-ping render (live only) â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function onPing(p) {
    if (playback) return;               // playback mode ignores live pings
    lastLivePing = p;
    const leverZ = App.config?.waterline_sonar_z_m || 0;
    const scanEnd = (p.scan_start + p.scan_length) / 1000 + leverZ;  // depth from surface
    const cw = Math.max(1, Math.round(resX));
    /* scroll the scan-end buffer left with the canvas */
    scanEnds.copyWithin(0, cw);
    scanEnds.fill(scanEnd, W - cw);
    if (autoFitDepthLive) {
      /* fit to the deepest scan end currently visible in the canvas */
      let maxSE = 0;
      for (let i = 0; i < W; i++) if (scanEnds[i] > maxSE) maxSE = scanEnds[i];
      if (maxSE < 0.1) maxSE = scanEnd;
      const target = Math.min(120, Math.max(10, H / maxSE));
      if (target !== resY) { setResYLive(target); updateResDisplays(); }
    }
    /* scroll left by cw px */
    ctx.drawImage(cv, cw, 0, W - cw, H, 0, 0, W - cw, H);
    colCtx.putImageData(buildColumnImageData(p), 0, 0);
    ctx.drawImage(colCanvas, 0, 0, 1, H, W - cw, 0, cw, H);
    /* shift column timestamps */
    const now = Date.now() / 1000;
    times.copyWithin(0, cw);
    times.fill(now, W - cw);
    drawAscan(p);
  }

  function drawAscan(p) {
    const w = asc.width, h = asc.height;
    ascx.fillStyle = "#05070a";
    ascx.fillRect(0, 0, w, h);
    if (!p) return;
    const leverZ = App.config?.waterline_sonar_z_m || 0;
    const start = p.scan_start / 1000 + leverZ;   // depth from surface
    const len = p.scan_length / 1000;
    const dist = p.distance / 1000 + leverZ;       // depth from surface
    const prof = p.profile || [];
    if (prof.length && len > 0) {
      ascx.strokeStyle = "#41b0ff";
      ascx.beginPath();
      for (let i = 0; i < prof.length; i++) {
        const depth = start + i / (prof.length - 1) * len;
        const y = depthToY(depth);
        const x = 4 + (scaleAmplitude(prof[i]) / 255) * (w - 10);
        if (i === 0) ascx.moveTo(x, y); else ascx.lineTo(x, y);
      }
      ascx.stroke();
    }
    const y = depthToY(dist);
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

  /* â”€â”€ playback rendering â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function playbackFirstPing() {
    const n = playback.pings.length;
    const cw = resX;
    const maxScroll = Math.max(0, n - W / cw);
    return playXpan * maxScroll;
  }

  function renderPlayback() {
    if (!playback) return;
    ctx.fillStyle = "#05070a";
    ctx.fillRect(0, 0, W, H);
    const pings = playback.pings, n = pings.length;
    const cw = resX;
    const first = playbackFirstPing();
    let pi = Math.floor(first);
    let x = -(first - pi) * cw;
    while (x < W && pi < n) {
      colCtx.putImageData(buildColumnImageData(pings[pi]), 0, 0);
      ctx.drawImage(colCanvas, 0, 0, 1, H, Math.round(x), 0, Math.ceil(cw) + 1, H);
      x += cw; pi++;
    }
    /* centre marker (ties this column to a map position) */
    const cx = Math.round(W / 2) + 0.5;
    ctx.strokeStyle = "rgba(255,204,0,0.85)";
    ctx.lineWidth = 1;
    ctx.beginPath(); ctx.moveTo(cx, 0); ctx.lineTo(cx, H); ctx.stroke();
    const centerIdx = Math.min(n - 1, Math.max(0, Math.round(first + (W / 2) / cw)));
    const cp = pings[centerIdx];
    if (cp) {
      const leverZ = App.config?.waterline_sonar_z_m || 0;
      const corrDist = cp.distance / 1000 + leverZ;
      if (cp.lat != null && cp.lon != null)
        App.emit("echo_cursor", { lat: cp.lat, lon: cp.lon, depth: corrDist });
      drawAscan(cp);
      $('depth-readout').textContent = `${corrDist.toFixed(2)} m`;
      $("wf-pb-info").textContent = `ping ${centerIdx + 1}/${n}`
        + (cp.t ? " Â· " + new Date(cp.t * 1000).toLocaleTimeString([], { hour12: false }) : "");
    }
    drawDepthAxis();
    drawTimeAxis();
  }

  function enterPlayback(res) {
    const pings = res.pings || [];
    const leverZ = App.config?.waterline_sonar_z_m || 0;
    let totalDepth = 2 + leverZ;
    for (const p of pings)
      totalDepth = Math.max(totalDepth, (p.scan_start + p.scan_length) / 1000 + leverZ);
    playback = { name: res.name, pings, totalDepth };
    playXpan = 1;                  // start at the most recent ping
    panDepth = 0;
    /* fit the full depth range into the view initially */
    resY = Math.max(10, Math.min(120, H / totalDepth));
    updateResDisplays();
    $("wf-pb-name").textContent = "â–¶ " + res.name;
    $("wf-playbar").classList.remove("hidden");
    $("wf-xpan").value = "1000";
    $("wf-ypan").value = "0";
    updateYpanState();
    renderPlayback();
    App.log(`Echogram playback: ${pings.length} pings from ${res.name}.`);
  }

  function exitPlayback() {
    if (!playback) return;
    playback = null;
    panDepth = 0;
    $("wf-playbar").classList.add("hidden");
    App.emit("echo_cursor", null);
    clearEcho();
    drawDepthAxis();
  }

  function updateYpanState() {
    const range = playback ? Math.max(0, playback.totalDepth - viewDepthSpan()) : 0;
    $("wf-ypan").disabled = range <= 0;
  }

  function updateResDisplays() {
    $("wf-resx").value = String(resX);
    $("wf-resy").value = String(Math.round(resY));
  }
  /* â”€â”€ autofit helpers â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function autoFitTime() {
    if (playback) {
      const n = playback.pings.length;
      // fit all pings in the canvas width; clamp between 0.25 and 8
      resX = Math.min(8, Math.max(0.25, W / Math.max(1, n)));
    } else {
      resX = 0.25;    // show maximum live history (finest resolution)
    }
    updateResDisplays();
    if (playback) renderPlayback();
    App.api('/api/config', 'POST', { echo_res_x: resX });
  }

  function autoFitDepth() {
    if (playback) {
      // fit the scan window of the ping currently under the cursor
      const n = playback.pings.length;
      const first = playbackFirstPing();
      const centerIdx = Math.min(n - 1, Math.max(0, Math.round(first + (W / 2) / resX)));
      const cp = playback.pings[centerIdx];
      if (!cp) return;
      const leverZ = App.config?.waterline_sonar_z_m || 0;
      const scanStart = cp.scan_start / 1000 + leverZ;
      const scanEnd   = (cp.scan_start + cp.scan_length) / 1000 + leverZ;
      const scanRange = Math.max(0.1, scanEnd - scanStart);
      resY     = Math.min(120, Math.max(10, H / scanRange));
      panDepth = scanStart;
      // update the ypan slider to reflect the new panDepth
      const range = Math.max(0, playback.totalDepth - viewDepthSpan());
      $('wf-ypan').value = range > 0 ? String(Math.round(panDepth / range * 1000)) : '0';
      updateYpanState();
      updateResDisplays();
      renderPlayback();
    } else {
      // toggle the live latch
      autoFitDepthLive = !autoFitDepthLive;
      $('btn-fit-depth').classList.toggle('active', autoFitDepthLive);
      if (autoFitDepthLive) {
        // apply immediately using the max visible scan depth in the buffer
        let maxSE = 0;
        for (let i = 0; i < W; i++) if (scanEnds[i] > maxSE) maxSE = scanEnds[i];
        if (maxSE < 0.1 && lastLivePing)
          maxSE = (lastLivePing.scan_start + lastLivePing.scan_length) / 1000
                  + (App.config?.waterline_sonar_z_m || 0);
        if (maxSE > 0.1) {
          setResYLive(Math.min(120, Math.max(10, H / maxSE)));
          updateResDisplays();
        }
      }
    }
    App.api('/api/config', 'POST', { echo_res_y: Math.round(resY) });
  }
  /* â”€â”€ echo drawer controls â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  function updateGainDisplay() {
    $("cur-echo-gain").textContent = gain.toFixed(2) + "Ã—";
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

  /* â”€â”€ resolution / pan / time-mode controls â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€â”€ */
  $("wf-resx").oninput = (e) => {
    resX = parseFloat(e.target.value) || 0.25;
    if (playback) { updateYpanState(); renderPlayback(); }
  };
  $("wf-resx").onchange = async (e) => {
    resX = parseFloat(e.target.value) || 0.25;
    await App.api("/api/config", "POST", { echo_res_x: resX });
  };
  $("wf-resy").oninput = (e) => {
    const ny = parseInt(e.target.value, 10) || 10;    // manual slider interaction disables the live depth autofit latch
    if (!playback && autoFitDepthLive) {
      autoFitDepthLive = false;
      $('btn-fit-depth').classList.remove('active');
    }    if (playback) { resY = ny; updateYpanState(); renderPlayback(); }
    else setResYLive(ny);
  };
  $("wf-resy").onchange = async () => {
    await App.api("/api/config", "POST", { echo_res_y: Math.round(resY) });
  };

  $("wf-xpan").oninput = (e) => {
    if (!playback) return;
    playXpan = (parseInt(e.target.value, 10) || 0) / 1000;
    renderPlayback();
  };
  $("wf-ypan").oninput = (e) => {
    if (!playback) return;
    const range = Math.max(0, playback.totalDepth - viewDepthSpan());
    panDepth = (parseInt(e.target.value, 10) || 0) / 1000 * range;
    renderPlayback();
  };
  $("btn-fit-time").onclick  = autoFitTime;
  $("btn-fit-depth").onclick = autoFitDepth;
  $("btn-pb-exit").onclick   = exitPlayback;

  /* â”€â”€ mouse wheel: depth pan (plain) / time scroll (Shift) â”€â”€ */
  cv.addEventListener("wheel", (e) => {
    if (!playback) return;
    e.preventDefault();
    const delta = Math.sign(e.deltaY);
    if (e.shiftKey) {
      /* Shift + wheel â†’ scroll time */
      const nv = Math.min(1000, Math.max(0, parseInt($("wf-xpan").value, 10) + delta * 15));
      $("wf-xpan").value = String(nv);
      playXpan = nv / 1000;
    } else {
      /* plain wheel â†’ pan depth */
      const nv = Math.min(1000, Math.max(0, parseInt($("wf-ypan").value, 10) + delta * 20));
      $("wf-ypan").value = String(nv);
      const range = Math.max(0, playback.totalDepth - viewDepthSpan());
      panDepth = nv / 1000 * range;
    }
    renderPlayback();
  }, { passive: false });

  /* â”€â”€ mouse drag: scroll time (moves the view under the fixed cursor) â”€â”€ */
  let dragState = null;   // { startX, startPlayXpan }
  cv.style.cursor = "default";
  cv.addEventListener("mousedown", (e) => {
    if (!playback) return;
    e.preventDefault();
    dragState = { startX: e.clientX, startPlayXpan: playXpan };
    cv.style.cursor = "ew-resize";
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragState || !playback) return;
    const dx = e.clientX - dragState.startX;
    const n = playback.pings.length;
    const maxScroll = Math.max(1, n - W / resX);
    /* drag LEFT (dx < 0) â†’ newer pings; drag RIGHT â†’ older pings */
    const dPan = -dx / (resX * maxScroll);
    playXpan = Math.min(1, Math.max(0, dragState.startPlayXpan + dPan));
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

  /* â”€â”€ datagram echogram playback (triggered from the map data panel) â”€ */
  App.on("datagram_echogram", async (info) => {
    if (!info) { exitPlayback(); return; }
    if (App.status?.recording?.active) {
      App.log("Stop recording before opening echogram playback.", true); return;
    }
    const res = await App.api("/api/datagrams/echogram", "POST",
      { name: info.name, path: info.path });
    if (!res || !res.ok) { App.log(`Echogram load failed: ${res?.error || "unknown"}`, true); return; }
    if (!res.pings || !res.pings.length) { App.log("Datagram has no profile_data to display.", true); return; }
    enterPlayback(res);
  });

  App.on("_status_applied", (st) => {
    const c = st.config;
    if (!c || prefsInit) return;
    prefsInit = true;
    resX           = c.echo_res_x        || c.echo_px_per_ping || 2;
    resY           = c.echo_res_y        || 35;
    timeMode       = c.echo_time_mode    || "elapsed";
    currentPalette = c.echo_palette      || "sonar";
    gain           = c.echo_gain         ?? 1.0;
    blackLevel     = c.echo_black_level  ?? 0;
    buildLUT(currentPalette);
    updateResDisplays();
    $("wf-timemode").value     = timeMode;
    $("in-echo-palette").value = currentPalette;
    $("in-echo-gain").value    = gain;
    $("in-echo-black").value   = blackLevel;
    updateGainDisplay(); updateBlackDisplay();
    drawDepthAxis();
  });

  drawDepthAxis();
  drawTimeAxis();
  setInterval(drawTimeAxis, 500);
  App.on("ping", onPing);
})();
