#!/usr/bin/env python3
"""Coverage Viewer — terrain-aware RF coverage and point-to-point link viewer.

A small, dependency-light HTTP service that:
  * reads live node positions from MQTT directly, or from a MeshMonitor source
    while the direct feed warms up,
  * computes a terrain/Fresnel/path-loss coverage footprint for a configured
    region,
  * evaluates point-to-point links to nearby nodes over terrarium DEM tiles,
  * and serves a MapLibre page with a terrain basemap and coverage overlays.
"""

from __future__ import annotations

import base64
import io
import json
import math
import mimetypes
import multiprocessing
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from PIL import Image, ImageFilter

import dem
import landcover
import mqtt_nodes
from propagation import (
    DEFAULT_K_FACTOR,
    destination_point,
    evaluate_link,
    haversine_m,
)

MESHMONITOR_URL = os.environ.get("MESHMONITOR_URL", "http://127.0.0.1:3001").rstrip("/")
MM_API_TOKEN = os.environ.get("MM_API_TOKEN", "").strip()
SOURCE_ID = os.environ.get("MM_SOURCE_ID", "").strip()
PORT = int(os.environ.get("PORT", "8080"))
FREQUENCY_HZ = float(os.environ.get("FREQUENCY_HZ", "908750000"))
NOISE_FLOOR_DBM = float(os.environ.get("NOISE_FLOOR_DBM", "-120"))
CARTO_API_KEY = os.environ.get("CARTO_API_KEY", "").strip()
CARTO_STYLE = os.environ.get("CARTO_STYLE", "dark_all").strip() or "dark_all"
if not CARTO_STYLE.replace("_", "").replace("-", "").isalnum():
    CARTO_STYLE = "dark_all"
APP_TITLE = os.environ.get("APP_TITLE", "Coverage Viewer").strip() or "Coverage Viewer"
REGION_LABEL = (
    os.environ.get("REGION_LABEL", "the configured coverage area").strip()
    or "the configured coverage area"
)
PUBLIC_SHARE_ORIGIN = os.environ.get("PUBLIC_SHARE_ORIGIN", "").strip().rstrip("/")

STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SHARE_DIR = os.environ.get("SHARE_DIR", os.path.join(DATA_DIR, "shares"))
SHARE_TTL = 90 * 24 * 3600
# Fixed router sites whose owner does not publish a public position. These are
# always injected into the node feed (see _apply_manual_nodes) so they survive
# MeshMonitor removal and node-cache loss. Override with a mounted file if
# needed; entries are re-read when the file's mtime changes.
MANUAL_NODES_PATH = os.environ.get(
    "MANUAL_NODES_PATH", os.path.join(DATA_DIR, "manual_nodes.json")
).strip()
# Permanently retired node IDs: excluded from every public feed and from
# MeshMonitor seeding so stale upstream entries can't resurrect them.
IGNORED_NODE_IDS = {
    item.strip()
    for item in os.environ.get("IGNORED_NODE_IDS", "").split(",")
    if item.strip()
}
# Internal-only exact RF corrections (altitude and, when available, true site
# coordinates). These are used only for terrain/link modelling and are never
# written to /api/nodes, /api/links, or share payloads, so the public map keeps
# showing the fuzzed position.
RF_SITES_PATH = os.environ.get(
    "RF_SITES_PATH", os.path.join(DATA_DIR, "rf_sites.json")
).strip()
RF_ALT_CORRECTION = os.environ.get("RF_ALT_CORRECTION", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
RF_PEAK_SNAP = os.environ.get("RF_PEAK_SNAP", "1").strip().lower() not in (
    "0", "false", "no", "off",
)
RF_SNAP_MIN_GAP_M = float(os.environ.get("RF_SNAP_MIN_GAP_M", "30"))
RF_SNAP_MAX_RADIUS_KM = float(os.environ.get("RF_SNAP_MAX_RADIUS_KM", "6.0"))
RF_SNAP_CACHE_SEC = float(os.environ.get("RF_SNAP_CACHE_SEC", "21600"))
# Public router dots are capped at this Meshtastic precision, regardless of
# how precisely the owner reports the node. Internal RF modelling still uses
# the tighter reported/exact position (see _effective_endpoint).
PUBLIC_ROUTER_PRECISION_BITS = int(
    os.environ.get("PUBLIC_ROUTER_PRECISION_BITS", "12")
)
PUBLIC_ROUTER_PRECISION_BITS = max(1, min(32, PUBLIC_ROUTER_PRECISION_BITS))
# A router that reports at this precision or tighter is trusted as-is for RF;
# do not peak-snap it. Its public dot is still fuzzed to 11/12-bit.
RF_TRUSTED_PRECISION_BITS = int(
    os.environ.get("RF_TRUSTED_PRECISION_BITS", "15")
)
# Conservative default: do not treat a reported altitude as an antenna height
# unless the site has an explicit rf_sites.json altitude. Reported altitude is
# still used to find the ridge/summit for peak-snap, but the antenna then sits
# at DEM + rxHeightM. Set RF_USE_REPORTED_ALTITUDE=1 for the old behavior.
RF_USE_REPORTED_ALTITUDE = os.environ.get(
    "RF_USE_REPORTED_ALTITUDE", "0"
).strip().lower() not in ("0", "false", "no", "off")
# For nodes whose positions are still fuzzed, evaluate a disk of possible
# positions instead of one point. This prevents a lucky sample from making an
# uncertain link look definite.
RF_POSITION_UNCERTAINTY = os.environ.get(
    "RF_POSITION_UNCERTAINTY", "1"
).strip().lower() not in ("0", "false", "no", "off")

# Three-tier clearance policy.
#   los         clearance >= 0: terrain at/below the geometric ray (likely)
#   diffraction -0.5..0: possible via diffraction, not "likely"
#   blocked     < -0.5: deep obstruction
CLEARANCE_LOS_MIN = 0.0
CLEARANCE_DIFFRACTION_MIN = -0.5
COVERAGE_DIFFRACTION_SNR = -15.0
COVERAGE_BLOCKED_SNR = -25.0

# Fixed link-budget defaults for consumer Meshtastic hardware. The dropped-pin
# antenna height/gain are user-configurable; other nodes use 2 m / 2 dBi.
DEFAULT_BUDGET = {
    "txPowerDbm": 22.0,
    "txGainDbi": 2.0,
    "rxGainDbi": 2.0,
    "lossesDb": 1.0,
}
DEFAULT_TX_HEIGHT_M = 2.0
DEFAULT_RADIUS_KM = 200.0
# Fixed receiver estimate for typical consumer Meshtastic hardware. The UI no
# longer exposes sensitivity, range, or separate TX/RX heights.
RX_SENSITIVITY_DBM = -130.0
DEFAULT_MAX_DISTANCE_KM = 200.0
DEFAULT_MAX_AGE_HOURS = 168.0
# Map markers are hidden after this age. Link checks keep their own configurable
# maxAgeHours, but the coverage map should not show weeks-old ghosts.
MAP_NODE_MAX_AGE_HOURS = float(
    os.environ.get("MAP_NODE_MAX_AGE_HOURS", "168")
)
# Node-feed region filter. Defaults to world; deployments normally set this to
# their service area. COVERAGE_* controls which coordinates the UI accepts and
# falls back to the node-region bounds when unset.
REGION_MIN_LAT = float(os.environ.get("REGION_MIN_LAT", "-90.0"))
REGION_MAX_LAT = float(os.environ.get("REGION_MAX_LAT", "90.0"))
REGION_MIN_LON = float(os.environ.get("REGION_MIN_LON", "-180.0"))
REGION_MAX_LON = float(os.environ.get("REGION_MAX_LON", "180.0"))
COVERAGE_MIN_LAT = float(os.environ.get("COVERAGE_MIN_LAT", str(REGION_MIN_LAT)))
COVERAGE_MAX_LAT = float(os.environ.get("COVERAGE_MAX_LAT", str(REGION_MAX_LAT)))
COVERAGE_MIN_LON = float(os.environ.get("COVERAGE_MIN_LON", str(REGION_MIN_LON)))
COVERAGE_MAX_LON = float(os.environ.get("COVERAGE_MAX_LON", str(REGION_MAX_LON)))
MAP_CENTER_LAT = float(
    os.environ.get("MAP_CENTER_LAT", str((COVERAGE_MIN_LAT + COVERAGE_MAX_LAT) / 2.0))
)
MAP_CENTER_LNG = float(
    os.environ.get("MAP_CENTER_LNG", str((COVERAGE_MIN_LON + COVERAGE_MAX_LON) / 2.0))
)
MAP_ZOOM = float(os.environ.get("MAP_ZOOM", "8.0"))
MAP_MIN_ZOOM = float(os.environ.get("MAP_MIN_ZOOM", "2.0"))
MAP_BOUNDS_MIN_LAT = float(
    os.environ.get("MAP_BOUNDS_MIN_LAT", str(max(-85.0, COVERAGE_MIN_LAT - 1.0)))
)
MAP_BOUNDS_MAX_LAT = float(
    os.environ.get("MAP_BOUNDS_MAX_LAT", str(min(85.0, COVERAGE_MAX_LAT + 1.0)))
)
MAP_BOUNDS_MIN_LON = float(
    os.environ.get("MAP_BOUNDS_MIN_LON", str(max(-180.0, COVERAGE_MIN_LON - 1.0)))
)
MAP_BOUNDS_MAX_LON = float(
    os.environ.get("MAP_BOUNDS_MAX_LON", str(min(180.0, COVERAGE_MAX_LON + 1.0)))
)
MAX_CANDIDATE_NODES = int(os.environ.get("MAX_CANDIDATE_NODES", "80"))
PROFILE_WORKERS = int(os.environ.get("PROFILE_WORKERS", "16"))
PROFILE_SAMPLES_PER_KM = float(os.environ.get("PROFILE_SAMPLES_PER_KM", "8"))

# Node feed: MeshMonitor, direct MQTT, or "auto" (use MQTT once it has warmed
# up, otherwise keep MeshMonitor). The MQTT ingester runs in the background when
# enabled so it can accumulate nodes without affecting traffic.
NODE_SOURCE = (os.environ.get("NODE_SOURCE", "auto") or "auto").strip().lower()
if NODE_SOURCE not in ("auto", "mqtt", "meshmonitor"):
    NODE_SOURCE = "auto"
MQTT_ENABLED = os.environ.get("MQTT_ENABLED", "0").strip().lower() not in (
    "0", "false", "no", "off",
)
MQTT_URL = os.environ.get("MQTT_URL", "mqtt://mqtt.meshtastic.org:1883").strip()
MQTT_TOPIC = os.environ.get("MQTT_TOPIC", "").strip()
MQTT_USERNAME = os.environ.get("MQTT_USERNAME", "meshdev").strip()
MQTT_PASSWORD = os.environ.get("MQTT_PASSWORD", "large4cats")
MQTT_PSK = os.environ.get("MQTT_PSK", "").strip()
MQTT_READY_MIN_NODES = int(os.environ.get("MQTT_READY_MIN_NODES", "40"))
MQTT_READY_RATIO = float(os.environ.get("MQTT_READY_RATIO", "0.8"))
MQTT_READY_MAX_AGE_SEC = float(os.environ.get("MQTT_READY_MAX_AGE_SEC", "900"))
MQTT_READY_MIN_UPTIME_SEC = float(os.environ.get("MQTT_READY_MIN_UPTIME_SEC", "3600"))
MQTT_SEED_FROM_MESHMONITOR = os.environ.get(
    "MQTT_SEED_FROM_MESHMONITOR", "1"
).strip().lower() not in ("0", "false", "no", "off")
NODES_STATE_PATH = os.environ.get("NODES_STATE_PATH", "").strip()
MQTT_STORE = None  # mqtt_nodes.NodeStore, started in main()

CACHE_LOCK = threading.Lock()
_RATE_LOCK = threading.Lock()
_RATE: dict[tuple[str, str], list[float]] = {}
_COVERAGE_SLOTS = threading.BoundedSemaphore(2)
_LINK_SLOTS = threading.BoundedSemaphore(2)
_NODES = {"t": 0.0, "data": [], "source": None}
_COVERAGE: dict[tuple, tuple[float, dict]] = {}
_GRIDS: dict[str, tuple[float, dict]] = {}
_SHARES: dict[str, tuple[float, dict]] = {}
_TERRAIN_CACHE: dict[tuple[int, int, int], bytes] = {}
_POOL = None
_POOL_WORKERS = 0
_LINKS: dict[tuple, tuple[float, dict]] = {}
_POINTS: dict[tuple, tuple[float, float | None]] = {}
_CACHE_TTL = 600.0
_MANUAL = {"mtime": None, "nodes": []}
_MANUAL_LOCK = threading.Lock()
_RF_SITE = {"mtime": None, "sites": {}}
_RF_FIX = {}
_RF_LOCK = threading.Lock()
_MM_RF: dict[str, dict] = {}


class UpstreamError(Exception):
    def __init__(self, status: int, message):
        self.status = status
        self.message = message
        super().__init__(str(message))


def log(message: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}", flush=True)


def _client_ip(handler) -> str:
    for header in ("CF-Connecting-IP", "X-Real-IP", "X-Forwarded-For"):
        value = handler.headers.get(header)
        if value:
            return value.split(",")[0].strip()
    return handler.client_address[0] if handler.client_address else "unknown"


def _rate_ok(ip: str, bucket: str, limit: int, window: float = 60.0) -> bool:
    """Cheap sliding-window limit for the two CPU-heavy endpoints."""
    now = time.time()
    key = (ip, bucket)
    with _RATE_LOCK:
        if len(_RATE) > 5000:
            _RATE.clear()
        times = [stamp for stamp in _RATE.get(key, []) if now - stamp < window]
        if len(times) >= limit:
            _RATE[key] = times
            return False
        times.append(now)
        _RATE[key] = times
    return True


def _json_request(path: str, method: str = "GET", body=None, timeout: float = 45.0):
    url = MESHMONITOR_URL + path
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(url, data=data, method=method)
    if MM_API_TOKEN:
        request.add_header("Authorization", f"Bearer {MM_API_TOKEN}")
    if data is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            content_type = response.headers.get("Content-Type", "")
            if "json" in content_type:
                return json.loads(raw)
            return raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw)
            message = payload.get("error") or payload.get("message") or payload
        except Exception:  # noqa: BLE001
            message = raw.decode("utf-8", "replace")[:300]
        raise UpstreamError(exc.code, message) from exc
    except urllib.error.URLError as exc:
        raise UpstreamError(502, f"MeshMonitor unreachable: {exc.reason}") from exc


def _bytes_request(path: str, timeout: float = 30.0) -> bytes:
    request = urllib.request.Request(MESHMONITOR_URL + path)
    if MM_API_TOKEN:
        request.add_header("Authorization", f"Bearer {MM_API_TOKEN}")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def _as_data(payload):
    """Unwrap MeshMonitor's {success, data} envelope when present."""
    if isinstance(payload, dict) and "data" in payload and payload.get("success") is not False:
        return payload["data"]
    return payload


def _clamp(value, low, high, fallback):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if not math.isfinite(number):
        return fallback
    return min(high, max(low, number))


COVERAGE_STOPS = [
    (10.0, (48, 178, 122, 138)),
    (0.0, (92, 190, 112, 120)),
    (-10.0, (188, 204, 92, 98)),
    (-20.0, (240, 156, 74, 60)),
    (-28.0, (236, 100, 100, 16)),
    (-34.0, (236, 100, 100, 0)),
]
_SNR_STOPS = np.array([c[0] for c in reversed(COVERAGE_STOPS)], dtype=np.float32)
_STOP_ORDER = list(reversed(COVERAGE_STOPS))  # ascending SNR for np.interp
_STOP_R = np.array([c[1][0] for c in _STOP_ORDER], dtype=np.float32)
_STOP_G = np.array([c[1][1] for c in _STOP_ORDER], dtype=np.float32)
_STOP_B = np.array([c[1][2] for c in _STOP_ORDER], dtype=np.float32)
_STOP_A = np.array([c[1][3] for c in _STOP_ORDER], dtype=np.float32)
_EMPTY_TILE_PNG: bytes | None = None


def coverage_rgba(snr: float):
    if snr >= COVERAGE_STOPS[0][0]:
        return COVERAGE_STOPS[0][1]
    if snr <= COVERAGE_STOPS[-1][0]:
        return (0, 0, 0, 0)
    for (s_hi, c_hi), (s_lo, c_lo) in zip(COVERAGE_STOPS, COVERAGE_STOPS[1:]):
        if s_lo <= snr <= s_hi:
            t = (snr - s_lo) / (s_hi - s_lo)
            return tuple(round(c_lo[i] + (c_hi[i] - c_lo[i]) * t) for i in range(4))
    return (0, 0, 0, 0)


def _empty_tile_png() -> bytes:
    global _EMPTY_TILE_PNG
    if _EMPTY_TILE_PNG is None:
        buffer = io.BytesIO()
        Image.fromarray(np.zeros((256, 256, 4), dtype=np.uint8), "RGBA").save(
            buffer, format="PNG", compress_level=3
        )
        _EMPTY_TILE_PNG = buffer.getvalue()
    return _EMPTY_TILE_PNG


def _coverage_tile_png(grid: dict, z: int, x: int, y: int) -> bytes:
    """Render one 256 px XYZ tile from the computed coverage grid.

    A raster tile source (rather than an image source) is what lets MapLibre
    drape the overlay correctly across 3D-terrain tiles; an image source gets
    clipped at the DEM tile containing its centre.
    """
    size = 256
    world = 1 << z
    lon_w = x / world * 360.0 - 180.0
    lon_e = (x + 1) / world * 360.0 - 180.0
    lat_n = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * y / world))))
    lat_s = math.degrees(math.atan(math.sinh(math.pi * (1.0 - 2.0 * (y + 1) / world))))

    u = (np.arange(size, dtype=np.float64) + 0.5) / size
    lons = lon_w + u * (lon_e - lon_w)
    lats = lat_n + u * (lat_s - lat_n)

    snr = np.asarray(grid["snr"], dtype=np.float32)
    snr = np.where(snr <= -900.0, -60.0, snr)
    grid_n = snr.shape[0]
    row = (grid["max_lat"] - lats) / grid["lat_step"] - 0.5
    col = (lons - grid["min_lon"]) / grid["lon_step"] - 0.5
    row_ok = (row >= 0.0) & (row <= grid_n - 1)
    col_ok = (col >= 0.0) & (col <= grid_n - 1)
    row = np.clip(row, 0.0, grid_n - 1)
    col = np.clip(col, 0.0, grid_n - 1)
    r0 = np.floor(row).astype(np.int32)
    c0 = np.floor(col).astype(np.int32)
    r1 = np.minimum(r0 + 1, grid_n - 1)
    c1 = np.minimum(c0 + 1, grid_n - 1)
    fr = (row - r0)[:, None]
    fc = (col - c0)[None, :]
    rr0 = r0[:, None]
    rr1 = r1[:, None]
    cc0 = c0[None, :]
    cc1 = c1[None, :]
    top = snr[rr0, cc0] * (1.0 - fc) + snr[rr0, cc1] * fc
    bottom = snr[rr1, cc0] * (1.0 - fc) + snr[rr1, cc1] * fc
    values = top * (1.0 - fr) + bottom * fr
    mask = row_ok[:, None] & col_ok[None, :]

    rgba = np.empty((size, size, 4), dtype=np.uint8)
    rgba[:, :, 0] = np.interp(values, _SNR_STOPS, _STOP_R).astype(np.uint8)
    rgba[:, :, 1] = np.interp(values, _SNR_STOPS, _STOP_G).astype(np.uint8)
    rgba[:, :, 2] = np.interp(values, _SNR_STOPS, _STOP_B).astype(np.uint8)
    rgba[:, :, 3] = np.where(
        mask, np.interp(values, _SNR_STOPS, _STOP_A), 0.0
    ).astype(np.uint8)

    buffer = io.BytesIO()
    Image.fromarray(rgba, "RGBA").save(buffer, format="PNG", compress_level=3)
    return buffer.getvalue()


def get_terrain_tile(z: int, x: int, y: int) -> bytes:
    """Fetch a DEM tile with retries and a small in-process cache.

    A transient upstream failure used to become a hole in the 3D-terrain mesh,
    and a hole clips the draped coverage raster at that tile edge.
    """
    key = (z, x, y)
    with CACHE_LOCK:
        cached = _TERRAIN_CACHE.get(key)
        if cached is not None:
            _TERRAIN_CACHE[key] = _TERRAIN_CACHE.pop(key)
            return cached
    last_exc = None
    for attempt in range(3):
        try:
            data = _bytes_request(f"/api/elevation/tiles/{z}/{x}/{y}", timeout=20.0)
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < 2:
                time.sleep(0.2 * (attempt + 1))
    else:
        raise UpstreamError(502, f"terrain tile unavailable: {z}/{x}/{y}") from last_exc
    with CACHE_LOCK:
        if len(_TERRAIN_CACHE) >= 768:
            _TERRAIN_CACHE.pop(next(iter(_TERRAIN_CACHE)))
        _TERRAIN_CACHE[key] = data
    return data


def _cache_get(store: dict, key, ttl: float = _CACHE_TTL):
    now = time.time()
    with CACHE_LOCK:
        entry = store.get(key)
        if entry and now - entry[0] < ttl:
            return entry[1]
        if entry:
            store.pop(key, None)
    return None


def _cache_put(store: dict, key, value) -> None:
    with CACHE_LOCK:
        if len(store) > 512:
            store.clear()
        store[key] = (time.time(), value)


def _load_manual_nodes() -> list[dict]:
    """Read the fixed router sites, re-reading when the file changes."""
    path = MANUAL_NODES_PATH
    if not path:
        return []
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return []
    with _MANUAL_LOCK:
        if _MANUAL["mtime"] == mtime:
            return _MANUAL["nodes"]
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as exc:  # noqa: BLE001
        log(f"manual nodes: could not load {path}: {exc}")
        return []
    if isinstance(raw, dict):
        raw = raw.get("nodes") or []
    nodes = []
    for item in raw if isinstance(raw, list) else []:
        try:
            node_id = str(item["id"])
            lat = float(item["lat"])
            lon = float(item["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        nodes.append(
            {
                "id": node_id,
                "name": item.get("name") or node_id,
                "short": item.get("short") or "",
                "lat": lat,
                "lon": lon,
                "role": item.get("role"),
                "public_exact": bool(item.get("public_exact")),
            }
        )
    with _MANUAL_LOCK:
        _MANUAL["mtime"] = mtime
        _MANUAL["nodes"] = nodes
    log(f"manual nodes: loaded {len(nodes)} from {path}")
    return nodes


def _apply_manual_nodes(nodes: list[dict]) -> list[dict]:
    """Merge the fixed router sites into the active node feed.

    Manual entries are authoritative for position/name/role so these routers do
    not disappear when MeshMonitor is removed and MQTT never carries a position.
    An entry that is absent from the feed is added with a current lastHeard so it
    stays eligible for link checks.
    """
    manual = _load_manual_nodes()
    if not manual:
        return nodes
    now = time.time()
    by_id = {node.get("id"): node for node in nodes if node.get("id")}
    for entry in manual:
        existing = by_id.get(entry["id"])
        if existing is not None:
            existing["name"] = entry["name"] or existing.get("name")
            existing["short"] = entry["short"] or existing.get("short") or ""
            if entry["role"] is not None:
                existing["role"] = entry["role"]
            existing["lat"] = entry["lat"]
            existing["lon"] = entry["lon"]
            existing["_public_exact"] = bool(entry.get("public_exact"))
        else:
            nodes.append(
                {
                    "id": entry["id"],
                    "name": entry["name"] or entry["id"],
                    "short": entry["short"] or "",
                    "lat": entry["lat"],
                    "lon": entry["lon"],
                    "role": entry["role"],
                    "ground": None,
                    "lastHeard": now,
                    "hops": None,
                    "snr": None,
                    "viaMqtt": True,
                    "_public_exact": bool(entry.get("public_exact")),
                }
            )
    return nodes


_PUBLIC_NODE_KEYS = (
    "id", "name", "short", "lat", "lon", "role",
    "ground", "lastHeard", "hops", "snr", "viaMqtt",
)


def _quantize_public_coord(value: float, bits: int) -> float:
    """Snap a coordinate to the center of a Meshtastic precision cell."""
    units = int(round(float(value) * 1e7))
    step = 1 << (32 - bits)
    cell = math.floor(units / step)
    return (cell * step + step / 2) / 1e7


def _fuzz_public_router(node: dict) -> dict:
    """Cap public router dots at PUBLIC_ROUTER_PRECISION_BITS.

    Owners may report tighter positions (14/15-bit). Those stay internal for RF;
    the public marker is deliberately moved to a coarser 11/12-bit cell.
    """
    if node.get("_public_exact") or node.get("role") not in (2, 3, 4, 11):
        return node
    try:
        lat = float(node["lat"])
        lon = float(node["lon"])
    except (KeyError, TypeError, ValueError):
        return node
    bits = _rf_hint(node.get("id")).get("precisionBits")
    try:
        bits = int(bits)
    except (TypeError, ValueError):
        bits = None
    target = (
        min(bits, PUBLIC_ROUTER_PRECISION_BITS)
        if bits is not None and 1 <= bits <= 32
        else PUBLIC_ROUTER_PRECISION_BITS
    )
    step = 1 << (32 - target)
    # Meshtastic positions can be cell centers (step/2) or corners (0).
    valid_offsets = (0, step // 2)
    if (
        int(round(lat * 1e7)) % step in valid_offsets
        and int(round(lon * 1e7)) % step in valid_offsets
    ):
        return node
    fuzzed = dict(node)
    fuzzed["lat"] = _quantize_public_coord(lat, target)
    fuzzed["lon"] = _quantize_public_coord(lon, target)
    return fuzzed


def _public_nodes(nodes: list[dict]) -> list[dict]:
    """Drop internal RF fields and fuzz router dots before serving publicly."""
    public = []
    for node in nodes:
        fuzzed = _fuzz_public_router(node)
        public.append({key: fuzzed.get(key) for key in _PUBLIC_NODE_KEYS})
    return public


def _filter_map_nodes(nodes: list[dict]) -> list[dict]:
    """Hide map markers older than MAP_NODE_MAX_AGE_HOURS.

    This only affects the /api/nodes map payload; the link API keeps its own
    maxAgeHours parameter.
    """
    if MAP_NODE_MAX_AGE_HOURS <= 0:
        return nodes
    now = time.time()
    recent = []
    for node in nodes:
        heard = node.get("lastHeard")
        try:
            age_hours = (now - float(heard)) / 3600.0
        except (TypeError, ValueError):
            continue
        if age_hours <= MAP_NODE_MAX_AGE_HOURS:
            recent.append(node)
    return recent


def _load_rf_sites() -> dict:
    """Internal exact site corrections; re-read when the file changes."""
    path = RF_SITES_PATH
    if not path:
        return {}
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return {}
    with _RF_LOCK:
        if _RF_SITE["mtime"] == mtime:
            return _RF_SITE["sites"]
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = json.load(handle)
    except (OSError, ValueError) as exc:  # noqa: BLE001
        log(f"rf sites: could not load {path}: {exc}")
        return {}
    if isinstance(raw, dict):
        raw = raw.get("sites") or []
    sites = {}
    for item in raw if isinstance(raw, list) else []:
        try:
            node_id = str(item["id"])
        except (KeyError, TypeError):
            continue
        lat, lon = item.get("lat"), item.get("lon")
        altitude = item.get("altM", item.get("altitude"))
        try:
            lat = float(lat) if lat is not None else None
            lon = float(lon) if lon is not None else None
            altitude = float(altitude) if altitude is not None else None
        except (TypeError, ValueError):
            continue
        if lat is None or lon is None:
            if altitude is None:
                continue
            sites[node_id] = {"lat": None, "lon": None, "altitude": altitude}
        else:
            sites[node_id] = {"lat": lat, "lon": lon, "altitude": altitude}
    with _RF_LOCK:
        _RF_SITE["mtime"] = mtime
        _RF_SITE["sites"] = sites
    if sites:
        log(f"rf sites: loaded {len(sites)} internal site corrections from {path}")
    return sites


def _precision_radius_deg(bits) -> float | None:
    """Half-cell uncertainty in degrees for a Meshtastic precision-bits value."""
    try:
        bits = int(bits)
    except (TypeError, ValueError):
        return None
    if bits <= 0 or bits > 32:
        return None
    return (2 ** (32 - bits)) * 1e-7 / 2.0


def _clearance_tier(clearance: float | None) -> str:
    if clearance is None:
        return "unknown"
    if clearance >= CLEARANCE_LOS_MIN:
        return "los"
    if clearance >= CLEARANCE_DIFFRACTION_MIN:
        return "diffraction"
    return "blocked"


def _coverage_display_snr(snr: float, clearance: float | None) -> float:
    """Cap blocked/diffraction-only cells so the heatmap cannot paint them green."""
    tier = _clearance_tier(clearance)
    if tier == "blocked":
        return min(snr, COVERAGE_BLOCKED_SNR)
    if tier in ("diffraction", "unknown"):
        return min(snr, COVERAGE_DIFFRACTION_SNR)
    return snr


def _rf_hint(node_id: str) -> dict:
    hint = None
    if MQTT_STORE is not None:
        hint = MQTT_STORE.rf_hint(node_id)
    if hint is None:
        with _RF_LOCK:
            stored = _MM_RF.get(node_id)
            hint = dict(stored) if stored else None
    return hint or {}


def _effective_endpoint(node: dict) -> tuple[float, float, float | None]:
    """Internal receiver position/altitude for RF modelling only.

    Priority: exact site correction -> reported-altitude peak-snap -> fuzzed
    point. The returned coordinates are never written to any public response.
    """
    lat, lon = float(node["lat"]), float(node["lon"])
    hint = _rf_hint(node.get("id"))
    site = _load_rf_sites().get(node.get("id")) or {}
    site_alt = site.get("altitude")
    reported_alt = hint.get("altitude")
    try:
        site_alt = float(site_alt) if site_alt is not None else None
        reported_alt = float(reported_alt) if reported_alt is not None else None
    except (TypeError, ValueError):
        site_alt = reported_alt = None

    # Reported altitude is used to find the ridge/summit for peak-snap, but
    # unless explicitly configured or RF_USE_REPORTED_ALTITUDE is set, it is
    # not treated as an antenna height. That keeps SJH from getting a 42 m
    # phantom mast.
    snap_alt = site_alt if site_alt is not None else reported_alt
    return_alt = site_alt
    if return_alt is None and RF_USE_REPORTED_ALTITUDE:
        return_alt = reported_alt

    # Owners with tighter reported positions should drive the RF model even
    # though the public marker is capped at 11/12-bit precision.
    try:
        base_lat = float(hint["lat"]) if hint.get("lat") is not None else lat
        base_lon = float(hint["lon"]) if hint.get("lon") is not None else lon
    except (KeyError, TypeError, ValueError):
        base_lat, base_lon = lat, lon

    if site.get("lat") is not None and site.get("lon") is not None:
        return float(site["lat"]), float(site["lon"]), return_alt
    if not RF_ALT_CORRECTION:
        return base_lat, base_lon, None
    if not RF_PEAK_SNAP or node.get("role") not in (2, 3, 4, 11):
        return base_lat, base_lon, return_alt
    try:
        if int(hint.get("precisionBits")) >= RF_TRUSTED_PRECISION_BITS:
            return base_lat, base_lon, return_alt
    except (TypeError, ValueError):
        pass

    radius = _precision_radius_deg(hint.get("precisionBits"))
    if radius is None:
        return base_lat, base_lon, return_alt
    radius = min(radius, RF_SNAP_MAX_RADIUS_KM / 111.32)
    if radius <= 0:
        return base_lat, base_lon, return_alt

    key = (
        node.get("id"), round(base_lat, 5), round(base_lon, 5),
        round(snap_alt or 0.0, 1), hint.get("precisionBits"),
    )
    now = time.time()
    with _RF_LOCK:
        cached = _RF_FIX.get(key)
        if cached and now - cached[0] < RF_SNAP_CACHE_SEC:
            return cached[1], cached[2], return_alt

    base = dem.sample(_bytes_request, base_lat, base_lon)
    if base is None or snap_alt is None or snap_alt - base < RF_SNAP_MIN_GAP_M:
        with _RF_LOCK:
            _RF_FIX[key] = (now, base_lat, base_lon)
        return base_lat, base_lon, return_alt

    # Search the uncertainty disk for the terrain point closest to the
    # reported device altitude (a summit for a router that was fuzzed off-peak).
    coslat = max(0.5, math.cos(math.radians(base_lat)))
    # Coarse fuzz (e.g. 12-bit, ~5.8 km half-cell) needs a finer grid over the
    # larger disk or the summit falls between samples.
    if radius * 111.32 > 2.5:
        steps = tuple(i / 4.0 for i in range(-4, 5))
    else:
        steps = (-1.0, -0.5, 0.0, 0.5, 1.0)
    best = None
    for di in steps:
        for dj in steps:
            if di * di + dj * dj > 1.0:
                continue
            plat = base_lat + di * radius
            plng = base_lon + dj * radius / coslat
            elevation = dem.sample(_bytes_request, plat, plng)
            if elevation is None:
                continue
            score = abs(elevation - snap_alt)
            if best is None or score < best[0]:
                best = (score, plat, plng)
    if best is None or best[0] > 120.0:
        with _RF_LOCK:
            _RF_FIX[key] = (now, base_lat, base_lon)
        return base_lat, base_lon, return_alt
    with _RF_LOCK:
        _RF_FIX[key] = (now, best[1], best[2])
    return best[1], best[2], return_alt


def _fetch_meshmonitor_nodes() -> list[dict]:
    payload = _json_request(
        f"/api/sources/{urllib.parse.quote(SOURCE_ID)}/nodes", timeout=25.0
    )
    if isinstance(payload, dict):
        payload = payload.get("data") or payload.get("nodes") or []
    if not isinstance(payload, list):
        payload = []

    nodes = []
    rf_hints = {}
    for node in payload:
        if node.get("nodeId") in IGNORED_NODE_IDS:
            continue
        lat = node.get("latitude")
        lon = node.get("longitude")
        if lat is None or lon is None:
            continue
        if node.get("hideFromMap"):
            continue
        if not (
            REGION_MIN_LAT <= float(lat) <= REGION_MAX_LAT
            and REGION_MIN_LON <= float(lon) <= REGION_MAX_LON
        ):
            continue
        nodes.append(
            {
                "id": node.get("nodeId"),
                "name": node.get("longName")
                or node.get("shortName")
                or node.get("nodeId"),
                "short": node.get("shortName") or "",
                "lat": float(lat),
                "lon": float(lon),
                "role": node.get("role"),
                "ground": node.get("groundElevation"),
                "lastHeard": node.get("lastHeard"),
                "hops": node.get("hopsAway"),
                "snr": node.get("snr"),
                "viaMqtt": bool(node.get("viaMqtt")),
                # Internal-only; stripped by _public_nodes before serving.
                "_altitude": node.get("altitude"),
                "_precisionBits": node.get("positionPrecisionBits"),
            }
        )
        rf_hints[node.get("nodeId")] = {
            "lat": float(lat),
            "lon": float(lon),
            "altitude": node.get("altitude"),
            "precisionBits": node.get("positionPrecisionBits"),
        }
    with _RF_LOCK:
        _MM_RF.clear()
        _MM_RF.update(rf_hints)
    return nodes


def get_nodes(force: bool = False) -> list[dict]:
    now = time.time()
    with CACHE_LOCK:
        if not force and now - _NODES["t"] < 30.0:
            return _NODES["data"]

    mode = NODE_SOURCE
    mqtt = MQTT_STORE
    meshmonitor_nodes = None
    meshmonitor_error = None

    # Once MQTT has proven itself healthy, stop polling MeshMonitor entirely so
    # the Tailscale dependency can be removed later.
    if mode == "mqtt" or (
        mode == "auto" and mqtt is not None and mqtt.ever_ready and mqtt.is_healthy()
    ):
        nodes = mqtt.snapshot() if mqtt is not None else []
        source = "mqtt"
    else:
        if mode in ("auto", "meshmonitor"):
            try:
                meshmonitor_nodes = _fetch_meshmonitor_nodes()
            except Exception as exc:  # noqa: BLE001
                meshmonitor_error = exc
                log(f"meshmonitor node fetch failed: {exc}")

        if mode == "meshmonitor":
            if meshmonitor_nodes is None:
                if isinstance(meshmonitor_error, UpstreamError):
                    raise meshmonitor_error
                raise UpstreamError(
                    502, f"MeshMonitor unreachable: {meshmonitor_error}"
                )
            nodes, source = meshmonitor_nodes, "meshmonitor"
        elif mode == "mqtt":
            nodes = mqtt.snapshot() if mqtt is not None else []
            source = "mqtt"
        else:  # auto
            reference = len(meshmonitor_nodes) if meshmonitor_nodes is not None else None
            if mqtt is not None:
                ready, reasons = mqtt.readiness(reference)
            else:
                ready, reasons = False, ["mqtt disabled"]
            if ready:
                nodes, source = mqtt.snapshot(), "mqtt"
            elif meshmonitor_nodes is not None:
                nodes, source = meshmonitor_nodes, "meshmonitor"
                log(f"node source: meshmonitor ({'; '.join(reasons)})")
            elif mqtt is not None and mqtt.stats()["positioned"] > 0:
                nodes, source = mqtt.snapshot(), "mqtt"
                log(
                    "node source: mqtt (MeshMonitor unavailable, not yet ready: "
                    + "; ".join(reasons)
                    + ")"
                )
            else:
                if isinstance(meshmonitor_error, UpstreamError):
                    raise meshmonitor_error
                raise UpstreamError(
                    502, f"no node source available: {meshmonitor_error}"
                )

    nodes = _public_nodes(
        [
            node
            for node in _apply_manual_nodes(list(nodes))
            if node.get("id") not in IGNORED_NODE_IDS
        ]
    )

    with CACHE_LOCK:
        _NODES["t"] = time.time()
        _NODES["data"] = nodes
        _NODES["source"] = source
    log(f"loaded {len(nodes)} positioned nodes from {source}")
    return nodes


def point_elevation(lat: float, lng: float):
    key = (round(lat, 4), round(lng, 4))
    cached = _cache_get(_POINTS, key)
    if cached is not None:
        return cached
    try:
        elevation = dem.sample(_bytes_request, lat, lng, z=12)
    except Exception as exc:  # noqa: BLE001
        log(f"point elevation failed for {lat},{lng}: {exc}")
        elevation = None
    _cache_put(_POINTS, key, elevation)
    return elevation


def _params(body: dict) -> dict:
    # The dropped-pin antenna (TX) is configurable; other nodes default to the
    # 2 m consumer setup unless a caller explicitly supplies rxHeightM.
    tx_height = _clamp(body.get("txHeightM"), 0.0, 1000.0, DEFAULT_TX_HEIGHT_M)
    rx_height = _clamp(body.get("rxHeightM"), 0.0, 1000.0, DEFAULT_TX_HEIGHT_M)
    return {
        "txHeightM": tx_height,
        "rxHeightM": rx_height,
        "txPowerDbm": _clamp(body.get("txPowerDbm"), 20.0, 32.0, DEFAULT_BUDGET["txPowerDbm"]),
        "txGainDbi": _clamp(body.get("txGainDbi"), -10.0, 40.0, DEFAULT_BUDGET["txGainDbi"]),
        "rxGainDbi": _clamp(body.get("rxGainDbi"), -10.0, 40.0, DEFAULT_BUDGET["rxGainDbi"]),
        "lossesDb": _clamp(body.get("lossesDb"), 0.0, 40.0, DEFAULT_BUDGET["lossesDb"]),
        "sensitivityDbm": RX_SENSITIVITY_DBM,
        # Heuristic path adjustment: +6 dB for open water/coastal (marine paths
        # routinely beat a smooth-earth model), negative for clutter-heavy land.
        "environmentBoostDb": _clamp(body.get("environmentBoostDb"), -12.0, 12.0, 0.0),
        "radiusKm": DEFAULT_RADIUS_KM,
    }


def _params_key(params: dict) -> tuple:
    return tuple(sorted((k, round(float(v), 3)) for k, v in params.items()))


def radials_to_polygon(lat: float, lng: float, radials: list[dict]) -> dict | None:
    if not radials or len(radials) < 3:
        return None
    ordered = sorted(radials, key=lambda r: r.get("bearingDeg", 0.0))
    ring = []
    for radial in ordered:
        point_lat, point_lon = destination_point(
            lat, lng, float(radial.get("bearingDeg", 0.0)), max(0.0, float(radial.get("reachKm", 0.0))) * 1000.0
        )
        ring.append([round(point_lon, 6), round(point_lat, 6)])
    if ring and ring[0] != ring[-1]:
        ring.append(ring[0])
    return {
        "type": "Feature",
        "properties": {"kind": "coverage"},
        "geometry": {"type": "Polygon", "coordinates": [ring]},
    }


def _snap_off_seam(value: float, tile_deg: float = 360.0 / 4096.0, eps: float = 0.0007) -> float:
    """Nudge a point off an exact z12 tile boundary.

    A pin sitting on the seam can collapse the DEM sampling to one side; moving
    it a few tens of metres keeps the coverage grid on a single, ordinary tile.
    """
    rem = (value + 180.0) % tile_deg
    if rem < eps:
        return value + (eps - rem)
    if tile_deg - rem < eps:
        return value - (eps - (tile_deg - rem))
    return value


def _coverage_chunk(job: dict):
    """Evaluate a horizontal band of the coverage grid in a worker process."""
    grid_lat = job["grid_lat"]
    grid_lng = job["grid_lng"]
    min_lon = job["min_lon"]
    max_lon = job["max_lon"]
    max_lat = job["max_lat"]
    lat_step = job["lat_step"]
    lon_step = job["lon_step"]
    n = job["n"]
    radius_km = job["radius_km"]
    params = job["params"]
    row_start = job["row_start"]
    row_end = job["row_end"]
    manual_boost = params["environmentBoostDb"]

    if job["prefetch"]:
        band_max_lat = max_lat - row_start * lat_step
        band_min_lat = max_lat - row_end * lat_step
        dem.prefetch_area(
            _bytes_request, grid_lat, grid_lng, radius_km,
            band_min_lat, band_max_lat, min_lon, max_lon,
        )

    best = np.full((row_end - row_start, n), -999.0, dtype=np.float32)
    for row in range(row_start, row_end):
        local_row = row - row_start
        cell_lat = max_lat - (row + 0.5) * lat_step
        for col in range(n):
            cell_lng = min_lon + (col + 0.5) * lon_step
            distance_km = haversine_m(grid_lat, grid_lng, cell_lat, cell_lng) / 1000.0
            if distance_km > radius_km:
                continue
            if distance_km < 0.05:
                # Co-located TX/RX: strongest by definition.
                best[local_row, col] = 10.0
                continue
            samples_wanted = int(max(24, min(120, round(distance_km * 1.25))))
            _, samples = dem.profile(
                _bytes_request, grid_lat, grid_lng, cell_lat, cell_lng, samples_wanted
            )
            samples = landcover.apply_clutter_height(samples)
            clutter_loss_db, km_by_class = landcover.path_clutter(samples)
            boost_db, k_factor, _ = _environment_for_path(
                km_by_class, distance_km, manual_boost
            )
            link = evaluate_link(
                samples,
                FREQUENCY_HZ,
                params["txHeightM"],
                params["rxHeightM"],
                params["txPowerDbm"],
                params["txGainDbi"],
                params["rxGainDbi"],
                params["lossesDb"],
                params["sensitivityDbm"] - boost_db,
                clutter_loss_db=clutter_loss_db,
                k_factor=k_factor,
                diffraction_depth=2,
            )
            snr = link["receivedPowerDbm"] - NOISE_FLOOR_DBM
            best[local_row, col] = _coverage_display_snr(
                snr, link.get("worstClearanceRatio")
            )
    return row_start, best


def compute_coverage(body: dict) -> dict:
    try:
        lat = float(body["lat"])
        lng = float(body["lng"])
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(400, "lat and lng are required") from exc

    params = _params(body)
    cache_key = (round(lat, 6), round(lng, 6), _params_key(params))
    cached = _cache_get(_COVERAGE, cache_key, ttl=86400.0)
    if cached is not None:
        return cached

    radius_km = params["radiusKm"]
    grid_lat = _snap_off_seam(lat)
    grid_lng = _snap_off_seam(lng)
    # Coarsen the coverage grid beyond 100 km so a 200 km footprint stays
    # roughly 2x the cells of the old 100 km grid rather than 4x.
    if radius_km <= 60.0:
        cell_m = 1500.0
    elif radius_km <= 100.0:
        cell_m = 2500.0
    else:
        cell_m = 3500.0
    # The image bbox must be larger than the coverage circle, otherwise the
    # PNG boundary becomes a visible straight cut through the cloud.
    margin = 1.15
    n = max(21, min(201, int(round((2.0 * radius_km * 1000.0 * margin) / cell_m)) + 1))
    lat_span = (radius_km * 1000.0 * margin) / 111320.0
    lon_span = (radius_km * 1000.0 * margin) / (111320.0 * max(0.25, math.cos(math.radians(grid_lat))))
    min_lat, max_lat = grid_lat - lat_span, grid_lat + lat_span
    min_lon, max_lon = grid_lng - lon_span, grid_lng + lon_span
    lat_step = (2.0 * lat_span) / n
    lon_step = (2.0 * lon_span) / n

    rgba = np.zeros((n, n, 4), dtype=np.uint8)
    stats = {"strong": 0, "good": 0, "weak": 0, "blocked": 0, "cells": 0}
    lc_enabled = landcover.available()
    lc_name = landcover.LANDCOVER_NAME
    assumptions = [
        (
            f"Per-cell terrain + {lc_name} land-cover prediction; no buildings, multipath, or interference."
            if lc_enabled
            else "Per-cell terrain-only prediction (no land-cover grid is loaded); no buildings, multipath, or interference."
        ),
        "Deygout multi-edge diffraction plus ITU-R P.526 smooth-earth loss.",
        "Developed corridors add height-weighted urban attenuation; rising paths above rooftop level are penalized less.",
        "Green requires a geometric terrain line of sight (clearance ≥ 0 F1) and predicted SNR ≥ 0 dB.",
        "Shallow obstructions up to half a first-Fresnel zone below line of sight are capped as diffraction-only (amber), never green.",
        "Deep obstructions (clearance < -0.5 F1) are capped as blocked (red), even if the link budget would close.",
        (
            f"Area type is automatic from {lc_name}: paths that are ≥50% open water get marine +6 dB and k=1.6; manual overrides still work."
            if lc_enabled
            else "Automatic land-cover area type is unavailable; manual area-type overrides still work."
        ),
        f"Predicted SNR is received power relative to a {NOISE_FLOOR_DBM:.0f} dBm noise floor, capped at +10 dB.",
        f"Link budget: {params['txPowerDbm']:g} dBm TX, dropped-pin antenna "
        f"{params['txGainDbi']:g} dBi at {params['txHeightM']:g} m elevation above ground, "
        f"other nodes {params['rxGainDbi']:g} dBi at {params['rxHeightM']:g} m, "
        f"{params['sensitivityDbm']:.0f} dBm RX sensitivity (typical consumer Meshtastic).",
        f"Coverage footprint and node search are fixed at {DEFAULT_RADIUS_KM:g} km; the footprint uses a coarser grid beyond 100 km.",
        "Coverage is computed per cell and rendered as terrain-draped raster tiles; the link list is the precise point-to-point result.",
    ]
    if params["environmentBoostDb"]:
        assumptions.append(
            f"Extra environment adjustment: {params['environmentBoostDb']:+.0f} dB."
        )

    job_base = {
        "grid_lat": grid_lat,
        "grid_lng": grid_lng,
        "min_lon": min_lon,
        "max_lon": max_lon,
        "max_lat": max_lat,
        "lat_step": lat_step,
        "lon_step": lon_step,
        "n": n,
        "radius_km": radius_km,
        "params": params,
    }
    global _POOL, _POOL_WORKERS
    chunks = None
    if _POOL is not None:
        worker_count = max(1, min(_POOL_WORKERS, n))
        # Split by in-radius cell count, not equal rows: a circular footprint
        # has far more work in the middle rows, so equal-height bands leave
        # workers idle.
        row_work = []
        for row in range(n):
            cell_lat = max_lat - (row + 0.5) * lat_step
            count = 0
            for col in range(n):
                cell_lng = min_lon + (col + 0.5) * lon_step
                if haversine_m(grid_lat, grid_lng, cell_lat, cell_lng) / 1000.0 <= radius_km:
                    count += 1
            row_work.append(count)
        cumulative = np.cumsum(np.asarray(row_work, dtype=np.float64))
        total_work = float(cumulative[-1]) if len(cumulative) else 0.0
        bounds = [0]
        for part in range(1, worker_count):
            target = total_work * part / worker_count
            index = int(np.searchsorted(cumulative, target, side="left")) + 1
            index = max(bounds[-1] + 1, min(n, index))
            bounds.append(index)
        bounds.append(n)
        try:
            chunks = _POOL.map(
                _coverage_chunk,
                [
                    {
                        **job_base,
                        "row_start": bounds[i],
                        "row_end": bounds[i + 1],
                        "prefetch": True,
                    }
                    for i in range(worker_count)
                ],
            )
        except Exception as exc:  # noqa: BLE001
            log(f"coverage worker pool failed: {exc}; falling back to one process")
            try:
                _POOL.terminate()
            except Exception:  # noqa: BLE001
                pass
            _POOL = None
            _POOL_WORKERS = 0

    if chunks is None:
        dem.prefetch_area(
            _bytes_request, grid_lat, grid_lng, radius_km,
            min_lat, max_lat, min_lon, max_lon,
        )
        px, py = dem._global_pixel(grid_lat, grid_lng, dem.DEM_ZOOM)
        ox, oy = int(px // dem.TILE_SIZE), int(py // dem.TILE_SIZE)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                dem.get_tile(_bytes_request, dem.DEM_ZOOM, ox + dx, oy + dy)
        chunks = [
            _coverage_chunk(
                {**job_base, "row_start": 0, "row_end": n, "prefetch": False}
            )
        ]

    best = np.full((n, n), -999.0, dtype=np.float32)
    for row_start, chunk in chunks:
        best[row_start : row_start + chunk.shape[0], :] = chunk

    for row in range(n):
        for col in range(n):
            snr_raw = float(best[row, col])
            if snr_raw == -999.0:
                continue
            rgba[row, col] = coverage_rgba(snr_raw)
            if snr_raw >= 0:
                stats["strong"] += 1
            elif snr_raw >= -10:
                stats["good"] += 1
            elif snr_raw >= -20:
                stats["weak"] += 1
            else:
                stats["blocked"] += 1
            stats["cells"] += 1

    buffer = io.BytesIO()
    image = Image.fromarray(rgba, "RGBA").filter(ImageFilter.GaussianBlur(radius=0.6))
    image.save(buffer, format="PNG", optimize=True)
    png_base64 = base64.b64encode(buffer.getvalue()).decode("ascii")

    grid_id = uuid.uuid4().hex
    _cache_put(
        _GRIDS,
        grid_id,
        {
            "snr": best,
            "min_lon": min_lon,
            "max_lat": max_lat,
            "lon_step": lon_step,
            "lat_step": lat_step,
        },
    )

    result = {
        "origin": {"lat": lat, "lng": lng},
        "originElevation": point_elevation(lat, lng),
        "radiusKm": radius_km,
        "model": "dem+nlcd+deygout",
        "generatedAt": int(time.time() * 1000),
        "grid": {
            "id": grid_id,
            "bbox": [min_lon, min_lat, max_lon, max_lat],
            "width": n,
            "height": n,
            "cellM": cell_m,
            "tileMaxzoom": 11 if cell_m > 2000.0 else 12,
            "png": png_base64,
        },
        "stats": stats,
        "assumptions": assumptions,
        "params": params,
    }
    _cache_put(_COVERAGE, cache_key, result)
    return result


def _environment_for_path(km_by_class: dict, total_km: float, manual_boost: float):
    """Classify a path from NLCD cover; manual values are explicit overrides."""
    if abs(manual_boost - 6.0) < 0.01:
        return 6.0, 1.6, "forced marine"
    if abs(manual_boost) > 0.01:
        return manual_boost, DEFAULT_K_FACTOR, "forced land"
    water_km = km_by_class.get(0, 0.0) + km_by_class.get(11, 0.0)
    if total_km > 0 and water_km / total_km >= 0.5:
        return 6.0, 1.6, "auto marine"
    return 0.0, DEFAULT_K_FACTOR, "auto land"


def _evaluate_endpoint_profile(
    origin_lat: float,
    origin_lng: float,
    endpoint_lat: float,
    endpoint_lng: float,
    node_altitude: float | None,
    params: dict,
) -> dict | None:
    endpoint_distance_km = haversine_m(
        origin_lat, origin_lng, endpoint_lat, endpoint_lng
    ) / 1000.0
    samples_wanted = int(
        max(48, min(512, round(endpoint_distance_km * PROFILE_SAMPLES_PER_KM)))
    )
    _, samples = dem.profile(
        _bytes_request,
        origin_lat,
        origin_lng,
        endpoint_lat,
        endpoint_lng,
        samples_wanted,
    )
    if samples and RF_ALT_CORRECTION and node_altitude is not None:
        # Put the receiver antenna at the radio's reported altitude when it is
        # plausible, instead of just the DEM + 2 m at the fuzzed point.
        dem_end = samples[-1].get("elevation")
        if dem_end is None or -50.0 <= node_altitude - dem_end <= 1000.0:
            lifted = node_altitude - params["rxHeightM"]
            if dem_end is None or lifted > dem_end:
                samples[-1]["elevation"] = lifted
    samples = landcover.apply_clutter_height(samples)
    if len(samples) < 3:
        return None

    clutter_loss_db, km_by_class = landcover.path_clutter(samples)
    boost_db, k_factor, area_type = _environment_for_path(
        km_by_class, endpoint_distance_km, params["environmentBoostDb"]
    )
    link = evaluate_link(
        samples,
        FREQUENCY_HZ,
        params["txHeightM"],
        params["rxHeightM"],
        params["txPowerDbm"],
        params["txGainDbi"],
        params["rxGainDbi"],
        params["lossesDb"],
        params["sensitivityDbm"] - boost_db,
        clutter_loss_db=clutter_loss_db,
        k_factor=k_factor,
    )
    return {
        "link": link,
        "areaType": area_type,
        "endpointDistanceKm": endpoint_distance_km,
    }


def _uncertainty_disk(node: dict) -> tuple[list[tuple[float, float]], float] | None:
    """Possible positions inside the node's Meshtastic fuzz cell.

    Exact rf_sites.json coordinates and 15-bit+ reports are trusted and skipped.
    """
    if not RF_POSITION_UNCERTAINTY:
        return None
    site = _load_rf_sites().get(node.get("id")) or {}
    if site.get("lat") is not None and site.get("lon") is not None:
        return None
    hint = _rf_hint(node.get("id"))
    try:
        bits = int(hint.get("precisionBits"))
    except (TypeError, ValueError):
        return None
    if bits >= RF_TRUSTED_PRECISION_BITS:
        return None
    radius = _precision_radius_deg(bits)
    if not radius:
        return None
    try:
        base_lat = float(hint["lat"]) if hint.get("lat") is not None else float(node["lat"])
        base_lon = float(hint["lon"]) if hint.get("lon") is not None else float(node["lon"])
    except (KeyError, TypeError, ValueError):
        return None
    coslat = max(0.5, math.cos(math.radians(base_lat)))
    points = []
    for di in (-1.0, -0.5, 0.0, 0.5, 1.0):
        for dj in (-1.0, -0.5, 0.0, 0.5, 1.0):
            if di * di + dj * dj > 1.0:
                continue
            points.append((
                base_lat + di * radius,
                base_lon + dj * radius / coslat,
            ))
    return points, radius * 111.32


def _profile_and_evaluate(origin_lat: float, origin_lng: float, node: dict, params: dict) -> dict:
    # Distance reported to the browser uses the public (fuzzed) position; the
    # RF profile may be evaluated to an internal corrected endpoint.
    public_distance_km = haversine_m(
        origin_lat, origin_lng, node["lat"], node["lon"]
    ) / 1000.0
    center_lat, center_lon, center_altitude = _effective_endpoint(node)
    disk = _uncertainty_disk(node)
    evaluations = []
    position_radius_km = 0.0
    if disk is not None:
        points, position_radius_km = disk
        for plat, plng in points:
            evaluated = _evaluate_endpoint_profile(
                origin_lat, origin_lng, plat, plng, center_altitude, params
            )
            if evaluated is not None:
                evaluations.append(evaluated)
    else:
        evaluated = _evaluate_endpoint_profile(
            origin_lat, origin_lng, center_lat, center_lon, center_altitude, params
        )
        if evaluated is not None:
            evaluations.append(evaluated)

    if not evaluations:
        return {
            "id": node["id"],
            "name": node["name"],
            "short": node["short"],
            "lat": node["lat"],
            "lon": node["lon"],
            "role": node["role"],
            "distanceKm": round(public_distance_km, 2),
            "error": "no terrain profile",
        }

    for evaluated in evaluations:
        link = evaluated["link"]
        clearance = link["worstClearanceRatio"]
        evaluated["tier"] = _clearance_tier(clearance)
        evaluated["snrRaw"] = link["receivedPowerDbm"] - NOISE_FLOOR_DBM
        evaluated["likely"] = (
            evaluated["tier"] == "los" and evaluated["snrRaw"] >= 0.0
        )

    likely = [item for item in evaluations if item["likely"]]
    los = [item for item in evaluations if item["tier"] == "los"]
    diffraction = [item for item in evaluations if item["tier"] == "diffraction"]
    blocked = [item for item in evaluations if item["tier"] == "blocked"]
    tiers = {item["tier"] for item in evaluations}
    all_likely = len(likely) == len(evaluations)
    position_uncertain = len(tiers) > 1

    def rank(item):
        link = item["link"]
        return (
            link["marginDb"],
            link["worstClearanceRatio"]
            if link["worstClearanceRatio"] is not None
            else -99.0,
        )

    worst = min(evaluations, key=rank)
    best = max(evaluations, key=rank)
    worst_link = worst["link"]
    best_link = best["link"]
    snr_raw = worst["snrRaw"]
    snr_db = round(min(10.0, snr_raw), 1)

    if all_likely:
        clearance_tier = "los"
    elif len(tiers) == 1:
        clearance_tier = next(iter(tiers))
    else:
        clearance_tier = "uncertain"

    terrain_blocked = clearance_tier == "blocked"
    diffraction_only = clearance_tier == "diffraction" and best["snrRaw"] >= 0.0
    return {
        "id": node["id"],
        "name": node["name"],
        "short": node["short"],
        "lat": node["lat"],
        "lon": node["lon"],
        "role": node["role"],
        "distanceKm": round(public_distance_km, 2),
        "closes": all_likely,
        "terrainBlocked": terrain_blocked,
        "diffractionOnly": diffraction_only,
        "clearanceTier": clearance_tier,
        "positionUncertain": position_uncertain,
        "positionSamples": len(evaluations),
        "positionRadiusKm": round(position_radius_km, 1),
        "losSamples": len(los),
        "diffractionSamples": len(diffraction),
        "blockedSamples": len(blocked),
        "marginDb": worst_link["marginDb"],
        "bestMarginDb": best_link["marginDb"],
        "snrDb": snr_db,
        "bestSnrDb": round(min(10.0, best["snrRaw"]), 1),
        "areaType": worst["areaType"],
        "duplicates": node.get("duplicates", 1),
        "diffractionLossDb": worst_link["diffractionLossDb"],
        "blockagePenaltyDb": worst_link["blockagePenaltyDb"],
        "clutterLossDb": worst_link["clutterLossDb"],
        "freeSpaceLossDb": worst_link["freeSpaceLossDb"],
        "clearance": worst_link["worstClearanceRatio"],
        "bestClearance": best_link["worstClearanceRatio"],
        "hasDataGaps": worst_link["hasDataGaps"],
        "lastHeard": node.get("lastHeard"),
        "hops": node.get("hops"),
        "snr": node.get("snr"),
    }


def compute_links(body: dict) -> dict:
    try:
        lat = float(body["lat"])
        lng = float(body["lng"])
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(400, "lat and lng are required") from exc

    params = _params(body)
    max_distance_km = DEFAULT_MAX_DISTANCE_KM
    max_age_hours = _clamp(body.get("maxAgeHours"), 1.0, 8760.0, DEFAULT_MAX_AGE_HOURS)
    cache_key = (
        round(lat, 4),
        round(lng, 4),
        round(max_distance_km, 1),
        round(max_age_hours, 1),
        _params_key(params),
    )
    cached = _cache_get(_LINKS, cache_key, ttl=300.0)
    if cached is not None:
        return cached

    now = time.time()
    candidates = []
    for node in get_nodes():
        # Role 1 is Meshtastic "client muted": keep its map marker, but do not
        # evaluate or list it as a direct-link candidate.
        if node.get("role") == 1:
            continue
        distance_km = haversine_m(lat, lng, node["lat"], node["lon"]) / 1000.0
        if distance_km < 0.05 or distance_km > max_distance_km:
            continue
        heard = node.get("lastHeard")
        age_hours = (now - float(heard)) / 3600.0 if heard else 1e9
        if age_hours > max_age_hours:
            continue
        candidates.append((distance_km, age_hours, node))

    # MQTT often has several identities for the same physical site. Collapse
    # them before evaluation so one Gleep Base does not appear four times with
    # the same +60 dB result.
    def site_key(node: dict) -> tuple:
        return (round(node["lat"], 4), round(node["lon"], 4))

    def node_rank(item) -> tuple:
        _, _, node = item
        role = node.get("role")
        role_score = 2 if role in (2, 3, 4, 11) else 1 if role in (0, 1, 12) else 0
        name = node.get("name") or ""
        named = 1 if name and not name.startswith("!") else 0
        return (named, role_score, node.get("lastHeard") or 0)

    grouped: dict[tuple, list] = {}
    for item in candidates:
        grouped.setdefault(site_key(item[2]), []).append(item)

    unique_candidates = []
    for group in grouped.values():
        group.sort(key=node_rank, reverse=True)
        distance_km, age_hours, node = group[0]
        node = dict(node)
        node["duplicates"] = len(group)
        unique_candidates.append((distance_km, age_hours, node))

    candidates = unique_candidates
    within_range = len(candidates)
    candidates.sort(key=lambda item: item[0])
    candidates = candidates[:MAX_CANDIDATE_NODES]

    if candidates:
        lats = [lat] + [node["lat"] for _, _, node in candidates]
        lons = [lng] + [node["lon"] for _, _, node in candidates]
        dem.prefetch_bbox(_bytes_request, min(lats), max(lats), min(lons), max(lons))

    results = []
    if candidates:
        with ThreadPoolExecutor(max_workers=PROFILE_WORKERS) as pool:
            futures = {
                pool.submit(_profile_and_evaluate, lat, lng, node, params): node
                for _, _, node in candidates
            }
            for future in as_completed(futures):
                node = futures[future]
                try:
                    results.append(future.result())
                except Exception as exc:  # noqa: BLE001
                    results.append(
                        {
                            "id": node["id"],
                            "name": node["name"],
                            "short": node["short"],
                            "lat": node["lat"],
                            "lon": node["lon"],
                            "role": node["role"],
                            "distanceKm": round(haversine_m(lat, lng, node["lat"], node["lon"]) / 1000.0, 2),
                            "error": str(exc),
                        }
                    )

    results.sort(key=lambda r: (not r.get("closes", False), -r.get("marginDb", -1e9), r.get("distanceKm", 1e9)))

    features = []
    for result in results:
        # Only draw lines for links that actually close (predicted SNR >= 0).
        if "error" in result or not result.get("closes"):
            continue
        # Role 1 is Meshtastic "client muted": show its marker, but never draw
        # a link line to it.
        if result.get("role") == 1:
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "id": result["id"],
                    "name": result["short"] or result["name"],
                    "longName": result["name"],
                    "margin": result["marginDb"],
                    "snr": result.get("snrDb"),
                    "duplicates": result.get("duplicates", 1),
                    "closes": result["closes"],
                    "distanceKm": result["distanceKm"],
                },
                "geometry": {
                    "type": "LineString",
                    "coordinates": [[lng, lat], [result["lon"], result["lat"]]],
                },
            }
        )

    response = {
        "origin": {"lat": lat, "lng": lng},
        "params": params,
        "maxDistanceKm": max_distance_km,
        "candidateCount": len(candidates),
        "withinRangeCount": within_range,
        "reachableCount": sum(1 for r in results if r.get("closes")),
        "results": results,
        "lines": {"type": "FeatureCollection", "features": features},
        "assumptions": [
            "Direct point-to-point RF prediction; received messages may also arrive via relays.",
            "Role 1 client-muted nodes are shown on the map but excluded from direct link checks.",
            (
                f"Terrain plus {landcover.LANDCOVER_NAME} land-cover clutter; no buildings, multipath, or interference."
                if landcover.available()
                else "Terrain-only paths (no land-cover grid is loaded); no buildings, multipath, or interference."
            ),
            "Diffraction uses Deygout multi-edge plus ITU-R P.526 smooth-earth loss.",
            "Nodes without exact coordinates are sampled across their fuzzed position disk; mixed results are reported as position-uncertain, not likely.",
            f"Every node uses the same {max_distance_km:g} km search radius and a {params['rxHeightM']:g} m / {params['rxGainDbi']:g} dBi default antenna; the dropped pin uses {params['txHeightM']:g} m / {params['txGainDbi']:g} dBi and {RX_SENSITIVITY_DBM:.0f} dBm sensitivity.",
            f"Predicted SNR is received power relative to a {NOISE_FLOOR_DBM:.0f} dBm noise floor, capped at +10 dB.",
            f"Link budget: {params['txPowerDbm']:g} dBm TX, dropped-pin antenna "
            f"{params['txGainDbi']:g} dBi at {params['txHeightM']:g} m, other nodes "
            f"{params['rxGainDbi']:g} dBi at {params['rxHeightM']:g} m, "
            f"{params['sensitivityDbm']:.0f} dBm sensitivity, "
            f"environment {params['environmentBoostDb']:+.0f} dB.",
        ],
    }
    _cache_put(_LINKS, cache_key, response)
    return response


def _valid_share_id(value: str) -> bool:
    return 16 <= len(value) <= 64 and all(c in "0123456789abcdef" for c in value)


def _prune_shares() -> None:
    try:
        names = [n for n in os.listdir(SHARE_DIR) if n.endswith(".json")]
    except OSError:
        return
    now = time.time()
    for name in names:
        path = os.path.join(SHARE_DIR, name)
        try:
            if now - os.path.getmtime(path) > SHARE_TTL:
                os.remove(path)
        except OSError:
            pass


def create_share(body: dict) -> dict:
    try:
        lat = float(body["lat"])
        lng = float(body["lng"])
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError(400, "lat and lng are required") from exc
    params = _params(body)
    cache_key = (round(lat, 6), round(lng, 6), _params_key(params))
    coverage = _cache_get(_COVERAGE, cache_key, ttl=86400.0)
    if coverage is None:
        raise UpstreamError(409, "coverage result has expired; run it again before sharing")
    grid = _cache_get(_GRIDS, coverage["grid"]["id"], ttl=86400.0)
    if grid is None:
        raise UpstreamError(409, "coverage grid has expired; run it again before sharing")

    links = body.get("links")
    if not isinstance(links, dict) or "results" not in links:
        max_age_hours = _clamp(body.get("maxAgeHours"), 1.0, 8760.0, DEFAULT_MAX_AGE_HOURS)
        links_key = (
            round(lat, 4),
            round(lng, 4),
            round(DEFAULT_MAX_DISTANCE_KM, 1),
            round(max_age_hours, 1),
            _params_key(params),
        )
        links = _cache_get(_LINKS, links_key, ttl=300.0)
    if not isinstance(links, dict) or "results" not in links:
        raise UpstreamError(409, "link result has expired; run it again before sharing")

    share_id = uuid.uuid4().hex
    payload = {
        "version": 1,
        "id": share_id,
        "created": int(time.time()),
        "coverage": coverage,
        "links": links,
        "grid": {
            "snr": base64.b64encode(
                zlib.compress(grid["snr"].astype(np.float16).tobytes(), 6)
            ).decode("ascii"),
            "min_lon": grid["min_lon"],
            "max_lat": grid["max_lat"],
            "lon_step": grid["lon_step"],
            "lat_step": grid["lat_step"],
        },
    }
    os.makedirs(SHARE_DIR, exist_ok=True)
    path = os.path.join(SHARE_DIR, f"{share_id}.json")
    temporary = f"{path}.tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, separators=(",", ":"))
    os.replace(temporary, path)
    _cache_put(_SHARES, share_id, payload)
    _prune_shares()
    return {"id": share_id, "created": payload["created"]}


def load_share(share_id: str) -> dict:
    if not _valid_share_id(share_id):
        raise UpstreamError(400, "bad share id")
    payload = _cache_get(_SHARES, share_id, ttl=SHARE_TTL)
    if payload is None:
        path = os.path.join(SHARE_DIR, f"{share_id}.json")
        try:
            if os.path.getsize(path) > 4_000_000:
                raise ValueError("share too large")
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            raise UpstreamError(404, "shared result not found")
        if payload.get("version") != 1:
            raise UpstreamError(404, "shared result not found")
        _cache_put(_SHARES, share_id, payload)

    coverage = dict(payload["coverage"])
    grid_meta = dict(coverage.get("grid") or {})
    width = int(grid_meta.get("width") or 0)
    height = int(grid_meta.get("height") or 0)
    stored = payload.get("grid") or {}
    try:
        raw = zlib.decompress(base64.b64decode(stored["snr"]))
        snr = np.frombuffer(raw, dtype=np.float16)
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError(404, "shared result is corrupt") from exc
    if width <= 0 or height <= 0 or snr.size != width * height:
        raise UpstreamError(404, "shared result is corrupt")
    snr = snr.astype(np.float32).reshape(height, width)
    _cache_put(
        _GRIDS,
        share_id,
        {
            "snr": snr,
            "min_lon": stored["min_lon"],
            "max_lat": stored["max_lat"],
            "lon_step": stored["lon_step"],
            "lat_step": stored["lat_step"],
        },
    )
    grid_meta["id"] = share_id
    coverage["grid"] = grid_meta
    return {"coverage": coverage, "links": payload["links"]}


def map_style() -> dict:
    terrain_source = {
        "type": "raster-dem",
        "tiles": ["/api/terrain/{z}/{x}/{y}"],
        "encoding": "terrarium",
        "tileSize": 256,
        "maxzoom": 15,
    }
    hillshade = {
        "id": "hillshade",
        "type": "hillshade",
        "source": "terrain",
        "paint": {
            "hillshade-shadow-color": "#000000",
            "hillshade-highlight-color": "#31465a",
            "hillshade-accent-color": "#101820",
            "hillshade-exaggeration": 0.35,
        },
    }

    if CARTO_API_KEY:
        key = urllib.parse.quote(CARTO_API_KEY, safe="")
        sources = {
            "basemap": {
                "type": "raster",
                "tiles": [
                    f"https://basemaps.cartocdn.com/rastertiles/{CARTO_STYLE}/{{z}}/{{x}}/{{y}}.png?key={key}"
                ],
                "tileSize": 256,
                "maxzoom": 20,
                "attribution": "© OpenStreetMap contributors © CARTO",
            },
            "terrain": terrain_source,
        }
        layers = [
            {"id": "background", "type": "background", "paint": {"background-color": "#0a0f14"}},
            {"id": "basemap", "type": "raster", "source": "basemap", "paint": {"raster-opacity": 0.92}},
            hillshade,
        ]
    else:
        sources = {
            "basemap": {
                "type": "raster",
                "tiles": [
                    "https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}"
                ],
                "tileSize": 256,
                "maxzoom": 19,
                "attribution": "Esri, HERE, Garmin, © OpenStreetMap contributors",
            },
            "labels": {
                "type": "raster",
                "tiles": [
                    "https://server.arcgisonline.com/ArcGIS/rest/services/Reference/World_Boundaries_and_Places/MapServer/tile/{z}/{y}/{x}"
                ],
                "tileSize": 256,
                "maxzoom": 19,
                "attribution": "Esri",
            },
            "terrain": terrain_source,
        }
        layers = [
            {"id": "background", "type": "background", "paint": {"background-color": "#0a0f14"}},
            {"id": "basemap", "type": "raster", "source": "basemap", "paint": {"raster-opacity": 0.92}},
            hillshade,
            {"id": "labels", "type": "raster", "source": "labels", "paint": {"raster-opacity": 0.95}},
        ]

    return {
        "version": 8,
        "name": APP_TITLE,
        "sources": sources,
        "layers": layers,
        "terrain": {"source": "terrain", "exaggeration": 1.25},
    }


def public_config() -> dict:
    lc_enabled = landcover.available()
    return {
        "appTitle": APP_TITLE,
        "regionLabel": REGION_LABEL,
        "regionBounds": {
            "minLat": COVERAGE_MIN_LAT,
            "maxLat": COVERAGE_MAX_LAT,
            "minLon": COVERAGE_MIN_LON,
            "maxLon": COVERAGE_MAX_LON,
        },
        "map": {
            "center": [MAP_CENTER_LNG, MAP_CENTER_LAT],
            "zoom": MAP_ZOOM,
            "minZoom": MAP_MIN_ZOOM,
            "maxBounds": [
                [MAP_BOUNDS_MIN_LON, MAP_BOUNDS_MIN_LAT],
                [MAP_BOUNDS_MAX_LON, MAP_BOUNDS_MAX_LAT],
            ],
        },
        "shareOrigin": PUBLIC_SHARE_ORIGIN,
        "frequencyHz": FREQUENCY_HZ,
        "landcover": lc_enabled,
        "landcoverName": landcover.LANDCOVER_NAME if lc_enabled else "",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "CoverageViewer/0.1"

    def _send_json(self, status: int, payload) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, status: int, content_type: str, body: bytes, cache: str = "no-store") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", cache)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_static(self, path: str) -> None:
        if path == "/" or path.startswith("/s/"):
            path = "/index.html"
        candidate = os.path.normpath(os.path.join(STATIC_DIR, path.lstrip("/")))
        if not candidate.startswith(STATIC_DIR) or not os.path.isfile(candidate):
            self._send_json(404, {"error": "not found"})
            return
        content_type = mimetypes.guess_type(candidate)[0] or "application/octet-stream"
        with open(candidate, "rb") as handle:
            body = handle.read()
        self._send_bytes(200, content_type, body, cache="no-cache")

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            if path == "/api/config":
                self._send_json(200, public_config())
                return
            if path == "/api/health":
                with CACHE_LOCK:
                    active_source = _NODES.get("source")
                payload = {
                    "status": "ok",
                    "meshmonitor": MESHMONITOR_URL,
                    "nodeSource": NODE_SOURCE,
                    "activeNodeSource": active_source,
                }
                if MQTT_STORE is not None:
                    payload["mqtt"] = MQTT_STORE.stats()
                self._send_json(200, payload)
                return
            if path == "/api/nodes":
                self._send_json(
                    200,
                    {
                        "nodes": _filter_map_nodes(get_nodes()),
                        "updated": int(time.time() * 1000),
                    },
                )
                return
            if path == "/api/style":
                self._send_json(200, map_style())
                return
            if path == "/api/point":
                query = urllib.parse.parse_qs(parsed.query)
                lat = float(query["lat"][0])
                lng = float(query["lng"][0])
                self._send_json(200, {"lat": lat, "lng": lng, "elevation": point_elevation(lat, lng)})
                return
            if path.startswith("/api/coverage-tiles/"):
                parts = path.strip("/").split("/")
                if len(parts) != 6 or not parts[5].endswith(".png"):
                    self._send_json(400, {"error": "bad coverage tile path"})
                    return
                grid_id = parts[2]
                try:
                    z, x, y = int(parts[3]), int(parts[4]), int(parts[5][:-4])
                except ValueError as exc:
                    raise UpstreamError(400, "bad coverage tile coordinates") from exc
                if not (0 <= z <= 16 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
                    raise UpstreamError(400, "coverage tile out of range")
                grid = _cache_get(_GRIDS, grid_id, ttl=86400.0)
                if grid is None:
                    # A shared result can repopulate its grid after a restart.
                    try:
                        load_share(grid_id)
                        grid = _cache_get(_GRIDS, grid_id, ttl=86400.0)
                    except Exception:  # noqa: BLE001
                        grid = None
                if grid is not None:
                    _cache_put(_GRIDS, grid_id, grid)  # sliding TTL for open pages
                    body = _coverage_tile_png(grid, z, x, y)
                else:
                    body = _empty_tile_png()
                self._send_bytes(
                    200,
                    "image/png",
                    body,
                    cache="public, max-age=3600",
                )
                return
            if path.startswith("/api/share/"):
                self._send_json(200, load_share(path.rsplit("/", 1)[-1]))
                return
            if path.startswith("/api/terrain/"):
                parts = path.strip("/").split("/")
                if len(parts) != 5:
                    self._send_json(400, {"error": "bad terrain path"})
                    return
                z, x, y = parts[2], parts[3], parts[4]
                if not (z.isdigit() and x.isdigit() and y.isdigit()):
                    self._send_json(400, {"error": "bad tile coordinates"})
                    return
                image = get_terrain_tile(int(z), int(x), int(y))
                self._send_bytes(200, "image/png", image, cache="public, max-age=86400")
                return
            self._serve_static(path)
        except UpstreamError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            log(f"GET {path} failed: {exc}")
            self._send_json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 1_000_000:
                self._send_json(413, {"error": "body too large"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                body = {}

            ip = _client_ip(self)
            if path == "/api/share":
                if not _rate_ok(ip, "share", 20):
                    raise UpstreamError(429, "too many share requests; try again shortly")
                self._send_json(200, create_share(body))
                return
            if path == "/api/coverage":
                if not _rate_ok(ip, "coverage", 10) or not _rate_ok("*", "coverage", 20):
                    raise UpstreamError(429, "too many coverage requests; try again shortly")
                if not _COVERAGE_SLOTS.acquire(blocking=False):
                    raise UpstreamError(429, "coverage engine busy; try again shortly")
                try:
                    self._send_json(200, compute_coverage(body))
                finally:
                    _COVERAGE_SLOTS.release()
                return
            if path == "/api/links":
                if not _rate_ok(ip, "links", 6) or not _rate_ok("*", "links", 10):
                    raise UpstreamError(429, "too many link checks; try again shortly")
                if not _LINK_SLOTS.acquire(blocking=False):
                    raise UpstreamError(429, "link checker busy; try again shortly")
                try:
                    self._send_json(200, compute_links(body))
                finally:
                    _LINK_SLOTS.release()
                return
            self._send_json(404, {"error": "not found"})
        except json.JSONDecodeError:
            self._send_json(400, {"error": "invalid JSON body"})
        except UpstreamError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            log(f"POST {path} failed: {exc}")
            self._send_json(500, {"error": str(exc)})

    def log_message(self, fmt: str, *args) -> None:
        log(fmt % args)


def main() -> None:
    global _POOL, _POOL_WORKERS, MQTT_STORE
    dem.prune_disk_cache()
    workers = int(os.environ.get("COVERAGE_WORKERS", "3"))
    if workers > 1:
        try:
            _POOL = multiprocessing.get_context("fork").Pool(processes=workers)
            _POOL_WORKERS = workers
            log(f"coverage worker processes: {workers}")
        except Exception as exc:  # noqa: BLE001
            log(f"coverage worker pool unavailable: {exc}")
            _POOL = None
            _POOL_WORKERS = 0
    if not MM_API_TOKEN:
        log("warning: MM_API_TOKEN is empty; authenticated MeshMonitor endpoints will fail")

    if MQTT_ENABLED and not MQTT_TOPIC:
        log("mqtt: MQTT_ENABLED is set but MQTT_TOPIC is empty; ingester disabled")
    elif MQTT_ENABLED:
        try:
            psk = mqtt_nodes.load_psk(MQTT_PSK)
        except Exception as exc:  # noqa: BLE001
            log(f"mqtt: bad MQTT_PSK ({exc}); MQTT ingester disabled")
        else:
            MQTT_STORE = mqtt_nodes.NodeStore(
                url=MQTT_URL,
                topic=MQTT_TOPIC,
                username=MQTT_USERNAME,
                password=MQTT_PASSWORD,
                psk=psk,
                region=(
                    REGION_MIN_LAT,
                    REGION_MAX_LAT,
                    REGION_MIN_LON,
                    REGION_MAX_LON,
                ),
                min_nodes=MQTT_READY_MIN_NODES,
                ratio=MQTT_READY_RATIO,
                max_age=MQTT_READY_MAX_AGE_SEC,
                min_uptime=MQTT_READY_MIN_UPTIME_SEC,
                state_path=NODES_STATE_PATH,
                seed_from_meshmonitor=MQTT_SEED_FROM_MESHMONITOR,
                log=log,
            )
            MQTT_STORE.start(seed_fetcher=_fetch_meshmonitor_nodes)
            log(
                f"mqtt node store: {MQTT_URL} topic={MQTT_TOPIC} "
                f"psk={len(psk) * 8}bit seed={int(MQTT_SEED_FROM_MESHMONITOR)}"
            )
    if NODE_SOURCE == "mqtt" and MQTT_STORE is None:
        log("warning: NODE_SOURCE=mqtt but the MQTT ingester did not start")

    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    server.daemon_threads = True
    log(f"{APP_TITLE} on :{PORT} -> {MESHMONITOR_URL} (source {SOURCE_ID or 'unset'})")
    server.serve_forever()


if __name__ == "__main__":
    main()
