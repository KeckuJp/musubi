"""Local rosbridge JSON subscriptions and synthetic NDJSON replay."""
import base64
import hashlib
import json
import math
import os
import re
import socket
import struct
from urllib.parse import urlsplit

from .common import Bridge, Refusal, loopback, number, position
from .sidecar import (
    LASERSCAN_NEAREST_TRANSFORMER,
    NAMESPACE_BY_DOMAIN,
    QUATERNION_EULER_TRANSFORMER,
    HydrostaticDepthConfig,
    canonical_json_bytes,
    make_artifact_ref,
    quaternion_to_euler_deg,
    sha256_digest,
)

ALLOWED_WS_OPS = frozenset({"subscribe"})
PLATFORM_DOMAINS = ("air", "ground", "surface", "subsurface", "space")
LIMIT = 1 << 20
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
FIX = "sensor_msgs/msg/NavSatFix"
ODOM = "nav_msgs/msg/Odometry"
IMU = "sensor_msgs/msg/Imu"
FLUID_PRESSURE = "sensor_msgs/msg/FluidPressure"
RANGE = "sensor_msgs/msg/Range"
LASER_SCAN = "sensor_msgs/msg/LaserScan"
BATTERY = "sensor_msgs/msg/BatteryState"
# Sensor-only types: cached as bridge metadata; the observation node has no field for them.
SENSOR_TYPES = (IMU, FLUID_PRESSURE, RANGE, LASER_SCAN, BATTERY)
DEFAULT_TOPICS = {"/gps/fix": FIX, "/fix": FIX, "/odom": ODOM, "/imu": IMU, "/imu/data": IMU,
                  "/pressure": FLUID_PRESSURE, "/range": RANGE, "/scan": LASER_SCAN,
                  "/battery_state": BATTERY}
# Motion-request message types and topic names are refused outright, even for reading.
FORBIDDEN_TYPES = frozenset({
    "geometry_msgs/msg/Twist", "geometry_msgs/msg/TwistStamped",
    "ackermann_msgs/msg/AckermannDrive", "ackermann_msgs/msg/AckermannDriveStamped",
    "trajectory_msgs/msg/JointTrajectory", "mavros_msgs/msg/OverrideRCIn",
    "px4_msgs/msg/ActuatorMotors", "px4_msgs/msg/ActuatorServos", "px4_msgs/msg/VehicleCommand",
})
_FORBIDDEN_TOPIC_SEGMENT = re.compile(r"(?:^|_)cmd(?:_|$)|^actuator|setpoint|override")
MAX_SCAN_SAMPLES = 100_000
STANDARD_ATMOSPHERE_PA = 101325.0


def _forbidden(topic, *types):
    for name in types:
        if isinstance(name, str) and (name in FORBIDDEN_TYPES
                                      or name.replace("/", "/msg/", 1) in FORBIDDEN_TYPES):
            return True
    return any(_FORBIDDEN_TOPIC_SEGMENT.search(part) for part in topic.lower().split("/") if part)


def _type(name):
    if not isinstance(name, str):
        raise Refusal("unsupported_ros_type")
    for supported in (FIX, ODOM, *SENSOR_TYPES):
        if name in (supported, supported.replace("/msg/", "/")):
            return supported
    raise Refusal("unsupported_ros_type")


def _maybe(msg, key):
    """Optional numeric field. rosbridge encodes an unmeasured NaN as null."""
    value = msg.get(key)
    return None if value is None else number(value)


def _finite_or_none(value):
    if value is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _range(msg):
    low, high = number(msg["min_range"]), number(msg["max_range"])
    radiation = msg["radiation_type"]
    if type(radiation) != int or radiation not in (0, 1) or not 0 <= low <= high:
        raise Refusal("invalid_range_message")
    value = _finite_or_none(msg.get("range"))
    return dict(range_m=value, min_range_m=low, max_range_m=high, radiation_type=radiation,
                field_of_view_rad=_maybe(msg, "field_of_view"),
                in_bounds=value is not None and low <= value <= high)


def _scan(msg):
    low, high = number(msg["range_min"]), number(msg["range_max"])
    ranges = msg["ranges"]
    if not isinstance(ranges, list) or len(ranges) > MAX_SCAN_SAMPLES or not 0 <= low < high:
        raise Refusal("invalid_scan_message")
    # inf/nan (or rosbridge null) and out-of-limit returns are not obstacles.
    valid = [(r, i) for i, r in enumerate(map(_finite_or_none, ranges))
             if r is not None and low <= r <= high]
    nearest = min(valid) if valid else None
    result = dict(range_min_m=low, range_max_m=high, sample_count=len(ranges),
                  valid_count=len(valid), nearest_obstacle_m=None if nearest is None else nearest[0],
                  nearest_bearing_rad=None)
    if nearest is not None and "angle_min" in msg and "angle_increment" in msg:
        result["nearest_bearing_rad"] = (number(msg["angle_min"])
                                         + nearest[1] * number(msg["angle_increment"]))
    return result


def _battery(msg):
    percentage = _maybe(msg, "percentage")
    if percentage is not None and not 0 <= percentage <= 1:
        raise Refusal("invalid_battery_message")
    return dict(voltage_v=_maybe(msg, "voltage"), current_a=_maybe(msg, "current"),
                percentage=percentage,
                battery_remaining_pct=None if percentage is None else percentage * 100)


def _fluid_pressure(msg, hydrostatic=None):
    pressure = number(msg["fluid_pressure"])
    if pressure < 0:
        raise Refusal("invalid_pressure_message")
    hydro = hydrostatic if hydrostatic is not None else HydrostaticDepthConfig()
    conv = hydro.convert_pressure_pa(pressure)
    return dict(
        fluid_pressure_pa=pressure,
        variance=_maybe(msg, "variance"),
        sea_pressure_dbar=conv.sea_pressure_dbar,
        depth_positive_down_m=conv.depth_positive_down_m,
        depth_conversion_basis=conv.depth_conversion_basis,
        reference_atmosphere_hpa=conv.reference_atmosphere_hpa,
        water_density_kg_m3=conv.water_density_kg_m3,
        hydrostatic_approx=conv.is_approximation,
    )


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


def _header_time(msg):
    header = msg.get("header") if isinstance(msg, dict) else None
    stamp = header.get("stamp") if isinstance(header, dict) else None
    if isinstance(stamp, dict):
        sec = stamp.get("sec", stamp.get("secs"))
        nsec = stamp.get("nanosec", stamp.get("nsecs", 0))
        if type(sec) is int and type(nsec) is int and 0 <= nsec < 1_000_000_000:
            return sec * 1_000_000_000 + nsec, "rtc_set_once"
    return 0, "host_received"


def parse_ros2_message(message, *, topic_types=None, geo_origin=None, hydrostatic=None):
    if hydrostatic is not None and not isinstance(hydrostatic, HydrostaticDepthConfig):
        raise TypeError("hydrostatic must be a HydrostaticDepthConfig or None")
    try:
        if isinstance(message, (str, bytes)):
            message = json.loads(message, parse_constant=_reject_constant)
        if not isinstance(message, dict) or message.get("op") != "publish":
            raise Refusal("unsupported_ros_op")
        topic, msg = message["topic"], message["msg"]
        if not isinstance(topic, str) or not topic or not isinstance(msg, dict):
            raise Refusal("invalid_ros_envelope")
        mapping = DEFAULT_TOPICS if topic_types is None else topic_types
        if _forbidden(topic, message.get("type"), mapping.get(topic)):
            raise Refusal("forbidden_command_topic")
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
        elif kind == FLUID_PRESSURE:
            result.update(_fluid_pressure(msg, hydrostatic))
        elif kind == RANGE:
            result.update(_range(msg))
        elif kind == LASER_SCAN:
            result.update(_scan(msg))
        elif kind == BATTERY:
            result.update(_battery(msg))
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
    def __init__(self, client, platform_id="robot-1", geo_origin=None, platform_domain="ground", *,
                 hydrostatic=None, sidecar_sink=None):
        super().__init__(client, sidecar_sink=sidecar_sink)
        if platform_domain not in PLATFORM_DOMAINS:
            raise ValueError(f"platform_domain must be one of {PLATFORM_DOMAINS}")
        if hydrostatic is not None and not isinstance(hydrostatic, HydrostaticDepthConfig):
            raise TypeError("hydrostatic must be a HydrostaticDepthConfig or None")
        self.platform_id = platform_id
        self.geo_origin = geo_origin
        self.platform_domain = platform_domain
        self.hydrostatic = hydrostatic
        self.latest_imu = {}
        # Latest sensor-only message per topic (IMU, pressure, range, scan, battery).
        self.latest_sensors = {}
        self._socket = None

    def _effective_hydrostatic(self) -> HydrostaticDepthConfig:
        return self.hydrostatic if self.hydrostatic is not None else HydrostaticDepthConfig()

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
            data = parse_ros2_message(
                message,
                topic_types=mapping,
                geo_origin=self.geo_origin,
                hydrostatic=self.hydrostatic,
            )
            topic = data.pop("topic")
            if mapping is not None and topic not in mapping:
                raise Refusal("unsubscribed_topic")
            kind = data.pop("type")
            if kind in SENSOR_TYPES:
                if kind == IMU:
                    self.latest_imu[topic] = data
                self.latest_sensors[topic] = dict(data, type=kind)
                self._emit_sensor_sidecar(message, topic, kind, data)
            else:
                self.submit(
                    self.client.ingest,
                    platform_id=self.platform_id,
                    platform_domain="unknown" if self.platform_domain == "space" else self.platform_domain,
                    adapter="ros2-ws",
                    source=f"{self.platform_id}{topic}",
                    **data,
                )
        except Refusal as exc:
            self.stats.refuse(str(exc))

    def _emit_sensor_sidecar(self, raw_message, topic, kind, data):
        if isinstance(raw_message, bytes):
            raw_bytes = raw_message
            parsed_msg = json.loads(raw_message).get("msg", {})
        elif isinstance(raw_message, str):
            raw_bytes = raw_message.encode("utf-8")
            parsed_msg = json.loads(raw_message).get("msg", {})
        else:
            raw_bytes = canonical_json_bytes(raw_message)
            parsed_msg = raw_message.get("msg", {}) if isinstance(raw_message, dict) else {}
        event_time_ns, clock_basis = _header_time(parsed_msg)
        namespace = NAMESPACE_BY_DOMAIN[self.platform_domain]
        source_id = f"{self.platform_id}{topic}"
        sensor_location = topic.strip("/") or "ros2_sensor"
        artifacts = [make_artifact_ref(sha256_digest(raw_bytes), "application/json", "raw_input")]

        def emit(semantic_id, value_kind, value, unit, *, derived=False, transformer=None,
                 missing=None, valid_range=None, quality_status="good", quality_flags=()):
            self.sidecar.emit_observation(
                namespace=namespace,
                semantic_id=semantic_id,
                value_kind=value_kind,
                value=value,
                missing=missing,
                unit=unit,
                event_time_ns=event_time_ns,
                clock_basis=clock_basis,
                source_id=source_id,
                sensor_location=sensor_location,
                raw_artifacts=artifacts,
                observation_kind="derived" if derived else "raw",
                transformer=transformer,
                quality_status=quality_status,
                quality_flags=quality_flags,
                valid_range=valid_range,
            )

        if kind == IMU:
            qx, qy, qz, qw = data["quaternion"]
            euler = quaternion_to_euler_deg(qw, qx, qy, qz)
            for idx, sem_id in enumerate(("attitude_roll_deg", "attitude_pitch_deg", "attitude_yaw_deg")):
                val = None if euler is None else euler[idx]
                emit(
                    sem_id, "f64", val, "deg",
                    derived=True,
                    transformer=QUATERNION_EULER_TRANSFORMER,
                    missing=None if val is not None else {"reason": "not_observed"},
                )
            emit("angular_rate_z_rad_s", "f64", data["angular_velocity"][2], "rad/s")
        elif kind == FLUID_PRESSURE:
            hydro = self._effective_hydrostatic()
            tx = hydro.transformer_reference()
            q_status = hydro.quality_status()
            q_flags = hydro.quality_flags()
            emit("fluid_pressure_pa", "f64", data["fluid_pressure_pa"], "Pa")
            emit("sea_pressure_dbar", "f64", data["sea_pressure_dbar"], "dbar",
                 derived=True, transformer=tx, quality_status=q_status, quality_flags=q_flags)
            emit("depth_positive_down_m", "f64", data["depth_positive_down_m"], "m",
                 derived=True, transformer=tx, quality_status=q_status, quality_flags=q_flags)
            if self.platform_domain == "subsurface":
                emit("depth_conversion_basis", "text", data["depth_conversion_basis"], None,
                     derived=True, transformer=tx, quality_status=q_status, quality_flags=q_flags)
                emit("reference_atmosphere_hpa", "f64", data["reference_atmosphere_hpa"], "hPa",
                     derived=True, transformer=tx, quality_status=q_status, quality_flags=q_flags)
                emit("water_density_kg_m3", "f64", data["water_density_kg_m3"], "kg/m3",
                     derived=True, transformer=tx, quality_status=q_status, quality_flags=q_flags)
        elif kind == RANGE:
            val = data["range_m"]
            in_bounds = data["in_bounds"]
            emit(
                "rangefinder_distance_m", "f64", val, "m",
                valid_range=(data["min_range_m"], data["max_range_m"]),
                missing=None if val is not None else {"reason": "not_observed"},
                quality_status="good" if (val is None or in_bounds) else "suspect",
                quality_flags=() if (val is None or in_bounds) else ("out_of_declared_range",),
            )
        elif kind == LASER_SCAN:
            nearest_m = data["nearest_obstacle_m"]
            bearing_rad = data["nearest_bearing_rad"]
            emit(
                "lidar_nearest_obstacle_m", "f64", nearest_m, "m",
                derived=True,
                transformer=LASERSCAN_NEAREST_TRANSFORMER,
                valid_range=(data["range_min_m"], data["range_max_m"]),
                missing=None if nearest_m is not None else {"reason": "not_observed"},
            )
            emit(
                "lidar_nearest_bearing_rad", "f64", bearing_rad, "rad",
                derived=True,
                transformer=LASERSCAN_NEAREST_TRANSFORMER,
                missing=None if bearing_rad is not None else {"reason": "not_observed"},
            )
        elif kind == BATTERY:
            for key, sem_id, unit in (
                ("voltage_v", "battery_voltage_v", "V"),
                ("current_a", "battery_current_a", "A"),
                ("battery_remaining_pct", "battery_remaining_pct", "%"),
            ):
                val = data[key]
                emit(
                    sem_id, "f64", val, unit,
                    missing=None if val is not None else {"reason": "not_observed"},
                )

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
        if any(_forbidden(topic, name) for topic, name in mapping.items()):
            raise Refusal("forbidden_command_topic")  # Refused before any connection is opened.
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
