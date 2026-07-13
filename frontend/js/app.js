/* SonarViewer core: pub-sub, WebSocket client, connection bar, recording. */
"use strict";

window.App = {
  handlers: {},
  on(type, fn) { (this.handlers[type] ||= []).push(fn); },
  emit(type, msg) { (this.handlers[type] || []).forEach(f => { try { f(msg); } catch (e) { console.error(e); } }); },

  status: null,
  config: null,

  async api(path, method = "GET", body) {
    const r = await fetch(path, {
      method,
      headers: { "Content-Type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    });
    return r.json();
  },

  log(msg, err = false) {
    const el = document.getElementById("statusline");
    el.textContent = `[${new Date().toLocaleTimeString()}] ${msg}`;
    el.classList.toggle("err", !!err);
  },

  /* ── WebSocket ─────────────────────────────────────── */
  connectWS() {
    const ws = new WebSocket(`ws://${location.host}/ws`);
    ws.onopen = () => App.log("Connected to server.");
    ws.onmessage = (e) => {
      const m = JSON.parse(e.data);
      App.emit(m.type, m);
    };
    ws.onclose = () => {
      App.log("Server connection lost - retrying...", true);
      setTimeout(() => App.connectWS(), 1500);
    };
  },

  /* ── connection bar ─────────────────────────────────── */
  async refreshPorts() {
    const sel = document.getElementById("port-select");
    const prev = sel.value;
    const data = await App.api("/api/ports");
    sel.innerHTML = "";
    for (const p of data.ports) {
      const o = document.createElement("option");
      o.value = p.device;
      o.textContent = p.device + (p.description ? ` — ${p.description}` : "");
      sel.appendChild(o);
    }
    if ([...sel.options].some(o => o.value === prev)) sel.value = prev;
  },

  async toggleConnect() {
    const connected = App.status?.serial?.connected;
    if (connected) {
      await App.api("/api/disconnect", "POST");
      App.log("Sonar disconnected.");
    } else {
      const port = document.getElementById("port-select").value;
      const baud = parseInt(document.getElementById("baud-select").value, 10);
      if (!port) { App.log("Select a serial port first.", true); return; }
      App.log(`Connecting to ${port} @ ${baud}...`);
      await App.api("/api/connect", "POST", { port, baud });
    }
  },

  async toggleRecord() {
    const rec = App.status?.recording?.active;
    if (rec) {
      const res = await App.api("/api/record/stop", "POST");
      App.log(`Recording stopped: ${res.file || ""} (${res.rows} rows)`);
    } else {
      const dirEl = document.getElementById("in-logdir");
      const nameEl = document.getElementById("in-logname");
      const body = {};
      if (dirEl && dirEl.value.trim()) body.directory = dirEl.value.trim();
      if (nameEl && nameEl.value.trim()) body.filename = nameEl.value.trim();
      const wcEl = document.getElementById("log-watercol");
      const nvEl = document.getElementById("log-nav");
      if (wcEl) body.log_water_column = wcEl.checked;
      if (nvEl) body.log_navigation = nvEl.checked;
      const res = await App.api("/api/record/start", "POST", body);
      if (res.active) App.log(`Recording to ${res.file}`);
      else App.log(`Record failed: ${res.error || "unknown"}`, true);
    }
    App.pollStatus();
  },

  applyStatus(st) {
    App.status = st;
    if (st.config) App.config = st.config;

    const cs = document.getElementById("conn-state");
    const s = st.serial || {};
    if (s.connected) {
      cs.textContent = s.simulator ? "SIMULATOR" : `${s.port} @ ${s.baud}`;
      cs.className = "badge on";
      document.getElementById("btn-connect").textContent = "Disconnect";
    } else {
      cs.textContent = s.error ? "sonar error" : "sonar off";
      cs.className = s.error ? "badge err" : "badge off";
      cs.title = s.error || "";
      document.getElementById("btn-connect").textContent = "Connect";
      if (s.error) App.log(s.error, true);
    }

    const ns = document.getElementById("nav-state");
    const n = st.nav || {};
    const nm = document.getElementById("nav-mode");
    if (n.mode && nm && document.activeElement !== nm) nm.value = (n.mode === "sim") ? "sim" : "real";
    if (n.error) { ns.textContent = "nav error"; ns.className = "badge err"; ns.title = n.error; }
    else if (n.rate_hz > 0 && n.last_rx_age_s !== null && n.last_rx_age_s < 5) {
      ns.textContent = `nav ${n.rate_hz} Hz${n.has_position ? "" : " (no fix)"}`;
      ns.className = n.has_position ? "badge on" : "badge err";
      ns.title = n.detail || "";
    } else {
      ns.textContent = `nav ${n.mode || "off"} —`;
      ns.className = "badge off";
      ns.title = n.detail || "";
    }

    const rb = document.getElementById("btn-record");
    const ri = document.getElementById("rec-info");
    const r = st.recording || {};
    rb.classList.toggle("recording", !!r.active);
    rb.innerHTML = r.active ? "&#9632; Stop" : "&#9679; Record";
    const short = r.active ? `${(r.file || "").split(/[\\/]/).pop()} — ${r.rows} rows` : "";
    ri.textContent = short;
    const rb2 = document.getElementById("btn-record2");
    if (rb2) {
      rb2.classList.toggle("recording", !!r.active);
      rb2.innerHTML = r.active ? "&#9632; Stop recording" : "&#9679; Start recording";
    }
    const li = document.getElementById("log-info");
    if (li) li.textContent = r.active ? `Recording → ${r.file} (${r.rows} rows)` : (r.file ? `Last: ${r.file}` : "");

    App.emit("_status_applied", st);
  },

  async pollStatus() {
    try { App.applyStatus(await App.api("/api/status")); } catch (e) { /* server down */ }
  },

  start() {
    App.on("status", (m) => App.applyStatus({ ...(App.status || {}), ...m }));
    document.getElementById("btn-ports").onclick = () => App.refreshPorts();
    document.getElementById("btn-connect").onclick = () => App.toggleConnect();
    document.getElementById("btn-record").onclick = () => App.toggleRecord();
    const rec2 = document.getElementById("btn-record2");
    if (rec2) rec2.onclick = () => App.toggleRecord();

    document.getElementById("nav-mode").onchange = async (e) => {
      const res = await App.api("/api/nav/config", "POST", { mode: e.target.value });
      App.log(`Navigation source: ${e.target.value === "sim" ? "simulated" : "real input"} `
        + `(${res.protocol || ""} ${res.host || ""}:${res.port || ""})`);
      App.pollStatus();
    };

    document.getElementById("btn-expand-sonar").onclick = () =>
      document.getElementById("left-col").classList.toggle("max-sonar");
    document.getElementById("btn-expand-map").onclick = () =>
      document.getElementById("left-col").classList.toggle("max-map");

    App.refreshPorts();
    App.connectWS();
    App.pollStatus();
    setInterval(() => App.pollStatus(), 5000);
  },
};

window.addEventListener("load", () => App.start());
