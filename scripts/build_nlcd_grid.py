#!/usr/bin/env python3
"""Build an NLCD land-cover grid for Coverage Viewer.

Fetches NLCD 2021 land cover from the public MRLC WMS service, converts the
published class colors to NLCD class IDs, and writes the uint8 ``.bin`` grid
plus JSON metadata expected by ``app/landcover.py``.

Requires Python 3.10+ and Pillow (the same dependency the app already uses).
Only the conterminous US (L48 layer) is available through this default layer;
Alaska/Hawaii/PR layers can be selected with ``--layer``.

Example:
    python3 scripts/build_nlcd_grid.py \\
        --bbox -121.6 32.0 -113.4 36.6 \\
        --width 4096 \\
        --grid-out app/data/nlcd_region.bin
"""

from __future__ import annotations

import argparse
import io
import json
import math
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

try:
    from PIL import Image
except ImportError as exc:  # pragma: no cover
    raise SystemExit("Pillow is required (pip install pillow)") from exc

DEFAULT_WMS = "https://www.mrlc.gov/geoserver/mrlc_display/wms"
DEFAULT_LAYER = "NLCD_2021_Land_Cover_L48"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--bbox",
        nargs=4,
        type=float,
        metavar=("MIN_LON", "MIN_LAT", "MAX_LON", "MAX_LAT"),
        required=True,
        help="Geographic bounding box in WGS84 / EPSG:4326 order",
    )
    parser.add_argument("--width", type=int, default=4096, help="Output raster width in pixels")
    parser.add_argument(
        "--height",
        type=int,
        default=None,
        help="Output raster height in pixels (default: derived from bbox degree aspect)",
    )
    parser.add_argument("--grid-out", required=True, help="Path for the uint8 .bin output")
    parser.add_argument("--meta-out", default=None, help="Path for the JSON metadata (default: grid path with .json)")
    parser.add_argument("--layer", default=DEFAULT_LAYER, help="MRLC WMS layer name")
    parser.add_argument("--wms-url", default=DEFAULT_WMS, help="MRLC WMS endpoint")
    parser.add_argument("--tile-size", type=int, default=1024, help="WMS request tile size (pixels)")
    parser.add_argument("--timeout", type=float, default=60.0, help="HTTP timeout in seconds")
    parser.add_argument("--retries", type=int, default=3, help="Retries per WMS tile")
    return parser.parse_args()


def fetch(url: str, timeout: float, retries: int) -> bytes:
    last_error: Exception | None = None
    for attempt in range(1, max(1, retries) + 1):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            if attempt < max(1, retries):
                time.sleep(min(5, 1.5 * attempt))
    raise RuntimeError(f"failed to fetch {url}: {last_error}")


def load_palette(wms_url: str, layer: str, timeout: float, retries: int) -> dict[tuple[int, int, int], int]:
    query = urllib.parse.urlencode(
        {
            "service": "WMS",
            "version": "1.3.0",
            "request": "GetLegendGraphic",
            "layer": layer,
            "format": "application/json",
        }
    )
    legend = json.loads(fetch(f"{wms_url}?{query}", timeout, retries).decode("utf-8"))
    palette: dict[tuple[int, int, int], int] = {}
    for layer_info in legend.get("Legend", []):
        for rule in layer_info.get("rules", []):
            for symbolizer in rule.get("symbolizers", []):
                raster = symbolizer.get("Raster")
                if not isinstance(raster, dict):
                    continue
                entries = ((raster.get("colormap") or {}).get("entries") or [])
                for entry in entries:
                    try:
                        class_id = int(float(entry["quantity"]))
                        color = entry["color"].lstrip("#")
                        if len(color) != 6:
                            continue
                        rgb = tuple(int(color[i : i + 2], 16) for i in (0, 2, 4))
                        palette[rgb] = class_id
                    except (KeyError, TypeError, ValueError):
                        continue
    if not palette:
        raise RuntimeError("could not read a color palette from the WMS legend response")
    # The WMS fills out-of-coverage/ocean tiles with white; the app treats
    # class 0 (no data / ocean) as neutral.
    palette.setdefault((255, 255, 255), 0)
    return palette


def get_map(
    wms_url: str,
    layer: str,
    bbox: tuple[float, float, float, float],
    width: int,
    height: int,
    timeout: float,
    retries: int,
) -> Image.Image:
    min_lon, min_lat, max_lon, max_lat = bbox
    query = urllib.parse.urlencode(
        {
            "service": "WMS",
            "version": "1.1.1",
            "request": "GetMap",
            "layers": layer,
            "styles": "",
            "srs": "EPSG:4326",
            "bbox": f"{min_lon:.10f},{min_lat:.10f},{max_lon:.10f},{max_lat:.10f}",
            "width": width,
            "height": height,
            "format": "image/png",
            "transparent": "false",
        }
    )
    png = fetch(f"{wms_url}?{query}", timeout, retries)
    image = Image.open(io.BytesIO(png)).convert("RGB")
    if image.size != (width, height):
        raise RuntimeError(f"WMS returned {image.size}, expected {(width, height)}")
    return image


def main() -> None:
    args = parse_args()
    min_lon, min_lat, max_lon, max_lat = args.bbox
    if not (-180 <= min_lon < max_lon <= 180 and -90 <= min_lat < max_lat <= 90):
        raise SystemExit("invalid --bbox: use MIN_LON MIN_LAT MAX_LON MAX_LAT within EPSG:4326 bounds")
    if args.width < 1:
        raise SystemExit("--width must be positive")
    height = args.height
    if height is None:
        lon_span = max_lon - min_lon
        lat_span = max_lat - min_lat
        height = max(1, int(round(args.width * lat_span / lon_span)))
    if height < 1:
        raise SystemExit("--height must be positive")
    tile_size = max(64, min(2048, int(args.tile_size)))
    wms_url = args.wms_url.rstrip("?")

    print(f"reading NLCD palette from {args.layer} ...", flush=True)
    palette = load_palette(wms_url, args.layer, args.timeout, args.retries)
    print(f"palette colors: {len(palette)}; output: {args.width}x{height}", flush=True)

    grid = bytearray(args.width * height)
    scale_x = (max_lon - min_lon) / args.width
    scale_y = (max_lat - min_lat) / height
    total_tiles = math.ceil(args.width / tile_size) * math.ceil(height / tile_size)
    tile_no = 0

    for y0 in range(0, height, tile_size):
        tile_h = min(tile_size, height - y0)
        for x0 in range(0, args.width, tile_size):
            tile_w = min(tile_size, args.width - x0)
            tile_bbox = (
                min_lon + x0 * scale_x,
                max_lat - (y0 + tile_h) * scale_y,
                min_lon + (x0 + tile_w) * scale_x,
                max_lat - y0 * scale_y,
            )
            tile_no += 1
            print(f"tile {tile_no}/{total_tiles} at x={x0} y={y0} ({tile_w}x{tile_h}) ...", flush=True)
            image = get_map(
                wms_url,
                args.layer,
                tile_bbox,
                tile_w,
                tile_h,
                args.timeout,
                args.retries,
            )
            pixels = image.load()
            for row in range(tile_h):
                out_offset = (y0 + row) * args.width + x0
                for col in range(tile_w):
                    rgb = pixels[col, row]
                    class_id = palette.get(rgb)
                    if class_id is None:
                        raise RuntimeError(
                            f"unknown NLCD color {rgb} at output pixel ({x0 + col}, {y0 + row}); "
                            "the WMS layer palette may have changed"
                        )
                    grid[out_offset + col] = class_id & 0xFF

    grid_path = Path(args.grid_out)
    meta_path = Path(args.meta_out) if args.meta_out else grid_path.with_suffix(".json")
    grid_path.parent.mkdir(parents=True, exist_ok=True)
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    grid_path.write_bytes(bytes(grid))
    meta = {
        "min_lon": min_lon,
        "max_lon": max_lon,
        "min_lat": min_lat,
        "max_lat": max_lat,
        "width": args.width,
        "height": height,
    }
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {grid_path} ({len(grid)} bytes) and {meta_path}")


if __name__ == "__main__":
    main()
