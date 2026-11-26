"""Map tile proxy with a persistent disk cache for offline surveys.

While online, every tile served is stored under tiles_cache/<layer>/<z>/<x>/<y>.png.
When offline (or upstream fails), cached tiles are served instead.
"""
import threading
from pathlib import Path

import httpx

LAYERS = {
    "osm": {
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "max_zoom": 19,
    },
    "sat": {
        "url": ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                "World_Imagery/MapServer/tile/{z}/{y}/{x}"),
        "max_zoom": 19,
    },
    # Esri World Dark Gray Canvas: no API key (CARTO now returns
    # "API key required" tiles). Native detail ends at z16; Leaflet upscales.
    "darkgray": {
        "url": ("https://server.arcgisonline.com/ArcGIS/rest/services/"
                "Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"),
        "max_zoom": 16,
    },
    "seamark": {
        "url": "https://tiles.openseamap.org/seamark/{z}/{x}/{y}.png",
        "max_zoom": 18,
    },
}

# 1x1 transparent PNG for failed overlay tiles
_TRANSPARENT = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000d49444154789c626001000000ffff03000006000557bfabd40000000049454e44ae426082"
)


class TileProxy:
    def __init__(self, cache_dir: Path):
        self.cache_dir = Path(cache_dir)
        self._client = httpx.Client(
            timeout=8.0,
            headers={"User-Agent": "SonarViewer/1.0 (Ping1D bathymetry tool)"},
            follow_redirects=True,
        )
        self._lock = threading.Lock()

    def close(self):
        try:
            self._client.close()
        except Exception:
            pass

    def get(self, layer: str, z: int, x: int, y: int):
        """Returns (bytes, source) with source in {'cache','net','fallback'} or (None, err)."""
        spec = LAYERS.get(layer)
        if spec is None:
            return None, "unknown layer"
        if not (0 <= z <= spec["max_zoom"]) or not (0 <= x < 2 ** z) or not (0 <= y < 2 ** z):
            return None, "tile out of range"

        path = self.cache_dir / layer / str(z) / str(x) / f"{y}.png"

        # try network first so the cache stays fresh; fall back to cache
        url = spec["url"].format(z=z, x=x, y=y)
        try:
            r = self._client.get(url)
            if r.status_code == 200 and r.content:
                try:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_bytes(r.content)
                    tmp.replace(path)
                except Exception:
                    pass
                return r.content, "net"
        except Exception:
            pass

        if path.exists():
            try:
                return path.read_bytes(), "cache"
            except Exception:
                pass

        if layer == "seamark":     # transparent tile keeps the overlay clean
            return _TRANSPARENT, "fallback"
        return None, "unavailable"
