"""Receive-only MAVLink common telemetry. Coverage uses synthetic frames.

Signed MAVLink 2 frames are parsed and their signature block is reported, but the signature is
not verified: no key is held, so ``signature_verified`` is always False.
"""
import math
import socket
import struct

from .common import Bridge, Refusal, position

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
PLATFORM_DOMAINS = ("air", "ground", "surface", "subsurface")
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


def _pressure(result):
    """Water-column view of a pressure sensor. Only meaningful when the sensor is wetted."""
    sea = max(0.0, (result["press_abs"] - STANDARD_ATMOSPHERE_HPA) * 0.01)
    result.update(sea_pressure_dbar=sea, hydrostatic_depth_m=sea * METRES_PER_DBAR,
                  temperature_c=result["temperature"] / 100.0,
                  water_temp_c=result["temperature"] / 100.0)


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


def decode_mavlink_frame(frame):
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
        _pressure(result)
    elif msg == 1:
        _sys_status(result)
    elif msg == 132:
        _distance(result, payload, v2)
    return result


class MavlinkUdpBridge(Bridge):
    def __init__(self, client, platform_prefix="uav", platform_domain=None):
        super().__init__(client)
        if platform_domain is not None and platform_domain not in PLATFORM_DOMAINS:
            raise ValueError(f"platform_domain must be one of {PLATFORM_DOMAINS} or None")
        self.platform_prefix = platform_prefix
        self.platform_domain = platform_domain
        self.latest = {}
        # Positive-down depth per (sysid, compid); bridge metadata, never sent to the node.
        self.latest_subsurface = {}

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
        try:
            data = decode_mavlink_frame(frame)
        except Refusal as exc:
            self.stats.refuse(str(exc))
            return self.stats
        key = data["sysid"], data["compid"]
        msg = data["msg_id"]
        cache = self.latest.setdefault(key, {})
        cache[msg] = data
        if self.platform_domain == "subsurface" and msg in (29, 137):
            self._record_depth(key)
        if msg in (24, 33):
            fields = {k: data[k] for k in ("lat_deg", "lon_deg", "alt_m")}
            if msg == 24:
                if data["eph"] != 65535:
                    fields["sigma_m"] = data["eph"] / 100  # HDOP times assumed 1 m UERE
                fields["confidence"] = 0.2 if data["fix_type"] < 2 else 1.0
            if 0 in cache:
                fields["mode"] = f"base={cache[0]['base_mode']} custom={cache[0]['custom_mode']}"
            if self.platform_domain is not None:
                fields["platform_domain"] = self.platform_domain
            if self.platform_domain == "subsurface":
                self._attach_depth(key, msg, data, fields)
            platform = f"{self.platform_prefix}-{key[0]}"
            self.submit(self.client.ingest, platform_id=platform, adapter="mavlink-udp",
                        source=f"{platform}/{key[1]}", **fields)
        return self.stats

    def _record_depth(self, key):
        """Refresh positive-down depth metadata; a submerged vehicle may never see GNSS."""
        pressure = self._water_pressure(key)
        if pressure is None:
            return None
        self.latest_subsurface[key] = dict(
            depth_m=pressure["hydrostatic_depth_m"], sea_pressure_dbar=pressure["sea_pressure_dbar"],
            water_temp_c=pressure["water_temp_c"], pressure_msg_id=pressure["msg_id"],
            vertical_datum="sea_surface", depth_basis="hydrostatic_approximation")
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
