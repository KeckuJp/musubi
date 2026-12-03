"""Checksum-verified NMEA sentences from a single vessel/feed; synthetic coverage."""
from datetime import datetime, timezone
from functools import reduce
from itertools import islice
import operator
import os
import re
import socket
import sys
import time

from .common import Bridge, Refusal, number, position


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
        minimum = {"GGA": 12, "RMC": 9, "DPT": 2, "DBT": 6, "VTG": 8, "MDA": 20, "MWV": 5}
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
        else:
            raise Refusal("unsupported_sentence")
        if kind in ("MDA", "VTG") and all(value is None for key, value in d.items()
                                              if key not in ("kind", "talker")):
            raise Refusal("missing_measurements")
        return d
    except Refusal:
        raise
    except (IndexError, UnicodeError, ValueError, OverflowError):
        raise Refusal("invalid_field") from None


class Nmea0183Bridge(Bridge):
    def __init__(self, client, platform_id="vessel-1", max_position_age_s=30):
        super().__init__(client)
        self.platform_id = platform_id
        self.max_position_age_s = max_position_age_s
        self.latest = {}
        self._position = None

    def ingest_lines(self, iterable):
        for line in iterable:
            self.stats.frames_seen += 1
            try:
                d = parse_nmea_sentence(line)
                self._accept(d)
            except Refusal as exc:
                if str(exc) in ("void_fix", "no_fix"):
                    self._position = None
                self.stats.refuse(str(exc))
        return self.stats

    def _accept(self, d):
        kind = d["kind"]
        self.latest[kind] = d
        if kind in ("GGA", "RMC"):
            self._position = time.monotonic(), d
            self.submit(self.client.ingest, platform_id=self.platform_id, platform_domain="surface",
                        adapter="nmea0183", source=f"{self.platform_id}/{d['talker']}",
                        observed_at_us=d.get("observed_at_us"),
                        **{k: d[k] for k in ("lat_deg", "lon_deg", "alt_m")})
        elif kind in ("DBT", "DPT"):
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
