"""Saved TM only. Mission profile requires trailing CRC-16/CCITT-FALSE.
Explicit secondary time layouts: CUC 4+2, CDS 2+4, or single P-field.
No UTC correlation is inferred from a time code.
"""

import binascii
import csv
import io
import json
import struct

from .atlas import check_profile
from .binary_bus import FIELD_TYPES, SCHEMA, validate_binary_profile
from .binary_synthesizer import run_binary_conformance_self_test
from .sidecar import (
    SidecarBuffer,
    make_artifact_ref,
    make_observation_extension,
    sha256_digest,
)
from .synthesizer import conformance_self_test


class ForbiddenCommandFrameError(ValueError):
    """Command input cannot enter a telemetry stream."""


class SidecarWriter(SidecarBuffer):
    def record(self, packet, header):
        return self.emit_line(
            make_observation_extension(
                namespace="space.sat",
                semantic_id="ccsds.packet",
                source_id=f"apid-{header['apid']}",
                sensor_location="onboard",
                raw_artifacts=[make_artifact_ref(sha256_digest(packet))],
                event_time_ns=header["time_ns"] or 0,
                clock_basis="unknown",
                quality_status="suspect",
                quality_flags=["clock_skew"],
                value_kind="text",
                value=json.dumps(header, sort_keys=True),
            )
        )


def _time(data, layout):
    prefix = 0
    coarse = 4
    fine = 2
    days = 2
    sub = 0
    epoch = "unspecified"
    if layout == "P":
        if not data or data[0] & 128:
            raise ValueError("unsupported time prefix")
        p = data[0]
        prefix = 1
        data = data[1:]
        code = p >> 4
        if code in (1, 2):
            layout = "CUC"
            coarse = 1 + ((p >> 2) & 3)
            fine = p & 3
            epoch = "standard" if code == 1 else "agency"
        elif code == 4 and p & 3 != 3:
            layout = "CDS"
            days = 2 + ((p >> 2) & 1)
            sub = (p & 3) * 2
            epoch = "agency" if p & 8 else "standard"
        else:
            raise ValueError("unsupported time code")
    if layout not in {"CUC", "CDS"}:
        raise ValueError("declare secondary time format")
    width = coarse + fine if layout == "CUC" else days + 4 + sub
    if len(data) < width:
        raise ValueError("truncated time")

    def uint(b):
        return int.from_bytes(b, "big")

    if layout == "CUC":
        ns = uint(data[:width]) * 10**9 // 256**fine
    else:
        ms = uint(data[days : days + 4])
        fraction = uint(data[days + 4 : width])
        if ms >= 86401000 or fraction >= {0: 1, 2: 1000, 4: 10**9}[sub]:
            raise ValueError("invalid CDS")
        ns = (uint(data[:days]) * 86400000 + ms) * 10**6 + (
            fraction * 1000 if sub == 2 else fraction // 1000
        )
    return {
        "time_ns": ns,
        "time_format": layout,
        "epoch": epoch,
        "time_hex": data[:width].hex(),
    }, prefix + width


def decode_space_packet(packet, *, time_format=None, writer=None):
    if packet and packet[0] & 16:
        raise ForbiddenCommandFrameError("forbidden_command_frame")
    if len(packet) < 8:
        raise ValueError("truncated packet")
    first, seq, length = struct.unpack_from(">HHH", packet)
    if first >> 13 or len(packet) != 7 + length:
        raise ValueError("version or packet length")
    if binascii.crc_hqx(packet[:-2], 65535) != int.from_bytes(packet[-2:], "big"):
        raise ValueError("CRC mismatch")
    data = packet[6:-2]
    header = {
        "version": 0,
        "packet_type": 0,
        "secondary_header_flag": bool(first & 2048),
        "apid": first & 2047,
        "sequence_flags": seq >> 14,
        "packet_sequence_count": seq & 16383,
        "data_length": length,
        "time_ns": None,
        "reason_code": "clock-sclk-uncorrelated",
    }
    if header["secondary_header_flag"]:
        fields, n = _time(data, time_format)
        header.update(fields)
        data = data[n:]
    elif time_format is not None:
        raise ValueError("secondary header absent")
    line = (writer if writer is not None else SidecarWriter()).record(packet, header)
    return dict(header, payload_hex=data.hex(), sidecar=line)


def import_c2a_tlm(text):
    """One byte-aligned TLM layout per document. Offsets start at the payload."""
    text = text.lstrip("\ufeff \t\r\n")
    if text.startswith(("[", "{")):
        rows = json.loads(text)
        if isinstance(rows, dict):
            if set(rows) != {"fields"}:
                raise ValueError("expected telemetry fields")
            rows = rows["fields"]
    else:
        reader = csv.DictReader(io.StringIO(text))
        columns = [k.strip().lower() for k in reader.fieldnames or []]
        if len(columns) != len(set(columns)):
            raise ValueError("duplicate column")
        rows = list(reader)
    if not isinstance(rows, list) or not 1 <= len(rows) <= 256:
        raise ValueError("invalid telemetry table")
    fields = []
    binary = []
    used = set()
    endian = None
    for row in rows:
        if not isinstance(row, dict) or not all(isinstance(k, str) for k in row):
            raise ValueError("bad telemetry row")
        r = {k.strip().lower(): v for k, v in row.items()}
        if (
            r.get("writable") not in (None, False, "false", "0")
            or str(r.get("packet_type", "tm")).lower() not in ("tm", "tlm", "0")
            or any("cmd" in k or "command" in k for k in r)
        ):
            raise ForbiddenCommandFrameError("forbidden_command_frame")
        if any(
            k in r
            for k in (
                "bit_offset",
                "bit_length",
                "bit_size",
                "conversion",
                "polynomial",
            )
        ):
            raise ValueError("unsupported field packing or conversion")
        name = str(r.get("name", r.get("tlm_name", ""))).strip().lower()
        kind = (
            str(r.get("type", r.get("data_type", "")))
            .lower()
            .removesuffix("_t")
            .replace("uint", "u")
            .replace("int", "i")
        )
        kind = {
            "float": "f32",
            "double": "f64",
            "float32": "f32",
            "float64": "f64",
        }.get(kind, kind)
        if kind not in FIELD_TYPES:
            raise ValueError("unsupported telemetry type")
        start = int(
            str(r.get("offset", r.get("byte_offset", max(used, default=-1) + 1)))
        )
        span = set(range(start, start + FIELD_TYPES[kind][1]))
        if used & span or start < 0 or max(span) >= 4096:
            raise ValueError("invalid byte range")
        used.update(span)
        order = r.get("endian", "big")
        if endian is not None and endian != order:
            raise ValueError("mixed byte order")
        endian = order
        unit = r.get("unit") or "count"
        factor = float(r.get("scale", 1))
        bias = float(r.get("bias", 0))
        binary.append(
            {
                "name": name,
                "type": kind,
                "offset": start,
                "unit": unit,
                "scale": factor,
                "offset_val": bias,
            }
        )
        fields.append(
            {
                "source_field": name,
                "canonical_meaning": name,
                "source_unit": unit,
                "canonical_unit": unit,
                "scale": factor,
                "offset": bias,
                "basis": "reported",
                "sentinel_values": [],
            }
        )
    profile = {
        "schema": "musubi.profile/1",
        "profile_id": "c2a.tlm",
        "title": "C2A telemetry",
        "specification": "Declared payload byte layout",
        "domain": "space",
        "wire_family": "jsonl_telemetry",
        "evidence_tier": "vendor_gated_kit_ready",
        "clock_field": None,
        "clock_unit": "none",
        "fields": fields,
        "golden_sample": {f["name"]: 1 for f in binary},
    }
    check_profile(profile, synthesized=True)
    frame = {
        "schema": SCHEMA,
        "name": "c2a_tlm",
        "domain": "space",
        "bus": "uart_binary",
        "protocol": "c2a",
        "endian": endian,
        "frame_len": max(used) + 1,
        "fields": binary,
    }
    if validate_binary_profile(frame)["command_fields"]:
        raise ForbiddenCommandFrameError("forbidden_command_frame")
    report = conformance_self_test(profile, [profile["golden_sample"]])
    binary_report = run_binary_conformance_self_test(frame)
    if not report["passed"] or not binary_report["passed"]:
        raise ValueError("telemetry conformance failed")
    return {
        "atlas_profile": profile,
        "binary_profile": frame,
        "conformance": report,
        "binary_conformance": binary_report,
    }
