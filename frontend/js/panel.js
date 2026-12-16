/* Right-side live panel: Ping block + Navigation block. */
"use strict";
(() => {
  const GAINS = ["0.6", "1.8", "5.5", "12.9", "30.2", "66.1", "144"];

  function buildRows(containerId, defs) {
    const root = document.getElementById(containerId);
    const out = {};
    for (const [key, label, cls] of defs) {
      const row = document.createElement("div");
      row.className = "prow";
      const l = document.createElement("span");
      l.className = "plabel";
      l.textContent = label;
      const v = document.createElement("span");
      v.className = "pval" + (cls ? " " + cls : "");
      v.textContent = "—";
      row.append(l, v);
      root.appendChild(row);
      out[key] = v;
    }
    return out;
  }

  /* Ping block. Rows 1-3 belong to the ACTIVE control mode (depth source),
     rows 4-5 to the other one, tagged DYN (own detection, dynamic mode) or
     DEF (Ping2's own distance, default mode). Link is always last. */
  const P = buildRows("rows-ping", [
    ["depth",      "Depth",            "big"],
    ["confidence", "Confidence"],
    ["distance",   "Sonar distance"],
    ["odepth",     "Depth",            "muted-val"],
    ["odist",      "Sonar distance",   "muted-val"],
    ["footprint",  "Beam footprint Ø", "muted-val"],
    ["pulse",      "Pulse length"],
    ["rate",       "Ping rate"],
    ["number",     "Ping #"],
    ["scan",       "Scan window"],
    ["gain",       "Gain"],
    ["sos",        "Speed of sound"],
    ["voltage",    "5V rail"],
    ["temp",       "CPU / PCB temp"],
    ["link",       "Link"],
  ]);
  const TAGS = {
    dynamic: '<span class="src-tag dyn" title="Own bottom detection (dynamic mode)">DYN</span>',
    default: '<span class="src-tag def" title="Ping2 firmware distance (default mode)">DEF</span>',
  };
  let tagMode = null;
  function setTags(mode) {                 /* only when the mode changes */
    if (mode === tagMode) return;
    tagMode = mode;
    const other = mode === "dynamic" ? "default" : "dynamic";
    const lbl = (key, text, m) => { P[key].previousSibling.innerHTML = `${text} ${TAGS[m]}`; };
    lbl("depth", "Depth", mode);
    lbl("confidence", "Confidence", mode);
    lbl("distance", "Sonar distance", mode);
    lbl("odepth", "Depth · conf.", other);
    lbl("odist", "Sonar distance", other);
  }

  const N = buildRows("rows-nav", [
    ["lat", "Latitude", "big"],
    ["lon", "Longitude", "big"],
    ["heading", "Heading"],
    ["course", "Course"],
    ["speed", "Speed"],
    ["altitude", "Altitude (MSL)"],
    ["ellh", "Ellipsoidal height"],
    ["rollpitch", "Roll / Pitch"],
    ["source", "Source"],
    ["age", "Fix age"],
    ["offset", "Clock offset"],
  ]);

  const fmt = (v, nd = 2, unit = "") =>
    (v === null || v === undefined || Number.isNaN(v)) ? "—" : `${(+v).toFixed(nd)}${unit}`;

  /* ping messages */
  const times = [];
  let lastNavT = 0;

  App.on("ping", (p) => {
    const now = performance.now();
    times.push(now);
    while (times.length && now - times[0] > 3000) times.shift();

    // active mode = depth source; the other mode is shown for comparison
    const useOwn = p.ctrl_mode === "dynamic";
    setTags(useOwn ? "dynamic" : "default");
    const wl = App.config?.waterline_sonar_z_m || 0;
    const minConf = App.config?.min_confidence ?? 50;
    const own = { range: p.bottom_mm != null ? p.bottom_mm / 1000 : null, conf: p.bottom_conf ?? 0 };
    const sen = { range: p.distance / 1000, conf: p.confidence };
    const act = useOwn ? own : sen, oth = useOwn ? sen : own;
    const depthOf = (r) => (r != null ? r + wl : null);      // depth from surface

    const corrDepth = depthOf(act.range);
    P.depth.textContent = fmt(corrDepth, 2, " m");
    P.confidence.textContent = act.range != null ? `${act.conf} %` : "—";
    P.confidence.className = "pval " + (act.range != null && act.conf >= minConf ? "ok" : "err");
    P.distance.textContent = fmt(act.range, 2, " m");
    P.odepth.innerHTML = oth.range != null
      ? `${fmt(depthOf(oth.range), 2, " m")} · <span class="${oth.conf >= minConf ? "conf-ok" : "conf-bad"}">${oth.conf} %</span>`
      : "—";
    P.odist.textContent = fmt(oth.range, 2, " m");

    // Beam footprint diameter on the seabed: D = 2 · R · tan(θ/2)
    // (R = slant range transducer→seabed, θ = full beam angle). Exact for a
    // flat seabed normal to the beam axis.
    const beam = +(App.config?.beam_angle_deg ?? 25);
    const footD = act.range != null ? 2 * act.range * Math.tan((beam / 2) * Math.PI / 180) : null;
    P.footprint.previousSibling.textContent = `Beam footprint Ø @ ${beam}°`;
    P.footprint.textContent = fmt(footD, 2, " m");
    P.pulse.textContent = `${p.transmit_duration} µs`;
    P.rate.textContent = fmt(times.length / 3, 1, " Hz");
    P.number.textContent = p.ping_number;
    P.scan.textContent = `${(p.scan_start / 1000).toFixed(1)}–${((p.scan_start + p.scan_length) / 1000).toFixed(1)} m`;
    P.gain.textContent = `${p.gain_setting} (${GAINS[p.gain_setting] ?? "?"}×)`;

    if (!App.echoPlayback) document.getElementById("depth-readout").textContent = corrDepth != null
      ? `${corrDepth.toFixed(2)} m  (${act.conf}%)` : "no bottom"; // echogram header: depth from surface
  });

  App.on("control_status", (c) => {
    const l = c.link || {};
    P.link.textContent = `${l.dropped ?? 0} dropped · ${l.checksum_errors ?? 0} CRC · ${l.buffered ?? 0} late`;
    P.link.title = `stalls ${l.stalls ?? 0} (max ${l.max_gap_ms ?? 0} ms) · stream restarts ` +
      `${l.stream_restarts ?? 0} · reconnects ${l.reconnects ?? 0} · ${l.proc_ms ?? "—"} ms/ping`;
    P.link.className = "pval " + ((l.dropped || l.checksum_errors || l.buffered) ? "warn" : "ok");
  });

  App.on("device_status", (m) => {
    const v = m.values || {};
    if (v.speed_of_sound != null) P.sos.textContent = `${(v.speed_of_sound / 1000).toFixed(1)} m/s`;
    if (v.voltage_5 != null) P.voltage.textContent = `${(v.voltage_5 / 1000).toFixed(2)} V`;
    const cpu = v.processor_temperature != null ? (v.processor_temperature / 100).toFixed(1) : "—";
    const pcb = v.pcb_temperature != null ? (v.pcb_temperature / 100).toFixed(1) : "—";
    if (cpu !== "—" || pcb !== "—") P.temp.textContent = `${cpu} / ${pcb} °C`;
  });

  /* nav messages */
  App.on("nav", (n) => {
    lastNavT = Date.now();
    N.lat.textContent = n.lat != null ? n.lat.toFixed(7) + "°" : "no fix";
    N.lon.textContent = n.lon != null ? n.lon.toFixed(7) + "°" : "no fix";
    N.lat.classList.toggle("err", n.lat == null);
    N.lon.classList.toggle("err", n.lon == null);
    N.heading.textContent = fmt(n.heading, 1, "°");
    N.course.textContent = fmt(n.course, 1, "°");
    N.speed.textContent = fmt(n.speed, 2, " m/s");
    N.altitude.textContent = fmt(n.altitude, 2, " m");
    N.ellh.textContent = fmt(n.ellipsoidal_height, 2, " m");   // CRP, ETRS89/GRS80
    N.rollpitch.textContent = `${fmt(n.roll, 1, "°")} / ${fmt(n.pitch, 1, "°")}`;
    N.source.textContent = n.source ?? "—";
    N.offset.textContent = fmt(n.clock_offset, 3, " s");
  });

  setInterval(() => {
    if (!lastNavT) return;
    const age = (Date.now() - lastNavT) / 1000;
    N.age.textContent = age.toFixed(1) + " s";
    N.age.className = "pval " + (age < 3 ? "ok" : "err");
  }, 500);
})();
