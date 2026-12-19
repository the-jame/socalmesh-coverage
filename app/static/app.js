/* Coverage Viewer — MapLibre front end. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const EMPTY_FC = { type: "FeatureCollection", features: [] };
  const FIXED_RADIUS_KM = 200;
  const RX_SENSITIVITY_DBM = -130; // typical consumer Meshtastic hardware
  const ANTENNA_GAIN_VALUES_DBI = [1, 2, 5, 5.8, 8, 10, 12, 15];
  const DEFAULT_ANTENNA_ELEVATION_M = 2;
  const MAX_ANTENNA_ELEVATION_M = 100;
  const DEFAULT_RECEIVER_HEIGHT_M = 2;
  const DEFAULT_RECEIVER_GAIN_DBI = 2;
  const DEFAULT_CONFIG = {
    appTitle: "Coverage Viewer",
    regionLabel: "the configured coverage area",
    regionBounds: { minLat: -90, maxLat: 90, minLon: -180, maxLon: 180 },
    map: {
      center: [0, 0],
      zoom: 2,
      minZoom: 1,
      maxBounds: [[-180, -85], [180, 85]],
    },
    shareOrigin: "",
    frequencyHz: 908750000,
    landcover: false,
    landcoverName: "",
  };
  let APP_CONFIG = DEFAULT_CONFIG;
  let map = null;

  function inRegion(lat, lng) {
    const bounds = APP_CONFIG.regionBounds;
    return (
      Number.isFinite(lat) && Number.isFinite(lng) &&
      lat >= bounds.minLat && lat <= bounds.maxLat &&
      lng >= bounds.minLon && lng <= bounds.maxLon
    );
  }

  function regionLimitMessage() {
    return `Coverage is limited to ${APP_CONFIG.regionLabel}.`;
  }

  function buildDefaultNotes() {
    const lcEnabled = Boolean(APP_CONFIG.landcover);
    const lcName = APP_CONFIG.landcoverName || "NLCD 2021";
    return [
      lcEnabled
        ? `Terrain + ${lcName} land-cover prediction; no buildings, multipath, or interference.`
        : "Terrain-only prediction (no land-cover grid is loaded); no buildings, multipath, or interference.",
      "Deygout multi-edge diffraction plus ITU-R P.526 smooth-earth loss.",
      "Green in both the footprint and link list requires a geometric terrain line of sight (clearance ≥ 0 F1) plus predicted SNR ≥ 0 dB.",
      "Shallow obstruction is diffraction-only (amber); deep obstruction (clearance < −0.5 F1) is blocked (red), even if the budget would close.",
      "Reported altitude is used only for peak-snap; the dropped-pin antenna defaults to DEM + 2 m unless a verified site altitude is configured.",
      "Nodes without exact coordinates are evaluated across their fuzzed position disk; mixed results are position-uncertain, not likely.",
      "This is a direct point-to-point prediction; received messages may also arrive via relays.",
      "TX power defaults to 22 dBm; antenna gain and elevation apply only to the dropped pin, while other nodes use 2 dBi at 2 m. RX sensitivity is fixed at −130 dBm (typical consumer Meshtastic).",
      "Coverage footprint and node search are fixed at 200 km; the footprint uses a coarser grid beyond 100 km and is rendered as terrain-draped raster tiles.",
    ];
  }

  async function loadConfig() {
    try {
      const config = await getJSON("/api/config", 10000);
      return {
        ...DEFAULT_CONFIG,
        ...config,
        regionBounds: { ...DEFAULT_CONFIG.regionBounds, ...(config.regionBounds || {}) },
        map: { ...DEFAULT_CONFIG.map, ...(config.map || {}) },
      };
    } catch (error) {
      console.warn("config load failed; using defaults:", error.message || error);
      return DEFAULT_CONFIG;
    }
  }

  function applyBranding(config) {
    const title = config.appTitle || DEFAULT_CONFIG.appTitle;
    document.title = title;
    const titleEl = $("app-title");
    if (titleEl) titleEl.textContent = title;
    const subtitleEl = $("app-subtitle");
    if (subtitleEl) {
      const frequencyMhz = Number(config.frequencyHz) / 1e6;
      const frequencyText = Number.isFinite(frequencyMhz) && frequencyMhz > 0
        ? ` · ${Number(frequencyMhz.toFixed(4))} MHz`
        : "";
      subtitleEl.textContent = `terrain line-of-sight${frequencyText}`;
    }
    const autoOption = document.querySelector('#environmentBoostDb option[value="0"]');
    if (autoOption && !config.landcover) {
      autoOption.textContent = "Auto (terrain only)";
    }
  }

  function initMap(config) {
    const mapConfig = config.map || DEFAULT_CONFIG.map;
    map = new maplibregl.Map({
      container: "map",
      style: "/api/style",
      center: mapConfig.center,
      zoom: mapConfig.zoom,
      maxBounds: mapConfig.maxBounds,
      minZoom: mapConfig.minZoom,
      pitch: 32,
      bearing: -8,
      maxPitch: 80,
      antialias: true,
      attributionControl: false,
    });
    map.addControl(new maplibregl.NavigationControl({ visualizePitch: true }), "bottom-right");
    map.addControl(new maplibregl.ScaleControl({ maxWidth: 110, unit: "metric" }), "bottom-left");
    map.addControl(new maplibregl.AttributionControl({ compact: true }), "bottom-right");
    map.on("error", (event) => {
      if (event && event.error) console.warn("map error:", event.error.message || event.error);
    });
  }

  const ROLE_COLORS = {
    0: "#4aa8ff",
    1: "#4aa8ff",
    2: "#ff9f43",
    3: "#ff9f43",
    4: "#ff9f43",
    11: "#ff9f43",
    12: "#4aa8ff",
    5: "#b388ff",
    7: "#b388ff",
    10: "#b388ff",
  };
  const ROLE_NAMES = {
    0: "client",
    1: "client muted",
    2: "router",
    3: "router client",
    4: "repeater",
    5: "tracker",
    6: "sensor",
    7: "tak",
    8: "client hidden",
    9: "lost & found",
    10: "tak tracker",
    11: "router late",
    12: "client base",
  };

  const state = {
    origin: null,
    nodes: [],
    coverage: null,
    links: null,
    selectedId: null,
    seq: 0,
    marker: null,
    popup: null,
    fitted: false,
    busy: false,
    appliedKey: null,
    shareId: null,
  };

  /* ------------------------------------------------------------- utilities */

  function setBusy(busy) {
    state.busy = busy;
    $("spinner").hidden = !busy;
    const banner = $("busy-banner");
    if (banner) banner.hidden = !busy;
    document.body.classList.toggle("busy", busy);
    for (const id of [
      "coord",
      "go",
      "txPowerDbm",
      "antennaGainDbi",
      "antennaElevationM",
      "environmentBoostDb",
    ]) {
      const element = $(id);
      if (element) element.disabled = busy;
    }
    updateGo();
    updateShare();
  }

  function toast(message) {
    const el = $("toast");
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toast._timer);
    toast._timer = setTimeout(() => { el.hidden = true; }, 5500);
  }

  async function getJSON(url, timeoutMs = 30000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, { signal: controller.signal, cache: "no-store" });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        const requestError = new Error(payload.error || `HTTP ${response.status}`);
        requestError.status = response.status;
        throw requestError;
      }
      return payload;
    } finally {
      clearTimeout(timer);
    }
  }

  async function postJSON(url, body, timeoutMs = 150000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
        signal: controller.signal,
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        const requestError = new Error(payload.error || `HTTP ${response.status}`);
        requestError.status = response.status;
        throw requestError;
      }
      return payload;
    } finally {
      clearTimeout(timer);
    }
  }

  function clampLat(value) { return Math.max(-85, Math.min(85, value)); }
  function clampLng(value) { return ((value + 540) % 360) - 180; }

  function parseCoord(text) {
    const parts = String(text).trim().split(/[, ]+/).filter(Boolean);
    if (parts.length < 2) return null;
    const lat = Number(parts[0]);
    const lng = Number(parts[1]);
    if (!Number.isFinite(lat) || !Number.isFinite(lng)) return null;
    if (Math.abs(lat) > 90 || Math.abs(lng) > 180) return null;
    return { lat: clampLat(lat), lng: clampLng(lng) };
  }

  function haversineKm(a, b) {
    const R = 6371.0088;
    const toRad = (d) => (d * Math.PI) / 180;
    const dLat = toRad(b.lat - a.lat);
    const dLng = toRad(b.lng - a.lng);
    const s =
      Math.sin(dLat / 2) ** 2 +
      Math.cos(toRad(a.lat)) * Math.cos(toRad(b.lat)) * Math.sin(dLng / 2) ** 2;
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(s)));
  }

  function roleColor(role) { return ROLE_COLORS[role] || "#8a97a8"; }
  function roleName(role) { return ROLE_NAMES[role] || "node"; }

  function ageHours(lastHeard) {
    if (!lastHeard) return Infinity;
    return (Date.now() / 1000 - Number(lastHeard)) / 3600;
  }

  function fmtAge(hours) {
    if (!Number.isFinite(hours)) return "unknown";
    if (hours < 1) return `${Math.max(1, Math.round(hours * 60))}m ago`;
    if (hours < 48) return `${Math.round(hours)}h ago`;
    return `${Math.round(hours / 24)}d ago`;
  }

  function popupContent(title, rows) {
    const root = document.createElement("div");
    const heading = document.createElement("h3");
    heading.textContent = title;
    root.appendChild(heading);
    for (const [key, value] of rows) {
      const line = document.createElement("p");
      line.textContent = `${key}: ${value}`;
      root.appendChild(line);
    }
    return root;
  }

  function closePopup() {
    if (!state.popup) return;
    state.popup.remove();
    state.popup = null;
  }

  function showPopup(lngLat, content, options = {}) {
    closePopup();
    const popup = new maplibregl.Popup({
      closeButton: true,
      offset: 12,
      maxWidth: "280px",
      ...options,
    })
      .setLngLat(lngLat)
      .setDOMContent(content)
      .addTo(map);
    popup.on("close", () => {
      if (state.popup === popup) state.popup = null;
    });
    state.popup = popup;
    return popup;
  }

  /* ------------------------------------------------------------ map layers */

  function addLayers() {
    map.addSource("links", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "links-glow",
      type: "line",
      source: "links",
      layout: { "line-cap": "round" },
      paint: {
        "line-color": ["get", "color"],
        "line-width": 7,
        "line-opacity": 0.1,
        "line-blur": 5,
      },
    });
    map.addLayer({
      id: "links",
      type: "line",
      source: "links",
      layout: { "line-cap": "round" },
      paint: {
        "line-color": ["get", "color"],
        "line-width": ["case", ["==", ["get", "selected"], true], 3.4, 1.5],
        "line-opacity": ["case", ["==", ["get", "selected"], true], 1, 0.7],
        "line-dasharray": [2.4, 1.6],
      },
    });

    map.addSource("nodes", { type: "geojson", data: EMPTY_FC });
    map.addLayer({
      id: "node-halo",
      type: "circle",
      source: "nodes",
      paint: {
        "circle-radius": ["interpolate", ["linear"], ["zoom"], 7, 5, 12, 10],
        "circle-color": ["get", "color"],
        "circle-opacity": 0.16,
        "circle-blur": 1,
      },
    });
    map.addLayer({
      id: "node-dot",
      type: "circle",
      source: "nodes",
      paint: {
        "circle-radius": ["interpolate", ["linear"], ["zoom"], 7, 2.5, 12, 5.5],
        "circle-color": ["get", "color"],
        "circle-opacity": ["case", ["get", "stale"], 0.4, 1],
        "circle-stroke-width": 1,
        "circle-stroke-color": "#080d12",
      },
    });

    applyTerrain();
    applyVisibility();
  }

  function applyTerrain() {
    if ($("terrain3d").checked) {
      map.setTerrain({ source: "terrain", exaggeration: 1.25 });
    } else {
      map.setTerrain(null);
    }
  }

  function applyVisibility() {
    const coverage = $("showCoverage").checked ? "visible" : "none";
    const links = $("showLinks").checked ? "visible" : "none";
    if (map.getLayer("coverage-image")) {
      map.setLayoutProperty("coverage-image", "visibility", coverage);
    }
    for (const id of ["links-glow", "links"]) {
      if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", links);
    }
  }

  /* -------------------------------------------------------------- nodes UI */

  function nodeFeature(node) {
    const hours = ageHours(node.lastHeard);
    return {
      type: "Feature",
      properties: {
        id: node.id,
        name: node.short || node.name,
        longName: node.name,
        role: node.role,
        color: roleColor(node.role),
        stale: hours > 24,
        hours,
      },
      geometry: { type: "Point", coordinates: [node.lon, node.lat] },
    };
  }

  function renderNodes() {
    const features = state.nodes.map(nodeFeature);
    const source = map.getSource("nodes");
    if (source) source.setData({ type: "FeatureCollection", features });

    if (!state.fitted && features.length) {
      state.fitted = true;
      const bounds = new maplibregl.LngLatBounds();
      for (const node of state.nodes) bounds.extend([node.lon, node.lat]);
      map.fitBounds(bounds, {
        padding: window.innerWidth > 720
          ? { top: 60, bottom: 60, left: 410, right: 60 }
          : { top: 60, bottom: 200, left: 40, right: 40 },
        maxZoom: 10.5,
        duration: 0,
      });
    }
  }

  async function loadNodes() {
    try {
      const payload = await getJSON("/api/nodes", 25000);
      state.nodes = payload.nodes || [];
      renderNodes();
      return state.nodes;
    } catch (error) {
      toast(`Could not load nodes: ${error.message}`);
      return [];
    }
  }

  function showNodePopup(node) {
    showPopup(
      [node.lon, node.lat],
      popupContent(node.name || node.short || "node", [
        ["id", node.id],
        ["role", roleName(node.role)],
        ["heard", fmtAge(ageHours(node.lastHeard))],
        ["hops", node.hops == null ? "direct/unknown" : node.hops],
        ["ground", node.ground == null ? "unknown" : `${Math.round(node.ground)} m`],
      ]),
      { maxWidth: "260px" }
    );
  }

  /* ------------------------------------------------------------ origin pin */

  function setOrigin(origin, options = {}) {
    if (state.busy && !options.silent) {
      toast("Still computing — wait for the current run to finish.");
      return;
    }
    if (!origin || !Number.isFinite(origin.lat) || !Number.isFinite(origin.lng)) return;
    state.origin = { lat: clampLat(origin.lat), lng: clampLng(origin.lng) };
    if (!state.marker) {
      const element = document.createElement("div");
      element.className = "origin-pin";
      state.marker = new maplibregl.Marker({ element, draggable: false })
        .setLngLat([state.origin.lng, state.origin.lat])
        .addTo(map);
    } else {
      state.marker.setLngLat([state.origin.lng, state.origin.lat]);
    }

    $("coord").value = `${state.origin.lat.toFixed(5)}, ${state.origin.lng.toFixed(5)}`;
    if (!options.keepHash) {
      const params = readParams();
      const hashParams = params || {
        txPowerDbm: Number($("txPowerDbm").value),
        txHeightM: DEFAULT_ANTENNA_ELEVATION_M,
        environmentBoostDb: Number($("environmentBoostDb").value),
        txGainDbi: selectedGainDbi(),
      };
      history.replaceState(
        null,
        "",
        `/#${state.origin.lat.toFixed(5)},${state.origin.lng.toFixed(5)},` +
          `${hashParams.txPowerDbm},${hashParams.txHeightM},` +
          `${hashParams.environmentBoostDb},${hashParams.txGainDbi}`
      );
    }
    updateGo();
    updateShare();
    if (!options.silent) refresh();
  }

  function renderOriginInfo(coverage) {
    const rows = [];
    rows.push(["lat", state.origin.lat.toFixed(5)]);
    rows.push(["lon", state.origin.lng.toFixed(5)]);
    if (coverage && coverage.originElevation != null) {
      rows.push(["ground", `${Math.round(coverage.originElevation)} m`]);
    }
    if (coverage && coverage.stats) {
      rows.push([
        "grid",
        `${coverage.stats.strong} strong / ${coverage.stats.good + coverage.stats.weak} marginal / ${coverage.stats.cells} cells`,
      ]);
    }
    const box = $("origin-info");
    box.textContent = "";
    for (const [key, value] of rows) {
      const span = document.createElement("span");
      const b = document.createElement("b");
      b.textContent = value;
      span.append(`${key} `, b);
      box.appendChild(span);
    }
  }

  /* ----------------------------------------------------------- data fetch */

  function selectedGainDbi() {
    const index = Number($("antennaGainDbi").value);
    return ANTENNA_GAIN_VALUES_DBI[index] ?? DEFAULT_RECEIVER_GAIN_DBI;
  }

  function elevationError(raw) {
    const text = String(raw).trim();
    if (!text) return "Enter an elevation in metres.";
    if (!/^(?:\d+(?:\.\d*)?|\.\d+)$/.test(text)) return "Enter a number in metres.";
    const value = Number(text);
    if (!Number.isFinite(value) || value < 0 || value > MAX_ANTENNA_ELEVATION_M) {
      return `Use 0–${MAX_ANTENNA_ELEVATION_M} m.`;
    }
    return "";
  }

  function readElevationM() {
    const raw = $("antennaElevationM").value;
    return elevationError(raw) ? null : Number(String(raw).trim());
  }

  function updateElevationFeedback() {
    const input = $("antennaElevationM");
    const error = elevationError(input.value);
    const box = $("antennaElevationM-error");
    const valid = !error;
    input.classList.toggle("invalid", !valid);
    input.setAttribute("aria-invalid", String(!valid));
    if (box) {
      box.textContent = error;
      box.hidden = valid;
    }
    return valid;
  }

  function setGainControl(gainDbi) {
    const input = $("antennaGainDbi");
    const target = Number(gainDbi);
    if (!Number.isFinite(target)) return;
    let nearest = 0;
    for (let i = 1; i < ANTENNA_GAIN_VALUES_DBI.length; i += 1) {
      if (
        Math.abs(ANTENNA_GAIN_VALUES_DBI[i] - target) <
        Math.abs(ANTENNA_GAIN_VALUES_DBI[nearest] - target)
      ) {
        nearest = i;
      }
    }
    input.value = String(nearest);
  }

  function readParams() {
    const elevationM = readElevationM();
    if (elevationM == null) return null;
    return {
      txPowerDbm: Number($("txPowerDbm").value),
      txGainDbi: selectedGainDbi(),
      rxGainDbi: DEFAULT_RECEIVER_GAIN_DBI,
      txHeightM: elevationM,
      rxHeightM: DEFAULT_RECEIVER_HEIGHT_M,
      sensitivityDbm: RX_SENSITIVITY_DBM,
      environmentBoostDb: Number($("environmentBoostDb").value),
      radiusKm: FIXED_RADIUS_KM,
      maxDistanceKm: FIXED_RADIUS_KM,
      maxAgeHours: 168,
    };
  }

  function makeRequestKey(origin, params) {
    if (!params) return null;
    return [
      Number(origin.lat).toFixed(5),
      Number(origin.lng).toFixed(5),
      params.txPowerDbm,
      params.txGainDbi,
      params.rxGainDbi,
      params.txHeightM,
      params.rxHeightM,
      params.sensitivityDbm,
      params.environmentBoostDb,
      params.radiusKm,
      params.maxDistanceKm,
      params.maxAgeHours,
    ].join("|");
  }

  function currentRequestKey() {
    const parsed = parseCoord($("coord").value);
    if (!parsed || !inRegion(parsed.lat, parsed.lng)) return null;
    return makeRequestKey(parsed, readParams());
  }

  function updateGo() {
    const button = $("go");
    if (!button) return;
    const key = currentRequestKey();
    // Analyze is only live when the request differs from the last applied one.
    button.disabled = state.busy || !key || key === state.appliedKey;
  }

  function markChanged(message) {
    updateGo();
    updateShare();
    if (!currentRequestKey()) return; // keep validation/coordinate error text intact
    const status = $("status");
    status.classList.remove("error");
    if (!$("go").disabled) status.textContent = message || "Press Analyze to apply changes.";
  }

  function promptForPoint() {
    markChanged("Press Analyze to compute coverage for this point.");
    if ($("go").disabled && state.appliedKey && currentRequestKey() === state.appliedKey) {
      $("status").textContent = "Coverage already shown for this point.";
    }
  }

  function updateShare() {
    const button = $("share");
    if (!button) return;
    const key = currentRequestKey();
    // Share only the result that is currently applied; pending Analyze changes
    // must be applied first so the shared snapshot matches the map.
    button.disabled =
      state.busy || !state.coverage || !state.links || !key || key !== state.appliedKey;
  }

  function shareUrlFor(shareId) {
    const base = String(APP_CONFIG.shareOrigin || location.origin).replace(/\/$/, "");
    return `${base}/s/${shareId}`;
  }

  async function copyShareUrl(url, button) {
    let copied = false;
    try {
      await navigator.clipboard.writeText(url);
      copied = true;
    } catch (error) {
      copied = false;
    }
    if (!copied) {
      try {
        const area = document.createElement("textarea");
        area.value = url;
        area.setAttribute("readonly", "");
        area.style.position = "fixed";
        area.style.opacity = "0";
        document.body.appendChild(area);
        area.select();
        copied = document.execCommand("copy");
        document.body.removeChild(area);
      } catch (error) {
        copied = false;
      }
    }
    const wrap = $("share-url-wrap");
    const input = $("share-url");
    if (wrap && input) {
      if (copied) {
        wrap.hidden = true;
      } else {
        input.value = url;
        wrap.hidden = false;
        input.focus();
        input.select();
      }
    }
    if (button) {
      const label = button.dataset.shareLabel || button.textContent;
      button.dataset.shareLabel = label;
      button.textContent = copied ? "Link copied" : "Select link below";
      setTimeout(() => { button.textContent = label; }, 2500);
    }
    toast(copied ? "Share link copied." : "Copy the share link shown below.");
    return copied;
  }

  async function shareResult() {
    if (state.busy || !state.coverage || !state.links) {
      toast("Run an analysis before sharing.");
      return;
    }
    if (currentRequestKey() !== state.appliedKey && !state.shareId) {
      toast("Press Analyze to apply your changes before sharing.");
      return;
    }
    if (state.shareId) {
      await copyShareUrl(shareUrlFor(state.shareId), $("share"));
      return;
    }
    const params = readParams();
    if (!params) {
      toast("Fix the antenna elevation before sharing.");
      return;
    }
    try {
      const response = await postJSON(
        "/api/share",
        { ...state.origin, ...params, links: state.links },
        60000
      );
      state.shareId = response.id;
      history.replaceState(null, "", `/s/${response.id}`);
      await copyShareUrl(shareUrlFor(response.id), $("share"));
    } catch (error) {
      toast(`Share failed: ${error.message}`);
    }
  }


  async function postCoverageWithRetry(url, body, timeoutMs, seq) {
    let delay = 2000;
    for (let attempt = 0; attempt < 30; attempt += 1) {
      if (seq !== state.seq) throw new Error("superseded");
      try {
        return await postJSON(url, body, timeoutMs);
      } catch (error) {
        if (error.status !== 429) throw error;
        $("status").classList.remove("error");
        $("status").textContent = "Waiting for the current coverage run to finish…";
        await new Promise((resolve) => setTimeout(resolve, delay));
        delay = Math.min(5000, delay + 500);
      }
    }
    throw new Error("coverage engine stayed busy; try again shortly");
  }

  function refresh() {
    if (!state.origin) return;
    if (state.busy) return;
    state.busy = true;
    const seq = ++state.seq;
    const origin = { ...state.origin };
    const params = readParams();
    if (!params) {
      state.busy = false;
      updateElevationFeedback();
      $("status").textContent = "Enter a valid antenna elevation (0–100 m).";
      $("status").classList.add("error");
      updateGo();
      updateShare();
      return;
    }
    const key = makeRequestKey(origin, params);

    setBusy(true);
    let pending = 2;
    let success = 0;
    $("status").textContent = "Computing coverage grid…";
    $("status").classList.remove("error");
    $("link-count").textContent = "…";

    const finish = () => {
      if (seq !== state.seq) return;
      pending -= 1;
      if (pending <= 0) {
        setBusy(false);
        if (success === 2 && isMobileLayout()) setPanelCollapsed(true);
      }
    };

    postCoverageWithRetry("/api/coverage", { ...origin, ...params }, 240000, seq)
      .then((coverage) => {
        if (seq !== state.seq) return;
        success += 1;
        state.coverage = coverage;
        state.appliedKey = key;
        state.shareId = null;
        renderCoverage(coverage);
        if ($("link-count").textContent === "…") $("status").textContent = "Checking nearby nodes…";
      })
      .catch((error) => {
        if (seq !== state.seq || error.message === "superseded") return;
        $("status").textContent = `Coverage failed: ${error.message}`;
        $("status").classList.add("error");
      })
      .finally(finish);

    postJSON("/api/links", { ...origin, ...params }, 180000)
      .then((links) => {
        if (seq !== state.seq) return;
        success += 1;
        state.links = links;
        renderLinks(links);
        updateShare();
      })
      .catch((error) => {
        if (seq !== state.seq) return;
        $("status").textContent = `Link check failed: ${error.message}`;
        $("status").classList.add("error");
        $("link-count").textContent = "—";
      })
      .finally(finish);
  }

  function renderCoverage(coverage) {
    const grid = coverage && coverage.grid;
    if (grid && grid.png) {
      const [minLon, minLat, maxLon, maxLat] = grid.bbox;
      const coordinates = [
        [minLon, maxLat],
        [maxLon, maxLat],
        [maxLon, minLat],
        [minLon, minLat],
      ];
      if (map.getLayer("coverage-image")) map.removeLayer("coverage-image");
      if (map.getSource("coverage-image")) map.removeSource("coverage-image");
      // A raster tile source drapes correctly across 3D-terrain tiles. An
      // image source is clipped by MapLibre at the DEM tile containing its
      // centre, which produced a hard vertical edge at the z12 seam.
      const source = grid.id
        ? {
            type: "raster",
            tiles: [`/api/coverage-tiles/${grid.id}/{z}/{x}/{y}.png?v=2`],
            tileSize: 256,
            minzoom: 0,
            maxzoom: grid.tileMaxzoom || 11,
            bounds: [minLon, minLat, maxLon, maxLat],
          }
        : {
            type: "image",
            url: `data:image/png;base64,${grid.png}`,
            coordinates,
          };
      map.addSource("coverage-image", source);
      map.addLayer(
        {
          id: "coverage-image",
          type: "raster",
          source: "coverage-image",
          paint: {
            "raster-opacity": 0.58,
            "raster-fade-duration": 0,
            "raster-resampling": "linear",
          },
        },
        "links-glow"
      );
    }
    applyVisibility();
    renderOriginInfo(coverage);
    renderNotes(coverage && coverage.assumptions);
  }

  /* --------------------------------------------------------------- links UI */

  function snrOf(result) {
    if (result && Number.isFinite(result.snrDb)) return result.snrDb;
    return result && Number.isFinite(result.marginDb) ? result.marginDb - 10 : -99;
  }

  function snrClass(snr) {
    if (snr >= 0) return "good";
    if (snr >= -10) return "ok";
    if (snr >= -20) return "weak";
    return "bad";
  }

  function snrColor(snr) {
    if (snr >= 0) return "#38e08a";
    if (snr >= -10) return "#d6e04a";
    if (snr >= -20) return "#ff9f43";
    return "#ff5d5d";
  }

  function snrText(result) {
    const snr = snrOf(result);
    const raw = Number.isFinite(result.marginDb) ? result.marginDb : null;
    if (raw != null && raw - 10 > 10.05) return "≥+10 dB";
    return `${snr >= 0 ? "+" : ""}${snr.toFixed(1)} dB`;
  }

  function renderLinks(links) {
    const results = (links.results || []).filter((result) => !result.error).slice(0, 80);
    const reachable = links.reachableCount || 0;
    const candidates = links.candidateCount || 0;
    const withinRange = links.withinRangeCount || candidates;

    $("link-count").textContent = `${reachable} / ${candidates}`;

    if (!candidates) {
      $("status").textContent = `No recently heard nodes within ${links.maxDistanceKm} km.`;
    } else if (withinRange > candidates) {
      $("status").textContent = `${reachable} of the ${candidates} nearest predicted reachable (${withinRange} within radius).`;
    } else {
      $("status").textContent = `${reachable} of ${candidates} nearby nodes predicted reachable.`;
    }
    const uncertain = results.filter((result) => result.positionUncertain).length;
    if (uncertain) $("status").textContent += ` ${uncertain} position-uncertain.`;
    $("status").classList.remove("error");

    const features = (links.lines && links.lines.features ? links.lines.features : []).map(
      (feature) => ({
        ...feature,
        properties: {
          ...feature.properties,
          color: snrColor(feature.properties.snr ?? ((feature.properties.margin ?? -99) - 10)),
          selected: feature.properties.id === state.selectedId,
        },
      })
    );
    const source = map.getSource("links");
    if (source) source.setData({ type: "FeatureCollection", features });

    const list = $("link-list");
    list.textContent = "";
    state.selectedId = null;

    for (const result of results) {
      const tier = result.clearanceTier ||
        (result.clearance == null ? "unknown"
          : result.clearance >= 0 ? "los"
          : result.clearance >= -0.5 ? "diffraction" : "blocked");
      const uncertain = result.positionUncertain || tier === "uncertain";
      const cls = uncertain ? "ok" : tier === "blocked" ? "bad" : tier === "diffraction" ? "ok" : snrClass(snrOf(result));
      const row = document.createElement("div");
      row.className = `link-row ${cls}`;
      row.dataset.id = result.id;

      const marker = document.createElement("span");
      marker.className = "marker";

      const name = document.createElement("div");
      name.className = "link-name";
      name.textContent = result.short || result.name || result.id;
      const detail = document.createElement("small");
      detail.textContent = result.name || "";
      if (result.duplicates > 1) detail.textContent += `  ×${result.duplicates}`;
      name.appendChild(detail);

      const metrics = document.createElement("div");
      metrics.className = "link-metrics";
      const margin = document.createElement("b");
      margin.textContent = snrText(result);
      const distance = document.createElement("span");
      distance.textContent = `${result.distanceKm.toFixed(1)} km`;
      metrics.append(margin, distance);
      if (uncertain) {
        const flag = document.createElement("span");
        flag.className = "link-flag";
        flag.textContent = `position uncertain (${result.losSamples}/${result.positionSamples} LOS)`;
        metrics.appendChild(flag);
      } else if (tier === "blocked") {
        const flag = document.createElement("span");
        flag.className = "link-flag";
        flag.textContent = "terrain blocked";
        metrics.appendChild(flag);
      } else if (tier === "diffraction") {
        const flag = document.createElement("span");
        flag.className = "link-flag";
        flag.textContent = "diffraction only";
        metrics.appendChild(flag);
      } else if (result.role === 1) {
        const flag = document.createElement("span");
        flag.className = "link-flag";
        flag.textContent = "client muted · no line";
        metrics.appendChild(flag);
      } else if (result.clearance != null && result.clearance < 0.6) {
        const flag = document.createElement("span");
        flag.className = "link-flag";
        flag.textContent = "partial Fresnel";
        metrics.appendChild(flag);
      }

      row.append(marker, name, metrics);
      row.addEventListener("click", () => selectLink(result.id, true));
      list.appendChild(row);
    }

    if (!results.length && candidates) {
      const empty = document.createElement("div");
      empty.className = "status";
      empty.textContent = "No link results (terrain profile unavailable).";
      list.appendChild(empty);
    }
  }

  function selectLink(id, pan) {
    state.selectedId = state.selectedId === id ? null : id;
    const activeId = state.selectedId;

    if (state.links && state.links.lines) {
      const features = state.links.lines.features.map((feature) => ({
        ...feature,
        properties: {
          ...feature.properties,
          color: snrColor(feature.properties.snr ?? ((feature.properties.margin ?? -99) - 10)),
          selected: feature.properties.id === activeId,
        },
      }));
      const source = map.getSource("links");
      if (source) source.setData({ type: "FeatureCollection", features });
    }

    for (const row of document.querySelectorAll(".link-row")) {
      row.classList.toggle("selected", row.dataset.id === activeId);
    }

    const result = state.links && state.links.results
      ? state.links.results.find((item) => item.id === activeId)
      : null;
    if (!result) {
      closePopup();
      return;
    }

    if (pan) {
      map.easeTo({
        center: [result.lon, result.lat],
        zoom: Math.max(map.getZoom(), 10.2),
        duration: 650,
      });
    }

    const mid = {
      lat: (state.origin.lat + result.lat) / 2,
      lng: (state.origin.lng + result.lon) / 2,
    };
    showPopup(
      [mid.lng, mid.lat],
      popupContent(result.short || result.name, [
          ["link", result.positionUncertain ? "position uncertain"
            : result.closes ? "predicted to close (LOS)"
            : result.diffractionOnly ? "diffraction-only (not likely)"
            : "predicted to fail"],
          ["position", result.positionSamples > 1
            ? `±${result.positionRadiusKm.toFixed(1)} km, ${result.losSamples}/${result.positionSamples} LOS`
            : "exact / trusted"],
          ["predicted SNR", snrText(result)],
          ["raw margin", result.positionUncertain && Number.isFinite(result.bestMarginDb)
            ? `${result.marginDb >= 0 ? "+" : ""}${result.marginDb.toFixed(1)} … ${result.bestMarginDb >= 0 ? "+" : ""}${result.bestMarginDb.toFixed(1)} dB`
            : `${result.marginDb >= 0 ? "+" : ""}${result.marginDb.toFixed(1)} dB`],
          ["NLCD clutter", `${result.clutterLossDb ?? 0} dB`],
          ["area type", result.areaType || "auto"],
          ["distance", `${result.distanceKm.toFixed(1)} km`],
          ["path loss", `${result.freeSpaceLossDb} dB free space + ${result.diffractionLossDb} dB diffraction` +
            (result.blockagePenaltyDb > 0 ? ` + ${result.blockagePenaltyDb} dB terrain` : "")],
          ["path", result.positionUncertain ? "varies with fuzzed position"
            : result.clearance == null ? "unknown"
            : result.clearance < -0.5 ? "deeply blocked"
            : result.clearance < 0 ? "diffraction only"
            : result.clearance < 0.6 ? "partial Fresnel" : "clear Fresnel"],
          ["Fresnel", result.clearance == null ? "n/a" : result.clearance.toFixed(2)],
          ["heard", fmtAge(ageHours(result.lastHeard))],
        ]),
      { offset: 14 }
    );
  }

  /* --------------------------------------------------------------- notes UI */

  function renderNotes(assumptions) {
    if (!assumptions || !assumptions.length) return;
    const notes = $("notes");
    notes.textContent = "";
    const list = document.createElement("ul");
    for (const line of assumptions) {
      const item = document.createElement("li");
      item.textContent = line;
      list.appendChild(item);
    }
    const extra = document.createElement("p");
    const lcText = APP_CONFIG.landcover
      ? `${APP_CONFIG.landcoverName || "Land cover"} adds path clutter (developed, forest, shrub, water); area type is automatic (mostly-water paths get marine +6 dB and k=1.6). `
      : "No land-cover clutter grid is loaded, so only manual area-type offsets and terrain attenuation apply. ";
    extra.textContent =
      "Predicted SNR uses received power relative to a standard −120 dBm noise floor, capped at +10 dB. " +
      lcText +
      "Deygout multi-edge diffraction replaces the single-worst-ridge approximation, and flat developed corridors get height-weighted urban attenuation. " +
      "Co-located MQTT identities are collapsed into one site. The environment selector is an " +
      "extra heuristic offset for marine ducting or unusually heavy clutter.";
    notes.append(list, extra);
  }

  /* ------------------------------------------------------------- UI wiring */

  function isMobileLayout() {
    return window.matchMedia("(max-width: 720px)").matches;
  }

  function setPanelCollapsed(collapsed) {
    const panel = $("panel");
    const toggle = $("panel-toggle");
    if (!panel) return;
    panel.classList.toggle("collapsed", collapsed);
    if (toggle) {
      toggle.setAttribute("aria-expanded", String(!collapsed));
      toggle.setAttribute("aria-label", collapsed ? "Expand panel" : "Collapse panel");
    }
  }

  function bindControls() {
    const txPower = $("txPowerDbm");
    const txPowerOutput = $("txPowerDbm-val");
    const updateTxPowerLabel = () => {
      txPowerOutput.textContent = `${txPower.value} dBm`;
    };
    updateTxPowerLabel();
    txPower.addEventListener("input", () => {
      updateTxPowerLabel();
      updateSummary();
      markChanged("Press Analyze to apply changes.");
    });

    const gain = $("antennaGainDbi");
    const gainOutput = $("antennaGainDbi-val");
    const updateGainLabel = () => {
      const text = `${selectedGainDbi()} dBi`;
      gainOutput.textContent = text;
      gain.setAttribute("aria-valuetext", text);
    };
    updateGainLabel();
    gain.addEventListener("input", () => {
      updateGainLabel();
      updateSummary();
      markChanged("Press Analyze to apply changes.");
    });

    const elevation = $("antennaElevationM");
    const updateElevation = (announce) => {
      const valid = updateElevationFeedback();
      updateSummary();
      if (!valid) {
        updateGo();
        updateShare();
        if (announce) {
          $("status").textContent = "Enter an antenna elevation between 0 and 100 m.";
          $("status").classList.add("error");
        }
        return;
      }
      if (announce) markChanged("Press Analyze to apply changes.");
    };
    elevation.addEventListener("input", () => updateElevation(true));
    elevation.addEventListener("blur", () => {
      const value = readElevationM();
      if (value != null) elevation.value = String(value);
      updateElevation(false);
      updateGo();
      updateShare();
    });

    $("environmentBoostDb").addEventListener("change", () => {
      updateSummary();
      markChanged("Press Analyze to apply changes.");
    });
    $("terrain3d").addEventListener("change", applyTerrain);
    $("showCoverage").addEventListener("change", applyVisibility);
    $("showLinks").addEventListener("change", applyVisibility);
    $("share").addEventListener("click", shareResult);
    $("panel-toggle").addEventListener("click", (event) => {
      event.stopPropagation();
      setPanelCollapsed(!$("panel").classList.contains("collapsed"));
    });
    $("panel").querySelector(".panel-head").addEventListener("click", () => {
      if (isMobileLayout() && $("panel").classList.contains("collapsed")) {
        setPanelCollapsed(false);
      }
    });
    $("notes-toggle").addEventListener("click", () => {
      const notes = $("notes");
      notes.hidden = !notes.hidden;
      $("notes-toggle").textContent = notes.hidden ? "model notes" : "hide notes";
    });

    $("go").addEventListener("click", () => {
      const parsed = parseCoord($("coord").value);
      if (!parsed) {
        toast("Enter coordinates like 34.0522, -118.2437");
        return;
      }
      if (!inRegion(parsed.lat, parsed.lng)) {
        toast(regionLimitMessage());
        return;
      }
      map.easeTo({ center: [parsed.lng, parsed.lat], zoom: Math.max(map.getZoom(), 9), duration: 500 });
      setOrigin(parsed);
    });
    $("coord").addEventListener("input", () => {
      const parsed = parseCoord($("coord").value);
      if (parsed && !inRegion(parsed.lat, parsed.lng)) {
        $("status").textContent = regionLimitMessage();
        $("status").classList.remove("error");
        updateGo();
        return;
      }
      promptForPoint();
    });
    $("coord").addEventListener("blur", () => {
      const parsed = parseCoord($("coord").value);
      if (parsed && !inRegion(parsed.lat, parsed.lng)) {
        toast(regionLimitMessage());
      }
    });
    $("coord").addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !$("go").disabled) $("go").click();
    });
    $("coord").addEventListener("paste", () => {
      // Pasting only fills the box; the run starts on Analyze/Enter.
      setTimeout(() => {
        const parsed = parseCoord($("coord").value);
        if (parsed && !inRegion(parsed.lat, parsed.lng)) {
          toast(regionLimitMessage());
          return;
        }
        if (parsed) {
          setOrigin(parsed, { silent: true });
          promptForPoint();
        }
      }, 0);
    });

    updateGainLabel();
    updateElevation(false);
  }

  function updateSummary() {
    const boost = Number($("environmentBoostDb").value);
    const env = boost > 0 ? ` · +${boost} dB env` : boost < 0 ? ` · ${boost} dB env` : " · auto";
    const elevationM = readElevationM();
    const elevationText = elevationM == null ? "?" : `${elevationM} m`;
    const summary = `${
      $("txPowerDbm").value
    } dBm · ${selectedGainDbi()} dBi · ${elevationText} · ${FIXED_RADIUS_KM} km · RX ${RX_SENSITIVITY_DBM} dBm${env}`;
    $("radio-summary").textContent = summary;
  }

  function refreshControlLabels() {
    if ($("txPowerDbm-val")) $("txPowerDbm-val").textContent = `${$("txPowerDbm").value} dBm`;
    const gainText = `${selectedGainDbi()} dBi`;
    if ($("antennaGainDbi-val")) $("antennaGainDbi-val").textContent = gainText;
    $("antennaGainDbi").setAttribute("aria-valuetext", gainText);
    updateElevationFeedback();
    updateSummary();
  }

  function applyParamsToControls(params) {
    if (!params) return;
    if (Number.isFinite(Number(params.txPowerDbm))) $("txPowerDbm").value = String(params.txPowerDbm);
    setGainControl(params.txGainDbi);
    if (Number.isFinite(Number(params.txHeightM))) {
      const elevation = Math.min(
        MAX_ANTENNA_ELEVATION_M,
        Math.max(0, Number(params.txHeightM))
      );
      $("antennaElevationM").value = String(elevation);
    }
    const boost = String(params.environmentBoostDb ?? "0");
    const select = $("environmentBoostDb");
    if (Array.from(select.options).some((option) => option.value === boost)) {
      select.value = boost;
    }
    refreshControlLabels();
  }

  function applyHashParams(parts) {
    if (!parts || parts.length < 3) return;
    const params = {};
    if (Number.isFinite(Number(parts[2]))) params.txPowerDbm = Number(parts[2]);
    if (parts.length > 3 && Number.isFinite(Number(parts[3]))) params.txHeightM = Number(parts[3]);
    if (parts.length > 4 && Number.isFinite(Number(parts[4]))) params.environmentBoostDb = Number(parts[4]);
    if (parts.length > 5 && Number.isFinite(Number(parts[5]))) params.txGainDbi = Number(parts[5]);
    applyParamsToControls(params);
  }

  async function loadShared(shareId) {
    setBusy(true);
    $("status").textContent = "Loading shared result…";
    $("link-count").textContent = "…";
    try {
      const data = await getJSON(`/api/share/${encodeURIComponent(shareId)}`, 30000);
      const coverage = data.coverage;
      const links = data.links;
      if (!coverage || !links) throw new Error("incomplete share");
      if (coverage.params) applyParamsToControls(coverage.params);
      const origin = coverage.origin || state.origin;
      if (!origin) throw new Error("missing origin");
      setOrigin(origin, { silent: true, keepHash: true });
      state.coverage = coverage;
      state.links = links;
      state.shareId = shareId;
      state.appliedKey = makeRequestKey(origin, readParams());
      renderCoverage(coverage);
      renderLinks(links);
      setBusy(false);
      updateShare();
      if (isMobileLayout()) setPanelCollapsed(true);
      toast("Loaded shared result.");
    } catch (error) {
      state.coverage = null;
      state.links = null;
      $("status").textContent = `Shared result unavailable: ${error.message}`;
      $("status").classList.add("error");
      setBusy(false);
      updateShare();
    }
  }

  function bindMap() {
    map.on("click", (event) => {
      if (event.defaultPrevented) return;
      closePopup();
      if (!inRegion(event.lngLat.lat, event.lngLat.lng)) {
        toast(regionLimitMessage());
        return;
      }
      if (state.busy) {
        toast("Still computing — wait for the current run to finish.");
        return;
      }
      // Clicking only picks the point; coverage is computed when Analyze is pressed.
      setOrigin({ lat: event.lngLat.lat, lng: event.lngLat.lng }, { silent: true });
      if (isMobileLayout()) setPanelCollapsed(false);
      promptForPoint();
    });

    map.on("click", "node-dot", (event) => {
      event.preventDefault();
      if (state.busy) {
        toast("Still computing — wait for the current run to finish.");
        return;
      }
      const id = event.features[0].properties.id;
      const node = state.nodes.find((item) => item.id === id);
      if (!node) return;
      // Selecting a node fills the coordinate box; Analyze still starts the run.
      setOrigin({ lat: node.lat, lng: node.lon }, { silent: true });
      markChanged("Press Analyze to compute coverage for this node.");
      showNodePopup(node);
    });

    map.on("mouseenter", "node-dot", () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", "node-dot", () => { map.getCanvas().style.cursor = ""; });

    map.on("click", "links", (event) => {
      const id = event.features[0].properties.id;
      selectLink(id, false);
    });
    map.on("mouseenter", "links", () => { map.getCanvas().style.cursor = "pointer"; });
    map.on("mouseleave", "links", () => { map.getCanvas().style.cursor = ""; });
  }

  /* ------------------------------------------------------------------ boot */

  async function boot() {
    APP_CONFIG = await loadConfig();
    applyBranding(APP_CONFIG);
    initMap(APP_CONFIG);
    bindControls();
    bindMap();
    renderNotes(buildDefaultNotes());
    if (isMobileLayout()) $("radio-details").removeAttribute("open");

    map.on("load", async () => {
      addLayers();

      await loadNodes();

      const sharePath = location.pathname.match(/^\/s\/([0-9a-f]{16,64})\/?$/);
      if (sharePath) {
        await loadShared(sharePath[1]);
        return;
      }
      const hash = location.hash.replace(/^#/, "");
      if (hash.startsWith("s=")) {
        await loadShared(hash.slice(2));
        return;
      }
      const parts = hash.split(",");
      if (parts.length > 2) applyHashParams(parts);
      const origin = parseCoord(hash);

      if (origin && !inRegion(origin.lat, origin.lng)) {
        $("coord").value = `${origin.lat.toFixed(5)}, ${origin.lng.toFixed(5)}`;
        $("status").textContent = regionLimitMessage();
        updateGo();
      } else if (origin) {
        setOrigin(origin, { silent: true });
        refresh();
      } else {
        state.origin = null;
        $("coord").value = "";
        $("status").textContent = "Click the map or paste a coordinate, then press Analyze.";
        $("link-count").textContent = "—";
        $("origin-info").textContent = "";
        updateGo();
      }
    });
  }

  boot();
})();
