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

  const P = buildRows("rows-ping", [
    ["depth",      "Depth",           "big"],
    ["rawdepth",   "  Sonar distance", "muted-val"],
    ["footprint",  "  Beam footprint Ø", "muted-val"],
    ["confidence", "Confidence"],
    ["pulse",      "Pulse length"],
    ["rate",       "Ping rate"],
    ["number",     "Ping #"],
    ["scan",       "Scan window"],
    ["gain",       "Gain"],
    ["sos",        "Speed of sound"],
    ["voltage",    "5V rail"],
    ["temp",       "CPU / PCB temp"],
  ]);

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

    const rawDepth  = p.distance / 1000;                           // sonar distance (no correction)
    const corrDepth = rawDepth + (App.config?.waterline_sonar_z_m || 0);  // depth from surface

    P.depth.textContent    = fmt(corrDepth, 2, " m");              // corrected depth from surface
    P.rawdepth.textContent = fmt(rawDepth,  2, " m");              // raw sonar distance

    // Beam footprint diameter on the seabed: D = 2 · R · tan(θ/2)
    // (R = slant range transducer→seabed, θ = full beam angle). Exact for a
    // flat seabed normal to the beam axis.
    const beam = +(App.config?.beam_angle_deg ?? 25);
    const footD = 2 * rawDepth * Math.tan((beam / 2) * Math.PI / 180);
    P.footprint.previousSibling.textContent = `  Beam footprint Ø @ ${beam}°`;
    P.footprint.textContent = fmt(footD, 2, " m");
    P.confidence.textContent = `${p.confidence} %`;
    P.confidence.className = "pval " + (p.confidence >= (App.config?.min_confidence ?? 50) ? "ok" : "err");
    P.pulse.textContent = `${p.transmit_duration} µs`;
    P.rate.textContent = fmt(times.length / 3, 1, " Hz");
    P.number.textContent = p.ping_number;
    P.scan.textContent = `${(p.scan_start / 1000).toFixed(1)}–${((p.scan_start + p.scan_length) / 1000).toFixed(1)} m`;
    P.gain.textContent = `${p.gain_setting} (${GAINS[p.gain_setting] ?? "?"}×)`;

    document.getElementById("depth-readout").textContent =
      `${corrDepth.toFixed(2)} m  (${p.confidence}%)`; // echogram header: depth from surface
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
