"""Small on-demand wire fixtures, suitable for inspecting offline."""

import struct

from musubi_ocean import FIELDS, write_argo_netcdf

from ._mavlink_table import MESSAGES
from .sample_rig import cast_curve

SAMPLES = [
    dict(id="tlog_crc_and_dropout", label="MAVLink .tlog (CRC drop + 4.8s GPS silence)", filename="flight_swap.tlog"),
    dict(id="px4_ulog_ekf", label="PX4 .ulg (Clock jump & EKF drift)", filename="ekf_drift.ulg"),
    dict(id="ardupilot_bin_tail", label="ArduPilot .bin (Power-cut tail)", filename="bench_cut.bin"),
    dict(id="unknown_custom_uart", label="Custom UART Sensor (Scaffold Adapter)", filename="custom_sensor.bin"),
    dict(id="ocean_argo_cast", label="Argo NetCDF-3 profile", filename="argo_cast.nc"),
]


def crc16(frame, extra):
    crc = 0xFFFF
    for byte in (*frame, extra):
        tmp = byte ^ (crc & 0xFF)
        tmp ^= (tmp << 4) & 0xFF
        crc = (crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)
    return crc


def tlog_frame(msgid, seq, time_us, payload=None, v2=False):
    _, _, extra, size = MESSAGES[msgid]
    payload = bytes(size) if payload is None else payload
    if v2:
        header = bytes([len(payload), 0, 0, seq % 256, 1, 1]) + msgid.to_bytes(3, "little")
    else:
        header = bytes([len(payload), seq % 256, 1, 1, msgid])
    frame = header + payload
    return (
        struct.pack(">Q", time_us)
        + (b"\xfd" if v2 else b"\xfe")
        + frame
        + struct.pack("<H", crc16(frame, extra))
    )


def tlog_sample():
    parts = []
    seq = 0
    for tick in range(65):
        stamp = 1_700_000_000_000_000 + tick * 200_000
        ids = [74]
        if tick % 5 == 0:
            ids += [0, 193]
        if not 15 <= tick <= 37:
            ids.append(33)
        for msgid in ids:
            payload = None
            if msgid == 33:
                payload = struct.pack("<IiiiihhhH", tick * 200, 350000000 + tick * 4,
                                      1390000000 + tick * 6, 12000 + tick * 60, tick * 60, 0, 0, 0, 0)
            record = tlog_frame(msgid, seq, stamp, payload, v2=msgid == 193)
            if msgid == 74 and tick == 12:
                record = record[:-1] + bytes([record[-1] ^ 1])
            parts.append(record)
            seq += 2 if tick == 24 and msgid == 74 else 1
    return b"".join(parts)


def bin_sample():
    magic = b"\xa3\x95"

    def fmt(msgid, size, name, form, labels):
        return magic + b"\x80" + struct.pack("<BB4s16s64s", msgid, size, name, form, labels)

    return (
        fmt(128, 89, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns")
        + fmt(1, 23, b"GPS", b"QLLf", b"TimeUS,Lat,Lng,Alt")
        + b"".join(magic + b"\x01" + struct.pack("<Qiif", i * 200000, 350000000 + i, 1390000000 + i, 12.4 + i / 10) for i in range(6))
        + magic
        + b"\x01\x01"
    )


ULOG_MAGIC = b"ULog\x01\x12\x35"


def ulg_sample():
    def msg(tag, payload):
        return struct.pack("<Hc", len(payload), tag) + payload

    name = b"estimator_status"
    start = 5000000
    data = [
        ULOG_MAGIC + b"\x01" + struct.pack("<Q", start),
        msg(b"F", name + b":uint64_t timestamp;float innovation_ratio;"),
        msg(b"I", b"\x0c" + b"char[3] name" + b"sim"),
        msg(b"A", struct.pack("<BH", 0, 7) + name),
    ]
    topic = b"vehicle_global_position"
    data.extend([msg(b"F", topic + b":uint64_t timestamp;double lat;double lon;float alt;"),
                 msg(b"A", struct.pack("<BH", 0, 8) + topic)])
    for i in range(4):
        data.append(msg(b"D", struct.pack("<HQddf", 8, start + i * 200000,
                                          35. + i * .00001, 139. + i * .00001, 12. + i)))
    for at in (start, start + 200000, start - 50000, start + 690000):
        data.append(msg(b"D", struct.pack("<HQf", 7, at, 1.24)))
    data += [
        msg(b"L", b"4" + struct.pack("<Q", start + 700000) + b"EKF innovation warning"),
        msg(b"O", struct.pack("<H", 480)),
    ]
    return b"".join(data)


def ocean_sample():
    curve = cast_curve()
    levels = []
    for depth, temp, salinity, flag in zip(
        curve["depths_m"], curve["temp_c"], curve["salinity_psu"], curve["qc_flags"]
    ):
        pressure = round(depth * 1.007, 3)
        measurements = [
            dict(quantity=FIELDS[key], value=value, qc=flag, qc_reason=None, provenance="measured")
            for key, value in (("PRES", pressure), ("TEMP", temp), ("PSAL", salinity))
        ]
        levels.append(
            dict(
                depth_m=None,
                pressure_dbar=pressure,
                measurements=measurements,
                level_qc=flag,
                qc_reason_codes=[],
            )
        )
    profile = dict(
        profile_id=curve["cast_id"],
        platform_id="5900001",
        kind="observed",
        location=dict(
            lat_deg=35.0, lon_deg=139.0, depth_m=None, pressure_dbar=None, vertical_datum="sea_surface"
        ),
        timestamps=dict(
            observed_at=1_700_000_000_000_000, received_at=1_700_000_000_010, time_confidence=1.0
        ),
        levels=levels,
        argo=dict(data_mode="R", cycle_number=17),
    )
    return write_argo_netcdf(profile)


def sample_bytes(sample_id):
    factories = dict(
        tlog_crc_and_dropout=tlog_sample,
        ardupilot_bin_tail=bin_sample,
        px4_ulog_ekf=ulg_sample,
        ocean_argo_cast=ocean_sample,
        unknown_custom_uart=lambda: b"\xa5\x00\xffP,T,0123\r\n\xa5\x01\xffP,T,0128\r\n",
    )
    if sample_id not in factories:
        raise ValueError("unknown sample log")
    return factories[sample_id]()
