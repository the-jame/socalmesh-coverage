"""Land-cover clutter (NLCD 2021 class IDs) for the configured region.

The grid is a uint8 raster of NLCD class IDs, built with
``scripts/build_nlcd_grid.py`` (or any compatible tool) and mounted next to the
service. Sampling is nearest-neighbour; classes are categorical, not continuous.

Clutter losses are approximate 908.75 MHz excess-loss values for a path that
spends time in each class. They are deliberately conservative for developed
and forest classes and are intended to be calibrated against measured SNR.
"""

from __future__ import annotations

import json
import math
import os
import threading

try:
    import numpy as np
except ImportError:  # pragma: no cover
    np = None

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
URBAN_ATTENUATION_DB_PER_KM = float(os.environ.get("URBAN_ATTENUATION_DB_PER_KM", "1.0"))
GRID_PATH = os.environ.get(
    "LANDCOVER_GRID_PATH", os.path.join(DATA_DIR, "nlcd_grid.bin")
).strip()
META_PATH = os.environ.get(
    "LANDCOVER_META_PATH", os.path.join(DATA_DIR, "nlcd_grid.json")
).strip()
LANDCOVER_NAME = os.environ.get("LANDCOVER_NAME", "NLCD 2021").strip() or "NLCD 2021"

# Approximate 908.75 MHz excess loss by NLCD class.
CLUTTER_DB = {
    0: 0.0,    # no data / ocean
    11: 0.0,   # open water
    12: 0.0,   # ice/snow
    21: 2.0,   # developed, open space
    22: 4.0,   # developed, low intensity
    23: 7.0,   # developed, medium intensity
    24: 10.0,  # developed, high intensity
    31: 2.0,   # barren
    41: 7.0,   # deciduous forest
    42: 9.0,   # evergreen forest
    43: 8.0,   # mixed forest
    51: 2.0,   # dwarf scrub
    52: 2.0,   # shrub/scrub
    71: 1.0,   # grassland/herbaceous
    81: 1.0,   # pasture/hay
    82: 2.0,   # cultivated crops
    90: 5.0,   # woody wetlands
    95: 3.0,   # emergent herbaceous wetlands
}

_LOCK = threading.Lock()
_GRID = None
_META = None


def _load():
    global _GRID, _META
    if _GRID is not None:
        return _GRID, _META
    with _LOCK:
        if _GRID is not None:
            return _GRID, _META
        if (
            np is None
            or not GRID_PATH
            or not META_PATH
            or not os.path.exists(GRID_PATH)
            or not os.path.exists(META_PATH)
        ):
            _GRID = False
            _META = {}
            return _GRID, _META
        with open(META_PATH, "r", encoding="utf-8") as handle:
            _META = json.load(handle)
        width = int(_META["width"])
        height = int(_META["height"])
        _GRID = np.fromfile(GRID_PATH, dtype=np.uint8).reshape(height, width)
        return _GRID, _META


def available() -> bool:
    grid, _ = _load()
    return grid is not False


def class_at(lat: float, lng: float) -> int:
    grid, meta = _load()
    if grid is False:
        return 0
    width = grid.shape[1]
    height = grid.shape[0]
    col = int((lng - meta["min_lon"]) / (meta["max_lon"] - meta["min_lon"]) * width)
    row = int((meta["max_lat"] - lat) / (meta["max_lat"] - meta["min_lat"]) * height)
    if col < 0 or col >= width or row < 0 or row >= height:
        return 0
    return int(grid[row, col])


def loss_for_class(class_id: int) -> float:
    return CLUTTER_DB.get(class_id, 0.0)


def path_clutter(samples: list[dict]) -> tuple[float, dict]:
    """Distance-weighted average clutter loss along a profile.

    Returns (loss_db, class_seconds) where class_seconds maps class id to km.
    """
    if not samples or len(samples) < 2:
        return 0.0, {}
    grid, meta = _load()
    if grid is False:
        return 0.0, {}

    total = float(samples[-1]["distance"] - samples[0]["distance"])
    if total <= 0:
        return 0.0, {}

    acc = 0.0
    urban_extra = 0.0
    origin_elev = samples[0].get("elevation") or 0.0
    km_by_class: dict[int, float] = {}
    for i in range(1, len(samples)):
        seg = float(samples[i]["distance"] - samples[i - 1]["distance"])
        if seg <= 0:
            continue
        mid_lat = (samples[i]["lat"] + samples[i - 1]["lat"]) / 2.0
        mid_lng = (samples[i]["lng"] + samples[i - 1]["lng"]) / 2.0
        class_id = class_at(mid_lat, mid_lng)
        loss = loss_for_class(class_id)
        acc += loss * seg
        km_by_class[class_id] = km_by_class.get(class_id, 0.0) + seg / 1000.0

        # Rooftop-level urban attenuation. Once the path has climbed well above
        # the origin's clutter, buildings no longer attenuate it as strongly.
        if class_id in (21, 22, 23, 24):
            elev_mid = (samples[i].get("elevation") or 0.0) + (samples[i - 1].get("elevation") or 0.0)
            elev_mid /= 2.0
            rise = max(0.0, elev_mid - origin_elev)
            factor = 1.0 if rise <= 20.0 else max(0.15, math.exp(-(rise - 20.0) / 55.0))
            urban_extra += URBAN_ATTENUATION_DB_PER_KM * (seg / 1000.0) * factor

    return acc / total + urban_extra, km_by_class

# Typical clutter height above ground by NLCD class. This is used as an
# obstruction height in the terrain profile, so trees and buildings actually
# eclipse the Fresnel zone instead of only contributing a small average loss.
CLUTTER_HEIGHT_M = {
    0: 0.0,
    11: 0.0,
    12: 0.0,
    21: 2.0,
    22: 4.0,
    23: 7.0,
    24: 12.0,
    31: 0.5,
    41: 10.0,
    42: 12.0,
    43: 11.0,
    51: 1.0,
    52: 1.5,
    71: 0.5,
    81: 0.5,
    82: 1.0,
    90: 3.0,
    95: 2.0,
}


def apply_clutter_height(
    samples: list[dict], guard_m: float = 2000.0, cap_m: float = 12.0
) -> list[dict]:
    """Return a copy with interior terrain raised by land-cover clutter height.

    A guard band at both ends avoids turning a terminal mountain ridge or the
    local street clutter around the antenna into a false mid-path ridge. The cap
    keeps a single tall class from dominating the profile.
    """
    if not samples or len(samples) < 2:
        return samples
    out = [dict(sample) for sample in samples]
    total = out[-1]["distance"] - out[0]["distance"]
    for i in range(1, len(out) - 1):
        if out[i].get("elevation") is None:
            continue
        d1 = out[i]["distance"] - out[0]["distance"]
        d2 = total - d1
        if d1 < guard_m or d2 < guard_m:
            continue
        class_id = class_at(out[i]["lat"], out[i]["lng"])
        height = min(CLUTTER_HEIGHT_M.get(class_id, 0.0), cap_m)
        out[i]["elevation"] = out[i]["elevation"] + height
    return out
