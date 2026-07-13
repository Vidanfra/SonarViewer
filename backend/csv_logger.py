"""CSV datagram logger: one row per sonar ping, merged with interpolated nav."""
import csv
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

COLUMNS = [
    "utc_ping", "utc_nav", "ping_number",
    "distance_mm", "depth_m", "confidence_pct", "transmit_duration_us",
    "scan_start_mm", "scan_length_mm", "gain_setting",
    "lat", "lon", "heading_deg", "course_deg", "speed", "altitude_m",
    "roll_deg", "pitch_deg", "nav_source",
    "match_gap_s", "valid", "reject_reason",
    "profile_data",
]


def _iso(t: float | None) -> str:
    if t is None:
        return ""
    return (datetime.fromtimestamp(t, timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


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
        self.active = False
        self.file: str | None = None
        self.rows = 0

    def start(self, filename: str | None = None, directory: str | None = None) -> dict:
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
            self._writer = csv.writer(self._fh)
            self._writer.writerow(COLUMNS)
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

    def write(self, ping: dict, nav: dict | None, depth_m: float,
              gap_s, valid: bool, reason: str | None):
        with self._lock:
            if not self.active or self._writer is None:
                return
            n = nav or {}
            row = [
                _iso(ping.get("t")), _iso(n.get("t")), ping.get("ping_number"),
                ping.get("distance"), _fmt(round(depth_m, 3)),
                ping.get("confidence"), ping.get("transmit_duration"),
                ping.get("scan_start"), ping.get("scan_length"), ping.get("gain_setting"),
                _fmt(n.get("lat"), 8), _fmt(n.get("lon"), 8),
                _fmt(n.get("heading"), 2), _fmt(n.get("course"), 2),
                _fmt(n.get("speed"), 3), _fmt(n.get("altitude"), 2),
                _fmt(n.get("roll"), 2), _fmt(n.get("pitch"), 2),
                n.get("source") or "",
                _fmt(gap_s, 3), int(bool(valid)), reason or "",
                _fmt_profile(ping.get("profile")),
            ]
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
                    lat = r.get("lat")
                    lon = r.get("lon")
                    if not lat or not lon:
                        continue
                    depth = float(r.get("depth_m") or 0.0)
                    conf = int(float(r.get("confidence_pct") or 0))
                    valid = str(r.get("valid")).strip() in ("1", "True", "true")
                    if valid:
                        valid_n += 1
                    pts.append({"lat": float(lat), "lon": float(lon),
                                "depth": depth, "confidence": conf, "valid": valid})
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

