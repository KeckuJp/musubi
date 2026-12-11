"""Declarative open-specification profiles and the local compatibility atlas.

Read-only and local: nothing here opens a socket, runs a subprocess, imports or executes checkout code,
or writes a file (egress=0). A profile only declares how already-saved field values map to canonical
meanings and units; decoding never guesses a missing value, never turns a blank into ``0.0`` and never
emits a non-finite JSON number.
"""
import csv
from functools import lru_cache
import hashlib
import io
import json
import math
from pathlib import Path
import re

PACK_DIR = Path(__file__).with_name("profile_catalog")
PACKS = ("uav_flight_stacks", "ugv_ground_robotics", "usv_surface_maritime", "uuv_subsurface_ocean",
         "positioning_env_infra", "space_orbital_systems")
PACK_SCHEMA = "musubi.profile_pack/1"
PROFILE_SCHEMA = "musubi.profile/1"
BATCH_SCHEMA = "musubi.declarative_observation_batch/v1"
DOMAINS = ("air", "ground", "surface", "subsurface", "space", "multi_domain")
WIRE_FAMILIES = ("mavlink", "px4_ulog", "ardupilot_bin", "ros2_msg", "nmea0183", "nmea2000_can", "dronecan_dbc",
                 "vda5050_json", "netcdf_cf", "csv_delimited", "jsonl_telemetry", "gnss_rinex_rtcm")
EVIDENCE_TIERS = ("verified_converter", "declarative_conformance", "vendor_gated_kit_ready")
CLOCK_UNITS = ("us", "ms", "s", "iso8601", "none")
CLOCK_SCALE = {"us": 1e-6, "ms": 1e-3, "s": 1.0}
BASES = ("reported", "declared", "calculated")
KINDS = ("number", "text")
STATUS_RANK = {"OK": 0, "DEGRADED": 1, "SUSPECT": 2}
MAX_TEXT = 1024 * 1024
MAX_RECORDS = 20000
MATCH_THRESHOLD = 0.6
PROFILE_ID = re.compile(r"[a-z0-9][a-z0-9_]*(?:\.[a-z0-9][a-z0-9_]*){1,5}")
PROFILE_KEYS = frozenset(("profile_id", "title", "specification", "domain", "wire_family", "evidence_tier",
                          "clock_field", "clock_unit", "fields", "golden_sample"))
PROFILE_OPTIONAL = frozenset(("schema", "notes", "sentence", "sentence_fields", "clock_note", "input_format"))
FIELD_KEYS = frozenset(("source_field", "canonical_meaning", "source_unit", "canonical_unit", "scale", "offset",
                        "basis", "sentinel_values"))
FIELD_OPTIONAL = frozenset(("kind", "min_valid", "max_valid", "inferred_confidence",
                            "requires_human_unit_confirmation"))
# Kit entries for formats with no open specification. They carry no decoder of their own: the owner exports
# the saved log to CSV, TSV, JSONL or KEY=value text and the synthesizer drafts a profile a person confirms.
VENDOR_GATED = (
    ("vendor_gated.custom.csv_export", "Custom CSV or TSV sensor export", "csv_delimited",
     "Header-row CSV or TSV from an undocumented logger; draft a profile with musubi_synthesize_profile."),
    ("vendor_gated.custom.jsonl_export", "Custom JSON-lines telemetry export", "jsonl_telemetry",
     "Newline-delimited JSON objects from a custom bridge; draft a profile with musubi_synthesize_profile."),
    ("vendor_gated.custom.key_value_log", "Custom KEY=value telemetry log", "csv_delimited",
     "Text lines of KEY=value pairs; draft a profile with musubi_synthesize_profile."),
    ("vendor_gated.binary.undocumented_telemetry", "Undocumented binary telemetry", "jsonl_telemetry",
     "No public specification: decode with the owner's own tooling first, then synthesize from the export."),
    ("vendor_gated.binary.encrypted_flight_log", "Encrypted or signed flight log", "jsonl_telemetry",
     "Readable only with the owner's key and tooling; Musubi never holds keys. Synthesize from the export."),
)
CONVERTER_PREFIXES = (
    "convert_", "bind_", "read_", "validate_", "assemble_", "decode_", "decrypt_", "export_", "normalize_",
    "extract_", "remap_", "capture_", "stream_", "ocean_", "compose_", "reconcile_", "recorded_", "record_",
    "ros2_", "saved_", "select_", "check_saved_", "check_declared_", "check_recorded_", "check_identifier_",
    "compare_producer_", "verify_blackbox_", "verify_mavlog_", "verify_mseed_", "verify_pose_",
    "verify_trajectory_",
)
CONVERTER_EXCLUDES = frozenset({"export_studio_demo.py"})
DOMAIN_HINTS = (
    ("space", ("ccsds", "cubesat", "orbital", "tle", "omm", "adcs", "star_tracker", "reaction_wheel", "sband")),
    ("subsurface", ("ardusub", "argo", "ctd", "dvl", "glider", "imc", "ocean", "sub", "seabird", "sonar",
                    "usbl", "rov", "auv", "underwater", "cast")),
    ("surface", ("nmea", "ais", "n2k", "signalk", "usv", "boat", "marine", "vessel", "buoy")),
    ("ground", ("ros", "ros2", "rosbag", "agopen", "isobus", "isoxml", "vda", "rover", "ugv", "farmng", "autoware",
                "agio", "tractor", "wheel", "bag")),
    ("air", ("ardupilot", "px4", "ulog", "ulg", "mavlink", "tlog", "dataflash", "betaflight", "blackbox",
             "inav", "copter", "plane", "uav", "drone", "crsf", "edgetx", "osd")),
)


def _restricted():
    try:
        from musubi_bench.catalog_loader import PRIVATE
    except ImportError:  # Fail closed: without the guard, nothing from a checkout is indexed.
        return None
    return PRIVATE


def require(condition, message):
    if not condition:
        raise ValueError(message)


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def check_field(field, *, synthesized=False):
    require(isinstance(field, dict), "field must be an object")
    require(FIELD_KEYS <= field.keys() and not field.keys() - FIELD_KEYS - FIELD_OPTIONAL,
            "field keys do not match musubi.profile/1")
    require(isinstance(field["source_field"], str) and 0 < len(field["source_field"]) <= 128, "bad source_field")
    kind = field.get("kind", "number")
    require(kind in KINDS, "bad field kind")
    require(_finite(field["scale"]) and _finite(field["offset"]) and field["scale"] != 0, "bad scale or offset")
    require(type(field["scale"]) is float and type(field["offset"]) is float, "scale and offset must be floats")
    require(isinstance(field["sentinel_values"], list) and len(field["sentinel_values"]) <= 16, "bad sentinels")
    for sentinel in field["sentinel_values"]:
        require(_finite(sentinel) or (isinstance(sentinel, str) and 0 < len(sentinel) <= 32), "bad sentinel value")
    for bound in ("min_valid", "max_valid"):
        require(field.get(bound) is None or _finite(field[bound]), f"bad {bound}")
    if field.get("min_valid") is not None and field.get("max_valid") is not None:
        require(field["min_valid"] <= field["max_valid"], "min_valid exceeds max_valid")
    untyped = field.get("requires_human_unit_confirmation") is True
    if untyped:
        require(synthesized and field["basis"] is None and field["canonical_unit"] is None, "bad untyped field")
    else:
        require(field["basis"] in BASES, "bad basis")
        for key in ("source_unit", "canonical_unit"):
            require(isinstance(field[key], str) and 0 < len(field[key]) <= 64, f"bad {key}")
    meaning = field["canonical_meaning"]
    require((meaning is None and synthesized) or (isinstance(meaning, str) and 0 < len(meaning) <= 64),
            "bad canonical_meaning")
    return field


def check_profile(profile, *, synthesized=False):
    """Raise ValueError unless ``profile`` is a well-formed musubi.profile/1 object."""
    require(isinstance(profile, dict), "profile must be an object")
    require(PROFILE_KEYS <= profile.keys() and not profile.keys() - PROFILE_KEYS - PROFILE_OPTIONAL,
            "profile keys do not match musubi.profile/1")
    require(isinstance(profile["profile_id"], str) and PROFILE_ID.fullmatch(profile["profile_id"]),
            "profile_id must be a dot-separated <family>.<message> slug")
    for key in ("title", "specification"):
        require(isinstance(profile[key], str) and 0 < len(profile[key]) <= 256, f"bad {key}")
    require(profile["domain"] in DOMAINS or (synthesized and profile["domain"] == "unknown"), "bad domain")
    require(profile["wire_family"] in WIRE_FAMILIES, "bad wire_family")
    require(profile["evidence_tier"] in EVIDENCE_TIERS[1:], "bad evidence_tier")
    require(profile["clock_unit"] in CLOCK_UNITS, "bad clock_unit")
    clock = profile["clock_field"]
    require((clock is None) == (profile["clock_unit"] == "none"), "clock_field and clock_unit disagree")
    fields = profile["fields"]
    require(isinstance(fields, list) and (1 if synthesized else 3) <= len(fields) <= 256,
            "a profile declares at least three fields")
    names = [check_field(f, synthesized=synthesized)["source_field"] for f in fields]
    require(len(set(names)) == len(names) and clock not in names, "duplicate source_field")
    sample = profile["golden_sample"]
    require(isinstance(sample, dict) and set(names) <= sample.keys(), "golden_sample must exercise every field")
    if clock is not None:
        require(clock in sample, "golden_sample must carry the clock field")
    if "sentence_fields" in profile:
        require(profile["wire_family"] == "nmea0183" and isinstance(profile.get("sentence"), str),
                "sentence_fields need an NMEA 0183 sentence")
        positions = profile["sentence_fields"]
        require(isinstance(positions, list) and set(names) <= set(positions), "sentence_fields miss a field")
    return profile


def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def profile_sha256(profile):
    return hashlib.sha256(canonical_json(profile).encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def _catalog():
    profiles, packs = {}, {}
    for pack in PACKS:
        try:
            data = json.loads((PACK_DIR / f"{pack}.json").read_text(encoding="utf-8"))
        except OSError as error:
            raise ValueError(f"profile pack {pack}.json is not installed next to atlas.py") from error
        require(isinstance(data, dict) and data.get("schema") == PACK_SCHEMA and data.get("pack") == pack,
                f"{pack}: not a {PACK_SCHEMA} document")
        require(isinstance(data.get("profiles"), list), f"{pack}: profiles must be a list")
        packs[pack] = []
        for profile in data["profiles"]:
            check_profile(profile)
            require(profile["evidence_tier"] == "declarative_conformance", "catalog tier must be declarative")
            require(profile["profile_id"] not in profiles, "duplicate profile_id " + profile["profile_id"])
            profiles[profile["profile_id"]] = profile
            packs[pack].append(profile["profile_id"])
    signatures = {(p["title"], tuple(f["source_field"] for f in p["fields"])) for p in profiles.values()}
    require(len(signatures) == len(profiles), "two profiles share a title and field list")
    digests = {pid: profile_sha256(p) for pid, p in profiles.items()}
    return profiles, {k: tuple(v) for k, v in packs.items()}, digests


def load_declarative_profiles():
    """All schema-validated catalog profiles keyed by profile_id (validated once, then cached)."""
    return _catalog()[0]


def pack_index():
    return _catalog()[1]


def get_profile(profile_id):
    profiles = load_declarative_profiles()
    if profile_id not in profiles:
        raise ValueError("unknown profile_id")
    return profiles[profile_id]


# ---------------------------------------------------------------- text parsing

def _strip_bom(text):
    require(isinstance(text, str), "expected text")
    require(len(text.encode("utf-8")) <= MAX_TEXT, "input exceeds 1 MiB")
    return text[1:] if text.startswith("﻿") else text


def _lines(text):
    return [line for line in text.splitlines() if line.strip()]


def sniff_format(text):
    """One of jsonl, nmea, key_value, delimited for a non-empty text sample."""
    lines = _lines(text)
    require(lines, "empty input")
    head = lines[0].lstrip()
    if head.startswith("{"):
        return "jsonl"
    if head.startswith(("$", "!")):
        return "nmea"
    if re.match(r"[A-Za-z_][\w.\[\]/-]*\s*=", head) and "," not in head.split("=", 1)[0]:
        return "key_value"
    return "delimited"


def _delimiter(header):
    counts = {d: header.count(d) for d in (",", "\t", ";", "|")}
    best = max(counts, key=lambda d: (counts[d], d == ","))
    return best if counts[best] else None


def parse_rows(text, *, max_rows=MAX_RECORDS):
    """(format, delimiter, rows) for CSV/TSV/semicolon/pipe/whitespace, JSONL, KEY=value or NMEA text."""
    text = _strip_bom(text)
    kind = sniff_format(text)
    rows = []
    if kind == "jsonl":
        for line in _lines(text):
            try:
                obj = json.loads(line, parse_constant=lambda c: c)
            except RecursionError as exc:
                raise ValueError("JSON line nested too deeply") from exc
            require(isinstance(obj, dict), "each JSON line must be an object")
            try:
                rows.append(_flatten(obj))
            except RecursionError as exc:
                raise ValueError("JSON line nested too deeply") from exc
            require(len(rows) <= max_rows, "too many records")
        return kind, None, rows
    if kind == "nmea":
        return kind, None, [{"_sentence": line.strip()} for line in _lines(text)[:max_rows]]
    if kind == "key_value":
        for line in _lines(text):
            pairs = re.findall(r"([A-Za-z_][\w.\[\]/-]*)\s*=\s*(\"[^\"]*\"|[^,\s;]*)", line)
            require(pairs, "expected KEY=value pairs")
            rows.append({k: v.strip('"') for k, v in pairs})
            require(len(rows) <= max_rows, "too many records")
        return kind, None, rows
    lines = _lines(text)
    delimiter = _delimiter(lines[0])
    if delimiter is None:
        table = [line.split() for line in lines]
    else:
        table = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delimiter))
    header = [h.strip() for h in table[0]]
    require(all(header) and len(set(header)) == len(header), "missing or duplicate header")
    for cells in table[1:max_rows + 1]:
        rows.append({h: (cells[i].strip() if i < len(cells) else None) for i, h in enumerate(header)})
    return "delimited", delimiter or "whitespace", rows


def _flatten(obj, prefix=""):
    flat = {}
    for key, value in obj.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict) and value:
            flat.update(_flatten(value, name))
        elif isinstance(value, list) and value and all(not isinstance(v, list) for v in value[:64]):
            for i, item in enumerate(value[:64]):
                if isinstance(item, dict):
                    flat.update(_flatten(item, f"{name}[{i}]"))
                else:
                    flat[f"{name}[{i}]"] = item
        else:
            flat[name] = value
    return flat


def nmea_fields(line):
    """(talker, sentence, fields, checksum_ok) for one $ or ! NMEA 0183 line; checksum_ok is None if absent."""
    line = line.strip()
    require(line[:1] in ("$", "!") and len(line) <= 1024, "not an NMEA 0183 line")
    body, star, checksum = line[1:].partition("*")
    ok = None
    if star:
        computed = 0
        for ch in body.encode("ascii", "replace"):
            computed ^= ch
        ok = bool(re.fullmatch(r"[0-9A-Fa-f]{2}", checksum[:2])) and computed == int(checksum[:2], 16)
    tag, *fields = body.split(",")
    require(re.fullmatch(r"[A-Z0-9]{5,6}", tag), "bad NMEA address field")
    talker, sentence = (tag[:2], tag[2:]) if not tag.startswith("P") else ("P", tag[1:])
    return talker, sentence, fields, ok


def _nmea_records(profile, rows):
    positions = profile.get("sentence_fields")
    require(positions is not None, "profile does not declare NMEA sentence positions")
    records = []
    for row in rows:
        talker, sentence, fields, ok = nmea_fields(row["_sentence"])
        if sentence != profile["sentence"]:
            continue
        rec = {name: (fields[i] if i < len(fields) else None) for i, name in enumerate(positions) if name}
        rec["_nmea_checksum_ok"] = ok
        rec["_nmea_talker"] = talker
        records.append(rec)
    return records


def records_from(profile, record_or_rows):
    if isinstance(record_or_rows, dict):
        return [record_or_rows]
    if isinstance(record_or_rows, list):
        require(all(isinstance(r, dict) for r in record_or_rows), "expected a list of objects")
        require(len(record_or_rows) <= MAX_RECORDS, "too many records")
        return list(record_or_rows)
    kind, _, rows = parse_rows(record_or_rows)
    if kind == "nmea":
        return _nmea_records(profile, rows)
    return rows


# ---------------------------------------------------------------- decoding

def _tidy(value):
    return float(f"{value:.12g}")


def _number(raw):
    if isinstance(raw, bool):
        raise ValueError
    if isinstance(raw, (int, float)):
        return float(raw)
    text = str(raw).strip()
    if not re.fullmatch(r"[+-]?(?:(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?|nan|inf|infinity)",
                        text, re.IGNORECASE):
        raise ValueError
    return float(text)


def _nonfinite_text(value):
    return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")


def _blank(raw):
    return raw is None or (isinstance(raw, str) and raw.strip() == "")


def decode_value(field, raw):
    """(entry, reasons) for one source value under one field mapping."""
    name = field["source_field"]
    entry = {"name": name, "value": None, "source_unit": field["source_unit"],
             "meaning": field["canonical_meaning"], "unit": field["canonical_unit"], "basis": field["basis"],
             "disposition": "blank"}
    if _blank(raw):
        return entry, [f"missing:{name}"]
    if field.get("kind", "number") == "text":
        text = raw if isinstance(raw, str) else canonical_json(raw)
        if text.strip() in field["sentinel_values"]:
            return entry, [f"sentinel:{name}"]
        entry.update(value=text.strip(), disposition="present")
        return entry, []
    if isinstance(raw, str) and raw.strip() in field["sentinel_values"]:
        return entry, [f"sentinel:{name}"]
    if isinstance(raw, bool) and field["canonical_unit"] == "bool":
        raw = int(raw)
    try:
        number = _number(raw)
    except (TypeError, ValueError):
        return entry, [f"unparseable:{name}"]
    if not math.isfinite(number):
        entry.update(value=_nonfinite_text(number), disposition="nonfinite-as-text")
        return entry, [f"nonfinite:{name}"]
    if any(number == s or number == float(s) for s in field["sentinel_values"] if not isinstance(s, str)):
        return entry, [f"sentinel:{name}"]
    if field["scale"] == 1.0 and field["offset"] == 0.0 and isinstance(raw, int) and not isinstance(raw, bool):
        value = raw
    else:
        value = _tidy(number * field["scale"] + field["offset"])
    if not math.isfinite(value):
        entry.update(value=_nonfinite_text(value), disposition="nonfinite-as-text")
        return entry, [f"nonfinite:{name}"]
    entry.update(value=value, disposition="present")
    low, high = field.get("min_valid"), field.get("max_valid")
    if (low is not None and value < low) or (high is not None and value > high):
        return entry, [f"out_of_range:{name}"]
    return entry, []


def _iso_seconds(text):
    from datetime import datetime, timezone
    text = text.strip()
    require(re.fullmatch(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d{1,9})?)?(Z|[+-]\d{2}:?\d{2})?", text),
            "not ISO-8601")
    text = text.replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    head, dot, frac = text.partition(".")
    if dot:
        digits = re.match(r"\d+", frac).group()
        text = head + "." + (digits + "000000")[:6] + frac[len(digits):]
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def decode_clock(profile, record):
    """(clock entry or None, ordering key or None, reasons).

    The ordering key is the untidied source-unit number (ISO-8601: exact seconds), so a 1 us regression in a
    large epoch clock is still detected after ``seconds`` is rounded for display."""
    field, unit = profile["clock_field"], profile["clock_unit"]
    if unit == "none":
        return None, None, []
    raw = record.get(field)
    entry = {"source_field": field, "unit": unit, "raw": None, "seconds": None}
    if _blank(raw):
        return entry, None, ["clock_missing"]
    try:
        if unit == "iso8601":
            entry["raw"] = str(raw)
            seconds = _iso_seconds(str(raw))
        else:
            number = _number(raw)
            if not math.isfinite(number):
                entry["raw"] = _nonfinite_text(number)
                return entry, None, ["clock_nonfinite"]
            entry["raw"] = raw if isinstance(raw, (int, float)) else str(raw)
            entry["seconds"] = _tidy(number * CLOCK_SCALE[unit])
            return entry, raw if isinstance(raw, int) and not isinstance(raw, bool) else number, []
    except (TypeError, ValueError):
        entry["raw"] = str(raw)[:64]
        return entry, None, ["clock_unparseable"]
    entry["seconds"] = seconds
    return entry, seconds, []


def _status(reasons):
    status = "OK"
    for reason in reasons:
        level = "SUSPECT" if reason.startswith(("out_of_range", "clock_suspect", "nmea_checksum")) else "DEGRADED"
        if STATUS_RANK[level] > STATUS_RANK[status]:
            status = level
    return status


def decode_with_profile(profile_id, record_or_rows):
    """Deterministic musubi.declarative_observation_batch/v1 report for saved values under one profile.

    ``profile_id`` names a catalog profile (a validated synthesized profile object is also accepted).
    ``record_or_rows`` is a dict, a list of dicts, or CSV/TSV, JSONL, KEY=value or NMEA 0183 text.
    """
    if isinstance(profile_id, dict):
        profile = check_profile(profile_id, synthesized=profile_id.get("evidence_tier") == "vendor_gated_kit_ready")
    else:
        profile = get_profile(profile_id)
    records = records_from(profile, record_or_rows)
    declared = {f["source_field"] for f in profile["fields"]} | {profile["clock_field"]}
    out, union, previous = [], set(), None
    for index, record in enumerate(records):
        reasons, fields = [], []
        for field in profile["fields"]:
            entry, why = decode_value(field, record.get(field["source_field"]))
            fields.append(entry)
            reasons.extend(why)
        clock, seconds, why = decode_clock(profile, record)
        reasons.extend(why)
        if seconds is not None:
            if previous is not None and seconds < previous:
                reasons.append("clock_suspect")
            previous = seconds if previous is None else max(previous, seconds)
        if record.get("_nmea_checksum_ok") is False:
            reasons.append("nmea_checksum_mismatch")
        unmapped = sorted(k for k in record if k not in declared and not k.startswith("_nmea_"))
        item = {"index": index, "clock": clock, "fields": fields, "mark_status": _status(reasons),
                "mark_reasons": reasons}
        if unmapped:
            item["unmapped_fields"] = unmapped[:64]
        out.append(item)
        union.update(reasons)
    reasons = sorted(union)
    return {"schema": BATCH_SCHEMA, "profile_id": profile["profile_id"], "profile_sha256": profile_sha256(profile),
            "title": profile["title"], "specification": profile["specification"],
            "evidence_tier": profile["evidence_tier"], "wire_family": profile["wire_family"],
            "domain": profile["domain"], "record_count": len(out),
            "mark_status": _status(reasons) if out else "DEGRADED",
            "mark_reasons": reasons if out else ["no_records"], "records": out,
            "com_sealed": False, "egress": 0}


# ---------------------------------------------------------------- checkout converter discovery

def _first_doc_line(text):
    match = re.search(r'^[ \t]*[rRuUbB]{0,2}("""|\'\'\')[ \t]*\\?\n?[ \t]*([^\n]*)', text, re.M)
    if not match:
        return ""
    line = match.group(2).split(match.group(1))[0].strip()
    return line[:200]


def _domain_hint(stem):
    tokens = set(re.split(r"[_\W]+", stem.lower()))
    for domain, hints in DOMAIN_HINTS:
        if tokens & set(hints):
            return domain
    return "multi_domain"


@lru_cache(maxsize=8)
def _converters(root_text, scripts_mtime, tests_mtime):
    guard = _restricted()
    root = Path(root_text)
    if guard is None:
        return (), {"skipped_restricted": 0, "skipped_untested": 0, "guard": "unavailable"}
    tests_text = []
    for path in sorted((root / "tests").rglob("*.py")) if (root / "tests").is_dir() else ():
        if "__pycache__" in path.parts or not path.is_file() or path.is_symlink():
            continue
        if path.stat().st_size <= 4 * MAX_TEXT:
            tests_text.append(path.read_text(encoding="utf-8", errors="replace"))
    corpus = "\n".join(tests_text)
    entries, restricted, untested = [], 0, 0
    for path in sorted((root / "scripts").glob("*.py")):
        if (path.name in CONVERTER_EXCLUDES or not path.name.startswith(CONVERTER_PREFIXES)
                or path.is_symlink() or not path.is_file()):
            continue
        with path.open("r", encoding="utf-8", errors="replace") as stream:
            head = stream.read(16384)
        summary = _first_doc_line(head)
        if guard.search(path.name + "\n" + summary):
            restricted += 1
            continue
        if path.stem not in corpus:
            untested += 1
            continue
        entries.append({"id": "scripts/" + path.name, "title": path.stem, "summary": summary,
                        "domain": _domain_hint(path.stem), "domain_basis": "filename_keyword",
                        "wire_family": "checkout_converter", "evidence_tier": "verified_converter",
                        "source": "scripts/" + path.name, "test_reference": True})
    return tuple(entries), {"skipped_restricted": restricted, "skipped_untested": untested, "guard": "active"}


def discover_checkout_converters(repo_root=None):
    """Tested converter scripts in a checkout, indexed by filename and first docstring line only.

    Scripts are read as bounded text and never imported or run. A script whose name or summary trips the
    public-surface guard is skipped, and so is one no checkout test references by name.
    """
    if repo_root is None:
        return [], {"skipped_restricted": 0, "skipped_untested": 0, "guard": "no_checkout"}
    root = Path(repo_root).resolve()
    scripts = root / "scripts"
    if not scripts.is_dir():
        return [], {"skipped_restricted": 0, "skipped_untested": 0, "guard": "no_checkout"}
    tests = root / "tests"
    entries, info = _converters(str(root), scripts.stat().st_mtime_ns,
                                tests.stat().st_mtime_ns if tests.is_dir() else 0)
    return [dict(e) for e in entries], dict(info)


# ---------------------------------------------------------------- atlas queries

@lru_cache(maxsize=1)
def _binary_entries():
    try:
        from .binary_bus import load_builtin_binary_profiles
        profiles = load_builtin_binary_profiles()
    except (ImportError, ValueError):
        return ()
    entries = []
    for p in profiles:
        domain = "multi_domain" if p.get("domain") == "multi" else p["domain"]
        tier = "declarative_conformance" if p.get("evidence_tier") == "declarative_conformance" else "vendor_gated_kit_ready"
        proto = p.get("protocol", "")
        bus = p.get("bus", "")
        if proto == "nmea2000":
            family = "nmea2000_can"
        elif bus in ("dronecan", "can_raw"):
            family = "dronecan_dbc"
        else:
            family = "binary_frame"
        fields = [f["name"] for f in p.get("fields", ()) if isinstance(f, dict) and "name" in f]
        entries.append({"id": "binary." + p["name"], "title": f"{proto} ({p['name']})",
                        "summary": p.get("description", ""), "domain": domain,
                        "wire_family": family, "evidence_tier": tier,
                        "source": "binary_catalog/" + p["name"], "bus": bus, "fields": fields})
    return tuple(entries)


@lru_cache(maxsize=1)
def _profile_entries():
    entries = []
    for pack, ids in pack_index().items():
        for pid in ids:
            p = get_profile(pid)
            entries.append({"id": pid, "title": p["title"], "summary": p["specification"], "domain": p["domain"],
                            "wire_family": p["wire_family"], "evidence_tier": p["evidence_tier"],
                            "source": f"profile_catalog/{pack}.json",
                            "fields": [f["source_field"] for f in p["fields"]]})
    for pid, title, family, summary in VENDOR_GATED:
        entries.append({"id": pid, "title": title, "summary": summary, "domain": "multi_domain",
                        "wire_family": family, "evidence_tier": "vendor_gated_kit_ready",
                        "source": "musubi_synthesize_profile"})
    entries.extend(_binary_entries())
    return tuple(entries)


def _counts(entries, key, labels):
    counts = dict.fromkeys(labels, 0)
    for entry in entries:
        counts[entry[key]] = counts.get(entry[key], 0) + 1
    return counts


def query_atlas(*, domain=None, wire_family=None, evidence_tier=None, query=None, limit=50, repo_root=None):
    """Counts and matching entries across declarative profiles, vendor-gated kits and checkout converters."""
    require(type(limit) is int and 1 <= limit <= 1000, "limit must be 1..1000")
    converters, info = discover_checkout_converters(repo_root)
    everything = [dict(e) for e in _profile_entries()] + converters
    tokens = [t for t in re.split(r"\s+", (query or "").lower()) if t]
    matched = [e for e in everything
               if (domain is None or e["domain"] == domain)
               and (wire_family is None or e["wire_family"] == wire_family)
               and (evidence_tier is None or e["evidence_tier"] == evidence_tier)
               and all(t in " ".join((e["id"], e["title"], e["summary"], " ".join(e.get("fields", ())))).lower()
                       for t in tokens)]
    return {"schema": "musubi.compatibility_atlas/v1", "total": len(everything),
            "declarative_profile_count": len(load_declarative_profiles()),
            "binary_profile_count": len(_binary_entries()),
            "checkout_converter_count": len(converters), "checkout_discovery": info,
            "counts": {"by_domain": _counts(everything, "domain", DOMAINS),
                       "by_evidence_tier": _counts(everything, "evidence_tier", EVIDENCE_TIERS),
                       "by_wire_family": _counts(everything, "wire_family", WIRE_FAMILIES)},
            "matched_count": len(matched), "entries": matched[:limit], "egress": 0}


def _score(profile_keys, sample_keys):
    overlap = profile_keys & sample_keys
    return (2.0 * len(overlap) / (len(profile_keys) + len(sample_keys))) if overlap else 0.0, overlap


def identify_and_decode(sample_text, *, filename="", repo_root=None, top=5):
    """Rank catalog profiles against a saved sample and decode it when the best match scores >= 0.6."""
    kind, delimiter, rows = parse_rows(sample_text)
    require(rows, "no records in sample")
    profiles = load_declarative_profiles()
    ranked = []
    if kind == "nmea":
        sentences = {}
        for row in rows:
            try:
                _, sentence, fields, _ = nmea_fields(row["_sentence"])
            except ValueError:
                continue
            sentences[sentence] = max(sentences.get(sentence, 0), len(fields))
        for pid, p in profiles.items():
            if p.get("sentence") in sentences and "sentence_fields" in p:
                width = len(p["sentence_fields"])
                ranked.append((min(1.0, sentences[p["sentence"]] / width), pid,
                               sorted(f["source_field"] for f in p["fields"])))
    else:
        sample_keys = set()
        for row in rows[:50]:
            sample_keys.update(row)
        for pid, p in profiles.items():
            keys = {f["source_field"] for f in p["fields"]} | ({p["clock_field"]} - {None})
            score, overlap = _score(keys, sample_keys)
            if score:
                ranked.append((round(score, 4), pid, sorted(overlap)))
    ranked.sort(key=lambda r: (-r[0], r[1]))
    candidates = [{"profile_id": pid, "title": profiles[pid]["title"], "score": score, "matched_fields": fields}
                  for score, pid, fields in ranked[:top]]
    result = {"schema": "musubi.atlas_identification/v1", "input_format": kind, "delimiter": delimiter,
              "records_seen": len(rows), "candidates": candidates, "threshold": MATCH_THRESHOLD,
              "decoded": None, "egress": 0}
    if candidates and candidates[0]["score"] >= MATCH_THRESHOLD:
        result["decoded"] = decode_with_profile(candidates[0]["profile_id"], sample_text)
    else:
        result["next_step"] = ("No confident open-spec match; draft a profile with musubi_synthesize_profile "
                               "(or musubi_synthesize_binary_profile for CAN .dbc and binary frames).")
    stem_tokens = {t for t in re.split(r"[_\W]+", Path(filename or "").stem.lower()) if len(t) >= 4}
    if stem_tokens and repo_root is not None:
        converters, _ = discover_checkout_converters(repo_root)
        hints = [c["id"] for c in converters if stem_tokens & set(c["title"].split("_"))]
        result["converter_hints"] = hints[:10]
    return result
