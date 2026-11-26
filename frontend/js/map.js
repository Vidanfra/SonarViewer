/* Map: Leaflet base layers, palettes, vessel marker, track, depth-grid
   overlay, live soundings, waypoint route, loaded datagrams, XYZ export. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);

  const map = L.map("map", { zoomControl: true, preferCanvas: true })
    .setView([39.44, -0.33], 15);
  L.control.scale({ imperial: false }).addTo(map);

  const mk = (layer, opts = {}) =>
    L.tileLayer(`/tiles/${layer}/{z}/{x}/{y}.png`, { maxZoom: 19, ...opts });

  const base = {
    "Dark": mk("darkgray", { maxNativeZoom: 16 }),   // Esri Dark Gray: tiles up to z16
    "Satellite": mk("sat"),
    "Streets": mk("osm"),
  };
  const seamark = mk("seamark", { maxZoom: 18 });
  base["Dark"].addTo(map);          // black map = default

  const trackLine = L.polyline([], { color: "#2f81f7", weight: 2, opacity: 0.8 });
  const soundings = L.layerGroup();
  const rejected = L.layerGroup();
  const routeLayer = L.layerGroup();
  const routeCircles = L.layerGroup();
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

  /* ── live soundings ────────────────────────────────── */
  const sndPts = [], rejPts = [];
  App.on("match", (m) => {
    if (m.lat == null || m.lon == null) return;
    if (m.valid) {
      const c = L.circleMarker([m.lat, m.lon], {
        radius: 3, weight: 0, fillOpacity: 0.85, fillColor: colorFor(m.depth),
      }).bindTooltip(`${m.depth.toFixed(2)} m (${m.confidence}%)`);
      soundings.addLayer(c); sndPts.push(c);
      if (sndPts.length > 4000) soundings.removeLayer(sndPts.shift());
    } else {
      const c = L.circleMarker([m.lat, m.lon], {
        radius: 3, weight: 1, color: "#777", fillColor: "#555", fillOpacity: 0.6,
      }).bindTooltip(`rejected: ${m.reason} (${m.confidence}%)`);
      rejected.addLayer(c); rejPts.push(c);
      if (rejPts.length > 2000) rejected.removeLayer(rejPts.shift());
    }
  });

  /* ── depth grid overlay ────────────────────────────── */
  let gridVersion = -1;
  async function refreshGrid() {
    if (!gridVisible) return;
    try {
      const meta = await App.api("/api/grid/meta");
      if (!meta.bounds || meta.version === gridVersion) return;
      gridVersion = meta.version;
      if (dScale.auto) dScale = { min: meta.scale_min, max: meta.scale_max, auto: true };
      const url = `/api/grid.png?v=${meta.version}`;
      const op = App.config?.grid_opacity ?? 0.75;
      if (!gridOverlay) {
        gridOverlay = L.imageOverlay(url, meta.bounds, { opacity: op }).addTo(map);
      } else {
        gridOverlay.setUrl(url);
        gridOverlay.setBounds(meta.bounds);
        gridOverlay.setOpacity(op);
      }
      $("legend").classList.remove("hidden");
      updateLegendGradient();
      $("legend-min").textContent = `${dScale.min} m`;
      $("legend-max").textContent = `${dScale.max} m`;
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
    $("legend").classList.toggle("hidden", !gridVisible || !gridOverlay);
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

  /* ── grid params ───────────────────────────────────── */
  App.on("_status_applied", (st) => {
    const c = st.config;
    if (!c) return;
    if (c.grid_opacity != null && gridOverlay && gridVisible) gridOverlay.setOpacity(c.grid_opacity);
    if (document.activeElement?.closest?.("#grid-cfg")) return;
    $("gc-cell").value = c.cell_size_m;
    $("gc-method").value = c.grid_method;
    $("gc-minconf").value = c.min_confidence;
    $("gc-maxdist").value = c.max_interp_dist_m;
    $("gc-opacity").value = c.grid_opacity ?? 0.75;
    if (c.palette) { paletteName = c.palette; if ($("gc-palette").value) $("gc-palette").value = c.palette; }
    const auto = c.scale_min == null && c.scale_max == null;
    $("gc-autoscale").checked = auto;
    $("gc-scalemin").disabled = auto; $("gc-scalemax").disabled = auto;
    if (!auto) { $("gc-scalemin").value = c.scale_min; $("gc-scalemax").value = c.scale_max; }
    updateLegendGradient();
  });

  $("gc-palette").onchange = () => { paletteName = $("gc-palette").value; updateLegendGradient(); };
  $("gc-autoscale").onchange = (e) => {
    $("gc-scalemin").disabled = e.target.checked;
    $("gc-scalemax").disabled = e.target.checked;
  };
  $("gc-opacity").oninput = (e) => { if (gridOverlay) gridOverlay.setOpacity(+e.target.value); };

  $("gc-apply").onclick = async () => {
    const auto = $("gc-autoscale").checked;
    dScale.auto = auto;
    if (!auto) {
      dScale = { min: parseFloat($("gc-scalemin").value), max: parseFloat($("gc-scalemax").value), auto: false };
    }
    await App.api("/api/config", "POST", {
      cell_size_m: parseFloat($("gc-cell").value) || 2,
      grid_method: $("gc-method").value,
      min_confidence: parseInt($("gc-minconf").value, 10) || 0,
      max_interp_dist_m: parseFloat($("gc-maxdist").value) || 10,
      palette: $("gc-palette").value,
      grid_opacity: parseFloat($("gc-opacity").value),
      scale_min: auto ? null : parseFloat($("gc-scalemin").value),
      scale_max: auto ? null : parseFloat($("gc-scalemax").value),
    });
    paletteName = $("gc-palette").value;
    gridVersion = -1;
    updateLegendGradient();
    App.log("Grid parameters applied — recomputing.");
    setTimeout(refreshGrid, 2200);
  };

  $("gc-clear").onclick = async () => {
    if (!confirm("Clear all collected depth soundings?")) return;
    await App.api("/api/grid/clear", "POST");
    if (gridOverlay) { map.removeLayer(gridOverlay); gridOverlay = null; }
    soundings.clearLayers(); rejected.clearLayers();
    sndPts.length = 0; rejPts.length = 0;
    gridVersion = -1;
    $("legend").classList.add("hidden");
    App.log("Depth grid cleared.");
  };

  /* ── waypoint route CSV ────────────────────────────── */
  function parseRouteCsv(text) {
    const wps = [];
    for (const raw of text.split(/\r?\n/)) {
      const line = raw.trim();
      if (!line || line.startsWith("#")) continue;
      const p = line.split(",").map(s => s.trim());
      const lat = parseFloat(p[0]), lon = parseFloat(p[1]);
      if (!isFinite(lat) || !isFinite(lon)) continue;
      wps.push({ lat, lon, radius: parseFloat(p[2]) || 0, speed: parseFloat(p[3]) || null });
    }
    return wps;
  }

  function drawRoute(wps) {
    routeLayer.clearLayers(); routeCircles.clearLayers();
    if (!wps.length) return;
    const latlngs = wps.map(w => [w.lat, w.lon]);
    L.polyline(latlngs, { color: "#ff5aa9", weight: 2, dashArray: "6 4", opacity: 0.9 })
      .addTo(routeLayer);
    wps.forEach((w, i) => {
      L.circleMarker([w.lat, w.lon], { radius: 4, color: "#ff5aa9", weight: 1.5,
        fillColor: "#ff9ccd", fillOpacity: 0.9 })
        .bindTooltip(`WP ${i + 1}${w.speed ? " · " + w.speed + " kn" : ""}`)
        .addTo(routeLayer);
      if (w.radius > 0) {
        L.circle([w.lat, w.lon], { radius: w.radius, color: "#ff5aa9", weight: 1,
          fill: false, opacity: 0.5, dashArray: "3 3" }).addTo(routeCircles);
      }
    });
    if ($("route-show").checked) routeLayer.addTo(map);
    if ($("route-circles").checked) routeCircles.addTo(map);
  }

  $("route-file").onchange = (e) => {
    const f = e.target.files[0];
    if (!f) return;
    const r = new FileReader();
    r.onload = () => {
      const wps = parseRouteCsv(r.result);
      drawRoute(wps);
      $("route-info").textContent = `${f.name}: ${wps.length} waypoints`;
      try { map.fitBounds(routeLayer.getBounds(), { maxZoom: 17, padding: [30, 30] }); } catch (e) {}
      App.log(`Loaded route "${f.name}" — ${wps.length} waypoints.`);
    };
    r.readAsText(f);
  };
  $("route-show").onchange = (e) =>
    e.target.checked ? routeLayer.addTo(map) : map.removeLayer(routeLayer);
  $("route-circles").onchange = (e) =>
    e.target.checked ? routeCircles.addTo(map) : map.removeLayer(routeCircles);
  $("route-fit").onclick = () => { try { map.fitBounds(routeLayer.getBounds(), { padding: [30, 30] }); } catch (e) {} };
  $("route-clear").onclick = () => {
    routeLayer.clearLayers(); routeCircles.clearLayers();
    map.removeLayer(routeLayer); map.removeLayer(routeCircles);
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
          ? L.circleMarker([p.lat, p.lon], { radius: 3, weight: 0, fillOpacity: 0.85, fillColor: colorFor(p.depth) })
          : L.circleMarker([p.lat, p.lon], { radius: 2, weight: 1, color: "#777", fillOpacity: 0.5 });
        c.bindTooltip(`${p.depth.toFixed(2)} m (${p.confidence}%)${p.valid ? "" : " · rejected"}`);
        datagramLayer.addLayer(c);
      }
      if (i < points.length) requestAnimationFrame(step);
    })();
  }

  async function loadDatagramByPath(path) {
    $("data-info").textContent = `Loading ${path.split(/[\\/]/).pop()}…`;
    const res = await App.api("/api/datagrams/load", "POST", { path, max_points: 6000 });
    if (!res.ok) { App.log(`Load failed: ${res.error}`, true); $("data-info").textContent = "load failed"; return; }
    loadedDatagram = { name: res.name, path: res.path, total: res.total, valid: res.valid };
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
