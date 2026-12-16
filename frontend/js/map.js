/* Map: Leaflet base layers, palettes, vessel marker, track, depth-grid
   overlay, live soundings, waypoint route, loaded datagrams, XYZ export. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);

  const map = L.map("map", { zoomControl: true, preferCanvas: true, maxZoom: 23 })
    .setView([39.44, -0.33], 15);
  L.control.scale({ imperial: false }).addTo(map);

  const mk = (layer, opts = {}) =>
    // tiles stop at maxNativeZoom; beyond it Leaflet enlarges them (over-zoom to z23)
    L.tileLayer(`/tiles/${layer}/{z}/{x}/{y}.png`, { maxZoom: 23, maxNativeZoom: 19, ...opts });

  const base = {
    "Dark": mk("darkgray", { maxNativeZoom: 16 }),   // Esri Dark Gray: tiles up to z16
    "Satellite": mk("sat"),
    "Streets": mk("osm"),
  };
  const seamark = mk("seamark", { maxNativeZoom: 18 });
  base["Dark"].addTo(map);          // black map = default

  // Own pane above the overlay pane (400: grid image + soundings canvas) and
  // below the vessel marker (600), so the track is always drawn on top.
  // The pane gets its own full-map canvas; it must let the mouse through,
  // otherwise it swallows the hover/tooltips of the soundings underneath.
  const trackPane = map.createPane("trackPane");
  trackPane.style.zIndex = 450;
  trackPane.style.pointerEvents = "none";
  const trackLine = L.polyline([], { color: "#ff3b30", weight: 2, opacity: 0.9,
                                     pane: "trackPane", interactive: false });
  const soundings = L.layerGroup();
  const rejected = L.layerGroup();
  const routeLayer = L.layerGroup();
  const routeCircles = L.layerGroup();
  const routeMarks = L.layerGroup();      // ControlUSV info markers
  const datagramLayer = L.layerGroup();
  let gridOverlay = null;
  let gridVisible = true;

  trackLine.addTo(map);
  L.control.layers(base, {
    "Nautical marks (OpenSeaMap)": seamark,
    "Track": trackLine,
  }, { position: "topleft" }).addTo(map);

  /* ── palettes ──────────────────────────────────────── */
  let PALETTES = {};
  let paletteName = "haxby";
  let dScale = { min: 0, max: 20, auto: true };

  function lerp(a, b, f) { return a.map((v, i) => Math.round(v + (b[i] - v) * f)); }

  function colorFor(depth, pal = paletteName) {
    const stops = PALETTES[pal] || PALETTES.haxby || [{ pos: 0, rgb: [0, 0, 0] }];
    const span = Math.max(0.5, dScale.max - dScale.min);
    let norm = Math.min(1, Math.max(0, (depth - dScale.min) / span));
    let j = 0;
    while (j < stops.length - 2 && norm > stops[j + 1].pos) j++;
    const t0 = stops[j].pos, t1 = stops[j + 1].pos;
    const f = Math.min(1, Math.max(0, (norm - t0) / Math.max(1e-6, t1 - t0)));
    const c = lerp(stops[j].rgb, stops[j + 1].rgb, f);
    return `rgb(${c[0]},${c[1]},${c[2]})`;
  }

  function paletteGradient(pal = paletteName) {
    const stops = PALETTES[pal] || [];
    return "linear-gradient(90deg," +
      stops.map(s => `rgb(${s.rgb[0]},${s.rgb[1]},${s.rgb[2]}) ${(s.pos * 100).toFixed(0)}%`)
        .join(",") + ")";
  }

  async function loadPalettes() {
    try {
      PALETTES = await App.api("/api/palettes");
      const sel = $("gc-palette");
      sel.innerHTML = "";
      for (const name of Object.keys(PALETTES)) {
        const o = document.createElement("option");
        o.value = name; o.textContent = name;
        sel.appendChild(o);
      }
      sel.value = paletteName;
      updateLegendGradient();
      $("gc-palette-preview").style.background = paletteGradient(paletteName);
    } catch (e) { /* offline */ }
  }
  function updateLegendGradient() {
    $("legend-bar").style.background = paletteGradient();
  }

  /* ── vessel marker (created ONCE; rotate inner svg — no flicker) ── */
  function makeVesselIcon() {
    return L.divIcon({
      className: "vessel-icon",
      iconSize: [34, 34],
      iconAnchor: [17, 17],
      html: `<svg width="34" height="34" viewBox="-17 -17 34 34">
               <polygon points="0,-13 8,11 0,6 -8,11"
                 fill="#ffd23f" stroke="#111" stroke-width="1.6"/>
             </svg>`,
    });
  }
  let vessel = null;
  let firstFix = true;

  App.on("nav", (n) => {
    if (n.lat == null || n.lon == null) return;
    const pos = [n.lat, n.lon];
    const hdg = n.heading ?? n.course ?? n.yaw ?? 0;
    if (!vessel) {
      vessel = L.marker(pos, { icon: makeVesselIcon(), zIndexOffset: 1000 }).addTo(map);
    } else {
      vessel.setLatLng(pos);
    }
    // rotate the persistent DOM element instead of recreating the icon
    const el = vessel._icon && vessel._icon.querySelector("svg");
    if (el) el.style.transform = `rotate(${hdg}deg)`;

    trackLine.addLatLng(pos);
    const pts = trackLine.getLatLngs();
    if (pts.length > 20000) trackLine.setLatLngs(pts.slice(-15000));

    if (firstFix) { map.setView(pos, 17); firstFix = false; }
    else if ($("gc-follow").checked) map.panTo(pos, { animate: false });
  });

  App.api("/api/track").then((d) => {
    if (d.track?.length) {
      trackLine.setLatLngs(d.track);
      try { map.fitBounds(trackLine.getBounds(), { maxZoom: 17 }); firstFix = false; } catch (e) {}
    }
  }).catch(() => {});

  /* ── beam footprint ────────────────────────────────── */
  // Ping1D: single conical beam -> a ping at slant range R ensonifies a seabed
  // circle of radius R·tan(beam/2). Mirrors backend depth_grid.footprint_radius.
  const beamDeg = () => +(App.config?.beam_angle_deg ?? 25);
  const footprintR = (range, deg = beamDeg()) =>
    Math.max(0, range) * Math.tan((deg / 2) * Math.PI / 180);

  /* a valid sounding is always drawn as its real-size beam footprint circle,
     whatever the grid coverage mode (L.circle keeps a ≥1 px radius + stroke,
     so it stays visible zoomed out) */
  function soundingMarker(p) {
    const col = colorFor(p.depth);
    const range = p.range ?? p.depth;
    const c = L.circle([p.lat, p.lon], {
      radius: footprintR(range), weight: 1, color: col, opacity: 0.9,
      fillColor: col, fillOpacity: 0.35,
    }).bindTooltip(`${p.depth.toFixed(2)} m (${p.confidence}%)`
      + ` · footprint Ø ${(2 * footprintR(range)).toFixed(2)} m`);
    c._depth = p.depth;                       // for recolouring on scale changes
    return c;
  }

  /* ── automatic colour scale ────────────────────────── */
  // Auto mode: same range as the live grid image (so dots and grid match);
  // without a live grid, the range of the soundings shown on the map.
  let gridRange = null;                            // [min, max] from /api/grid/meta
  let liveMin = Infinity, liveMax = -Infinity;     // running range of live soundings
  let fileRange = null;                            // range of the loaded datagram

  function soundingsRange() {
    let lo = liveMin, hi = liveMax;
    if (fileRange) { lo = Math.min(lo, fileRange[0]); hi = Math.max(hi, fileRange[1]); }
    return Number.isFinite(lo) && Number.isFinite(hi) ? [lo, hi] : null;
  }

  function recolorSoundings() {
    const re = (l) => {
      if (l._depth == null) return;
      const col = colorFor(l._depth);
      l.setStyle({ color: col, fillColor: col });
    };
    soundings.eachLayer(re);
    datagramLayer.eachLayer(re);
  }

  function updateLegend() {
    updateLegendGradient();
    $("legend-min").textContent = `${(+dScale.min).toFixed(2)} m`;
    $("legend-max").textContent = `${(+dScale.max).toFixed(2)} m`;
    const shown = (gridOverlay && gridVisible) || sndPts.length > 0 || !!loadedDatagram;
    $("legend").classList.toggle("hidden", !shown);
  }

  function updateAutoScale() {
    if (!dScale.auto) return;
    const r = gridRange || soundingsRange();
    if (!r) return;
    const min = Math.round(r[0] * 100) / 100, max = Math.round(r[1] * 100) / 100;
    if (min === dScale.min && max === dScale.max) return;
    dScale = { min, max, auto: true };
    recolorSoundings();
    updateLegend();
  }
  function setScaleMode(auto, min, max) {
    if (auto) {
      const prev = dScale;
      dScale = { min: NaN, max: NaN, auto: true };     // force a recompute
      updateAutoScale();
      if (!Number.isFinite(dScale.min)) dScale = { ...prev, auto: true };
    } else if (dScale.auto || dScale.min !== min || dScale.max !== max) {
      dScale = { min, max, auto: false };
      recolorSoundings();
      updateLegend();
    }
  }

  /* ── live soundings ────────────────────────────────── */
  const sndPts = [], rejPts = [];
  App.on("match", (m) => {
    if (m.lat == null || m.lon == null) return;
    if (m.valid) {
      const c = soundingMarker(m);
      c._snd = { lat: m.lat, lon: m.lon, depth: m.depth, range: m.range,
                 confidence: m.confidence };            // kept for restyling
      soundings.addLayer(c); sndPts.push(c);
      if (sndPts.length > 4000) soundings.removeLayer(sndPts.shift());
      if (m.confidence >= (App.config?.min_confidence ?? 0)) {
        liveMin = Math.min(liveMin, m.depth); liveMax = Math.max(liveMax, m.depth);
      }
    } else {
      const c = L.circleMarker([m.lat, m.lon], {
        radius: 3, weight: 1, color: "#777", fillColor: "#555", fillOpacity: 0.6,
      }).bindTooltip(`rejected: ${m.depth != null ? m.depth.toFixed(2) + " m" : "—"}`
        + ` (${m.confidence}%) · ${m.reason}`);
      rejected.addLayer(c); rejPts.push(c);
      if (rejPts.length > 2000) rejected.removeLayer(rejPts.shift());
    }
  });

  /* ── depth grid overlay ────────────────────────────── */
  let gridVersion = -1;
  async function refreshGrid() {
    try {
      // fetched even when the grid is hidden: it drives the sounding colours
      const meta = await App.api("/api/grid/meta");
      gridRange = meta.bounds && meta.depth_min != null
        ? [meta.depth_min, meta.depth_max] : null;
      updateAutoScale();
      if (!gridVisible || !meta.bounds || meta.version === gridVersion) return;
      gridVersion = meta.version;
      showGridStatus(meta);
      const url = `/api/grid.png?v=${meta.version}`;
      const op = App.config?.grid_opacity ?? 0.75;
      if (!gridOverlay) {
        gridOverlay = L.imageOverlay(url, meta.bounds, { opacity: op }).addTo(map);
      } else {
        gridOverlay.setUrl(url);
        gridOverlay.setBounds(meta.bounds);
        gridOverlay.setOpacity(op);
      }
      updateLegend();
    } catch (e) { /* server busy */ }
  }
  setInterval(refreshGrid, 3000);

  /* ── pane-head toggles ─────────────────────────────── */
  $("gc-showgrid").onchange = (e) => {
    gridVisible = e.target.checked;
    if (gridOverlay) {
      if (gridVisible) { gridOverlay.addTo(map); refreshGrid(); }
      else map.removeLayer(gridOverlay);
    }
    updateLegend();
  };
  $("gc-showpts").onchange = (e) =>
    e.target.checked ? soundings.addTo(map) : map.removeLayer(soundings);
  $("gc-showrej").onchange = (e) =>
    e.target.checked ? rejected.addTo(map) : map.removeLayer(rejected);

  /* ── mutually-exclusive map panels ─────────────────── */
  function togglePanel(id) {
    for (const p of ["grid-cfg", "route-cfg", "data-cfg", "log-cfg"]) {
      if (p === id) $(p).classList.toggle("hidden");
      else $(p).classList.add("hidden");
    }
  }
  $("btn-gridcfg").onclick = () => togglePanel("grid-cfg");
  $("btn-routecfg").onclick = () => togglePanel("route-cfg");
  $("btn-datacfg").onclick = () => togglePanel("data-cfg");
  $("btn-logcfg").onclick = () => { togglePanel("log-cfg"); loadLogConfig(); };

  /* ── data logging config ───────────────────────────── */
  async function loadLogConfig() {
    const c = await App.api("/api/config");
    if (document.activeElement !== $("in-logdir")) $("in-logdir").value = c.log_dir || "";
    $("log-watercol").checked = c.log_water_column !== false;
    $("log-nav").checked = c.log_navigation !== false;
  }
  $("btn-log-browse").onclick = async () => {
    const r = await App.api("/api/browse/folder", "POST", {});
    if (!r.ok) { App.log(`Browse failed: ${r.error || "unknown"}`, true); return; }
    if (!r.path) return;                  // user cancelled
    $("in-logdir").value = r.path;
    await App.api("/api/config", "POST", { log_dir: r.path });
    App.log("Log folder set: " + r.path);
  };
  $("log-watercol").onchange = (e) =>
    App.api("/api/config", "POST", { log_water_column: e.target.checked });
  $("log-nav").onchange = (e) =>
    App.api("/api/config", "POST", { log_navigation: e.target.checked });

  /* ── grid params panel ─────────────────────────────── */
  const getCoverage = () =>
    document.querySelector('input[name="gc-coverage"]:checked')?.value || "footprint";
  function setCoverage(mode) {
    for (const r of document.querySelectorAll('input[name="gc-coverage"]')) r.checked = r.value === mode;
    $("gc-row-footprint").classList.toggle("hidden", mode !== "footprint");
    $("gc-row-distance").classList.toggle("hidden", mode !== "distance");
  }
  function setAutoScale(auto) {
    $("gc-autoscale").checked = auto;
    $("gc-scalemin").disabled = auto; $("gc-scalemax").disabled = auto;
    $("gc-scale-row").classList.toggle("off", auto);
  }
  function setOpacityUI(v) {
    $("gc-opacity").value = v;
    $("gc-opacity-val").textContent = `${Math.round(v * 100)}%`;
  }
  function updatePalettePreview() {
    $("gc-palette-preview").style.background = paletteGradient($("gc-palette").value);
  }
  function showGridStatus(meta) {
    if (!meta?.count_used) { $("gc-status").textContent = ""; return; }
    const cov = meta.coverage === "footprint" ? "beam footprint" : "fixed distance";
    $("gc-status").textContent =
      `${meta.count_used} soundings · cell ${meta.cell_size_m} m · ${meta.method} · ${cov}`;
  }

  App.on("_status_applied", (st) => {
    const c = st.config;
    if (!c) return;
    if (c.grid_opacity != null && gridOverlay && gridVisible) gridOverlay.setOpacity(c.grid_opacity);
    // colour scale follows the saved config (also restores a manual scale on reload)
    const cfgAuto = c.scale_min == null || c.scale_max == null;
    if (cfgAuto !== dScale.auto || (!cfgAuto && (c.scale_min !== dScale.min || c.scale_max !== dScale.max)))
      setScaleMode(cfgAuto, c.scale_min, c.scale_max);
    // don't overwrite what the user is editing in the open panel
    if (!$("grid-cfg").classList.contains("hidden")) return;
    setCoverage(c.coverage_mode || "footprint");
    $("gc-beam").value = c.beam_angle_deg ?? 25;
    $("gc-cell").value = c.cell_size_m;
    $("gc-method").value = c.grid_method;
    $("gc-minconf").value = c.min_confidence;
    $("gc-maxdist").value = c.max_interp_dist_m;
    setOpacityUI(c.grid_opacity ?? 0.75);
    if (c.palette) {
      paletteName = c.palette;
      if ($("gc-palette").options.length) $("gc-palette").value = c.palette;
    }
    const auto = c.scale_min == null && c.scale_max == null;
    setAutoScale(auto);
    if (!auto) { $("gc-scalemin").value = c.scale_min; $("gc-scalemax").value = c.scale_max; }
    updatePalettePreview();
    updateLegendGradient();
  });

  for (const r of document.querySelectorAll('input[name="gc-coverage"]'))
    r.onchange = () => setCoverage(getCoverage());
  $("gc-palette").onchange = updatePalettePreview;
  $("gc-autoscale").onchange = (e) => setAutoScale(e.target.checked);
  $("gc-opacity").oninput = (e) => {
    setOpacityUI(+e.target.value);
    if (gridOverlay) gridOverlay.setOpacity(+e.target.value);
  };
  // Enter in any field = Apply
  $("grid-cfg").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.matches("input")) $("gc-apply").click();
  });

  function readNum(id, { min = -Infinity, max = Infinity, label }) {
    const v = parseFloat($(id).value);
    if (!Number.isFinite(v) || v < min || v > max) {
      $(id).focus();
      throw new Error(`${label} must be a number${Number.isFinite(min) ? ` ≥ ${min}` : ""}`
                      + `${Number.isFinite(max) ? ` and ≤ ${max}` : ""}.`);
    }
    return v;
  }

  $("gc-apply").onclick = async () => {
    const auto = $("gc-autoscale").checked;
    let patch;
    try {
      patch = {
        coverage_mode: getCoverage(),
        beam_angle_deg: readNum("gc-beam", { min: 1, max: 120, label: "Beam angle" }),
        max_interp_dist_m: readNum("gc-maxdist", { min: 0.1, label: "Max distance" }),
        grid_method: $("gc-method").value,
        cell_size_m: readNum("gc-cell", { min: 0.1, label: "Cell size" }),
        min_confidence: Math.round(readNum("gc-minconf", { min: 0, max: 100, label: "Min confidence" })),
        palette: $("gc-palette").value,
        grid_opacity: parseFloat($("gc-opacity").value),
        scale_min: null, scale_max: null,
      };
      if (!auto) {
        patch.scale_min = readNum("gc-scalemin", { label: "Scale min" });
        patch.scale_max = readNum("gc-scalemax", { label: "Scale max" });
        if (patch.scale_max <= patch.scale_min) throw new Error("Scale max must be greater than scale min.");
      }
    } catch (err) {
      $("gc-status").textContent = `⚠ ${err.message}`;
      App.log(err.message, true);
      return;
    }
    const res = await App.api("/api/config", "POST", patch);
    if (res?.config) App.config = res.config;   // footprint markers use it right away
    paletteName = patch.palette;
    gridVersion = -1;
    setScaleMode(auto, patch.scale_min, patch.scale_max);
    updateLegend();
    restyleSoundings();
    $("gc-status").textContent = "Applied — recomputing grid…";
    App.log("Grid parameters applied — recomputing.");
    setTimeout(refreshGrid, 2200);
  };

  /* redraw markers after coverage / beam / palette / scale changes */
  function restyleSoundings() {
    // live markers: rebuild from their stored data
    const live = sndPts.splice(0).map(c => c._snd).filter(Boolean);
    soundings.clearLayers();
    for (const p of live) {
      const c = soundingMarker(p); c._snd = p;
      soundings.addLayer(c); sndPts.push(c);
    }
    if (loadedDatagram?.points) renderPointsChunked(loadedDatagram.points, $("gc-showrej").checked);
  }

  $("gc-clear").onclick = async () => {
    if (!confirm("Clear all collected depth soundings?")) return;
    await App.api("/api/grid/clear", "POST");
    if (gridOverlay) { map.removeLayer(gridOverlay); gridOverlay = null; }
    soundings.clearLayers(); rejected.clearLayers();
    sndPts.length = 0; rejPts.length = 0;
    gridVersion = -1;
    gridRange = null; liveMin = Infinity; liveMax = -Infinity;
    updateAutoScale();
    updateLegend();
    App.log("Depth grid cleared.");
  };

  /* ── mission route (ControlUSV JSON, legacy CSV) ───────── */
  const esc = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const okLL = (o) => o && isFinite(o.lat) && isFinite(o.lon);

  /* ControlUSV "controlusv-route" v1: the flattened `waypoints` list is the
     sequence the boat follows (survey lines expanded into Start/End pairs
     tagged with line_id); missionItems keep the survey polygons and lines;
     infoMarkers are user marks (rocks, bar checks…). */
  function parseRouteJson(j) {
    if (!j || !Array.isArray(j.missionItems) && !Array.isArray(j.waypoints))
      throw new Error("not a ControlUSV route (no missionItems / waypoints)");
    const items = Array.isArray(j.missionItems) ? j.missionItems : [];
    let wps = (Array.isArray(j.waypoints) ? j.waypoints : []).filter(okLL).map((w) => ({
      lat: +w.lat, lon: +w.lon, radius: +w.radius || 0, speed: w.speed ?? null,
      name: w.name || "", lineId: w.line_id || null, lineName: w.line_name || null,
      dir: w.line_direction || null, survey: w.survey_name || null,
    }));
    if (!wps.length) {
      /* older files without the flattened list: expand the mission items */
      for (const it of items) {
        if (it.type === "survey") {
          for (const ln of it.lines || []) {
            if (!okLL(ln.start) || !okLL(ln.end)) continue;
            const common = { radius: +it.radius || 0, speed: it.speed ?? null, lineId: ln.id,
                             lineName: ln.name, dir: ln.direction, survey: it.name };
            wps.push({ ...common, lat: ln.start.lat, lon: ln.start.lon, name: `${ln.name} Start` });
            wps.push({ ...common, lat: ln.end.lat, lon: ln.end.lon, name: `${ln.name} End` });
          }
        } else if (okLL(it)) {
          wps.push({ lat: +it.lat, lon: +it.lon, radius: +it.radius || 0, speed: it.speed ?? null,
                     name: it.name || it.type });
        }
      }
    }
    const typeOf = {};
    for (const it of items) if (it.name) typeOf[it.name] = it.type;
    wps.forEach((w) => { w.type = w.lineId ? "line" : (typeOf[w.name] || "waypoint"); });

    /* survey lines = consecutive Start/End waypoints of the same line */
    const lines = [];
    for (let i = 0; i + 1 < wps.length; i++) {
      const a = wps[i], b = wps[i + 1];
      if (a.lineId && a.lineId === b.lineId) {
        lines.push({ a, b, name: a.lineName, dir: a.dir, survey: a.survey,
                     length: map.distance([a.lat, a.lon], [b.lat, b.lon]) });
        i++;
      }
    }
    const polygons = items.filter((it) => it.type === "survey" && Array.isArray(it.polygon))
      .map((it) => ({ name: it.name, pts: it.polygon.filter(okLL).map((q) => [q.lat, q.lon]),
                      spacing: it.lineSpacing, angle: it.lineAngle }))
      .filter((pg) => pg.pts.length >= 3);
    const markers = (Array.isArray(j.infoMarkers) ? j.infoMarkers : []).filter(okLL);
    return { wps, lines, polygons, markers, settings: j.settings || {}, savedAt: j.savedAt };
  }

  /* legacy plan CSV: lat,lon,radius(m),speed(kn) */
  function parseRouteCsv(text) {
    const wps = [];
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      if (!line || line.startsWith("#")) continue;
      const p = line.split(",").map(s => s.trim());
      const lat = parseFloat(p[0]), lon = parseFloat(p[1]);
      if (!isFinite(lat) || !isFinite(lon)) continue;
      wps.push({ lat, lon, radius: parseFloat(p[2]) || 0, speed: parseFloat(p[3]) || null,
                 name: `WP ${wps.length + 1}`, type: "waypoint" });
    }
    return { wps, lines: [], polygons: [], markers: [], settings: {} };
  }

  function drawRoute(r) {
    routeLayer.clearLayers(); routeCircles.clearLayers(); routeMarks.clearLayers();
    const { wps, lines, polygons, markers } = r;
    for (const pg of polygons) {
      L.polygon(pg.pts, { color: "#ffb347", weight: 1, opacity: 0.7, fillOpacity: 0.04,
                          dashArray: "2 4", interactive: false }).addTo(routeLayer);
    }
    if (wps.length) {
      /* full navigation sequence (transits included), thin dashed */
      L.polyline(wps.map((w) => [w.lat, w.lon]), { color: "#c9a227", weight: 1.5,
        dashArray: "6 4", opacity: 0.8 }).addTo(routeLayer);
    }
    for (const ln of lines) {          /* survey lines, solid */
      L.polyline([[ln.a.lat, ln.a.lon], [ln.b.lat, ln.b.lon]], { color: "#c9a227", weight: 3, opacity: 0.95 })
        .bindTooltip(`${esc(ln.name)}${ln.survey ? " · " + esc(ln.survey) : ""} · ${ln.length.toFixed(0)} m`)
        .addTo(routeLayer);
    }
    wps.forEach((w, i) => {
      const special = w.type === "mission_start" ? "#3fb950" : (w.type === "mission_end" ? "#f85149" : null);
      L.circleMarker([w.lat, w.lon], {
        radius: special ? 6 : (w.type === "line" ? 3 : 5), weight: 1.5,
        color: special || "#c9a227", fillColor: special || (w.type === "line" ? "#e6cf6e" : "#ffffff"),
        fillOpacity: 0.95,
      }).bindTooltip(`${i + 1}. ${esc(w.name || "WP")}${w.speed != null ? " · " + w.speed + " kn" : ""}` +
                     `${w.radius ? " · r " + w.radius + " m" : ""}`)
        .addTo(routeLayer);
      if (w.radius > 0) {
        L.circle([w.lat, w.lon], { radius: w.radius, color: special || "#c9a227", weight: 1,
          fill: false, opacity: 0.5, dashArray: "3 3", interactive: false }).addTo(routeCircles);
      }
    });
    for (const m of markers) {         /* info marks: rocks, bar checks… */
      const col = /^#[0-9a-f]{3,8}$/i.test(m.color || "") ? m.color : "#3dabff";
      L.circle([m.lat, m.lon], { radius: Math.max(0.5, (+m.diameter || 4) / 2), color: col, weight: 2,
        fillColor: col, fillOpacity: 0.25 }).addTo(routeMarks);
      L.circleMarker([m.lat, m.lon], { radius: 3, color: col, weight: 1, fillColor: col, fillOpacity: 1 })
        .bindTooltip(esc(m.name || "marker"), { permanent: true, direction: "right", className: "route-mark-label" })
        .addTo(routeMarks);
    }
    if ($("route-show").checked) routeLayer.addTo(map);
    if ($("route-circles").checked) routeCircles.addTo(map);
    if ($("route-marks").checked) routeMarks.addTo(map);
  }

  function routeBounds() {
    const b = L.latLngBounds([]);
    [routeLayer, routeMarks].forEach((g) => g.eachLayer((l) => {
      if (l.getBounds) b.extend(l.getBounds()); else if (l.getLatLng) b.extend(l.getLatLng());
    }));
    return b;
  }

  $("route-file").onchange = (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const rd = new FileReader();
    rd.onload = () => {
      let route;
      try {
        const text = String(rd.result).replace(/^\uFEFF/, "");
        route = /^\s*[{[]/.test(text) ? parseRouteJson(JSON.parse(text)) : parseRouteCsv(text);
      } catch (err) {
        $("route-info").textContent = `${f.name}: ${err.message}`;
        App.log(`Route "${f.name}" not loaded: ${err.message}`, true);
        return;
      }
      drawRoute(route);
      const km = route.lines.reduce((s, l) => s + l.length, 0) / 1000;
      const surveys = new Set(route.lines.map((l) => l.survey).filter(Boolean)).size;
      const parts = [`${route.wps.length} waypoints`];
      if (route.lines.length) parts.push(`${route.lines.length} survey lines in ${surveys || 1} survey(s), ${km.toFixed(2)} km`);
      if (route.markers.length) parts.push(`${route.markers.length} info markers`);
      if (route.settings.cruiseSpeedKn) parts.push(`cruise ${route.settings.cruiseSpeedKn} kn`);
      $("route-info").textContent = `${f.name}: ${parts.join(" · ")}`;
      try { map.fitBounds(routeBounds(), { maxZoom: 17, padding: [30, 30] }); } catch (err) {}
      App.log(`Loaded route "${f.name}" — ${parts.join(", ")}.`);
    };
    rd.readAsText(f);
  };
  $("route-show").onchange = (e) =>
    e.target.checked ? routeLayer.addTo(map) : map.removeLayer(routeLayer);
  $("route-circles").onchange = (e) =>
    e.target.checked ? routeCircles.addTo(map) : map.removeLayer(routeCircles);
  $("route-marks").onchange = (e) =>
    e.target.checked ? routeMarks.addTo(map) : map.removeLayer(routeMarks);
  $("route-fit").onclick = () => { try { map.fitBounds(routeBounds(), { padding: [30, 30] }); } catch (e) {} };
  $("route-clear").onclick = () => {
    routeLayer.clearLayers(); routeCircles.clearLayers(); routeMarks.clearLayers();
    map.removeLayer(routeLayer); map.removeLayer(routeCircles); map.removeLayer(routeMarks);
    $("route-info").textContent = ""; $("route-file").value = "";
  };

  /* ── previous datagrams ────────────────────────────── */
  let loadedDatagram = null;   // {name, path, total, valid}
  const shortPath = (p, n = 44) => (!p ? "" : (p.length > n ? "…" + p.slice(-n) : p));

  /* chunked marker rendering so a big datagram never freezes the GUI */
  function renderPointsChunked(points, showRej) {
    datagramLayer.clearLayers();
    let i = 0;
    const CHUNK = 800;
    (function step() {
      const end = Math.min(points.length, i + CHUNK);
      for (; i < end; i++) {
        const p = points[i];
        if (!p.valid && !showRej) continue;
        const c = p.valid
          ? soundingMarker(p)
          : L.circleMarker([p.lat, p.lon], { radius: 2, weight: 1, color: "#777", fillOpacity: 0.5 })
              .bindTooltip(`rejected: ${p.depth.toFixed(2)} m (${p.confidence}%)`);
        datagramLayer.addLayer(c);
      }
      if (i < points.length) requestAnimationFrame(step);
    })();
  }

  async function loadDatagramByPath(path) {
    $("data-info").textContent = `Loading ${path.split(/[\\/]/).pop()}…`;
    const res = await App.api("/api/datagrams/load", "POST", { path, max_points: 6000 });
    if (!res.ok) { App.log(`Load failed: ${res.error}`, true); $("data-info").textContent = "load failed"; return; }
    loadedDatagram = { name: res.name, path: res.path, total: res.total, valid: res.valid,
                       points: res.points };
    const vd = res.points.filter(p => p.valid).map(p => p.depth);
    fileRange = vd.length ? [Math.min(...vd), Math.max(...vd)] : null;
    updateAutoScale();                    // before drawing, so colours are right
    renderPointsChunked(res.points, $("gc-showrej").checked);
    if ($("data-show").checked) datagramLayer.addTo(map);
    try { map.fitBounds(datagramLayer.getBounds(), { maxZoom: 18, padding: [30, 30] }); } catch (e) {}
    $("data-info").innerHTML =
      `<b>${res.name}</b> — ${res.valid}/${res.total} valid`
      + `<br><span class="dim">${shortPath(res.path)}</span>`
      + (res.total > res.points.length ? `<br><span class="dim">display ↓ ${res.points.length} pts</span>` : "");
    $("xyz-source").value = "file"; updateExportRows();
    App.log(`Datagram loaded: ${res.total} rows (${res.valid} valid).`);
    App.emit("datagram_echogram", { name: res.name, path: res.path });
  }

  $("data-browse").onclick = async () => {
    const btn = $("data-browse"); btn.disabled = true;
    try {
      const r = await App.api("/api/browse/file", "POST", {});
      if (!r.ok) { App.log(`Browse failed: ${r.error || "unknown"}`, true); return; }
      if (!r.path) return;                // user cancelled
      await loadDatagramByPath(r.path);
    } finally { btn.disabled = false; }
  };
  $("data-unload").onclick = () => {
    datagramLayer.clearLayers(); map.removeLayer(datagramLayer);
    loadedDatagram = null;
    fileRange = null;
    updateAutoScale();
    updateLegend();
    $("data-info").textContent = "none loaded";
    App.emit("datagram_echogram", null);
    if ($("xyz-source").value === "file") { $("xyz-source").value = "live"; updateExportRows(); }
  };
  $("data-show").onchange = (e) =>
    e.target.checked ? datagramLayer.addTo(map) : map.removeLayer(datagramLayer);

  /* ── echogram playback cursor (ties the centre column to a position) ── */
  let echoMarker = null;
  App.on("echo_cursor", (c) => {
    if (!c) {
      if (echoMarker) { map.removeLayer(echoMarker); echoMarker = null; }
      return;
    }
    if (!echoMarker) {
      echoMarker = L.circleMarker([c.lat, c.lon], {
        radius: 8, color: "#ffcc00", weight: 2,
        fillColor: "#ffcc00", fillOpacity: 0.35,
      }).addTo(map);
    } else {
      echoMarker.setLatLng([c.lat, c.lon]);
    }
    echoMarker.bindTooltip(`${c.depth.toFixed(2)} m`, { permanent: false });
  });

  /* recording status + export prefs (from status broadcast) */
  let exportPrefsInit = false;
  App.on("_status_applied", (st) => {
    const r = st.recording || {};
    const el = $("dp-rec");
    if (el) el.innerHTML = r.active
      ? `<span class="rec-dot">●</span> <b>${(r.file || "").split(/[\\/]/).pop()}</b> — ${r.rows} rows`
        + `<br><span class="dim">${shortPath(r.file)}</span>`
      : "not recording";
    const c = st.config;
    if (c && !exportPrefsInit) {
      exportPrefsInit = true;
      if (c.export_source) $("xyz-source").value = c.export_source === "file" && !loadedDatagram ? "live" : c.export_source;
      if (c.export_kind) $("xyz-kind").value = c.export_kind;
      if (c.export_cell_m != null) $("xyz-cell").value = c.export_cell_m;
      if (c.export_crs) $("xyz-crs").value = c.export_crs;
      if (c.export_epsg != null) $("xyz-epsg").value = c.export_epsg;
      if (c.export_depth_sign) $("xyz-sign").value = c.export_depth_sign;
      updateExportRows();
    }
  });

  /* ── XYZ export ────────────────────────────────────── */
  function updateExportRows() {
    $("xyz-cell-row").classList.toggle("hidden", $("xyz-kind").value !== "grid");
    $("xyz-epsg-row").classList.toggle("hidden", $("xyz-crs").value !== "epsg");
  }
  $("xyz-kind").onchange = updateExportRows;
  $("xyz-crs").onchange = updateExportRows;
  $("xyz-source").onchange = () => {
    if ($("xyz-source").value === "file" && !loadedDatagram)
      App.log("No datagram loaded — load one first, or export the live survey.", true);
  };

  $("xyz-export").onclick = async () => {
    const source = $("xyz-source").value;
    if (source === "file" && !loadedDatagram) {
      App.log("No datagram loaded — load one or choose Live survey.", true);
      $("xyz-info").textContent = "no datagram loaded"; return;
    }
    const kind = $("xyz-kind").value;
    const params = new URLSearchParams({
      source, kind, crs: $("xyz-crs").value,
      cell: parseFloat($("xyz-cell").value) || 2,
      epsg: parseInt($("xyz-epsg").value, 10) || 25830,
      depth_sign: $("xyz-sign").value,
    });
    if (source === "file") {
      params.set("name", loadedDatagram.name);
      if (loadedDatagram.path) params.set("fpath", loadedDatagram.path);
    }
    const btn = $("xyz-export"); btn.disabled = true;
    $("xyz-info").textContent = "Exporting…";
    try {
      const resp = await fetch(`/api/export/xyz?${params}`);
      if (!resp.ok) {
        let m = resp.statusText;
        try { m = (await resp.json()).error || m; } catch (e) {}
        App.log(`Export failed: ${m}`, true); $("xyz-info").textContent = `failed: ${m}`; return;
      }
      const blob = await resp.blob();
      const cd = resp.headers.get("Content-Disposition") || "";
      const mm = cd.match(/filename="?([^"]+)"?/);
      const fname = mm ? mm[1] : "export.xyz";
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob); a.download = fname;
      document.body.appendChild(a); a.click();
      setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
      $("xyz-info").textContent = `Exported ${fname} (${(blob.size / 1024).toFixed(0)} kB, ${source})`;
      App.log(`Exported ${fname} from ${source === "file" ? "loaded datagram" : "live survey"}.`);
    } catch (e) {
      App.log(`Export error: ${e}`, true); $("xyz-info").textContent = "error";
    } finally { btn.disabled = false; }
  };

  loadPalettes();
})();
