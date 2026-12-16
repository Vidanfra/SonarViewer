/* Settings: Sonar drawer + Navigation/sensor drawer + SVS calculator. */
"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const GAINS = ["0: 0.6×", "1: 1.8×", "2: 5.5×", "3: 12.9×", "4: 30.2×", "5: 66.1×", "6: 144×"];

  /* gain select options */
  const gsel = $("in-gain");
  GAINS.forEach((g, i) => {
    const o = document.createElement("option");
    o.value = i; o.textContent = g;
    gsel.appendChild(o);
  });

  const sMsg = (t, ok = true) => { const e = $("sonar-msg"); e.textContent = t; e.className = ok ? "ok" : "err"; };
  const nMsg = (t, ok = true) => { const e = $("nav-msg"); e.textContent = t; e.className = ok ? "ok" : "err"; };

  /* ── drawer open/close (shared backdrop) ───────────── */
  function openDrawer(id, loader) {
    ["sonar-drawer", "nav-drawer", "echo-drawer"].forEach((d) => $(d).classList.toggle("hidden", d !== id));
    $("drawer-backdrop").classList.remove("hidden");
    loader();
  }
  function closeDrawers() {
    $("sonar-drawer").classList.add("hidden");
    $("nav-drawer").classList.add("hidden");
    $("echo-drawer").classList.add("hidden");
    $("drawer-backdrop").classList.add("hidden");
  }
  $("btn-sonar-settings").onclick = () => openDrawer("sonar-drawer", () => { loadSonar(); loadSonarConfig(); });
  $("btn-nav-settings").onclick = () => openDrawer("nav-drawer", loadNav);
  $("btn-echo-settings").onclick = () => openDrawer("echo-drawer", () => App.loadEchoDrawer?.());
  $("btn-close-sonar").onclick = closeDrawers;
  $("btn-close-nav").onclick = closeDrawers;
  $("btn-close-echo").onclick = closeDrawers;
  $("drawer-backdrop").onclick = closeDrawers;

  /* ── read sonar device settings ────────────────────── */
  async function loadSonar() {
    if (!App.status?.serial?.connected) {
      $("device-info").textContent = "Sonar not connected — connect first to read/write settings.";
      return;
    }
    sMsg("Reading settings from device…");
    const res = await App.api("/api/settings");
    if (!res.ok) { sMsg(res.error || "read failed", false); return; }
    const v = res.values || {};
    const info = App.status?.serial?.info || {};
    $("device-info").textContent =
      `Ping1D fw ${info.firmware_version_major ?? "?"}.${info.firmware_version_minor ?? "?"}` +
      `  ·  device id ${info.device_id ?? "?"}` +
      (v.voltage_5 != null ? `  ·  ${(v.voltage_5 / 1000).toFixed(2)} V` : "");

    if (v.speed_of_sound != null) {
      $("cur-sos").textContent = (v.speed_of_sound / 1000).toFixed(1);
      $("in-sos").value = (v.speed_of_sound / 1000).toFixed(1);
    }
    if (v.ping_interval != null) {
      $("cur-interval").textContent = v.ping_interval;
      $("in-interval").value = v.ping_interval;
    }
    if (v.gain_setting != null) {
      $("cur-gain").textContent = GAINS[v.gain_setting] ?? v.gain_setting;
      $("in-gain").value = v.gain_setting;
    }
    if (v.scan_start != null) {
      $("cur-range").textContent =
        `${(v.scan_start / 1000).toFixed(1)}–${((v.scan_start + v.scan_length) / 1000).toFixed(1)} m`;
      $("in-range-start").value = (v.scan_start / 1000).toFixed(1);
      $("in-range-len").value = (v.scan_length / 1000).toFixed(1);
    }
    $("cur-auto").textContent = v.mode_auto == null ? "—" : (v.mode_auto ? "AUTO" : "manual");
    $("cur-enable").textContent = v.ping_enabled == null ? "—" : (v.ping_enabled ? "enabled" : "DISABLED");
    if (v.transmit_duration != null) $("cur-pulse").textContent = `${v.transmit_duration} µs`;
    sMsg("Settings read OK.");
  }
  $("btn-refresh-settings").onclick = loadSonar;

  /* ── write sonar settings ──────────────────────────── */
  async function setKey(key, value) {
    sMsg(`Setting ${key}…`);
    const res = await App.api("/api/settings", "POST", { key, value });
    if (res.ok) {
      sMsg(`${key} set OK — device readback: ${JSON.stringify(res.readback)}`);
      loadSonar();
    } else {
      sMsg(`${key} FAILED: ${res.error || "device did not confirm"}`, false);
    }
  }

  document.querySelectorAll(".btn-set[data-set]").forEach((btn) => {
    btn.onclick = () => {
      const key = btn.dataset.set;
      if (key === "speed_of_sound") setKey(key, Math.round(parseFloat($("in-sos").value) * 1000));
      else if (key === "ping_interval") setKey(key, parseInt($("in-interval").value, 10));
      else if (key === "gain_setting") setKey(key, parseInt($("in-gain").value, 10));
      else if (key === "range") setKey(key, {
        scan_start: Math.round(parseFloat($("in-range-start").value) * 1000),
        scan_length: Math.round(parseFloat($("in-range-len").value) * 1000),
      });
    };
  });

  $("btn-auto-on").onclick = () => setKey("mode_auto", 1);
  $("btn-auto-off").onclick = () => setKey("mode_auto", 0);
  $("btn-enable-on").onclick = () => setKey("ping_enable", 1);
  $("btn-enable-off").onclick = () => setKey("ping_enable", 0);
  $("btn-all-auto").onclick = () => setKey("mode_auto", 1);

  $("btn-factory").onclick = async () => {
    if (!confirm("Restore factory defaults?\n(auto mode, 1500 m/s, 100 ms interval, output enabled)")) return;
    sMsg("Restoring factory defaults…");
    const res = await App.api("/api/settings/factory", "POST");
    sMsg(res.ok ? "Factory defaults restored." : "Factory restore incomplete — check device.", res.ok);
    loadSonar();
  };

  /* ── sonar-side app config (lever arm + persistent memory) ─ */
  async function loadSonarConfig() {
    const c = await App.api("/api/config");
    App.config = c;
    const x = (+c.lever_x_m).toFixed(3);
    const y = (+c.lever_y_m).toFixed(3);
    const z = (+c.lever_z_m).toFixed(3);
    $("cur-lever").textContent = `X ${x} m  Y ${y} m  Z ${z} m`;
    $("in-lever-x").value = c.lever_x_m;
    $("in-lever-y").value = c.lever_y_m;
    $("in-lever-z").value = c.lever_z_m;
    const wl = (+c.waterline_sonar_z_m).toFixed(3);
    $("cur-waterline-z").textContent = `${wl} m`;
    $("in-waterline-z").value = c.waterline_sonar_z_m;
    $("in-apply-saved").checked = c.apply_saved_on_connect !== false;
    loadDynTuning(c);
  }

  /* ── acquisition control: default / dynamic ────────── */
  const DYN_DRIVEN = ['.btn-set[data-set="gain_setting"]', '.btn-set[data-set="range"]',
    '.btn-set[data-set="ping_interval"]', "#btn-auto-on", "#btn-auto-off", "#btn-all-auto"];
  let ctrlMode = null;

  function lockManualControls(dynamic) {
    document.querySelectorAll(DYN_DRIVEN.join(",")).forEach((b) => {
      b.disabled = dynamic;
      b.title = dynamic ? "Driven by dynamic control — switch to Default mode to set it" : "";
    });
    $("btn-ctrl-default").classList.toggle("active", !dynamic);
    $("btn-ctrl-dynamic").classList.toggle("active", dynamic);
  }

  const f1 = (v) => (v == null ? "—" : (+v).toFixed(1));
  function showControl(c) {
    if (!c) return;
    App.control = c;
    const dyn = c.mode === "dynamic";
    if (c.mode !== ctrlMode) { lockManualControls(dyn); ctrlMode = c.mode; }
    const cc = $("cur-ctrl");
    cc.textContent = !c.connected ? "—" : `${dyn ? "DYN" : "DEF"} · ${c.track || "—"}`;
    cc.className = "badge " + (!c.connected ? "off" : (c.track === "LOCK" ? "on" : "warn"));
    const d = c.dynamic;
    const link = c.link || {};
    const linkTxt = `link: ${link.dropped ?? 0} dropped, ${link.checksum_errors ?? 0} CRC errors, ` +
      `${link.buffered ?? 0} late, ${link.stalls ?? 0} stalls (max ${link.max_gap_ms ?? 0} ms), ` +
      `${link.stream_restarts ?? 0} stream restarts, ${link.reconnects ?? 0} reconnects, ` +
      `${link.proc_ms ?? "—"} ms/ping`;
    showSliderValues(dyn ? d : null);
    if (dyn && d && d.state) {
      const w = d.applied_window || [];
      const ev = (d.events || []).slice(-1)[0];
      $("dyn-status").textContent =
        `${d.state}${d.search_level != null ? " (step " + d.search_level + ")" : ""}` +
        ` · bottom ${c.bottom_m != null ? c.bottom_m.toFixed(2) + " m" : "—"}` +
        ` · window ${f1(w[0])}–${f1(w[1])} m · gain ${d.gain}` +
        ` · ${d.interval_ms} ms → ${f1(d.rate_hz)} Hz (max ${f1(d.f_max_hz)} Hz)` +
        ` · ${linkTxt}` + (ev ? ` · last event: ${ev.text}` : "");
    } else {
      $("dyn-status").textContent = c.connected
        ? `Default control · own bottom ${c.bottom_m != null ? c.bottom_m.toFixed(2) + " m" : "—"}` +
          ` (${c.track}) · ${linkTxt}`
        : "Sonar not connected.";
    }
  }
  App.on("control_status", showControl);
  /* relative sliders of the Acquisition box (dynamic mode) */
  const ACQ_SLIDERS = [["in-dyn-gain", "dyn_gain_pct"], ["in-dyn-window", "dyn_window_pct"]];

  /* ping rate: Dyn (% of the max for the depth) or Fix (constant Hz) */
  let rateMode = "dynamic";
  const rateVals = { dynamic: 100, fixed: 5 };     // slider value kept per mode
  const rateTxt = () => (rateMode === "fixed"
    ? `SET ${(+$("in-dyn-rate").value).toFixed(1)}` : `${$("in-dyn-rate").value}%`);
  function showRateMode() {
    const fix = rateMode === "fixed";
    $("btn-rate-dyn").classList.toggle("active", !fix);
    $("btn-rate-fix").classList.toggle("active", fix);
    const r = $("in-dyn-rate");
    if (fix) { r.min = 1; r.max = Math.max(2, +(App.config?.dyn_rate_cap_hz ?? 15)); r.step = 0.5; }
    else { r.min = 0; r.max = 100; r.step = 5; }
    r.value = rateVals[rateMode];
    showSliderValues(App.control?.mode === "dynamic" ? App.control.dynamic : null);
  }
  async function setRateMode(mode) {
    rateMode = mode;
    showRateMode();
    await App.api("/api/config", "POST", { dyn_rate_mode: mode });
  }
  $("btn-rate-dyn").onclick = () => setRateMode("dynamic");
  $("btn-rate-fix").onclick = () => setRateMode("fixed");
  $("in-dyn-rate").oninput = (e) => {
    rateVals[rateMode] = +e.target.value;
    showSliderValues(App.control?.mode === "dynamic" ? App.control.dynamic : null);
  };
  $("in-dyn-rate").onchange = (e) => App.api("/api/config", "POST", rateMode === "fixed"
    ? { dyn_rate_fixed_hz: +e.target.value } : { dyn_rate_pct: parseInt(e.target.value, 10) });
  function showSliderValues(d) {
    const v = (id) => $(id).value;
    if (!d || !d.state) {                     /* default mode / no data yet: just the % */
      $("cur-dyn-rate").textContent = rateTxt();
      $("cur-dyn-rate").classList.remove("lim");
      $("cur-dyn-gain").textContent = `${v("in-dyn-gain")}%`;
      $("cur-dyn-window").textContent = `${v("in-dyn-window")}%`;
      return;
    }
    const lim = rateMode === "fixed" && d.rate_limited;
    $("cur-dyn-rate").textContent = `${rateTxt()} · ${f1(d.rate_hz)} Hz · MAX ${f1(d.f_max_hz)}${lim ? " · LIM" : ""}`;
    $("cur-dyn-rate").classList.toggle("lim", lim);
    $("cur-dyn-rate").title = `target ${f1(d.f_target_hz)} Hz · measured ${f1(d.rate_hz)} Hz · ` +
      `MAX = fastest safe rate at this depth (${f1(d.f_max_hz)} Hz)` +
      (lim ? " · LIM: the fixed rate is above MAX here, so it is lowered to MAX" : "");
    const pk = d.peak == null ? "—" : (d.peak >= 255 ? "CLIP" : Math.round(d.peak));
    $("cur-dyn-gain").textContent = `${v("in-dyn-gain")}% · PK ${pk} · TGT ${d.gain_target ?? "—"}`;
    $("cur-dyn-gain").title = `PK = median bottom-echo peak of the last pings (${pk}) · TGT = target ` +
      `(${d.gain_target ?? "—"} counts, 255 = clipped) · receiver gain step ${d.gain}`;
    if (d.window_mode === "column") {
      const w = d.applied_window || [];
      $("cur-dyn-window").textContent = `column · ${f1(w[0])}–${f1(w[1])} m`;
      $("cur-dyn-window").title = "Record mode Column: the window spans the whole water column";
      return;
    }
    $("cur-dyn-window").textContent = `${v("in-dyn-window")}% · ${f1(d.window_len_m)} m · MIN ${f1(d.min_window_m)}`;
    $("cur-dyn-window").title = `current scan window ${f1(d.window_len_m)} m · MIN = narrowest window allowed (${f1(d.min_window_m)} m)`;
  }
  ACQ_SLIDERS.forEach(([id, key]) => {
    $(id).oninput = () => showSliderValues(App.control?.mode === "dynamic" ? App.control.dynamic : null);
    $(id).onchange = (e) => App.api("/api/config", "POST", { [key]: parseInt(e.target.value, 10) });
  });
  /* record mode: narrow bottom window or whole water column */
  function showRecMode(mode) {
    const col = mode === "column";
    $("btn-rec-bottom").classList.toggle("active", !col);
    $("btn-rec-column").classList.toggle("active", col);
    $("in-dyn-window").disabled = col;
  }
  async function setRecMode(mode) {
    showRecMode(mode);
    await App.api("/api/config", "POST", { dyn_window_mode: mode });
    App.log(mode === "column" ? "Dynamic record mode: whole water column."
                              : "Dynamic record mode: window around the bottom.");
  }
  $("btn-rec-bottom").onclick = () => setRecMode("bottom");
  $("btn-rec-column").onclick = () => setRecMode("column");

  let slidersInit = false;
  App.on("_status_applied", (st) => {
    if (!slidersInit && st.config) {
      slidersInit = true;
      ACQ_SLIDERS.forEach(([id, key]) => { if (st.config[key] != null) $(id).value = st.config[key]; });
      rateMode = st.config.dyn_rate_mode === "fixed" ? "fixed" : "dynamic";
      if (st.config.dyn_rate_pct != null) rateVals.dynamic = st.config.dyn_rate_pct;
      if (st.config.dyn_rate_fixed_hz != null) rateVals.fixed = st.config.dyn_rate_fixed_hz;
      showRateMode();
      showRecMode(st.config.dyn_window_mode || "bottom");
    }
    showControl(st.control);
  });

  async function setMode(mode) {
    sMsg(`Switching to ${mode} control…`);
    const res = await App.api("/api/control", "POST", { mode });
    if (res.ok) {
      showControl(res.control);
      sMsg(mode === "dynamic"
        ? "Dynamic control ON: window, gain and ping rate follow our bottom tracking."
        : "Default control: sonar settings handed back (auto mode or saved manual settings).");
    } else sMsg(res.error || "mode change failed", false);
  }
  $("btn-ctrl-default").onclick = () => setMode("default");
  $("btn-ctrl-dynamic").onclick = () => setMode("dynamic");

  const DYN_FIELDS = [
    ["in-dyn-above", "dyn_above_min_m"], ["in-dyn-below", "dyn_below_min_m"],
    ["in-dyn-minwin", "dyn_min_window_m"], ["in-dyn-maxrange", "dyn_max_range_m"],
    ["in-dyn-cap", "dyn_rate_cap_hz"],
    ["in-dyn-minint", "dyn_min_interval_ms"], ["in-det-frac", "det_edge_frac"],
  ];
  function loadDynTuning(c) {
    DYN_FIELDS.forEach(([id, key]) => { if (c[key] != null) $(id).value = c[key]; });
    $("in-det-method").value = c.det_method || "onset";
    $("in-det-frac").disabled = $("in-det-method").value !== "threshold";
  }
  $("in-det-method").onchange = (e) => { $("in-det-frac").disabled = e.target.value !== "threshold"; };
  $("btn-dyn-save").onclick = async () => {
    const body = { det_method: $("in-det-method").value };
    DYN_FIELDS.forEach(([id, key]) => {
      const v = parseFloat($(id).value);
      if (!Number.isNaN(v)) body[key] = v;
    });
    await App.api("/api/config", "POST", body);
    sMsg("Dynamic control tuning saved (applies from the next ping).");
  };
  $("btn-lever").onclick = async () => {
    await App.api("/api/config", "POST", {
      lever_x_m: parseFloat($("in-lever-x").value) || 0,
      lever_y_m: parseFloat($("in-lever-y").value) || 0,
      lever_z_m: parseFloat($("in-lever-z").value) || 0,
    });
    sMsg("Lever arm offsets saved.");
    loadSonarConfig();
  };
  $("btn-waterline-z").onclick = async () => {
    await App.api("/api/config", "POST", {
      waterline_sonar_z_m: parseFloat($("in-waterline-z").value) || 0,
    });
    sMsg("Waterline → sonar offset saved.");
    loadSonarConfig();
  };
  $("in-apply-saved").onchange = async (e) => {
    await App.api("/api/config", "POST", { apply_saved_on_connect: e.target.checked });
    sMsg(e.target.checked ? "Saved settings will be re-applied on connect."
      : "Automatic re-apply on connect disabled.");
  };

  /* ── navigation / sensor drawer ────────────────────── */
  async function loadNav() {
    const c = await App.api("/api/config");
    App.config = c;
    $("cur-gap").textContent = (+c.match_max_gap_s).toFixed(1);
    $("in-gap").value = c.match_max_gap_s;

    const nav = await App.api("/api/nav/config");
    $("cur-navmode").textContent = nav.mode === "sim" ? "simulated"
      : `${nav.protocol.toUpperCase()} ${nav.host}:${nav.port}`;
    $("in-navmode").value = nav.mode === "sim" ? "sim" : "real";
    $("in-navproto").value = nav.protocol;
    $("in-navhost").value = nav.host;
    $("in-navport").value = nav.port;
    updateNavRow();
  }
  function updateNavRow() {
    $("nav-real-row").style.display = $("in-navmode").value === "real" ? "" : "none";
  }
  $("in-navmode").onchange = updateNavRow;

  $("btn-navapply").onclick = async () => {
    const mode = $("in-navmode").value;
    const body = { mode };
    if (mode === "real") {
      body.protocol = $("in-navproto").value;
      body.host = $("in-navhost").value.trim();
      body.port = parseInt($("in-navport").value, 10);
    }
    const res = await App.api("/api/nav/config", "POST", body);
    nMsg(res.ok ? `Navigation source applied: ${res.mode} ${res.protocol || ""} `
      + `${res.host || ""}:${res.port || ""}` : "Nav apply failed", res.ok);
    loadNav();
  };
  $("btn-gap").onclick = async () => {
    await App.api("/api/config", "POST", { match_max_gap_s: parseFloat($("in-gap").value) || 2 });
    nMsg("Match tolerance updated.");
    loadNav();
  };

  /* ── SVS calculator ────────────────────────────────── */
  const PRESET_SAL = { sea: 35, brackish: 15, river: 0, lake: 0, pool: 0.3 };
  let lastSvs = null;

  async function computeSvs() {
    const res = await App.api("/api/svs", "POST", {
      temp_c: parseFloat($("svs-temp").value) || 0,
      salinity_psu: parseFloat($("svs-sal").value) || 0,
      depth_m: parseFloat($("svs-depth").value) || 0,
      water_type: null,   // salinity field is authoritative
    });
    lastSvs = res;
    $("svs-result").innerHTML =
      `${res.speed_ms} m/s <small>${res.formula} — T=${res.temp_c}°C, S=${res.salinity_psu} PSU, D=${res.depth_m} m</small>`;
  }

  $("svs-type").onchange = () => {
    const t = $("svs-type").value;
    if (t in PRESET_SAL) $("svs-sal").value = PRESET_SAL[t];
    computeSvs();
  };
  ["svs-temp", "svs-sal", "svs-depth"].forEach((id) => { $(id).oninput = computeSvs; });

  $("btn-svs").onclick = () => { $("svs-modal").classList.remove("hidden"); computeSvs(); };
  $("btn-close-svs").onclick = () => $("svs-modal").classList.add("hidden");
  $("svs-modal").onclick = (e) => { if (e.target.id === "svs-modal") $("svs-modal").classList.add("hidden"); };

  $("btn-svs-apply").onclick = async () => {
    if (!lastSvs) return;
    $("svs-modal").classList.add("hidden");
    $("in-sos").value = lastSvs.speed_ms;
    await setKey("speed_of_sound", lastSvs.speed_mms);
  };
})();
