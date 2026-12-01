#!/usr/bin/env python3
"""Convert one saved cast to a VerticalProfile evidence envelope on stdout.

Civil pressure_dbar declares sea pressure. IMC external_pressure_pa declares
total pressure. Declare the depth reference with --vertical-datum. IMC scalar
messages are joined only on identical source and record_time_us. The timestamp
is a dispatcher clock, so it is not assigned to observed_at. received_at_ms is
caller-supplied (default 0 for deterministic replay). Numeric QC bounds below
are screening limits for these synthetic marine casts.
"""
import argparse
import csv
import hashlib
import json
import math
import struct
import sys

DATUM = ("wgs84_ellipsoid", "mean_sea_level", "sea_surface", "seafloor", "unknown")
QC = ("good", "probably_good", "probably_bad", "bad", "changed", "interpolated",
      "missing", "not_evaluated")
QUANTITY = ("in_situ_temperature_deg_c", "conservative_temperature_deg_c",
            "practical_salinity_psu", "absolute_salinity_g_per_kg", "total_pressure_dbar",
            "sea_pressure_dbar", "conductivity_s_m", "conductivity_ms_per_cm", "sound_speed_m_s")
# Input field, canonical quantity, conversion, inclusive screening range.
def fields(fmt):
    imc = fmt == "imc"
    return [
        ("temperature_k" if imc else "temp_c", QUANTITY[0],
         (lambda x: x - 273.15) if imc else float, -5, 50),
        ("salinity_psu", QUANTITY[2], float, 0, 50),
        ("external_pressure_pa" if imc else "pressure_dbar", QUANTITY[4 if imc else 5],
         (lambda x: x / 10000) if imc else float, 0, 12000),
        ("conductivity_s_m", QUANTITY[6], float, 0, 10),
        ("sound_speed_m_s", QUANTITY[8], float, 1300, 1800),
    ]


def content_digest(doc):
    """Canonical little-endian VerticalProfile envelope bytes used by musubi-core."""
    def string(value):
        raw = value.encode("utf-8")
        return struct.pack("<I", len(raw)) + raw

    def strings(values):
        return struct.pack("<I", len(values)) + b"".join(map(string, values))

    def optional(value, pack):
        return b"\x00" if value is None else b"\x01" + pack(value)

    def reading(value):
        return optional(value, lambda v: struct.pack("<d", v))

    p = doc["observation"]["vertical_profile"]
    loc = p["location"]
    ts = p["timestamps"]
    data = bytearray(b"\x04" + string(p["profile_id"]) + string(p["platform_id"]))
    for key in ("lat_deg", "lon_deg", "depth_m", "pressure_dbar"):
        data += reading(loc[key])
    data.extend((DATUM.index(loc["vertical_datum"]),
                 ("observed", "estimated", "forecast", "unknown").index(p["kind"])))
    data += optional(ts["observed_at"], lambda v: struct.pack("<q", v))
    data += struct.pack("<qfQ", ts["received_at"], ts["time_confidence"], len(p["levels"]))
    for level in p["levels"]:
        data += reading(level["depth_m"]) + reading(level["pressure_dbar"])
        data += struct.pack("<Q", len(level["measurements"]))
        for m in level["measurements"]:
            data.append(QUANTITY.index(m["quantity"]))
            data += reading(m["value"])
            prov = m["provenance"]
            data += b"\x00" if prov == "measured" else b"\x01" + string(prov["derived"]["formula_id"])
            data.append(QC.index(m["qc"]))
            data += optional(m["qc_reason"], string)
        data.append(QC.index(level["level_qc"]))
        data += strings(level["qc_reason_codes"])
    claim = doc["claim"]
    mark = claim["mark"]
    data += string(claim["claim_id"]) + struct.pack("<f", claim["confidence"])
    data.append(("OK", "DEGRADED", "INVALID").index(mark["status"]))
    data += string(mark["reason_code"]) + strings(mark["provenance"])
    if claim["confidence_basis"] is not None:
        raise ValueError("saved bridge supports absent confidence_basis only")
    data += b"\x00" + optional(doc["classification"], string)
    return hashlib.sha256(data).hexdigest()


def screened(row, field, convert, low, high):
    raw = row[field].strip()
    if not raw:
        return None, "missing", "missing:" + field
    try:
        value = convert(float(raw))
    except ValueError:
        return None, "bad", "invalid-number:" + field
    if not math.isfinite(value):
        return None, "bad", "nonfinite:" + field
    if not low <= value <= high:
        return value, "bad", "out-of-range:" + field
    return value, "good", None


def make_level(row, spec):
    depth, depth_flag, reason = screened(row, "depth_m", float, 0, 12000)
    flags = [depth_flag]
    reasons = [reason] if reason else []
    measurements = []
    pressure = None
    for field, quantity, convert, low, high in spec:
        if field not in row:
            continue
        value, flag, reason = screened(row, field, convert, low, high)
        measurements.append(dict(quantity=quantity, value=value, provenance="measured",
                                 qc=flag, qc_reason=reason))
        if quantity in ("total_pressure_dbar", "sea_pressure_dbar"):
            pressure = value
        flags.append(flag)
        if reason:
            reasons.append(reason)
    reported = row.get("qc_flag", "good").strip().lower() or "not_evaluated"
    if reported not in QC:
        raise ValueError(f"unknown civil qc_flag {reported!r}")
    if reported != "good":
        reasons.append("reported-qc:" + reported)
    flags.append(reported)
    priority = ("bad", "probably_bad", "missing", "not_evaluated", "interpolated",
                "changed", "probably_good", "good")
    return dict(depth_m=depth, pressure_dbar=pressure, measurements=measurements,
                level_qc=next(q for q in priority if q in flags), qc_reason_codes=reasons)


IMC_FIELDS = {"263": "temperature_k", "264": "external_pressure_pa", "265": "depth_m",
              "267": "sound_speed_m_s", "269": "conductivity_s_m", "270": "salinity_psu"}


def imc_samples(rows, columns):
    groups = {}
    source = None
    for row in rows:
        field = IMC_FIELDS.get(row["message_id"])
        if field is None:
            continue
        if field not in columns:
            raise ValueError(f"selected IMC scalar missing its column: {field}")
        if not row["source_id"] or source not in (None, row["source_id"]):
            raise ValueError("one IMC source per cast required")
        source = row["source_id"]
        # The exporter truncates record_time_us. Use the original seconds too
        # when present to distinguish different sub-microsecond instants.
        key = (int(row["record_time_us"]), row.get("source_timestamp_s"))
        sample = groups.setdefault(key, {})
        if field in sample:
            raise ValueError(f"ambiguous duplicate {field} at {key}")
        sample[field] = row[field]
    for sample in groups.values():
        yield {name: sample.get(name, "") for name in columns}


def convert(stream, fmt, *, profile_id, platform_id, vertical_datum="unknown", received_at_ms=0):
    if fmt not in ("imc", "civil") or vertical_datum not in DATUM:
        raise ValueError("unknown format or vertical datum")
    if not profile_id.strip() or not platform_id.strip() or not -(2**63) <= received_at_ms < 2**63:
        raise ValueError("invalid profile identity or receipt time")
    reader = csv.DictReader(stream, strict=True)
    header = reader.fieldnames or []
    spec = fields(fmt)
    required = {"depth_m", *(f[0] for f in spec)}
    if fmt == "civil":
        required.add("qc_flag")
    else:
        required.remove("conductivity_s_m")
    if not required.issubset(header) or len(set(header)) != len(header):
        raise ValueError("missing or duplicate CSV header")
    def checked_rows():
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"incorrect width on CSV line {reader.line_num}")
            yield row

    rows = checked_rows()
    if fmt == "imc" and "message_id" in header:
        if not {"source_id", "record_time_us"}.issubset(header):
            raise ValueError("IMC scalar messages require source and timestamp")
        rows = imc_samples(rows, ["depth_m", *(f[0] for f in spec if f[0] in header)])
    levels = [make_level(row, spec) for row in rows]
    reasons = {r for level in levels for r in level["qc_reason_codes"]}
    if vertical_datum == "unknown":
        reasons.add("vertical-datum-unknown")
    if not levels:
        reasons.add("levels-empty")
    invalid = not levels or any(level["level_qc"] == "bad" for level in levels)
    mark = dict(status="INVALID" if invalid else "DEGRADED" if reasons else "OK",
                reason_code="|".join(sorted(reasons)) or "normalized",
                provenance=["saved-csv:" + fmt])
    profile = dict(profile_id=profile_id, platform_id=platform_id, kind="observed",
                   location=dict(lat_deg=None, lon_deg=None, depth_m=None, pressure_dbar=None,
                                 vertical_datum=vertical_datum),
                   timestamps=dict(observed_at=None, received_at=received_at_ms, time_confidence=0.0),
                   levels=levels)
    doc = dict(observation={"vertical_profile": profile},
               claim=dict(claim_id=profile_id, confidence=0.0, confidence_basis=None, mark=mark),
               classification=None)
    doc["content_digest"] = content_digest(doc)
    return doc


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input")
    parser.add_argument("--format", choices=("imc", "civil"), required=True)
    parser.add_argument("--profile-id", required=True)
    parser.add_argument("--platform-id", required=True)
    parser.add_argument("--vertical-datum", choices=DATUM, default="unknown")
    parser.add_argument("--received-at-ms", type=int, default=0)
    args = parser.parse_args()
    try:
        with open(args.input, newline="", encoding="utf-8-sig") as stream:
            envelope = convert(stream, args.format, profile_id=args.profile_id, platform_id=args.platform_id,
                               vertical_datum=args.vertical_datum, received_at_ms=args.received_at_ms)
        print(json.dumps(envelope, allow_nan=False, indent=2))
    except (ValueError, OSError, csv.Error) as exc:
        sys.exit(str(exc))
