"""Depth series and MSOP v1 compact representations of normalized casts."""

import hashlib
import math
import struct
import zlib

from musubi_ocean import DATUMS, KINDS, qc


def profile_view(profile):
    levels = profile["levels"]
    view = dict(
        datum=profile["location"]["vertical_datum"],
        cast_id=profile["profile_id"],
        depths_m=[],
        temp_c=[],
        salinity_psu=[],
        qc_flags=[],
        summary_bytes=168,
    )
    for level in levels:
        measures = {m["quantity"]: m for m in level["measurements"]}
        view["depths_m"].append(level.get("depth_m"))
        view["temp_c"].append(measures.get("in_situ_temperature_deg_c", {}).get("value"))
        view["salinity_psu"].append(measures.get("practical_salinity_psu", {}).get("value"))
        flags = {m["qc"] for m in measures.values()} | {level["level_qc"]}
        view["qc_flags"].append(
            next((v for v in ("bad", "probably_bad", "missing") if v in flags), level["level_qc"])
        )
    return view


def grid(value, offset, scale, low, high):
    if not offset + low / scale <= value <= offset + high / scale:
        raise ValueError("outside compact measurement range")
    scaled = (value - offset) * scale
    return math.floor(scaled + 0.5) if scaled >= 0 else math.ceil(scaled - 0.5)


def compact_profile(normalized):
    """Pack an envelope produced by the sibling ocean normalizer."""
    p = normalized["profile"]
    loc = p["location"]
    levels = p["levels"]
    count = min(len(levels), 12)
    if not count:
        raise ValueError("empty cast")
    timestamp = p["timestamps"]["observed_at"]
    lat, lon = loc["lat_deg"], loc["lon_deg"]
    present = int(timestamp is not None) | (int(lat is not None) << 1) | (int(lon is not None) << 2)
    flags = DATUMS.index(loc["vertical_datum"]) | (KINDS.index(p["kind"]) << 3)
    frame = bytearray(struct.pack("<4sBBBB", b"MSOP", 1, flags, present, count))
    for name in (p["profile_id"], p["platform_id"]):
        frame.extend(hashlib.sha256(name.encode()).digest()[:8])
    frame.extend(bytes.fromhex(normalized["content_digest"])[:16])
    frame.extend(
        struct.pack(
            "<qii",
            (timestamp or 0) // 1_000_000,
            grid(lat or 0, 0, 1e6, -90000000, 90000000),
            grid(lon or 0, 0, 1e6, -180000000, 180000000),
        )
    )
    for i in range(count):
        level = levels[i * (len(levels) - 1) // max(count - 1, 1)]
        depth = level.get("depth_m")
        values = {m["quantity"]: m["value"] for m in level["measurements"]}
        temp, salt, speed = (
            values.get(q)
            for q in ("in_situ_temperature_deg_c", "practical_salinity_psu", "sound_speed_m_per_s")
        )
        flag = qc.FLAGS.index(level["level_qc"]) | (int(depth is None) << 3)
        frame.extend(
            struct.pack(
                "<HhHHB",
                grid(depth or 0, 0, 10, 0, 65535),
                -32768 if temp is None else grid(temp, 0, 100, -32767, 32767),
                65535 if salt is None else grid(salt, 0, 100, 0, 65534),
                65535 if speed is None else grid(speed, 1400, 10, 0, 65534),
                flag,
            )
        )
    frame.extend(bytes(164 - len(frame)))
    return bytes(frame) + struct.pack("<I", zlib.crc32(frame))
