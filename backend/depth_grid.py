"""Bathymetric depth grid.

Collects matched soundings (lat, lon, depth, confidence), projects them to a
local metric frame, bins them into cells, interpolates onto a regular grid
(nearest / linear Delaunay / cubic Clough-Tocher / IDW) and renders a
geo-referenced RGBA PNG for a Leaflet imageOverlay.

Coverage (which cells are drawn), selected by `coverage_mode`:
  footprint -> only cells inside the ensonified footprint of a ping. The Ping1D
               is a single conical beam, so a ping at slant range R covers a
               circle of radius R * tan(beam_angle / 2) on the seabed (2.2 m at
               10 m for the 25 deg beam). The map then shows exactly the
               surveyed area.
  distance  -> cells closer than `max_interp_dist_m` to any sounding (legacy).
"""
import io
import math
import threading
import time

import numpy as np
from PIL import Image
from scipy.interpolate import griddata
from scipy.spatial import cKDTree

# ── colour palettes (position 0..1 -> RGB). 0 = shallow, 1 = deep. ──────────
PALETTES = {
    "haxby": [  # classic bathymetric (blue deep -> red/tan shallow), reversed for shallow=warm
        (0.00, (215, 48, 39)), (0.20, (252, 141, 89)), (0.40, (254, 224, 144)),
        (0.55, (170, 220, 160)), (0.75, (100, 180, 220)), (1.00, (37, 60, 150)),
    ],
    "rdylbu": [
        (0.00, (215, 48, 39)), (0.25, (252, 141, 89)), (0.50, (254, 224, 144)),
        (0.75, (145, 191, 219)), (1.00, (69, 117, 180)),
    ],
    "viridis": [
        (0.00, (253, 231, 37)), (0.25, (94, 201, 98)), (0.50, (33, 145, 140)),
        (0.75, (59, 82, 139)), (1.00, (68, 1, 84)),
    ],
    "jet": [
        (0.00, (128, 0, 0)), (0.25, (255, 128, 0)), (0.50, (128, 255, 128)),
        (0.75, (0, 128, 255)), (1.00, (0, 0, 128)),
    ],
    "grayscale": [
        (0.00, (235, 235, 235)), (1.00, (25, 25, 25)),
    ],
    "ocean": [
        (0.00, (200, 240, 255)), (0.35, (80, 190, 230)), (0.7, (20, 90, 170)),
        (1.00, (5, 20, 70)),
    ],
}
DEFAULT_PALETTE = "haxby"
MAX_GRID_CELLS = 700          # cap per axis; effective cell size grows if exceeded
RENDER_MIN_PERIOD_S = 2.0


def palette_stops(name: str):
    return PALETTES.get(name, PALETTES[DEFAULT_PALETTE])


def _colormap(norm: np.ndarray, palette: str = DEFAULT_PALETTE,
              opacity: int = 195) -> np.ndarray:
    """norm in [0,1] (may contain NaN) -> uint8 RGBA (h, w, 4)."""
    stops = palette_stops(palette)
    xs = np.array([s[0] for s in stops])
    cols = np.array([s[1] for s in stops], dtype=float)
    nan = ~np.isfinite(norm)
    n = np.clip(np.nan_to_num(norm, nan=0.0), 0.0, 1.0)
    r = np.interp(n, xs, cols[:, 0])
    g = np.interp(n, xs, cols[:, 1])
    b = np.interp(n, xs, cols[:, 2])
    a = np.where(nan, 0, opacity)
    return np.dstack([r, g, b, a]).astype(np.uint8)


# ── local ENU projection helpers (WGS84 lat/lon <-> local metres) ──────────
def project_local(lat, lon, origin):
    la0, lo0 = origin
    x = (np.asarray(lon) - lo0) * 111_320.0 * math.cos(math.radians(la0))
    y = (np.asarray(lat) - la0) * 110_540.0
    return x, y


def unproject_local(x, y, origin):
    la0, lo0 = origin
    lat = la0 + np.asarray(y) / 110_540.0
    lon = lo0 + np.asarray(x) / (111_320.0 * math.cos(math.radians(la0)))
    return lat, lon


def utm_epsg_for(lat, lon):
    """Return the WGS84 UTM EPSG code covering the given position."""
    zone = int((lon + 180.0) / 6.0) + 1
    return (32600 if lat >= 0 else 32700) + zone


def footprint_radius(range_m, beam_angle_deg: float):
    """Seabed footprint radius (m) of a conical beam at slant range `range_m`."""
    half = math.radians(max(0.1, min(170.0, float(beam_angle_deg))) / 2.0)
    return np.maximum(np.asarray(range_m, dtype=float), 0.0) * math.tan(half)


def _coverage_mode(cfg: dict) -> str:
    m = str(cfg.get("coverage_mode", "footprint")).lower()
    return m if m in ("footprint", "distance") else "footprint"


def _footprint_mask(gx, gy, cs, px, py, radii) -> np.ndarray:
    """Boolean (len(gy), len(gx)) mask of grid nodes inside any footprint circle."""
    # Each ping covers at least the cell it falls in, even with a tiny radius.
    r = np.maximum(radii, cs * 0.7072)
    # Collapse near-duplicate pings (boat stopped / dense sampling): keep the
    # largest radius per quarter-cell so the ball queries stay cheap.
    q = cs / 4.0
    kx = np.floor((px - gx[0]) / q).astype(np.int64)
    ky = np.floor((py - gy[0]) / q).astype(np.int64)
    key = kx * 10_000_000 + ky
    order = np.lexsort((-r, key))           # by key, then largest radius first
    _, first = np.unique(key[order], return_index=True)
    sel = order[first]
    px, py, r = px[sel], py[sel], r[sel]

    mask = np.zeros((len(gy), len(gx)), dtype=bool)
    X, Y = np.meshgrid(gx, gy)
    tree = cKDTree(np.c_[X.ravel(), Y.ravel()])
    hits = tree.query_ball_point(np.c_[px, py], r=r, return_sorted=False)
    if len(hits):
        idx = np.fromiter((i for h in hits for i in h), dtype=np.int64)
        mask.ravel()[idx] = True
    return mask


def interpolate_grid(used: np.ndarray, cfg: dict, cell_override=None,
                     ranges=None):
    """used: Nx>=3 array of [x, y, depth, ...] in local metres.
    ranges: optional per-point sonar slant range (m) used for footprint coverage
    (defaults to the depth column).
    Bins into cells, interpolates onto a regular grid, masks uncovered cells.
    Returns dict with gx, gy, X, Y, Z, cells, cd, cs, method, coverage."""
    x, y, d = used[:, 0], used[:, 1], used[:, 2]
    xmin, xmax = float(x.min()), float(x.max())
    ymin, ymax = float(y.min()), float(y.max())
    cell = max(0.1, float(cell_override if cell_override else cfg["cell_size_m"]))

    coverage = _coverage_mode(cfg)
    radii = None
    if coverage == "footprint":
        rng = d if ranges is None else np.asarray(ranges, dtype=float)
        radii = footprint_radius(rng, cfg.get("beam_angle_deg", 25.0))
        # Footprints are only drawn faithfully if cells are smaller than them:
        # use at most a quarter of the median footprint radius (cell size is a maximum).
        med_r = float(np.median(radii)) if len(radii) else cell
        cell = min(cell, max(0.1, med_r / 4.0))
        # the image must also include the circles hanging over the extent edges
        reach = float(radii.max()) if len(radii) else 0.0
    else:
        # the interpolated band extends max_interp_dist_m around every sounding
        reach = max(0.0, float(cfg["max_interp_dist_m"]))
    # Grow the grid by the full coverage reach. Without this the image was cut
    # at the soundings' bounding box (+2 cells), giving straight N-S / E-W
    # edges instead of a band parallel to the survey line.
    xmin, xmax, ymin, ymax = xmin - reach, xmax + reach, ymin - reach, ymax + reach

    extent = max(xmax - xmin, ymax - ymin, cell)
    cs = max(cell, extent / MAX_GRID_CELLS)

    ix = np.floor((x - xmin) / cs).astype(np.int64)
    iy = np.floor((y - ymin) / cs).astype(np.int64)
    key = ix * 1_000_000 + iy
    order = np.argsort(key)
    key_s = key[order]
    uq, start = np.unique(key_s, return_index=True)
    sums = np.add.reduceat(d[order], start)
    counts = np.diff(np.append(start, len(key_s)))
    cd = sums / counts
    cx = (uq // 1_000_000).astype(float) * cs + xmin + cs / 2
    cy = (uq % 1_000_000).astype(float) * cs + ymin + cs / 2
    cells = np.c_[cx, cy]

    pad = cs * 2
    gx = np.arange(xmin - pad, xmax + pad + cs, cs)
    gy = np.arange(ymin - pad, ymax + pad + cs, cs)
    X, Y = np.meshgrid(gx, gy)
    gpts = np.c_[X.ravel(), Y.ravel()]

    method = str(cfg["grid_method"]).lower()
    if method not in ("nearest", "linear", "cubic", "idw"):
        method = "linear"
    eff_method = method
    if method in ("linear", "cubic") and len(cells) < 4:
        eff_method = "nearest"

    if eff_method == "idw":
        tree = cKDTree(cells)
        k = min(8, len(cells))
        dist, idx = tree.query(gpts, k=k)
        if k == 1:
            dist = dist[:, None]
            idx = idx[:, None]
        w = 1.0 / np.maximum(dist, 1e-6) ** 2
        Z = (w * cd[idx]).sum(axis=1) / w.sum(axis=1)
        Z = Z.reshape(X.shape)
    else:
        try:
            Z = griddata(cells, cd, (X, Y), method=eff_method)
        except Exception:
            eff_method = "nearest"
            Z = griddata(cells, cd, (X, Y), method="nearest")
        if eff_method != "nearest":
            Zn = griddata(cells, cd, (X, Y), method="nearest")
            Z = np.where(np.isfinite(Z), Z, Zn)

    if coverage == "footprint":
        Z[~_footprint_mask(gx, gy, cs, x, y, radii)] = np.nan
    else:
        # distance to the nearest real sounding (not to its bin centre)
        tree = cKDTree(np.c_[x, y])
        dmask, _ = tree.query(gpts, k=1)
        Z[dmask.reshape(X.shape) > float(cfg["max_interp_dist_m"])] = np.nan

    return {"gx": gx, "gy": gy, "X": X, "Y": Y, "Z": Z,
            "cells": cells, "cd": cd, "cs": cs, "method": eff_method,
            "coverage": coverage}


def compute_export_rows(lat, lon, depth, conf, cfg, kind, cell, ranges=None):
    """Given raw soundings (arrays), return (lat, lon, depth) rows to export.
    kind='raw'  -> soundings passing the confidence filter.
    kind='grid' -> regular interpolated grid node centres (finite cells).
    ranges: optional sonar slant range per sounding (footprint coverage)."""
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    depth = np.asarray(depth, dtype=float)
    conf = np.asarray(conf, dtype=float)
    keep = conf >= float(cfg["min_confidence"])
    lat, lon, depth = lat[keep], lon[keep], depth[keep]
    if ranges is not None:
        ranges = np.asarray(ranges, dtype=float)[keep]
    if len(lat) == 0:
        return np.array([]), np.array([]), np.array([])

    if kind != "grid":
        return lat, lon, depth

    origin = (float(lat[0]), float(lon[0]))
    x, y = project_local(lat, lon, origin)
    used = np.c_[x, y, depth]
    g = interpolate_grid(used, cfg, cell_override=cell, ranges=ranges)
    if g is None:
        return np.array([]), np.array([]), np.array([])
    X, Y, Z = g["X"], g["Y"], g["Z"]
    xr, yr, zr = X.ravel(), Y.ravel(), Z.ravel()
    fin = np.isfinite(zr)
    glat, glon = unproject_local(xr[fin], yr[fin], origin)
    return np.asarray(glat), np.asarray(glon), zr[fin]


def reproject_rows(lat, lon, crs: str, epsg):
    """Return (X, Y, crs_label, x_name, y_name). crs in utm|geographic|epsg."""
    lat = np.asarray(lat, dtype=float)
    lon = np.asarray(lon, dtype=float)
    if crs == "geographic" or len(lat) == 0:
        return lon, lat, "EPSG:4326 (WGS84 geographic)", "longitude", "latitude"
    if crs == "utm":
        code = utm_epsg_for(float(np.mean(lat)), float(np.mean(lon)))
    else:
        code = int(epsg)
    from pyproj import Transformer
    tr = Transformer.from_crs(4326, code, always_xy=True)
    X, Y = tr.transform(lon, lat)
    return np.asarray(X), np.asarray(Y), f"EPSG:{code}", "easting_m", "northing_m"


def build_xyz_text(lat, lon, depth, cfg, kind, crs, epsg, depth_sign, source_label=""):
    """Format soundings as an XYZ text block with a descriptive header."""
    if len(lat) == 0:
        return ""
    X, Y, crs_label, xn, yn = reproject_rows(lat, lon, crs, epsg)
    d = np.asarray(depth, dtype=float)
    if depth_sign == "up":
        d = -d
    sign_label = "positive down (depth)" if depth_sign == "down" else "positive up (elevation)"
    geo = crs == "geographic"
    header = [
        "# SonarViewer XYZ export",
        f"# source: {source_label}",
        f"# points: {kind}",
        f"# crs: {crs_label}",
        f"# columns: {xn} {yn} z",
        f"# z convention: {sign_label}",
        f"# count: {len(lat)}",
    ]
    lines = header
    if geo:
        for xi, yi, zi in zip(X, Y, d):
            lines.append(f"{xi:.8f} {yi:.8f} {zi:.3f}")
    else:
        for xi, yi, zi in zip(X, Y, d):
            lines.append(f"{xi:.3f} {yi:.3f} {zi:.3f}")
    return "\n".join(lines) + "\n"


class DepthGrid:
    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.origin: tuple[float, float] | None = None
        # x, y, depth, conf, sonar slant range
        self._pts: list[tuple[float, float, float, float, float]] = []
        self._dirty = False
        self._last_render = 0.0
        self._png: bytes | None = None
        self._meta: dict = {"version": 0, "count_total": 0, "count_used": 0,
                            "bounds": None}
        self._version = 0

    # -- projection -----------------------------------------------------------
    def _to_xy(self, lat, lon):
        la0, lo0 = self.origin
        return ((lon - lo0) * 111_320.0 * math.cos(math.radians(la0)),
                (lat - la0) * 110_540.0)

    def _to_ll(self, x, y):
        la0, lo0 = self.origin
        return (la0 + y / 110_540.0,
                lo0 + x / (111_320.0 * math.cos(math.radians(la0))))

    # -- data -------------------------------------------------------------------
    def add_point(self, lat: float, lon: float, depth_m: float, conf: float,
                  range_m: float | None = None):
        """range_m: sonar slant range (transducer -> seabed); defaults to depth."""
        with self._lock:
            if self.origin is None:
                self.origin = (lat, lon)
            x, y = self._to_xy(lat, lon)
            self._pts.append((x, y, depth_m, conf,
                              depth_m if range_m is None else range_m))
            self._dirty = True

    def clear(self):
        with self._lock:
            self._pts.clear()
            self.origin = None
            self._dirty = True
            self._png = None
            self._version += 1
            self._meta = {"version": self._version, "count_total": 0,
                          "count_used": 0, "bounds": None}

    def mark_dirty(self):
        with self._lock:
            self._dirty = True

    # -- output --------------------------------------------------------------------
    def meta(self) -> dict:
        self._maybe_render()
        with self._lock:
            return dict(self._meta)

    def png(self) -> bytes | None:
        with self._lock:
            return self._png

    # -- rendering --------------------------------------------------------------------
    def _maybe_render(self, force: bool = False):
        with self._lock:
            if not force and (not self._dirty
                              or time.time() - self._last_render < RENDER_MIN_PERIOD_S):
                return
            pts = np.array(self._pts, dtype=float) if self._pts else np.empty((0, 5))
            cfg = self.cfg.to_dict()
            self._dirty = False
            self._last_render = time.time()

        png, meta = self._render(pts, cfg)

        with self._lock:
            self._version += 1
            meta["version"] = self._version
            self._png = png
            self._meta = meta

    def _render(self, P: np.ndarray, cfg: dict):
        total = len(P)
        base = {"count_total": total, "bounds": None, "count_used": 0}
        if total == 0:
            return None, base

        used = P[P[:, 3] >= float(cfg["min_confidence"])]
        base["count_used"] = int(len(used))
        if len(used) == 0:
            return None, base

        g = self._grid_from_points(used, cfg)
        if g is None:
            return None, base
        gx, gy, X, Z, cs, eff_method = (
            g["gx"], g["gy"], g["X"], g["Z"], g["cs"], g["method"])

        if not np.isfinite(Z).any():
            return None, base
        dmin = float(np.nanmin(Z))
        dmax = float(np.nanmax(Z))

        # fixed scale overrides (custom colour scale from the UI)
        smin = cfg.get("scale_min")
        smax = cfg.get("scale_max")
        vmin = float(smin) if smin is not None else dmin
        vmax = float(smax) if smax is not None else dmax
        norm = (Z - vmin) / max(vmax - vmin, 1e-6)

        palette = cfg.get("palette", DEFAULT_PALETTE)
        # Opaque image: the overlay opacity is applied once, by Leaflet
        # (baking it in here too made 0.75 display as 0.56).
        rgba = _colormap(norm, palette, 255)
        rgba = np.flipud(rgba)   # row 0 = north (max y)

        buf = io.BytesIO()
        Image.fromarray(rgba, mode="RGBA").save(buf, format="PNG", optimize=False)

        south, west = self._to_ll(gx[0] - cs / 2, gy[0] - cs / 2)
        north, east = self._to_ll(gx[-1] + cs / 2, gy[-1] + cs / 2)
        meta = dict(base)
        meta.update({
            "bounds": [[south, west], [north, east]],
            "depth_min": round(dmin, 2),
            "depth_max": round(dmax, 2),
            "scale_min": round(vmin, 2),
            "scale_max": round(vmax, 2),
            "cell_size_m": round(cs, 2),
            "method": eff_method,
            "palette": palette,
            "coverage": g["coverage"],
        })
        return buf.getvalue(), meta

    # -- shared grid interpolation ------------------------------------------
    def _grid_from_points(self, used: np.ndarray, cfg: dict,
                          cell_override: float | None = None):
        return interpolate_grid(used, cfg, cell_override, ranges=used[:, 4])

    # -- XYZ export ----------------------------------------------------------
    def export_rows(self, kind: str = "raw", cell: float | None = None):
        """Return (lat, lon, depth) arrays for the LIVE survey soundings.
        kind='raw' -> valid soundings; kind='grid' -> interpolated grid nodes."""
        with self._lock:
            pts = np.array(self._pts, dtype=float) if self._pts else np.empty((0, 5))
            cfg = self.cfg.to_dict()
            origin = self.origin
        if len(pts) == 0 or origin is None:
            return np.array([]), np.array([]), np.array([])
        lat, lon = unproject_local(pts[:, 0], pts[:, 1], origin)
        return compute_export_rows(lat, lon, pts[:, 2], pts[:, 3], cfg, kind, cell,
                                   ranges=pts[:, 4])

