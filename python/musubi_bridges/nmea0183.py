"""Checksum-verified NMEA sentences from a single vessel/feed; synthetic coverage."""
from datetime import datetime, timezone
from functools import reduce
from itertools import islice
import math
import operator
import os
import re
import socket
import sys
import time

from .common import Bridge, Refusal, number, position
from .sidecar import (
    NAMESPACE_BY_DOMAIN,
    canonical_json_bytes,
    is_command_identifier,
    make_artifact_ref,
    sha256_digest,
)

_WIND_TO_MPS = {
    "M": 1.0,
    "N": 1852.0 / 3600.0,
    "K": 1.0 / 3.6,
    "S": 0.44704,
}


def _coordinate(raw, hemisphere, latitude):
    degrees = 2 if latitude else 3
    if not re.fullmatch(rf"[0-9]{{{degrees + 2}}}(?:\.[0-9]+)?", raw):
        raise Refusal("invalid_coordinate")
    positive, negative = ("N", "S") if latitude else ("E", "W")
    minutes = number(raw[degrees:])
    if minutes >= 60 or hemisphere not in (positive, negative):
        raise Refusal("invalid_coordinate")
    value = int(raw[:degrees]) + minutes / 60
    return value if hemisphere == positive else -value


def _utc(raw):
    if not re.fullmatch(r"[0-9]{6}(?:\.[0-9]+)?", raw):
        raise Refusal("invalid_utc")
    return datetime.strptime(raw[:13], "%H%M%S.%f" if "." in raw else "%H%M%S").time()


def _choice(value, choices):
    if value not in choices:
        raise Refusal("invalid_field")
    return value


def _optional(raw):
    return number(raw) if raw else None


PLATFORM_DOMAINS = ("surface", "subsurface", "ground")
# XDR transducer type -> accepted unit -> (derived field, scale to the derived unit).
_XDR = {
    "P": {"B": ("pressure_dbar", 10.0), "P": ("pressure_dbar", 1e-4)},
    "C": {"C": ("temperature_c", 1.0)},
    "A": {"D": ("angle_deg", 1.0)},
    "D": {"M": ("depth_m", 1.0)},
}


def _non_negative(raw):
    value = _optional(raw)
    if value is not None and value < 0:
        raise Refusal("invalid_field")
    return value


def _transducers(fields):
    if not fields or len(fields) % 4 or len(fields) > 16:
        raise Refusal("invalid_field")
    rows = []
    for index in range(0, len(fields), 4):
        kind, raw, unit, name = fields[index:index + 4]
        if not re.fullmatch("[A-Z]", kind) or not re.fullmatch("[A-Z]?", unit):
            raise Refusal("invalid_field")
        row = dict(type=kind, value=_optional(raw), unit=unit, name=name)
        if kind in _XDR:
            # A known transducer type with an unexpected unit is refused, never guessed.
            field, scale = _XDR[kind][_choice(unit, tuple(_XDR[kind]))]
            row[field] = None if row["value"] is None else row["value"] * scale
        rows.append(row)
    return rows


def parse_nmea_sentence(line):
    try:
        if line is None or len(line) > 1024:
            raise Refusal("sentence_too_long")
        raw = line.encode("ascii") if isinstance(line, str) else line
        body, sep, checksum = raw.rstrip(b"\r\n").rpartition(b"*")
        if not sep or not body.startswith(b"$") or not re.fullmatch(b"[a-fA-F0-9]{2}", checksum):
            raise Refusal("invalid_sentence")
        if reduce(operator.xor, body[1:], 0) != int(checksum, 16):
            raise Refusal("bad_checksum")
        if not re.fullmatch(rb"[ -~]+", body[1:]) or b"*" in body or b"$" in body[1:]:
            raise Refusal("invalid_sentence")
        tag, *f = body[1:].decode("ascii").split(",")
        if not re.fullmatch("[A-Z]{5}", tag):
            raise Refusal("invalid_sentence")
        kind = tag[2:]
        minimum = {"GGA": 12, "RMC": 9, "DPT": 2, "DBT": 6, "VTG": 8, "MDA": 20, "MWV": 5,
                   "HDT": 2, "MTW": 2, "GST": 8, "XDR": 4}
        if kind in minimum and len(f) < minimum[kind]:
            raise Refusal("truncated_sentence")
        d = dict(kind=kind, talker=tag[:2])
        if kind in ("GGA", "RMC"):
            if kind == "GGA":
                quality = int(_choice(f[5], tuple("012345678")))
                if quality == 0:
                    raise Refusal("no_fix")
                if f[8]:
                    _choice(f[9], ("M",))
                d.update(fix_quality=quality, hdop=_optional(f[7]))
                if d["hdop"] is not None and d["hdop"] < 0:
                    raise Refusal("invalid_hdop")
                start, alt = 1, _optional(f[8])
            else:
                if _choice(f[1], ("A", "V")) == "V":
                    raise Refusal("void_fix")
                date = datetime.strptime(f[8], "%d%m%y").date()
                instant = datetime.combine(date, _utc(f[0]), timezone.utc)
                d.update(status=f[1], speed_knots=_optional(f[6]), course_deg=_optional(f[7]),
                         observed_at_us=int(instant.replace(microsecond=0).timestamp()) * 1000000 + instant.microsecond)
                start, alt = 2, None
            d["utc"] = (_utc(f[0]) if kind == "GGA" else instant.time()).isoformat()
            d.update(position(_coordinate(f[start], f[start+1], True),
                              _coordinate(f[start+2], f[start+3], False), alt))
        elif kind in ("DPT", "DBT"):
            if kind == "DPT":
                d.update(depth_m=number(f[0]), offset_m=_optional(f[1]))
                if d["offset_m"] is not None and d["offset_m"] < 0:
                    raise Refusal("keel_relative_depth")
                if d["depth_m"] < 0:
                    raise Refusal("invalid_depth")
                d["depth_m"] += d["offset_m"] or 0
            else:
                for idx, unit in ((0, "f"), (2, "M"), (4, "F")):
                    if f[idx] and number(f[idx]) < 0:
                        raise Refusal("invalid_depth")
                    _choice(f[idx+1], (unit,))
                d["depth_m"] = number(f[2])
            number(d["depth_m"])  # Check for overflow after applying a DPT offset.
        elif kind == "VTG":
            for idx, unit in ((1, "T"), (3, "M"), (5, "N"), (7, "K")):
                _choice(f[idx], (unit,))
            d.update(course_deg=_optional(f[0]), magnetic_deg=_optional(f[2]),
                     speed_knots=_optional(f[4]), speed_kph=_optional(f[6]))
        elif kind == "MWV":
            _choice(f[4], ("A",))
            d.update(angle_deg=number(f[0]), reference=_choice(f[1], ("R", "T")),
                     speed=number(f[2]), unit=_choice(f[3], ("N", "M", "K", "S")))
        elif kind == "MDA":
            for idx, name, unit in ((0, "pressure_inhg", "I"), (2, "pressure_bar", "B"),
                                    (4, "air_temp_c", "C"), (6, "water_temp_c", "C"),
                                    (10, "dew_point_c", "C"), (12, "wind_true_deg", "T"),
                                    (14, "wind_magnetic_deg", "M"), (16, "wind_knots", "N"),
                                    (18, "wind_mps", "M")):
                d[name] = _optional(f[idx])
                if d[name] is not None:
                    _choice(f[idx+1], (unit,))
            d.update(relative_humidity=_optional(f[8]), absolute_humidity=_optional(f[9]))
        elif kind == "HDT":
            _choice(f[1], ("T",))
            heading = number(f[0])
            if not 0 <= heading <= 360:
                raise Refusal("invalid_field")
            d["heading_true_deg"] = heading % 360
        elif kind == "MTW":
            _choice(f[1], ("C",))
            d["water_temp_c"] = number(f[0])
        elif kind == "GST":
            d["utc"] = _utc(f[0]).isoformat()
            d.update(rms_m=_non_negative(f[1]), error_major_m=_non_negative(f[2]),
                     error_minor_m=_non_negative(f[3]), error_orientation_deg=_optional(f[4]),
                     sigma_lat_m=_non_negative(f[5]), sigma_lon_m=_non_negative(f[6]),
                     sigma_alt_m=_non_negative(f[7]))
            d["sigma_horizontal_m"] = (None if d["sigma_lat_m"] is None or d["sigma_lon_m"] is None
                                       else math.hypot(d["sigma_lat_m"], d["sigma_lon_m"]))
        elif kind == "XDR":
            d["transducers"] = _transducers(f)
        else:
            raise Refusal("unsupported_sentence")
        if kind == "XDR" and all(row["value"] is None for row in d["transducers"]):
            raise Refusal("missing_measurements")
        if kind == "GST" and all(d[k] is None for k in ("rms_m", "sigma_lat_m", "sigma_lon_m",
                                                         "sigma_alt_m", "error_major_m")):
            raise Refusal("missing_measurements")
        if kind in ("MDA", "VTG") and all(value is None for key, value in d.items()
                                              if key not in ("kind", "talker")):
            raise Refusal("missing_measurements")
        return d
    except Refusal:
        raise
    except (IndexError, UnicodeError, ValueError, OverflowError):
        raise Refusal("invalid_field") from None


class Nmea0183Bridge(Bridge):
    """Single-feed NMEA ingest.

    ``platform_domain`` defaults to ``"surface"``. For ``"subsurface"`` and ``"ground"`` feeds a
    DPT/DBT sounding is measured from a transducer that is not at the sea surface, so it is kept
    in ``latest`` but no sea-surface-referenced profile is emitted.
    """

    def __init__(self, client, platform_id="vessel-1", max_position_age_s=30,
                 platform_domain="surface", *, sidecar_sink=None):
        super().__init__(client, sidecar_sink=sidecar_sink)
        if platform_domain not in PLATFORM_DOMAINS:
            raise ValueError(f"platform_domain must be one of {PLATFORM_DOMAINS}")
        self.platform_domain = platform_domain
        self.platform_id = platform_id
        self.max_position_age_s = max_position_age_s
        self.latest = {}
        self._position = None

    def ingest_lines(self, iterable):
        for line in iterable:
            self.stats.frames_seen += 1
            try:
                d = parse_nmea_sentence(line)
                self._accept(d, line)
            except Refusal as exc:
                if str(exc) in ("void_fix", "no_fix"):
                    self._position = None
                self.stats.refuse(str(exc))
        return self.stats

    def _accept(self, d, raw_line=None):
        kind = d["kind"]
        self.latest[kind] = d
        if kind in ("GGA", "RMC"):
            self._position = time.monotonic(), d
            self.submit(self.client.ingest, platform_id=self.platform_id,
                        platform_domain=self.platform_domain,
                        adapter="nmea0183", source=f"{self.platform_id}/{d['talker']}",
                        observed_at_us=d.get("observed_at_us"),
                        **{k: d[k] for k in ("lat_deg", "lon_deg", "alt_m")})
        elif kind in ("DBT", "DPT") and self.platform_domain == "surface":
            if not self._position or time.monotonic() - self._position[0] > self.max_position_age_s:
                raise Refusal("missing_position_for_depth")
            fix = self._position[1]
            stamp = time.time_ns()
            depth_notes = ["transducer_assumed_at_surface"] if d.get("offset_m") is None else []
            profile = dict(profile_id=f"{self.platform_id}/{stamp}/{self.stats.frames_seen}",
                           platform_id=self.platform_id, kind="observed",
                           location=dict(lat_deg=fix["lat_deg"], lon_deg=fix["lon_deg"],
                                         depth_m=d["depth_m"], vertical_datum="sea_surface"),
                           timestamps=dict(observed_at=None, received_at=stamp//1000000, time_confidence=0.0),
                           levels=[dict(depth_m=d["depth_m"], measurements=[], level_qc="good",
                                        qc_reason_codes=depth_notes)])
            self.submit(self.client.ingest_profile, profile=profile, source=f"{self.platform_id}/{kind}")
        self._emit_sidecar(d, raw_line)

    def _emit_sidecar(self, d, raw_line=None):
        kind = d["kind"]
        if kind in ("GGA", "RMC"):
            return
        if raw_line is None:
            raw_bytes = canonical_json_bytes(d)
            media_type = "application/json"
        elif isinstance(raw_line, str):
            raw_bytes = raw_line.encode("ascii", errors="replace")
            media_type = "text/plain"
        else:
            raw_bytes = bytes(raw_line)
            media_type = "text/plain"
        artifacts = [make_artifact_ref(sha256_digest(raw_bytes), media_type, "raw_input")]
        namespace = NAMESPACE_BY_DOMAIN[self.platform_domain]
        source_id = f"{self.platform_id}/{d['talker']}"
        if d.get("observed_at_us") is not None:
            event_time_ns = int(d["observed_at_us"]) * 1000
            clock_basis = "gps_locked"
        else:
            event_time_ns = 0
            clock_basis = "host_received"

        def emit(semantic_id, value, unit, sensor_location, *, missing=None):
            self.sidecar.emit_observation(
                namespace=namespace,
                semantic_id=semantic_id,
                value_kind="f64",
                value=value,
                missing=missing,
                unit=unit,
                event_time_ns=event_time_ns,
                clock_basis=clock_basis,
                source_id=source_id,
                sensor_location=sensor_location,
                raw_artifacts=artifacts,
            )

        if kind == "HDT":
            emit("heading_true_deg", d["heading_true_deg"], "deg", "nmea_hdt")
        elif kind == "MTW":
            emit("water_temp_deg_c", d["water_temp_c"], "degC", "nmea_mtw")
        elif kind == "GST":
            for key, sem_id, unit in (
                ("rms_m", "gnss_rms_m", "m"),
                ("error_major_m", "gnss_error_major_m", "m"),
                ("error_minor_m", "gnss_error_minor_m", "m"),
                ("error_orientation_deg", "gnss_error_orientation_deg", "deg"),
            ):
                val = d[key]
                emit(
                    sem_id, val, unit, "nmea_gst",
                    missing=None if val is not None else {"reason": "not_observed"},
                )
            for key, sem_id in (
                ("sigma_lat_m", "gnss_sigma_lat_m"),
                ("sigma_lon_m", "gnss_sigma_lon_m"),
                ("sigma_alt_m", "gnss_sigma_alt_m"),
            ):
                if d[key] is not None:
                    emit(sem_id, d[key], "m", "nmea_gst")
        elif kind == "XDR":
            for idx, row in enumerate(d["transducers"]):
                name_raw = row.get("name") or f"ch{idx}"
                slug = re.sub(r"[^a-z0-9]+", "_", name_raw.lower()).strip("_") or f"ch{idx}"
                location = f"nmea_xdr_{slug}"
                rtype = row["type"]
                if row["value"] is None:
                    known_empty = {
                        "P": ("fluid_pressure_pa", "Pa"),
                        "C": ("air_temp_deg_c" if "air" in slug else "water_temp_deg_c", "degC"),
                        "A": ("transducer_angle_deg", "deg"),
                        "D": ("depth_positive_down_m", "m"),
                    }.get(rtype)
                    if known_empty is not None:
                        emit(known_empty[0], None, known_empty[1], location,
                             missing={"reason": "not_observed"})
                    continue
                if rtype == "P":
                    emit("fluid_pressure_pa", row["pressure_dbar"] * 10000.0, "Pa", location)
                elif rtype == "C":
                    sem_id = "air_temp_deg_c" if "air" in slug else "water_temp_deg_c"
                    emit(sem_id, row["temperature_c"], "degC", location)
                elif rtype == "A":
                    emit("transducer_angle_deg", row["angle_deg"], "deg", location)
                elif rtype == "D":
                    emit("depth_positive_down_m", row["depth_m"], "m", location)
                elif rtype == "U" and row["unit"] == "V":
                    emit("battery_voltage_v", row["value"], "V", location)
                elif rtype == "I" and row["unit"] == "A":
                    emit("battery_current_a", row["value"], "A", location)
                elif rtype == "H" and row["unit"] == "P":
                    emit("relative_humidity_pct", row["value"], "%", location)
                else:
                    vendor_id = f"xdr_{slug}"
                    if not is_command_identifier(vendor_id):
                        emit(vendor_id, row["value"], row["unit"] or None, location)
        elif kind == "VTG":
            if d["course_deg"] is not None:
                emit("course_over_ground_deg", d["course_deg"], "deg", "nmea_vtg")
            if d["speed_kph"] is not None:
                emit("ground_speed_mps", d["speed_kph"] / 3.6, "m/s", "nmea_vtg")
            elif d["speed_knots"] is not None:
                emit("ground_speed_mps", d["speed_knots"] * _WIND_TO_MPS["N"], "m/s", "nmea_vtg")
        elif kind == "MWV":
            wind_mps = d["speed"] * _WIND_TO_MPS[d["unit"]]
            emit("wind_angle_deg", d["angle_deg"], "deg", "nmea_mwv")
            if namespace == "surface.usv" and d["reference"] == "R":
                emit("wind_apparent_mps", wind_mps, "m/s", "nmea_mwv")
            else:
                emit("wind_speed_mps", wind_mps, "m/s", "nmea_mwv")
        elif kind == "MDA":
            if d["pressure_bar"] is not None:
                emit("fluid_pressure_pa", d["pressure_bar"] * 100000.0, "Pa", "nmea_mda")
            elif d["pressure_inhg"] is not None:
                emit("fluid_pressure_pa", d["pressure_inhg"] * 3386.389, "Pa", "nmea_mda")
            if d["air_temp_c"] is not None:
                emit("air_temp_deg_c", d["air_temp_c"], "degC", "nmea_mda")
            if d["water_temp_c"] is not None:
                emit("water_temp_deg_c", d["water_temp_c"], "degC", "nmea_mda")
            if d["relative_humidity"] is not None:
                emit("relative_humidity_pct", d["relative_humidity"], "%", "nmea_mda")
            if d["wind_true_deg"] is not None:
                emit("wind_angle_deg", d["wind_true_deg"], "deg", "nmea_mda")
            if d["wind_mps"] is not None:
                emit("wind_speed_mps", d["wind_mps"], "m/s", "nmea_mda")
            elif d["wind_knots"] is not None:
                emit("wind_speed_mps", d["wind_knots"] * _WIND_TO_MPS["N"], "m/s", "nmea_mda")
        elif kind in ("DPT", "DBT"):
            emit("depth_positive_down_m", d["depth_m"], "m", f"nmea_{kind.lower()}")

    @staticmethod
    def _lines(read):
        # Keep draining an oversized line, but produce exactly one refusal at its boundary.
        tail = bytearray()
        oversized = False
        while True:
            chunk = read(4096)
            if not chunk:
                if oversized or tail:
                    yield None if oversized else bytes(tail)
                return
            parts = chunk.split(b"\n")
            for index, part in enumerate(parts):
                if len(tail) + len(part) > 1024:
                    oversized = True
                if not oversized:
                    tail.extend(part)
                if index < len(parts) - 1:
                    yield None if oversized else bytes(tail)
                    tail.clear()
                    oversized = False

    def run_file(self, path):
        self._position = None
        if path == "-":
            return self.ingest_lines(self._lines(sys.stdin.buffer.read1))
        with open(path, "rb") as stream:
            return self.ingest_lines(self._lines(stream.read1))

    def run_tcp(self, host, port, max_lines=None):
        self._position = None
        with socket.create_connection((host, port)) as sock:
            return self.ingest_lines(islice(self._lines(sock.recv), max_lines))

    def run_serial(self, device_path, baudrate=4800, max_lines=None):
        import termios
        speed = getattr(termios, f"B{baudrate}", None)
        if speed is None or baudrate <= 0:
            raise ValueError("unsupported baudrate")
        self._position = None
        fd = os.open(device_path, os.O_RDONLY | os.O_NOCTTY)
        with os.fdopen(fd, "rb") as stream:
            saved = termios.tcgetattr(fd)
            attrs = termios.tcgetattr(fd)
            attrs[:6] = [0, 0, termios.CS8 | termios.CREAD | termios.CLOCAL, 0, speed, speed]
            attrs[6][termios.VMIN] = 1
            attrs[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            try:
                return self.ingest_lines(islice(self._lines(stream.read1), max_lines))
            finally:
                termios.tcsetattr(fd, termios.TCSANOW, saved)
