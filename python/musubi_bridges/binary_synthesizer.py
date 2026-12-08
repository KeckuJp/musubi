"""Draft a declarative binary / CAN profile from a ``.dbc``, a packed C ``struct`` or a field list, then prove it.

Local and read-only (egress=0): definitions and sample frames are parsed as data, never compiled or
executed, and nothing is transmitted. Every draft is checked by ``run_binary_conformance_self_test``:

1. ``valid_frame_roundtrip``      a synthetic frame with a real checksum decodes back to the exact scaled values;
2. ``corrupt_crc_fail_closed``    one flipped bit is rejected as ``crc_mismatch`` and yields no measurement;
3. ``truncated_frame_fail_closed`` a frame cut mid-payload is rejected as ``truncated_frame`` without a crash;
4. ``command_quarantine``          command-shaped fields / messages, ``writable`` profiles and Modbus write
                                   functions are quarantined as ``forbidden_command_frame``;
5. ``non_finite_sanitization``     an IEEE NaN (``0x7FC00000``) or infinity never reaches
                                   ``json.dumps(..., allow_nan=False)``.

Units are read only from explicit unit tokens in member names (``roll_cdeg`` -> deg x 0.01,
``pressure_pa`` -> Pa); anything else stays unit-less with ``requires_human_confirmation``. Drafts are evidence
tier ``vendor_gated_kit_ready`` until a person confirms them.
"""
from copy import deepcopy
import json
import re
import struct

from .binary_bus import (CAN_BUSES, CHECKSUM_SIZES, FIELD_TYPES, FLOAT_TYPES, FORBIDDEN, SCHEMA, ProfileRefused,
                         build_synthetic_can_payload, build_synthetic_frame,
                         candump_line, compute_checksum, decode_binary_stream, decode_candump,
                         decode_prepared_can_frame, dronecan_transfer_frames, insert_bits, name_tokens, parse_dbc,
                         prepare_can_database, validate_binary_profile)
from .synthesizer import PAIRS, QUANTITY, UNITS

SYNTHESIS_SCHEMA = "musubi.binary-profile-synthesis/1"
CONFORMANCE_SCHEMA = "musubi.binary-conformance/1"
CHECK_IDS = ("valid_frame_roundtrip", "corrupt_crc_fail_closed", "truncated_frame_fail_closed",
             "command_quarantine", "non_finite_sanitization")
DOMAINS = ("air", "ground", "surface", "subsurface", "multi")
MAX_DEFINITION = 1024 * 1024
MAX_SAMPLES = 64

C_TYPES = {
    "uint8_t": "u8", "int8_t": "i8", "uint16_t": "u16", "int16_t": "i16", "uint32_t": "u32", "int32_t": "i32",
    "uint64_t": "u64", "int64_t": "i64", "float": "f32", "double": "f64", "bool": "u8", "_Bool": "u8",
    "unsigned char": "u8", "signed char": "i8", "char": "i8", "unsigned short": "u16", "short": "i16",
    "signed short": "i16", "unsigned int": "u32", "int": "i32", "signed int": "i32", "unsigned long long": "u64",
    "long long": "i64", "signed long long": "i64", "uint8": "u8", "int8": "i8", "uint16": "u16", "int16": "i16",
    "uint32": "u32", "int32": "i32", "uint64": "u64", "int64": "i64", "u8": "u8", "i8": "i8", "u16": "u16",
    "i16": "i16", "u32": "u32", "i32": "i32", "u64": "u64", "i64": "i64", "float32_t": "f32", "float64_t": "f64",
}
_MEMBER = re.compile(
    r"(?P<type>(?:(?:unsigned|signed)\s+)?(?:long\s+long|short|char|int|[A-Za-z_]\w*))\s+(?P<name>[A-Za-z_]\w*)"
    r"\s*(?:\[\s*(?P<count>\d+)\s*\])?\s*(?::\s*(?P<bits>\d+))?\s*;")
SYNC_TOKENS = frozenset({"sync", "sync1", "syncword", "magic", "header", "preamble", "sof", "stx", "start"})
CHECKSUM_TOKENS = {"crc8": "crc8", "crc16": "crc16_ccitt", "crc": None, "crc32": "crc32", "checksum": None,
                   "cksum": None, "chksum": None, "chk": None, "fcs": None, "xor": "xor8", "xor8": "xor8",
                   "fletcher": "fletcher16", "fletcher16": "fletcher16", "sum": "sum16", "sum16": "sum16",
                   "modbus": "crc16_modbus"}
SIZE_CANDIDATES = {1: ("crc8", "xor8"), 2: ("crc16_ccitt", "crc16_modbus", "fletcher16", "sum16"), 4: ("crc32",)}
# Decimal-prefixed unit tokens common in embedded structs, on top of the shared synthesizer table.
LOCAL_UNITS = {
    "cdeg": ("deg", 0.01, 0.0), "ddeg": ("deg", 0.1, 0.0), "mdeg": ("deg", 0.001, 0.0),
    "cdegc": ("degC", 0.01, 0.0), "ddegc": ("degC", 0.1, 0.0), "mdegc": ("degC", 0.001, 0.0),
    "dm": ("m", 0.1, 0.0), "mrad": ("rad", 0.001, 0.0), "cmps": ("m/s", 0.01, 0.0), "mmps": ("m/s", 0.001, 0.0),
    "dpa": ("Pa", 10.0, 0.0), "cpct": ("percent", 0.01, 0.0), "dv": ("V", 0.1, 0.0), "cv": ("V", 0.01, 0.0),
    "ca": ("A", 0.01, 0.0), "da": ("A", 0.1, 0.0), "dps": ("deg/s", 1.0, 0.0), "mg": ("m/s^2", 0.00980665, 0.0),
    "mgauss": ("T", 1e-7, 0.0), "nt": ("T", 1e-9, 0.0),
}


# ------------------------------------------------------------------------------------------ utilities

def _slug(name, used):
    base = "_".join(name_tokens(name))[:60] or "field"
    if not base[0].isalpha():
        base = "f_" + base
    slug, n = base, 2
    while slug in used:
        slug, n = f"{base}_{n}", n + 1
    used.add(slug)
    return slug


def _unit_for_name(name):
    """(unit, scale, offset, basis) from an explicit unit token in ``name``, or (None, 1, 0, None)."""
    tokens = name_tokens(name)
    if len(tokens) >= 3 and (tokens[-2], tokens[-1]) in PAIRS:
        _, canon, scale, offset, _ = PAIRS[(tokens[-2], tokens[-1])]
        return canon, scale, offset, f"unit tokens {tokens[-2]}_{tokens[-1]!s}"
    if len(tokens) >= 2:
        last, stem = tokens[-1], tokens[:-1]
        if last in LOCAL_UNITS:
            unit, scale, offset = LOCAL_UNITS[last]
            return unit, scale, offset, f"unit token {last}"
        if last in UNITS:
            _, canon, scale, offset, needs = UNITS[last]
            families = {QUANTITY[t][1] for t in stem if t in QUANTITY}
            if needs is None or needs in families:
                return canon, scale, offset, f"unit token {last}"
    return None, 1, 0, None


def _number_kind(scale, offset):
    """Keep integer scale / offset as int so integer raw values stay integers after scaling."""
    def norm(v):
        return int(v) if float(v).is_integer() and abs(v) < 2 ** 53 else float(v)
    return norm(scale), norm(offset)


def _strip_comments(text):
    """Lines of (code, comment) with /* */ blocks folded onto the line where they start."""
    out, block = [], None
    for line in text.splitlines():
        comment = ""
        if block is not None:
            end = line.find("*/")
            if end < 0:
                block += " " + line
                continue
            comment, line, block = block + " " + line[:end], line[end + 2:], None
        while True:
            start = line.find("/*")
            single = line.find("//")
            if single >= 0 and (start < 0 or single < start):
                comment += " " + line[single + 2:]
                line = line[:single]
                break
            if start < 0:
                break
            end = line.find("*/", start + 2)
            if end < 0:
                block = line[start + 2:]
                line = line[:start]
                break
            comment += " " + line[start + 2:end]
            line = line[:start] + " " + line[end + 2:]
        out.append((line, comment))
    return out


# --------------------------------------------------------------------------------------- C struct input

def parse_c_struct(text, *, endian="little"):
    """Members of one packed C struct: list of dicts (name, type, offset, size, bit_offset, bit_len, comment)."""
    if not isinstance(text, str) or len(text) > MAX_DEFINITION:
        raise ValueError("c_struct_text must be a string under 1 MiB")
    lines = [(code, comment) for code, comment in _strip_comments(text) if not code.strip().startswith("#")]
    code = "\n".join(c for c, _ in lines)
    open_at = code.find("{")
    if open_at < 0 or not re.search(r"\bstruct\b", code[:open_at]):
        raise ValueError("expected a struct definition with a { ... } body")
    depth, close_at = 0, None
    for i in range(open_at, len(code)):
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
            if depth == 0:
                close_at = i
                break
    if close_at is None:
        raise ValueError("unbalanced struct braces")
    body = code[open_at + 1:close_at]
    if "{" in body or re.search(r"\b(?:struct|union|enum)\b", body):
        raise ValueError("nested struct / union / enum members are not supported; flatten them first")
    tail = code[close_at + 1:]
    head = code[:open_at]
    struct_name = (re.search(r"([A-Za-z_]\w*)\s*;", tail) or re.search(r"struct\s+([A-Za-z_]\w*)", head))
    # Map each member back to the comment on its source line (for sync hints).
    comments = {}
    offset_line = code[:open_at].count("\n")
    body_lines = body.split("\n")
    for index, line in enumerate(body_lines):
        source_index = offset_line + index
        for m in _MEMBER.finditer(line):
            comments[m.group("name")] = lines[source_index][1] if source_index < len(lines) else ""
    members, bit_cursor, cursor = [], None, 0
    for m in _MEMBER.finditer(body):
        ctype = re.sub(r"\s+", " ", m.group("type")).strip()
        name = m.group("name")
        if ctype not in C_TYPES:
            raise ValueError(f"unsupported member type {ctype!r} for {name}")
        kind = C_TYPES[ctype]
        count = int(m.group("count")) if m.group("count") else None
        bits = int(m.group("bits")) if m.group("bits") else None
        size = FIELD_TYPES[kind][1]
        if bits is not None:
            if kind in FLOAT_TYPES or not 1 <= bits <= size * 8:
                raise ValueError(f"invalid bit-field width for {name}")
            if bit_cursor is None:
                bit_cursor = cursor * 8
            members.append(dict(name=name, ctype=ctype, type="bitfield", base_type=kind, offset=bit_cursor // 8,
                                bit_offset=bit_cursor % 8, bit_len=bits, signed=kind.startswith("i"),
                                size=(bit_cursor % 8 + bits + 7) // 8, comment=comments.get(name, "")))
            bit_cursor += bits
            continue
        if bit_cursor is not None:
            cursor, bit_cursor = (bit_cursor + 7) // 8, None
        if count is not None:
            if count > 64:
                raise ValueError(f"array {name}[{count}] is too long to expand")
            members.append(dict(name=name, ctype=ctype, type=kind, offset=cursor, size=size * count, count=count,
                                opaque=ctype == "char", comment=comments.get(name, "")))
            cursor += size * count
            continue
        members.append(dict(name=name, ctype=ctype, type=kind, offset=cursor, size=size,
                            comment=comments.get(name, "")))
        cursor += size
    if bit_cursor is not None:
        cursor = (bit_cursor + 7) // 8
    if not members:
        raise ValueError("struct has no members")
    return dict(name=struct_name.group(1) if struct_name else None, members=members, size=cursor, endian=endian)


def _is_sync(member):
    tokens = set(name_tokens(member["name"]))
    return member["offset"] == 0 and member["type"] in ("u8", "u16", "u32") and bool(tokens & SYNC_TOKENS)


def _checksum_name_kind(member):
    tokens = name_tokens(member["name"])
    hit = [t for t in tokens if t in CHECKSUM_TOKENS]
    if not hit:
        return False, None
    named = next((CHECKSUM_TOKENS[t] for t in hit if CHECKSUM_TOKENS[t]), None)
    size = member["size"]
    if named is None or CHECKSUM_SIZES[named] != size:
        named = SIZE_CANDIDATES.get(size, (None,))[0]
    return True, named


def _hex_hint(comment):
    m = re.search(r"0x([0-9A-Fa-f]{2,16})", comment or "")
    return int(m.group(1), 16) if m else None


def _profile_from_struct(parsed, name, domain, samples, notes, confirm):
    endian = parsed["endian"]
    members = list(parsed["members"])
    sync_hex = None
    first = members[0]
    if _is_sync(first):
        hint = _hex_hint(first["comment"])
        from_hint = hint.to_bytes(first["size"], endian) if hint is not None and hint < 1 << (8 * first["size"]) else None
        from_samples = None
        if samples and all(len(s) >= first["size"] for s in samples):
            heads = {s[:first["size"]] for s in samples}
            if len(heads) == 1:
                from_samples = heads.pop()
        chosen = from_samples or from_hint
        if from_hint and from_samples and from_hint != from_samples:
            notes.append("the sync value in the comment disagrees with the samples; the samples were used")
            confirm.append(dict(item="sync_hex", reason="comment hint and sample bytes disagree"))
        if chosen is not None:
            sync_hex = chosen.hex().upper()
            members = members[1:]
            notes.append(f"member {first['name']!r} became sync_hex {sync_hex}")
        else:
            confirm.append(dict(item="sync_hex", reason=f"no value for {first['name']!r}: add a 0x.. comment or samples"))
    checksum = {"kind": "none"}
    last = members[-1] if members else None
    if last is not None and last["type"] in ("u8", "u16", "u32"):
        is_ck, kind = _checksum_name_kind(last)
        if is_ck:
            members = members[:-1]
            crc_at = last["offset"]
            checksum = {"kind": kind or "none", "start_offset": 0, "end_offset": crc_at, "crc_offset": crc_at,
                        "crc_endian": endian}
            if samples:
                chosen = _fit_checksum(samples, last, kind, len(bytes.fromhex(sync_hex)) if sync_hex else 0, endian)
                if chosen is None:
                    notes.append("no supported checksum algorithm and coverage validates every sample")
                    confirm.append(dict(item="checksum", reason="samples did not validate any candidate"))
                else:
                    checksum.update(chosen)
                    notes.append(f"checksum {chosen['kind']} over bytes {chosen['start_offset']}..{crc_at} "
                                 f"({chosen['crc_endian']}-endian) validates every sample")
            else:
                confirm.append(dict(item="checksum", reason=f"{checksum['kind']} chosen from the member name and "
                                                            "size; confirm algorithm and covered bytes"))
    fields, used = [], set()
    for member in members:
        if member.get("opaque"):
            notes.append(f"char array {member['name']!r} kept as opaque bytes (not decoded)")
            continue
        if member.get("count"):
            notes.append(f"array {member['name']!r} expanded into {member['count']} fields")
            for i in range(member["count"]):
                fields.append(_field_from_member(dict(member, name=f"{member['name']}_{i}", count=None,
                                                      size=FIELD_TYPES[member["type"]][1],
                                                      offset=member["offset"] + i * FIELD_TYPES[member["type"]][1]),
                                                 used, confirm))
            continue
        fields.append(_field_from_member(member, used, confirm))
    if any(m["type"] == "bitfield" for m in members):
        confirm.append(dict(item="bitfield_layout", reason="bit-fields follow the GCC packed little-endian "
                                                           "allocation (LSB first); confirm for the target compiler"))
    return dict(schema=SCHEMA, name=name, domain=domain, bus="uart_binary", protocol="c_struct",
                description=f"Drafted from packed C struct {parsed['name'] or '(anonymous)'}",
                source_basis="packed C struct definition", evidence_tier="vendor_gated_kit_ready",
                sync_hex=sync_hex, endian=endian, frame_len=parsed["size"], checksum=checksum, fields=fields)


def _field_from_member(member, used, confirm):
    slug = _slug(member["name"], used)
    unit, scale, offset, basis = _unit_for_name(member["name"])
    scale, offset = _number_kind(scale, offset)
    field = dict(name=slug, offset=member["offset"], type=member["type"], scale=scale, offset_val=offset, unit=unit)
    if member["type"] == "bitfield":
        field.update(bit_offset=member["bit_offset"], bit_len=member["bit_len"], signed=member["signed"])
    if unit is None:
        confirm.append(dict(item="unit", field=slug, reason="no explicit unit token in the member name"))
    return field


def _fit_checksum(samples, member, named, sync_len, endian):
    size = member["size"]
    at = member["offset"]
    kinds = list(SIZE_CANDIDATES.get(size, ()))
    if named in kinds:
        kinds.remove(named)
        kinds.insert(0, named)
    for kind in kinds:
        for start in dict.fromkeys((0, sync_len)):
            for order in dict.fromkeys((endian, "big" if endian == "little" else "little")):
                spec = {"kind": kind, "start_offset": start, "end_offset": at, "crc_offset": at, "crc_endian": order}
                if all(len(s) >= at + size and _checksum_matches(spec, s) for s in samples):
                    return spec
    return None


def _checksum_matches(spec, frame):
    size = CHECKSUM_SIZES[spec["kind"]]
    stored = int.from_bytes(frame[spec["crc_offset"]:spec["crc_offset"] + size], spec["crc_endian"])
    return stored == compute_checksum(spec["kind"], frame[spec["start_offset"]:spec["end_offset"]])


# ----------------------------------------------------------------------------------------- spec input

def _profile_from_spec(spec, name, domain, notes, confirm):
    if not isinstance(spec, dict) or not isinstance(spec.get("fields"), list) or not spec["fields"]:
        raise ValueError("spec must be an object with a non-empty fields list")
    endian = spec.get("endian", "little")
    sync_hex = spec.get("sync_hex")
    cursor = len(bytes.fromhex(sync_hex)) if sync_hex else 0
    fields, used = [], set()
    for index, entry in enumerate(spec["fields"]):
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            raise ValueError(f"spec.fields[{index}] needs a name")
        if entry.get("writable"):
            raise ProfileRefused(FORBIDDEN, f"spec field {entry['name']} declares writable")
        kind = entry.get("type", "u16")
        if kind not in FIELD_TYPES and kind != "bitfield":
            raise ValueError(f"spec field {entry['name']}: unsupported type {kind!r}")
        size = FIELD_TYPES[kind][1] if kind in FIELD_TYPES else (entry.get("bit_offset", 0) + entry.get("bit_len", 1) + 7) // 8
        field = {k: v for k, v in entry.items() if k != "name"}
        field["name"] = _slug(entry["name"], used)
        field["type"] = kind
        field.setdefault("offset", cursor)
        if "unit" not in entry:
            unit, scale, offset, _ = _unit_for_name(entry["name"])
            scale, offset = _number_kind(scale, offset)
            field["unit"] = unit
            field.setdefault("scale", scale)
            field.setdefault("offset_val", offset)
            if unit is None:
                confirm.append(dict(item="unit", field=field["name"], reason="no unit given and no unit token in the name"))
        fields.append(field)
        cursor = max(cursor, field["offset"] + size)
    checksum = deepcopy(spec.get("checksum", {"kind": "none"}))
    if checksum.get("kind", "none") != "none":
        size = CHECKSUM_SIZES.get(checksum["kind"])
        if size is None:
            raise ValueError("unsupported checksum kind")
        checksum.setdefault("crc_offset", cursor)
        checksum.setdefault("start_offset", 0)
        checksum.setdefault("end_offset", checksum["crc_offset"])
        checksum.setdefault("crc_endian", endian)
        cursor = max(cursor, checksum["crc_offset"] + size) if checksum["crc_offset"] >= 0 else cursor + size
    profile = dict(schema=SCHEMA, name=name, domain=spec.get("domain", domain), bus=spec.get("bus", "uart_binary"),
                   protocol=spec.get("protocol", "custom"), description=spec.get("description", "Drafted from a field list"),
                   source_basis=spec.get("source_basis", "field list"), evidence_tier="vendor_gated_kit_ready",
                   sync_hex=sync_hex, endian=endian, frame_len=spec.get("frame_len", cursor), checksum=checksum,
                   fields=fields)
    if "modbus" in spec:
        profile["modbus"] = spec["modbus"]
    if spec.get("writable"):
        profile["writable"] = True
    return profile


# -------------------------------------------------------------------------------------- raw choosers

def _int_range(kind):
    size = FIELD_TYPES[kind][1] * 8
    return (-(1 << (size - 1)), (1 << (size - 1)) - 1) if kind.startswith("i") else (0, (1 << size) - 1)


def _pick_binary_raw(field, index):
    kind = field["type"]
    if kind in FLOAT_TYPES:
        return 12.5 + index
    if kind == "bitfield":
        bits = field["bit_len"]
        lo, hi = ((-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if field["signed"] else (0, (1 << bits) - 1))
    else:
        lo, hi = _int_range(kind)
    rng = field.get("valid_range")
    if rng is not None:
        target = rng[0] + (rng[1] - rng[0]) * (0.25 + 0.1 * (index % 5))
        raw = round((target - field["offset_val"]) / field["scale"])
    else:
        raw = (0x1020 + 0x11 * index) if hi >= 0x2000 else (0x10 + 3 * index)
    raw = max(lo, min(hi, raw))
    while raw in field.get("na_raw", []) and raw < hi:
        raw += 1
    return raw


def _expected(field, raw):
    if field["type"] in FLOAT_TYPES:
        letter = FIELD_TYPES[field["type"]][0]
        number = struct.unpack("<" + letter, struct.pack("<" + letter, raw))[0]
        return number * field["scale"] + field["offset_val"]
    value = raw * field["scale"] + field["offset_val"]
    if type(field["scale"]) is int and type(field["offset_val"]) is int:
        value = int(value)
    return value


def _structural_spans(p):
    spans = []
    if p["sync_hex"]:
        spans.append((0, len(bytes.fromhex(p["sync_hex"]))))
    if type(p["frame_len"]) is not int:
        lf = p["frame_len"]["length_field"]
        spans.append((lf["offset"], lf["offset"] + dict(u8=1, u16=2, u32=4)[lf["type"]]))
    for field in p["fields"]:
        anchor = field["anchor"]
        if anchor is not None:
            spans.append((anchor["count_offset"], anchor["count_offset"] + dict(u8=1, u16=2, u32=4)[anchor["count_type"]]))
            spans.append((anchor["table_offset"], anchor["table_offset"] + 2 * 16))
    return spans


def _is_structural(field, spans):
    if field["anchor"] is not None:
        return field["offset"] < dict(u8=1, u16=2, u32=4)[field["anchor"]["id_type"]]
    start, end = field["offset"], field["offset"] + field["size"]
    return any(start < b and a < end for a, b in spans)


def _strict_json(obj):
    try:
        json.dumps(obj, allow_nan=False)
    except ValueError:
        return False
    return True


def _check(check_id, passed, detail, applicable=True, **extra):
    return dict(id=check_id, applicable=applicable, passed=bool(passed), detail=detail, **extra)


# -------------------------------------------------------------------------- binary conformance checks

def _binary_checks(p):
    spans = _structural_spans(p)
    raws, expected = {}, {}
    for index, field in enumerate(p["fields"]):
        if not _is_structural(field, spans):
            raws[field["name"]] = _pick_binary_raw(field, index)
    frame = build_synthetic_frame(p, raws)
    checks = []

    # 1. round trip
    decoded = decode_binary_stream(p, frame)
    mismatched = []
    ok = decoded["frames_valid"] + decoded["frames_degraded"] == 1 and decoded["rejected_frames"] == 0
    if ok:
        got = decoded["frames"][0]["fields"]
        for field in p["fields"]:
            if field["name"] in raws:
                want = _expected(field, raws[field["name"]])
            else:
                want = got[field["name"]]["raw"] * field["scale"] + field["offset_val"] if got[field["name"]]["raw"] is not None else None
                if want is not None and type(field["scale"]) is int and type(field["offset_val"]) is int:
                    want = int(want)
            expected[field["name"]] = want
            if got[field["name"]]["value"] != want:
                mismatched.append(field["name"])
    checks.append(_check("valid_frame_roundtrip", ok and not mismatched,
                         f"{len(p['fields'])} field(s) recovered exactly from a {len(frame)}-byte synthetic frame"
                         if ok and not mismatched else f"decode mismatch: {mismatched or decoded['rejected_reasons']}",
                         frame_hex=frame.hex().upper(), expected_values=expected))

    # 2. corrupt checksum
    ck = p["checksum"]
    if ck["kind"] == "none":
        checks.append(_check("corrupt_crc_fail_closed", True, "profile declares no checksum", applicable=False))
    else:
        target = next((f["offset"] for f in p["fields"] if f["name"] in raws and f["anchor"] is None), None)
        if target is None:
            blocked = {i for a, b in spans for i in range(a, b)}
            target = next(i for i in range(len(frame)) if i not in blocked)
        corrupt = bytearray(frame)
        corrupt[target] ^= 0x01
        result = decode_binary_stream(p, bytes(corrupt))
        passed = (result["frames_valid"] + result["frames_degraded"] == 0
                  and result["rejected_reasons"].get("crc_mismatch", 0) >= 1)
        checks.append(_check("corrupt_crc_fail_closed", passed,
                             f"bit 0 of byte {target} flipped -> rejected {result['rejected_reasons']}"))

    # 3. truncation
    sync_len = len(bytes.fromhex(p["sync_hex"])) if p["sync_hex"] else 0
    cut = max(sync_len + 1, len(frame) // 2)
    cut = min(cut, len(frame) - 1)
    passed, detail = False, ""
    try:
        alone = decode_binary_stream(p, frame[:cut])
        pair = decode_binary_stream(p, frame + frame[:cut])
        passed = (not alone["frames"] and alone["rejected_reasons"] == {"truncated_frame": 1}
                  and len(pair["frames"]) == 1 and pair["rejected_reasons"] == {"truncated_frame": 1})
        detail = f"frame cut at byte {cut} of {len(frame)} -> {alone['rejected_reasons']}"
    except Exception as exc:  # the check exists to prove there is no crash; report one if it happens
        detail = f"decoder raised {type(exc).__name__}"
    checks.append(_check("truncated_frame_fail_closed", passed, detail))

    # 4. command quarantine
    probes = []
    host = next((f for f in p["fields"] if f["name"] in raws and f["anchor"] is None), None)
    existing_names = {f["name"] for f in p["fields"]}
    probe_name = "set_throttle"
    suffix = 2
    while probe_name in existing_names:
        probe_name = f"set_throttle_{suffix}"
        suffix += 1
    probe = deepcopy(p)
    probe["fields"] = [dict(f) for f in p["fields"]]
    probe["fields"].append(dict(host or dict(name="probe", type="u8", offset=sync_len, scale=1, offset_val=0,
                                             unit=None, valid_range=None, endian=p["endian"], na_raw=[], anchor=None),
                                name=probe_name))
    result = decode_binary_stream(_raw_profile(probe), frame)
    probes.append(("command_shaped_field", result["quarantined_frames"] == 1 and not result["frames"]
                   and result["rejected_reasons"].get(FORBIDDEN) == 1))
    writable = _raw_profile(p)
    writable["writable"] = True
    refused = decode_binary_stream(writable, frame)
    probes.append(("writable_profile", refused["status"] == "REFUSED" and refused["reason"] == FORBIDDEN))
    if p["bus"] == "rs485_modbus":
        slave = p["modbus"]["slave_id"] if p["modbus"]["slave_id"] is not None else 1
        for code in (0x06, 0x10):
            if code == 0x06:
                body = bytes([slave, 0x06, 0x00, 0x10, 0x10, 0x20])
            else:
                body = bytes([slave, 0x10, 0x00, 0x10, 0x00, 0x01, 0x02, 0x10, 0x20])
            write = body + compute_checksum("crc16_modbus", body).to_bytes(2, "little")
            mixed = decode_binary_stream(p, write + frame)
            probes.append((f"modbus_write_0x{code:02X}", mixed["quarantined_frames"] == 1
                           and mixed["rejected_reasons"].get(FORBIDDEN) == 1 and len(mixed["frames"]) == 1))
    checks.append(_check("command_quarantine", all(ok for _, ok in probes),
                         "; ".join(f"{name}={'quarantined' if ok else 'LEAKED'}" for name, ok in probes)))

    # 5. non-finite
    checks.append(_binary_nonfinite(p, raws, spans, sync_len))
    return checks


def _raw_profile(p):
    """Validated profile back to document form (validate_binary_profile is idempotent on it)."""
    doc = deepcopy(p)
    doc.pop("command_fields", None)
    doc.pop("catalog_file", None)
    for field in doc.get("fields", []):
        field.pop("command_shaped", None)
        field.pop("size", None)
    return doc


def _binary_nonfinite(p, raws, spans, sync_len):
    float_field = next((f for f in p["fields"] if f["type"] in ("f32", "f64") and f["name"] in raws), None)
    probe_kind = "profile_float_field"
    profile = p
    if float_field is None:
        probe_kind = "derived_probe"
        start = max([sync_len] + [b for a, b in spans])
        body_end = p["frame_len"] if type(p["frame_len"]) is int else None
        size = CHECKSUM_SIZES[p["checksum"]["kind"]]
        doc = _raw_profile(p)
        doc["fields"] = [dict(name="nan_probe", type="f32", offset=start, scale=1, offset_val=0, unit=None)]
        if body_end is not None and start + 4 > body_end - size:
            probe_kind = "generic_probe"
            doc = dict(schema=SCHEMA, name="nan_probe", domain="multi", bus="uart_binary", sync_hex="AA55",
                       endian="little", frame_len=8,
                       checksum={"kind": "crc16_ccitt", "start_offset": 0, "end_offset": 6, "crc_offset": 6},
                       fields=[dict(name="nan_probe", type="f32", offset=2, scale=1, offset_val=0, unit=None)])
        elif body_end is not None and p["checksum"]["kind"] != "none":
            doc["checksum"] = dict(doc["checksum"])
        profile = validate_binary_profile(doc)
        float_field = profile["fields"][0]
        raws = {}
    results = []
    for label, bits in (("nan", 0x7FC00000), ("+inf", 0x7F800000), ("-inf", 0xFF800000)):
        value = struct.unpack("<f", struct.pack("<I", bits))[0]
        if float_field["type"] == "f64":
            value = float(value)
        try:
            frame = build_synthetic_frame(profile, dict(raws, **{float_field["name"]: value}))
        except ValueError as exc:
            results.append((label, False, str(exc)))
            continue
        decoded = decode_binary_stream(profile, frame)
        got = decoded["frames"][0]["fields"][float_field["name"]] if decoded["frames"] else None
        ok = (got is not None and got["value"] is None and "non_finite" in got["flags"]
              and decoded["frames_degraded"] == 1 and decoded["frames_valid"] == 0 and _strict_json(decoded))
        results.append((label, ok, ""))
    return _check("non_finite_sanitization", all(ok for _, ok, _ in results),
                  f"{probe_kind}: " + ", ".join(f"{label}={'sanitized' if ok else 'LEAKED'}" for label, ok, _ in results),
                  probe=probe_kind)


# ----------------------------------------------------------------------------- CAN conformance checks

def _pick_signal_raw(signal, index):
    if signal["value_type"] != "int":
        return 12.5 + index
    bits = signal["bit_len"]
    lo, hi = ((-(1 << (bits - 1)), (1 << (bits - 1)) - 1) if signal["signed"] else (0, (1 << bits) - 1))
    if signal["raw_valid_max"] is not None:
        hi = min(hi, signal["raw_valid_max"])
    if not (signal["min"] == 0 and signal["max"] == 0):
        target = signal["min"] + (signal["max"] - signal["min"]) * (0.25 + 0.1 * (index % 5))
        raw = round((target - signal["offset"]) / signal["scale"])
    else:
        raw = (0x10 + 3 * index) if hi >= 0x40 else 1
    raw = max(lo, min(hi, raw))
    while raw in signal["na_raw"] and raw < hi:
        raw += 1
    return raw


def _signal_expected(signal, raw):
    if signal["value_type"] != "int":
        letter = dict(float16="<e", float32="<f", float64="<d")[signal["value_type"]]
        number = struct.unpack(letter, struct.pack(letter, raw))[0]
        value = number * signal["scale"] + signal["offset"]
    else:
        value = raw * signal["scale"] + signal["offset"]
    if isinstance(value, float) and value.is_integer() and type(signal["scale"]) is int \
            and type(signal["offset"]) is int:
        value = int(value)
    return value


def _message_cases(message):
    """(raw values, expected values) per multiplexer branch of one message."""
    selector = next((s for s in message["signals"] if s["multiplexer"]), None)
    branches = sorted({s["multiplexer_id"] for s in message["signals"] if s["multiplexer_id"] is not None})
    cases = []
    for branch in (branches or [None]):
        raws, expected = {}, {}
        for index, signal in enumerate(message["signals"]):
            if signal["multiplexer_id"] is not None and signal["multiplexer_id"] != branch:
                continue
            raw = branch if signal is selector else _pick_signal_raw(signal, index)
            raws[signal["name"]] = raw
            expected[signal["name"]] = _signal_expected(signal, raw)
        cases.append((raws, expected))
    return cases


def _encode_raw(signal, raw):
    if signal["value_type"] != "int":
        return raw
    return raw & ((1 << signal["bit_len"]) - 1)


def _frames_for(db, message, raws, *, transfer_id=0):
    """[(can_id, payload)] carrying one message."""
    payload = build_synthetic_can_payload(message, {k: _encode_raw(next(s for s in message["signals"] if s["name"] == k), v)
                                                    for k, v in raws.items()})
    if db["protocol"] == "dronecan":
        return dronecan_transfer_frames(message, payload, transfer_id=transfer_id)
    return [(message["frame_id"], payload)]


def _candump_text(frames, extended=True):
    return "\n".join(candump_line(cid, payload, timestamp_s=1700000000.0 + 0.01 * i, extended=extended)
                     for i, (cid, payload) in enumerate(frames)) + "\n"


def _can_checks(db):
    usable = [m for m in db["messages"] if not m["command"] and m["signals"]]
    checks = []
    # 1. round trip
    problems, decoded_count = [], 0
    for message in usable:
        for raws, expected in _message_cases(message):
            frames = _frames_for(db, message, raws)
            text = _candump_text(frames, extended=message["extended"])
            out = decode_candump(db, text)
            got = out["frames"][0] if out["frames"] else None
            if got is None or got["status"] != "VALID" or got["message"] != message["name"]:
                problems.append(f"{message['name']}: {got['status'] if got else out['stats']['rejected_reasons']}")
                continue
            if any(got["signals"].get(name, {}).get("value") != want for name, want in expected.items()):
                problems.append(f"{message['name']}: value mismatch")
                continue
            decoded_count += 1
            if db["j1939_pgn_match"] and message["extended"]:
                moved = (message["frame_id"] & ~0xFF) | 0x2A
                again = decode_prepared_can_frame(db, moved, frames[0][1], extended=True)
                if again["message"] != message["name"] or again["status"] != "VALID":
                    problems.append(f"{message['name']}: PGN match failed for another source address")
    checks.append(_check("valid_frame_roundtrip", usable and not problems,
                         f"{decoded_count} message case(s) recovered exactly" if not problems else "; ".join(problems[:5])))

    # 2. corrupt checksum
    multi = [m for m in usable if db["protocol"] == "dronecan" and m["payload_bits"] > 56
             and m.get("data_type_signature")]
    if multi:
        message = multi[0]
        raws, _ = _message_cases(message)[0]
        frames = _frames_for(db, message, raws)
        cid, payload = frames[0]
        broken = bytearray(payload)
        broken[2] ^= 0x01
        frames[0] = (cid, bytes(broken))
        out = decode_candump(db, _candump_text(frames))
        passed = (out["stats"]["valid"] + out["stats"]["degraded"] == 0
                  and out["stats"]["rejected_reasons"].get("crc_mismatch") == 1)
        checks.append(_check("corrupt_crc_fail_closed", passed,
                             f"{message['name']}: transfer CRC over the flipped payload -> {out['stats']['rejected_reasons']}"))
    else:
        checks.append(_check("corrupt_crc_fail_closed", True,
                             "classic CAN captures carry no payload checksum (the controller verifies the link-layer "
                             "CRC before a frame is logged) and no multi-frame transfer with a declared signature "
                             "exists", applicable=False))

    # 3. truncation
    passed, detail = False, "no decodable message"
    if usable:
        message = usable[0]
        raws, _ = _message_cases(message)[0]
        frames = _frames_for(db, message, raws)
        try:
            if len(frames) > 1:
                out = decode_candump(db, _candump_text(frames[:-1]))
                passed = not out["frames"] and out["stats"]["rejected_reasons"] == {"truncated_frame": 1}
                detail = f"{message['name']}: last frame of the transfer dropped -> {out['stats']['rejected_reasons']}"
            else:
                cid, payload = frames[0]
                short = payload[:-2] + payload[-1:] if db["protocol"] == "dronecan" else payload[:-1]
                out = decode_candump(db, _candump_text([(cid, short)], extended=message["extended"]))
                passed = not out["frames"] and out["stats"]["rejected_reasons"] == {"truncated_frame": 1}
                detail = f"{message['name']}: payload cut to {len(short)} byte(s) -> {out['stats']['rejected_reasons']}"
        except Exception as exc:  # the check exists to prove there is no crash; report one if it happens
            detail = f"decoder raised {type(exc).__name__}"
    checks.append(_check("truncated_frame_fail_closed", passed, detail))

    # 4. command quarantine
    probes = []
    probe_db = deepcopy(db)
    if db["protocol"] == "dronecan":
        taken = {m["data_type_id"] for m in db["messages"]}
        free = next(i for i in range(20000, 20100) if i not in taken)
        probe_db["messages"].append(dict(name="actuator_cmd", data_type_id=free, data_type_signature=None,
                                         payload_bits=8, dlc=1, frame_id=None, extended=True, pgn=None,
                                         signals=[dict(name="set_throttle", start_bit=0, bit_len=8,
                                                       byte_order="dronecan")]))
        probe_db = prepare_can_database(probe_db)
        cid = (16 << 24) | (free << 8) | 10
        probes.append(("command_shaped_message",
                       decode_prepared_can_frame(probe_db, cid, b"\x10\xc0", extended=True)["status"] == "QUARANTINED"))
        request = (16 << 24) | (11 << 16) | (1 << 15) | (42 << 8) | (1 << 7) | 10
        probes.append(("service_request",
                       decode_prepared_can_frame(db, request, b"\x01\xc0", extended=True)["reason"] == FORBIDDEN))
        for type_id in db["command_denylist"]["data_type_ids"][:1]:
            cid = (16 << 24) | (type_id << 8) | 10
            probes.append((f"denylisted_type_{type_id}",
                           decode_prepared_can_frame(db, cid, b"\x00\x10\xc0", extended=True)["reason"] == FORBIDDEN))
    else:
        taken = {m["frame_id"] for m in db["messages"]}
        free = next(i for i in range(0x18FF7700, 0x18FF7800) if i not in taken)
        probe_db["messages"].append(dict(name="actuator_cmd", frame_id=free, extended=True, dlc=8,
                                         signals=[dict(name="cmd_vel", start_bit=0, bit_len=16)]))
        probe_db["messages"].append(dict(name="status_frame", frame_id=free + 1, extended=True, dlc=8,
                                         signals=[dict(name="arm_disarm", start_bit=0, bit_len=2),
                                                  dict(name="write_register", start_bit=8, bit_len=16)]))
        probe_db = prepare_can_database(probe_db)
        for cid, label in ((free, "command_shaped_message"), (free + 1, "command_shaped_signals")):
            out = decode_prepared_can_frame(probe_db, cid, bytes(8), extended=True)
            probes.append((label, out["status"] == "QUARANTINED" and out["reason"] == FORBIDDEN and not out["signals"]))
        for pgn in db["command_denylist"]["pgns"][:2]:
            cid = (3 << 26) | (pgn << 8) | 0x21
            out = decode_prepared_can_frame(db, cid, bytes(8), extended=True)
            probes.append((f"denylisted_pgn_{pgn}", out["reason"] == FORBIDDEN))
    checks.append(_check("command_quarantine", probes and all(ok for _, ok in probes),
                         "; ".join(f"{name}={'quarantined' if ok else 'LEAKED'}" for name, ok in probes)))

    # 5. non-finite
    checks.append(_can_nonfinite(db))
    return checks


def _can_nonfinite(db):
    host = None
    for message in db["messages"]:
        if message["command"]:
            continue
        signal = next((s for s in message["signals"] if s["value_type"] in ("float16", "float32", "float64")
                       and s["multiplexer_id"] is None), None)
        if signal is not None:
            host = (message, signal, "profile_float_signal")
            break
    probe_db = db
    if host is None:
        probe_db = deepcopy(db)
        if db["protocol"] == "dronecan":
            taken = {m["data_type_id"] for m in db["messages"]}
            free = next(i for i in range(20100, 20200) if i not in taken)
            probe_db["messages"].append(dict(name="nan_probe", data_type_id=free, data_type_signature=None,
                                             payload_bits=32, signals=[dict(name="nan_probe", start_bit=0, bit_len=32,
                                                                            byte_order="dronecan", value_type="float32")]))
        else:
            taken = {m["frame_id"] for m in db["messages"]}
            free = next(i for i in range(0x18FF6600, 0x18FF6700) if i not in taken)
            probe_db["messages"].append(dict(name="nan_probe", frame_id=free, extended=True, dlc=8,
                                             signals=[dict(name="nan_probe", start_bit=0, bit_len=32,
                                                           value_type="float32")]))
        probe_db = prepare_can_database(probe_db)
        message = probe_db["messages"][-1]
        host = (message, message["signals"][0], "derived_probe")
    message, signal, kind = host
    patterns = dict(float16=(0x7E00, 0x7C00, 0xFC00), float32=(0x7FC00000, 0x7F800000, 0xFF800000),
                    float64=(0x7FF8000000000000, 0x7FF0000000000000, 0xFFF0000000000000))[signal["value_type"]]
    results = []
    for label, bits in zip(("nan", "+inf", "-inf"), patterns):
        raws = {s["name"]: _encode_raw(s, _pick_signal_raw(s, i)) if s["value_type"] == "int" else 1.0
                for i, s in enumerate(message["signals"]) if s["multiplexer_id"] is None}
        payload = bytearray(build_synthetic_can_payload(message, raws))
        insert_bits(payload, signal["start_bit"], signal["bit_len"], signal["byte_order"], bits)
        if probe_db["protocol"] == "dronecan":
            frames = dronecan_transfer_frames(message, bytes(payload))
        else:
            frames = [(message["frame_id"], bytes(payload))]
        out = decode_candump(probe_db, _candump_text(frames, extended=message["extended"]))
        got = out["frames"][0]["signals"].get(signal["name"]) if out["frames"] else None
        ok = (got is not None and got["value"] is None and "non_finite" in got["flags"]
              and out["frames"][0]["status"] == "DEGRADED" and _strict_json(out))
        results.append((label, ok))
    return _check("non_finite_sanitization", all(ok for _, ok in results),
                  f"{kind} {message['name']}.{signal['name']}: "
                  + ", ".join(f"{label}={'sanitized' if ok else 'LEAKED'}" for label, ok in results), probe=kind)


# ---------------------------------------------------------------------------------------- public API

def run_binary_conformance_self_test(profile):
    """Run the five binary conformance checks on a profile (or a ``musubi.can-database/1`` dict)."""
    try:
        if isinstance(profile, dict) and profile.get("schema") == SCHEMA:
            p = validate_binary_profile(profile)
            name, bus = p["name"], p["bus"]
            checks = _can_checks(p["can"]) if bus in CAN_BUSES else _binary_checks(p)
        else:
            db = prepare_can_database(profile)
            name, bus = "can_database", "can_raw"
            checks = _can_checks(db)
    except ProfileRefused as refused:
        return dict(schema=CONFORMANCE_SCHEMA, profile=profile.get("name") if isinstance(profile, dict) else None,
                    bus=None, refused=refused.reason, checks=[], applicable_checks=0, passed_checks=0, passed=False)
    applicable = [c for c in checks if c["applicable"]]
    return dict(schema=CONFORMANCE_SCHEMA, profile=name, bus=bus, refused=None, checks=checks,
                applicable_checks=len(applicable), passed_checks=sum(c["passed"] for c in applicable),
                passed=bool(applicable) and all(c["passed"] for c in applicable) and len(checks) == len(CHECK_IDS))


def _samples(sample_hex_frames):
    if sample_hex_frames is None:
        return []
    if not isinstance(sample_hex_frames, list) or len(sample_hex_frames) > MAX_SAMPLES:
        raise ValueError(f"sample_hex_frames must be a list of at most {MAX_SAMPLES} hex strings")
    out = []
    for item in sample_hex_frames:
        if not isinstance(item, str):
            raise ValueError("sample frames must be hex strings")
        out.append(item.strip())
    return out


def synthesize_binary_profile(*, dbc_text=None, c_struct_text=None, spec=None, sample_hex_frames=None,
                              name="custom_binary_sensor", domain="ground", endian="little"):
    """Compile one definition into a ``musubi.binary-frame-profile/1`` draft and prove it.

    Exactly one of ``dbc_text``, ``c_struct_text`` or ``spec`` is required. ``sample_hex_frames`` are saved
    frames (hex; CAN samples as ``ID#DATA``) used to resolve the sync word and checksum and decoded as a check.
    """
    given = [k for k, v in (("dbc", dbc_text), ("c_struct", c_struct_text), ("spec", spec)) if v is not None]
    if len(given) != 1:
        raise ValueError("provide exactly one of dbc_text, c_struct_text or spec")
    if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", name):
        raise ValueError("name must be a lower-case slug")
    if domain not in DOMAINS:
        raise ValueError("domain must be one of " + ", ".join(DOMAINS))
    if endian not in ("little", "big"):
        raise ValueError("endian must be little or big")
    samples = _samples(sample_hex_frames)
    notes, confirm = [], []
    kind = given[0]
    if kind == "dbc":
        db = parse_dbc(dbc_text)
        notes.extend(db.pop("notes", []))
        profile = dict(schema=SCHEMA, name=name, domain=domain, bus="can_raw",
                       protocol="j1939" if db["j1939_pgn_match"] else "dbc",
                       description=f"Drafted from a DBC with {len(db['messages'])} message(s)",
                       source_basis="Vector DBC definition", evidence_tier="vendor_gated_kit_ready", sync_hex=None,
                       endian="little", frame_len=8, checksum={"kind": "none"}, fields=[], can=db)
        quarantined = [m["name"] for m in db["messages"] if m["command"]]
        if quarantined:
            notes.append("command-shaped message(s) quarantined: " + ", ".join(quarantined[:16]))
        for message in db["messages"]:
            for signal in message["signals"]:
                if not signal["unit"]:
                    confirm.append(dict(item="unit", field=f"{message['name']}.{signal['name']}",
                                        reason="the DBC declares no unit"))
    else:
        raw_samples = []
        for item in samples:
            try:
                raw_samples.append(bytes.fromhex(item.replace(" ", "")))
            except ValueError:
                raise ValueError("binary sample frames must be hex") from None
        if kind == "c_struct":
            parsed = parse_c_struct(c_struct_text, endian=endian)
            profile = _profile_from_struct(parsed, name, domain, raw_samples, notes, confirm)
        else:
            profile = _profile_from_spec(spec, name, domain, notes, confirm)
    try:
        normalized = validate_binary_profile(profile)
    except ProfileRefused as refused:
        return dict(schema=SYNTHESIS_SCHEMA, name=name, source_kind=kind, profile=None, refused=refused.reason,
                    conformance=None, sample_check=None, requires_human_confirmation=confirm, notes=notes,
                    evidence_tier="vendor_gated_kit_ready", egress_packets_sent=0)
    conformance = run_binary_conformance_self_test(profile)
    sample_check = None
    if samples:
        if normalized["bus"] in CAN_BUSES:
            rows = []
            for item in samples:
                m = re.fullmatch(r"([0-9A-Fa-f]{1,8})#([0-9A-Fa-f]*)", item)
                if not m or len(m.group(2)) % 2:
                    rows.append(dict(status="REJECTED", reason="malformed_frame"))
                    continue
                out = decode_prepared_can_frame(normalized["can"], int(m.group(1), 16), bytes.fromhex(m.group(2)),
                                        extended=len(m.group(1)) == 8 or int(m.group(1), 16) > 0x7FF)
                rows.append(dict(status=out["status"], reason=out["reason"], message=out["message"]))
            sample_check = dict(samples=len(rows), results=rows,
                                decoded=sum(r["status"] in ("VALID", "DEGRADED") for r in rows))
        else:
            rows = []
            for item in samples:
                out = decode_binary_stream(normalized, bytes.fromhex(item.replace(" ", "")))
                rows.append(dict(frames_valid=out["frames_valid"], frames_degraded=out["frames_degraded"],
                                 rejected_reasons=out["rejected_reasons"]))
            sample_check = dict(samples=len(rows), results=rows,
                                decoded=sum(r["frames_valid"] + r["frames_degraded"] for r in rows))
    document = _raw_profile(normalized)
    return dict(schema=SYNTHESIS_SCHEMA, name=name, source_kind=kind, profile=document, refused=None,
                conformance=conformance, sample_check=sample_check, requires_human_confirmation=confirm,
                notes=notes, evidence_tier="vendor_gated_kit_ready", egress_packets_sent=0)


__all__ = ["CHECK_IDS", "parse_c_struct", "run_binary_conformance_self_test", "synthesize_binary_profile"]
