"""CSV datagram logger: one row per sonar ping, merged with interpolated nav."""
import csv
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

# Raw GNSS fields broadcast by ControlUSV (same names as in the nav JSON).
# Epoch-time fields are written as ISO-8601 UTC, the rest verbatim.
GNSS_COLUMNS = [
    "gnss_utc_epoch", "gnss_timestamp",
    "gnss_lat", "gnss_lon", "gnss_alt", "gnss_ellipsoidal_height", "gnss_geoid_sep",
    "gnss_heading", "gnss_heading_status", "gnss_sog_knots", "gnss_cog",
    "gnss_fix_type", "gnss_h_accuracy", "gnss_v_accuracy",
]
_GNSS_TIME = {"gnss_utc_epoch", "gnss_timestamp"}

COLUMNS = [
    "utc_ping", "utc_nav", "ping_number",
    "distance_mm", "depth_m", "confidence_pct", "transmit_duration_us",
    "scan_start_mm", "scan_length_mm", "gain_setting",
    "sound_speed_mms", "ping_interval_ms",
    # Acquisition control and our own bottom detection (logged in both modes;
    # depth_m comes from distance_mm when depth_source = sensor, from
    # bottom_mm when depth_source = own)
    "ctrl_mode", "depth_source",
    "bottom_mm", "bottom_conf_pct", "bottom_accepted", "bottom_peak", "bottom_sat_n",
    "track_state",
    # CRP navigation state (EKF), interpolated to the ping time
    "utc_state",
    "crp_lat", "crp_lon",
    "heading_deg", "course_deg", "speed",
    "altitude_crp",                 # above MSL
    "ellipsoidal_height_crp",       # above ellipsoid (ETRS89/GRS80, RTK frame)
    "roll_deg", "pitch_deg", "nav_source",
    # Navigation quality / status (nearest nav fix)
    "heading_status", "fix_type", "ins_active", "position_source",
    "h_accuracy_m", "v_accuracy_m",
    # Lever-arm corrected sonar position (reprocessable from crp + lever + attitude)
    "sonar_lat", "sonar_lon",
    # Sonar heights = CRP height minus the NED-Down lever-arm component
    "sonar_altitude",               # above MSL
    "sonar_ellipsoidal_height",     # above ellipsoid
    # Static waterline→sonar offset used for depth (for reprocessing)
    "waterline_sonar_z",
    # Lever arm offsets at recording time (body-frame: X fwd+, Y stbd+, Z down+)
    "lever_x_m", "lever_y_m", "lever_z_m",
    "match_gap_s", "valid", "reject_reason",
    # Raw GNSS receiver values (antenna, not CRP) from the nearest nav fix
    *GNSS_COLUMNS,
    "profile_data",
]

# Category of each column so recording can optionally drop navigation and/or
# the water-column profile. "base" columns are always written.
COLUMN_CATEGORY = {
    "utc_nav": "nav", "utc_state": "nav",
    "crp_lat": "nav", "crp_lon": "nav",
    "heading_deg": "nav", "course_deg": "nav", "speed": "nav",
    "altitude_crp": "nav", "ellipsoidal_height_crp": "nav",
    "roll_deg": "nav", "pitch_deg": "nav", "nav_source": "nav",
    "heading_status": "nav", "fix_type": "nav", "ins_active": "nav",
    "position_source": "nav", "h_accuracy_m": "nav", "v_accuracy_m": "nav",
    "sonar_lat": "nav", "sonar_lon": "nav",
    "sonar_altitude": "nav", "sonar_ellipsoidal_height": "nav",
    "waterline_sonar_z": "nav",
    "lever_x_m": "nav", "lever_y_m": "nav", "lever_z_m": "nav",
    **{c: "nav" for c in GNSS_COLUMNS},
    "profile_data": "profile",
}


def _fmt_any(v):
    """Raw value from the nav JSON: floats trimmed, bools as 0/1, None blank."""
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, float):
        return _fmt(v, 9)
    return "" if v is None else v


def _iso(t: float | None) -> str:
    if t is None:
        return ""
    return (datetime.fromtimestamp(t, timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _num(v) -> float | None:
    try:
        return float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return None


def _fmt(v, nd=6):
    if v is None:
        return ""
    if isinstance(v, float):
        return f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return v


def _fmt_profile(prof) -> str:
    """Serialize the water-column profile (0-255 return strengths, near->far)
    as space-separated integers. Empty string when no profile is present."""
    if not prof:
        return ""
    return " ".join(str(int(v)) for v in prof)


class CsvLogger:
    def __init__(self, log_dir: Path):
        self.log_dir = Path(log_dir)
        self._lock = threading.Lock()
        self._fh = None
        self._writer = None
        self._columns = list(COLUMNS)
        self.active = False
        self.file: str | None = None
        self.rows = 0

    def start(self, filename: str | None = None, directory: str | None = None,
              log_profile: bool = True, log_nav: bool = True) -> dict:
        with self._lock:
            self._close()
            log_dir = Path(directory) if directory else self.log_dir
            try:
                log_dir.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                return {"active": False, "error": f"cannot create {log_dir}: {e}"}
            if not filename:
                filename = "datagram_" + time.strftime("%Y%m%d_%H%M%S") + ".csv"
            if not filename.lower().endswith(".csv"):
                filename += ".csv"
            path = log_dir / Path(filename).name   # strip any directories
            try:
                self._fh = open(path, "w", newline="", encoding="utf-8")
            except Exception as e:
                return {"active": False, "error": f"cannot open {path}: {e}"}
            self._columns = [
                c for c in COLUMNS
                if COLUMN_CATEGORY.get(c) is None
                or (COLUMN_CATEGORY[c] == "nav" and log_nav)
                or (COLUMN_CATEGORY[c] == "profile" and log_profile)
            ]
            self._writer = csv.writer(self._fh)
            self._writer.writerow(self._columns)
            self._fh.flush()
            self.active = True
            self.file = str(path)
            self.rows = 0
            return {"active": True, "file": self.file}

    def stop(self) -> dict:
        with self._lock:
            info = {"active": False, "file": self.file, "rows": self.rows}
            self._close()
            return info

    def _close(self):
        if self._fh:
            try:
                self._fh.flush()
                self._fh.close()
            except Exception:
                pass
        self._fh = None
        self._writer = None
        self.active = False

    def status(self) -> dict:
        with self._lock:
            return {"active": self.active, "file": self.file, "rows": self.rows}

    def write(self, ping: dict, nav: dict | None, depth_m: float | None,
              gap_s, valid: bool, reason: str | None, lever: dict | None = None,
              depth_source: str = "sensor"):
        with self._lock:
            if not self.active or self._writer is None:
                return
            n = nav or {}
            lv = lever or {}
            values = {
                "utc_ping": _iso(ping.get("t")), "utc_nav": _iso(n.get("t")),
                "ping_number": ping.get("ping_number"),
                "distance_mm": ping.get("distance"),
                "depth_m": _fmt(round(depth_m, 3)) if depth_m is not None else "",
                "confidence_pct": ping.get("confidence"),
                "transmit_duration_us": ping.get("transmit_duration"),
                "scan_start_mm": ping.get("scan_start"),
                "scan_length_mm": ping.get("scan_length"),
                "gain_setting": ping.get("gain_setting"),
                "sound_speed_mms": ping.get("sound_speed_mms"),
                "ping_interval_ms": ping.get("ping_interval_ms"),
                "ctrl_mode": ping.get("ctrl_mode") or "default",
                "depth_source": depth_source,
                "bottom_mm": "" if ping.get("bottom_mm") is None else ping.get("bottom_mm"),
                "bottom_conf_pct": ping.get("bottom_conf", ""),
                "bottom_accepted": int(bool(ping.get("bottom_accepted"))),
                "bottom_peak": ping.get("bottom_peak", ""),
                "bottom_sat_n": ping.get("bottom_sat", ""),
                "track_state": ping.get("track") or "",
                "crp_lat": _fmt(n.get("lat"), 8), "crp_lon": _fmt(n.get("lon"), 8),
                "heading_deg": _fmt(n.get("heading"), 2), "course_deg": _fmt(n.get("course"), 2),
                "utc_state": _iso(_num(n.get("state_timestamp"))),
                "speed": _fmt(n.get("speed"), 3), "altitude_crp": _fmt(n.get("altitude"), 3),
                "ellipsoidal_height_crp": _fmt(n.get("ellipsoidal_height"), 3),
                "roll_deg": _fmt(n.get("roll"), 2), "pitch_deg": _fmt(n.get("pitch"), 2),
                "nav_source": n.get("source") or "",
                "heading_status": _fmt_any(n.get("heading_status")),
                "fix_type": _fmt_any(n.get("fix_type")),
                "ins_active": _fmt_any(n.get("ins_active")),
                "position_source": _fmt_any(n.get("position_source")),
                "h_accuracy_m": _fmt(n.get("h_accuracy"), 3),
                "v_accuracy_m": _fmt(n.get("v_accuracy"), 3),
                "sonar_lat": _fmt(lv.get("sonar_lat"), 8),
                "sonar_lon": _fmt(lv.get("sonar_lon"), 8),
                "sonar_altitude": _fmt(lv.get("sonar_altitude"), 3),
                "sonar_ellipsoidal_height": _fmt(lv.get("sonar_ellipsoidal_height"), 3),
                "waterline_sonar_z": _fmt(lv.get("waterline_sonar_z"), 4),
                "lever_x_m": _fmt(lv.get("lever_x_m"), 4),
                "lever_y_m": _fmt(lv.get("lever_y_m"), 4),
                "lever_z_m": _fmt(lv.get("lever_z_m"), 4),
                "match_gap_s": _fmt(gap_s, 3), "valid": int(bool(valid)),
                "reject_reason": reason or "",
                "profile_data": _fmt_profile(ping.get("profile")),
            }
            g = n.get("gnss") or {}
            for c in GNSS_COLUMNS:
                values[c] = (_iso(_num(g.get(c))) if c in _GNSS_TIME
                             else _fmt_any(g.get(c)))
            row = [values.get(c, "") for c in self._columns]
            try:
                self._writer.writerow(row)
                self.rows += 1
                if self.rows % 20 == 0:
                    self._fh.flush()
            except Exception:
                pass


def list_datagrams(directory: Path) -> list:
    """List datagram CSV files in a directory, newest first."""
    directory = Path(directory)
    out = []
    if not directory.exists():
        return out
    for p in directory.glob("*.csv"):
        try:
            st = p.stat()
            out.append({"name": p.name, "path": str(p),
                        "size": st.st_size, "mtime": st.st_mtime})
        except Exception:
            continue
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def load_datagram(path: Path, max_points: int = 20000) -> dict:
    """Read a datagram CSV and return soundings for map display."""
    import csv as _csv
    path = Path(path)
    pts = []
    valid_n = 0
    try:
        with open(path, "r", newline="", encoding="utf-8") as fh:
            reader = _csv.DictReader(fh)
            for r in reader:
                try:
                    # New files: sonar_lat/sonar_lon (lever-arm corrected).
                    # Legacy files: lat/lon (GPS CRP position).
                    lat = r.get("sonar_lat") or r.get("crp_lat") or r.get("lat")
                    lon = r.get("sonar_lon") or r.get("crp_lon") or r.get("lon")
                    if not lat or not lon:
                        continue
                    if not r.get("depth_m"):
                        continue                    # no bottom in this ping
                    depth = float(r["depth_m"])
                    # slant range (transducer -> seabed) for the beam footprint:
                    # the range that produced depth_m (own detection in dynamic
                    # mode); older files without distance_mm fall back to depth
                    dist_mm = (r.get("bottom_mm") if r.get("depth_source") == "own"
                               else r.get("distance_mm"))
                    rng = float(dist_mm) / 1000.0 if dist_mm not in (None, "") else depth
                    # confidence of the range that produced depth_m
                    conf = int(float((r.get("bottom_conf_pct") if r.get("depth_source") == "own"
                                      else r.get("confidence_pct")) or 0))
                    valid = str(r.get("valid")).strip() in ("1", "True", "true")
                    if valid:
                        valid_n += 1
                    pts.append({"lat": float(lat), "lon": float(lon),
                                "depth": depth, "range": round(rng, 3),
                                "confidence": conf, "valid": valid})
                except Exception:
                    continue
    except Exception as e:
        return {"ok": False, "error": str(e)}

    total = len(pts)
    if total > max_points:
        step = total // max_points + 1
        pts = pts[::step]
    return {"ok": True, "name": path.name, "path": str(path), "total": total,
            "valid": valid_n, "points": pts}


def _parse_iso(s: str):
    """Parse an ISO-8601 UTC timestamp back to epoch seconds; None on failure."""
    if not s:
        return None
    try:
        s = s.replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return None


def load_echogram(path: Path, max_pings: int = 200000) -> dict:
    """Read a datagram CSV and return the per-ping water-column profiles for
    echogram playback. Only rows that carry a non-empty `profile_data` column
    are included. Each ping keeps its scan window, sounding, confidence and
    (when available) nav position so the echogram can be tied to the map."""
    import csv as _csv
    path = Path(path)
    pings = []
    try:
        with open(path, "r", newline="", encoding="utf-8") as fh:
            reader = _csv.DictReader(fh)
            if "profile_data" not in (reader.fieldnames or []):
                return {"ok": False, "error": "datagram has no profile_data column",
                        "name": path.name, "path": str(path), "count": 0, "pings": []}
            for r in reader:
                raw = (r.get("profile_data") or "").strip()
                if not raw:
                    continue
                try:
                    prof = [int(x) for x in raw.split()]
                except Exception:
                    continue
                if not prof:
                    continue
                lat = r.get("sonar_lat") or r.get("crp_lat") or r.get("lat")
                lon = r.get("sonar_lon") or r.get("crp_lon") or r.get("lon")
                try:
                    latf = float(lat) if lat else None
                    lonf = float(lon) if lon else None
                except Exception:
                    latf = lonf = None
                pings.append({
                    "t": _parse_iso(r.get("utc_ping")),
                    "scan_start": int(float(r.get("scan_start_mm") or 0)),
                    "scan_length": int(float(r.get("scan_length_mm") or 0)),
                    "distance": int(float(r.get("distance_mm") or 0)),
                    "bottom": int(float(r["bottom_mm"])) if r.get("bottom_mm") else None,
                    "depth_source": r.get("depth_source") or "sensor",
                    "confidence": int(float(r.get("confidence_pct") or 0)),
                    "bottom_conf": int(float(r.get("bottom_conf_pct") or 0)),
                    "lat": latf, "lon": lonf,
                    "valid": str(r.get("valid")).strip() in ("1", "True", "true"),
                    "profile": prof,
                })
                if len(pings) >= max_pings:
                    break
    except Exception as e:
        return {"ok": False, "error": str(e), "name": path.name,
                "path": str(path), "count": 0, "pings": []}

    return {"ok": True, "name": path.name, "path": str(path),
            "count": len(pings), "pings": pings}


