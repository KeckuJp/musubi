"""Declarative binary-frame and CAN-bus decoding for saved captures (read-only, egress=0).

The module turns bytes that were already recorded into reasoned observations. It never opens a CAN
interface, serial port or socket and holds no transmit path: frames that would command a device (Modbus
write functions, command-shaped CAN messages, DroneCAN service requests, profiles that declare
``writable``) are quarantined with the stable reason ``forbidden_command_frame`` and never decoded.

Three parts:

* ``parse_dbc`` / ``decode_can_frame`` / ``decode_candump``: a Vector ``.dbc`` subset (``BO_``, ``SG_``
  with Intel ``@1`` and Motorola ``@0`` bit order, signed/unsigned, multiplexing, ``SIG_VALTYPE_``,
  ``VAL_``), J1939 PGN matching, DroneCAN v0 single and multi-frame transfers, both ``candump`` text
  layouts and raw Linux SocketCAN ``struct can_frame`` records.
* ``decode_binary_stream``: a declarative ``musubi.binary-frame-profile/1`` engine for UART / RS-485 /
  UDP binary frames with sync words, length fields, checksums, offset-table anchors and typed fields.
* ``index_binary_sidecar``: an ArtifactRef-compatible summary of a large raw blob (LiDAR, sonar, video,
  MCAP) so observations refer to it by digest instead of copying it.

Integrity is fail-closed: a checksum mismatch, a truncated frame or a malformed record is counted under
``rejected_reasons`` and never emitted as a measurement; NaN and infinities become ``None`` with a
``non_finite`` flag, so every result serializes with ``json.dumps(..., allow_nan=False)``.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import struct
from typing import TypedDict
import zlib

from .sidecar import (
    NAMESPACE_BY_DOMAIN,
    SidecarBuffer,
    canonical_json_bytes,
    is_command_identifier,
    make_artifact_ref,
    make_episode_annotation,
    make_observation_extension,
    make_transformer_ref,
    sha256_digest,
    validate_digest,
)

SCHEMA = "musubi.binary-frame-profile/1"
CATALOG_SCHEMA = "musubi.binary-catalog/1"
CAN_DB_SCHEMA = "musubi.can-database/1"
DECODE_SCHEMA = "musubi.binary-decode/1"
CAN_DECODE_SCHEMA = "musubi.can-decode/1"
SIDECAR_SCHEMA = "musubi.binary-sidecar-index/1"
CATALOG_DIR = Path(__file__).with_name("binary_catalog")

MAX_INPUT_BYTES = 32 * 1024 * 1024
MAX_FRAME_LEN = 4096
MAX_FIELDS = 256
MAX_EMITTED = 100_000
MAX_UNKNOWN_IDS = 256
MAX_DBC_BYTES = 8 * 1024 * 1024
MAX_OPEN_TRANSFERS = 64
MAX_TRANSFER_BYTES = 1024

DOMAINS = ("air", "ground", "surface", "subsurface", "space", "multi")
BUSES = ("uart_binary", "rs485_modbus", "udp_binary", "can_raw", "dronecan")
CAN_BUSES = ("can_raw", "dronecan")
ENDIANS = ("little", "big")
CHECKSUM_SIZES = {"crc8": 1, "crc16_ccitt": 2, "crc16_modbus": 2, "crc32": 4, "fletcher16": 2, "xor8": 1,
                  "sum16": 2, "none": 0}
FIELD_TYPES = {"u8": ("B", 1), "i8": ("b", 1), "u16": ("H", 2), "i16": ("h", 2), "u32": ("I", 4),
               "i32": ("i", 4), "u64": ("Q", 8), "i64": ("q", 8), "f16": ("e", 2), "f32": ("f", 4),
               "f64": ("d", 8)}
INT_TYPES = ("u8", "i8", "u16", "i16", "u32", "i32", "u64", "i64")
FLOAT_TYPES = ("f16", "f32", "f64")
SLUG = re.compile(r"[a-z][a-z0-9_]{0,63}")
SIGNAL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")

FORBIDDEN = "forbidden_command_frame"
# Modbus function codes that change device state: write coil(s) / register(s), mask write, read-write.
MODBUS_WRITE_CODES = frozenset({0x05, 0x06, 0x0F, 0x10, 0x16, 0x17})
# Name tokens that make a message, signal or field command-shaped. Matching is on whole tokens after a
# camelCase split, so "offset", "reset_count" and "dataset" do not match "set".
COMMAND_TOKENS = frozenset({
    "cmd", "cmds", "command", "commands", "set", "setpoint", "setpoints", "write", "writes", "disarm",
    "actuate", "execute", "override", "engage", "takeoff", "request", "req",
})
COMMAND_PAIRS = frozenset({"arm_disarm", "arm_request", "set_mode", "do_arm"})


class BinaryFrameProfileV1(TypedDict, total=False):
    """Shape of a ``musubi.binary-frame-profile/1`` document (see ``validate_binary_profile``)."""

    schema: str
    name: str
    domain: str
    bus: str
    protocol: str
    description: str
    source_basis: str
    evidence_tier: str
    sync_hex: str | None
    endian: str
    frame_len: int | dict
    checksum: dict
    fields: list
    modbus: dict
    can: dict
    writable: bool


class ProfileRefused(ValueError):
    """A profile that must not be used by a read-only decoder; ``reason`` is a stable code."""

    def __init__(self, reason, detail):
        super().__init__(f"{reason}: {detail}")
        self.reason = reason
        self.detail = detail


# --------------------------------------------------------------------------------------------- helpers

def name_tokens(name):
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def is_command_shaped(name):
    """True for names such as ``cmd_vel``, ``set_throttle``, ``actuator_cmd``, ``arm_disarm``, ``WriteRegister``."""
    tokens = name_tokens(name)
    pairs = {"_".join(tokens[i:i + 2]) for i in range(len(tokens) - 1)}
    return bool(set(tokens) & COMMAND_TOKENS or pairs & COMMAND_PAIRS)


def finite_or_none(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def json_safe(obj):
    """Deep copy with every non-finite float replaced by None (strict-JSON output guard)."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: json_safe(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [json_safe(v) for v in obj]
    return obj


def _count(mapping, key, n=1):
    mapping[key] = mapping.get(key, 0) + n


def _as_bytes(data, what="input"):
    if isinstance(data, str):
        data = data.encode("utf-8")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"{what} must be bytes or str")
    data = bytes(data)
    if len(data) > MAX_INPUT_BYTES:
        raise ValueError(f"{what} exceeds 32 MiB")
    return data


# ------------------------------------------------------------------------------------------- checksums

def _crc8(data):
    crc = 0
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xFF if crc & 0x80 else (crc << 1) & 0xFF
    return crc


def crc16_ccitt(data, crc=0xFFFF):
    """CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF, no reflection, no final xor (check 0x29B1)."""
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def _crc16_modbus(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def _fletcher16(data):
    a = b = 0
    for byte in data:
        a = (a + byte) % 255
        b = (b + a) % 255
    return (b << 8) | a


def _xor8(data):
    value = 0
    for byte in data:
        value ^= byte
    return value


def compute_checksum(kind, data):
    """Checksum ``kind`` over ``data``.

    crc8 = CRC-8/SMBUS (poly 0x07, init 0, check 0xF4); crc16_ccitt = CRC-16/CCITT-FALSE (check 0x29B1);
    crc16_modbus = CRC-16/MODBUS (check 0x4B37); crc32 = ISO-HDLC / zlib (check 0xCBF43926);
    fletcher16 = (sum2 << 8) | sum1 modulo 255; xor8 = byte-wise xor; sum16 = byte sum modulo 65536
    (Teledyne RDI PD0 ensemble checksum); none = 0.
    """
    data = bytes(data)
    if kind == "crc8":
        return _crc8(data)
    if kind == "crc16_ccitt":
        return crc16_ccitt(data)
    if kind == "crc16_modbus":
        return _crc16_modbus(data)
    if kind == "crc32":
        return zlib.crc32(data) & 0xFFFFFFFF
    if kind == "fletcher16":
        return _fletcher16(data)
    if kind == "xor8":
        return _xor8(data)
    if kind == "sum16":
        return sum(data) & 0xFFFF
    if kind == "none":
        return 0
    raise ValueError(f"unsupported checksum kind {kind!r}")


def _crc64we(data, crc=0xFFFFFFFFFFFFFFFF):
    for byte in data:
        crc ^= byte << 56
        for _ in range(8):
            crc = ((crc << 1) ^ 0x42F0E1EBA9EA3693) & 0xFFFFFFFFFFFFFFFF if crc & (1 << 63) \
                else (crc << 1) & 0xFFFFFFFFFFFFFFFF
    return crc


def dronecan_signature(full_name, normalized_fields):
    """DroneCAN v0 data type signature: CRC-64-WE over the normalized DSDL definition of a type made only
    of primitive fields (``"saturated uint32 error_count"``-style lines, constants excluded)."""
    text = full_name + "\n" + "\n".join(normalized_fields)
    return _crc64we(text.encode()) ^ 0xFFFFFFFFFFFFFFFF


# ------------------------------------------------------------------------------------- bit extraction

def _sign(raw, bits):
    return raw - (1 << bits) if raw & (1 << (bits - 1)) else raw


def _motorola_positions(start_bit, bit_len):
    """Payload bit positions (byte * 8 + bit-in-byte) of a DBC ``@0`` signal, MSB first."""
    positions, pos = [], start_bit
    for _ in range(bit_len):
        positions.append(pos)
        pos = pos + 15 if pos % 8 == 0 else pos - 1
    return positions


def signal_fits(signal, payload_len):
    start, length, order = signal["start_bit"], signal["bit_len"], signal["byte_order"]
    if order == "big_endian":
        return all(0 <= p < payload_len * 8 for p in _motorola_positions(start, length))
    return 0 <= start and start + length <= payload_len * 8


def extract_bits(payload, start_bit, bit_len, byte_order):
    """Unsigned raw value of a bit field.

    ``little_endian`` = DBC Intel ``@1`` (start bit is the LSB, bits counted LSB-first per byte).
    ``big_endian`` = DBC Motorola ``@0`` (start bit is the MSB in sawtooth numbering).
    ``dronecan`` = DroneCAN/UAVCAN v0 bit stream (offset from the MSB of byte 0, multi-byte values little-endian,
    a partial last byte right-aligned, as libcanard ``canardDecodeScalar``).
    """
    payload = bytes(payload)
    if byte_order == "little_endian":
        return (int.from_bytes(payload, "little") >> start_bit) & ((1 << bit_len) - 1)
    if byte_order == "big_endian":
        raw = 0
        for pos in _motorola_positions(start_bit, bit_len):
            raw = (raw << 1) | ((payload[pos // 8] >> (pos % 8)) & 1)
        return raw
    if byte_order == "dronecan":
        stream = int.from_bytes(payload, "big")
        total = len(payload) * 8
        chunk = (stream >> (total - start_bit - bit_len)) & ((1 << bit_len) - 1)
        nbytes = (bit_len + 7) // 8
        storage = bytearray((chunk << (nbytes * 8 - bit_len)).to_bytes(nbytes, "big"))
        if bit_len % 8:
            storage[-1] >>= 8 - bit_len % 8
        return int.from_bytes(storage, "little")
    raise ValueError(f"unsupported byte order {byte_order!r}")


def insert_bits(payload, start_bit, bit_len, byte_order, raw):
    """Inverse of ``extract_bits`` on a bytearray (used only to build in-memory synthetic fixtures)."""
    raw &= (1 << bit_len) - 1
    if byte_order == "little_endian":
        value = int.from_bytes(payload, "little")
        mask = ((1 << bit_len) - 1) << start_bit
        value = (value & ~mask) | (raw << start_bit)
        payload[:] = value.to_bytes(len(payload), "little")
    elif byte_order == "big_endian":
        for i, pos in enumerate(_motorola_positions(start_bit, bit_len)):
            bit = (raw >> (bit_len - 1 - i)) & 1
            payload[pos // 8] = (payload[pos // 8] & ~(1 << (pos % 8))) | (bit << (pos % 8))
    elif byte_order == "dronecan":
        nbytes = (bit_len + 7) // 8
        storage = bytearray(raw.to_bytes(nbytes, "little"))
        if bit_len % 8:
            storage[-1] = (storage[-1] << (8 - bit_len % 8)) & 0xFF
        chunk = int.from_bytes(storage, "big") >> (nbytes * 8 - bit_len)
        total = len(payload) * 8
        shift = total - start_bit - bit_len
        value = int.from_bytes(payload, "big")
        value = (value & ~(((1 << bit_len) - 1) << shift)) | (chunk << shift)
        payload[:] = value.to_bytes(len(payload), "big")
    else:
        raise ValueError(f"unsupported byte order {byte_order!r}")


def _float_from_bits(raw, value_type):
    if value_type == "float16":
        return struct.unpack("<e", raw.to_bytes(2, "little"))[0]
    if value_type == "float32":
        return struct.unpack("<f", raw.to_bytes(4, "little"))[0]
    return struct.unpack("<d", raw.to_bytes(8, "little"))[0]


# ------------------------------------------------------------------------------------------ DBC parser

_BO = re.compile(r"^BO_\s+(\d+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:\s*(\d+)\s+(\S+)")
_SG = re.compile(
    r"^SG_\s+([A-Za-z_][A-Za-z0-9_]*)\s*(M|m\d+M?)?\s*:\s*(\d+)\|(\d+)@([01])([+-])\s*"
    r"\(\s*([^,\s]+)\s*,\s*([^)\s]+)\s*\)\s*\[\s*([^|\s]+)\s*\|\s*([^\]\s]+)\s*\]\s*\"([^\"]*)\"\s*(.*)$")
_VALTYPE = re.compile(r"^SIG_VALTYPE_\s+(\d+)\s+([A-Za-z_][A-Za-z0-9_]*)\s*:?\s*([012])\s*;")
_VAL = re.compile(r"^VAL_\s+(\d+)\s+([A-Za-z_][A-Za-z0-9_]*)\s+(.*);\s*$")
_VAL_ITEM = re.compile(r"(-?\d+)\s+\"([^\"]*)\"")
_COMMENT = re.compile(r"CM_\s[^\"]*\"(?:[^\"\\]|\\.)*\"\s*;", re.S)
_J1939 = re.compile(r"BA_\s+\"ProtocolType\"\s+\"J1939\"\s*;")


def j1939_pgn(can_id):
    """PGN of a 29-bit J1939 / NMEA 2000 identifier: ``(id >> 8) & 0x3FFFF``, with the PDU1 destination
    byte cleared (PF < 240 carries a destination address, not part of the PGN)."""
    pgn = (can_id >> 8) & 0x3FFFF
    if ((pgn >> 8) & 0xFF) < 240:
        pgn &= 0x3FF00
    return pgn


def _signal(name, start, length, order, signed, scale, offset, lo, hi, unit, receivers=(), *,
            multiplexer=False, multiplexer_id=None, value_type="int", raw_valid_max=None, na_raw=(),
            choices=None):
    return dict(name=name, start_bit=start, bit_len=length, byte_order=order, signed=signed, scale=scale,
                offset=offset, min=lo, max=hi, unit=unit, receivers=list(receivers), multiplexer=multiplexer,
                multiplexer_id=multiplexer_id, value_type=value_type, raw_valid_max=raw_valid_max,
                na_raw=list(na_raw), choices=choices, command_shaped=is_command_shaped(name))


def _number(text, what):
    try:
        value = float(text)
    except ValueError:
        raise ValueError(f"invalid {what} {text!r}") from None
    if not math.isfinite(value):
        raise ValueError(f"non-finite {what}")
    return int(value) if value.is_integer() and "." not in text and "e" not in text.lower() else value


def parse_dbc(text, *, j1939_pgn_match=None):
    """Parse a Vector ``.dbc`` text into a ``musubi.can-database/1`` dict.

    Supported: ``BO_``, ``SG_`` (``M`` / ``m<k>`` multiplexing, ``@0``/``@1``, ``+``/``-``), ``SIG_VALTYPE_``
    (IEEE float32/float64 signals), ``VAL_`` value tables and ``BA_ "ProtocolType" "J1939"`` (which turns on
    PGN matching unless ``j1939_pgn_match`` is given). ``CM_`` comments are skipped. Extended multiplexing
    (``m<k>M`` with ``SG_MUL_VAL_``) is parsed as a plain ``m<k>`` signal; nested selection is not applied.
    """
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    if not isinstance(text, str):
        raise TypeError("dbc text must be str")
    if len(text) > MAX_DBC_BYTES:
        raise ValueError("dbc text exceeds 8 MiB")
    detected_j1939 = bool(_J1939.search(text))
    body = _COMMENT.sub("", text)
    messages, current, notes = [], None, []
    valtypes, tables = {}, {}
    for number, line in enumerate(body.splitlines(), 1):
        line = line.strip()
        if line.startswith("BO_ "):
            m = _BO.match(line)
            if not m:
                raise ValueError(f"dbc line {number}: malformed BO_")
            raw_id = int(m.group(1))
            frame_id = raw_id & 0x1FFFFFFF
            if raw_id == 0xC0000000:
                current = None  # VECTOR__INDEPENDENT_SIG_MSG pseudo message: signals without a frame
                continue
            extended = bool(raw_id & 0x80000000) or frame_id > 0x7FF
            current = dict(name=m.group(2), frame_id=frame_id, extended=extended, dlc=int(m.group(3)),
                           sender=m.group(4), pgn=j1939_pgn(frame_id) if extended else None, signals=[])
            if current["dlc"] > 64:
                raise ValueError(f"dbc line {number}: DLC above 64")
            messages.append(current)
        elif line.startswith("SG_ "):
            m = _SG.match(line)
            if not m:
                raise ValueError(f"dbc line {number}: malformed SG_")
            if current is None:
                continue
            mux = m.group(2) or ""
            start, length = int(m.group(3)), int(m.group(4))
            if not 1 <= length <= 64:
                raise ValueError(f"dbc line {number}: signal length must be 1..64")
            if mux.endswith("M") and mux != "M":
                notes.append(f"{current['name']}.{m.group(1)}: extended multiplexing read as m{mux[1:-1]}")
            receivers = [r for r in re.split(r"[\s,]+", m.group(12).strip()) if r]
            current["signals"].append(_signal(
                m.group(1), start, length, "little_endian" if m.group(5) == "1" else "big_endian",
                m.group(6) == "-", _number(m.group(7), "scale"), _number(m.group(8), "offset"),
                _number(m.group(9), "minimum"), _number(m.group(10), "maximum"), m.group(11), receivers,
                multiplexer=mux == "M", multiplexer_id=int(mux[1:].rstrip("M")) if mux.startswith("m") else None))
        elif line.startswith("SIG_VALTYPE_"):
            m = _VALTYPE.match(line)
            if m:
                valtypes[(int(m.group(1)) & 0x1FFFFFFF, m.group(2))] = int(m.group(3))
        elif line.startswith("VAL_ "):
            m = _VAL.match(line)
            if m:
                tables[(int(m.group(1)) & 0x1FFFFFFF, m.group(2))] = {
                    str(int(k)): v for k, v in _VAL_ITEM.findall(m.group(3))}
    for message in messages:
        for signal in message["signals"]:
            key = (message["frame_id"], signal["name"])
            kind = valtypes.get(key, 0)
            if kind:
                signal["value_type"] = "float32" if kind == 1 else "float64"
                if signal["bit_len"] != (32 if kind == 1 else 64):
                    raise ValueError(f"{message['name']}.{signal['name']}: float signal needs 32 or 64 bits")
            if key in tables:
                signal["choices"] = tables[key]
            if not signal_fits(signal, max(message["dlc"], 1)):
                notes.append(f"{message['name']}.{signal['name']}: signal extends beyond the declared DLC")
        message["command"] = is_command_shaped(message["name"]) or any(
            s["command_shaped"] for s in message["signals"])
    return dict(schema=CAN_DB_SCHEMA, protocol="dbc",
                j1939_pgn_match=detected_j1939 if j1939_pgn_match is None else bool(j1939_pgn_match),
                messages=messages, command_denylist=dict(frame_ids=[], pgns=[], data_type_ids=[]), notes=notes)


# --------------------------------------------------------------------------------- CAN profile checks

def _validate_can_db(db, where="can"):
    if not isinstance(db, dict) or db.get("schema") != CAN_DB_SCHEMA:
        raise ValueError(f"{where}: expected a {CAN_DB_SCHEMA} object")
    if db.get("protocol") not in ("dbc", "j1939", "nmea2000", "dronecan"):
        raise ValueError(f"{where}: unsupported protocol")
    if not isinstance(db.get("messages"), list):
        raise ValueError(f"{where}: messages must be a list")
    denylist = db.setdefault("command_denylist", {})
    for key in ("frame_ids", "pgns", "data_type_ids"):
        values = denylist.setdefault(key, [])
        if not isinstance(values, list) or not all(type(v) is int and v >= 0 for v in values):
            raise ValueError(f"{where}: command_denylist.{key} must list non-negative integers")
    db.setdefault("j1939_pgn_match", db["protocol"] in ("j1939", "nmea2000"))
    db.setdefault("notes", [])
    for message in db["messages"]:
        if not isinstance(message, dict) or not isinstance(message.get("name"), str):
            raise ValueError(f"{where}: every message needs a name")
        if message.get("writable"):
            raise ProfileRefused(FORBIDDEN, f"message {message['name']} declares writable")
        message.setdefault("sender", "Vector__XXX")
        if db["protocol"] == "dronecan":
            if type(message.get("data_type_id")) is not int or not 0 <= message["data_type_id"] <= 0xFFFF:
                raise ValueError(f"{where}: {message['name']} needs a 16-bit data_type_id")
            signature = message.setdefault("data_type_signature", None)
            if signature is not None and (not isinstance(signature, str)
                                          or not re.fullmatch(r"0x[0-9A-Fa-f]{16}", signature)):
                raise ValueError(f"{where}: data_type_signature must be a 0x-prefixed 64-bit hex string")
            if type(message.get("payload_bits")) is not int or not 1 <= message["payload_bits"] <= 8 * MAX_TRANSFER_BYTES:
                raise ValueError(f"{where}: {message['name']} needs payload_bits")
            message.setdefault("dlc", (message["payload_bits"] + 7) // 8)
            message.setdefault("frame_id", None)
            message.setdefault("extended", True)
            message.setdefault("pgn", None)
        else:
            if type(message.get("frame_id")) is not int or not 0 <= message["frame_id"] <= 0x1FFFFFFF:
                raise ValueError(f"{where}: {message['name']} needs a 29-bit frame_id")
            message.setdefault("extended", message["frame_id"] > 0x7FF)
            message.setdefault("pgn", j1939_pgn(message["frame_id"]) if message["extended"] else None)
            if type(message.get("dlc")) is not int or not 0 <= message["dlc"] <= 64:
                raise ValueError(f"{where}: {message['name']} needs a dlc of 0..64")
        signals = message.get("signals")
        if not isinstance(signals, list) or len(signals) > MAX_FIELDS:
            raise ValueError(f"{where}: {message['name']} needs a signal list")
        width = message["payload_bits"] if db["protocol"] == "dronecan" else message["dlc"] * 8
        for signal in signals:
            if not isinstance(signal, dict) or not SIGNAL_NAME.fullmatch(str(signal.get("name", ""))):
                raise ValueError(f"{where}: {message['name']} has a signal without a valid name")
            if signal.get("writable"):
                raise ProfileRefused(FORBIDDEN, f"signal {signal['name']} declares writable")
            signal.setdefault("byte_order", "dronecan" if db["protocol"] == "dronecan" else "little_endian")
            if signal["byte_order"] not in ("little_endian", "big_endian", "dronecan"):
                raise ValueError(f"{where}: {signal['name']} has an unsupported byte_order")
            for key in ("start_bit", "bit_len"):
                if type(signal.get(key)) is not int or signal[key] < 0:
                    raise ValueError(f"{where}: {signal['name']}.{key} must be a non-negative integer")
            if not 1 <= signal["bit_len"] <= 64:
                raise ValueError(f"{where}: {signal['name']}.bit_len must be 1..64")
            signal.setdefault("signed", False)
            signal.setdefault("scale", 1)
            signal.setdefault("offset", 0)
            signal.setdefault("min", 0)
            signal.setdefault("max", 0)
            signal.setdefault("unit", "")
            signal.setdefault("receivers", [])
            signal.setdefault("multiplexer", False)
            signal.setdefault("multiplexer_id", None)
            signal.setdefault("value_type", "int")
            signal.setdefault("raw_valid_max", None)
            signal.setdefault("na_raw", [])
            signal.setdefault("choices", None)
            signal["command_shaped"] = is_command_shaped(signal["name"])
            if signal["value_type"] not in ("int", "float16", "float32", "float64"):
                raise ValueError(f"{where}: {signal['name']} has an unsupported value_type")
            expected = dict(float16=16, float32=32, float64=64).get(signal["value_type"])
            if expected is not None and signal["bit_len"] != expected:
                raise ValueError(f"{where}: {signal['name']} float width does not match bit_len")
            for key in ("scale", "offset", "min", "max"):
                if type(signal[key]) not in (int, float) or not math.isfinite(signal[key]):
                    raise ValueError(f"{where}: {signal['name']}.{key} must be a finite number")
            if signal["byte_order"] != "big_endian" and signal["start_bit"] + signal["bit_len"] > width:
                raise ValueError(f"{where}: {message['name']}.{signal['name']} extends beyond the payload")
            if signal["byte_order"] == "big_endian" and not signal_fits(signal, (width + 7) // 8):
                raise ValueError(f"{where}: {message['name']}.{signal['name']} extends beyond the payload")
        message["command"] = bool(message.get("command")) or is_command_shaped(message["name"]) or any(
            s["command_shaped"] for s in signals)
    return db


def _as_can_db(dbc_or_profile):
    if isinstance(dbc_or_profile, (str, bytes, bytearray)):
        return parse_dbc(dbc_or_profile)
    if isinstance(dbc_or_profile, dict):
        if dbc_or_profile.get("schema") == CAN_DB_SCHEMA:
            return _validate_can_db(deepcopy(dbc_or_profile))
        if dbc_or_profile.get("schema") == SCHEMA:
            profile = validate_binary_profile(dbc_or_profile)
            if profile["bus"] not in CAN_BUSES:
                raise ValueError("profile is not a CAN profile")
            return profile["can"]
    raise TypeError("expected DBC text, a musubi.can-database/1 dict or a CAN binary-frame profile")


# --------------------------------------------------------------------------------------- CAN decoding

def _decode_signal(signal, payload):
    if not signal_fits(signal, len(payload)):
        return dict(raw=None, value=None, unit=signal["unit"], flags=["outside_payload"])
    raw = extract_bits(payload, signal["start_bit"], signal["bit_len"], signal["byte_order"])
    flags = []
    value_type = signal["value_type"]
    if value_type == "int":
        number = _sign(raw, signal["bit_len"]) if signal["signed"] else raw
        if number in signal["na_raw"] or (signal["raw_valid_max"] is not None and number > signal["raw_valid_max"]):
            return dict(raw=number, value=None, unit=signal["unit"], flags=["not_available"])
        value = number * signal["scale"] + signal["offset"]
        reported_raw = number
    else:
        number = _float_from_bits(raw, value_type)
        reported_raw = raw
        if not math.isfinite(number):
            return dict(raw=raw, value=None, unit=signal["unit"], flags=["non_finite"])
        value = number * signal["scale"] + signal["offset"]
    if isinstance(value, float) and value.is_integer() and type(signal["scale"]) is int \
            and type(signal["offset"]) is int:
        value = int(value)
    if isinstance(value, float) and not math.isfinite(value):
        return dict(raw=reported_raw, value=None, unit=signal["unit"], flags=["non_finite"])
    lo, hi = signal["min"], signal["max"]
    if not (lo == 0 and hi == 0) and not lo <= value <= hi:
        flags.append("out_of_declared_range")
    result = dict(raw=reported_raw, value=value, unit=signal["unit"], flags=flags)
    if signal.get("choices") and str(reported_raw) in signal["choices"]:
        result["label"] = signal["choices"][str(reported_raw)]
    return result


def _decode_signals(message, payload):
    signals, flags = {}, []
    selector = next((s for s in message["signals"] if s["multiplexer"]), None)
    selected = None
    if selector is not None and signal_fits(selector, len(payload)):
        selected = extract_bits(payload, selector["start_bit"], selector["bit_len"], selector["byte_order"])
    for signal in message["signals"]:
        if signal["multiplexer_id"] is not None and signal["multiplexer_id"] != selected:
            continue
        decoded = _decode_signal(signal, payload)
        signals[signal["name"]] = decoded
        for flag in decoded["flags"]:
            if flag not in flags:
                flags.append(flag)
    return signals, flags


def _frame_result(can_id, extended, payload, timestamp_s, status, reason=None, **extra):
    return dict(timestamp_s=timestamp_s, can_id=can_id, can_id_hex=f"0x{can_id:08X}" if extended else f"0x{can_id:03X}",
                extended=extended, dlc=len(payload), status=status, reason=reason, message=None, pgn=None,
                signals={}, flags=[], **extra)


def _dronecan_fields(can_id):
    service = bool((can_id >> 7) & 1)
    fields = dict(priority=(can_id >> 24) & 0x1F, source_node_id=can_id & 0x7F, service=service)
    if service:
        fields.update(request=bool((can_id >> 15) & 1), service_type_id=(can_id >> 16) & 0xFF,
                      destination_node_id=(can_id >> 8) & 0x7F)
    else:
        type_id = (can_id >> 8) & 0xFFFF
        if fields["source_node_id"] == 0:
            type_id &= 0x3  # anonymous message: only the two low type-id bits are carried
        fields["data_type_id"] = type_id
    return fields


def _decode_dronecan_payload(db, message, data, result, *, crc_verified):
    if len(data) * 8 < message["payload_bits"]:
        result.update(status="REJECTED", reason="truncated_frame")
        return result
    signals, flags = _decode_signals(message, data)
    if crc_verified is False:
        flags.append("transfer_crc_unverified")
    result.update(message=message["name"], signals=signals, flags=flags,
                  status="DEGRADED" if any(f in ("out_of_declared_range", "non_finite", "transfer_crc_unverified")
                                           for f in flags) else "VALID")
    return result


def prepare_can_database(dbc_or_profile):
    """Validated ``musubi.can-database/1`` dict from DBC text, a CAN database dict or a CAN profile.

    Pass the result to ``decode_prepared_can_frame`` to decode many frames without re-validating."""
    return _as_can_db(dbc_or_profile)


def decode_prepared_can_frame(db, can_id, payload, *, extended=None, timestamp_s=0.0):
    """``decode_can_frame`` for a database returned by ``prepare_can_database``."""
    return _decode_can_frame(db, can_id, payload, extended=extended, timestamp_s=timestamp_s)


def decode_can_frame(dbc_or_profile, can_id, payload, *, extended=None, timestamp_s=0.0):
    """Decode one recorded CAN frame. Status: VALID, DEGRADED, UNKNOWN, QUARANTINED, REJECTED or FRAGMENT.

    ``can_id`` may carry the SocketCAN ``0x80000000`` extended flag. With ``j1939_pgn_match`` an extended
    frame that has no exact identifier match is matched on its PGN. DroneCAN multi-frame fragments return
    ``FRAGMENT``; ``decode_candump`` reassembles them.
    """
    db = _as_can_db(dbc_or_profile)
    return _decode_can_frame(db, can_id, payload, extended=extended, timestamp_s=timestamp_s)


def _decode_can_frame(db, can_id, payload, *, extended=None, timestamp_s=0.0):
    if type(can_id) is not int or can_id < 0:
        raise ValueError("can_id must be a non-negative integer")
    payload = bytes(payload)
    flag_ext = bool(can_id & 0x80000000)
    cid = can_id & 0x1FFFFFFF
    ext = bool(extended) if extended is not None else (flag_ext or cid > 0x7FF)
    if not ext and cid > 0x7FF:
        return _frame_result(cid, ext, payload, timestamp_s, "REJECTED", "invalid_identifier")
    if len(payload) > 64:
        return _frame_result(cid, ext, payload, timestamp_s, "REJECTED", "malformed_frame")
    denylist = db["command_denylist"]
    if db["protocol"] == "dronecan":
        return _decode_dronecan_frame(db, cid, ext, payload, timestamp_s)
    pgn = j1939_pgn(cid) if ext else None
    result = _frame_result(cid, ext, payload, timestamp_s, "UNKNOWN", "unmapped_identifier")
    result["pgn"] = pgn
    if ext and db["j1939_pgn_match"]:
        result["source_address"] = cid & 0xFF
    if cid in denylist["frame_ids"] or (pgn is not None and db["j1939_pgn_match"] and pgn in denylist["pgns"]):
        result.update(status="QUARANTINED", reason=FORBIDDEN)
        return result
    message = next((m for m in db["messages"] if m["frame_id"] == cid and m["extended"] == ext), None)
    if message is None and ext and db["j1939_pgn_match"]:
        message = next((m for m in db["messages"] if m["extended"] and m["pgn"] == pgn), None)
    if message is None:
        return result
    result["message"] = message["name"]
    if message["command"]:
        result.update(status="QUARANTINED", reason=FORBIDDEN)
        return result
    if len(payload) < message["dlc"]:
        result.update(status="REJECTED", reason="truncated_frame")
        return result
    signals, flags = _decode_signals(message, payload)
    result.update(status="DEGRADED" if any(f in ("out_of_declared_range", "non_finite") for f in flags) else "VALID",
                  reason=None, signals=signals, flags=flags)
    return result


def _decode_dronecan_frame(db, cid, ext, payload, timestamp_s, reassembler=None):
    result = _frame_result(cid, ext, payload, timestamp_s, "UNKNOWN", "unmapped_identifier")
    if not ext:
        return result
    fields = _dronecan_fields(cid)
    result["dronecan"] = fields
    if fields["service"]:
        if fields["request"]:
            result.update(status="QUARANTINED", reason=FORBIDDEN)
        else:
            result["reason"] = "unsupported_service_response"
        return result
    type_id = fields["data_type_id"]
    if type_id in db["command_denylist"]["data_type_ids"]:
        result.update(status="QUARANTINED", reason=FORBIDDEN)
        return result
    message = next((m for m in db["messages"] if m["data_type_id"] == type_id), None)
    if not payload:
        result.update(status="REJECTED", reason="malformed_frame")
        return result
    tail = payload[-1]
    sot, eot, toggle, transfer_id = bool(tail & 0x80), bool(tail & 0x40), (tail >> 5) & 1, tail & 0x1F
    if message is None:
        return result
    result["message"] = message["name"]
    if message["command"]:
        result.update(status="QUARANTINED", reason=FORBIDDEN)
        return result
    if sot and eot:
        if toggle:
            result.update(status="REJECTED", reason="toggle_error")
            return result
        result["reason"] = None
        return _decode_dronecan_payload(db, message, payload[:-1], result, crc_verified=None)
    if reassembler is None:
        result.update(status="FRAGMENT", reason="multi_frame_transfer_requires_stream")
        return result
    return reassembler.push(message, fields["source_node_id"], transfer_id, sot, eot, toggle, payload[:-1], result)


class _DroneCanTransfers:
    """Multi-frame transfer reassembly with toggle and transfer-CRC checks (bounded state)."""

    def __init__(self, db):
        self.db = db
        self.open = {}

    def push(self, message, source, transfer_id, sot, eot, toggle, data, result):
        key = (message["data_type_id"], source)
        if sot:
            if key in self.open:
                self.open.pop(key)
                result["superseded_incomplete_transfer"] = True
            if toggle or len(data) < 2:
                result.update(status="REJECTED", reason="toggle_error" if toggle else "malformed_frame")
                return result
            if len(self.open) >= MAX_OPEN_TRANSFERS:
                result.update(status="REJECTED", reason="too_many_open_transfers")
                return result
            self.open[key] = dict(tid=transfer_id, toggle=0, data=bytearray(data))
            result.update(status="FRAGMENT", reason="awaiting_end_of_transfer")
            return result
        state = self.open.get(key)
        if state is None or state["tid"] != transfer_id:
            result.update(status="REJECTED", reason="orphan_fragment")
            return result
        if toggle == state["toggle"]:
            self.open.pop(key)
            result.update(status="REJECTED", reason="toggle_error")
            return result
        state["toggle"] = toggle
        state["data"].extend(data)
        if len(state["data"]) > MAX_TRANSFER_BYTES:
            self.open.pop(key)
            result.update(status="REJECTED", reason="transfer_too_long")
            return result
        if not eot:
            result.update(status="FRAGMENT", reason="awaiting_end_of_transfer")
            return result
        self.open.pop(key)
        full = bytes(state["data"])
        received, body = int.from_bytes(full[:2], "little"), full[2:]
        signature = message.get("data_type_signature")
        verified = None
        if signature is not None:
            crc = crc16_ccitt(int(signature, 16).to_bytes(8, "little"))
            crc = crc16_ccitt(body, crc)
            if crc != received:
                result.update(status="REJECTED", reason="crc_mismatch", message=message["name"])
                return result
            verified = True
        else:
            verified = False
        result.update(reason=None, payload_bytes=len(body))
        return _decode_dronecan_payload(self.db, message, body, result, crc_verified=verified)

    def incomplete(self):
        return len(self.open)


# ------------------------------------------------------------------------------------- candump input

_CANDUMP_COMPACT = re.compile(
    r"^\s*(?:\(\s*(-?\d+(?:\.\d+)?)\s*\)\s+)?([A-Za-z0-9_.-]{1,32})\s+([0-9A-Fa-f]{1,8})(##?)(\S*)(?:\s+.*)?$")
_CANDUMP_SPACED = re.compile(
    r"^\s*(?:\(\s*(-?\d+(?:\.\d+)?)\s*\)\s+)?([A-Za-z0-9_.-]{1,32})\s+([0-9A-Fa-f]{1,8})\s+\[(\d{1,2})\]\s*(.*)$")


def iter_candump_frames(text_or_bytes):
    """Yield one dict per record of a saved candump text log or raw SocketCAN ``struct can_frame`` capture.

    Each dict has ``kind`` (``data``, ``remote``, ``error``, ``malformed``), ``line`` (1-based record
    number), ``timestamp_s``, ``can_id``, ``extended``, ``payload`` and ``fd``.
    """
    data = _as_bytes(text_or_bytes, "capture")
    text = None
    if isinstance(text_or_bytes, str):
        text = text_or_bytes
    else:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            text = None
        if text is not None and data and sum(c < 9 or 13 < c < 32 for c in data) > len(data) // 100:
            text = None
    if text is None:
        yield from _iter_socketcan(data)
        return
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        yield _candump_line(line, number)


def _candump_ident(ident):
    """(can_id, extended, valid): candump prints 3 hex digits for 11-bit and 8 for 29-bit identifiers; other
    widths (from other loggers) are classified by value. Out-of-range identifiers are never decoded."""
    can_id = int(ident, 16)
    if len(ident) == 3:
        return can_id, False, can_id <= 0x7FF
    ext = len(ident) == 8 or can_id > 0x7FF
    return can_id, ext, can_id <= 0x1FFFFFFF


def _candump_line(line, number):
    base = dict(line=number, timestamp_s=None, can_id=None, extended=False, payload=b"", fd=False)
    m = _CANDUMP_COMPACT.match(line)
    if m:
        stamp, _, ident, sep, body = m.groups()
        can_id, ext, valid = _candump_ident(ident)
        base.update(timestamp_s=float(stamp) if stamp is not None else None, can_id=can_id, extended=ext)
        if not valid:
            return dict(base, kind="malformed", reason="invalid_identifier")
        if sep == "#" and re.fullmatch(r"R\d?", body or ""):
            return dict(base, kind="remote")
        if sep == "##":
            if not body or not re.fullmatch(r"[0-9A-Fa-f]", body[0]):
                return dict(base, kind="malformed", reason="malformed_frame")
            body, base["fd"] = body[1:], True
        body = body.replace(".", "")
        if len(body) % 2 or not re.fullmatch(r"[0-9A-Fa-f]*", body):
            return dict(base, kind="malformed", reason="malformed_frame")
        payload = bytes.fromhex(body)
        if len(payload) > (64 if base["fd"] else 8):
            return dict(base, kind="malformed", reason="malformed_frame")
        return dict(base, kind="data", payload=payload)
    m = _CANDUMP_SPACED.match(line)
    if m:
        stamp, _, ident, dlc, rest = m.groups()
        can_id, ext, valid = _candump_ident(ident)
        base.update(timestamp_s=float(stamp) if stamp is not None else None, can_id=can_id, extended=ext)
        if not valid:
            return dict(base, kind="malformed", reason="invalid_identifier")
        if "remote request" in rest:
            return dict(base, kind="remote")
        tokens = rest.split()
        if (not all(re.fullmatch(r"[0-9A-Fa-f]{2}", t) for t in tokens) or len(tokens) != int(dlc)
                or int(dlc) > 8):
            return dict(base, kind="malformed", reason="malformed_frame")
        return dict(base, kind="data", payload=bytes(int(t, 16) for t in tokens))
    return dict(base, kind="malformed", reason="malformed_line")


def _iter_socketcan(data):
    usable = len(data) - len(data) % 16
    for index in range(0, usable, 16):
        can_id, dlc, payload = struct.unpack_from("<IB3x8s", data, index)
        base = dict(line=index // 16 + 1, timestamp_s=None, can_id=can_id & 0x1FFFFFFF,
                    extended=bool(can_id & 0x80000000), payload=b"", fd=False)
        if can_id & 0x20000000:
            yield dict(base, kind="error")
        elif can_id & 0x40000000:
            yield dict(base, kind="remote")
        elif dlc > 8 or (not base["extended"] and base["can_id"] > 0x7FF):
            yield dict(base, kind="malformed", reason="malformed_frame")
        else:
            yield dict(base, kind="data", payload=payload[:dlc])
    if len(data) % 16:
        yield dict(line=usable // 16 + 1, timestamp_s=None, can_id=None, extended=False, payload=b"", fd=False,
                   kind="malformed", reason="truncated_frame")


def decode_candump(dbc_or_profile, text_or_bytes):
    """Decode a saved candump log (either text layout) or raw SocketCAN records with one CAN database."""
    db = _as_can_db(dbc_or_profile)
    transfers = _DroneCanTransfers(db) if db["protocol"] == "dronecan" else None
    stats = dict(records_seen=0, data_frames=0, valid=0, degraded=0, unknown=0, quarantined=0, fragments=0,
                 remote_frames=0, error_frames=0, rejected_frames=0, rejected_reasons={}, unknown_ids={},
                 unknown_ids_omitted=0, nonfinite_values=0, timestamps_backwards=0, max_gap_s=None)
    frames, last_ts = [], None
    for record in iter_candump_frames(text_or_bytes):
        stats["records_seen"] += 1
        kind = record["kind"]
        if kind == "remote":
            stats["remote_frames"] += 1
            continue
        if kind == "error":
            stats["error_frames"] += 1
            continue
        if kind == "malformed":
            stats["rejected_frames"] += 1
            _count(stats["rejected_reasons"], record["reason"])
            continue
        stats["data_frames"] += 1
        ts = record["timestamp_s"]
        if ts is not None:
            if last_ts is not None:
                if ts < last_ts:
                    stats["timestamps_backwards"] += 1
                else:
                    gap = ts - last_ts
                    stats["max_gap_s"] = gap if stats["max_gap_s"] is None else max(stats["max_gap_s"], gap)
            last_ts = ts
        if transfers is not None:
            result = _decode_dronecan_frame(db, record["can_id"], record["extended"], record["payload"], ts,
                                            reassembler=transfers)
        else:
            result = _decode_can_frame(db, record["can_id"], record["payload"], extended=record["extended"],
                                       timestamp_s=ts)
        status = result["status"]
        if status == "VALID":
            stats["valid"] += 1
        elif status == "DEGRADED":
            stats["degraded"] += 1
        elif status == "FRAGMENT":
            stats["fragments"] += 1
            continue
        elif status == "QUARANTINED":
            stats["quarantined"] += 1
            _count(stats["rejected_reasons"], FORBIDDEN)
            continue
        elif status == "REJECTED":
            stats["rejected_frames"] += 1
            _count(stats["rejected_reasons"], result["reason"])
            continue
        else:
            stats["unknown"] += 1
            key = result["can_id_hex"]
            entry = stats["unknown_ids"].get(key)
            if entry is None:
                if len(stats["unknown_ids"]) >= MAX_UNKNOWN_IDS:
                    stats["unknown_ids_omitted"] += 1
                    continue
                entry = stats["unknown_ids"][key] = dict(count=0, dlc_max=0, extended=result["extended"],
                                                         pgn=result["pgn"])
            entry["count"] += 1
            entry["dlc_max"] = max(entry["dlc_max"], result["dlc"])
            continue
        stats["nonfinite_values"] += sum("non_finite" in s["flags"] for s in result["signals"].values())
        if len(frames) < MAX_EMITTED:
            frames.append(result)
    if transfers is not None and transfers.incomplete():
        stats["rejected_frames"] += transfers.incomplete()
        _count(stats["rejected_reasons"], "truncated_frame", transfers.incomplete())
    stats["rejected_reasons"] = {k: v for k, v in sorted(stats["rejected_reasons"].items()) if v}
    return json_safe(dict(schema=CAN_DECODE_SCHEMA, protocol=db["protocol"], frames=frames,
                          frames_emitted=len(frames), stats=stats, egress_packets_sent=0))


# ----------------------------------------------------------------------------- binary frame profiles

def _int(value, what, lo=0, hi=None):
    if type(value) is not int or value < lo or (hi is not None and value > hi):
        raise ValueError(f"{what} must be an integer in {lo}..{hi if hi is not None else 'inf'}")
    return value


def _validate_field(field, index, endian):
    if not isinstance(field, dict):
        raise ValueError(f"fields[{index}] must be an object")
    name = field.get("name")
    if not isinstance(name, str) or not SLUG.fullmatch(name):
        raise ValueError(f"fields[{index}].name must be a lower-case slug")
    if field.get("writable"):
        raise ProfileRefused(FORBIDDEN, f"field {name} declares writable")
    kind = field.get("type")
    if kind not in FIELD_TYPES and kind != "bitfield":
        raise ValueError(f"field {name}: unsupported type {kind!r}")
    out = dict(name=name, type=kind, offset=_int(field.get("offset"), f"field {name}.offset", 0, MAX_FRAME_LEN),
               scale=field.get("scale", 1), offset_val=field.get("offset_val", 0), unit=field.get("unit"),
               valid_range=field.get("valid_range"), endian=field.get("endian", endian),
               na_raw=field.get("na_raw", []), anchor=field.get("anchor"),
               command_shaped=is_command_shaped(name))
    for key in ("scale", "offset_val"):
        if type(out[key]) not in (int, float) or not math.isfinite(out[key]):
            raise ValueError(f"field {name}.{key} must be a finite number")
    if out["scale"] == 0:
        raise ValueError(f"field {name}.scale must not be zero")
    if out["unit"] is not None and (not isinstance(out["unit"], str) or len(out["unit"]) > 32):
        raise ValueError(f"field {name}.unit must be a short string or null")
    if out["endian"] not in ENDIANS:
        raise ValueError(f"field {name}.endian must be little or big")
    rng = out["valid_range"]
    if rng is not None and (not isinstance(rng, list) or len(rng) != 2
                            or not all(type(v) in (int, float) and math.isfinite(v) for v in rng) or rng[0] > rng[1]):
        raise ValueError(f"field {name}.valid_range must be [min, max]")
    if not isinstance(out["na_raw"], list) or not all(type(v) is int for v in out["na_raw"]):
        raise ValueError(f"field {name}.na_raw must list integers")
    if kind == "bitfield":
        out["bit_offset"] = _int(field.get("bit_offset"), f"field {name}.bit_offset", 0, 63)
        out["bit_len"] = _int(field.get("bit_len"), f"field {name}.bit_len", 1, 64)
        out["signed"] = bool(field.get("signed", False))
        out["size"] = (out["bit_offset"] + out["bit_len"] + 7) // 8
        if out["size"] > 8:
            raise ValueError(f"field {name}: bitfield spans more than 8 bytes")
    else:
        out["size"] = FIELD_TYPES[kind][1]
    anchor = out["anchor"]
    if anchor is not None:
        if not isinstance(anchor, dict) or anchor.get("kind") != "offset_table":
            raise ValueError(f"field {name}.anchor must be an offset_table anchor")
        normalized = dict(kind="offset_table")
        for key in ("count_offset", "table_offset"):
            normalized[key] = _int(anchor.get(key), f"field {name}.anchor.{key}", 0, MAX_FRAME_LEN)
        for key in ("count_type", "entry_type", "id_type"):
            if anchor.get(key) not in ("u8", "u16", "u32"):
                raise ValueError(f"field {name}.anchor.{key} must be u8, u16 or u32")
            normalized[key] = anchor[key]
        normalized["id_value"] = _int(anchor.get("id_value"), f"field {name}.anchor.id_value", 0, 0xFFFFFFFF)
        out["anchor"] = normalized
    return out


def validate_binary_profile(profile):
    """Return a normalized copy of a ``musubi.binary-frame-profile/1`` profile or raise.

    ``ProfileRefused`` (reason ``forbidden_command_frame``) is raised for ``writable`` profiles, fields or
    messages; ``ValueError`` for malformed documents.
    """
    if not isinstance(profile, dict):
        raise ValueError("profile must be an object")
    if profile.get("schema") != SCHEMA:
        raise ValueError(f"profile schema must be {SCHEMA}")
    if profile.get("writable"):
        raise ProfileRefused(FORBIDDEN, "profile declares writable")
    allowed = {"schema", "name", "domain", "bus", "protocol", "description", "source_basis", "evidence_tier",
               "sync_hex", "endian", "frame_len", "checksum", "fields", "modbus", "can", "writable", "notes",
               "command_fields", "catalog_file"}
    unknown = set(profile) - allowed
    if unknown:
        raise ValueError("unsupported profile keys: " + ", ".join(sorted(unknown)))
    name = profile.get("name")
    if not isinstance(name, str) or not SLUG.fullmatch(name):
        raise ValueError("profile name must be a lower-case slug")
    if profile.get("domain") not in DOMAINS:
        raise ValueError("profile domain must be one of " + ", ".join(DOMAINS))
    if profile.get("bus") not in BUSES:
        raise ValueError("profile bus must be one of " + ", ".join(BUSES))
    endian = profile.get("endian", "little")
    if endian not in ENDIANS:
        raise ValueError("profile endian must be little or big")
    out = dict(schema=SCHEMA, name=name, domain=profile["domain"], bus=profile["bus"],
               protocol=profile.get("protocol", "custom"), description=profile.get("description", ""),
               source_basis=profile.get("source_basis", ""), evidence_tier=profile.get("evidence_tier", "declared"),
               endian=endian, notes=profile.get("notes", []), writable=False)
    if not isinstance(out["notes"], list) or not all(isinstance(n, str) and len(n) <= 2048 for n in out["notes"]):
        raise ValueError("profile notes must be a list of strings")
    out["notes"] = list(out["notes"])
    if "catalog_file" in profile:
        out["catalog_file"] = str(profile["catalog_file"])
    for key in ("protocol", "description", "source_basis", "evidence_tier"):
        if not isinstance(out[key], str) or len(out[key]) > 2048:
            raise ValueError(f"profile {key} must be a string")
    sync = profile.get("sync_hex")
    if sync is not None:
        if not isinstance(sync, str) or not re.fullmatch(r"(?:[0-9A-Fa-f]{2}){1,8}", sync):
            raise ValueError("sync_hex must be 1..8 bytes of hex")
        sync = sync.upper()
    out["sync_hex"] = sync
    frame_len = profile.get("frame_len")
    if type(frame_len) is int:
        out["frame_len"] = _int(frame_len, "frame_len", 1, MAX_FRAME_LEN)
    elif isinstance(frame_len, dict):
        lf = frame_len.get("length_field")
        if not isinstance(lf, dict):
            raise ValueError("frame_len descriptor needs a length_field")
        if lf.get("type") not in ("u8", "u16", "u32"):
            raise ValueError("length_field.type must be u8, u16 or u32")
        lf_endian = lf.get("endian", endian)
        if lf_endian not in ENDIANS:
            raise ValueError("length_field.endian must be little or big")
        if type(lf.get("adjust", 0)) is not int:
            raise ValueError("length_field.adjust must be an integer")
        max_len = _int(frame_len.get("max_frame_len", MAX_FRAME_LEN), "max_frame_len", 1, MAX_FRAME_LEN)
        out["frame_len"] = dict(length_field=dict(offset=_int(lf.get("offset"), "length_field.offset", 0, 64),
                                                  type=lf["type"], endian=lf_endian, adjust=lf.get("adjust", 0)),
                                min_frame_len=_int(frame_len.get("min_frame_len", 1), "min_frame_len", 1, max_len),
                                max_frame_len=max_len)
    else:
        raise ValueError("frame_len must be an integer or a length_field descriptor")
    checksum = profile.get("checksum", {"kind": "none"})
    if not isinstance(checksum, dict) or checksum.get("kind") not in CHECKSUM_SIZES:
        raise ValueError("checksum.kind must be one of " + ", ".join(CHECKSUM_SIZES))
    ck = dict(kind=checksum["kind"])
    if ck["kind"] != "none":
        # A trailing checksum is the default: it covers the frame up to itself and sits at the end.
        size = CHECKSUM_SIZES[ck["kind"]]
        for key, default in (("start_offset", 0), ("end_offset", -size), ("crc_offset", -size)):
            value = checksum.get(key, default)
            if type(value) is not int or abs(value) > MAX_FRAME_LEN:
                raise ValueError(f"checksum.{key} must be an integer (negative counts from the frame end)")
            ck[key] = value
        ck["crc_endian"] = checksum.get("crc_endian", endian)
        if ck["crc_endian"] not in ENDIANS:
            raise ValueError("checksum.crc_endian must be little or big")
    out["checksum"] = ck
    fields = profile.get("fields")
    if not isinstance(fields, list) or len(fields) > MAX_FIELDS:
        raise ValueError(f"fields must be a list of at most {MAX_FIELDS} entries")
    out["fields"] = [_validate_field(f, i, endian) for i, f in enumerate(fields)]
    if len({f["name"] for f in out["fields"]}) != len(out["fields"]):
        raise ValueError("field names must be unique")
    if out["bus"] in CAN_BUSES:
        if out["fields"] or out["sync_hex"] or ck["kind"] != "none":
            raise ValueError("CAN profiles declare messages in the can block, not fields/sync/checksum")
        if not isinstance(profile.get("can"), dict):
            raise ValueError("CAN profiles need a can block")
        out["can"] = _validate_can_db(deepcopy(profile["can"]), "can")
        if (out["bus"] == "dronecan") != (out["can"]["protocol"] == "dronecan"):
            raise ValueError("bus dronecan requires can.protocol dronecan")
    elif "can" in profile:
        raise ValueError("only can_raw / dronecan profiles carry a can block")
    if out["bus"] == "rs485_modbus":
        modbus = profile.get("modbus", {})
        if not isinstance(modbus, dict):
            raise ValueError("modbus must be an object")
        slave = modbus.get("slave_id")
        if slave is not None:
            _int(slave, "modbus.slave_id", 0, 247)
        codes = modbus.get("command_function_codes", sorted(MODBUS_WRITE_CODES))
        if not isinstance(codes, list) or not all(type(c) is int and 1 <= c <= 127 for c in codes):
            raise ValueError("modbus.command_function_codes must list function codes")
        out["modbus"] = dict(slave_id=slave, function_code_offset=_int(modbus.get("function_code_offset", 1),
                                                                        "modbus.function_code_offset", 0, 8),
                             command_function_codes=sorted(set(codes) | MODBUS_WRITE_CODES))
    elif "modbus" in profile:
        raise ValueError("only rs485_modbus profiles carry a modbus block")
    out["command_fields"] = [f["name"] for f in out["fields"] if f["command_shaped"]]
    return out


def _read_uint(data, offset, kind, endian):
    size = dict(u8=1, u16=2, u32=4)[kind]
    if offset + size > len(data):
        return None
    return int.from_bytes(data[offset:offset + size], endian)


def _anchor_base(frame, anchor, endian):
    count = _read_uint(frame, anchor["count_offset"], anchor["count_type"], endian)
    if count is None:
        return None
    entry = dict(u8=1, u16=2, u32=4)[anchor["entry_type"]]
    for i in range(min(count, 64)):
        base = _read_uint(frame, anchor["table_offset"] + i * entry, anchor["entry_type"], endian)
        if base is None:
            return None
        ident = _read_uint(frame, base, anchor["id_type"], endian)
        if ident == anchor["id_value"]:
            return base
    return None


def _decode_field(field, frame, base, limit):
    start = base + field["offset"]
    if start + field["size"] > limit:
        return dict(value=None, raw=None, unit=field["unit"], flags=["outside_frame"])
    chunk = frame[start:start + field["size"]]
    kind = field["type"]
    if kind == "bitfield":
        raw = (int.from_bytes(chunk, field["endian"]) >> field["bit_offset"]) & ((1 << field["bit_len"]) - 1)
        if field["signed"]:
            raw = _sign(raw, field["bit_len"])
        number = raw
    else:
        letter = FIELD_TYPES[kind][0]
        number = struct.unpack(("<" if field["endian"] == "little" else ">") + letter, chunk)[0]
        raw = int.from_bytes(chunk, field["endian"]) if kind in FLOAT_TYPES else number
    if kind in FLOAT_TYPES and not math.isfinite(number):
        return dict(value=None, raw=raw, unit=field["unit"], flags=["non_finite"])
    if kind not in FLOAT_TYPES and raw in field["na_raw"]:
        return dict(value=None, raw=raw, unit=field["unit"], flags=["not_available"])
    value = number * field["scale"] + field["offset_val"]
    if type(field["scale"]) is int and type(field["offset_val"]) is int and kind not in FLOAT_TYPES:
        value = int(value)
    if isinstance(value, float) and not math.isfinite(value):
        return dict(value=None, raw=raw, unit=field["unit"], flags=["non_finite"])
    flags = []
    rng = field["valid_range"]
    if rng is not None and not rng[0] <= value <= rng[1]:
        flags.append("out_of_valid_range")
    return dict(value=value, raw=raw, unit=field["unit"], flags=flags)


def _checksum_span(ck, n):
    """(start, end, crc_at, size) of a checksum inside an n-byte frame; negative offsets count from the end."""
    size = CHECKSUM_SIZES[ck["kind"]]

    def place(value, default):
        if value is None:
            return default
        return n + value if value < 0 else value

    start = place(ck["start_offset"], 0)
    at = place(ck["crc_offset"], n - size)
    end = place(ck["end_offset"], at)
    if not (0 <= start <= end <= n and 0 <= at and at + size <= n):
        return None
    return start, end, at, size


def _checksum_ok(profile, frame):
    ck = profile["checksum"]
    if ck["kind"] == "none":
        return True
    n = len(frame)
    span = _checksum_span(ck, len(frame))
    if span is None:
        return False
    start, end, at, size = span
    stored = int.from_bytes(frame[at:at + size], ck["crc_endian"])
    return stored == compute_checksum(ck["kind"], frame[start:end])


def _checksum_place(profile, frame):
    """Write the profile checksum into a bytearray frame (synthetic fixtures only)."""
    ck = profile["checksum"]
    if ck["kind"] == "none":
        return
    span = _checksum_span(ck, len(frame))
    if span is None:
        raise ValueError("checksum span does not fit the frame")
    start, end, at, size = span
    frame[at:at + size] = compute_checksum(ck["kind"], frame[start:end]).to_bytes(size, ck["crc_endian"])


def _frame_length(profile, data, pos):
    spec = profile["frame_len"]
    if type(spec) is int:
        return spec, None
    lf = spec["length_field"]
    value = _read_uint(data, pos + lf["offset"], lf["type"], lf["endian"])
    if value is None:
        return None, "truncated_frame"
    length = value + lf["adjust"]
    if not spec["min_frame_len"] <= length <= spec["max_frame_len"]:
        return None, "invalid_length"
    return length, None


def _modbus_write_length(data, pos, fc_at):
    code = data[pos + fc_at]
    candidates = []
    if code in (0x05, 0x06):
        candidates = [fc_at + 7]
    elif code in (0x0F, 0x10):
        candidates = [fc_at + 7]
        if pos + fc_at + 5 < len(data):
            candidates.append(fc_at + 8 + data[pos + fc_at + 5])
    elif code == 0x16:
        candidates = [fc_at + 9]
    elif code == 0x17:
        if pos + fc_at + 9 < len(data):
            candidates.append(fc_at + 12 + data[pos + fc_at + 9])
    return [c for c in candidates if pos + c <= len(data)]


def _modbus_command_at(profile, data, pos):
    modbus = profile["modbus"]
    fc_at = modbus["function_code_offset"]
    if pos + fc_at >= len(data):
        return None
    if fc_at > 0 and data[pos] > 247:
        return None
    if data[pos + fc_at] not in modbus["command_function_codes"]:
        return None
    for length in _modbus_write_length(data, pos, fc_at):
        frame = data[pos:pos + length]
        if int.from_bytes(frame[-2:], "little") == _crc16_modbus(frame[:-2]):
            return length
    return None


def decode_binary_stream(profile, data):
    """Decode a recorded byte stream with a ``musubi.binary-frame-profile/1`` profile.

    Frames are located by ``sync_hex`` (resynchronizing one byte at a time after a bad frame) or, without a
    sync word, back to back from offset 0. Rejected frames carry ``crc_mismatch``, ``truncated_frame`` or
    ``invalid_length``; Modbus write frames and command-shaped profiles are quarantined as
    ``forbidden_command_frame``. Every value in the result is strict-JSON safe.
    """
    try:
        p = validate_binary_profile(profile)
    except ProfileRefused as refused:
        return dict(schema=DECODE_SCHEMA, profile=profile.get("name") if isinstance(profile, dict) else None,
                    status="REFUSED", reason=refused.reason, detail=refused.detail, frames=[], frames_valid=0,
                    frames_degraded=0, rejected_frames=0, rejected_reasons={}, quarantined_frames=0,
                    nonfinite_values=0, resync_bytes_skipped=0, trailing_bytes=0, byte_length=0,
                    egress_packets_sent=0)
    if p["bus"] in CAN_BUSES:
        raise ValueError("CAN profiles decode with decode_candump / decode_can_frame")
    data = _as_bytes(data, "stream")
    sync = bytes.fromhex(p["sync_hex"]) if p["sync_hex"] else b""
    result = dict(schema=DECODE_SCHEMA, profile=p["name"], status="OK", reason=None, frames=[], frames_valid=0,
                  frames_degraded=0, rejected_frames=0, rejected_reasons={}, quarantined_frames=0,
                  nonfinite_values=0, resync_bytes_skipped=0, trailing_bytes=0, byte_length=len(data),
                  egress_packets_sent=0)

    def reject(reason):
        result["rejected_frames"] += 1
        _count(result["rejected_reasons"], reason)

    pos = 0
    while pos < len(data):
        if p["bus"] == "rs485_modbus":
            length = _modbus_command_at(p, data, pos)
            if length:
                result["quarantined_frames"] += 1
                _count(result["rejected_reasons"], FORBIDDEN)
                pos += length
                continue
        if sync:
            found = data.find(sync, pos)
            if p["bus"] == "rs485_modbus":
                # A write frame can sit between pos and the next read response; look for it first.
                limit = len(data) if found < 0 else found
                hit = next((i for i in range(pos, limit) if _modbus_command_at(p, data, i)), None)
                if hit is not None:
                    result["resync_bytes_skipped"] += hit - pos
                    pos = hit
                    continue
            if found < 0:
                result["trailing_bytes"] += len(data) - pos
                break
            result["resync_bytes_skipped"] += found - pos
            pos = found
        length, problem = _frame_length(p, data, pos)
        if problem == "truncated_frame":
            reject("truncated_frame")
            result["trailing_bytes"] += len(data) - pos
            break
        if problem == "invalid_length":
            reject("invalid_length")
            if not sync:
                result["trailing_bytes"] += len(data) - pos
                break
            pos += 1
            continue
        if pos + length > len(data):
            reject("truncated_frame")
            result["trailing_bytes"] += len(data) - pos
            break
        frame = data[pos:pos + length]
        if not _checksum_ok(p, frame):
            nxt = data.find(sync, pos + len(sync)) if sync else -1
            cut_short = False
            if sync and 0 < nxt < pos + length:
                follow, why = _frame_length(p, data, nxt)
                cut_short = why is None and nxt + follow <= len(data) and _checksum_ok(p, data[nxt:nxt + follow])
            reject("truncated_frame" if cut_short else "crc_mismatch")
            if cut_short:
                pos = nxt
            else:
                pos += 1 if sync else length
            continue
        if p["command_fields"]:
            result["quarantined_frames"] += 1
            _count(result["rejected_reasons"], FORBIDDEN)
            pos += length
            continue
        fields, flags = {}, []
        for field in p["fields"]:
            base = 0
            if field["anchor"] is not None:
                base = _anchor_base(frame, field["anchor"], field["endian"])
                if base is None:
                    fields[field["name"]] = dict(value=None, raw=None, unit=field["unit"], flags=["block_absent"])
                    continue
            decoded = _decode_field(field, frame, base, len(frame))
            fields[field["name"]] = decoded
            if "non_finite" in decoded["flags"]:
                result["nonfinite_values"] += 1
            for flag in decoded["flags"]:
                if flag not in flags:
                    flags.append(flag)
        degraded = any(f in ("non_finite", "out_of_valid_range", "outside_frame") for f in flags)
        if degraded:
            result["frames_degraded"] += 1
        else:
            result["frames_valid"] += 1
        if len(result["frames"]) < MAX_EMITTED:
            result["frames"].append(dict(offset=pos, frame_len=length, status="DEGRADED" if degraded else "VALID",
                                         fields=fields, flags=flags))
        pos += length
    result["rejected_reasons"] = dict(sorted((k, v) for k, v in result["rejected_reasons"].items()))
    return json_safe(result)


# --------------------------------------------------------------------------- synthetic frame builders

def _anchor_layout(profile):
    """Blocks required by anchored fields: id_value -> (anchor, block size)."""
    blocks = {}
    for field in profile["fields"]:
        anchor = field["anchor"]
        if anchor is None:
            continue
        id_size = dict(u8=1, u16=2, u32=4)[anchor["id_type"]]
        need = max(field["offset"] + field["size"], id_size)
        key = anchor["id_value"]
        prev = blocks.get(key)
        blocks[key] = (anchor, max(need, prev[1] if prev else 0))
    return blocks


def build_synthetic_frame(profile, raw_values=None):
    """Build one in-memory frame for ``profile`` from raw (pre-scale) field values, with sync word, offset
    table, length field and a real checksum. Used for conformance fixtures; nothing is transmitted."""
    p = validate_binary_profile(profile) if profile.get("command_fields") is None else profile
    raw_values = raw_values or {}
    sync = bytes.fromhex(p["sync_hex"]) if p["sync_hex"] else b""
    flat_end = len(sync)
    for field in p["fields"]:
        if field["anchor"] is None:
            flat_end = max(flat_end, field["offset"] + field["size"])
    spec = p["frame_len"]
    if type(spec) is not int:
        lf = spec["length_field"]
        flat_end = max(flat_end, lf["offset"] + dict(u8=1, u16=2, u32=4)[lf["type"]])
    blocks = _anchor_layout(p)
    anchors = [a for a, _ in blocks.values()]
    for anchor in anchors:
        entry = dict(u8=1, u16=2, u32=4)[anchor["entry_type"]]
        flat_end = max(flat_end, anchor["count_offset"] + dict(u8=1, u16=2, u32=4)[anchor["count_type"]],
                       anchor["table_offset"] + entry * len(blocks))
    placements, cursor = {}, flat_end
    for key in sorted(blocks):
        placements[key] = cursor
        cursor += blocks[key][1]
    ck = p["checksum"]
    size = CHECKSUM_SIZES[ck["kind"]]
    body_end = cursor
    if type(spec) is int:
        length = spec
        if length < body_end:
            raise ValueError("fixed frame_len is shorter than the declared fields")
    else:
        length = max(body_end + size, spec["min_frame_len"])
        if length > spec["max_frame_len"]:
            raise ValueError("synthetic frame exceeds max_frame_len")
    frame = bytearray(length)
    frame[:len(sync)] = sync
    if type(spec) is not int:
        lf = spec["length_field"]
        width = dict(u8=1, u16=2, u32=4)[lf["type"]]
        frame[lf["offset"]:lf["offset"] + width] = (length - lf["adjust"]).to_bytes(width, lf["endian"])
    for index, key in enumerate(sorted(blocks)):
        anchor = blocks[key][0]
        endian = next(f["endian"] for f in p["fields"] if f["anchor"] is not None and f["anchor"]["id_value"] == key)
        cw = dict(u8=1, u16=2, u32=4)[anchor["count_type"]]
        frame[anchor["count_offset"]:anchor["count_offset"] + cw] = len(blocks).to_bytes(cw, endian)
        ew = dict(u8=1, u16=2, u32=4)[anchor["entry_type"]]
        at = anchor["table_offset"] + ew * index
        frame[at:at + ew] = placements[key].to_bytes(ew, endian)
        iw = dict(u8=1, u16=2, u32=4)[anchor["id_type"]]
        frame[placements[key]:placements[key] + iw] = key.to_bytes(iw, endian)
    for field in p["fields"]:
        if field["name"] not in raw_values:
            continue
        base = 0 if field["anchor"] is None else placements[field["anchor"]["id_value"]]
        start = base + field["offset"]
        raw = raw_values[field["name"]]
        if field["type"] == "bitfield":
            current = int.from_bytes(frame[start:start + field["size"]], field["endian"])
            mask = ((1 << field["bit_len"]) - 1) << field["bit_offset"]
            current = (current & ~mask) | ((raw & ((1 << field["bit_len"]) - 1)) << field["bit_offset"])
            frame[start:start + field["size"]] = current.to_bytes(field["size"], field["endian"])
        else:
            letter = FIELD_TYPES[field["type"]][0]
            frame[start:start + field["size"]] = struct.pack(("<" if field["endian"] == "little" else ">") + letter, raw)
    _checksum_place(p, frame)
    return bytes(frame)


def build_synthetic_can_payload(message, raw_values=None, *, dlc=None):
    """Payload bytes for one CAN database message from raw signal values (fixtures only)."""
    width = message.get("payload_bits")
    size = dlc if dlc is not None else ((width + 7) // 8 if width else message["dlc"])
    payload = bytearray(b"\x00" * size)
    for signal in message["signals"]:
        if signal["name"] in (raw_values or {}):
            raw = raw_values[signal["name"]]
            if signal["value_type"] != "int":
                letter = dict(float16="<e", float32="<f", float64="<d")[signal["value_type"]]
                raw = int.from_bytes(struct.pack(letter, raw), "little")
            insert_bits(payload, signal["start_bit"], signal["bit_len"], signal["byte_order"], raw)
    return bytes(payload)


def dronecan_transfer_frames(message, payload, *, source_node_id=10, transfer_id=0, priority=16):
    """Split a DroneCAN message payload into CAN frames (29-bit id, data with tail byte). Multi-frame transfers
    carry the transfer CRC (seeded with ``data_type_signature``) in their first two bytes."""
    can_id = (priority << 24) | (message["data_type_id"] << 8) | (source_node_id & 0x7F)
    if len(payload) <= 7:
        return [(can_id, bytes(payload) + bytes([0xC0 | (transfer_id & 0x1F)]))]
    signature = message.get("data_type_signature")
    crc = crc16_ccitt(int(signature, 16).to_bytes(8, "little")) if signature else 0xFFFF
    crc = crc16_ccitt(payload, crc)
    stream = crc.to_bytes(2, "little") + bytes(payload)
    frames, toggle = [], 0
    for index in range(0, len(stream), 7):
        chunk = stream[index:index + 7]
        tail = (0x80 if index == 0 else 0) | (0x40 if index + 7 >= len(stream) else 0) | (toggle << 5) | (
            transfer_id & 0x1F)
        frames.append((can_id, chunk + bytes([tail])))
        toggle ^= 1
    return frames


def candump_line(can_id, payload, *, timestamp_s=1700000000.0, interface="can0", extended=True):
    ident = f"{can_id:08X}" if extended else f"{can_id:03X}"
    return f"({timestamp_s:.6f}) {interface} {ident}#{bytes(payload).hex().upper()}"


# ------------------------------------------------------------------------------------- built-in catalog

def _load_catalog_file(path):
    document = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(document, dict) or document.get("schema") != CATALOG_SCHEMA:
        raise ValueError(f"{path.name}: expected {CATALOG_SCHEMA}")
    profiles = document.get("profiles")
    if not isinstance(profiles, list) or not profiles:
        raise ValueError(f"{path.name}: profiles must be a non-empty list")
    return [validate_binary_profile(p) for p in profiles]


def load_builtin_binary_profiles():
    """Every profile of ``binary_catalog/*.json``, validated, sorted by name."""
    profiles = []
    for path in sorted(CATALOG_DIR.glob("*.json")):
        for profile in _load_catalog_file(path):
            profile["catalog_file"] = path.name
            profiles.append(profile)
    names = [p["name"] for p in profiles]
    if len(set(names)) != len(names):
        raise ValueError("duplicate built-in binary profile names")
    return sorted(profiles, key=lambda p: p["name"])


# ------------------------------------------------------------------------------------ sidecar indexer

def index_binary_sidecar(data, *, media_type, chunk_magic=None, timestamps_ns=None):
    """ArtifactRef-compatible summary of a raw high-bandwidth capture without copying its bytes.

    ``chunk_count`` counts ``chunk_magic`` occurrences (non-overlapping); ``duration_ns`` / ``max_gap_ns``
    come from ``timestamps_ns``; ``drop_detected`` is set when a gap exceeds 1.5x the median gap, when
    timestamps go backwards, or when the chunk and timestamp counts disagree.
    """
    data = _as_bytes(data, "sidecar")
    if not isinstance(media_type, str) or not re.fullmatch(r"[A-Za-z0-9][\w.+-]*/[\w.+-]+", media_type):
        raise ValueError("media_type must be an IANA-style type/subtype")
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    chunk_offsets = []
    if chunk_magic is not None:
        magic = bytes(chunk_magic)
        if not magic:
            raise ValueError("chunk_magic must not be empty")
        at = data.find(magic)
        while at >= 0:
            chunk_offsets.append(at)
            at = data.find(magic, at + len(magic))
    chunk_count = len(chunk_offsets) if chunk_magic is not None else (1 if data else 0)
    duration = max_gap = median = None
    backwards = 0
    drop = False
    reasons = []
    if timestamps_ns is not None:
        if not isinstance(timestamps_ns, (list, tuple)) or not all(type(t) is int for t in timestamps_ns):
            raise ValueError("timestamps_ns must be a list of integers")
        if len(timestamps_ns) >= 2:
            gaps = [b - a for a, b in zip(timestamps_ns, timestamps_ns[1:])]
            backwards = sum(g < 0 for g in gaps)
            forward = sorted(g for g in gaps if g >= 0)
            duration = timestamps_ns[-1] - timestamps_ns[0]
            max_gap = max(gaps)
            if forward:
                mid = len(forward) // 2
                median = forward[mid] if len(forward) % 2 else (forward[mid - 1] + forward[mid]) // 2
            if median and max_gap > 1.5 * median:
                drop = True
                reasons.append("gap_exceeds_1.5x_median")
            if backwards:
                drop = True
                reasons.append("timestamps_backwards")
        if chunk_magic is not None and len(timestamps_ns) != chunk_count:
            drop = True
            reasons.append("chunk_timestamp_count_mismatch")
    win_start = min(timestamps_ns) if timestamps_ns else None
    win_end = max(timestamps_ns) if timestamps_ns else None
    return dict(schema=SIDECAR_SCHEMA, sha256=digest, byte_length=len(data), media_type=media_type,
                chunk_count=chunk_count, chunk_offsets_head=chunk_offsets[:16], duration_ns=duration,
                window_start_ns=win_start, window_end_ns=win_end,
                max_gap_ns=max_gap, median_gap_ns=median, timestamps_backwards=backwards, drop_detected=drop,
                drop_reasons=reasons, artifact_ref=dict(digest=digest, media_type=media_type, role="raw_input"),
                embedded_payload_bytes=0)


# ----------------------------------------------------------------------- detached sidecar NDJSON export

_UNIT_SCALE_TRANSFORMER = make_transformer_ref(
    "binary_bus_unit_normalization",
    "1.0.0",
    configuration={"conversions": ["km_h_to_mps", "kelvin_to_deg_c", "rad_to_deg"]},
)

# (slug, raw_unit) -> (semantic_id, out_unit, scale, offset, domain_filter_or_none)
_CANONICAL_SIGNAL_RULES = {
    ("static_pressure", "Pa"): ("fluid_pressure_pa", "Pa", 1.0, 0.0, None),
    ("atmospheric_pressure", "Pa"): ("fluid_pressure_pa", "Pa", 1.0, 0.0, None),
    ("fluid_pressure", "Pa"): ("fluid_pressure_pa", "Pa", 1.0, 0.0, None),
    ("pressure_pa", "Pa"): ("fluid_pressure_pa", "Pa", 1.0, 0.0, None),
    ("pressure", "Pa"): ("fluid_pressure_pa", "Pa", 1.0, 0.0, None),
    ("pressure", "dbar"): ("sea_pressure_dbar", "dbar", 1.0, 0.0, None),
    ("sea_pressure", "dbar"): ("sea_pressure_dbar", "dbar", 1.0, 0.0, None),
    ("barometric_pressure", "hPa"): ("reference_atmosphere_hpa", "hPa", 1.0, 0.0, None),
    ("water_temperature", "degC"): ("water_temp_deg_c", "degC", 1.0, 0.0, None),
    ("water_temp", "degC"): ("water_temp_deg_c", "degC", 1.0, 0.0, None),
    ("water_temperature", "K"): ("water_temp_deg_c", "degC", 1.0, -273.15, None),
    ("air_temperature", "degC"): ("air_temp_deg_c", "degC", 1.0, 0.0, None),
    ("temp", "degC"): ("air_temp_deg_c", "degC", 1.0, 0.0, None),
    ("outside_ambient_air_temperature", "K"): ("air_temp_deg_c", "degC", 1.0, -273.15, None),
    ("static_temperature", "K"): ("air_temp_deg_c", "degC", 1.0, -273.15, None),
    ("transducer_depth", "m"): ("depth_positive_down_m", "m", 1.0, 0.0, None),
    ("depth_below_transducer", "m"): ("depth_positive_down_m", "m", 1.0, 0.0, None),
    ("depth_m", "m"): ("depth_positive_down_m", "m", 1.0, 0.0, None),
    ("depth", "m"): ("depth_positive_down_m", "m", 1.0, 0.0, None),
    ("speed_of_sound", "m/s"): ("sound_speed_applied_mps", "m/s", 1.0, 0.0, ("subsurface.uuv",)),
    ("sound_velocity", "m/s"): ("sound_speed_applied_mps", "m/s", 1.0, 0.0, ("subsurface.uuv",)),
    ("heading", "deg"): ("heading_true_deg", "deg", 1.0, 0.0, None),
    ("heading", "rad"): ("heading_true_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("roll", "deg"): ("attitude_roll_deg", "deg", 1.0, 0.0, None),
    ("roll_cdeg", "deg"): ("attitude_roll_deg", "deg", 1.0, 0.0, None),
    ("roll", "rad"): ("attitude_roll_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("pitch", "deg"): ("attitude_pitch_deg", "deg", 1.0, 0.0, None),
    ("pitch_cdeg", "deg"): ("attitude_pitch_deg", "deg", 1.0, 0.0, None),
    ("pitch", "rad"): ("attitude_pitch_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("yaw", "deg"): ("attitude_yaw_deg", "deg", 1.0, 0.0, None),
    ("yaw_cdeg", "deg"): ("attitude_yaw_deg", "deg", 1.0, 0.0, None),
    ("yaw", "rad"): ("attitude_yaw_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("speed_over_ground", "m/s"): ("ground_speed_mps", "m/s", 1.0, 0.0, None),
    ("ground_speed", "m/s"): ("ground_speed_mps", "m/s", 1.0, 0.0, None),
    ("course_over_ground", "deg"): ("course_over_ground_deg", "deg", 1.0, 0.0, None),
    ("course_over_ground", "rad"): ("course_over_ground_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("wind_speed", "m/s"): ("wind_speed_mps", "m/s", 1.0, 0.0, None),
    ("wind_direction", "deg"): ("wind_angle_deg", "deg", 1.0, 0.0, None),
    ("wind_angle", "rad"): ("wind_angle_deg", "deg", 180.0 / math.pi, 0.0, None),
    ("relative_humidity", "%"): ("relative_humidity_pct", "%", 1.0, 0.0, None),
    ("voltage", "V"): ("battery_voltage_v", "V", 1.0, 0.0, None),
    ("battery_potential_power_input_1", "V"): ("battery_voltage_v", "V", 1.0, 0.0, None),
    ("charging_system_potential", "V"): ("battery_voltage_v", "V", 1.0, 0.0, None),
    ("battery_voltage", "V"): ("battery_voltage_v", "V", 1.0, 0.0, None),
    ("current", "A"): ("battery_current_a", "A", 1.0, 0.0, None),
    ("net_battery_current", "A"): ("battery_current_a", "A", 1.0, 0.0, None),
    ("battery_current", "A"): ("battery_current_a", "A", 1.0, 0.0, None),
    ("battery_remaining", "%"): ("battery_remaining_pct", "%", 1.0, 0.0, None),
    ("rpm", "rpm"): ("esc_rpm_mean", "rpm", 1.0, 0.0, ("air.uav",)),
    ("wheel_based_vehicle_speed", "km/h"): ("odom_speed_mps", "m/s", 1.0 / 3.6, 0.0, None),
}


def _resolve_bus_namespace(domain: str = "ground", namespace: str | None = None) -> str:
    if namespace is not None:
        return namespace
    if domain == "multi":
        return "ground.ugv"
    if domain in NAMESPACE_BY_DOMAIN:
        return NAMESPACE_BY_DOMAIN[domain]
    if domain in NAMESPACE_BY_DOMAIN.values():
        return domain
    raise ValueError(f"unsupported domain {domain!r}")


def _map_bus_measurement(raw_name, raw_unit, prefix, namespace, field_map):
    slug = "_".join(name_tokens(raw_name)) or "signal"
    unit_clean = raw_unit if (isinstance(raw_unit, str) and raw_unit.strip()) else None
    if field_map and (raw_name in field_map or slug in field_map):
        spec = field_map[raw_name] if raw_name in field_map else field_map[slug]
        if isinstance(spec, tuple):
            sem_id, unit_override = spec[0], spec[1]
            scale = float(spec[2]) if len(spec) > 2 else 1.0
            offset = float(spec[3]) if len(spec) > 3 else 0.0
            return sem_id, unit_override, scale, offset, (scale != 1.0 or offset != 0.0)
        return str(spec), unit_clean, 1.0, 0.0, False
    if slug == "temperature" and unit_clean == "degC":
        sem_id = "water_temp_deg_c" if namespace in ("subsurface.uuv", "surface.usv") else "air_temp_deg_c"
        return sem_id, "degC", 1.0, 0.0, False
    rule = _CANONICAL_SIGNAL_RULES.get((slug, unit_clean))
    if rule is not None:
        sem_id, out_unit, scale, offset, allowed_ns = rule
        if allowed_ns is None or namespace in allowed_ns:
            derived = scale != 1.0 or offset != 0.0
            return sem_id, out_unit, scale, offset, derived
    return f"{prefix}.{slug}", unit_clean, 1.0, 0.0, False


def frames_to_sidecar_ndjson(
    decoded_or_frames,
    *,
    domain: str = "ground",
    namespace: str | None = None,
    source_id: str = "binary-bus",
    sensor_location: str | None = None,
    raw_bytes: bytes | str | None = None,
    raw_digest: str | None = None,
    media_type: str = "application/octet-stream",
    clock_basis: str | None = None,
    field_map: dict | None = None,
    sidecar: SidecarBuffer | None = None,
) -> list[str]:
    """Convert decoded CAN (``.dbc`` / J1939 / NMEA 2000 / DroneCAN) or binary frames to sidecar NDJSON.

    Quarantined, rejected, fragment, and unknown frames never emit observations. Command-shaped
    message or signal names are filtered out fail-closed.
    """
    ns = _resolve_bus_namespace(domain, namespace)
    profile_label = "frame"
    if isinstance(decoded_or_frames, dict):
        schema = decoded_or_frames.get("schema")
        if schema in (CAN_DECODE_SCHEMA, DECODE_SCHEMA):
            if decoded_or_frames.get("status") == "REFUSED":
                return []
            frames = decoded_or_frames.get("frames", [])
            profile_label = str(decoded_or_frames.get("profile") or decoded_or_frames.get("protocol") or "bus")
        else:
            frames = [decoded_or_frames]
    elif isinstance(decoded_or_frames, (list, tuple)):
        frames = list(decoded_or_frames)
    else:
        raise TypeError("expected a decode report dict, a single frame dict, or a list of frame dicts")

    fixed_artifacts = None
    if raw_digest is not None:
        fixed_artifacts = [make_artifact_ref(validate_digest(raw_digest), media_type, "raw_input")]
    elif raw_bytes is not None:
        fixed_artifacts = [make_artifact_ref(sha256_digest(_as_bytes(raw_bytes)), media_type, "raw_input")]

    lines: list[str] = []
    for frame in frames:
        if not isinstance(frame, dict) or frame.get("status") not in ("VALID", "DEGRADED"):
            continue
        is_can = "signals" in frame
        if is_can:
            msg_name = frame.get("message") or "can_frame"
            if is_command_shaped(msg_name) or is_command_identifier(msg_name):
                continue
            msg_slug = "_".join(name_tokens(msg_name)) or "can_frame"
            prefix = f"can.{msg_slug}"
            loc = sensor_location or f"can_{msg_slug}"
            cells = frame["signals"]
            ts = frame.get("timestamp_s")
            if ts is not None and isinstance(ts, (int, float)) and not isinstance(ts, bool) and math.isfinite(ts):
                event_time_ns = int(round(ts * 1_000_000_000))
                basis = clock_basis or "host_received"
            else:
                event_time_ns = 0
                basis = clock_basis or "unknown"
        else:
            prof_slug = "_".join(name_tokens(profile_label)) or "binary"
            if is_command_shaped(prof_slug) or is_command_identifier(prof_slug):
                continue
            prefix = f"bin.{prof_slug}"
            loc = sensor_location or f"binary_{prof_slug}"
            cells = frame.get("fields", {})
            if type(frame.get("event_time_ns")) is int:
                event_time_ns = frame["event_time_ns"]
                basis = clock_basis or "host_received"
            else:
                event_time_ns = int(frame.get("offset", 0))
                basis = clock_basis or "unknown"

        artifacts = fixed_artifacts or [
            make_artifact_ref(sha256_digest(canonical_json_bytes(frame)), "application/json", "raw_input")
        ]
        frame_flags = set(frame.get("flags", ()))

        for raw_name, cell in cells.items():
            if is_command_shaped(raw_name) or is_command_identifier(raw_name):
                continue
            sem_id, out_unit, scale, offset, derived = _map_bus_measurement(
                raw_name, cell.get("unit"), prefix, ns, field_map
            )
            if is_command_identifier(sem_id):
                continue
            cell_flags = set(cell.get("flags", ()))
            q_flags: list[str] = []
            q_status = "good"
            if "out_of_declared_range" in cell_flags or "out_of_valid_range" in cell_flags:
                q_flags.append("out_of_declared_range")
                q_status = "suspect"
            if "transfer_crc_unverified" in frame_flags:
                q_flags.append("calibration_unknown")
                q_status = "suspect"

            raw_val = cell.get("value")
            missing = None
            out_val = None
            if raw_val is None or isinstance(raw_val, bool):
                if "not_available" in cell_flags and cell.get("raw") is not None:
                    missing = {"reason": "sentinel", "encoded_value": str(cell["raw"])}
                elif "non_finite" in cell_flags:
                    missing = {"reason": "unknown", "detail": "non_finite_wire_value"}
                    q_status = "bad"
                else:
                    missing = {"reason": "not_observed"}
            else:
                scaled = float(raw_val) * scale + offset
                if sem_id == "heading_true_deg":
                    scaled = scaled % 360.0
                out_val = scaled

            line = make_observation_extension(
                namespace=ns,
                semantic_id=sem_id,
                value_kind="f64",
                value=out_val,
                missing=missing,
                unit=out_unit,
                event_time_ns=event_time_ns,
                clock_basis=basis,
                source_id=source_id,
                sensor_location=loc,
                raw_artifacts=artifacts,
                observation_kind="derived" if derived else "raw",
                transformer=_UNIT_SCALE_TRANSFORMER if derived else None,
                quality_status=q_status,
                quality_flags=q_flags,
            )
            lines.append(line)
            if sidecar is not None:
                sidecar.emit_line(line)
    return lines


def sidecar_index_to_episode_ndjson(
    index_report: dict,
    *,
    domain: str = "ground",
    namespace: str | None = None,
    episode_prefix: str = "binary_sidecar",
    annotator_id: str = "musubi_bridges.binary_bus",
    timestamps_ns: list[int] | tuple[int, ...] | None = None,
    sidecar: SidecarBuffer | None = None,
) -> list[str]:
    """Emit ``EpisodeAnnotationV1`` NDJSON lines for ``index_binary_sidecar`` drop anomalies."""
    if not isinstance(index_report, dict) or index_report.get("schema") != SIDECAR_SCHEMA:
        raise ValueError(f"expected a {SIDECAR_SCHEMA} dictionary")
    if not index_report.get("drop_detected"):
        return []
    ns = _resolve_bus_namespace(domain, namespace)
    if timestamps_ns:
        win_start = min(int(t) for t in timestamps_ns)
        win_end = max(int(t) for t in timestamps_ns)
    elif index_report.get("window_start_ns") is not None and index_report.get("window_end_ns") is not None:
        win_start = int(index_report["window_start_ns"])
        win_end = int(index_report["window_end_ns"])
    elif index_report.get("duration_ns") is not None:
        dur = int(index_report["duration_ns"])
        win_start = min(0, dur)
        win_end = max(0, dur)
    else:
        win_start = 0
        win_end = 0

    digest = validate_digest(index_report["sha256"])
    short_hash = digest.split(":", 1)[1][:12]
    artifact = make_artifact_ref(
        index_report["artifact_ref"]["digest"],
        index_report["artifact_ref"]["media_type"],
        index_report["artifact_ref"]["role"],
    )
    lines: list[str] = []
    for reason in index_report.get("drop_reasons", ()):
        reason_slug = reason.replace(".", "_")
        episode_id = f"{episode_prefix}_{reason_slug}_{short_hash}"
        line = make_episode_annotation(
            episode_id=episode_id,
            window_start_ns=win_start,
            window_end_ns=win_end,
            taxonomy_namespace=ns,
            label=reason,
            annotation_kind="observation",
            certainty="suspected",
            label_source={"kind": "post_run_inspection"},
            annotator_id=annotator_id,
            evidence=[artifact],
        )
        lines.append(line)
        if sidecar is not None:
            sidecar.emit_line(line)
    return lines


class BinaryBusSidecarBridge:
    """Stateful read-only wrapper accumulating binary/CAN observations and sidecar drop episodes."""

    def __init__(self, *, domain: str = "ground", source_id: str = "binary-bus",
                 sidecar_sink: object | None = None) -> None:
        self.domain = domain
        self.namespace = _resolve_bus_namespace(domain)
        self.source_id = source_id
        self.sidecar = SidecarBuffer(sink=sidecar_sink)
        self.latest: dict[str, object] = {}

    @property
    def sidecar_lines(self) -> list[str]:
        return self.sidecar.lines

    def drain_sidecar_ndjson(self) -> str:
        return self.sidecar.drain_ndjson()

    def ingest_candump(self, dbc_or_profile, text_or_bytes, *, field_map: dict | None = None) -> dict:
        raw = _as_bytes(text_or_bytes, "capture")
        report = decode_candump(dbc_or_profile, text_or_bytes)
        self.latest["candump"] = report
        frames_to_sidecar_ndjson(
            report,
            namespace=self.namespace,
            source_id=self.source_id,
            raw_bytes=raw,
            field_map=field_map,
            sidecar=self.sidecar,
        )
        return report

    def ingest_binary_stream(self, profile, data, *, field_map: dict | None = None) -> dict:
        raw = _as_bytes(data, "stream")
        report = decode_binary_stream(profile, raw)
        self.latest["binary_stream"] = report
        frames_to_sidecar_ndjson(
            report,
            namespace=self.namespace,
            source_id=self.source_id,
            raw_bytes=raw,
            field_map=field_map,
            sidecar=self.sidecar,
        )
        return report

    def ingest_sidecar_blob(self, data, *, media_type: str, chunk_magic: bytes | None = None,
                            timestamps_ns: list[int] | None = None) -> dict:
        report = index_binary_sidecar(
            data,
            media_type=media_type,
            chunk_magic=chunk_magic,
            timestamps_ns=timestamps_ns,
        )
        self.latest["sidecar_index"] = report
        sidecar_index_to_episode_ndjson(
            report,
            namespace=self.namespace,
            timestamps_ns=timestamps_ns,
            sidecar=self.sidecar,
        )
        return report
