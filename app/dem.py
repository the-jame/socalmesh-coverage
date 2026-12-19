"""Local terrarium DEM sampling.

MeshMonitor's /api/elevation/profile is one HTTP round-trip per node and runs on
MeshMonitor's single Node thread. For a coverage page that checks dozens of
nodes, it is much faster to decode the same terrarium tiles once and sample the
profiles locally.

Tiles come from MeshMonitor's own DEM proxy, so the page uses exactly the same
elevation data as the rest of the stack.
"""

from __future__ import annotations

import math
import os
import threading
import time
import urllib.request
import zlib
from array import array
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

try:  # Pillow is optional; the pure-Python decoder is the fallback.
    from PIL import Image
except ImportError:  # pragma: no cover
    Image = None

try:  # numpy makes the RGB->elevation conversion fast at z12.
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

TILE_SIZE = 256
DEM_ZOOM = 12
# A 200 km coverage band can span roughly 700-1,100 z12 tiles per worker.
# Keep enough decoded tiles in memory to avoid repeated PNG decode churn.
TILE_CACHE_MAX = max(64, int(os.environ.get("DEM_TILE_CACHE_MAX", "1536")))
DEM_FETCH_WORKERS = max(1, int(os.environ.get("DEM_FETCH_WORKERS", "12")))
DEM_CACHE_DIR = os.environ.get(
    "DEM_CACHE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "dem-cache")
).strip()
DEM_CACHE_MAX_BYTES = int(float(os.environ.get("DEM_CACHE_MAX_GB", "3.0")) * 1024 ** 3)
DEM_SOURCE = os.environ.get("DEM_SOURCE", "meshmonitor").strip().lower()
DEM_S3_BASE = os.environ.get(
    "DEM_S3_BASE", "https://s3.amazonaws.com/elevation-tiles-prod/terrarium"
).rstrip("/")
EARTH_RADIUS_M = 6_371_000.0

_CACHE_LOCK = threading.Lock()

# key -> array('f') of length 256*256, or None for a permanently bad tile
_tiles: "OrderedDict[tuple[int, int, int], array]" = OrderedDict()


class DemError(Exception):
    pass


def _decode_png(data: bytes) -> tuple[int, int, int, bytes]:
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise DemError("not a PNG")
    pos = 8
    width = height = bit_depth = color_type = interlace = None
    idat = []
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        ctype = data[pos + 4 : pos + 8]
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width = int.from_bytes(chunk[0:4], "big")
            height = int.from_bytes(chunk[4:8], "big")
            bit_depth = chunk[8]
            color_type = chunk[9]
            interlace = chunk[12]
        elif ctype == b"IDAT":
            idat.append(chunk)
        elif ctype == b"IEND":
            break

    if not width or not height:
        raise DemError("missing IHDR")
    if bit_depth != 8 or interlace != 0 or color_type not in (2, 6):
        raise DemError(f"unsupported PNG (depth={bit_depth}, color={color_type}, interlace={interlace})")

    raw = zlib.decompress(b"".join(idat))
    bpp = 3 if color_type == 2 else 4
    stride = width * bpp
    out = bytearray(height * stride)
    prev = bytearray(stride)
    offset = 0

    for row in range(height):
        filter_type = raw[offset]
        offset += 1
        line = bytearray(raw[offset : offset + stride])
        offset += stride

        if filter_type == 1:  # Sub
            for i in range(bpp, stride):
                line[i] = (line[i] + line[i - bpp]) & 0xFF
        elif filter_type == 2:  # Up
            for i in range(stride):
                line[i] = (line[i] + prev[i]) & 0xFF
        elif filter_type == 3:  # Average
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
        elif filter_type == 4:  # Paeth
            for i in range(stride):
                left = line[i - bpp] if i >= bpp else 0
                up = prev[i]
                upleft = prev[i - bpp] if i >= bpp else 0
                estimate = left + up - upleft
                pa = abs(estimate - left)
                pb = abs(estimate - up)
                pc = abs(estimate - upleft)
                predictor = left if (pa <= pb and pa <= pc) else (up if pb <= pc else upleft)
                line[i] = (line[i] + predictor) & 0xFF
        elif filter_type != 0:
            raise DemError(f"unsupported PNG filter {filter_type}")

        out[row * stride : (row + 1) * stride] = line
        prev = line

    return width, height, bpp, bytes(out)


def _decode_terrarium(png: bytes) -> array:
    if Image is not None:
        image = Image.open(BytesIO(png)).convert("RGB")
        width, height = image.size
        bpp = 3
        pixels = image.tobytes()
    else:
        width, height, bpp, pixels = _decode_png(png)
    if width != TILE_SIZE or height != TILE_SIZE:
        raise DemError(f"unexpected tile size {width}x{height}")
    if np is not None and bpp == 3:
        rgb = np.frombuffer(pixels, dtype=np.uint8).reshape(height, width, 3)
        values = (
            rgb[:, :, 0].astype(np.float32) * 256.0
            + rgb[:, :, 1].astype(np.float32)
            + rgb[:, :, 2].astype(np.float32) / 256.0
            - 32768.0
        )
        return values.ravel()
    count = width * height
    values = array("f", [0.0]) * count
    for i in range(count):
        j = i * bpp
        values[i] = pixels[j] * 256.0 + pixels[j + 1] + pixels[j + 2] / 256.0 - 32768.0
    return values


def _tile_key(z: int, x: int, y: int) -> tuple[int, int, int]:
    n = 1 << z
    return (z, x % n, y)


def _disk_path(z: int, x: int, y: int) -> str:
    return os.path.join(DEM_CACHE_DIR, str(z), str(x), f"{y}.png")


def _disk_load(z: int, x: int, y: int):
    if not DEM_CACHE_DIR:
        return None
    path = _disk_path(z, x, y)
    try:
        with open(path, "rb") as handle:
            png = handle.read()
        return _decode_terrarium(png)
    except Exception:  # noqa: BLE001
        try:
            os.remove(path)
        except OSError:
            pass
        return None


def _disk_store(z: int, x: int, y: int, png: bytes) -> None:
    if not DEM_CACHE_DIR or not png:
        return
    path = _disk_path(z, x, y)
    temporary = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(temporary, "wb") as handle:
            handle.write(png)
        os.replace(temporary, path)
    except OSError:
        try:
            os.remove(temporary)
        except OSError:
            pass


def prune_disk_cache() -> None:
    """Keep the shared tile cache under its size cap; run once at startup."""
    if not DEM_CACHE_DIR or not os.path.isdir(DEM_CACHE_DIR):
        return
    now = time.time()
    entries = []
    total = 0
    for root, _, names in os.walk(DEM_CACHE_DIR):
        for name in names:
            if not name.endswith(".png"):
                continue
            path = os.path.join(root, name)
            try:
                stat = os.stat(path)
            except OSError:
                continue
            entries.append((stat.st_mtime, stat.st_size, path))
            total += stat.st_size
    cutoff = now - 60 * 24 * 3600
    for mtime, size, path in entries:
        if mtime < cutoff:
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
    if total > DEM_CACHE_MAX_BYTES:
        for _, size, path in sorted(entries):
            if total <= DEM_CACHE_MAX_BYTES * 0.9:
                break
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
    print(f"[dem] disk cache: {len(entries)} tiles, {total / (1024 ** 2):.1f} MiB", flush=True)


def get_tile(fetcher, z: int, x: int, y: int):
    """Return a decoded tile array, fetching through ``fetcher(path)`` if cold."""
    key = _tile_key(z, x, y)
    if key[2] < 0 or key[2] >= (1 << z):
        return None

    with _CACHE_LOCK:
        tile = _tiles.get(key)
        if tile is not None:
            _tiles.move_to_end(key)
            return tile

    tile = _disk_load(key[0], key[1], key[2])
    if tile is not None:
        with _CACHE_LOCK:
            _tiles[key] = tile
            _tiles.move_to_end(key)
            while len(_tiles) > TILE_CACHE_MAX:
                _tiles.popitem(last=False)
        return tile

    def _from_meshmonitor():
        return fetcher(f"/api/elevation/tiles/{key[0]}/{key[1]}/{key[2]}")

    def _from_s3():
        url = f"{DEM_S3_BASE}/{key[0]}/{key[1]}/{key[2]}.png"
        with urllib.request.urlopen(url, timeout=12) as response:
            return response.read()

    sources = []
    if DEM_SOURCE == "s3":
        sources.extend([("s3", _from_s3, 2), ("meshmonitor", _from_meshmonitor, 3)])
    else:
        sources.extend([("meshmonitor", _from_meshmonitor, 3), ("s3", _from_s3, 2)])

    png = None
    tile = None
    used = None
    for name, fetch, attempts in sources:
        for _ in range(attempts):
            try:
                png = fetch()
                tile = _decode_terrarium(png)
                used = name
                break
            except Exception:
                png = None
                tile = None
        if tile is not None:
            break
    if tile is None:
        return None
    if used != "s3" and DEM_SOURCE == "s3":
        print(f"[dem] S3 failed; MeshMonitor fallback used for {key}", flush=True)
    if png:
        _disk_store(key[0], key[1], key[2], png)

    with _CACHE_LOCK:
        _tiles[key] = tile
        _tiles.move_to_end(key)
        while len(_tiles) > TILE_CACHE_MAX:
            _tiles.popitem(last=False)
    return tile


def _global_pixel(lat: float, lng: float, z: int = DEM_ZOOM) -> tuple[float, float]:
    n = 1 << z
    lat = max(-85.05112878, min(85.05112878, lat))
    phi = math.radians(lat)
    px = ((lng + 180.0) / 360.0) * n * TILE_SIZE
    py = (1.0 - math.log(math.tan(phi) + 1.0 / math.cos(phi)) / math.pi) / 2.0 * n * TILE_SIZE
    return px, py


def _tile_xy(lat: float, lng: float, z: int = DEM_ZOOM) -> tuple[int, int]:
    px, py = _global_pixel(lat, lng, z)
    return int(px // TILE_SIZE), int(py // TILE_SIZE)


def _pixel(fetcher, gx: int, gy: int, z: int = DEM_ZOOM):
    n = 1 << z
    tx = (gx // TILE_SIZE) % n
    ty = gy // TILE_SIZE
    if ty < 0 or ty >= n:
        return None
    ix = gx % TILE_SIZE
    iy = gy % TILE_SIZE
    tile = get_tile(fetcher, z, tx, ty)
    if tile is not None:
        return tile[iy * TILE_SIZE + ix]
    # Seam repair: if this tile is unavailable, use the nearest edge pixel from
    # the adjacent tile instead of returning None and collapsing the profile.
    for dx in (-1, 1):
        neighbour = get_tile(fetcher, z, tx + dx, ty)
        if neighbour is not None:
            nx = TILE_SIZE - 1 if dx < 0 else 0
            return neighbour[iy * TILE_SIZE + nx]
    return None


def _sample_at_z(fetcher, lat: float, lng: float, z: int):
    px, py = _global_pixel(lat, lng, z)
    x0 = int(math.floor(px - 0.5))
    y0 = int(math.floor(py - 0.5))
    fx = px - 0.5 - x0
    fy = py - 0.5 - y0

    e00 = _pixel(fetcher, x0, y0, z)
    e10 = _pixel(fetcher, x0 + 1, y0, z)
    e01 = _pixel(fetcher, x0, y0 + 1, z)
    e11 = _pixel(fetcher, x0 + 1, y0 + 1, z)
    if e00 is None or e10 is None or e01 is None or e11 is None:
        return None

    elevation = (
        e00 * (1 - fx) * (1 - fy)
        + e10 * fx * (1 - fy)
        + e01 * (1 - fx) * fy
        + e11 * fx * fy
    )
    if elevation < -500.0 or elevation > 9000.0:
        return None
    return float(elevation)


def sample(fetcher, lat: float, lng: float, z: int = DEM_ZOOM):
    """Bilinear terrain elevation, metres, or None for missing data.

    If a z12 tile is missing at the edge of a large prefetch, fall back to the
    coarser z11 tile for that point instead of creating a data-hole cliff.
    """
    elevation = _sample_at_z(fetcher, lat, lng, z)
    if elevation is None and z > 0:
        elevation = _sample_at_z(fetcher, lat, lng, z - 1)
    return elevation


def _fetch_tiles(fetcher, z: int, coords: list[tuple[int, int]]) -> None:
    with ThreadPoolExecutor(max_workers=DEM_FETCH_WORKERS) as pool:
        list(pool.map(lambda xy: get_tile(fetcher, z, xy[0], xy[1]), coords))
    for _ in range(2):
        with _CACHE_LOCK:
            missing = [
                (x, y) for (x, y) in coords
                if _tile_key(z, x, y) not in _tiles
            ]
        if not missing:
            return
        with ThreadPoolExecutor(max_workers=min(4, DEM_FETCH_WORKERS)) as pool:
            list(pool.map(lambda xy: get_tile(fetcher, z, xy[0], xy[1]), missing))
    with _CACHE_LOCK:
        still_missing = [xy for xy in coords if _tile_key(z, xy[0], xy[1]) not in _tiles]
    if still_missing:
        print(f"[dem] {len(still_missing)} tiles failed after retries: {still_missing[:8]}", flush=True)


def prefetch(fetcher, lat: float, lng: float, radius_km: float, z: int = DEM_ZOOM) -> None:
    """Warm the tile cache for a circle. Best-effort and bounded."""
    radius_km = min(120.0, max(1.0, radius_km))
    # Bounding box from four cardinal points plus a margin.
    corners = []
    for bearing in (0.0, 45.0, 90.0, 135.0, 180.0, 225.0, 270.0, 315.0):
        corners.append(destination(lat, lng, bearing, radius_km * 1000.0))
    xs, ys = zip(*[_tile_xy(plat, plng, z) for plat, plng in corners])
    min_x, max_x = min(xs) - 1, max(xs) + 1
    min_y, max_y = min(ys) - 1, max(ys) + 1

    # Bound the work; the default 40 km radius is ~100 tiles. If the circle is
    # unusually large, let on-demand sampling fetch only the corridors used.
    if (max_x - min_x + 1) * (max_y - min_y + 1) > 900:
        return

    coords = [(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)]
    _fetch_tiles(fetcher, z, coords)


def prefetch_bbox(
    fetcher,
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    z: int = DEM_ZOOM,
) -> None:
    """Warm only the tiles covering the origin→candidate bounding box."""
    margin = 0.08  # ~9 km, enough for great-circle bow and tile edges
    min_lat -= margin
    max_lat += margin
    min_lon -= margin
    max_lon += margin
    corners = [
        (min_lat, min_lon),
        (min_lat, max_lon),
        (max_lat, min_lon),
        (max_lat, max_lon),
    ]
    xs, ys = zip(*[_tile_xy(plat, plng, z) for plat, plng in corners])
    min_x, max_x = min(xs) - 1, max(xs) + 1
    min_y, max_y = min(ys) - 1, max(ys) + 1

    if (max_x - min_x + 1) * (max_y - min_y + 1) > 900:
        return

    coords = [(x, y) for x in range(min_x, max_x + 1) for y in range(min_y, max_y + 1)]
    _fetch_tiles(fetcher, z, coords)


def _distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def prefetch_area(
    fetcher,
    lat: float,
    lng: float,
    radius_km: float,
    min_lat: float,
    max_lat: float,
    min_lon: float,
    max_lon: float,
    z: int = DEM_ZOOM,
) -> None:
    """Warm only tiles whose centres fall inside the coverage circle.

    The old prefetch used the image rectangle, so it fetched the corners and
    ocean/edge tiles that the footprint never samples. Those wasted fetches were
    also where MeshMonitor's transient failures clustered.
    """
    corners = [
        (min_lat, min_lon),
        (min_lat, max_lon),
        (max_lat, min_lon),
        (max_lat, max_lon),
    ]
    xs, ys = zip(*[_tile_xy(plat, plng, z) for plat, plng in corners])
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    world = 1 << z
    margin_km = 10.0
    coords = []
    for x in range(min_x, max_x + 1):
        tile_lon = ((x + 0.5) / world) * 360.0 - 180.0
        for y in range(min_y, max_y + 1):
            tile_lat = math.degrees(
                math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 0.5) / world)))
            )
            if _distance_m(lat, lng, tile_lat, tile_lon) <= (radius_km + margin_km) * 1000.0:
                coords.append((x, y))
    # A 200 km circle is about 2,100 z12 tiles; allow that full warm-up
    # instead of falling back to slow one-at-a-time fetches during the grid.
    if len(coords) > 2600:
        return
    _fetch_tiles(fetcher, z, coords)


def destination(lat: float, lng: float, bearing_deg: float, distance_m: float) -> tuple[float, float]:
    r = EARTH_RADIUS_M
    bearing = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lng)
    angular = distance_m / r
    lat2 = math.asin(
        math.sin(lat1) * math.cos(angular)
        + math.cos(lat1) * math.sin(angular) * math.cos(bearing)
    )
    lon2 = lon1 + math.atan2(
        math.sin(bearing) * math.sin(angular) * math.cos(lat1),
        math.cos(angular) - math.sin(lat1) * math.sin(lat2),
    )
    return math.degrees(lat2), (math.degrees(lon2) + 540.0) % 360.0 - 180.0


def _intermediate(lat1: float, lon1: float, lat2: float, lon2: float, fraction: float) -> tuple[float, float]:
    phi1, lam1 = math.radians(lat1), math.radians(lon1)
    phi2, lam2 = math.radians(lat2), math.radians(lon2)
    d = 2.0 * math.asin(
        math.sqrt(
            math.sin((phi2 - phi1) / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin((lam2 - lam1) / 2.0) ** 2
        )
    )
    if d == 0:
        return lat1, lon1
    a = math.sin((1.0 - fraction) * d) / math.sin(d)
    b = math.sin(fraction * d) / math.sin(d)
    x = a * math.cos(phi1) * math.cos(lam1) + b * math.cos(phi2) * math.cos(lam2)
    y = a * math.cos(phi1) * math.sin(lam1) + b * math.cos(phi2) * math.sin(lam2)
    z = a * math.sin(phi1) + b * math.sin(phi2)
    return math.degrees(math.atan2(z, math.sqrt(x * x + y * y))), math.degrees(math.atan2(y, x))


def profile(
    fetcher,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
    samples: int,
    z: int = DEM_ZOOM,
) -> tuple[float, list[dict]]:
    """Great-circle profile: total distance (m) and [{distance, elevation}]."""
    samples = max(3, min(512, int(samples)))
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d = 2.0 * math.asin(
        math.sqrt(
            math.sin((phi2 - phi1) / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2)
            * math.sin((math.radians(lon2) - math.radians(lon1)) / 2.0) ** 2
        )
    )
    total = d * EARTH_RADIUS_M
    out = []
    for i in range(samples):
        fraction = i / (samples - 1)
        if i == 0:
            plat, plng = lat1, lon1
        elif i == samples - 1:
            plat, plng = lat2, lon2
        else:
            plat, plng = _intermediate(lat1, lon1, lat2, lon2, fraction)
        out.append(
            {
                "distance": fraction * total,
                "lat": plat,
                "lng": plng,
                "elevation": sample(fetcher, plat, plng, z),
            }
        )
    return total, out
