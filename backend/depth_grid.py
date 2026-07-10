"""Bathymetric depth grid.

Collects matched soundings (lat, lon, depth, confidence), projects them to a
local metric frame, bins them into cells, interpolates onto a regular grid
(nearest / linear Delaunay / cubic Clough-Tocher / IDW) and renders a
geo-referenced RGBA PNG for a Leaflet imageOverlay. Cells farther than
`max_interp_dist_m` from any sounding are masked to avoid inventing depths.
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


class DepthGrid:
    def __init__(self, cfg):
        self.cfg = cfg
        self._lock = threading.Lock()
        self.origin: tuple[float, float] | None = None
        self._pts: list[tuple[float, float, float, float]] = []   # x, y, depth, conf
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
    def add_point(self, lat: float, lon: float, depth_m: float, conf: float):
        with self._lock:
            if self.origin is None:
                self.origin = (lat, lon)
            x, y = self._to_xy(lat, lon)
            self._pts.append((x, y, depth_m, conf))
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
            pts = np.array(self._pts, dtype=float) if self._pts else np.empty((0, 4))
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
        opacity = int(round(float(cfg.get("grid_opacity", 0.75)) * 255))
        rgba = _colormap(norm, palette, opacity)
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
        })
        return buf.getvalue(), meta

    # -- shared grid interpolation ------------------------------------------
    def _grid_from_points(self, used: np.ndarray, cfg: dict,
                          cell_override: float | None = None):
        x, y, d = used[:, 0], used[:, 1], used[:, 2]
        xmin, xmax = float(x.min()), float(x.max())
        ymin, ymax = float(y.min()), float(y.max())
        cell = max(0.1, float(cell_override if cell_override else cfg["cell_size_m"]))
        extent = max(xmax - xmin, ymax - ymin, cell)
        cs = max(cell, extent / MAX_GRID_CELLS)

        # bin-average soundings into cells (dedups dense track points)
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

        tree = cKDTree(cells)
        dmask, _ = tree.query(gpts, k=1)
        Z[dmask.reshape(X.shape) > float(cfg["max_interp_dist_m"])] = np.nan

        return {"gx": gx, "gy": gy, "X": X, "Y": Y, "Z": Z,
                "cells": cells, "cd": cd, "cs": cs, "method": eff_method}

    # -- XYZ export ----------------------------------------------------------
    def export_xyz(self, kind: str = "raw", cell: float | None = None) -> str:
        """Return an XYZ text block ('lon lat depth').
        kind='raw'  -> every valid (min-confidence) sounding, irregular.
        kind='grid' -> regular interpolated grid sampled at `cell` metres.
        """
        with self._lock:
            pts = np.array(self._pts, dtype=float) if self._pts else np.empty((0, 4))
            cfg = self.cfg.to_dict()
            origin = self.origin
        if len(pts) == 0 or origin is None:
            return ""
        used = pts[pts[:, 3] >= float(cfg["min_confidence"])]
        if len(used) == 0:
            return ""

        lines = []
        if kind == "grid":
            g = self._grid_from_points(used, cfg, cell_override=cell)
            if g is None:
                return ""
            X, Y, Z = g["X"], g["Y"], g["Z"]
            xr, yr, zr = X.ravel(), Y.ravel(), Z.ravel()
            fin = np.isfinite(zr)
            for xi, yi, zi in zip(xr[fin], yr[fin], zr[fin]):
                lat, lon = self._to_ll(xi, yi)
                lines.append(f"{lon:.8f} {lat:.8f} {zi:.3f}")
        else:  # raw irregular soundings
            for xi, yi, di, _c in used:
                lat, lon = self._to_ll(xi, yi)
                lines.append(f"{lon:.8f} {lat:.8f} {di:.3f}")
        return "\n".join(lines) + "\n"

