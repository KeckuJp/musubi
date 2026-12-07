"""Offline inspectors. Offsets are zero-based from the beginning of the upload."""

from bisect import bisect_right
import csv
import hashlib
import io
import json
import math
import re
from collections import deque
import struct
import time
from pathlib import PurePosixPath

from musubi_ocean import envelope, read_argo_netcdf, read_oceangliders_netcdf

from .profiles import compact_profile, profile_view
from ._mavlink_table import MESSAGES
from .log_samples import ULOG_MAGIC, crc16

MAX_LOG = 32 * 1024 * 1024
MAX_PARAMS = 4096
PARAM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
MAVLINK_MARKERS = (0xFD, 0xFE)


class Track:
    """Bound retained samples while keeping both ends of a recording."""

    def __init__(self, source, coordinates):
        self.source, self.coordinates = source, coordinates
        self.rows, self.count, self.stride, self.last = [], 0, 1, None

    def add(self, row):
        self.last = row
        if self.count % self.stride == 0:
            self.rows.append(row)
            if len(self.rows) >= 4096:
                self.rows = self.rows[::2]
                self.stride *= 2
        self.count += 1

    def points(self):
        return self.rows + ([self.last] if self.rows and self.last != self.rows[-1] else [])


def project(origin, point):
    lat, lon, alt = point
    east = math.radians((lon - origin[1] + 180) % 360 - 180) * 6378137 * math.cos(math.radians(origin[0]))
    north = math.radians(lat - origin[0]) * 6378137
    return [round(east, 5), round(north, 5), round(alt - origin[2], 5)]


class Timeline:
    def __init__(self, points):
        self.fixes = {max(0., t): xyz for t, *xyz in points}
        self.times = sorted(self.fixes)

    def bracket(self, t):
        i = max(0, bisect_right(self.times, t) - 1)
        return self.times[i], self.times[min(i + 1, len(self.times) - 1)]

    def at(self, t):
        start, end = self.bracket(t)
        u = max(0., min(1., (t-start) / (end-start))) if end > start else 0.
        return [round(a + (b-a)*u, 5) for a, b in zip(self.fixes[start], self.fixes[end])]


PAIRINGS = (
    ("local", "target", "command_vs_estimate", "Local Position (EKF)", "Setpoint Target"),
    ("fused", "gps2", "sensor_cross_check", "FC Fused (MSL)", "Secondary GNSS"),
    ("fused", "gps", "sensor_cross_check", "FC Fused (MSL)", "Raw GNSS"),
    ("gps", "gps2", "sensor_cross_check", "Primary GNSS", "Secondary GNSS"),
)


class Report:
    def __init__(self, data, filename):
        self.summary = dict(
            records_total=0,
            crc_verified=0,
            crc_corrupted=0,
            unqualified_msgids=0,
            absence_windows=0,
            clock_basis="unknown",
            duration_s=0.0,
            dialects_seen=[],
        )
        self.channels = {}
        self.buckets = {}
        self.width = 1
        self.anomalies = []
        self.total_issues = 0
        self.first_us = None
        self.format = "unknown_raw"
        self.data = data
        self.filename = filename
        self.primary = Track(None, None)
        self.climb_reference = []
        self.tracks = {}
        self.group = None
        self.subsystems = {"warn": deque(maxlen=512), "error": deque(maxlen=512)}
        self.systems_lost = {}
        self.current_system = None
        self.first_voltage = {}
        self.extracted_params = {}
        self.default_params = set()

    def param(self, key, value, *, default=False):
        """Keep one decoded controller parameter. Saved defaults never replace a logged value."""
        if not isinstance(key, str) or not PARAM_NAME.fullmatch(key):
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return
        params = self.extracted_params
        if default and key in params and key not in self.default_params:
            return
        if key not in params and len(params) >= MAX_PARAMS:
            return
        params[key] = value
        if default:
            self.default_params.add(key)
        else:
            self.default_params.discard(key)

    def position(self, t, lat, lon, alt, source, role=None, group=None):
        try:
            if any(isinstance(v, bool) for v in (lat, lon, alt)):
                return
            lat, lon, alt = float(lat), float(lon), float(alt)
        except (ValueError, OverflowError, TypeError):
            return
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and abs(alt) < 1e8):
            return
        self.retain(t, (lat, lon, alt), source, "geodetic", role, group)

    def local_ned(self, t, north, east, down, source, role=None, group=None):
        if all(type(v) in (float, int) and abs(v) < 1e8 for v in (north, east, down)):
            self.retain(t, (east, north, -down), source, "local_enu", role, group)

    def retain(self, t, point, source, coordinates, role=None, group=None):
        measured = role not in ("target", "climb")
        if measured and self.primary.source is None:
            self.primary = Track(source, coordinates)
            self.group = group
            if group is not None:
                self.tracks = {k: v for k, v in self.tracks.items() if k[0] == group}
                for level, items in self.subsystems.items():
                    self.subsystems[level] = deque((item for item in items if item[0] == group), maxlen=512)
        track = self.primary if measured and source == self.primary.source else None
        if role and (self.group is None or group == self.group):
            key = group, role
            if key not in self.tracks and len(self.tracks) < 32:
                self.tracks[key] = track or Track(source, coordinates)
            candidate = self.tracks.get(key)
            if candidate and candidate.source == source:
                track = candidate
        if track:
            track.add((t, *point))

    def time(self, us):
        if self.first_us is None:
            self.first_us = us
        t = round((us - self.first_us) / 1e6, 6)
        self.summary["duration_s"] = max(self.summary["duration_s"], t)
        return t

    def bucket(self, t):
        # Coarsen even for widely separated timestamps without allocating empty bins.
        while abs(t) / self.width >= 512:
            self.width *= 2
            old, self.buckets = self.buckets, {}
            for key, counts in old.items():
                target = self.buckets.setdefault(key // 2, [0, 0, 0])
                for i, val in enumerate(counts):
                    target[i] += val
        return self.buckets.setdefault(math.floor(t / self.width), [0, 0, 0])

    def record(self, name, t=0.0, dialect=None, verified=None):
        if name not in self.channels and len(self.channels) >= 4096:
            name = "Other channels"
        row = self.channels.setdefault(name, dict(name=name, dialect=dialect, count=0, crc_ok=None))
        row["count"] += 1
        if verified is False or row["crc_ok"] is None:
            row["crc_ok"] = verified
        self.summary["records_total"] += 1
        self.bucket(t)[0] += 1

    def issue(self, offset, t, kind, detail, severity="warn", start_s=None, channel=None, target_role=None):
        self.total_issues += 1
        if len(self.anomalies) < 1024:
            self.anomalies.append(
                dict(offset_bytes=offset, time_s=t, severity=severity, kind=kind, detail=detail, start_s=start_s,
                     channel=channel, target_role=target_role, system_id=self.current_system)
            )
        if kind in ("ABSENCE_WINDOW", "SILENCE_WINDOW", "DROPOUT"):
            self.summary["absence_windows"] += 1
            self.bucket(t)[2] += 1
        if severity == "error":
            self.bucket(t)[1] += 1

    def subsystem(self, t, kind, detail, group=None, severity="warn", *, target_role=None):
        if self.group is not None and group != self.group:
            return
        role, title, hint = {
            "GNSS_FIX_LOSS": ("gnss", "Receiver lacks a 3D fix", "Inspect the antenna and receiver fix status."),
            "HIGH_VIBRATION": ("imu", "High vibration", "Inspect the IMU mount and clipping counters."),
            "BATTERY_SAG": ("battery", "Battery warning", "Inspect pack voltage and remaining charge."),
            "FC_STATUSTEXT": ("flight_controller", "Controller status", "Review the original controller message."),
        }[kind]
        items = self.subsystems[severity]
        if len(items) == items.maxlen:
            lost = items[0][0]
            self.systems_lost[lost] = self.systems_lost.get(lost, 0) + 1
        items.append((group, dict(time_s=t, kind=kind, target_role=target_role or role, title=title,
                                            severity=severity, detail=detail, fix_hint=hint)))

    def select_tracks(self):
        secondary, coordinates, hint = [], None, None
        tracks = {role: track for (group, role), track in self.tracks.items() if group == self.group}
        candidates = []
        for main, other, mode, label, compared in PAIRINGS:
            if main in tracks and other in tracks:
                ref, aux = tracks[main], tracks[other]
                times = {row[0] for row in aux.points()}
                ref_times = [row[0] for row in ref.points()]
                usable = (len(times) >= 2 and len(set(ref_times)) >= 2 and
                          max(min(times), min(ref_times)) < min(max(times), max(ref_times)))
                candidates.append((usable, ref, aux, mode, label, compared))
        if candidates:
            _, ref, aux, mode, label, compared = max(candidates, key=lambda entry: entry[0])
            self.primary = ref
            secondary, coordinates = aux.points(), aux.coordinates
        else:
            if "climb" not in tracks or not self.primary.count:
                return [], None, None
            positions = self.primary.points()
            origin = positions[0][1:]
            path = Timeline([(t, *project(origin, xyz)) for t, *xyz in positions])
            datum = None
            for t, actual, desired in sorted(tracks["climb"].points()):
                if path.times[0] <= t <= path.times[-1]:
                    east, north, up = path.at(t)
                    if datum is None:
                        datum = actual - up
                    self.climb_reference.append((t, east, north, actual - datum))
                    secondary.append((t, east, north, desired - datum))
            if not secondary:
                return [], None, None
            coordinates = "local_enu"
            mode, label, compared = "command_vs_estimate", "Actual Climb (CTUN.Alt)", "Desired Climb (CTUN.DAlt)"
        basis = ("Positions share the reference origin and are interpolated on the capture clock."
                 if compared != "Desired Climb (CTUN.DAlt)" else
                 "Both CTUN altitudes use the same vertical origin. XY is interpolated from the position track.")
        hint = dict(mode=mode, reference_short=label, secondary_short=compared, basis_note=basis,
                    delta_label="Setpoint error" if mode == "command_vs_estimate" else "Cross-Sensor Δ")
        return secondary, coordinates, hint

    def finish(self, paired):
        secondary, coordinates, hint = self.select_tracks() if paired else ([], None, None)
        self.summary["subsystem_events_omitted"] = (sum(self.systems_lost.values()) if self.group is None
                                                    else self.systems_lost.get(self.group, 0))
        subsystem_events = sorted((event for items in self.subsystems.values() for group, event in items
                                   if self.group is None or group == self.group), key=lambda e: e["time_s"])
        duration = self.summary["duration_s"]
        for row in self.channels.values():
            row["rate_hz"] = round(row["count"] / duration, 3) if duration else None
        self.summary["anomalies_total"] = self.total_issues
        buckets = [
            dict(t_start_s=k * self.width, t_end_s=(k + 1) * self.width, count=c, errors=e, absences=a)
            for k, (c, e, a) in sorted(self.buckets.items())
        ]
        unknown = self.format == "unknown_raw"
        lines = []
        if unknown or not self.primary.count:
            for start in range(0, min(128, len(self.data)), 16):
                part = self.data[start : start + 16]
                safe = "".join(chr(c) if 32 <= c < 127 and c not in b"<>&" else "." for c in part)
                lines.append(f"{start:04x}  {part.hex(' ')}  {safe}")
        handoff = dict(
            needed=unknown,
            suggested_slug="custom-uart-sensor",
            preview_lines=lines,
            init_command="python3 scripts/musubi_adapter_init.py --name custom-uart-sensor --domain air --out crates/adapter-custom-uart-sensor",
        )
        return dict(
            schema="musubi.bench.log-xray/1",
            filename=self.filename,
            byte_length=len(self.data),
            position_source=self.primary.source, coordinate_frame=self.primary.coordinates,
            positions=self.primary.points(), climb_reference=self.climb_reference,
            secondary_positions=secondary, secondary_frame=coordinates, comparison_hint=hint,
            subsystem_events=subsystem_events,
            sha256="sha256:" + hashlib.sha256(self.data).hexdigest(),
            detected_format=self.format,
            verdict="ADAPTER_NEEDED" if unknown else "ISSUES_FOUND" if self.total_issues else "CLEAN",
            summary=self.summary,
            channels=list(self.channels.values()),
            anomalies=self.anomalies,
            timeline_buckets=buckets,
            adapter_handoff=handoff,
            extracted_params=dict(self.extracted_params),
            extracted_param_count=len(self.extracted_params),
        )


def float32_value(value):
    """The shortest decimal that names the same 32-bit float, so 0.1 stays 0.1."""
    if not math.isfinite(value):
        return value
    packed = struct.pack("<f", value)
    for digits in range(6, 10):
        text = f"{value:.{digits}g}"
        if struct.pack("<f", float(text)) == packed:
            return float(text)
    return value


# MAV_PARAM_TYPE codes: struct letter of the integer carried in the 4-byte value field.
MAV_INT_TYPES = {1: "B", 2: "b", 3: "H", 4: "h", 5: "I", 6: "i", 7: "I", 8: "i"}


def param_value(payload):
    """Decode PARAM_VALUE (#22): float param_value, uint16 count, uint16 index, char[16] id, uint8 type.

    Byte-wise encoders (PX4) put integer bits in the float field; C-cast encoders (ArduPilot) send
    the integer as a float. Integer bits read as NaN, infinity or a tiny subnormal, so those are
    unpacked again as the declared integer type.
    """
    raw, kind = payload[:4], payload[24]
    (value,) = struct.unpack("<f", raw)
    key = text_field(payload[8:24])
    if kind in MAV_INT_TYPES:
        if not math.isfinite(value) or 0 < abs(value) < 1e-30:
            letter = MAV_INT_TYPES[kind]
            value = struct.unpack_from("<" + letter, raw)[0]
        else:
            value = round(value)
    elif kind in (9, 10):
        value = float32_value(value)
    else:
        return key, None
    return key, value


def mavlink_frame_end(data, at):
    """End offset of the MAVLink frame whose marker byte is at `at`, or None for an incomplete header."""
    if at >= len(data) or data[at] not in MAVLINK_MARKERS:
        return None
    if data[at] == 0xFD:
        if at + 10 > len(data):
            return None
        return at + 12 + data[at + 1] + (13 if data[at + 2] & 1 else 0)
    if at + 6 > len(data):
        return None
    return at + 8 + data[at + 1]


def tlog_chain(data):
    """A timestamped first frame that ends at EOF or right before the next timestamped frame."""
    end = mavlink_frame_end(data, 8)
    return end is not None and (end == len(data) or (end + 8 < len(data) and data[end + 8] in MAVLINK_MARKERS))


def raw_mavlink(data):
    """Un-timestamped MAVLink: a checksum-valid first frame followed by EOF or another frame marker."""
    end = mavlink_frame_end(data, 0)
    if end is None or end > len(data) or (end < len(data) and data[end] not in MAVLINK_MARKERS):
        return False
    v2 = data[0] == 0xFD
    base = 10 if v2 else 6
    msgid = int.from_bytes(data[7:10], "little") if v2 else data[5]
    spec = MESSAGES.get(msgid)
    if spec is None:
        # Without a CRC extra, require a second well-formed frame instead.
        second = mavlink_frame_end(data, end) if end < len(data) else None
        return second is not None and second <= len(data)
    crc_pos = base + data[1]
    return struct.unpack_from("<H", data, crc_pos)[0] == crc16(data[1:crc_pos], spec[2])


# Messages whose first field is the sender's time since boot in milliseconds.
BOOT_MS = frozenset({30, 32, 33, 85})


def read_tlog(r, stamped=True):
    """QGC .tlog records (8-byte big-endian host time + frame) or a raw MAVLink v1/v2 stream."""
    data = r.data
    r.format = "mavlink_tlog" if stamped else "mavlink_raw"
    r.summary["clock_basis"] = "host_received" if stamped else "unknown"
    lead = 8 if stamped else 0
    seqs, arrivals, dialects = {}, {}, set()
    pos, prev_us, t = 0, None, 0.0
    us = None
    intervals = deque(maxlen=32)
    clock_system = param_system = None
    while pos < len(data):
        r.current_system = None
        if pos + lead + 1 > len(data):
            break
        magic = data[pos + lead]
        v2 = magic == 0xFD
        if magic not in MAVLINK_MARKERS:
            if stamped:
                r.issue(pos + 8, t, "INVALID_FRAME", "Expected a MAVLink frame marker", "error")
                return
            # Serial captures can hold line noise between frames: resynchronize on the next marker.
            found = [i for i in (data.find(b"\xfd", pos), data.find(b"\xfe", pos)) if i >= 0]
            skip = (min(found) if found else len(data)) - pos
            r.issue(pos, t, "RESYNC", f"Skipped {skip} bytes without a MAVLink frame marker")
            pos += skip
            continue
        head = pos + lead + 1
        base = head + (9 if v2 else 5)
        if base > len(data):
            break
        size = data[head]
        flags = data[head + 1] if v2 else 0
        if flags & ~1:
            r.issue(head + 1, t, "UNSUPPORTED_FLAGS", "Unknown incompatibility flags", "error")
            return
        crc_pos = base + size
        end = crc_pos + 2 + (13 if flags & 1 else 0)
        if end > len(data):
            break
        if stamped:
            us = struct.unpack_from(">Q", data, pos)[0]
            t = r.time(us)
            if prev_us is not None and us < prev_us:
                r.issue(pos, t, "CLOCK_JUMP", "Host receipt timestamp moved backwards")
            if prev_us is not None and us > prev_us:
                interval = (us - prev_us) / 1e6
                if intervals and interval >= 2 and interval > 3 * max(intervals):
                    r.issue(pos, t, "SILENCE_WINDOW", f"All recorded traffic paused for {interval:.3f}s", start_s=t - interval)
                else:
                    intervals.append(interval)
            prev_us = us
        seqpos = head + (3 if v2 else 1)
        seq, system, component = data[seqpos : seqpos + 3]
        msgid = int.from_bytes(data[seqpos + 3 : base], "little")
        r.current_system = system
        sender = system, component
        spec = MESSAGES.get(msgid)
        ok = None
        if spec:
            dialect, label, extra, size_expected = spec
            name = f"{label} ({msgid})"
            if dialect not in dialects:
                dialects.add(dialect)
                r.summary["dialects_seen"] = sorted(dialects)
            expected = crc16(data[head:crc_pos], extra)
            actual = struct.unpack_from("<H", data, crc_pos)[0]
            ok = actual == expected
            role = {24: "gnss", 124: "gnss_secondary", 33: "flight_controller", 241: "imu", 1: "battery"}.get(
                msgid, "flight_controller")
            if not ok:
                r.issue(
                    crc_pos,
                    t,
                    "CRC_MISMATCH",
                    f"{name}, {dialect}: expected 0x{expected:04x}, got 0x{actual:04x}",
                    "error", target_role=role,
                )
            r.summary["crc_verified" if ok else "crc_corrupted"] += 1
            if not v2 and size != size_expected:
                r.issue(head, t, "SIZE_MISMATCH", f"{name} requires {size_expected} payload bytes", "error")
            valid_size = size > 0 if v2 else size == size_expected
            payload = data[base:crc_pos].ljust(size_expected, b"\0") if ok and valid_size else None
            if payload is not None and not stamped and msgid in BOOT_MS | {2}:
                boot_ms = struct.unpack_from("<I", payload, 8 if msgid == 2 else 0)[0]
                if clock_system is None:
                    clock_system = system
                if system == clock_system and (msgid != 2 or boot_ms):
                    t = r.time(boot_ms * 1000)
                    r.summary["clock_basis"] = "onboard_boot"
            if payload is not None and msgid == 22 and component == 1:
                # Autopilot parameters from the first system that reports any.
                param_system = system if param_system is None else param_system
                if system == param_system:
                    key, value = param_value(payload)
                    r.param(key, value)
            if payload is not None and msgid in (1, 24, 32, 33, 85, 124, 241, 253):
                if msgid == 1:
                    mv = struct.unpack_from("<H", payload, 14)[0]
                    remaining = struct.unpack_from("<b", payload, 30)[0]
                    if 0 < mv < 10200 or 0 <= remaining <= 12:
                        r.subsystem(t, "BATTERY_SAG", f"Pack reports {mv} mV and {remaining}% remaining.", system)
                elif msgid == 241:
                    vib = struct.unpack_from("<3f", payload, 8)
                    clips = struct.unpack_from("<3I", payload, 20)
                    if any(v > 30 for v in vib) or any(clips):
                        r.subsystem(t, "HIGH_VIBRATION", f"Vibration axes {vib}, clipping counts {clips}.", system)
                elif msgid == 253:
                    if payload[0] <= 4:
                        r.subsystem(t, "FC_STATUSTEXT", text_field(payload[1:51]), system,
                                    "warn" if payload[0] == 4 else "error")
                elif msgid in (32, 85):
                    # Relative and body-frame setpoints need transforms absent from this message.
                    if msgid == 32 or (payload[50] == 1 and not struct.unpack_from("<H", payload, 48)[0] & 7):
                        r.local_ned(t, *struct.unpack_from("<3f", payload, 4), (sender, msgid),
                                    "local" if msgid == 32 else "target", system)
                elif msgid == 24 and payload[28] < 3:
                    r.subsystem(t, "GNSS_FIX_LOSS", f"Raw GNSS fix type {payload[28]}.", system)
                elif msgid == 124 and payload[32] < 3:
                    r.subsystem(t, "GNSS_FIX_LOSS", f"Secondary GNSS fix type {payload[32]}.", system,
                                target_role="gnss_secondary")
                else:
                    lat, lon, alt = struct.unpack_from("<iii", payload, 4 if msgid == 33 else 8)
                    r.position(t, lat / 1e7, lon / 1e7, alt / 1000, (sender, msgid),
                               {33: "fused", 24: "gps", 124: "gps2"}[msgid], system)
            if ok and msgid == 2 and size >= 8 and any(data[base : base + 8]):
                r.summary["clock_basis"] = ("host_received + system_time_anchor" if stamped else
                                            "onboard_boot + system_time_anchor")
        else:
            name, dialect = f"MSGID {msgid} (unqualified)", "UNQUALIFIED"
            r.summary["unqualified_msgids"] += 1
            r.issue(seqpos + 3, t, "UNQUALIFIED_MSGID", f"CRC extra unknown for message {msgid}")
        r.record(name, t, dialect, ok)
        if sender in seqs and seq != (seqs[sender] + 1) % 256:
            r.issue(
                seqpos,
                t,
                "SEQUENCE_DISCONTINUITY",
                f"Sender {system}/{component}: sequence {seqs[sender]} → {seq}",
            )
        seqs[sender] = seq
        key = system, component, msgid
        # Absence windows need the host receipt clock, which raw streams do not carry.
        if stamped:
            if key in arrivals:
                prev, cadence = arrivals[key]
                gap = (us - prev) / 1e6
                if gap >= 2 and (cadence is None or gap > 3 * cadence):
                    r.issue(pos, t, "ABSENCE_WINDOW", f"{name} from {system}/{component} silent for {gap:.3f}s", start_s=t - gap, channel=(sender, msgid),
                            target_role={24: "gnss", 124: "gnss_secondary", 241: "imu", 1: "battery"}.get(msgid, "flight_controller"))
                elif gap > 0:
                    cadence = gap if cadence is None else 0.8 * cadence + 0.2 * gap
            else:
                cadence = None
            if key in arrivals or len(arrivals) < 16384:
                arrivals[key] = us, cadence
        pos = end
    if pos < len(data):
        r.issue(pos, t, "TRUNCATED_TAIL", "Incomplete timestamp, frame, checksum or signature", "error")


def text_field(raw):
    return raw.split(b"\0", 1)[0].decode("ascii", "replace")


def read_bin(r):
    r.format = "ardupilot_bin"
    data, pos, t = r.data, 0, 0.0
    gps_fields = {}
    formats = {128: (89, "FMT", None)}
    sizes = dict(zip("bBhHiIfdeEcCLnNZqQMa", (1, 1, 2, 2, 4, 4, 4, 8, 4, 4, 2, 2, 4, 4, 16, 64, 8, 8, 1, 64)))
    while pos < len(data):
        if pos + 3 > len(data):
            break
        if data[pos : pos + 2] != b"\xa3\x95" or data[pos + 2] not in formats:
            r.issue(pos, t, "UNKNOWN_RECORD", "Missing sync or FMT definition", "error")
            return
        msgid = data[pos + 2]
        wire_size, name, clock = formats[msgid]
        if pos + wire_size > len(data):
            break
        if msgid == 128:
            key, size, ident, form, labels = struct.unpack_from("<BB4s16s64s", data, pos + 3)
            if size < 3 or (key == 128 and size != 89):
                r.issue(pos + 4, t, "INVALID_FMT", "Invalid declared record size", "error")
                return
            offset, stamp = 3, None
            layout = {}
            for char, label in zip(text_field(form), text_field(labels).split(",")):
                if char not in sizes:
                    break
                if (char, label) in (("Q", "TimeUS"), ("I", "TimeMS")) and offset + sizes[char] <= size:
                    stamp = offset, sizes[char], 1 if char == "Q" else 1000
                if offset + sizes[char] <= size:
                    layout[label] = (char, offset)
                offset += sizes[char]
            formats[key] = size, text_field(ident), stamp
            gps_fields[key] = layout
        elif name == "PARM":
            # Older firmware logs PARM without a time column; read it either way.
            if clock:
                at, width, scale = clock
                t = r.time(int.from_bytes(data[pos + at : pos + at + width], "little") * scale)
                r.summary["clock_basis"] = "onboard_boot"
            read_bin_param(r, data, pos, gps_fields[msgid])
        elif clock:
            at, width, scale = clock
            us = int.from_bytes(data[pos + at : pos + at + width], "little") * scale
            t = r.time(us)
            r.summary["clock_basis"] = "onboard_boot"
            layout = gps_fields[msgid]
            if name in ("GPS", "GPS2", "POS"):
                read_bin_fix(r, t, msgid, name, data, pos, layout)
            elif name in ("CTUN", "BAT", "VIBE", "MSG"):
                read_bin_system(r, t, name, data, pos, layout)
        r.record(name, t)
        pos += wire_size
    if pos < len(data):
        r.issue(
            pos, t, "TRUNCATED_TAIL", f"Partial DataFlash record ({len(data) - pos} bytes remain)", "error"
        )


def read_bin_param(r, data, pos, layout):
    """PARM rows: char[16] Name and float Value (a trailing Default column is ignored)."""
    if layout.get("Name", (None,))[0] != "N" or layout.get("Value", (None,))[0] not in ("f", "d"):
        return
    at = pos + layout["Name"][1]
    char, offset = layout["Value"]
    (value,) = struct.unpack_from("<" + char, data, pos + offset)
    r.param(text_field(data[at : at + 16]), float32_value(value) if char == "f" else value)


def read_bin_fix(r, t, msgid, name, data, pos, layout):
    alt_type, alt_offset = layout.get("Alt", (None, 0))
    if any(layout.get(k, (None,))[0] != "L" for k in ("Lat", "Lng")) or alt_type not in ("f", "e"):
        return
    # ArduPilot 4.4+ logs both receivers in one GPS format with an instance column.
    column = next((k for k in ("I", "Instance") if layout.get(k, (None,))[0] == "B"), None)
    instance = data[pos + layout[column][1]] if column else None
    role = "fused" if name == "POS" else "gps2" if name == "GPS2" or instance == 1 else "gps"
    if "Status" in layout:
        if layout["Status"][0] != "B":
            return
        status = data[pos + layout["Status"][1]]
        if status < 3:
            r.subsystem(t, "GNSS_FIX_LOSS", f"{name} receiver fix status {status}.",
                        target_role="gnss_secondary" if role == "gps2" else "gnss")
            return
    lat, lon = [struct.unpack_from("<i", data, pos + layout[k][1])[0] / 1e7 for k in ("Lat", "Lng")]
    alt = (struct.unpack_from("<f", data, pos + alt_offset)[0] if alt_type == "f" else
           struct.unpack_from("<i", data, pos + alt_offset)[0] / 100)
    r.position(t, lat, lon, alt, (msgid, instance), role if instance in (0, 1, None) else None)


def read_bin_system(r, t, name, data, pos, layout):
    def number(key):
        char, at = layout.get(key, (None, 0))
        formats = {"f": "f", "d": "d", "B": "B", "b": "b", "H": "H", "I": "I",
                   "c": "h", "C": "H", "e": "i", "E": "I"}
        if char in formats:
            value = struct.unpack_from("<" + formats[char], data, pos + at)[0]
            if math.isfinite(value):
                return value / 100 if char in "cCeE" else value
        return None

    if name == "CTUN":
        alt, desired = number("Alt"), number("DAlt")
        if alt is not None and desired is not None:
            r.retain(t, (alt, desired), name, "local_enu", "climb")
    elif name == "BAT":
        key = "Volt" if number("Volt") is not None else "VoltR"
        volts = number(key)
        if volts is not None and volts > 0:
            initial = r.first_voltage.setdefault((number("Inst") or 0, key), volts)
            if volts < initial * .82:
                r.subsystem(t, "BATTERY_SAG", f"Pack fell from {initial:g} to {volts:g} V.")
    elif name == "VIBE":
        if any((number(k) or 0) > 30 for k in ("VibeX", "VibeY", "VibeZ")) or (number("Clip0") or 0) > 0:
            r.subsystem(t, "HIGH_VIBRATION", "Vibration or clipping exceeded the bench threshold.")
    elif layout.get("Message", (None,))[0] == "Z":
        at = pos + layout["Message"][1]
        message = text_field(data[at:at+64])
        if re.search("failsafe|ekf|compass|bad|prearm|crash|thrust", message, re.I):
            r.subsystem(t, "FC_STATUSTEXT", message)


ULOG_TYPES = dict(int8_t="b", uint8_t="B", char="c", bool="?", int16_t="h", uint16_t="H",
                  int32_t="i", uint32_t="I", float="f", int64_t="q", uint64_t="Q", double="d")
ULOG_FIELD = re.compile(r"(\w+)(?:\[(\d{1,6})\])? (\w+)")


def ulog_layout(form, nested=None):
    """Scalar field offsets. Arrays, padding and nested message types are skipped by their size."""
    offset = 0
    layout = {}
    for field in form.split(";"):
        field = field.strip()
        if not field:
            continue
        match = ULOG_FIELD.fullmatch(field)
        if not match:
            break
        count = int(match[2] or 1)
        if match[1] in ULOG_TYPES:
            fmt = "<" + ULOG_TYPES[match[1]]
            if match[1] == "float" and match[2] == "3" and match[3] == "position":
                for i, axis in enumerate("xyz"):
                    layout["position_" + axis] = (fmt, offset + 4*i)
            if not match[2]:
                layout[match[3]] = (fmt, offset)
            size = struct.calcsize(fmt)
        else:
            size = nested(match[1]) if nested else None
            if size is None:
                break
        offset += size * count
    return layout


def ulog_sizes(forms):
    """Byte size of a message type from its format, resolving nested types once."""
    sizes = {}

    def size(name, depth=0):
        if name in ULOG_TYPES:
            return struct.calcsize("<" + ULOG_TYPES[name])
        if name in sizes:
            return sizes[name]
        if name not in forms or depth > 8:
            return None
        total = 0
        for field in forms[name].split(";"):
            field = field.strip()
            if not field:
                continue
            match = ULOG_FIELD.fullmatch(field)
            inner = size(match[1], depth + 1) if match else None
            if inner is None:
                return None
            total += inner * int(match[2] or 1)
        sizes[name] = total
        return total

    return size


def ulog_position(r, topic, ident, t, layout, payload, instance=0):

    def value(key):
        fmt, at = layout[key]
        v = struct.unpack_from(fmt, payload, 2 + at)[0]
        if not isinstance(v, (int, float)):
            raise ValueError("expected numeric position field")
        return v

    if topic == "battery_status" and "warning" in layout:
        level = value("warning")
        if level >= 2:
            r.subsystem(t, "BATTERY_SAG", f"PX4 battery warning level {level}.")
        return
    if topic in ("vehicle_local_position_setpoint", "trajectory_setpoint"):
        keys = list("xyz") if topic == "vehicle_local_position_setpoint" else ["position_" + a for a in "xyz"]
        if all(k in layout for k in keys):
            r.local_ned(t, *(value(k) for k in keys), ident, "target")
        return
    if topic == "vehicle_local_position":
        if {"x", "y", "z"} <= layout.keys() and all(value(k) for k in ("xy_valid", "z_valid") if k in layout):
            r.local_ned(t, value("x"), value("y"), value("z"), ident, "local")
        return
    if topic not in ("vehicle_global_position", "vehicle_gps_position", "sensor_gps"):
        return
    # Multi-instance receivers: instance 0 is the primary GNSS and instance 1 the secondary.
    if topic == "vehicle_global_position":
        role = "fused" if instance == 0 else None
    else:
        role = {0: "gps", 1: "gps2"}.get(instance)
    if "fix_type" in layout and value("fix_type") < 3:
        r.subsystem(t, "GNSS_FIX_LOSS", f"{topic} fix type {value('fix_type')}.",
                    target_role="gnss_secondary" if role == "gps2" else None)
        return
    if {"latitude_deg", "longitude_deg", "altitude_msl_m"} <= layout.keys():
        r.position(t, value("latitude_deg"), value("longitude_deg"), value("altitude_msl_m"), ident, role)
    elif {"lat", "lon", "alt"} <= layout.keys():
        scale = 1e7 if layout["lat"][0] == "<i" else 1
        vertical = 1000 if layout["alt"][0] == "<i" else 1
        r.position(t, value("lat") / scale, value("lon") / scale, value("alt") / vertical, ident, role)


def ulog_param(r, payload, default):
    """P (parameter) or Q (default parameter: one extra default_types byte) as "<type> NAME" + value."""
    skip = 1 if default else 0
    n = payload[skip]
    if not n or len(payload) < skip + 1 + n + 4:
        raise ValueError("short parameter record")
    kind, _, key = payload[skip + 1 : skip + 1 + n].decode("ascii").partition(" ")
    raw = payload[skip + 1 + n : skip + 5 + n]
    if kind == "float":
        value = float32_value(struct.unpack("<f", raw)[0])
    elif kind == "int32_t":
        (value,) = struct.unpack("<i", raw)
    else:
        raise ValueError("unsupported parameter type")
    r.param(key, value, default=default)


def read_ulog(r):
    r.format = "px4_ulog"
    data = r.data
    if len(data) < 16:
        r.issue(0, 0, "TRUNCATED_TAIL", "Incomplete ULog header", "error")
        return
    start = struct.unpack_from("<Q", data, 8)[0]
    r.time(start)
    r.summary.update(clock_basis="onboard_boot", header_timestamp_us=start)
    forms, layouts, topics, stamps = {}, {}, {}, {}
    size_of = ulog_sizes(forms)
    pos, t, limit = 16, 0.0, len(data)
    while pos + 3 <= limit:
        size, tag = struct.unpack_from("<Hc", data, pos)
        end = pos + 3 + size
        if end > limit:
            break
        payload = data[pos + 3 : end]
        name = tag.decode("ascii", "replace")
        try:
            if tag == b"F":
                topic, form = payload.decode("ascii").split(":", 1)
                if len(forms) >= 65536 and topic not in forms:
                    raise ValueError
                forms[topic] = form
                # A new definition can change any nested size, so recompute layouts lazily.
                layouts.clear()
                size_of = ulog_sizes(forms)
            elif tag == b"A":
                instance, ident = struct.unpack_from("<BH", payload)
                topic = payload[3:].decode("ascii")
                topics[ident] = topic, instance
                stamps.pop(ident, None)
            elif tag == b"D":
                (ident,) = struct.unpack_from("<H", payload)
                topic, instance = topics[ident]
                name = f"{topic}[{instance}]" if instance else topic
                layout = layouts.get(topic)
                if layout is None:
                    layout = layouts[topic] = ulog_layout(forms[topic], size_of)
                fmt, offset = layout.get("timestamp", (None, None))
                if fmt == "<Q":
                    (us,) = struct.unpack_from("<Q", payload, 2 + offset)
                    t = r.time(us)
                    if ident in stamps and us < stamps[ident]:
                        r.issue(pos + 5 + offset, t, "CLOCK_JUMP", f"{name} timestamp moved backwards")
                    stamps[ident] = us
                    ulog_position(r, topic, ident, t, layout, payload, instance)
            elif tag == b"B":
                # Flag bits: compat[8], incompat[8], appended_offsets[3]. Bit 0 of incompat[0] is DATA_APPENDED.
                if len(payload) < 40:
                    raise ValueError
                incompat = payload[8:16]
                if incompat[0] & ~1 or any(incompat[1:]):
                    r.issue(pos, t, "UNSUPPORTED_FLAGS", "Unknown ULog incompatibility flags", "error")
                    r.record(name, t)
                    return
                appended = struct.unpack_from("<Q", payload, 16)[0]
                if incompat[0] & 1 and end <= appended < limit:
                    r.summary["appended_bytes"] = limit - appended
                    limit = appended
            elif tag == b"I":
                n = payload[0]
                if not n or len(payload) < n + 1:
                    raise ValueError
                name = "INFO " + text_field(payload[1 : 1 + n]).split()[-1]
            elif tag == b"M":
                n = payload[1]
                if not n or len(payload) < n + 2:
                    raise ValueError
                name = "INFO " + text_field(payload[2 : 2 + n]).split()[-1]
            elif tag in (b"P", b"Q"):
                ulog_param(r, payload, tag == b"Q")
            elif tag == b"L":
                (us,) = struct.unpack_from("<Q", payload, 1)
                t = r.time(us)
                level = payload[0]
                if level in b"01234":
                    r.issue(
                        pos,
                        t,
                        "LOG_MESSAGE",
                        payload[9:265].decode("utf-8", "replace"),
                        "warn" if level == ord("4") else "error",
                    )
            elif tag == b"O":
                (duration,) = struct.unpack("<H", payload)
                r.issue(pos, t, "DROPOUT", f"Logger reported {duration} ms of lost data", start_s=t - duration / 1000)
        except (KeyError, IndexError, ValueError, UnicodeDecodeError, struct.error):
            r.issue(pos, t, "INVALID_RECORD", f"Invalid {tag!r} message or missing topic definition", "error")
        r.record(name, t)
        pos = end
    if pos < limit:
        r.issue(pos, t, "TRUNCATED_TAIL", "Incomplete ULog message", "error")


def read_ocean(r):
    r.format = "netcdf3"
    for reader, label in ((read_argo_netcdf, "Argo"), (read_oceangliders_netcdf, "OceanGliders")):
        try:
            result = reader(r.data)
            break
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OverflowError,
            struct.error,
            RecursionError,
        ):
            continue
    else:
        r.issue(0, 0, "INVALID_PROFILE", "Unsupported or malformed NetCDF-3 ocean profile", "error")
        return
    profile = result["profile"]
    view = profile_view(profile)
    r.summary.update(
        profile_format=label,
        vertical_profile=view,
        summary_bytes=view["summary_bytes"],
        pressure_dbar=[level.get("pressure_dbar") for level in profile["levels"]],
        mark=result["mark"]["status"],
    )
    # Files without a node receipt get a local inspection receipt for this summary.
    receipt = profile["timestamps"].get("received_at")
    if receipt is None:
        receipt = time.time_ns() // 1_000_000
        result = envelope(profile, received_at=receipt)
    try:
        compact = compact_profile(result)
        r.summary.update(
            summary_bytes=len(compact), summary_hex=compact.hex(), summary_received_at_ms=receipt
        )
    except (ValueError, OverflowError, struct.error):
        view["summary_bytes"] = r.summary["summary_bytes"] = None
        r.issue(0, 0, "SUMMARY_RANGE", "Cast exceeds the compact profile representation")
    for i, level in enumerate(profile["levels"]):
        if level.get("depth_m") is not None:
            # A vertical section uses level order as its display axis when sample times are absent.
            r.position(i * .2, profile["location"]["lat_deg"], profile["location"]["lon_deg"],
                       -level["depth_m"], "depth section")
        for item in level["measurements"]:
            r.record(item["quantity"])
    if result["mark"]["status"] != "OK":
        r.issue(0, 0, "PROFILE_QC", result["mark"]["reason_code"])


def observation_row(row):
    if not isinstance(row, dict):
        return None
    envelope = row.get("envelope", row)
    if not isinstance(envelope, dict):
        return None
    obs = envelope.get("observation", envelope)
    if not isinstance(obs, dict):
        return None
    if not obs.keys() & {"platform_id", "source", "node_id", "vertical_profile", "lat_deg", "observed_at_us"}:
        return None
    return obs


def read_text(r):
    try:
        text = r.data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return
    stream = io.StringIO(text, newline="")
    lead = text.lstrip()[:1]
    if lead == "{":
        offset = 3 if r.data.startswith(b"\xef\xbb\xbf") else 0
        for line in stream:
            if line.strip():
                try:
                    obs = observation_row(json.loads(line, parse_constant=reject_constant))
                except (ValueError, RecursionError):
                    obs = None
                if obs is None:
                    if r.format == "unknown_raw":
                        return
                    r.issue(offset, 0, "INVALID_OBSERVATION", "Malformed JSON observation", "error")
                else:
                    r.format = "jsonl"
                    record_observation(r, obs, offset)
            offset += len(line.encode())
    elif "," in text.partition("\n")[0]:
        line_offset = 3 if r.data.startswith(b"\xef\xbb\xbf") else 0

        def lines():
            nonlocal line_offset
            for line in stream:
                line_offset += len(line.encode())
                yield line

        reader = csv.DictReader(lines(), strict=True)
        try:
            headers = reader.fieldnames or []
            if (
                not observation_row(dict.fromkeys(headers))
                or len(headers) < 2
                or len(set(headers)) != len(headers)
            ):
                return
            row_start = line_offset
            for row in reader:
                if None in row or None in row.values():
                    if r.format == "unknown_raw":
                        return
                    r.issue(row_start, 0, "INVALID_OBSERVATION", "CSV column count changed", "error")
                else:
                    r.format = "csv"
                    record_observation(r, row, row_start)
                row_start = line_offset
        except csv.Error:
            if r.format == "csv":
                r.issue(0, 0, "INVALID_OBSERVATION", f"Malformed CSV near line {reader.line_num}", "error")


def reject_constant(value):
    raise ValueError("nonfinite JSON number")


def record_observation(r, obs, byte_offset):
    name = obs.get("source") or obs.get("platform_id") or obs.get("node_id") or "Observation"
    source = (str(obs.get("platform_id") or obs.get("node_id") or ""), str(name))
    t = 0.0
    for field, scale in (("received_at_ms", 1000), ("observed_at_us", 1)):
        raw = obs.get(field)
        if raw is None:
            continue
        try:
            us = int(raw) * scale
            if abs(us) < 2**63:
                t = r.time(us)
                r.summary["clock_basis"] = field
                break
        except (TypeError, ValueError, OverflowError):
            pass
    if r.first_us is None:
        t = r.primary.count * .2
    elif r.primary.last and source == r.primary.source:
        previous = r.primary.last[0]
        if t < previous:
            r.issue(byte_offset, t, "CLOCK_JUMP", "Observation timestamp moved backwards")
        elif t - previous >= 2:
            r.issue(byte_offset, t, "ABSENCE_WINDOW", f"No position records for {t - previous:.3f}s",
                    start_s=previous, channel=source)
    r.position(t, obs.get("lat_deg"), obs.get("lon_deg"), obs.get("alt_m"), source)
    r.record(str(name)[:160], t)


def inspect_log(data, filename="capture.log", *, paired=True):
    if len(data) > MAX_LOG:
        raise ValueError("log exceeds 32 MiB")
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = "".join(c for c in name if c.isprintable())[:255] or "capture.log"
    r = Report(data, name)
    if data.startswith(ULOG_MAGIC):
        read_ulog(r)
    elif data.startswith((b"CDF\x01", b"CDF\x02")):
        read_ocean(r)
    elif data.startswith(b"\xa3\x95"):
        read_bin(r)
    elif data[8:9] in (b"\xfe", b"\xfd") and (tlog_chain(data) or not raw_mavlink(data)):
        read_tlog(r)
    elif raw_mavlink(data):
        read_tlog(r, stamped=False)
    else:
        read_text(r)
    return r.finish(paired)
