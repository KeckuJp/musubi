"""Draft a declarative profile from a saved sample of an undocumented sensor log.

Local and read-only (egress=0): the sample is parsed as data, never evaluated. Units are taken only from
explicit unit tokens in column names (``depth_m``, ``pressure_dbar``, ``vel_knots``) or, for latitude and
longitude, from the conventional name plus a range check over the sample. A column whose unit cannot be read
that way stays ``untyped_raw`` with ``requires_human_unit_confirmation``: names such as ``ch1`` or ``val_a``
never receive a guessed unit. The draft is evidence tier ``vendor_gated_kit_ready`` until a person confirms it.
"""
from datetime import datetime, timezone
import json
import math
import re

from .atlas import (CLOCK_UNITS, MAX_TEXT, _iso_seconds, check_profile, decode_with_profile, parse_rows,
                    profile_sha256)

MAX_ROWS = 200
SYNTH_DOMAINS = ("air", "ground", "surface", "subsurface", "space", "multi_domain", "unknown")
RECORDED_DOMAINS = ("air", "ground", "surface", "subsurface", "space", "unknown")
WIRE_FOR_FORMAT = {"delimited": "csv_delimited", "key_value": "csv_delimited", "jsonl": "jsonl_telemetry"}
ISO = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?")
CLOCK_NAMES = {
    "us": ("timestamp_us", "time_us", "time_usec", "timeus", "t_us", "timestamp_usec", "usec", "time_boot_us"),
    "ms": ("time_boot_ms", "timestamp_ms", "time_ms", "t_ms", "millis", "epoch_ms", "unix_ms"),
    "s": ("epoch_s", "time_s", "unix_time", "unix_s", "timestamp_s", "t_s", "epoch", "time_sec", "unixtime",
          "epoch_seconds"),
}
ISO_NAMES = ("utc", "time", "timestamp", "datetime", "date_time", "time_utc", "utc_time", "iso_time", "gps_time")
BARE_TIME = ("time", "timestamp", "t", "ts", "stamp")
# Explicit unit tokens. ``kind`` names the quantity family a single-letter token is allowed to stand for.
UNITS = {
    "m": ("m", "m", 1.0, 0.0, "length"), "cm": ("cm", "m", 0.01, 0.0, None), "mm": ("mm", "m", 0.001, 0.0, None),
    "km": ("km", "m", 1000.0, 0.0, None), "ft": ("ft", "m", 0.3048, 0.0, "length"),
    "deg": ("deg", "deg", 1.0, 0.0, None), "rad": ("rad", "rad", 1.0, 0.0, None),
    "dege7": ("degE7", "deg", 1e-7, 0.0, None), "e7": ("degE7", "deg", 1e-7, 0.0, "angle"),
    "mps": ("m/s", "m/s", 1.0, 0.0, None), "knots": ("knots", "m/s", 1852.0 / 3600.0, 0.0, None),
    "kts": ("knots", "m/s", 1852.0 / 3600.0, 0.0, None), "kn": ("knots", "m/s", 1852.0 / 3600.0, 0.0, "speed"),
    "kmh": ("km/h", "m/s", 1 / 3.6, 0.0, None), "kph": ("km/h", "m/s", 1 / 3.6, 0.0, None),
    "mph": ("mph", "m/s", 0.44704, 0.0, None), "cms": ("cm/s", "m/s", 0.01, 0.0, "speed"),
    "dbar": ("dbar", "Pa", 1e4, 0.0, None), "pa": ("Pa", "Pa", 1.0, 0.0, None), "hpa": ("hPa", "Pa", 100.0, 0.0, None),
    "kpa": ("kPa", "Pa", 1000.0, 0.0, None), "mbar": ("mbar", "Pa", 100.0, 0.0, None),
    "bar": ("bar", "Pa", 1e5, 0.0, "pressure"), "psi": ("psi", "Pa", 6894.757293168, 0.0, None),
    "c": ("degC", "degC", 1.0, 0.0, "temperature"), "degc": ("degC", "degC", 1.0, 0.0, None),
    "celsius": ("degC", "degC", 1.0, 0.0, None), "k": ("K", "K", 1.0, 0.0, "temperature"),
    "kelvin": ("K", "K", 1.0, 0.0, None), "degf": ("degF", "degC", 5.0 / 9.0, -160.0 / 9.0, None),
    "v": ("V", "V", 1.0, 0.0, "voltage"), "mv": ("mV", "V", 0.001, 0.0, None), "volts": ("V", "V", 1.0, 0.0, None),
    "a": ("A", "A", 1.0, 0.0, "current"), "ma": ("mA", "A", 0.001, 0.0, None), "amps": ("A", "A", 1.0, 0.0, None),
    "mah": ("mAh", "mAh", 1.0, 0.0, None), "ah": ("Ah", "Ah", 1.0, 0.0, None), "wh": ("Wh", "Wh", 1.0, 0.0, None),
    "w": ("W", "W", 1.0, 0.0, "power"), "kw": ("kW", "W", 1000.0, 0.0, None),
    "pct": ("percent", "percent", 1.0, 0.0, None), "percent": ("percent", "percent", 1.0, 0.0, None),
    "rpm": ("rpm", "rpm", 1.0, 0.0, None), "hz": ("Hz", "Hz", 1.0, 0.0, None), "khz": ("kHz", "Hz", 1000.0, 0.0, None),
    "s": ("s", "s", 1.0, 0.0, "time"), "sec": ("s", "s", 1.0, 0.0, "time"), "ms": ("ms", "s", 0.001, 0.0, "time"),
    "us": ("us", "s", 1e-6, 0.0, "time"), "psu": ("psu", "psu", 1.0, 0.0, None), "ppt": ("ppt", "ppt", 1.0, 0.0, None),
    "dbm": ("dBm", "dBm", 1.0, 0.0, None), "db": ("dB", "dB", 1.0, 0.0, None), "lux": ("lx", "lx", 1.0, 0.0, None),
    "gauss": ("gauss", "T", 1e-4, 0.0, None), "ut": ("uT", "T", 1e-6, 0.0, "magnetic"),
}
PAIRS = {("m", "s"): ("m/s", "m/s", 1.0, 0.0, None), ("deg", "s"): ("deg/s", "rad/s", math.pi / 180, 0.0, None),
         ("rad", "s"): ("rad/s", "rad/s", 1.0, 0.0, None), ("m", "s2"): ("m/s^2", "m/s^2", 1.0, 0.0, None),
         ("s", "m"): ("S/m", "S/m", 1.0, 0.0, "conductivity"), ("ms", "cm"): ("mS/cm", "S/m", 0.1, 0.0, "conductivity"),
         ("cm", "s"): ("cm/s", "m/s", 0.01, 0.0, None), ("mm", "s"): ("mm/s", "m/s", 0.001, 0.0, None)}
# Quantity keyword -> (canonical meaning word, quantity family) used for meanings and single-letter tokens.
QUANTITY = {
    "lat": ("latitude", "angle"), "latitude": ("latitude", "angle"), "lon": ("longitude", "angle"),
    "lng": ("longitude", "angle"), "longitude": ("longitude", "angle"), "heading": ("heading", "angle"),
    "hdg": ("heading", "angle"), "yaw": ("yaw", "angle"), "roll": ("roll", "angle"), "pitch": ("pitch", "angle"),
    "course": ("course", "angle"), "cog": ("course_over_ground", "angle"), "bearing": ("bearing", "angle"),
    "azimuth": ("azimuth", "angle"), "angle": ("angle", "angle"), "dir": ("direction", "angle"),
    "direction": ("direction", "angle"),
    "alt": ("altitude", "length"), "altitude": ("altitude", "length"), "depth": ("depth", "length"),
    "dep": ("depth", "length"), "range": ("range", "length"), "dist": ("distance", "length"),
    "distance": ("distance", "length"), "height": ("height", "length"), "elevation": ("elevation", "length"),
    "draft": ("draught", "length"), "level": ("level", "length"),
    "speed": ("speed", "speed"), "spd": ("speed", "speed"), "sog": ("ground_speed", "speed"),
    "vel": ("velocity", "speed"), "velocity": ("velocity", "speed"), "airspeed": ("airspeed", "speed"),
    "groundspeed": ("ground_speed", "speed"), "climb": ("climb_rate", "speed"), "wind": ("wind_speed", "speed"),
    "pressure": ("pressure", "pressure"), "press": ("pressure", "pressure"), "pres": ("pressure", "pressure"),
    "baro": ("barometric_pressure", "pressure"),
    "temp": ("temperature", "temperature"), "temperature": ("temperature", "temperature"),
    "voltage": ("voltage", "voltage"), "volt": ("voltage", "voltage"), "batt": ("battery", "voltage"),
    "battery": ("battery", "voltage"), "vbat": ("battery_voltage", "voltage"), "vcc": ("supply_voltage", "voltage"),
    "current": ("current", "current"), "curr": ("current", "current"), "amp": ("current", "current"),
    "consumed": ("charge_consumed", None), "capacity": ("capacity", None), "power": ("power", "power"),
    "energy": ("energy", None), "rpm": ("rotational_speed", None), "motor": ("motor", None),
    "humidity": ("relative_humidity", None), "rh": ("relative_humidity", None), "throttle": ("throttle", None),
    "salinity": ("salinity", None), "sal": ("salinity", None), "cond": ("conductivity", "conductivity"),
    "conductivity": ("conductivity", "conductivity"), "duration": ("duration", "time"), "age": ("age", "time"),
    "elapsed": ("elapsed_time", "time"), "uptime": ("uptime", "time"), "latency": ("latency", "time"),
    "interval": ("interval", "time"), "period": ("period", "time"), "rssi": ("signal_strength", None),
    "snr": ("signal_to_noise", None), "mag": ("magnetic_field", "magnetic"),
}
COMMAND_TOKENS = frozenset("""
execute dispatch arm disarm send connect ack land command cmd set_mode write tasking assign upload_mission fire launch
release engage jam actuate takeoff goto transmit_command broadcast_command inject_command override_control terminate
kill_switch deploy_payload setpoint
""".split())


def _tokens(name):
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name)
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _slug(text, default):
    slug = re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40]
    return slug if slug and slug[0].isalpha() else default


def _numeric(value):
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and re.fullmatch(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*", value):
        return float(value)
    return None


def _column_values(rows, name):
    return [r.get(name) for r in rows if r.get(name) not in (None, "")]


def _detect_clock(columns, rows):
    """(clock_field, clock_unit, basis note, bare candidates)."""
    lowered = {c: c.lower() for c in columns}
    for unit, names in CLOCK_NAMES.items():
        for column in columns:
            if lowered[column] in names:
                values = _column_values(rows, column)
                if values and all(_numeric(v) is not None for v in values):
                    return column, unit, f"column name {column!r} declares {unit}", []
    for column in columns:
        if lowered[column] in ISO_NAMES:
            values = _column_values(rows, column)
            if values and all(isinstance(v, str) and ISO.fullmatch(v.strip()) for v in values):
                return column, "iso8601", f"column {column!r} holds ISO-8601 text", []
    bare = [c for c in columns if lowered[c] in BARE_TIME]
    return None, "none", "no column declares a clock unit", bare


def _unit_for(tokens):
    """(unit tuple, remaining stem tokens, token text) or (None, tokens, None)."""
    if len(tokens) >= 3 and (tokens[-2], tokens[-1]) in PAIRS:
        return PAIRS[(tokens[-2], tokens[-1])], tokens[:-2], "_".join(tokens[-2:])
    if len(tokens) >= 2 and tokens[-1] in UNITS:
        return UNITS[tokens[-1]], tokens[:-1], tokens[-1]
    if len(tokens) == 1 and tokens[0] in ("rpm", "hz"):
        return UNITS[tokens[0]], tokens, tokens[0]
    if len(tokens) == 1:
        merged = re.fullmatch(r"([a-z]+?)(dege7|e7)", tokens[0])
        if merged and merged.group(1) in QUANTITY:
            return UNITS[merged.group(2)], [merged.group(1)], merged.group(2)
    return None, tokens, None


def _meaning(stem):
    words, family = [], None
    for token in stem:
        if token in QUANTITY:
            word, fam = QUANTITY[token]
            words.append(word)
            family = family or fam
        else:
            words.append(token)
    known = any(t in QUANTITY for t in stem)
    return ("_".join(words) if known else None), family, known


def _infer_field(name, values):
    """Field mapping (musubi.profile/1, synthesized) for one column."""
    numeric = [_numeric(v) for v in values]
    present = [v for v in values if v not in (None, "")]
    numbers = [n for n in numeric if n is not None]
    nonfinite_text = [v for v in present if isinstance(v, str) and v.strip().lower() in ("nan", "inf", "-inf",
                                                                                         "infinity", "-infinity")]
    base = {"source_field": name, "sentinel_values": [], "scale": 1.0, "offset": 0.0}
    if present and len(numbers) + len(nonfinite_text) < len(present) / 2:
        return dict(base, canonical_meaning=None, source_unit="text", canonical_unit="text", basis="reported",
                    kind="text", inferred_confidence="text_passthrough"), "text values; meaning not inferred"
    tokens = _tokens(name)
    unit, stem, token = _unit_for(tokens)
    if unit is not None:
        src, canon, scale, offset, needs = unit
        meaning, family, known = _meaning(stem)
        if canon == "percent" and stem and stem[0] in ("batt", "battery"):
            meaning, known = "battery_remaining", True
        if needs is None or family == needs:
            field = dict(base, canonical_meaning=meaning, source_unit=src, canonical_unit=canon, scale=float(scale),
                         offset=float(offset), basis="calculated" if (scale != 1.0 or offset != 0.0) else "reported",
                         inferred_confidence="explicit_unit_token" if known else "unit_token_only")
            if canon == "deg" and meaning in ("latitude", "longitude"):
                limit = 90.0 if meaning == "latitude" else 180.0
                field.update(min_valid=-limit, max_valid=limit)
            if canon == "percent":
                field.update(min_valid=0.0, max_valid=100.0)
            why = f"unit token {token!r}" + ("" if known else "; quantity word not recognised, meaning left blank")
            return field, why
    if len(tokens) == 1 and tokens[0] in ("lat", "latitude", "lon", "lng", "longitude"):
        meaning = "latitude" if tokens[0].startswith("lat") else "longitude"
        limit = 90.0 if meaning == "latitude" else 180.0
        if numbers and all(-limit <= n <= limit for n in numbers):
            return dict(base, canonical_meaning=meaning, source_unit="deg", canonical_unit="deg", basis="reported",
                        min_valid=-limit, max_valid=limit, inferred_confidence="conventional_name_range_checked"), \
                f"conventional name with every sample value inside +/-{limit:g}"
    return dict(base, canonical_meaning=None, source_unit=None, canonical_unit=None, basis=None,
                inferred_confidence="untyped_raw", requires_human_unit_confirmation=True), \
        "no explicit unit token; unit and meaning need a person"


def _command_shaped(names):
    hits = []
    for name in names:
        tokens = _tokens(name)
        joined = {"_".join(tokens[i:i + 2]) for i in range(len(tokens) - 1)}
        if set(tokens) & COMMAND_TOKENS or joined & COMMAND_TOKENS:
            hits.append(name)
    return hits


def _earlier(profile, raw):
    if profile["clock_unit"] == "iso8601":
        moment = datetime.fromtimestamp(_iso_seconds(str(raw)) - 1.0, timezone.utc)
        return moment.strftime("%Y-%m-%dT%H:%M:%S") + "Z"
    return str(float(raw) - 1.0)


def _dumps_ok(report):
    try:
        json.dumps(report, allow_nan=False)
    except ValueError:
        return False
    return True


def conformance_self_test(profile, rows):
    """Five deterministic checks of a synthesized profile against its own sample."""
    checks = []
    fields = [f["source_field"] for f in profile["fields"]]
    report = decode_with_profile(profile, rows)
    checks.append({"name": "positive_sample_decode",
                   "passed": report["record_count"] == len(rows) and _dumps_ok(report),
                   "detail": {"records": report["record_count"], "mark_status": report["mark_status"],
                              "mark_reasons": report["mark_reasons"][:20]}})
    blank = dict(rows[0], **{name: "" for name in fields})
    record = decode_with_profile(profile, [blank])["records"][0]
    ok = all(f["disposition"] == "blank" and f["value"] is None for f in record["fields"])
    checks.append({"name": "missing_blank_preservation", "passed": ok,
                   "detail": {"blank_fields": sum(f["disposition"] == "blank" for f in record["fields"]),
                              "zero_coerced": sum(f["value"] == 0 for f in record["fields"])}})
    numeric = [f["source_field"] for f in profile["fields"] if f.get("kind", "number") == "number"]
    if numeric:
        injected = dict(rows[0], **{numeric[0]: "NaN"})
        if len(numeric) > 1:
            injected[numeric[1]] = "Infinity"
        rep = decode_with_profile(profile, [injected])
        entries = {f["name"]: f for f in rep["records"][0]["fields"]}
        ok = (entries[numeric[0]]["disposition"] == "nonfinite-as-text" and entries[numeric[0]]["value"] == "NaN"
              and (len(numeric) == 1 or entries[numeric[1]]["value"] == "Infinity")
              and rep["records"][0]["mark_status"] != "OK" and _dumps_ok(rep))
        checks.append({"name": "nonfinite_nan_guard", "passed": ok,
                       "detail": {"injected": numeric[:2], "mark_status": rep["records"][0]["mark_status"]}})
    else:
        checks.append({"name": "nonfinite_nan_guard", "passed": True, "status": "not_applicable",
                       "detail": "no numeric field"})
    clock = profile["clock_field"]
    raw = rows[0].get(clock) if clock else None
    if clock and raw not in (None, ""):
        later, earlier = dict(rows[0]), dict(rows[0], **{clock: _earlier(profile, raw)})
        rep = decode_with_profile(profile, [later, earlier])
        ok = "clock_suspect" in rep["records"][1]["mark_reasons"]
        checks.append({"name": "clock_regression_guard", "passed": ok,
                       "detail": {"clock_field": clock, "mark_status": rep["mark_status"]}})
    else:
        checks.append({"name": "clock_regression_guard", "passed": True, "status": "not_applicable",
                       "detail": "no declared clock column"})
    hits = _command_shaped(fields + ([clock] if clock else []) + [profile["profile_id"]])
    checks.append({"name": "readonly_no_command_surface", "passed": not hits,
                   "detail": {"command_shaped_identifiers": hits,
                              "note": "the profile only maps saved values; it has no write or send path"}})
    for check in checks:
        check.setdefault("status", "passed" if check["passed"] else "failed")
    return {"passed": all(c["passed"] for c in checks), "checks": checks}


def _recorded_documents(profile, domain, notes):
    fields = profile["fields"]
    clock = profile["clock_field"]
    units = {}
    if clock:
        units[clock] = profile["clock_unit"]
    meanings = {}
    for f in fields:
        if f.get("requires_human_unit_confirmation") or f.get("kind") == "text":
            continue
        units[f["source_field"]] = f["source_unit"]
        if f["canonical_meaning"]:
            meanings[f["source_field"]] = {"meaning": f["canonical_meaning"], "unit": f["source_unit"],
                                           "basis": "reported"}
    recorded = {"profile_id": profile["profile_id"].replace(".", "_") + "_v1", "version": "1", "family": "unknown",
                "source_role": "recorded_export", "format": "telemetry_csv_us", "extensions": ["csv"],
                "default_clock_basis": "unknown", "channels": ["onboard"],
                "platform_domain": domain if domain in RECORDED_DOMAINS else "unknown",
                "fields": {"time": clock or "record_time_us"}, "units": units}
    if not clock:
        notes.append("No clock column: the recorded profile names a caller-declared record_time_us column, which "
                     "the reader requires and this sample does not carry.")
    elif profile["clock_unit"] != "us":
        notes.append(f"The recorded reader expects microseconds; convert {clock!r} from "
                     f"{profile['clock_unit']} before handing the CSV over.")
    if any(f.get("requires_human_unit_confirmation") for f in fields):
        notes.append("Untyped columns are left out of units and meanings, so check_recorded_meaning_coverage "
                     "will refuse a report that carries them until a person declares their units.")
    document = {"schema": "recorded-meanings/v1",
                "subject": {"kind": "reported-source", "frame": "unspecified",
                            "convention": "drafted from column-name unit tokens; a person confirms before use"},
                "fields": meanings}
    dump = lambda obj: json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False) + "\n"  # noqa: E731
    return dump(recorded), dump(document)


def synthesize_profile(sample_text, *, name="custom_sensor", domain="unknown"):
    """Declarative profile, recorded PROFILE/MEANINGS drafts and a five-check conformance report."""
    if not isinstance(sample_text, str) or not sample_text.strip():
        raise ValueError("expected a non-empty text sample")
    if len(sample_text.encode("utf-8")) > MAX_TEXT:
        raise ValueError("input exceeds 1 MiB")
    if domain not in SYNTH_DOMAINS:
        raise ValueError("unsupported domain")
    kind, delimiter, rows = parse_rows(sample_text, max_rows=MAX_ROWS)
    if kind == "nmea":
        raise ValueError("NMEA 0183 sentences are covered by catalog profiles; use the atlas query instead")
    if not rows:
        raise ValueError("the sample has a header but no records")
    columns = list(dict.fromkeys(k for row in rows for k in row))
    clock, clock_unit, clock_basis, bare = _detect_clock(columns, rows)
    fields, reasons = [], {}
    for column in columns:
        if column == clock:
            continue
        field, why = _infer_field(column, [r.get(column) for r in rows])
        fields.append(field)
        reasons[column] = why
    if not fields:
        raise ValueError("the sample carries no value columns besides its clock")
    slug = _slug(name, "custom_sensor")
    profile = {"schema": "musubi.profile/1", "profile_id": f"custom.{domain}.{slug}",
               "title": f"Synthesized draft: {name}"[:256],
               "specification": f"Drafted from a {kind.replace('_', '-')} sample of {len(rows)} records; "
                                "not an open specification",
               "domain": domain, "wire_family": WIRE_FOR_FORMAT[kind], "evidence_tier": "vendor_gated_kit_ready",
               "clock_field": clock, "clock_unit": clock_unit, "fields": fields,
               "golden_sample": {k: rows[0].get(k) for k in columns}, "input_format": kind,
               "notes": "Draft for human review; units come only from explicit column-name tokens."}
    assert clock_unit in CLOCK_UNITS
    check_profile(profile, synthesized=True)
    notes = []
    if bare:
        notes.append("Column(s) " + ", ".join(repr(b) for b in bare) + " look like time but declare no unit; "
                     "they stay untyped until a person states the unit.")
    recorded_profile, recorded_meanings = _recorded_documents(profile, domain, notes)
    review = [f["source_field"] for f in fields if f.get("requires_human_unit_confirmation")]
    return {"schema": "musubi.synthesized_profile/v1", "input_format": kind, "delimiter": delimiter,
            "rows_inspected": len(rows), "clock": {"field": clock, "unit": clock_unit, "basis": clock_basis},
            "declarative_profile": profile, "profile_sha256": profile_sha256(profile),
            "field_inference": [{"source_field": f["source_field"], "inferred_confidence": f["inferred_confidence"],
                                 "reason": reasons[f["source_field"]]} for f in fields],
            "requires_human_unit_confirmation": review,
            "recorded_profile_json": recorded_profile, "recorded_meanings_json": recorded_meanings,
            "conformance_self_test": conformance_self_test(profile, rows), "handoff_notes": notes,
            "evidence_tier": "vendor_gated_kit_ready", "egress": 0}
