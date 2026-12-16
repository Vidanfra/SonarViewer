"""Application configuration with JSON persistence."""
import json
import threading
from pathlib import Path

DEFAULTS = {
    # Navigation input
    "nav_mode": "sim",         # sim | real
    "nav_protocol": "udp",     # udp | tcp (real mode)
    "nav_host": "0.0.0.0",     # bind host (udp) / connect host (tcp)
    "nav_port": 9000,
    # Lever arm: body-frame offset from CRP to sonar transducer face.
    # Sign convention: X forward positive, Y starboard positive, Z down positive.
    # Used (with roll/pitch/heading) to correct horizontal position and compute sonar altitude.
    "lever_x_m": 0.0,   # CRP → sonar, forward positive (m)
    "lever_y_m": 0.0,   # CRP → sonar, starboard positive (m)
    "lever_z_m": 0.0,   # CRP → sonar, down positive (m)
    # Waterline to sonar: static vertical distance from the water surface to the sonar
    # transducer face. Positive = sonar is below the waterline.
    # Used as the depth-measurement offset: depth = sonar_distance + waterline_sonar_z_m
    "waterline_sonar_z_m": 0.0,
    # Ping validity
    "min_confidence": 50,      # % threshold for a ping to be considered valid
    # Nav <-> ping time matching
    "match_max_gap_s": 2.0,    # max nav bracket gap / extrapolation tolerance
    "match_timeout_s": 3.0,    # how long a ping waits for a newer nav fix
    # Depth grid
    "cell_size_m": 2.0,        # max cell size of the interpolation grid
    "grid_method": "linear",   # nearest | linear | cubic | idw
    # Coverage: which grid cells are drawn.
    #   footprint -> only cells inside the ensonified circle of each ping
    #                (radius = sonar range * tan(beam_angle / 2))
    #   distance  -> cells closer than max_interp_dist_m to any sounding
    "coverage_mode": "footprint",
    "beam_angle_deg": 25.0,    # Ping1D full beam width
    "max_interp_dist_m": 10.0, # cells farther than this from any sounding are masked
    "show_rejected": False,    # frontend hint: draw rejected pings on the map
    "palette": "haxby",        # depth colour palette (see depth_grid.PALETTES)
    "scale_min": None,         # fixed depth-scale min (m); None -> auto
    "scale_max": None,         # fixed depth-scale max (m); None -> auto
    "grid_opacity": 0.75,      # grid overlay opacity
    # Data logging
    "log_dir": None,           # directory for datagram CSVs; None -> <root>/logs
    "log_water_column": True,  # include the per-ping profile_data column
    "log_navigation": True,    # include the navigation columns (lat/lon/heading/…)
    # Persistent sonar settings (re-applied on connect). None -> not saved yet.
    "apply_saved_on_connect": True,
    "sonar_speed_of_sound": None,   # mm/s
    "sonar_ping_interval": None,    # ms
    "sonar_gain_setting": None,     # 0-6
    "sonar_mode_auto": None,        # 0/1
    "sonar_scan_start": None,       # mm
    "sonar_scan_length": None,      # mm
    "sonar_ping_enable": None,      # 0/1
    # Acquisition control mode (re-applied on connect)
    #   default -> the sonar's own settings (stock auto mode, or the manual
    #              gain/range set in the drawer); depth = sensor distance
    #              ("sensor" in older configs means the same)
    #   dynamic -> our bottom tracking drives window, gain and ping rate;
    #              depth = our leading-edge detection
    "sonar_control_mode": "default",
    # Own bottom detection (runs in both modes, always logged)
    "det_method": "onset",          # onset (20-80 % edge extrapolated to noise) | threshold
    "det_edge_frac": 0.5,           # threshold method: level as a fraction of (peak - noise)
    "det_blank_m": 0.2,             # ignore echoes closer than this to the transducer (m); ringing is skipped by shape
    "trk_accel": 1.0,               # tracker process noise: bottom range acceleration (m/s^2)
    # Dynamic control
    "dyn_rate_mode": "dynamic",     # dynamic (follows the depth, slider in %) | fixed (constant Hz, capped at the safe max)
    "dyn_rate_pct": 100,            # dynamic: 0 % = 1 Hz, 100 % = max safe rate for the depth
    "dyn_rate_fixed_hz": 5.0,       # fixed: requested constant ping rate (Hz)
    "dyn_rate_cap_hz": 15.0,        # absolute ping-rate cap (Hz)
    "dyn_min_interval_ms": 50,      # never request a shorter ping interval (ms)
    "dyn_multiple_guard_m": 1.0,    # keep previous-ping multiples this far outside the window (m)
    "dyn_window_mode": "bottom",    # record: bottom (narrow dynamic window) | column (transducer -> below the bottom)
    "dyn_window_pct": 50,           # Window slider: margins 0 % = 2 %, 50 % = ~8 %, 100 % = 35 % of depth
    "dyn_above_min_m": 1.5,         # window margin above the bottom, minimum (m)
    "dyn_below_min_m": 2.0,         # window margin below the bottom, minimum (m)
    "dyn_min_window_m": 2.0,        # minimum scan length (raised automatically if the sonar refuses)
    "dyn_max_range_m": 100.0,       # deepest scan end used by the search (m)
    "dyn_gain_pct": 50,             # Gain slider: bottom-echo peak target 0 % = ~20, 50 % = ~135, 100 % = 250 counts
    # Echogram display
    "echo_px_per_ping": 1,          # (legacy) horizontal pixels advanced per ping
    "echo_time_mode": "elapsed",    # elapsed | clock
    "echo_palette": "sonar",        # colour palette: sonar | thermal | viridis | grayscale
    "echo_gain": 1.0,               # display gain (> 1 brightens faint echoes)
    "echo_black_level": 0,          # noise floor subtracted before gain (0–200)
    "echo_res_x": 2,                # horizontal resolution (pixels per ping)
    "echo_res_y": 35,               # (legacy) vertical resolution, now set by the view
    "echo_view": "column",          # column (whole water column) | bottom (follow the bottom)
    "echo_bottom_pct": 25,          # bottom view height, % of the depth
    # XYZ export preferences
    "export_source": "live",        # live | file
    "export_kind": "grid",          # grid | raw
    "export_cell_m": 2.0,
    "export_crs": "utm",            # utm | geographic | epsg
    "export_epsg": 25830,           # used when export_crs == 'epsg'
    "export_depth_sign": "down",    # down (depth) | up (elevation)
}


class AppConfig:
    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._data = dict(DEFAULTS)

    @classmethod
    def load(cls, path: Path) -> "AppConfig":
        cfg = cls(path)
        try:
            if path.exists():
                stored = json.loads(path.read_text(encoding="utf-8"))
                for k in DEFAULTS:
                    if k in stored:
                        cfg._data[k] = stored[k]
        except Exception:
            pass
        return cfg

    def save(self):
        try:
            self._path.write_text(json.dumps(self._data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def to_dict(self) -> dict:
        with self._lock:
            return dict(self._data)

    def update(self, patch: dict) -> list:
        """Apply a partial update. Returns the list of keys that changed."""
        changed = []
        with self._lock:
            for k, v in patch.items():
                if k not in DEFAULTS:
                    continue
                d = DEFAULTS[k]
                if d is not None and v is not None:
                    try:
                        v = (int(float(v)) if type(d) is int else type(d)(v))
                    except (TypeError, ValueError):
                        continue            # ignore malformed values
                elif d is not None and v is None:
                    continue                # field cannot be null
                if self._data.get(k) != v:
                    self._data[k] = v
                    changed.append(k)
        if changed:
            self.save()
        return changed

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        d = object.__getattribute__(self, "_data")
        if name in d:
            return d[name]
        raise AttributeError(name)
