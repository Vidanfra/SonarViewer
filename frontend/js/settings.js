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
  }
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
