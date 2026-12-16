"""SonarViewer backend — FastAPI app, WebSocket hub and REST API.

Run with:  python run.py   (or: uvicorn backend.main:app --host 0.0.0.0 --port 8090)
Env vars:  PING_SIMULATOR=1  auto-connect the built-in sonar simulator
           SONAR_PORT=COM5   auto-connect a real serial port at startup
"""
import asyncio
import math
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

_R_EARTH = 6_371_000.0  # mean Earth radius (m)


def _apply_lever_arm(
    lat: float, lon: float,
    roll_deg: float, pitch_deg: float, heading_deg: float,
    x_b: float, y_b: float, z_b: float,
):
    """Rotate a body-frame lever arm vector to NED and return the corrected
    sonar (lat, lon) and the NED vertical offset (positive = deeper).

    Body-frame convention: X forward+, Y starboard+, Z down+.
    Rotation order: ZYX Euler (heading applied first, then pitch, then roll).
    """
    r = math.radians(roll_deg)
    p = math.radians(pitch_deg)
    h = math.radians(heading_deg)
    cr, sr = math.cos(r), math.sin(r)
    cp, sp = math.cos(p), math.sin(p)
    ch, sh = math.cos(h), math.sin(h)
    # Body → NED rotation matrix (ZYX Euler)
    dN = ch * cp * x_b + (ch * sp * sr - sh * cr) * y_b + (ch * sp * cr + sh * sr) * z_b
    dE = sh * cp * x_b + (sh * sp * sr + ch * cr) * y_b + (sh * sp * cr - ch * sr) * z_b
    dD = -sp * x_b + cp * sr * y_b + cp * cr * z_b
    sonar_lat = lat + math.degrees(dN / _R_EARTH)
    sonar_lon = lon + math.degrees(dE / (_R_EARTH * math.cos(math.radians(lat))))
    return sonar_lat, sonar_lon, dD

from fastapi import Body, FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import AppConfig
from .csv_logger import CsvLogger, list_datagrams, load_datagram, load_echogram
from .depth_grid import PALETTES, DepthGrid, build_xyz_text, compute_export_rows
from .nav_listener import NavManager
from .ping_service import GAIN_VALUES, PingService
from .svs import WATER_PRESETS, sound_speed
from .tile_proxy import LAYERS, TileProxy
from .time_matcher import TimeMatcher

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"

cfg = AppConfig.load(ROOT / "config.json")


def _log_dir() -> Path:
    d = cfg.to_dict().get("log_dir")
    return Path(d) if d else (ROOT / "logs")


# ────────────────────────────────────────────────────────────────────────
# WebSocket hub (thread-safe emit -> async broadcast)
# ────────────────────────────────────────────────────────────────────────
class Hub:
    def __init__(self):
        self.clients: set[WebSocket] = set()
        self._q: asyncio.Queue | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def attach(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._q = asyncio.Queue(maxsize=2000)

    def emit(self, msg: dict):
        """Thread-safe: may be called from any worker thread."""
        loop, q = self._loop, self._q
        if loop is None or q is None:
            return
        def _put():
            if q.full():
                try:
                    q.get_nowait()
                except Exception:
                    pass
            q.put_nowait(msg)
        try:
            loop.call_soon_threadsafe(_put)
        except RuntimeError:
            pass

    async def run(self):
        while True:
            msg = await self._q.get()
            dead = []
            for ws in list(self.clients):
                try:
                    await ws.send_json(msg)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self.clients.discard(ws)


hub = Hub()
grid = DepthGrid(cfg)
csvlog = CsvLogger(ROOT / "logs")
tiles = TileProxy(ROOT / "tiles_cache")

nav = NavManager(hub.emit, lambda fix: _on_nav_fix(fix))
matcher = TimeMatcher(lambda: nav.clock_offset,
                      max_gap_s=cfg.match_max_gap_s,
                      wait_timeout_s=cfg.match_timeout_s)


# ────────────────────────────────────────────────────────────────────────
# Matching pipeline (runs in serial / nav worker threads)
# ────────────────────────────────────────────────────────────────────────
def _handle_matches(results):
    for ping, navi, gap, reason in results:
        # Depth source follows the control mode: the sensor's distance in
        # Default mode, our leading-edge detection in dynamic mode (the
        # sensor's own distance is not reliable inside our narrow window).
        # Both are always logged.
        own = ping.get("ctrl_mode") == "dynamic"
        if own:
            bmm = ping.get("bottom_mm")
            range_m = bmm / 1000.0 if bmm is not None else None
            conf = int(ping.get("bottom_conf") or 0)
        else:
            range_m = ping["distance"] / 1000.0      # transducer -> seabed (slant range)
            conf = ping.get("confidence", 0)
        conf_ok = conf >= cfg.min_confidence
        if reason is None and range_m is None:
            reason = "no_bottom"
        valid = reason is None and navi is not None and conf_ok
        rreason = reason if reason else (None if conf_ok else "low_confidence")

        c = cfg.to_dict()
        x_b = float(c.get("lever_x_m") or 0.0)
        y_b = float(c.get("lever_y_m") or 0.0)
        z_b = float(c.get("lever_z_m") or 0.0)
        wl_z = float(c.get("waterline_sonar_z_m") or 0.0)

        if navi is not None:
            sonar_lat, sonar_lon, dD = _apply_lever_arm(
                navi["lat"], navi["lon"],
                float(navi.get("roll") or 0.0),
                float(navi.get("pitch") or 0.0),
                float(navi.get("heading") or 0.0),
                x_b, y_b, z_b,
            )
            # Sonar heights = CRP height minus the NED-Down lever-arm offset
            # (heights are up-positive; dD is down-positive).
            #   sonar_altitude           -> above MSL      (from state_altitude)
            #   sonar_ellipsoidal_height -> above ellipsoid (from state_ellipsoidal_height)
            alt_crp = navi.get("altitude")
            sonar_altitude = (float(alt_crp) - dD) if alt_crp is not None else None
            ellh_crp = navi.get("ellipsoidal_height")
            sonar_ellh = (float(ellh_crp) - dD) if ellh_crp is not None else None
        else:
            sonar_lat, sonar_lon, dD = None, None, z_b
            sonar_altitude = None
            sonar_ellh = None

        # Depth from surface = sonar range + static waterline→sonar offset.
        # The lever-arm Z (dD) is NOT used for depth; it is used only for sonar altitude.
        depth = range_m + wl_z if range_m is not None else None

        lever = {
            "sonar_lat": sonar_lat, "sonar_lon": sonar_lon,
            "sonar_altitude": sonar_altitude,
            "sonar_ellipsoidal_height": sonar_ellh,
            "waterline_sonar_z": wl_z,
            "lever_x_m": x_b, "lever_y_m": y_b, "lever_z_m": z_b,
        }

        if navi is not None and reason is None:
            # use lever-arm corrected horizontal position for the depth grid
            grid.add_point(sonar_lat, sonar_lon, depth, conf, range_m)

        csvlog.write(ping, navi, depth, gap, valid, rreason, lever=lever,
                     depth_source="own" if own else "sensor")

        hub.emit({
            "type": "match",
            "t": ping["t"],
            "ping_number": ping.get("ping_number"),
            "depth": round(depth, 3) if depth is not None else None,
            "range": round(range_m, 3) if range_m is not None else None,
            "depth_source": "own" if own else "sensor",
            "confidence": conf,
            "valid": valid,
            "reason": rreason,
            "lat": sonar_lat,   # lever-arm corrected sonar position
            "lon": sonar_lon,
            "crp_lat": navi.get("lat") if navi else None,
            "crp_lon": navi.get("lon") if navi else None,
        })


def _on_ping_emit(msg: dict):
    hub.emit(msg)
    t = msg.get("type")
    if t == "ping":
        try:
            _handle_matches(matcher.add_ping(msg))
        except Exception:
            pass
    elif t == "status":
        s = msg.get("serial", {})
        if s.get("connected") and not _conn_state["applied"]:
            _conn_state["applied"] = True
            threading.Thread(target=_apply_saved_settings, daemon=True).start()
        elif not s.get("connected"):
            _conn_state["applied"] = False


def _on_nav_fix(fix: dict):
    try:
        _handle_matches(matcher.add_fix(fix))
    except Exception:
        pass


ping_service = PingService(_on_ping_emit, cfg.to_dict)
ping_service.set_control_mode(cfg.to_dict().get("sonar_control_mode", "default"))

# saved-settings apply-on-connect bookkeeping
_conn_state = {"applied": False}

# map of sonar setting key -> config persistence key
SONAR_SAVE_MAP = {
    "speed_of_sound": "sonar_speed_of_sound",
    "ping_interval": "sonar_ping_interval",
    "gain_setting": "sonar_gain_setting",
    "mode_auto": "sonar_mode_auto",
    "ping_enable": "sonar_ping_enable",
}


def _persist_sonar_setting(key: str, value):
    """Store a successfully-applied sonar setting so it survives restarts."""
    if key == "range" and isinstance(value, dict):
        cfg.update({"sonar_scan_start": int(value["scan_start"]),
                    "sonar_scan_length": int(value["scan_length"])})
    elif key in SONAR_SAVE_MAP:
        try:
            cfg.update({SONAR_SAVE_MAP[key]: int(value)})
        except (TypeError, ValueError):
            pass


def _apply_saved_settings():
    """Re-apply persisted sonar settings after a (re)connection."""
    c = cfg.to_dict()
    if not c.get("apply_saved_on_connect", True):
        return
    time.sleep(0.5)   # let the device settle after initialize()
    if c.get("sonar_control_mode") == "dynamic":
        # window, gain, interval and mode_auto belong to the dynamic controller
        if c.get("sonar_speed_of_sound") is not None:
            ping_service.command("set", key="speed_of_sound",
                                 value=int(c["sonar_speed_of_sound"]))
        ping_service.command("set", key="ping_enable", value=1)
        hub.emit(_status())
        return
    _apply_default_settings(c)
    hub.emit(_status())


def _apply_default_settings(c: dict):
    """Default control mode: the device's own auto mode, or the manual
    gain/range saved from the drawer, plus the saved interval."""
    auto = c.get("sonar_mode_auto")
    if auto is None:
        auto = 1                     # never saved: stock auto mode
    ping_service.command("set", key="mode_auto", value=int(auto))
    if not auto:  # gain/range only meaningful in manual mode
        if c.get("sonar_gain_setting") is not None:
            ping_service.command("set", key="gain_setting",
                                 value=int(c["sonar_gain_setting"]))
        if c.get("sonar_scan_start") is not None and c.get("sonar_scan_length") is not None:
            ping_service.command("set", key="range",
                                 value={"scan_start": int(c["sonar_scan_start"]),
                                        "scan_length": int(c["sonar_scan_length"])})
    if c.get("sonar_speed_of_sound") is not None:
        ping_service.command("set", key="speed_of_sound",
                             value=int(c["sonar_speed_of_sound"]))
    # never saved -> factory 100 ms (undoes the dynamic controller's interval)
    ping_service.command("set", key="ping_interval",
                         value=int(c.get("sonar_ping_interval") or 100))
    if c.get("sonar_ping_enable") is not None:
        ping_service.command("set", key="ping_enable",
                             value=int(c["sonar_ping_enable"]))


# ────────────────────────────────────────────────────────────────────────
# App
# ────────────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    hub.attach(asyncio.get_running_loop())
    broadcaster = asyncio.create_task(hub.run())

    c = cfg.to_dict()
    nav.start(mode=c.get("nav_mode", "sim"),
              protocol=c.get("nav_protocol", "udp"),
              host=c.get("nav_host", "0.0.0.0"),
              port=int(c.get("nav_port", 9000)))

    auto_port = os.environ.get("SONAR_PORT")
    if os.environ.get("PING_SIMULATOR") == "1":
        auto_port = "SIM"
    if auto_port:
        ping_service.connect(auto_port, int(os.environ.get("SONAR_BAUD", "115200")))

    yield

    ping_service.disconnect()
    nav.stop()
    csvlog.stop()
    tiles.close()
    broadcaster.cancel()


app = FastAPI(title="SonarViewer", lifespan=lifespan)


def _status() -> dict:
    return {
        "type": "status",
        "serial": {"connected": ping_service.connected,
                   "port": ping_service.port,
                   "baud": ping_service.baud,
                   "info": ping_service.info,
                   "simulator": (ping_service.port or "").upper() == "SIM"},
        "control": ping_service.control_status(),
        "nav": nav.stats(),
        "recording": csvlog.status(),
        "config": cfg.to_dict(),
    }


# -- websocket -------------------------------------------------------------
@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    hub.clients.add(ws)
    try:
        await ws.send_json(_status())
        while True:
            await ws.receive_text()   # keepalive; content ignored
    except WebSocketDisconnect:
        pass
    except Exception:
        pass
    finally:
        hub.clients.discard(ws)


# -- pages / static ----------------------------------------------------------
@app.get("/")
def index():
    return FileResponse(FRONTEND / "index.html")


app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


# -- connection ---------------------------------------------------------------
@app.get("/api/ports")
def api_ports():
    ports = [{"device": "SIM", "description": "Built-in sonar simulator"}]
    try:
        from serial.tools import list_ports
        # include_links: udev symlinks such as /dev/sonar (stable across re-plugs)
        for p in list_ports.comports(include_links=True):
            ports.append({"device": p.device, "description": p.description or ""})
    except Exception:
        pass
    return {"ports": ports}


@app.post("/api/connect")
def api_connect(payload: dict = Body(...)):
    port = str(payload.get("port", "")).strip()
    if not port:
        return JSONResponse({"ok": False, "error": "port required"}, status_code=400)
    try:
        baud = int(payload.get("baud", 115200))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "invalid baud"}, status_code=400)
    return ping_service.connect(port, baud)


@app.post("/api/disconnect")
def api_disconnect():
    ping_service.disconnect()
    hub.emit(_status())
    return {"ok": True}


@app.get("/api/status")
def api_status():
    return _status()


# -- sonar settings ---------------------------------------------------------------
@app.get("/api/settings")
def api_settings_get():
    res = ping_service.read_all_settings()
    res["gain_values"] = GAIN_VALUES
    return res


@app.post("/api/settings")
def api_settings_set(payload: dict = Body(...)):
    key = payload.get("key")
    value = payload.get("value")
    allowed = {"speed_of_sound", "ping_interval", "gain_setting",
               "mode_auto", "ping_enable", "range"}
    if key not in allowed:
        return JSONResponse({"ok": False, "error": f"unknown setting '{key}'"},
                            status_code=400)
    res = ping_service.command("set", key=key, value=value)
    if res.get("ok"):
        _persist_sonar_setting(key, value)
    return res


@app.post("/api/settings/factory")
def api_settings_factory():
    ping_service.set_control_mode("default")
    cfg.update({"sonar_control_mode": "default"})
    res = ping_service.command("factory")
    if res.get("ok"):
        cfg.update({
            "sonar_mode_auto": 1,
            "sonar_speed_of_sound": 1_500_000,
            "sonar_ping_interval": 100,
            "sonar_ping_enable": 1,
            "sonar_gain_setting": None,
            "sonar_scan_start": None,
            "sonar_scan_length": None,
        })
    return res


# -- acquisition control mode ---------------------------------------------------
@app.get("/api/control")
def api_control_get():
    return ping_service.control_status()


@app.post("/api/control")
def api_control_set(payload: dict = Body(...)):
    """Switch the control mode: {"mode": "default" | "dynamic"}
    ("sensor", the old name of default, is still accepted)."""
    mode = payload.get("mode")
    if mode == "sensor":
        mode = "default"
    if mode not in ("default", "dynamic"):
        return JSONResponse({"ok": False, "error": "mode must be 'default' or 'dynamic'"},
                            status_code=400)
    prev = ping_service.control_mode
    cfg.update({"sonar_control_mode": mode})
    res = ping_service.set_control_mode(mode)
    if mode == "default" and prev == "dynamic" and ping_service.connected:
        # hand the sonar back: stock auto mode (or the saved manual settings)
        # and the saved ping interval
        threading.Thread(target=_apply_default_settings, args=(cfg.to_dict(),),
                         daemon=True).start()
    hub.emit(_status())
    return {**res, "control": ping_service.control_status()}


# -- SVS calculator ---------------------------------------------------------------
@app.post("/api/svs")
def api_svs(payload: dict = Body(...)):
    try:
        return sound_speed(
            temp_c=float(payload.get("temp_c", 15.0)),
            salinity_psu=float(payload.get("salinity_psu") or 0.0),
            depth_m=float(payload.get("depth_m") or 0.0),
            water_type=payload.get("water_type"),
        )
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.get("/api/svs/presets")
def api_svs_presets():
    return WATER_PRESETS


# -- app config ---------------------------------------------------------------
@app.get("/api/config")
def api_config_get():
    return cfg.to_dict()


@app.post("/api/config")
def api_config_set(payload: dict = Body(...)):
    changed = cfg.update(payload)
    grid_keys = {"cell_size_m", "grid_method", "min_confidence", "max_interp_dist_m",
                 "coverage_mode", "beam_angle_deg",
                 "palette", "scale_min", "scale_max"}
    if grid_keys & set(changed):
        grid.mark_dirty()
    if {"match_max_gap_s", "match_timeout_s"} & set(changed):
        matcher.set_tolerances(cfg.match_max_gap_s, cfg.match_timeout_s)
    if {"nav_mode", "nav_protocol", "nav_host", "nav_port"} & set(changed):
        c = cfg.to_dict()
        nav.start(mode=c["nav_mode"], protocol=c["nav_protocol"],
                  host=c["nav_host"], port=int(c["nav_port"]))
    hub.emit(_status())
    return {"ok": True, "changed": changed, "config": cfg.to_dict()}


# -- navigation source --------------------------------------------------------
@app.get("/api/nav/config")
def api_nav_config():
    return nav.config()


@app.post("/api/nav/config")
def api_nav_config_set(payload: dict = Body(...)):
    patch = {}
    if "mode" in payload:
        patch["nav_mode"] = "sim" if payload["mode"] == "sim" else "real"
    if "protocol" in payload:
        patch["nav_protocol"] = "tcp" if payload["protocol"] == "tcp" else "udp"
    if "host" in payload:
        patch["nav_host"] = str(payload["host"]).strip() or "0.0.0.0"
    if "port" in payload:
        try:
            patch["nav_port"] = int(payload["port"])
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "invalid port"}, status_code=400)
    cfg.update(patch)
    c = cfg.to_dict()
    res = nav.start(mode=c["nav_mode"], protocol=c["nav_protocol"],
                    host=c["nav_host"], port=int(c["nav_port"]))
    hub.emit(_status())
    return {"ok": True, **res, "config": nav.config()}


# -- recording ---------------------------------------------------------------
@app.post("/api/record/start")
def api_record_start(payload: dict = Body(default={})):
    c = cfg.to_dict()
    directory = payload.get("directory") or c.get("log_dir")
    log_profile = bool(payload.get("log_water_column", c.get("log_water_column", True)))
    log_nav = bool(payload.get("log_navigation", c.get("log_navigation", True)))
    cfg.update({"log_water_column": log_profile, "log_navigation": log_nav})
    return csvlog.start(payload.get("filename"), directory,
                        log_profile=log_profile, log_nav=log_nav)


@app.post("/api/record/stop")
def api_record_stop():
    return csvlog.stop()


# -- native file/folder pickers (desktop, localhost only) --------------------
def _native_dialog(kind: str, initialdir: str | None):
    """Open a native OS file/folder dialog and return the chosen path (or None).
    Runs a short-lived hidden Tk root in the calling worker thread."""
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    try:
        root.attributes("-topmost", True)
        if kind == "folder":
            p = filedialog.askdirectory(parent=root, initialdir=initialdir or None,
                                        title="Select save folder")
        else:
            p = filedialog.askopenfilename(
                parent=root, initialdir=initialdir or None,
                title="Select datagram CSV",
                filetypes=[("CSV datagrams", "*.csv"), ("All files", "*.*")])
    finally:
        try:
            root.destroy()
        except Exception:
            pass
    return p or None


@app.post("/api/browse/folder")
def api_browse_folder(payload: dict = Body(default={})):
    init = payload.get("initial") or cfg.to_dict().get("log_dir") or str(_log_dir())
    try:
        return {"ok": True, "path": _native_dialog("folder", init)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


@app.post("/api/browse/file")
def api_browse_file(payload: dict = Body(default={})):
    init = payload.get("initial") or str(_log_dir())
    try:
        return {"ok": True, "path": _native_dialog("file", init)}
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=500)


# -- datagrams (previous logs) -----------------------------------------------
@app.get("/api/datagrams")
def api_datagrams(dir: str | None = None):
    directory = Path(dir) if dir else _log_dir()
    return {"dir": str(directory), "files": list_datagrams(directory)}


@app.post("/api/datagrams/load")
def api_datagrams_load(payload: dict = Body(...)):
    p = payload.get("path")
    if not p:
        name = payload.get("name")
        if not name:
            return JSONResponse({"ok": False, "error": "path or name required"},
                                status_code=400)
        p = _log_dir() / Path(name).name
    try:
        max_points = int(payload.get("max_points", 6000))
    except (TypeError, ValueError):
        max_points = 6000
    return load_datagram(Path(p), max_points=max_points)


@app.post("/api/datagrams/echogram")
def api_datagrams_echogram(payload: dict = Body(...)):
    """Return per-ping water-column profiles from a datagram for echogram
    playback (rows must contain the profile_data column)."""
    p = payload.get("path")
    if not p:
        name = payload.get("name")
        if not name:
            return JSONResponse({"ok": False, "error": "path or name required"},
                                status_code=400)
        p = _log_dir() / Path(name).name
    path = Path(p)
    if not path.exists():
        return JSONResponse({"ok": False, "error": f"file not found: {path}"},
                            status_code=404)
    return load_echogram(path)


# -- XYZ export ---------------------------------------------------------------
@app.get("/api/export/xyz")
def api_export_xyz(source: str = "live", name: str | None = None,
                   fpath: str | None = None,
                   kind: str = "grid", cell: float | None = None,
                   crs: str = "utm", epsg: int = 25830, depth_sign: str = "down"):
    """Export soundings to XYZ. source=live uses the accumulating survey grid;
    source=file exports a specific previously-logged datagram CSV (by full
    `fpath`, or by `name` resolved against the current log folder)."""
    import numpy as np

    # persist the chosen export preferences
    cfg.update({"export_source": source, "export_kind": kind,
                "export_cell_m": float(cell) if cell else cfg.to_dict()["export_cell_m"],
                "export_crs": crs, "export_epsg": int(epsg),
                "export_depth_sign": depth_sign})
    c = cfg.to_dict()

    if source == "file":
        if fpath:
            path = Path(fpath)
        elif name:
            path = _log_dir() / Path(name).name
        else:
            return JSONResponse({"ok": False, "error": "datagram path/name required"},
                                status_code=400)
        if not path.exists():
            return JSONResponse({"ok": False, "error": f"file not found: {path}"},
                                status_code=404)
        data = load_datagram(path, max_points=10_000_000)
        if not data.get("ok"):
            return JSONResponse({"ok": False, "error": data.get("error", "load failed")},
                                status_code=404)
        pts = [p for p in data["points"] if p.get("valid")]
        if not pts:
            return JSONResponse({"ok": False, "error": "no valid soundings in datagram"},
                                status_code=404)
        lat = np.array([p["lat"] for p in pts], dtype=float)
        lon = np.array([p["lon"] for p in pts], dtype=float)
        depth = np.array([p["depth"] for p in pts], dtype=float)
        conf = np.array([p["confidence"] for p in pts], dtype=float)
        rng = np.array([p.get("range", p["depth"]) for p in pts], dtype=float)
        elat, elon, edepth = compute_export_rows(lat, lon, depth, conf, c, kind, cell,
                                                 ranges=rng)
        src_label = f"datagram file: {path.name} ({len(pts)} valid soundings)"
        # name the export after the source datagram, not the current time
        fname = f"{path.stem}_{kind}.xyz"
    else:
        elat, elon, edepth = grid.export_rows(kind=kind, cell=cell)
        src_label = "live survey"
        fname = f"survey_{kind}_{time.strftime('%Y%m%d_%H%M%S')}.xyz"

    text = build_xyz_text(elat, elon, edepth, c, kind, crs, int(epsg),
                          depth_sign, source_label=src_label)
    if not text.strip():
        return JSONResponse({"ok": False, "error": "no soundings to export"},
                            status_code=404)
    return Response(content=text, media_type="text/plain",
                    headers={"Content-Disposition": f'attachment; filename="{fname}"'})


# -- map data ---------------------------------------------------------------
@app.get("/api/track")
def api_track():
    return {"track": nav.get_track()}


@app.get("/api/grid/meta")
def api_grid_meta():
    return grid.meta()


@app.get("/api/grid.png")
def api_grid_png():
    png = grid.png()
    if png is None:
        return Response(status_code=404)
    return Response(content=png, media_type="image/png",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/grid/clear")
def api_grid_clear():
    grid.clear()
    return {"ok": True}


# -- tiles ---------------------------------------------------------------
@app.get("/tiles/{layer}/{z}/{x}/{y}.png")
def api_tile(layer: str, z: int, x: int, y: int):
    data, src = tiles.get(layer, z, x, y)
    if data is None:
        return Response(status_code=404)
    return Response(content=data, media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400",
                             "X-Tile-Source": src})


@app.get("/api/tile_layers")
def api_tile_layers():
    return {k: {"max_zoom": v["max_zoom"]} for k, v in LAYERS.items()}


@app.get("/api/palettes")
def api_palettes():
    """Palette definitions as CSS-ready stops (position 0..1 + rgb)."""
    return {name: [{"pos": p, "rgb": list(rgb)} for p, rgb in stops]
            for name, stops in PALETTES.items()}
