> **AI disclosure:** This project was built for [SoCalMesh.org](https://socalmesh.org) / [socalme.sh](https://socalme.sh) by GLP, with the assistance of AI coding tools. Review and test the code and documentation independently before relying on it in production.

# Coverage Viewer

A terrain-aware RF coverage footprint and point-to-point link viewer built for
Meshtastic / LoRa mesh communities. Drop a coordinate, compute a 200 km
terrain/Fresnel/path-loss footprint, and see predicted link margins to nearby
live nodes on a 3D MapLibre map.

One deployment is configured for **one coverage region** (for example a city,
state, or country). Multiple regions can be self-hosted as separate instances
with different `.env` files and data directories.

## Features

- Terrain-aware coverage footprint using terrarium DEM tiles, Deygout
  diffraction, Fresnel clearance tiers, and optional land-cover clutter.
- Point-to-point link checks to recently heard nodes, including position
  uncertainty for fuzzed Meshtastic positions.
- Live node feed from MQTT and/or MeshMonitor.
- Configurable title, region bounds, map view, frequency, antenna gain and
  elevation controls.
- Shareable result links (`/s/<id>`) with saved snapshots.
- Optional NLCD 2021 land-cover raster generation for another region.

## Quick start

```bash
cp .env.example .env
# edit .env for your region, title, radio settings, and node sources
docker compose up -d --build
```

Open <http://127.0.0.1:8080>.

The compose file mounts a data directory read-only at `/app/data` inside the
container. By default it uses the bundled `example-data/` directory (empty node
and site overrides, no land-cover grid, so the model runs terrain-only). Set
`DATA_HOST_DIR` to your own directory containing optional:

- `manual_nodes.json` — fixed public/fuzzed router entries
- `rf_sites.json` — internal exact site corrections (never served publicly)
- `nlcd_region.bin` + `nlcd_region.json` — land-cover grid built with the helper
  script below

## Configuration

All settings are environment variables; see `.env.example` for a complete
starting template.

### Branding, region, and map

| Variable | Default | Meaning |
|---|---|---|
| `APP_TITLE` | `Coverage Viewer` | Page title and map style name |
| `REGION_LABEL` | `the configured coverage area` | Name shown in “Coverage is limited to …” |
| `PUBLIC_SHARE_ORIGIN` | same origin | Optional public origin used when copying share links (for example behind a LAN/Tailscale URL) |
| `REGION_MIN_LAT` / `MAX_LAT` | world | Node-feed latitude filter |
| `REGION_MIN_LON` / `MAX_LON` | world | Node-feed longitude filter |
| `COVERAGE_MIN_LAT` / `MAX_LAT` | falls back to `REGION_*` | Coordinates accepted by the UI |
| `COVERAGE_MIN_LON` / `MAX_LON` | falls back to `REGION_*` | Coordinates accepted by the UI |
| `MAP_CENTER_LAT` / `MAP_CENTER_LNG` | center of coverage bounds | Initial map center |
| `MAP_ZOOM` / `MAP_MIN_ZOOM` | `8` / `2` | Initial and minimum map zoom |
| `MAP_BOUNDS_MIN_LAT` / `MAX_LAT` | coverage bounds ±1° | Map pan bounds |
| `MAP_BOUNDS_MIN_LON` / `MAX_LON` | coverage bounds ±1° | Map pan bounds |

### Radio and model

| Variable | Default | Meaning |
|---|---|---|
| `FREQUENCY_HZ` | `908750000` | Link frequency (displayed in the header) |
| `NOISE_FLOOR_DBM` | `-120` | Receiver noise floor for predicted SNR |
| `URBAN_ATTENUATION_DB_PER_KM` | `1.0` | Developed corridor attenuation |
| `LANDCOVER_NAME` | `NLCD 2021` | Label used in model notes |
| `LANDCOVER_GRID_PATH` | `/app/data/nlcd_grid.bin` | uint8 class-ID grid; missing ⇒ terrain-only |
| `LANDCOVER_META_PATH` | `/app/data/nlcd_grid.json` | Grid bounds/width/height metadata |
| `MANUAL_NODES_PATH` | `/app/data/manual_nodes.json` | Fixed public/fuzzed node overrides |
| `RF_SITES_PATH` | `/app/data/rf_sites.json` | Internal exact site corrections |
| `IGNORED_NODE_IDS` | empty | Comma-separated retired node IDs hidden from the feed and seeding |

### Node feed

| Variable | Default | Meaning |
|---|---|---|
| `NODE_SOURCE` | `auto` | `auto`, `mqtt`, or `meshmonitor` |
| `MQTT_ENABLED` | `0` | Enable the direct MQTT ingester |
| `MQTT_URL` | `mqtt://mqtt.meshtastic.org:1883` | Broker URL (`mqtts://` enables TLS) |
| `MQTT_TOPIC` | empty | Meshtastic channel topic; required when MQTT is enabled |
| `MQTT_USERNAME` / `MQTT_PASSWORD` | public Meshtastic defaults | Broker credentials |
| `MQTT_PSK` | Meshtastic default | Channel key, hex or base64 (`AQ==` = default) |
| `MESHMONITOR_URL` | `http://127.0.0.1:3001` | MeshMonitor base URL (fallback/seeding) |
| `MM_API_TOKEN` | empty | MeshMonitor API token |
| `MM_SOURCE_ID` | empty | MeshMonitor source UUID supplying positions |

`auto` serves MeshMonitor nodes until the MQTT store passes its readiness gate,
then switches to MQTT. `mqtt` always uses the MQTT store; `meshmonitor` always
polls MeshMonitor.

### Compose / runtime

| Variable | Default | Meaning |
|---|---|---|
| `COVERAGE_BIND` | `127.0.0.1:8080` | Host bind for the web port |
| `NETWORK_EXTERNAL` / `NETWORK_NAME` | `false` / `coverage-net` | Use an existing shared Docker network when attaching a reverse proxy |
| `VOLUMES_EXTERNAL` | `false` | Reference pre-created share/DEM volumes |
| `DATA_HOST_DIR` | `./example-data` | Host directory mounted read-only at `/app/data` |
| `COVERAGE_WORKERS` | `3` | Coverage worker processes |
| `DEM_TILE_CACHE_MAX` | `1536` | Decoded DEM tiles cached per process |
| `CARTO_API_KEY` / `CARTO_STYLE` | empty / `dark_all` | Optional CARTO basemap; otherwise Esri World Dark Gray |

## Building an NLCD land-cover grid

The landed cover grid is optional. For US regions in the conterminous 48
states, the helper script downloads NLCD 2021 from the public MRLC WMS service
and writes the files the app expects. It uses only Python + Pillow (the same
dependencies as the app).

```bash
python3 scripts/build_nlcd_grid.py \
  --bbox -121.6 32.0 -113.4 36.6 \
  --width 4096 \
  --grid-out data/nlcd_region.bin
```

`--bbox` is `MIN_LON MIN_LAT MAX_LON MAX_LAT` in WGS84. The metadata JSON is
written next to the `.bin` unless `--meta-out` is set. Then point `.env` at the
files inside the container, for example:

```env
DATA_HOST_DIR=./data
LANDCOVER_GRID_PATH=/app/data/nlcd_region.bin
LANDCOVER_META_PATH=/app/data/nlcd_region.json
LANDCOVER_NAME=NLCD 2021
```

For areas outside the US or without a land-cover grid, leave the files absent
or set the paths empty; the app automatically falls back to terrain-only
coverage and says so in the model notes. NLCD data is produced by the
Multi-Resolution Land Characteristics Consortium (MRLC); retain appropriate
attribution when redistributing the grid.

## Privacy and data handling

- Public node positions use fuzzed coordinates in `manual_nodes.json` or in the
  live node feed. Exact owner-supplied site coordinates belong only in
  `rf_sites.json` (`RF_SITES_PATH`) and are never exposed by `/api/nodes`,
  `/api/links`, or share payloads.
- Do not commit `.env`, real node/site data, share snapshots, node caches, or
  generated private data; `.gitignore` and `app/.dockerignore` exclude them.
- Share snapshots live under `SHARE_DIR` and are retained for 90 days.

## API

- `GET /api/config` — public UI/branding/region/map/landcover config
- `GET /api/health` — service, node-source, and MQTT health
- `GET /api/nodes` — simplified live node field
- `GET /api/point?lat=&lng=` — ground elevation
- `GET /api/terrain/{z}/{x}/{y}` — DEM tile proxy
- `GET /api/style` — MapLibre style
- `POST /api/coverage` — `{lat,lng,txPowerDbm,txGainDbi,rxGainDbi,txHeightM,rxHeightM,environmentBoostDb}`
- `POST /api/links` — same, plus `maxAgeHours`
- `POST /api/share`, `GET /api/share/{id}` — create/read saved result links

Coverage and node search use a fixed 200 km radius; the footprint uses a 2.5 km
grid up to 100 km and a 3.5 km grid beyond that. The dropped-pin antenna uses
`txGainDbi`/`txHeightM`; other nodes default to 2 dBi / 2 m. RX sensitivity is
fixed at −130 dBm. Predicted SNR uses the configured noise floor and is capped
at +10 dB in the UI.

## Model caveats

Results use terrain elevation plus optional land-cover clutter. They do not
model buildings, foliage explicitly beyond clutter classes, multipath, or
interference, and real range can differ by tens of dB. Treat results as a
planning prediction, not measured coverage.

## Third-party services and licenses

- MapLibre GL JS is vendored under `app/static/vendor/` (see its license in the
  header).
- DEM tiles are read from the public terrarium S3 elevation tile service, with
  optional MeshMonitor fallback.
- Basemaps are Esri World Dark Gray or optional CARTO raster tiles; follow
  their respective usage terms.
- Land-cover data is from MRLC/NLCD (public US government data).
- Application code is released under the MIT License (see `LICENSE`).
