"""Receive-only MAVLink common telemetry. Coverage uses synthetic frames.

Signed MAVLink 2 frames are parsed and their signature block is reported, but the signature is
not verified: no key is held, so ``signature_verified`` is always False.
"""
import math
import socket
import struct

from .common import Bridge, Refusal, position
from .sidecar import (
    NAMESPACE_BY_DOMAIN,
    ODOM_SPEED_TRANSFORMER,
    QUATERNION_EULER_TRANSFORMER,
    HydrostaticDepthConfig,
    make_artifact_ref,
    quaternion_to_euler_deg,
    sha256_digest,
)

# CRC extra, base wire struct, maximum payload including common.xml extensions.
MESSAGES = {
    0: (50, "<IBBBBB", 9),
    1: (124, "<IIIHHhHHHHHHb", 43),
    24: (24, "<QiiiHHHHBB", 52),
    29: (115, "<Iffh", 16),
    30: (39, "<I6f", 28),
    33: (104, "<Iiiii3hH", 28),
    74: (20, "<4fhH", 20),
    132: (85, "<IHHHBBBB", 39),
    137: (195, "<Iffh", 16),
    331: (91, "<Qfff4fffffff21f21fBB", 233),
}
PLATFORM_DOMAINS = ("air", "ground", "surface", "subsurface", "space")
INCOMPAT_SIGNED = 0x01
SIGNATURE_LENGTH = 13
STANDARD_ATMOSPHERE_HPA = 1013.25
# Approximate seawater depth per decibar of sea pressure (mid-latitude, near surface).
METRES_PER_DBAR = 0.992
_NAMES = {
    0: ("custom_mode", "vehicle_type", "autopilot", "base_mode", "system_status", "version"),
    1: ("onboard_control_sensors_present", "onboard_control_sensors_enabled",
        "onboard_control_sensors_health", "load", "voltage_battery", "current_battery",
        "drop_rate_comm", "errors_comm", "errors_count1", "errors_count2", "errors_count3",
        "errors_count4", "battery_remaining"),
    24: ("time_usec", "lat", "lon", "alt", "eph", "epv", "vel", "cog", "fix_type", "satellites"),
    29: ("time_boot_ms", "press_abs", "press_diff", "temperature"),
    30: ("time_boot_ms", "roll", "pitch", "yaw", "rollspeed", "pitchspeed", "yawspeed"),
    33: ("time_boot_ms", "lat", "lon", "alt", "relative_alt", "vx", "vy", "vz", "hdg"),
    74: ("airspeed", "groundspeed", "alt", "climb", "heading", "throttle"),
    132: ("time_boot_ms", "min_distance", "max_distance", "current_distance", "type", "id",
          "orientation", "covariance"),
    137: ("time_boot_ms", "press_abs", "press_diff", "temperature"),
}
_ODOMETRY_SCALARS = ("time_usec", "x", "y", "z", "q_w", "q_x", "q_y", "q_z", "vx", "vy", "vz",
                     "rollspeed", "pitchspeed", "yawspeed")
# Diagonal of a row-major upper-triangular 6x6 covariance (21 values).
_COVARIANCE_DIAGONAL = (0, 6, 11, 15, 18, 20)


def _crc(data):
    crc = 0xffff
    for byte in data:
        tmp = byte ^ (crc & 255)
        tmp ^= (tmp << 4) & 255
        crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
    return crc


def _pressure(result, hydrostatic=None):
    """Water-column view of a pressure sensor. Only meaningful when the sensor is wetted."""
    if result["press_abs"] < 0:
        raise Refusal("payload_out_of_range")
    hydro = hydrostatic if hydrostatic is not None else HydrostaticDepthConfig.legacy_default()
    conv = hydro.convert_pressure_hpa(result["press_abs"])
    result.update(
        fluid_pressure_pa=conv.fluid_pressure_pa,
        sea_pressure_dbar=conv.sea_pressure_dbar,
        hydrostatic_depth_m=conv.depth_positive_down_m,
        depth_conversion_basis=conv.depth_conversion_basis,
        reference_atmosphere_hpa=conv.reference_atmosphere_hpa,
        water_density_kg_m3=conv.water_density_kg_m3,
        hydrostatic_approx=conv.is_approximation,
        temperature_c=result["temperature"] / 100.0,
        water_temp_c=result["temperature"] / 100.0,
    )


def _sys_status(result):
    voltage, current, remaining = (result[k] for k in ("voltage_battery", "current_battery",
                                                         "battery_remaining"))
    if remaining != -1 and not 0 <= remaining <= 100:
        raise Refusal("payload_out_of_range")
    result.update(voltage_battery_mv=None if voltage == 65535 else voltage,
                  current_battery_ca=None if current == -1 else current,
                  battery_remaining_pct=None if remaining == -1 else remaining)


def _distance(result, payload, v2):
    if result["min_distance"] > result["max_distance"]:
        raise Refusal("payload_out_of_range")
    result["range_m"] = result["current_distance"] / 100.0
    result["in_bounds"] = (result["min_distance"] <= result["current_distance"]
                           <= result["max_distance"])
    # MAVLink 2 extension; 0 means the sensor does not report signal quality.
    quality = payload.ljust(39, b"\0")[38] if v2 else 0
    if quality > 100:
        raise Refusal("payload_out_of_range")
    result["signal_quality_pct"] = quality or None


def _odometry(result, values):
    scalars = values[:14]
    if not all(math.isfinite(v) for v in scalars):
        raise Refusal("nonfinite_payload")
    result.update(zip(_ODOMETRY_SCALARS, scalars))
    result["q"] = [result.pop(k) for k in ("q_w", "q_x", "q_y", "q_z")]
    for name, block in (("pose", values[14:35]), ("velocity", values[35:56])):
        # A NaN first element declares the covariance unknown; anything else must be finite.
        known = math.isfinite(block[0])
        if known and not all(math.isfinite(v) for v in block):
            raise Refusal("nonfinite_payload")
        result[f"{name}_covariance_known"] = known
        result[f"{name}_variance_diagonal"] = (
            [block[i] for i in _COVARIANCE_DIAGONAL] if known else None)
    result["frame_id"], result["child_frame_id"] = values[56:58]
    euler = quaternion_to_euler_deg(*result["q"])
    if euler is None:
        result.update(attitude_roll_deg=None, attitude_pitch_deg=None, attitude_yaw_deg=None)
    else:
        result.update(attitude_roll_deg=euler[0], attitude_pitch_deg=euler[1],
                      attitude_yaw_deg=euler[2])
    result["odom_speed_mps"] = math.hypot(result["vx"], result["vy"], result["vz"])


def decode_mavlink_frame(frame, *, hydrostatic=None):
    if hydrostatic is not None and not isinstance(hydrostatic, HydrostaticDepthConfig):
        raise TypeError("hydrostatic must be a HydrostaticDepthConfig or None")
    if not frame or frame[0] not in (0xfe, 0xfd):
        raise Refusal("bad_magic")
    v2 = frame[0] == 0xfd
    start = 10 if v2 else 6
    if len(frame) < start + 2:
        raise Refusal("truncated_frame")
    size = frame[1]
    if v2 and frame[2] not in (0, INCOMPAT_SIGNED):
        raise Refusal("unsupported_incompat_flags")
    signed = v2 and frame[2] == INCOMPAT_SIGNED
    end = start + size
    if len(frame) != end + 2 + (SIGNATURE_LENGTH if signed else 0):
        raise Refusal("frame_length")
    msg = int.from_bytes(frame[7:10], "little") if v2 else frame[5]
    if msg not in MESSAGES:
        raise Refusal("unsupported_message")
    extra, fmt, maximum = MESSAGES[msg]
    if _crc(frame[1:end] + bytes([extra])) != int.from_bytes(frame[end:end + 2], "little"):
        raise Refusal("bad_crc")
    base = struct.calcsize(fmt)
    if not 1 <= size <= maximum or (not v2 and size != base):
        raise Refusal("payload_length")
    payload = frame[start:end]
    values = struct.unpack(fmt, payload[:base].ljust(base, b"\0"))
    sysid, compid = frame[5:7] if v2 else frame[3:5]
    result = dict(msg_id=msg, sysid=sysid, compid=compid)
    if signed:
        # Reported for audit only. Verification needs the shared secret, which is never held.
        result.update(signed=True, signature_link_id=frame[end + 2],
                      signature_timestamp_10us=int.from_bytes(frame[end + 3:end + 9], "little"),
                      signature_verified=False)
    if msg == 331:
        _odometry(result, values)
        return result
    if not all(math.isfinite(v) for v in values):
        raise Refusal("nonfinite_payload")
    result.update(zip(_NAMES[msg], values))
    if msg in (24, 33):
        result.update(position(result["lat"]/1e7, result["lon"]/1e7, result["alt"]/1000))
    elif msg in (29, 137):
        _pressure(result, hydrostatic)
    elif msg == 1:
        _sys_status(result)
    elif msg == 132:
        _distance(result, payload, v2)
    return result


class MavlinkUdpBridge(Bridge):
    def __init__(self, client, platform_prefix="uav", platform_domain=None, *,
                 hydrostatic=None, sidecar_sink=None):
        super().__init__(client, sidecar_sink=sidecar_sink)
        if platform_domain is not None and platform_domain not in PLATFORM_DOMAINS:
            raise ValueError(f"platform_domain must be one of {PLATFORM_DOMAINS} or None")
        if hydrostatic is not None and not isinstance(hydrostatic, HydrostaticDepthConfig):
            raise TypeError("hydrostatic must be a HydrostaticDepthConfig or None")
        self.platform_prefix = platform_prefix
        self.platform_domain = platform_domain
        self.hydrostatic = hydrostatic
        self.latest = {}
        # Positive-down depth per (sysid, compid); bridge metadata, never sent to the node.
        self.latest_subsurface = {}

    def _effective_hydrostatic(self) -> HydrostaticDepthConfig:
        return (self.hydrostatic if self.hydrostatic is not None
                else HydrostaticDepthConfig.legacy_default())

    def _sidecar_namespace(self) -> str:
        if self.platform_domain is not None:
            return NAMESPACE_BY_DOMAIN[self.platform_domain]
        return "air.uav"

    def _water_pressure(self, key):
        """Prefer the external water-pressure sensor (SCALED_PRESSURE2) over the primary one."""
        candidates = [self.latest.get(key, {})]
        candidates += [cache for other, cache in sorted(self.latest.items())
                       if other != key and other[0] == key[0]]
        for msg in (137, 29):
            for cache in candidates:
                if msg in cache:
                    return cache[msg]
        return None

    def ingest_frame(self, frame):
        self.stats.frames_seen += 1
        raw_frame = bytes(frame) if isinstance(frame, (bytes, bytearray, memoryview)) else frame
        try:
            data = decode_mavlink_frame(raw_frame, hydrostatic=self.hydrostatic)
        except Refusal as exc:
            self.stats.refuse(str(exc))
            return self.stats
        key = data["sysid"], data["compid"]
        msg = data["msg_id"]
        cache = self.latest.setdefault(key, {})
        cache[msg] = data
        if self.platform_domain == "subsurface" and msg in (29, 137):
            self._record_depth(key)
        self._emit_sidecar(key, msg, data, raw_frame)
        if msg in (24, 33):
            fields = {k: data[k] for k in ("lat_deg", "lon_deg", "alt_m")}
            if msg == 24:
                if data["eph"] != 65535:
                    fields["sigma_m"] = data["eph"] / 100  # HDOP times assumed 1 m UERE
                fields["confidence"] = 0.2 if data["fix_type"] < 2 else 1.0
            if 0 in cache:
                fields["mode"] = f"base={cache[0]['base_mode']} custom={cache[0]['custom_mode']}"
            if self.platform_domain is not None:
                fields["platform_domain"] = "unknown" if self.platform_domain == "space" else self.platform_domain
            if self.platform_domain == "subsurface":
                self._attach_depth(key, msg, data, fields)
            platform = f"{self.platform_prefix}-{key[0]}"
            self.submit(self.client.ingest, platform_id=platform, adapter="mavlink-udp",
                        source=f"{platform}/{key[1]}", **fields)
        return self.stats

    def _emit_sidecar(self, key, msg, data, raw_frame):
        if msg in (0, 24, 33):
            return
        namespace = self._sidecar_namespace()
        platform = f"{self.platform_prefix}-{key[0]}"
        source_id = f"{platform}/{key[1]}"
        artifacts = [make_artifact_ref(sha256_digest(raw_frame), "application/octet-stream", "raw_input")]
        if "time_boot_ms" in data:
            event_time_ns = int(data["time_boot_ms"]) * 1_000_000
            clock_basis = "boot_relative"
        elif "time_usec" in data:
            usec = int(data["time_usec"])
            event_time_ns = usec * 1_000
            clock_basis = "rtc_set_once" if usec >= 1_000_000_000_000_000 else "boot_relative"
        else:
            event_time_ns = 0
            clock_basis = "unknown"

        def emit(semantic_id, value_kind, value, unit, *, sensor_location, derived=False,
                 transformer=None, missing=None, valid_range=None, quality_status="good",
                 quality_flags=()):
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

        if msg == 1:
            voltage_mv = data["voltage_battery_mv"]
            emit(
                "battery_voltage_v", "f64",
                None if voltage_mv is None else voltage_mv / 1000.0, "V",
                sensor_location="sys_status",
                missing=None if voltage_mv is not None
                else {"reason": "sentinel", "encoded_value": str(data["voltage_battery"])},
            )
            current_ca = data["current_battery_ca"]
            emit(
                "battery_current_a", "f64",
                None if current_ca is None else current_ca / 100.0, "A",
                sensor_location="sys_status",
                missing=None if current_ca is not None
                else {"reason": "sentinel", "encoded_value": str(data["current_battery"])},
            )
            remaining = data["battery_remaining_pct"]
            emit(
                "battery_remaining_pct", "f64",
                None if remaining is None else float(remaining), "%",
                sensor_location="sys_status",
                missing=None if remaining is not None
                else {"reason": "sentinel", "encoded_value": str(data["battery_remaining"])},
            )
        elif msg in (29, 137):
            location = "scaled_pressure2" if msg == 137 else "scaled_pressure"
            hydro = self._effective_hydrostatic()
            tx = hydro.transformer_reference()
            q_status = hydro.quality_status()
            q_flags = hydro.quality_flags()
            emit("fluid_pressure_pa", "f64", data["fluid_pressure_pa"], "Pa",
                 sensor_location=location)
            emit("sea_pressure_dbar", "f64", data["sea_pressure_dbar"], "dbar",
                 sensor_location=location, derived=True, transformer=tx,
                 quality_status=q_status, quality_flags=q_flags)
            emit("water_temp_deg_c", "f64", data["water_temp_c"], "degC",
                 sensor_location=location)
            if self.platform_domain == "subsurface":
                emit("depth_positive_down_m", "f64", data["hydrostatic_depth_m"], "m",
                     sensor_location=location, derived=True, transformer=tx,
                     quality_status=q_status, quality_flags=q_flags)
                emit("depth_conversion_basis", "text", data["depth_conversion_basis"], None,
                     sensor_location=location, derived=True, transformer=tx,
                     quality_status=q_status, quality_flags=q_flags)
                emit("reference_atmosphere_hpa", "f64", data["reference_atmosphere_hpa"], "hPa",
                     sensor_location=location, derived=True, transformer=tx,
                     quality_status=q_status, quality_flags=q_flags)
                emit("water_density_kg_m3", "f64", data["water_density_kg_m3"], "kg/m3",
                     sensor_location=location, derived=True, transformer=tx,
                     quality_status=q_status, quality_flags=q_flags)
        elif msg == 30:
            emit("attitude_roll_deg", "f64", math.degrees(data["roll"]), "deg",
                 sensor_location="attitude")
            emit("attitude_pitch_deg", "f64", math.degrees(data["pitch"]), "deg",
                 sensor_location="attitude")
            emit("attitude_yaw_deg", "f64", math.degrees(data["yaw"]), "deg",
                 sensor_location="attitude")
            emit("angular_rate_z_rad_s", "f64", data["yawspeed"], "rad/s",
                 sensor_location="attitude")
        elif msg == 74:
            emit("ground_speed_mps", "f64", data["groundspeed"], "m/s",
                 sensor_location="vfr_hud")
            if 0 <= data["heading"] <= 360:
                emit("heading_true_deg", "f64", float(data["heading"] % 360), "deg",
                     sensor_location="vfr_hud")
            if namespace == "air.uav":
                emit("airspeed_indicated_mps", "f64", data["airspeed"], "m/s",
                     sensor_location="vfr_hud")
        elif msg == 132:
            in_bounds = data["in_bounds"]
            emit(
                "rangefinder_distance_m", "f64", data["range_m"], "m",
                sensor_location=f"distance_sensor_{data['id']}",
                valid_range=(data["min_distance"] / 100.0, data["max_distance"] / 100.0),
                quality_status="good" if in_bounds else "suspect",
                quality_flags=() if in_bounds else ("out_of_declared_range",),
            )
        elif msg == 331:
            for sem_id in ("attitude_roll_deg", "attitude_pitch_deg", "attitude_yaw_deg"):
                val = data[sem_id]
                emit(
                    sem_id, "f64", val, "deg",
                    sensor_location="odometry",
                    derived=True,
                    transformer=QUATERNION_EULER_TRANSFORMER,
                    missing=None if val is not None else {"reason": "not_observed"},
                )
            emit("odom_speed_mps", "f64", data["odom_speed_mps"], "m/s",
                 sensor_location="odometry", derived=True, transformer=ODOM_SPEED_TRANSFORMER)
            emit("odom_vx_mps", "f64", data["vx"], "m/s", sensor_location="odometry")
            emit("odom_vy_mps", "f64", data["vy"], "m/s", sensor_location="odometry")
            emit("odom_vz_mps", "f64", data["vz"], "m/s", sensor_location="odometry")
            emit("angular_rate_z_rad_s", "f64", data["yawspeed"], "rad/s",
                 sensor_location="odometry")

    def _record_depth(self, key):
        """Refresh positive-down depth metadata; a submerged vehicle may never see GNSS."""
        pressure = self._water_pressure(key)
        if pressure is None:
            return None
        basis = (
            "hydrostatic_approximation"
            if self.hydrostatic is None
            else pressure["depth_conversion_basis"]
        )
        self.latest_subsurface[key] = dict(
            depth_m=pressure["hydrostatic_depth_m"],
            sea_pressure_dbar=pressure["sea_pressure_dbar"],
            water_temp_c=pressure["water_temp_c"],
            pressure_msg_id=pressure["msg_id"],
            vertical_datum="sea_surface",
            depth_basis=basis,
            depth_conversion_basis=pressure["depth_conversion_basis"],
            reference_atmosphere_hpa=pressure["reference_atmosphere_hpa"],
            water_density_kg_m3=pressure["water_density_kg_m3"],
        )
        return self.latest_subsurface[key]

    def _attach_depth(self, key, msg, data, fields):
        depth = self._record_depth(key)
        # A GNSS altitude without a 3D fix is not a measurement; use the hydrostatic depth.
        if depth is not None and msg == 24 and data["fix_type"] < 3:
            fields.update(alt_m=-depth["depth_m"], alt_datum="sea_surface_hydrostatic")

    def run(self, host="127.0.0.1", port=14550, max_frames=None, stop_event=None):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_DGRAM) as sock:
            sock.bind((host, port))
            sock.settimeout(0.25)
            count = 0
            while max_frames is None or count < max_frames:
                if stop_event is not None and stop_event.is_set():
                    break
                try:
                    packet, _ = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                # UDP may batch packets. A damaged header consumes the remaining tail.
                offset = 0
                while True:
                    tail = packet[offset:]
                    length = len(tail)
                    if length >= 3 and tail[0] in (0xfe, 0xfd):
                        length = tail[1] + (8 if tail[0] == 0xfe else 12)
                        if tail[0] == 0xfd and tail[2] & 1:
                            length += 13
                    elif tail and tail[0] not in (0xfe, 0xfd):
                        # Account for the damaged span and resume at the next candidate header.
                        length = next((i for i, byte in enumerate(tail) if byte in (0xfe, 0xfd)),
                                      len(tail))
                    self.ingest_frame(tail[:length])
                    offset += length
                    count += 1
                    if offset >= len(packet) or (max_frames is not None and count >= max_frames):
                        break
        return self.stats
