"""MQTT node ingester for a Meshtastic channel.

Subscribes to the public Meshtastic MQTT broker, decrypts channel packets
(AES-CTR), decodes NODEINFO/POSITION payloads, and keeps a node table in the
same shape the coverage viewer expects from MeshMonitor's ``/api/nodes``.

The table can be seeded once from MeshMonitor so the viewer has the full node
field immediately, then it is kept fresh by live MQTT traffic.

Protocol references:
  * topic:    ``msh/<region>/2/e/<channel>/#`` (2 = protocol v2, e = encrypted)
  * envelope: ``ServiceEnvelope{ packet=1, channel_id=2, gateway_id=3 }``
  * packet:   ``MeshPacket{ from=1, to=2, channel=3, decoded=4, encrypted=5,
                            id=6, rx_time=7, rx_snr=8, hop_limit=9,
                            hop_start=15 }``
  * key:      AES-CTR, nonce = packet_id(uint64 LE) || from(uint32 LE) || 4 zero
              bytes. Short PSKs are expanded by the firmware; ``AQ==`` (0x01)
              becomes the well-known default key below.
"""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import urllib.parse
import uuid
from typing import Callable, Optional

try:  # cryptography is only required when the ingester actually runs
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
except Exception:  # pragma: no cover - keeps dev imports working without deps
    Cipher = None

# Meshtastic's expansion of the default PSK ``AQ==`` (the single byte 0x01).
DEFAULT_PSK_HEX = "d4f1bb3a20290759f0bcffabcf4e6901"

PORT_POSITION = 3
PORT_NODEINFO = 4

# (sender, packet_id) pairs are remembered this long to collapse multi-gateway
# duplicates of the same packet.
SEEN_TTL_SEC = 600
SEEN_MAX = 20000


# ---------------------------------------------------------------------------
# protobuf wire decoding (only the fields we read)
# ---------------------------------------------------------------------------


def _read_varint(data: bytes, index: int) -> tuple[int, int]:
    shift = 0
    value = 0
    while True:
        if index >= len(data):
            raise ValueError("truncated varint")
        byte = data[index]
        index += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, index
        shift += 7
        if shift > 70:
            raise ValueError("varint too long")


def _fields(data: bytes):
    """Yield ``(field_number, wire_type, raw_value)`` tuples."""
    index = 0
    while index < len(data):
        key, index = _read_varint(data, index)
        field, wire = key >> 3, key & 0x07
        if field == 0:
            raise ValueError("field 0")
        if wire == 0:
            value, index = _read_varint(data, index)
        elif wire == 1:
            if index + 8 > len(data):
                raise ValueError("truncated fixed64")
            value = data[index:index + 8]
            index += 8
        elif wire == 2:
            length, index = _read_varint(data, index)
            if index + length > len(data):
                raise ValueError("truncated bytes")
            value = data[index:index + length]
            index += length
        elif wire == 5:
            if index + 4 > len(data):
                raise ValueError("truncated fixed32")
            value = data[index:index + 4]
            index += 4
        else:
            raise ValueError(f"unsupported wire type {wire}")
        yield field, wire, value


def _first(fields, number: int, wire: Optional[int] = None):
    for field, wire_type, value in fields:
        if field == number and (wire is None or wire_type == wire):
            return value
    return None


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# crypto
# ---------------------------------------------------------------------------


def load_psk(value: str) -> bytes:
    """Parse a channel PSK as hex or base64; expand the 1-byte default key."""
    value = (value or "").strip()
    if not value:
        return bytes.fromhex(DEFAULT_PSK_HEX)
    compact = value.lower().replace(" ", "").replace(":", "")
    if len(compact) in (32, 64) and all(c in "0123456789abcdef" for c in compact):
        return bytes.fromhex(compact)
    try:
        raw = base64.b64decode(value, validate=True)
    except Exception as exc:  # noqa: BLE001
        raise ValueError("MQTT_PSK must be hex or base64") from exc
    if len(raw) == 1 and raw[0] == 0x01:
        return bytes.fromhex(DEFAULT_PSK_HEX)
    if len(raw) in (16, 32):
        return raw
    raise ValueError("MQTT_PSK must decode to 16 or 32 bytes")


def decrypt_payload(key: bytes, packet_id: int, sender: int, data: bytes) -> bytes:
    if Cipher is None:
        raise RuntimeError("cryptography is not installed")
    nonce = struct.pack("<Q", packet_id) + struct.pack("<I", sender) + b"\x00" * 4
    decryptor = Cipher(algorithms.AES(key), modes.CTR(nonce)).decryptor()
    return decryptor.update(data) + decryptor.finalize()


# ---------------------------------------------------------------------------
# packet decoding
# ---------------------------------------------------------------------------


def parse_user(payload: bytes) -> dict:
    """Decode a ``User`` message, accepting either a bare User or NodeInfo{user}."""
    try:
        outer = list(_fields(payload))
    except ValueError:
        return {}

    def as_user(data: bytes) -> dict:
        result = {}
        try:
            items = list(_fields(data))
        except ValueError:
            return result
        for field, wire, value in items:
            if wire == 2 and field == 1:
                result["id"] = _text(value)
            elif wire == 2 and field == 2:
                result["longName"] = _text(value)
            elif wire == 2 and field == 3:
                result["shortName"] = _text(value)
            elif wire == 0 and field == 7:
                result["role"] = value
        return result

    def valid_id(value) -> bool:
        # NodeInfo ids are "!<8 hex>" (or "^all"/"^local"). A NodeInfo wrapper's
        # field 1 is the nested User bytes, which must not be mistaken for an id.
        return isinstance(value, str) and (
            value.startswith("!") or value.startswith("^")
        )

    direct = as_user(payload)
    nested = _first(outer, 1, 2)
    inner = as_user(nested) if nested else {}
    if valid_id(inner.get("id")):
        return inner
    if valid_id(direct.get("id")):
        return direct
    # Non-standard ids (e.g. a phone number) still count if a name came through.
    if direct.get("longName") or direct.get("shortName"):
        return direct
    return inner or direct


def parse_position(payload: bytes) -> Optional[dict]:
    try:
        fields = list(_fields(payload))
    except ValueError:
        return None
    raw_lat = _first(fields, 1, 5)
    raw_lon = _first(fields, 2, 5)
    if raw_lat is None or raw_lon is None:
        return None
    lat_i = struct.unpack("<i", raw_lat)[0]
    lon_i = struct.unpack("<i", raw_lon)[0]
    if lat_i == 0 and lon_i == 0:
        return None
    altitude = _first(fields, 3, 0)
    if altitude is not None and altitude >= 1 << 63:
        altitude -= 1 << 64
    elif altitude is not None and altitude >= 1 << 31:
        altitude -= 1 << 32
    # precision_bits is how coarsely the sender fuzzed its lat/lon.
    precision = _first(fields, 23, 0)
    return {
        "lat": lat_i / 1e7,
        "lon": lon_i / 1e7,
        "alt": altitude,
        "precisionBits": precision,
    }


def decode_envelope(data: bytes, key: bytes) -> Optional[dict]:
    """Decrypt and decode one MQTT payload into a flat packet description."""
    try:
        envelope = list(_fields(data))
    except ValueError:
        return None
    packet = _first(envelope, 1, 2)
    if packet is None:
        return None
    try:
        fields = list(_fields(packet))
    except ValueError:
        return None

    raw_from = _first(fields, 1, 5)
    if raw_from is None:
        return None
    sender = struct.unpack("<I", raw_from)[0]

    raw_id = _first(fields, 6, 5)
    packet_id = struct.unpack("<I", raw_id)[0] if raw_id else 0

    data_bytes = None
    encrypted = _first(fields, 5, 2)
    if encrypted is not None and packet_id:
        try:
            data_bytes = decrypt_payload(key, packet_id, sender, encrypted)
        except Exception:  # noqa: BLE001 - wrong key or unsupported packet
            data_bytes = None
    if data_bytes is None:
        # Some bridges publish already-decoded packets on the same topic.
        data_bytes = _first(fields, 4, 2)

    portnum = None
    payload = b""
    if data_bytes:
        try:
            data_fields = list(_fields(data_bytes))
        except ValueError:
            data_fields = []
        value = _first(data_fields, 1, 0)
        if value is not None:
            portnum = value
        value = _first(data_fields, 2, 2)
        if value:
            payload = value

    raw_time = _first(fields, 7, 5)
    rx_time = struct.unpack("<I", raw_time)[0] if raw_time else None
    raw_snr = _first(fields, 8, 5)
    rx_snr = struct.unpack("<f", raw_snr)[0] if raw_snr else None
    hop_limit = _first(fields, 9, 0)
    hop_start = _first(fields, 15, 0)

    hops = None
    if hop_start and hop_limit is not None and hop_start >= hop_limit:
        hops = hop_start - hop_limit

    return {
        "from": sender,
        "id": packet_id,
        "portnum": portnum,
        "payload": payload,
        "rxTime": rx_time,
        "snr": rx_snr,
        "hops": hops,
    }


# ---------------------------------------------------------------------------
# node store
# ---------------------------------------------------------------------------


class NodeStore:
    """Thread-safe MQTT node table with optional MeshMonitor seeding."""

    def __init__(
        self,
        *,
        url: str,
        topic: str,
        username: str,
        password: str,
        psk: bytes,
        region: tuple[float, float, float, float],
        min_nodes: int = 40,
        ratio: float = 0.8,
        max_age: float = 900.0,
        min_uptime: float = 3600.0,
        state_path: str = "",
        seed_from_meshmonitor: bool = True,
        log: Callable[[str], None] = print,
    ) -> None:
        self.url = url
        self.topic = topic
        self.username = username
        self.password = password
        self.psk = psk
        self.lat_min, self.lat_max, self.lon_min, self.lon_max = region
        self.min_nodes = int(min_nodes)
        self.ratio = float(ratio)
        self.max_age = float(max_age)
        self.min_uptime = float(min_uptime)
        self.state_path = state_path
        self.seed_from_meshmonitor = bool(seed_from_meshmonitor)
        self.log = log

        self._nodes: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._seen: dict[tuple[int, int], float] = {}
        self._started = time.time()
        self._last_packet_recv = 0.0
        self._connected = False
        self._ever_ready = False
        self._dirty = False
        self._seeded_from: Optional[str] = None
        self._stop = threading.Event()
        self._client = None

    # -- lifecycle --------------------------------------------------------
    def start(self, seed_fetcher: Optional[Callable[[], list]] = None) -> None:
        self.load()
        if self.seed_from_meshmonitor and seed_fetcher:
            # Run even when a cache exists: it backfills altitude/precision and
            # names without clobbering fresher live positions.
            threading.Thread(
                target=self._seed_loop, args=(seed_fetcher,), daemon=True, name="mqtt-seed"
            ).start()
        threading.Thread(target=self._run, daemon=True, name="mqtt-nodes").start()
        threading.Thread(target=self._save_loop, daemon=True, name="mqtt-save").start()

    def stop(self) -> None:
        self._stop.set()
        if self._client is not None:
            try:
                self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.save(force=True)

    # -- introspection ----------------------------------------------------
    def stats(self) -> dict:
        now = time.time()
        with self._lock:
            total = len(self._nodes)
            positioned = sum(
                1 for record in self._nodes.values()
                if self._positioned(record) and self._in_region(record)
            )
            last = self._last_packet_recv
            connected = self._connected
            ever_ready = self._ever_ready
            seeded_from = self._seeded_from
        return {
            "connected": connected,
            "nodes": total,
            "positioned": positioned,
            "uptimeSec": int(now - self._started),
            "lastPacketAgeSec": None if not last else int(now - last),
            "everReady": ever_ready,
            "seededFrom": seeded_from,
        }

    @property
    def ever_ready(self) -> bool:
        with self._lock:
            return self._ever_ready

    def is_healthy(self) -> bool:
        """Connected and holding enough positioned nodes to serve the viewer."""
        with self._lock:
            positioned = sum(
                1 for record in self._nodes.values()
                if self._positioned(record) and self._in_region(record)
            )
            return self._connected and positioned >= self.min_nodes

    def readiness(self, reference_count: Optional[int] = None) -> tuple[bool, list[str]]:
        current = self.stats()
        reasons: list[str] = []
        if not current["connected"]:
            reasons.append("mqtt not connected")
        if current["positioned"] < self.min_nodes:
            reasons.append(f"positioned {current['positioned']} < {self.min_nodes}")
        if reference_count and self.ratio > 0:
            floor = self.ratio * reference_count
            if current["positioned"] < floor:
                reasons.append(
                    f"positioned {current['positioned']} < {floor:.0f} "
                    f"({self.ratio:.0%} of meshmonitor {reference_count})"
                )
        if current["uptimeSec"] < self.min_uptime:
            reasons.append(f"uptime {current['uptimeSec']}s < {int(self.min_uptime)}s")
        age = current["lastPacketAgeSec"]
        if age is None or age > self.max_age:
            reasons.append("no recent mqtt packet")
        ready = not reasons
        if ready:
            with self._lock:
                self._ever_ready = True
        return ready, reasons

    def snapshot(self) -> list[dict]:
        with self._lock:
            records = [
                dict(record) for record in self._nodes.values()
                if self._positioned(record) and self._in_region(record)
            ]
        nodes = []
        for record in records:
            node_id = record["id"]
            nodes.append(
                {
                    "id": node_id,
                    "name": record.get("longName") or record.get("shortName") or node_id,
                    "short": record.get("shortName") or "",
                    "lat": float(record["lat"]),
                    "lon": float(record["lon"]),
                    "role": record.get("role"),
                    "ground": None,
                    "lastHeard": record.get("lastHeard"),
                    "hops": record.get("hops"),
                    "snr": record.get("snr"),
                    "viaMqtt": True,
                }
            )
        nodes.sort(key=lambda node: node.get("lastHeard") or 0, reverse=True)
        return nodes

    # -- seeding / persistence -------------------------------------------
    def ingest_seed(self, nodes: list[dict]) -> None:
        added = 0
        with self._lock:
            for node in nodes:
                node_id = node.get("id")
                if not node_id:
                    continue
                last = node.get("lastHeard")
                existing = self._nodes.get(node_id)
                if existing is not None:
                    # A live packet can arrive before the seed and create a
                    # name-less record. Fill metadata from the seed without
                    # clobbering the fresher position/lastHeard.
                    changed = False
                    if not existing.get("longName") and node.get("name"):
                        existing["longName"] = node["name"]
                        changed = True
                    if not existing.get("shortName") and node.get("short"):
                        existing["shortName"] = node["short"]
                        changed = True
                    if existing.get("role") is None and node.get("role") is not None:
                        existing["role"] = node["role"]
                        changed = True
                    if existing.get("lat") is None and node.get("lat") is not None:
                        existing["lat"] = node["lat"]
                        existing["lon"] = node["lon"]
                        changed = True
                    if existing.get("lastHeard") is None and last:
                        existing["lastHeard"] = last
                        changed = True
                    if existing.get("hops") is None and node.get("hops") is not None:
                        existing["hops"] = node["hops"]
                        changed = True
                    if existing.get("snr") is None and node.get("snr") is not None:
                        existing["snr"] = node["snr"]
                        changed = True
                    if existing.get("altitude") is None and node.get("_altitude") is not None:
                        existing["altitude"] = node["_altitude"]
                        changed = True
                    if (
                        existing.get("precisionBits") is None
                        and node.get("_precisionBits") is not None
                    ):
                        existing["precisionBits"] = node["_precisionBits"]
                        changed = True
                    if changed:
                        added += 1
                    continue
                self._nodes[node_id] = {
                    "id": node_id,
                    "longName": node.get("name") or node_id,
                    "shortName": node.get("short") or "",
                    "lat": node.get("lat"),
                    "lon": node.get("lon"),
                    "role": node.get("role"),
                    "lastHeard": last,
                    "hops": node.get("hops"),
                    "snr": node.get("snr"),
                    "altitude": node.get("_altitude"),
                    "precisionBits": node.get("_precisionBits"),
                }
                added += 1
            self._seeded_from = "meshmonitor"
            self._dirty = True
        self.save(force=True)
        self.log(f"mqtt: seeded/merged {added} nodes from MeshMonitor")

    def load(self) -> None:
        if not self.state_path:
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except FileNotFoundError:
            return
        except Exception as exc:  # noqa: BLE001
            self.log(f"mqtt: could not load node cache: {exc}")
            return
        nodes = payload.get("nodes") or []
        with self._lock:
            for node in nodes:
                node_id = node.get("id") if isinstance(node, dict) else None
                if node_id:
                    self._nodes[node_id] = node
            self._seeded_from = payload.get("seededFrom")
        self.log(f"mqtt: loaded {len(self._nodes)} nodes from {self.state_path}")

    def save(self, force: bool = False) -> None:
        if not self.state_path:
            return
        with self._lock:
            if not (self._dirty or force):
                return
            payload = {
                "version": 1,
                "savedAt": int(time.time()),
                "seededFrom": self._seeded_from,
                "nodes": list(self._nodes.values()),
            }
            self._dirty = False
        try:
            directory = os.path.dirname(self.state_path)
            if directory:
                os.makedirs(directory, exist_ok=True)
            temporary = self.state_path + ".tmp"
            with open(temporary, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, separators=(",", ":"))
            os.replace(temporary, self.state_path)
        except Exception as exc:  # noqa: BLE001
            self.log(f"mqtt: could not save node cache: {exc}")

    # -- internals --------------------------------------------------------
    def _node_count(self) -> int:
        with self._lock:
            return len(self._nodes)

    @staticmethod
    def _positioned(record: dict) -> bool:
        return record.get("lat") is not None and record.get("lon") is not None

    def _in_region(self, record: dict) -> bool:
        lat, lon = record.get("lat"), record.get("lon")
        if lat is None or lon is None:
            return False
        return (
            self.lat_min <= lat <= self.lat_max
            and self.lon_min <= lon <= self.lon_max
        )

    def _seed_loop(self, seed_fetcher: Callable[[], list]) -> None:
        attempts = 0
        had_nodes = self._node_count() > 0
        while not self._stop.is_set():
            try:
                nodes = seed_fetcher()
            except Exception as exc:  # noqa: BLE001
                attempts += 1
                self.log(f"mqtt: seed from MeshMonitor failed ({attempts}): {exc}")
                if had_nodes and attempts >= 3:
                    return
            else:
                if nodes:
                    self.ingest_seed(nodes)
                return
            self._stop.wait(60)

    def rf_hint(self, node_id: str) -> Optional[dict]:
        """Internal altitude/precision hint for RF modelling (never served)."""
        with self._lock:
            record = self._nodes.get(node_id)
            if not record:
                return None
            return {
                "lat": record.get("lat"),
                "lon": record.get("lon"),
                "altitude": record.get("altitude"),
                "precisionBits": record.get("precisionBits"),
            }

    def _save_loop(self) -> None:
        while not self._stop.wait(30):
            self.save()

    def _run(self) -> None:
        try:
            import paho.mqtt.client as mqtt
        except Exception as exc:  # noqa: BLE001
            self.log(f"mqtt: paho-mqtt unavailable: {exc}")
            return

        parsed = urllib.parse.urlparse(
            self.url if "://" in self.url else "mqtt://" + self.url
        )
        scheme = (parsed.scheme or "mqtt").lower()
        host = parsed.hostname
        port = parsed.port or (8883 if scheme == "mqtts" else 1883)
        username = parsed.username or self.username
        password = parsed.password or self.password
        if not host:
            self.log(f"mqtt: bad MQTT_URL {self.url!r}")
            return

        client_id = f"coverage-nodes-{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
        client = mqtt.Client(
            mqtt.CallbackAPIVersion.VERSION2,
            client_id=client_id,
            clean_session=True,
            protocol=mqtt.MQTTv311,
        )
        if username:
            client.username_pw_set(username, password or None)
        if scheme in ("mqtts", "ssl", "tls"):
            client.tls_set()
        client.reconnect_delay_set(min_delay=1, max_delay=60)

        def on_connect(c, userdata, flags, reason_code, properties=None):
            # paho 2.x hands back a ReasonCode object, not a plain int.
            value = getattr(reason_code, "value", reason_code)
            try:
                failed = int(value) != 0
            except (TypeError, ValueError):
                failed = bool(getattr(reason_code, "is_failure", False))
            if not failed:
                with self._lock:
                    self._connected = True
                c.subscribe(self.topic, qos=0)
                self.log(f"mqtt: connected to {host}:{port}, subscribed {self.topic}")
            else:
                self.log(f"mqtt: connect refused: {reason_code}")

        def on_disconnect(c, userdata, *args):
            with self._lock:
                self._connected = False
            self.log("mqtt: disconnected; reconnecting")

        def on_message(c, userdata, message):
            try:
                self.handle_message(message.payload)
            except Exception as exc:  # noqa: BLE001
                self.log(f"mqtt: message decode failed: {exc}")

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = on_message
        self._client = client

        while not self._stop.is_set():
            try:
                client.connect(host, port, keepalive=60)
                client.loop_forever(retry_first_connection=True)
            except Exception as exc:  # noqa: BLE001
                self.log(f"mqtt: connection error: {exc}")
            if not self._stop.is_set():
                self._stop.wait(15)

    def handle_message(self, raw: bytes) -> None:
        info = decode_envelope(raw, self.psk)
        if not info:
            return
        sender = info["from"]
        packet_id = info["id"]
        now = time.time()

        if packet_id:
            key = (sender, packet_id)
            with self._lock:
                last = self._seen.get(key)
            if last is not None and now - last < SEEN_TTL_SEC:
                return
            with self._lock:
                self._seen[key] = now
                if len(self._seen) > SEEN_MAX:
                    cutoff = now - SEEN_TTL_SEC
                    self._seen = {k: v for k, v in self._seen.items() if v >= cutoff}

        with self._lock:
            self._last_packet_recv = now

        node_id = f"!{sender:08x}"
        portnum = info.get("portnum")
        payload = info.get("payload") or b""
        updates: dict = {}
        if portnum == PORT_NODEINFO:
            user = parse_user(payload)
            if user.get("longName"):
                updates["longName"] = user["longName"]
            if user.get("shortName"):
                updates["shortName"] = user["shortName"]
            if user.get("role") is not None:
                updates["role"] = user["role"]
        elif portnum == PORT_POSITION:
            position = parse_position(payload)
            if position:
                updates["lat"] = position["lat"]
                updates["lon"] = position["lon"]
                if position.get("alt") is not None:
                    updates["altitude"] = position["alt"]
                if position.get("precisionBits") is not None:
                    updates["precisionBits"] = position["precisionBits"]

        # rx_time is optional and set by the receiving gateway; clamp it so a
        # skewed gateway clock cannot make lastHeard jump into the future.
        rx_time = info.get("rxTime")
        heard = now
        if isinstance(rx_time, int) and rx_time > 0 and now - 7 * 86400 <= rx_time <= now + 300:
            heard = float(rx_time)

        with self._lock:
            record = self._nodes.get(node_id)
            if record is None:
                record = {
                    "id": node_id,
                    "longName": "",
                    "shortName": "",
                    "lat": None,
                    "lon": None,
                    "role": None,
                    "lastHeard": None,
                    "hops": None,
                    "snr": None,
                    "altitude": None,
                    "precisionBits": None,
                }
                self._nodes[node_id] = record
            if "longName" in updates:
                record["longName"] = updates["longName"]
            if "shortName" in updates:
                record["shortName"] = updates["shortName"]
            if "role" in updates:
                record["role"] = updates["role"]
            if "lat" in updates:
                record["lat"] = updates["lat"]
                record["lon"] = updates["lon"]
            if record.get("lastHeard") is None or heard > record["lastHeard"]:
                record["lastHeard"] = heard
            if info.get("snr") is not None:
                record["snr"] = info["snr"]
            if info.get("hops") is not None:
                record["hops"] = info["hops"]
            if "altitude" in updates:
                record["altitude"] = updates["altitude"]
            if "precisionBits" in updates:
                record["precisionBits"] = updates["precisionBits"]
            self._dirty = True
