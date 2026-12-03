"""Local rosbridge JSON subscriptions and synthetic NDJSON replay."""
import base64
import hashlib
import json
import math
import os
import socket
import struct
from urllib.parse import urlsplit

from .common import Bridge, Refusal, loopback, number, position

ALLOWED_WS_OPS = frozenset({"subscribe"})
LIMIT = 1 << 20
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FIX = "sensor_msgs/msg/NavSatFix"
ODOM = "nav_msgs/msg/Odometry"
IMU = "sensor_msgs/msg/Imu"
DEFAULT_TOPICS = {"/gps/fix": FIX, "/fix": FIX, "/odom": ODOM, "/imu": IMU, "/imu/data": IMU}


def _type(name):
    if not isinstance(name, str):
        raise Refusal("unsupported_ros_type")
    for supported in (FIX, ODOM, IMU):
        if name in (supported, supported.replace("/msg/", "/")):
            return supported
    raise Refusal("unsupported_ros_type")


def _reject_constant(value):
    raise Refusal("nonfinite_json")


def _geo(d):
    return position(d["latitude"], d["longitude"], d.get("altitude"))


def _odometry(msg, origin):
    if "wgs84" in msg or "latitude" in msg:
        return _geo(msg.get("wgs84", msg))
    point = msg["pose"]["pose"]["position"]
    if "latitude" in point:
        return _geo(point)
    if origin is None:
        raise Refusal("local_frame_without_geodetic_origin")
    base = _geo(origin)
    east, north, up = (number(point[k]) for k in "xyz")
    lat = math.radians(base["lat_deg"])
    if math.hypot(east, north) > 10000 or abs(lat) >= math.radians(85):
        raise Refusal("outside_local_enu_approximation")
    # WGS84 meridian and prime vertical radii at the ENU origin.
    factor = 1 - 0.00669437999014 * math.sin(lat)**2
    meridian = 6378137 * (1 - 0.00669437999014) / factor**1.5
    prime = 6378137 / math.sqrt(factor)
    lon = base["lon_deg"] + math.degrees(east / (prime * math.cos(lat)))
    return position(base["lat_deg"] + math.degrees(north / meridian), (lon+180) % 360-180,
                    None if base["alt_m"] is None else base["alt_m"] + up)


def parse_ros2_message(message, *, topic_types=None, geo_origin=None):
    try:
        if isinstance(message, (str, bytes)):
            message = json.loads(message, parse_constant=_reject_constant)
        if not isinstance(message, dict) or message.get("op") != "publish":
            raise Refusal("unsupported_ros_op")
        topic, msg = message["topic"], message["msg"]
        if not isinstance(topic, str) or not topic or not isinstance(msg, dict):
            raise Refusal("invalid_ros_envelope")
        mapping = DEFAULT_TOPICS if topic_types is None else topic_types
        declared = message.get("type", mapping.get(topic))
        if declared is None:
            raise Refusal("unknown_topic_type")
        kind = _type(declared)
        if topic in mapping and kind != _type(mapping[topic]):
            raise Refusal("topic_type_mismatch")
        result = dict(topic=topic, type=kind)
        if kind == FIX:
            result.update(_geo(msg))
            status = msg["status"]["status"]
            if type(status) != int or status not in (-2, -1, 0, 1, 2):
                raise Refusal("invalid_fix_status")
            result["confidence"] = 0.2 if status < 0 else 1.0
            if "position_covariance" in msg:
                cov = msg["position_covariance"]
                if not isinstance(cov, list) or len(cov) != 9:
                    raise Refusal("invalid_covariance")
                cov = [number(v) for v in cov]
                if min(cov[::4]) < 0:
                    raise Refusal("invalid_covariance")
                covariance_type = msg.get("position_covariance_type", 1)
                if type(covariance_type) != int or covariance_type not in range(4):
                    raise Refusal("invalid_covariance_type")
                if covariance_type:
                    result["sigma_m"] = math.sqrt(max(cov[0], cov[4]))
        elif kind == ODOM:
            result.update(_odometry(msg, msg.get("geo_origin", geo_origin)))
        else:
            quat = [number(msg["orientation"][k]) for k in "xyzw"]
            if not math.isclose(math.hypot(*quat), 1.0, abs_tol=0.01):
                raise Refusal("invalid_quaternion")
            result.update(quaternion=quat, angular_velocity=[number(msg["angular_velocity"][k]) for k in "xyz"])
        return result
    except Refusal:
        raise
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError, RecursionError):
        raise Refusal("invalid_ros_message") from None


def _client_frame(opcode, body):
    mask = os.urandom(4)
    n = len(body)
    if n < 126:
        length = bytes([128 | n])
    elif n <= 65535:
        length = b"\xfe" + struct.pack(">H", n)
    else:
        length = b"\xff" + struct.pack(">Q", n)
    return bytes([128 | opcode]) + length + mask + bytes(b ^ mask[i%4] for i, b in enumerate(body))


def _read(reader, n):
    try:
        data = reader.read(n)
    except OSError:
        raise Refusal("ws_read_interrupted") from None
    if len(data) != n:
        raise Refusal("truncated_ws_frame")
    return data


def _frame(reader):
    first, length = _read(reader, 2)
    opcode = first & 15
    final = bool(first & 128)
    if first & 112 or length & 128 or opcode not in (0, 1, 8, 9, 10):
        raise Refusal("unsupported_ws_frame")
    if opcode >= 8 and (not final or length > 125):
        raise Refusal("invalid_ws_control")
    if length in (126, 127):
        extended = int.from_bytes(_read(reader, 2 if length == 126 else 8), "big")
        if extended < (126 if length == 126 else 65536) or extended > LIMIT:
            raise Refusal("invalid_ws_length")
        length = extended
    return final, opcode, _read(reader, length)


def _upgrade(sock, reader, target, authority):
    key = base64.b64encode(os.urandom(16)).decode()
    request = (f"GET {target} HTTP/1.1\r\nHost: {authority}\r\nUpgrade: websocket\r\n"
               f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
    sock.sendall(request.encode("ascii"))
    status = reader.readline(4096).split()
    if status[:2] != [b"HTTP/1.1", b"101"]:
        raise Refusal("ws_upgrade_rejected")
    headers = {}
    for _ in range(64):
        line = reader.readline(4096)
        if line == b"\r\n":
            break
        name, sep, value = line.partition(b":")
        if not sep or not line.endswith(b"\r\n") or name.lower() in headers:
            raise Refusal("invalid_ws_headers")
        headers[name.lower()] = value.strip()
    else:
        raise Refusal("invalid_ws_headers")
    accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest())
    connections = headers.get(b"connection", b"").lower().split(b",")
    if (headers.get(b"sec-websocket-accept") != accept
            or headers.get(b"upgrade", b"").lower() != b"websocket"
            or b"upgrade" not in [v.strip() for v in connections]
            or b"sec-websocket-extensions" in headers or b"sec-websocket-protocol" in headers):
        raise Refusal("invalid_ws_headers")


class Ros2WsBridge(Bridge):
    def __init__(self, client, platform_id="robot-1", geo_origin=None):
        super().__init__(client)
        self.platform_id = platform_id
        self.geo_origin = geo_origin
        self.latest_imu = {}
        self._socket = None

    def _send_control_op(self, op, payload):
        if op not in ALLOWED_WS_OPS or set(payload) != {"topic", "type"}:
            raise PermissionError("only typed subscriptions are allowed")
        if not isinstance(payload["topic"], str) or not payload["topic"]:
            raise ValueError("expected topic")
        body = json.dumps(dict(op=op, topic=payload["topic"], type=_type(payload["type"]))).encode()
        self._socket.sendall(_client_frame(1, body))

    def _ingest(self, message, mapping=None):
        self.stats.frames_seen += 1
        try:
            data = parse_ros2_message(message, topic_types=mapping, geo_origin=self.geo_origin)
            topic = data.pop("topic")
            if mapping is not None and topic not in mapping:
                raise Refusal("unsubscribed_topic")
            if data.pop("type") == IMU:
                self.latest_imu[topic] = data
            else:
                self.submit(self.client.ingest, platform_id=self.platform_id, adapter="ros2-ws",
                            source=f"{self.platform_id}{topic}", **data)
        except Refusal as exc:
            self.stats.refuse(str(exc))

    def ingest_ndjson(self, iterable):
        for line in iterable:
            self._ingest(line)
        return self.stats

    def run_websocket(self, url, topics, max_messages=None):
        if any(ord(c) < 33 or ord(c) > 126 for c in url):
            raise ValueError("expected ASCII ws URL with escaped path")
        parts = urlsplit(url)
        if parts.scheme != "ws" or not parts.hostname or parts.username is not None or parts.fragment:
            raise ValueError("expected local ws:// URL")
        host = loopback(parts.hostname)
        mapping = dict(topics) if isinstance(topics, dict) else {t: DEFAULT_TOPICS[t] for t in topics}
        if not mapping:
            raise ValueError("expected at least one subscription")
        target = (parts.path or "/") + ("?" + parts.query if parts.query else "")
        with socket.create_connection((host, parts.port or 80)) as sock, sock.makefile("rb") as reader:
            self._socket = sock
            upgraded = False
            close_body = b"\x03\xe8"
            try:
                _upgrade(sock, reader, target, parts.netloc)
                upgraded = True
                for topic, name in mapping.items():
                    self._send_control_op("subscribe", {"topic": topic, "type": name})
                close_body = self._receive(reader, mapping, max_messages)
            except Refusal as exc:
                self.stats.frames_seen += 1
                self.stats.refuse(str(exc))
                close_body = b"\x03\xea"
            finally:
                self._socket = None
                if upgraded:
                    try:
                        sock.sendall(_client_frame(8, close_body))
                    except OSError:
                        pass  # Peer may have already closed after its final frame.
        return self.stats

    def _receive(self, reader, mapping, limit):
        pending = None
        count = 0
        while limit is None or count < limit:
            final, opcode, data = _frame(reader)
            if opcode == 8:
                if pending is not None:
                    raise Refusal("truncated_ws_message")
                if data:
                    code = int.from_bytes(data[:2], "big")
                    if len(data) < 2 or not (code in (1000, 1001, 1002, 1003, 1007, 1008, 1009,
                                                      1010, 1011, 1012, 1013, 1014) or 3000 <= code <= 4999):
                        raise Refusal("invalid_ws_close")
                    try:
                        data[2:].decode("utf8")
                    except UnicodeDecodeError:
                        raise Refusal("invalid_ws_close") from None
                return data
            if opcode == 9:
                self._socket.sendall(_client_frame(10, data))
            if opcode >= 8:
                continue
            if (opcode == 1) != (pending is None):
                raise Refusal("invalid_ws_fragment")
            if pending is None:
                pending = bytearray()
            pending.extend(data)
            if len(pending) > LIMIT:
                raise Refusal("ws_message_too_large")
            if final:
                try:
                    message = pending.decode("utf8")
                except UnicodeDecodeError:
                    raise Refusal("invalid_ws_utf8") from None
                self._ingest(message, mapping)
                count += 1
                pending = None
        return b"\x03\xe8"
