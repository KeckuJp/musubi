"""Receive-only MAVLink common telemetry. Coverage uses synthetic frames."""
import math
import socket
import struct

from .common import Bridge, Refusal, position

# CRC extra, base wire struct, maximum payload including common.xml extensions.
MESSAGES = {
    0: (50, "<IBBBBB", 9),
    24: (24, "<QiiiHHHHBB", 52),
    30: (39, "<I6f", 28),
    33: (104, "<Iiiii3hH", 28),
    74: (20, "<4fhH", 20),
}


def _crc(data):
    crc = 0xffff
    for byte in data:
        tmp = byte ^ (crc & 255)
        tmp ^= (tmp << 4) & 255
        crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
    return crc


def decode_mavlink_frame(frame):
    if not frame or frame[0] not in (0xfe, 0xfd):
        raise Refusal("bad_magic")
    v2 = frame[0] == 0xfd
    start = 10 if v2 else 6
    if len(frame) < start + 2:
        raise Refusal("truncated_frame")
    size = frame[1]
    if v2 and frame[2]:
        raise Refusal("unsupported_incompat_flags")
    if len(frame) != start + size + 2:
        raise Refusal("frame_length")
    msg = int.from_bytes(frame[7:10], "little") if v2 else frame[5]
    if msg not in MESSAGES:
        raise Refusal("unsupported_message")
    extra, fmt, maximum = MESSAGES[msg]
    if _crc(frame[1:-2] + bytes([extra])) != int.from_bytes(frame[-2:], "little"):
        raise Refusal("bad_crc")
    base = struct.calcsize(fmt)
    if not 1 <= size <= maximum or (not v2 and size != base):
        raise Refusal("payload_length")
    values = struct.unpack(fmt, frame[start:start + min(size, base)].ljust(base, b"\0"))
    sysid, compid = frame[5:7] if v2 else frame[3:5]
    result = dict(msg_id=msg, sysid=sysid, compid=compid)
    if msg == 0:
        names = ("custom_mode", "vehicle_type", "autopilot", "base_mode", "system_status", "version")
    elif msg == 24:
        names = ("time_usec", "lat", "lon", "alt", "eph", "epv", "vel", "cog", "fix_type", "satellites")
    elif msg == 33:
        names = ("time_boot_ms", "lat", "lon", "alt", "relative_alt", "vx", "vy", "vz", "hdg")
    elif msg == 30:
        names = ("time_boot_ms", "roll", "pitch", "yaw", "rollspeed", "pitchspeed", "yawspeed")
    else:
        names = ("airspeed", "groundspeed", "alt", "climb", "heading", "throttle")
    if not all(math.isfinite(v) for v in values):
        raise Refusal("nonfinite_payload")
    result.update(zip(names, values))
    if msg in (24, 33):
        result.update(position(result["lat"]/1e7, result["lon"]/1e7, result["alt"]/1000))
    return result


class MavlinkUdpBridge(Bridge):
    def __init__(self, client, platform_prefix="uav"):
        super().__init__(client)
        self.platform_prefix = platform_prefix
        self.latest = {}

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
        if msg in (24, 33):
            fields = {k: data[k] for k in ("lat_deg", "lon_deg", "alt_m")}
            if msg == 24:
                if data["eph"] != 65535:
                    fields["sigma_m"] = data["eph"] / 100  # HDOP times assumed 1 m UERE
                fields["confidence"] = 0.2 if data["fix_type"] < 2 else 1.0
            if 0 in cache:
                fields["mode"] = f"base={cache[0]['base_mode']} custom={cache[0]['custom_mode']}"
            platform = f"{self.platform_prefix}-{key[0]}"
            self.submit(self.client.ingest, platform_id=platform, adapter="mavlink-udp",
                        source=f"{platform}/{key[1]}", **fields)
        return self.stats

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
