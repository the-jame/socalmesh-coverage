# Coverage Viewer — application internals

Standalone terrain coverage viewer and link checker. Drop a coordinate, see a
predicted terrain-aware footprint on a 3D map, and see which live nodes that
point is predicted to reach.

The service is Python 3.12 stdlib + numpy + Pillow, with vendored MapLibre on the
frontend. It decodes terrarium DEM tiles locally and uses one propagation model
for footprints and point-to-point links.

## Run

From the repository root, use the top-level `docker-compose.yml` and `.env`:

```bash
cp .env.example .env
docker compose up -d --build
```

Open <http://127.0.0.1:8080> (or your configured `COVERAGE_BIND`). The
"Radio & terrain" panel is open on load. One deployment serves one configured
region; the UI gets title, bounds, map view, share origin, and frequency from
`GET /api/config`.

Optional data files are mounted read-only at `/app/data` via `DATA_HOST_DIR`:

- `manual_nodes.json` — public/fuzzed fixed nodes
- `rf_sites.json` — internal exact site corrections (never served publicly)
- NLCD-compatible `.bin` + `.json` grid built by
  `scripts/build_nlcd_grid.py`

## Landcover

`app/landcover.py` samples nearest-neighbour class IDs from a uint8 raster and
turns them into distance-weighted path clutter and obstruction heights. Paths:

- `LANDCOVER_GRID_PATH` (default `/app/data/nlcd_grid.bin`)
- `LANDCOVER_META_PATH` (default `/app/data/nlcd_grid.json`)
- `LANDCOVER_NAME` (default `NLCD 2021`)

If either file is missing or empty, the service runs terrain-only and reports
that in the model assumptions. Build a grid for another US region with
`scripts/build_nlcd_grid.py` (see root README).

## Node feed

The viewer can read node positions from MQTT and/or MeshMonitor.

`NODE_SOURCE`:

- `auto` (default) — serve MeshMonitor until the MQTT store is ready, then
  switch to MQTT; if MeshMonitor is unavailable, serve the MQTT snapshot.
- `mqtt` — always serve the MQTT store (MeshMonitor unused).
- `meshmonitor` — always query MeshMonitor.

MQTT settings are in the root README. Ready means connected, enough positioned
nodes in-region, at least 80% of MeshMonitor's count (when available), minimum
uptime, and a recent packet. `/api/health` reports `nodeSource`,
`activeNodeSource`, and an `mqtt` block (`connected`, `positioned`,
`lastPacketAgeSec`, `everReady`, `seededFrom`).

## Fuzzed positions and exact sites

Meshtastic `position_precision` grids positions. To avoid false terrain blocks,
the app can lift a receiver to reported altitude/peak-snap within its precision
uncertainty disk. Public responses always keep the public/fuzzed coordinates;
snapped coordinates are used only for terrain profiles.

`rf_sites.json` (or `RF_SITES_PATH`) holds optional internal exact
`lat`/`lon`/`altM` per node id. Never return or publish that file. Tunables:

| Variable | Default | Meaning |
|---|---|---|
| `RF_ALT_CORRECTION` | `1` | Use reported altitude/peak-snap internally |
| `RF_PEAK_SNAP` | `1` | Snap routers to best-fit terrain in the fuzz disk |
| `RF_SNAP_MIN_GAP_M` | `30` | Altitude-minus-DEM gap triggering a snap |
| `RF_SNAP_MAX_RADIUS_KM` | `6.0` | Cap on uncertainty search radius |
| `RF_SNAP_CACHE_SEC` | `21600` | Snapped-point cache lifetime |
| `RF_POSITION_UNCERTAINTY` | `1` | Evaluate possible positions across the fuzz disk |
| `PUBLIC_ROUTER_PRECISION_BITS` | `12` | Public dot precision cap |
| `IGNORED_NODE_IDS` | empty | Retired node IDs excluded from feeds/seeding |

## API

- `GET  /api/config` — public UI branding, region/map bounds, frequency, landcover status
- `GET  /api/health` — health and node-feed status
- `GET  /api/nodes` — simplified live node field
- `GET  /api/point?lat=&lng=` — ground elevation
- `GET  /api/terrain/{z}/{x}/{y}` — DEM tile proxy
- `GET  /api/style` — MapLibre style
- `POST /api/coverage` — `{lat,lng,txPowerDbm,txGainDbi,rxGainDbi,txHeightM,rxHeightM,environmentBoostDb}`
- `POST /api/links` — same, plus `maxAgeHours`
- `POST /api/share`, `GET /api/share/{id}` — saved share snapshots

The dropped-pin antenna is configurable via `txGainDbi` / `txHeightM`; other
nodes default to 2 dBi / 2 m (`rxGainDbi` / `rxHeightM` accepted for API
callers). Coverage and node search are fixed at 200 km. The coverage grid uses
adaptive cell size (1.5 km ≤60 km, 2.5 km ≤100 km, 3.5 km beyond) and link
checks are point-to-point. RX sensitivity is fixed at −130 dBm.

## Model caveats

Coverage and links use terrain elevation plus optional land-cover clutter. They
do not model buildings, multipath, or interference, and real range can differ
by tens of dB. Green in the footprint and link list requires geometric terrain
LOS plus predicted SNR ≥ 0 dB; deep obstruction is capped as blocked.
