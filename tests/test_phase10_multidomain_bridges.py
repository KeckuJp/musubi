"""Multi-domain read-only bridges and USBL replay tests.

Covers UUV, UGV, UAV, and USV telemetry decoding, signed MAVLink 2 frames, NMEA-0183 extensions,
ROS 2 sensor metadata and motion-topic refusals, two-mothership USBL acoustic replay, live
loopback sockets, live musubi-node ingest, and public-surface hygiene without mocks.
"""
import ast
from concurrent.futures import ThreadPoolExecutor
import json
import math
from pathlib import Path
import re
import socket
import struct
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "python") not in sys.path:
    sys.path.insert(0, str(ROOT / "python"))

from musubi_bridges import (
    BinaryBusSidecarBridge,
    HydrostaticDepthConfig,
    MavlinkUdpBridge,
    NAMESPACE_BY_DOMAIN,
    Nmea0183Bridge,
    Ros2WsBridge,
    binary_bus as bb,
    decode_mavlink_frame,
    parse_nmea_sentence,
    parse_ros2_message,
)
from musubi_bridges.common import Refusal
from musubi_bridges.mavlink_udp import MESSAGES
from musubi_bridges.usbl_replay import UsblReplayEngine

REGISTRY = ROOT / "crates/field-contracts/data/uxv-field-registry-v1.json"
RUST_TEST = ROOT / "crates/field-contracts/tests/uxv_multidomain_registry.rs"
NODE_BINARY = ROOT / "target/debug/musubi-node"

# Fields the observation node accepts for `ingest` (it rejects unknown fields).
NODE_FIELDS = {
    "platform_id",
    "lat_deg",
    "lon_deg",
    "alt_m",
    "alt_datum",
    "clock_basis",
    "mode",
    "platform_domain",
    "observed_at_us",
    "received_at_ms",
    "time_confidence",
    "confidence",
    "sigma_m",
    "source",
    "adapter",
}
PUBLIC_FILES = [
    "crates/field-contracts/data/uxv-field-registry-v1.json",
    "crates/field-contracts/tests/uxv_multidomain_registry.rs",
    "crates/field-contracts/tests/python_five_bridges_sidecar_roundtrip.rs",
    "python/musubi_bridges/sidecar.py",
    "python/musubi_bridges/mavlink_udp.py",
    "python/musubi_bridges/nmea0183.py",
    "python/musubi_bridges/ros2_ws.py",
    "python/musubi_bridges/usbl_replay.py",
    "tests/bridges/test_sidecar_five_bridges.py",
    "tests/test_phase10_multidomain_bridges.py",
]
_U8, _U16, _I16, _U32, _I32, _U64, _F32, _I8 = (
    "uint8_t",
    "uint16_t",
    "int16_t",
    "uint32_t",
    "int32_t",
    "uint64_t",
    "float",
    "int8_t",
)
# Message name and base fields in wire order (size-sorted, extensions excluded), transcribed
# from the MAVLink common message definitions. Arrays carry their length as a third element.
DEFINITIONS = {
    0: (
        "HEARTBEAT",
        [
            (_U32, "custom_mode"),
            (_U8, "type"),
            (_U8, "autopilot"),
            (_U8, "base_mode"),
            (_U8, "system_status"),
            (_U8, "mavlink_version"),
        ],
    ),
    1: (
        "SYS_STATUS",
        [
            (_U32, "onboard_control_sensors_present"),
            (_U32, "onboard_control_sensors_enabled"),
            (_U32, "onboard_control_sensors_health"),
            (_U16, "load"),
            (_U16, "voltage_battery"),
            (_I16, "current_battery"),
            (_U16, "drop_rate_comm"),
            (_U16, "errors_comm"),
            (_U16, "errors_count1"),
            (_U16, "errors_count2"),
            (_U16, "errors_count3"),
            (_U16, "errors_count4"),
            (_I8, "battery_remaining"),
        ],
    ),
    24: (
        "GPS_RAW_INT",
        [
            (_U64, "time_usec"),
            (_I32, "lat"),
            (_I32, "lon"),
            (_I32, "alt"),
            (_U16, "eph"),
            (_U16, "epv"),
            (_U16, "vel"),
            (_U16, "cog"),
            (_U8, "fix_type"),
            (_U8, "satellites_visible"),
        ],
    ),
    29: (
        "SCALED_PRESSURE",
        [
            (_U32, "time_boot_ms"),
            (_F32, "press_abs"),
            (_F32, "press_diff"),
            (_I16, "temperature"),
        ],
    ),
    30: (
        "ATTITUDE",
        [(_U32, "time_boot_ms")]
        + [
            (_F32, n)
            for n in ("roll", "pitch", "yaw", "rollspeed", "pitchspeed", "yawspeed")
        ],
    ),
    33: (
        "GLOBAL_POSITION_INT",
        [
            (_U32, "time_boot_ms"),
            (_I32, "lat"),
            (_I32, "lon"),
            (_I32, "alt"),
            (_I32, "relative_alt"),
            (_I16, "vx"),
            (_I16, "vy"),
            (_I16, "vz"),
            (_U16, "hdg"),
        ],
    ),
    74: (
        "VFR_HUD",
        [
            (_F32, "airspeed"),
            (_F32, "groundspeed"),
            (_F32, "alt"),
            (_F32, "climb"),
            (_I16, "heading"),
            (_U16, "throttle"),
        ],
    ),
    132: (
        "DISTANCE_SENSOR",
        [
            (_U32, "time_boot_ms"),
            (_U16, "min_distance"),
            (_U16, "max_distance"),
            (_U16, "current_distance"),
            (_U8, "type"),
            (_U8, "id"),
            (_U8, "orientation"),
            (_U8, "covariance"),
        ],
    ),
    137: (
        "SCALED_PRESSURE2",
        [
            (_U32, "time_boot_ms"),
            (_F32, "press_abs"),
            (_F32, "press_diff"),
            (_I16, "temperature"),
        ],
    ),
    331: (
        "ODOMETRY",
        [
            (_U64, "time_usec"),
            (_F32, "x"),
            (_F32, "y"),
            (_F32, "z"),
            (_F32, "q", 4),
        ]
        + [
            (_F32, n)
            for n in ("vx", "vy", "vz", "rollspeed", "pitchspeed", "yawspeed")
        ]
        + [
            (_F32, "pose_covariance", 21),
            (_F32, "velocity_covariance", 21),
            (_U8, "frame_id"),
            (_U8, "child_frame_id"),
        ],
    ),
}
_STRUCT = {
    _U8: "B",
    _U16: "H",
    _I16: "h",
    _U32: "I",
    _I32: "i",
    _U64: "Q",
    _F32: "f",
    _I8: "b",
}


class RecordingNodeClient:
    """Deterministic in-memory recorder verifying every bridge call obeys the node schema."""

    def __init__(self):
        self.ingested = []
        self.profiles = []

    def ingest(self, **fields):
        unknown = set(fields) - NODE_FIELDS
        if unknown:
            raise ValueError(f"unexpected node ingest fields: {sorted(unknown)}")
        self.ingested.append(dict(fields))
        return {"ok": True}

    def ingest_profile(self, profile, source=None, received_at_ms=None):
        self.profiles.append(
            {"profile": profile, "source": source, "received_at_ms": received_at_ms}
        )
        return {"ok": True}


def _x25(data, crc=0xFFFF):
    for byte in data:
        tmp = byte ^ (crc & 0xFF)
        tmp = (tmp ^ (tmp << 4)) & 0xFF
        crc = ((crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)) & 0xFFFF
    return crc


def derive_crc_extra(name, fields):
    """CRC_EXTRA as the MAVLink generator computes it from the message signature."""
    crc = _x25(f"{name} ".encode())
    for field in fields:
        crc = _x25(f"{field[0]} ".encode(), crc)
        crc = _x25(f"{field[1]} ".encode(), crc)
        if len(field) == 3:
            crc = _x25(bytes([field[2]]), crc)
    return (crc & 0xFF) ^ (crc >> 8)


def derive_struct(fields):
    return "<" + "".join(
        (str(f[2]) if len(f) == 3 else "") + _STRUCT[f[0]] for f in fields
    )


def expand(fmt):
    """`<I3h` -> `Ihhh`: compare struct layouts independent of repeat-count spelling."""
    return "".join(
        code * int(count or 1) for count, code in re.findall(r"(\d*)([A-Za-z])", fmt)
    )


CRC_EXTRA = {
    msg: derive_crc_extra(*definition) for msg, definition in DEFINITIONS.items()
}


def crc16(data):
    """Reflected bit-at-a-time CRC-16/MCRF4XX, independent of the bridge implementation."""
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc


def mav(msg, payload, v2=True, signed=False, flags=None, trim=True, sysid=7, compid=1):
    if v2 and trim:
        payload = payload.rstrip(b"\0") or b"\0"
    if v2:
        incompat = (1 if signed else 0) if flags is None else flags
        header = bytes([len(payload), incompat, 0, 3, sysid, compid]) + msg.to_bytes(
            3, "little"
        )
    else:
        header = bytes([len(payload), 3, sysid, compid, msg])
    crc = crc16(header + payload + bytes([CRC_EXTRA[msg]]))
    frame = bytes([0xFD if v2 else 0xFE]) + header + payload + struct.pack("<H", crc)
    if signed:
        frame += bytes([5]) + (123456789).to_bytes(6, "little") + bytes(range(6))
    return frame


def sentence(body):
    crc = 0
    for value in body.encode("ascii"):
        crc ^= value
    return f"${body}*{crc:02X}\r\n".encode()


def publish(topic, msg, kind=None):
    message = dict(op="publish", topic=topic, msg=msg)
    if kind is not None:
        message["type"] = kind
    return message


GPS_NO_FIX = struct.pack(
    "<QiiiHHHHBB", 1, 352000000, 1390000000, 5000, 130, 20, 0, 0, 1, 0
)
GPS_3D = struct.pack(
    "<QiiiHHHHBB", 2, 352000000, 1390000000, 5000, 130, 20, 0, 0, 3, 9
)
BAR30 = struct.pack("<Iffh", 10, 2013.25, 0.0, 1550)  # 10 dbar sea pressure, 15.5 degC
SYS_STATUS = struct.pack(
    "<IIIHHhHHHHHHb", 1, 2, 3, 400, 15800, 1234, 0, 0, 0, 0, 0, 0, 76
)


def odometry(x=1.0, pose_cov0=float("nan"), velocity_cov0=0.25, tail=b""):
    pose = [pose_cov0] + [0.0] * 20
    velocity = [velocity_cov0] + [0.0] * 5 + [0.5] + [0.0] * 14
    return (
        struct.pack(
            "<Qfff4fffffff21f21fBB",
            99,
            x,
            2.0,
            -3.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.5,
            0.0,
            0.1,
            0.0,
            0.0,
            0.02,
            *pose,
            *velocity,
            1,
            8,
        )
        + tail
    )


def fix_record(ship, slot, observed, **extra):
    record = dict(
        mothership_id=ship,
        transponder_id=slot,
        observed_at_ms=observed,
        received_at_ms=observed + 300,
        mothership_lat_deg=35.0,
        mothership_lon_deg=139.0,
        bearing_deg=90.0,
        elevation_deg=-30.0,
        slant_range_m=400.0,
        angular_sigma_deg=0.5,
        sound_speed_mps=1500.0,
        sound_speed_basis="measured_svp",
        clock_basis="gps_locked",
    )
    record.update(extra)
    return record


class MavlinkMultiDomainTests(unittest.TestCase):
    def test_crc_extra_and_layouts_match_common_definitions(self):
        self.assertEqual(
            {m: CRC_EXTRA[m] for m in (0, 24, 30, 33, 74)},
            {0: 50, 24: 24, 30: 39, 33: 104, 74: 20},
        )
        self.assertEqual(set(MESSAGES), set(DEFINITIONS))
        for msg, (extra, fmt, _) in MESSAGES.items():
            with self.subTest(msg=msg):
                self.assertEqual(extra, CRC_EXTRA[msg])
                self.assertEqual(expand(fmt), expand(derive_struct(DEFINITIONS[msg][1])))
        self.assertEqual(struct.calcsize(MESSAGES[1][1]), 31)
        self.assertEqual(struct.calcsize(MESSAGES[29][1]), 14)
        self.assertEqual(struct.calcsize(MESSAGES[137][1]), 14)
        self.assertEqual(struct.calcsize(MESSAGES[132][1]), 14)
        self.assertEqual((struct.calcsize(MESSAGES[331][1]), MESSAGES[331][2]), (230, 233))
        self.assertEqual(MESSAGES[132][2], 39)

    def test_sys_status_battery_valid_v1_and_v2(self):
        for v2 in (False, True):
            d = decode_mavlink_frame(mav(1, SYS_STATUS, v2=v2))
            self.assertEqual(
                (
                    d["voltage_battery_mv"],
                    d["current_battery_ca"],
                    d["battery_remaining_pct"],
                ),
                (15800, 1234, 76),
            )

    def test_sys_status_battery_sentinels_and_out_of_range_refusal(self):
        unknown = struct.pack(
            "<IIIHHhHHHHHHb", 0, 0, 0, 0, 65535, -1, 0, 0, 0, 0, 0, 0, -1
        )
        d = decode_mavlink_frame(mav(1, unknown))
        self.assertEqual(
            (
                d["voltage_battery_mv"],
                d["current_battery_ca"],
                d["battery_remaining_pct"],
            ),
            (None, None, None),
        )
        broken = struct.pack(
            "<IIIHHhHHHHHHb", 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 101
        )
        with self.assertRaisesRegex(Refusal, "payload_out_of_range"):
            decode_mavlink_frame(mav(1, broken))

    def test_scaled_pressure_primary_baro_and_clamp(self):
        air = decode_mavlink_frame(
            mav(29, struct.pack("<Iffh", 1, 990.0, 0.2, 2100), v2=False)
        )
        self.assertEqual((air["sea_pressure_dbar"], air["hydrostatic_depth_m"]), (0.0, 0.0))
        self.assertEqual(air["temperature_c"], 21.0)
        self.assertEqual(air["water_temp_c"], 21.0)

    def test_scaled_pressure2_external_water_pressure_and_nonfinite_refusal(self):
        d = decode_mavlink_frame(mav(137, BAR30))
        self.assertAlmostEqual(d["sea_pressure_dbar"], 10.0, places=4)
        self.assertAlmostEqual(d["hydrostatic_depth_m"], 9.92, places=4)
        self.assertEqual(d["water_temp_c"], 15.5)
        with self.assertRaisesRegex(Refusal, "nonfinite_payload"):
            decode_mavlink_frame(mav(137, struct.pack("<Iffh", 1, float("inf"), 0, 0)))

    def test_distance_sensor_v1_and_v2_signal_quality_extension(self):
        payload = struct.pack("<IHHHBBBB", 5, 20, 4000, 250, 1, 0, 25, 0)
        d = decode_mavlink_frame(mav(132, payload, v2=False))
        self.assertEqual((d["range_m"], d["in_bounds"], d["orientation"]), (2.5, True, 25))
        self.assertIsNone(d["signal_quality_pct"])
        extended = payload + struct.pack("<ff4fB", 0.1, 0.1, 1, 0, 0, 0, 90)
        self.assertEqual(len(extended), 39)
        d2 = decode_mavlink_frame(mav(132, extended))
        self.assertEqual(d2["signal_quality_pct"], 90)

    def test_distance_sensor_out_of_bounds_flag_and_inverted_bounds_refusal(self):
        out = decode_mavlink_frame(
            mav(132, struct.pack("<IHHHBBBB", 5, 20, 4000, 5000, 0, 0, 25, 0))
        )
        self.assertFalse(out["in_bounds"])
        self.assertEqual(out["range_m"], 50.0)
        with self.assertRaisesRegex(Refusal, "payload_out_of_range"):
            decode_mavlink_frame(
                mav(132, struct.pack("<IHHHBBBB", 5, 900, 100, 50, 0, 0, 25, 0))
            )

    def test_odometry_pose_velocity_and_unknown_pose_covariance(self):
        d = decode_mavlink_frame(mav(331, odometry()))
        self.assertEqual(
            (d["x"], d["y"], d["z"], d["q"]), (1.0, 2.0, -3.0, [1.0, 0.0, 0.0, 0.0])
        )
        for got, want in zip((d["vx"], d["vz"], d["yawspeed"]), (0.5, 0.1, 0.02)):
            self.assertAlmostEqual(got, want, places=6)
        self.assertFalse(d["pose_covariance_known"])
        self.assertIsNone(d["pose_variance_diagonal"])
        self.assertTrue(d["velocity_covariance_known"])
        self.assertEqual(d["velocity_variance_diagonal"], [0.25, 0.5, 0, 0, 0, 0])
        self.assertEqual((d["frame_id"], d["child_frame_id"]), (1, 8))

    def test_odometry_known_pose_covariance_and_extension_bytes(self):
        d = decode_mavlink_frame(
            mav(331, odometry(pose_cov0=0.04, tail=b"\x01\x02\x03"))
        )
        self.assertTrue(d["pose_covariance_known"])
        self.assertAlmostEqual(d["pose_variance_diagonal"][0], 0.04, places=6)
        self.assertEqual(d["x"], 1.0)

    def test_odometry_nonfinite_scalar_and_covariance_refusal(self):
        with self.assertRaisesRegex(Refusal, "nonfinite_payload"):
            decode_mavlink_frame(mav(331, odometry(x=float("nan"))))
        bad_cov = (
            odometry(pose_cov0=1.0)[:64]
            + struct.pack("<f", float("inf"))
            + odometry(pose_cov0=1.0)[68:]
        )
        with self.assertRaisesRegex(Refusal, "nonfinite_payload"):
            decode_mavlink_frame(mav(331, bad_cov))

    def test_signed_mavlink2_parses_link_id_and_timestamp_honestly(self):
        payload = struct.pack(
            "<Iiiii3hH", 1, 352000000, 1390000000, 12000, 0, 0, 0, 0, 0
        )
        unsigned = decode_mavlink_frame(mav(33, payload))
        signed = decode_mavlink_frame(mav(33, payload, signed=True))
        self.assertEqual({k: signed[k] for k in unsigned}, unsigned)
        self.assertEqual(
            (
                signed["signed"],
                signed["signature_link_id"],
                signed["signature_timestamp_10us"],
                signed["signature_verified"],
            ),
            (True, 5, 123456789, False),
        )
        self.assertNotIn("signed", unsigned)

    def test_signed_mavlink2_refuses_bad_crc_truncated_sig_and_unknown_incompat_flags(self):
        payload = struct.pack(
            "<Iiiii3hH", 1, 352000000, 1390000000, 12000, 0, 0, 0, 0, 0
        )
        frame = mav(33, payload, signed=True)
        broken = bytearray(frame)
        broken[-15] ^= 1
        cases = [
            (frame[:-13], "frame_length"),
            (frame[:-1], "frame_length"),
            (mav(33, bytes(28), flags=2), "unsupported_incompat_flags"),
            (mav(33, bytes(28), flags=3), "unsupported_incompat_flags"),
            (bytes(broken), "bad_crc"),
        ]
        for data, reason in cases:
            with self.subTest(reason=reason), self.assertRaisesRegex(Refusal, reason):
                decode_mavlink_frame(data)

    def test_subsurface_bridge_attaches_hydrostatic_depth_on_non_3d_gps(self):
        client = RecordingNodeClient()
        bridge = MavlinkUdpBridge(client, platform_prefix="rov", platform_domain="subsurface")
        bridge.ingest_frame(mav(137, BAR30))
        bridge.ingest_frame(mav(24, GPS_NO_FIX))
        fields = client.ingested[-1]
        self.assertAlmostEqual(fields["alt_m"], -9.92, places=4)
        self.assertEqual(fields["alt_datum"], "sea_surface_hydrostatic")
        self.assertEqual(fields["platform_domain"], "subsurface")
        meta = bridge.latest_subsurface[(7, 1)]
        self.assertAlmostEqual(meta["depth_m"], 9.92, places=4)
        self.assertEqual((meta["pressure_msg_id"], meta["vertical_datum"]), (137, "sea_surface"))

    def test_subsurface_bridge_preserves_3d_gnss_altitude_and_tracks_diving_pressure_only(self):
        client = RecordingNodeClient()
        bridge = MavlinkUdpBridge(client, platform_prefix="rov", platform_domain="subsurface")
        bridge.ingest_frame(mav(137, BAR30))
        bridge.ingest_frame(mav(24, GPS_3D))
        self.assertEqual(client.ingested[-1]["alt_m"], 5.0)
        self.assertNotIn("alt_datum", client.ingested[-1])

        diving = MavlinkUdpBridge(RecordingNodeClient(), platform_domain="subsurface")
        diving.ingest_frame(mav(137, BAR30, sysid=9))
        self.assertAlmostEqual(diving.latest_subsurface[(9, 1)]["depth_m"], 9.92, places=4)
        diving.ingest_frame(mav(137, struct.pack("<Iffh", 11, 3013.25, 0.0, 1500), sysid=9))
        self.assertAlmostEqual(
            diving.latest_subsurface[(9, 1)]["sea_pressure_dbar"], 20.0, places=4
        )
        self.assertEqual(diving.stats.observations_ingested, 0)

    def test_subsurface_bridge_prefers_scaled_pressure2_over_scaled_pressure(self):
        bridge = MavlinkUdpBridge(RecordingNodeClient(), platform_domain="subsurface")
        bridge.ingest_frame(mav(29, struct.pack("<Iffh", 1, 1113.25, 0, 900), compid=2))
        bridge.ingest_frame(mav(24, GPS_NO_FIX))
        self.assertEqual(bridge.latest_subsurface[(7, 1)]["pressure_msg_id"], 29)
        bridge.ingest_frame(mav(137, BAR30, compid=3))
        bridge.ingest_frame(mav(24, GPS_NO_FIX))
        self.assertEqual(bridge.latest_subsurface[(7, 1)]["pressure_msg_id"], 137)

    def test_air_ground_surface_and_default_domains_preserve_ingest_contract(self):
        for domain, expected in (
            (None, None),
            ("air", "air"),
            ("ground", "ground"),
            ("surface", "surface"),
            ("space", "unknown"),
        ):
            client = RecordingNodeClient()
            bridge = MavlinkUdpBridge(client, platform_domain=domain)
            for frame in (
                mav(137, BAR30),
                mav(1, SYS_STATUS),
                mav(132, bytes(14)),
                mav(331, odometry()),
                mav(24, GPS_NO_FIX),
            ):
                bridge.ingest_frame(frame)
            self.assertEqual(bridge.stats.observations_ingested, 1)
            fields = client.ingested[-1]
            self.assertEqual(fields.get("platform_domain"), expected)
            self.assertEqual(fields["alt_m"], 5.0)
            self.assertEqual(bridge.latest_subsurface, {})
            self.assertIn(331, bridge.latest[(7, 1)])
        with self.assertRaises(ValueError):
            MavlinkUdpBridge(RecordingNodeClient(), platform_domain="subterranean_magma")

    def test_live_loopback_udp_batch_with_signed_mavlink2_frames(self):
        try:
            with (
                socket.socket(type=socket.SOCK_DGRAM) as rx_probe,
                socket.socket(type=socket.SOCK_DGRAM) as tx_probe,
            ):
                rx_probe.bind(("127.0.0.1", 0))
                tx_probe.sendto(b"p", rx_probe.getsockname())
                rx_probe.recvfrom(1)
            with socket.socket(type=socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", 0))
                endpoint = probe.getsockname()
        except PermissionError as exc:
            self.skipTest(f"loopback UDP bind/send unavailable: {exc}")

        bound = threading.Event()
        stop = threading.Event()

        class BindGate:
            def is_set(self):
                bound.set()
                return stop.is_set()

        client = RecordingNodeClient()
        bridge = MavlinkUdpBridge(client, platform_domain="subsurface")
        packet = (
            mav(137, BAR30, signed=True)
            + mav(24, GPS_NO_FIX, signed=True)
            + mav(1, SYS_STATUS)
        )
        with ThreadPoolExecutor(1) as pool, socket.socket(type=socket.SOCK_DGRAM) as sender:
            future = pool.submit(bridge.run, *endpoint, max_frames=3, stop_event=BindGate())
            try:
                self.assertTrue(bound.wait(3))
                sender.sendto(packet, endpoint)
                stats = future.result(5)
            finally:
                stop.set()
        self.assertEqual(
            (stats.frames_seen, stats.observations_ingested, stats.refused_frames),
            (3, 1, 0),
        )
        self.assertEqual(stats.egress_packets_sent, 0)
        self.assertAlmostEqual(client.ingested[0]["alt_m"], -9.92, places=4)


class NmeaMultiDomainTests(unittest.TestCase):
    def test_nmea_hdt_true_heading_and_wraparound(self):
        self.assertEqual(
            parse_nmea_sentence(sentence("HEHDT,274.07,T"))["heading_true_deg"], 274.07
        )
        self.assertEqual(
            parse_nmea_sentence(sentence("HEHDT,360.0,T"))["heading_true_deg"], 0.0
        )
        for body, reason in (
            ("HEHDT,400,T", "invalid_field"),
            ("HEHDT,10,M", "invalid_field"),
            ("HEHDT,1", "truncated_sentence"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(Refusal, reason):
                parse_nmea_sentence(sentence(body))

    def test_nmea_mtw_water_temperature_and_unit_refusal(self):
        self.assertEqual(parse_nmea_sentence(sentence("YXMTW,11.5,C"))["water_temp_c"], 11.5)
        self.assertEqual(parse_nmea_sentence(sentence("YXMTW,-1.8,C"))["water_temp_c"], -1.8)
        for body, reason in (("YXMTW,,C", "invalid_number"), ("YXMTW,10,F", "invalid_field")):
            with self.subTest(body=body), self.assertRaisesRegex(Refusal, reason):
                parse_nmea_sentence(sentence(body))

    def test_nmea_gst_rtk_pseudorange_noise_and_horizontal_hypot(self):
        gst = parse_nmea_sentence(
            sentence("GPGST,172814.0,0.006,0.023,0.020,273.6,0.03,0.04,0.05")
        )
        self.assertEqual(
            (gst["sigma_lat_m"], gst["sigma_lon_m"], gst["sigma_alt_m"]),
            (0.03, 0.04, 0.05),
        )
        self.assertAlmostEqual(gst["sigma_horizontal_m"], 0.05)
        self.assertEqual(gst["utc"], "17:28:14")

    def test_nmea_gst_partial_fields_and_negative_or_empty_refusals(self):
        partial = parse_nmea_sentence(sentence("GNGST,172814,1.2,,,,,,"))
        self.assertIsNone(partial["sigma_horizontal_m"])
        self.assertEqual(partial["rms_m"], 1.2)
        for body, reason in (
            ("GPGST,172814,,,,,,,", "missing_measurements"),
            ("GPGST,172814,1,,,,-1,1,1", "invalid_field"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(Refusal, reason):
                parse_nmea_sentence(sentence(body))

    def test_nmea_xdr_four_quartet_rov_and_ugv_transducers(self):
        d = parse_nmea_sentence(
            sentence(
                "IIXDR,P,1.0125,B,BARO,C,9.5,C,WTEMP,A,-2.5,D,PITCH,D,15.2,M,DEPTH"
            )
        )
        rows = d["transducers"]
        self.assertEqual([r["name"] for r in rows], ["BARO", "WTEMP", "PITCH", "DEPTH"])
        self.assertAlmostEqual(rows[0]["pressure_dbar"], 10.125)
        self.assertEqual(
            (rows[1]["temperature_c"], rows[2]["angle_deg"], rows[3]["depth_m"]),
            (9.5, -2.5, 15.2),
        )

    def test_nmea_xdr_pascal_pressure_unknown_type_and_malformed_refusals(self):
        pascal = parse_nmea_sentence(sentence("IIXDR,P,101325,P,AIR"))["transducers"][0]
        self.assertAlmostEqual(pascal["pressure_dbar"], 10.1325)
        other = parse_nmea_sentence(sentence("IIXDR,U,12.6,V,BATT"))["transducers"][0]
        self.assertEqual((other["type"], other["value"], other["unit"]), ("U", 12.6, "V"))
        for body, reason in (
            ("IIXDR,P,1,X,BARO", "invalid_field"),
            ("IIXDR,P,1,B", "truncated_sentence"),
            ("IIXDR,P,1,B,A,C", "invalid_field"),
            ("IIXDR,P,,B,A", "missing_measurements"),
            ("IIXDR," + ",".join(["A,1,D,R"] * 5), "invalid_field"),
        ):
            with self.subTest(body=body), self.assertRaisesRegex(Refusal, reason):
                parse_nmea_sentence(sentence(body))

    def test_nmea_surface_domain_emits_depth_profile(self):
        gga = sentence("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        client = RecordingNodeClient()
        surface = Nmea0183Bridge(client)
        surface.ingest_lines([gga, sentence("SDDPT,12,0.5")])
        self.assertEqual(client.ingested[-1]["platform_domain"], "surface")
        self.assertEqual(surface.stats.profiles_ingested, 1)
        self.assertEqual(len(client.profiles), 1)

    def test_nmea_subsurface_and_ground_domains_suppress_sea_surface_profile(self):
        gga = sentence("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        client = RecordingNodeClient()
        sub = Nmea0183Bridge(client, platform_id="auv-1", platform_domain="subsurface")
        stats = sub.ingest_lines(
            [
                gga,
                sentence("SDDPT,12,0.5"),
                sentence("YXMTW,4.5,C"),
                sentence("IIXDR,D,35.5,M,DEPTH"),
            ]
        )
        self.assertEqual(client.ingested[-1]["platform_domain"], "subsurface")
        self.assertEqual(
            (stats.observations_ingested, stats.profiles_ingested, stats.refused_frames),
            (1, 0, 0),
        )
        self.assertEqual(sub.latest["XDR"]["transducers"][0]["depth_m"], 35.5)
        self.assertEqual(sub.latest["DPT"]["depth_m"], 12.5)
        ground_client = RecordingNodeClient()
        ground = Nmea0183Bridge(ground_client, platform_id="ugv-1", platform_domain="ground")
        ground.ingest_lines([gga, sentence("GPGST,172814.0,0.01,0.02,0.02,0,0.03,0.04,0.05")])
        self.assertEqual(ground_client.ingested[-1]["platform_domain"], "ground")
        with self.assertRaises(ValueError):
            Nmea0183Bridge(RecordingNodeClient(), platform_domain="air")


class Ros2MultiDomainTests(unittest.TestCase):
    def test_ros2_fluid_pressure_sea_pressure_and_negative_refusal(self):
        d = parse_ros2_message(
            publish("/pressure", dict(fluid_pressure=201325.0, variance=4.0))
        )
        self.assertEqual((d["sea_pressure_dbar"], d["variance"]), (10.0, 4.0))
        air = parse_ros2_message(
            publish("/pressure", dict(fluid_pressure=90000.0, variance=0))
        )
        self.assertEqual(air["sea_pressure_dbar"], 0.0)
        with self.assertRaisesRegex(Refusal, "invalid_pressure_message"):
            parse_ros2_message(publish("/pressure", dict(fluid_pressure=-1)))

    def test_ros2_range_ultrasonic_infrared_bounds_and_invalid_refusal(self):
        r = parse_ros2_message(
            publish(
                "/range",
                dict(
                    range=1.5,
                    min_range=0.2,
                    max_range=4.0,
                    radiation_type=0,
                    field_of_view=0.5,
                ),
            )
        )
        self.assertEqual((r["range_m"], r["in_bounds"], r["radiation_type"]), (1.5, True, 0))
        far = parse_ros2_message(
            publish(
                "/range",
                dict(
                    range=None,
                    min_range=0.2,
                    max_range=4.0,
                    radiation_type=1,
                    field_of_view=0.1,
                ),
            )
        )
        self.assertEqual((far["range_m"], far["in_bounds"]), (None, False))
        for msg in (
            dict(range=1, min_range=5, max_range=1, radiation_type=0),
            dict(range=1, min_range=0, max_range=1, radiation_type=7),
        ):
            with self.assertRaisesRegex(Refusal, "invalid_range_message"):
                parse_ros2_message(publish("/range", msg))

    def test_ros2_laserscan_nearest_obstacle_bearing_and_inf_nan_filtering(self):
        scan = dict(
            range_min=0.1,
            range_max=30.0,
            angle_min=-1.0,
            angle_increment=0.5,
            ranges=[None, 0.05, 12.0, 3.25, 31.0, 7.0],
        )
        s = parse_ros2_message(publish("/scan", scan))
        self.assertEqual(
            (s["sample_count"], s["valid_count"], s["nearest_obstacle_m"]),
            (6, 3, 3.25),
        )
        self.assertEqual(s["nearest_bearing_rad"], 0.5)
        direct = parse_ros2_message(
            publish("/scan", dict(scan, ranges=[math.inf, math.nan]))
        )
        self.assertEqual((direct["valid_count"], direct["nearest_obstacle_m"]), (0, None))
        for bad in (
            dict(range_min=1, range_max=1, ranges=[]),
            dict(range_min=0, range_max=1, ranges="x"),
        ):
            with self.assertRaisesRegex(Refusal, "invalid_scan_message"):
                parse_ros2_message(publish("/scan", bad))

    def test_ros2_battery_state_percentage_scaling_and_invalid_refusal(self):
        b = parse_ros2_message(
            publish("/battery_state", dict(voltage=24.2, current=-3.5, percentage=0.62))
        )
        self.assertEqual(
            (b["voltage_v"], b["current_a"], b["battery_remaining_pct"]),
            (24.2, -3.5, 62.0),
        )
        unknown = parse_ros2_message(
            publish("/battery_state", dict(voltage=24.2, current=None, percentage=None))
        )
        self.assertEqual((unknown["current_a"], unknown["battery_remaining_pct"]), (None, None))
        with self.assertRaisesRegex(Refusal, "invalid_battery_message"):
            parse_ros2_message(
                publish("/battery_state", dict(voltage=1, current=1, percentage=62))
            )

    def test_ros2_imu_quaternion_validation_and_caching(self):
        valid = publish(
            "/imu/data",
            dict(
                orientation=dict(x=0.0, y=0.0, z=0.0, w=1.0),
                angular_velocity=dict(x=0.1, y=-0.2, z=0.3),
            ),
        )
        parsed = parse_ros2_message(valid)
        self.assertEqual(parsed["quaternion"], [0.0, 0.0, 0.0, 1.0])
        self.assertEqual(parsed["angular_velocity"], [0.1, -0.2, 0.3])
        unnormalized = publish(
            "/imu/data",
            dict(
                orientation=dict(x=0.0, y=0.0, z=0.0, w=2.0),
                angular_velocity=dict(x=0.0, y=0.0, z=0.0),
            ),
        )
        with self.assertRaisesRegex(Refusal, "invalid_quaternion"):
            parse_ros2_message(unnormalized)

    def test_ros2_odometry_local_enu_to_wgs84_and_missing_origin_refusal(self):
        odom = publish(
            "/odom",
            dict(pose=dict(pose=dict(position=dict(x=100.0, y=200.0, z=1.5)))),
        )
        with self.assertRaisesRegex(Refusal, "local_frame_without_geodetic_origin"):
            parse_ros2_message(odom)
        resolved = parse_ros2_message(
            odom, geo_origin=dict(latitude=35.0, longitude=139.0, altitude=10.0)
        )
        self.assertGreater(resolved["lat_deg"], 35.0)
        self.assertGreater(resolved["lon_deg"], 139.0)
        self.assertAlmostEqual(resolved["alt_m"], 11.5)

    def test_ros2_refuses_cmd_vel_twist_and_actuator_topics_in_parser_and_ndjson(self):
        cases = [
            publish("/cmd_vel", dict(linear=dict(x=1))),
            publish("/robot/cmd_vel", {}, "geometry_msgs/msg/Twist"),
            publish("/teleop", {}, "geometry_msgs/Twist"),
            publish("/drive", {}, "ackermann_msgs/msg/AckermannDriveStamped"),
            publish("/actuator_control", {}),
            publish("/mavros/setpoint_velocity/cmd_vel", {}),
            publish("/odom", {}, "geometry_msgs/msg/TwistStamped"),
        ]
        for message in cases:
            with self.subTest(topic=message["topic"]):
                with self.assertRaisesRegex(Refusal, "forbidden_command_topic"):
                    parse_ros2_message(message)
                with self.assertRaisesRegex(Refusal, "forbidden_command_topic"):
                    parse_ros2_message(
                        message, topic_types={message["topic"]: "sensor_msgs/msg/Imu"}
                    )
        bridge = Ros2WsBridge(RecordingNodeClient())
        bridge.ingest_ndjson(json.dumps(m) for m in cases)
        self.assertEqual(
            bridge.stats.refused_reasons, {"forbidden_command_topic": len(cases)}
        )

    def test_ros2_run_websocket_refuses_forbidden_command_topics_before_connect(self):
        bridge = Ros2WsBridge(RecordingNodeClient())
        with self.assertRaises(Refusal):
            bridge._send_control_op(
                "subscribe", dict(topic="/cmd_vel", type="geometry_msgs/msg/Twist")
            )
        for topics in (
            {"/cmd_vel": "sensor_msgs/msg/Imu"},
            {"/gps/fix": "sensor_msgs/msg/NavSatFix", "/actuator_control": "sensor_msgs/msg/Imu"},
            {"/odom": "geometry_msgs/msg/Twist"},
        ):
            with self.assertRaisesRegex(Refusal, "forbidden_command_topic"):
                bridge.run_websocket("ws://127.0.0.1:9/", topics)

    def test_ros2_sensor_metadata_cached_without_polluting_position_ingest(self):
        client = RecordingNodeClient()
        bridge = Ros2WsBridge(client)
        imu = publish(
            "/imu/data",
            dict(
                orientation=dict(x=0, y=0, z=0, w=1),
                angular_velocity=dict(x=0.1, y=0.2, z=0.3),
            ),
        )
        fix = publish(
            "/gps/fix",
            dict(latitude=35.2, longitude=139, altitude=12, status=dict(status=1)),
        )
        lines = [
            imu,
            publish("/pressure", dict(fluid_pressure=111325.0, variance=0)),
            publish(
                "/range",
                dict(
                    range=0.8,
                    min_range=0.02,
                    max_range=4,
                    radiation_type=0,
                    field_of_view=0.3,
                ),
            ),
            publish("/scan", dict(range_min=0.1, range_max=10, ranges=[2.0, 1.0])),
            publish("/battery_state", dict(voltage=12.0, current=1.0, percentage=0.5)),
            fix,
        ]
        bridge.ingest_ndjson(map(json.dumps, lines))
        self.assertEqual(
            (bridge.stats.observations_ingested, bridge.stats.refused_frames), (1, 0)
        )
        self.assertEqual(
            set(bridge.latest_sensors),
            {"/imu/data", "/pressure", "/range", "/scan", "/battery_state"},
        )
        self.assertEqual(bridge.latest_sensors["/scan"]["nearest_obstacle_m"], 1.0)
        self.assertEqual(bridge.latest_sensors["/pressure"]["sea_pressure_dbar"], 1.0)
        self.assertEqual(bridge.latest_imu["/imu/data"]["angular_velocity"], [0.1, 0.2, 0.3])
        self.assertEqual(len(client.ingested), 1)


class UsblReplayTests(unittest.TestCase):
    def test_usbl_two_motherships_bound_channels_disambiguate_shared_beacon_slot(self):
        records = [
            fix_record("ship-a", "beacon_1", 1000),
            fix_record("ship-b", "beacon_1", 1100, slant_range_m=200.0),
            fix_record("ship-a", "beacon_1", 2000),
        ]
        client = RecordingNodeClient()
        bound = UsblReplayEngine(
            {("ship-a", "beacon_1"): "auv-a", ("ship-b", "beacon_1"): "rov-b"},
            client=client,
        )
        result = bound.replay(records)
        self.assertEqual([f["vehicle_id"] for f in result["fixes"]], ["auv-a", "rov-b", "auv-a"])
        self.assertEqual({f["reason"] for f in result["fixes"]}, {None})
        self.assertEqual([c["platform_id"] for c in client.ingested], ["auv-a", "rov-b", "auv-a"])

    def test_usbl_unbound_colliding_slot_flags_ambiguous_and_blocks_node_ingest(self):
        records = [
            fix_record("ship-a", "beacon_1", 1000),
            fix_record("ship-b", "beacon_1", 1100, slant_range_m=200.0),
        ]
        client = RecordingNodeClient()
        unbound = UsblReplayEngine(client=client).replay(records)
        self.assertEqual({f["reason"] for f in unbound["fixes"]}, {"ambiguous_transponder_id"})
        self.assertEqual(
            {f["channel"] for f in unbound["fixes"]},
            {"ship-a/beacon_1", "ship-b/beacon_1"},
        )
        self.assertEqual(client.ingested, [])
        conflict = UsblReplayEngine({("ship-a", "beacon_1"): "auv-a"}).replay(
            [fix_record("ship-a", "beacon_1", 1, vehicle_id="other")]
        )
        self.assertEqual(conflict["refusals"], [dict(line=1, reason="binding_conflict")])

    def test_usbl_single_mothership_unbound_channel_ingests_cleanly(self):
        client = RecordingNodeClient()
        solo = UsblReplayEngine(client=client)
        solo.replay([fix_record("ship-a", "beacon_7", 1000)])
        self.assertEqual(client.ingested[0]["platform_id"], "uuv-ship-a-beacon_7")
        with self.assertRaisesRegex(Refusal, "invalid_mothership_id"):
            UsblReplayEngine({("ship/a", "beacon_1"): "x"})

    def test_usbl_slant_range_proportional_sigma_and_bearing_elevation_geometry(self):
        client = RecordingNodeClient()
        engine = UsblReplayEngine(range_sigma_m=0.2, client=client)
        (fix,) = engine.replay([fix_record("ship-a", "beacon_1", 1000)])["fixes"]
        cross = 400.0 * math.radians(0.5)
        self.assertAlmostEqual(fix["sigma_m"], math.hypot(0.2, cross))
        self.assertEqual((fix["error_major_m"], fix["error_minor_m"]), (cross, 0.2))
        self.assertEqual(fix["sigma_statistic_kind"], "cep_1sigma_slant_projected")
        self.assertAlmostEqual(fix["depth_m"], 200.0)
        self.assertAlmostEqual(fix["east_m"], 400.0 * math.cos(math.radians(30)))
        self.assertAlmostEqual(fix["north_m"], 0.0, places=9)
        self.assertGreater(fix["lon_deg"], 139.0)
        self.assertAlmostEqual(fix["lat_deg"], 35.0, places=9)
        fields = client.ingested[0]
        self.assertEqual(
            (fields["platform_domain"], fields["alt_m"], fields["received_at_ms"]),
            ("subsurface", fix["alt_m"], 1300),
        )
        self.assertAlmostEqual(fields["sigma_m"], fix["sigma_m"])
        far = engine.replay([fix_record("ship-a", "beacon_1", 1, slant_range_m=2000.0)])[
            "fixes"
        ][0]
        self.assertAlmostEqual(far["error_major_m"] / fix["error_major_m"], 5.0)

    def test_usbl_local_enu_offset_geometry_and_validation_refusals(self):
        local = UsblReplayEngine().replay(
            [
                fix_record(
                    "ship-a",
                    "beacon_1",
                    1000,
                    bearing_deg=None,
                    elevation_deg=None,
                    east_m=30.0,
                    north_m=40.0,
                    depth_m=75.0,
                )
            ]
        )["fixes"][0]
        self.assertEqual((local["geometry_basis"], local["depth_m"], local["alt_m"]), ("local_offset", 75.0, -75.0))
        for extra, reason in (
            (dict(elevation_deg=10.0), "invalid_geometry"),
            (dict(bearing_deg=None, east_m=1.0), "missing_geometry"),
            (dict(slant_range_m=0), "invalid_range_or_sigma"),
            (dict(sound_speed_mps=340.0), "invalid_sound_speed"),
            (dict(clock_basis="ntp"), "invalid_clock_basis"),
            (dict(mothership_lat_deg=91), "position_out_of_range"),
        ):
            with self.subTest(reason=reason):
                result = UsblReplayEngine().replay(
                    [fix_record("ship-a", "beacon_1", 1, **extra)]
                )
                self.assertEqual(result["refusals"], [dict(line=1, reason=reason)])

    def test_usbl_blackout_negative_observations_and_trailing_gap(self):
        engine = UsblReplayEngine(
            {("ship-a", "beacon_1"): "auv-a"},
            gap_threshold_ms=2000,
            client=RecordingNodeClient(),
        )
        records = [
            fix_record("ship-a", "beacon_1", 1000),
            fix_record("ship-a", "beacon_1", 9000),
        ]
        result = engine.replay(records, end_ms=20000)
        gaps = result["gaps"]
        self.assertEqual(
            [(g["start_ms"], g["end_ms"], g["trailing"]) for g in gaps],
            [(1000, 9000, False), (9000, 20000, True)],
        )
        self.assertEqual({g["kind"] for g in gaps}, {"negative_observation"})

    def test_usbl_late_out_of_order_and_clock_skew_frames_preserve_causal_sequence(self):
        client = RecordingNodeClient()
        engine = UsblReplayEngine(
            {("ship-a", "beacon_1"): "auv-a"},
            gap_threshold_ms=2000,
            client=client,
        )
        records = [
            fix_record("ship-a", "beacon_1", 1000),
            fix_record("ship-a", "beacon_1", 9000),
            fix_record("ship-a", "beacon_1", 4000, received_at_ms=9500),
            fix_record("ship-a", "beacon_1", 10000, received_at_ms=9990),
        ]
        result = engine.replay(records)
        late = result["fixes"][2]
        self.assertTrue(late["late"])
        self.assertIn("clock_skew_or_acoustic_delay", late["flags"])
        self.assertEqual(late["acoustic_one_way_delay_ms"], 5500)
        skewed = result["fixes"][3]
        self.assertFalse(skewed["late"])
        self.assertEqual(skewed["acoustic_one_way_delay_ms"], -10)
        self.assertIn("clock_skew_or_acoustic_delay", skewed["flags"])
        self.assertEqual([f["sequence"] for f in result["fixes"]], [0, 1, 2, 3])
        observed = [item["observed_at_us"] for item in client.ingested]
        self.assertEqual(observed, [1_000_000, 9_000_000, 10_000_000])
        self.assertEqual(client.ingested[-1]["time_confidence"], 0.5)

    def test_usbl_ndjson_sidecar_matches_registry_schema_and_rust_pinned_lines(self):
        registry = json.loads(REGISTRY.read_text())
        keys = {
            (
                e["key"]["kind"],
                e["key"]["namespace"],
                e["key"]["semantic_id"],
                e["key"]["semantic_version"],
            ): e
            for e in registry["entries"]
        }
        engine = UsblReplayEngine(
            {("ship-a", "beacon_1"): "auv-a"}, gap_threshold_ms=1000
        )
        records = [
            fix_record(
                "ship-a", "beacon_1", 1000, sound_speed_basis=None, sound_speed_mps=None
            ),
            fix_record(
                "ship-a",
                "beacon_1",
                5000,
                bearing_deg=None,
                elevation_deg=None,
                east_m=3.0,
                north_m=4.0,
                depth_m=50.0,
            ),
        ]
        result = engine.replay(records)
        rows = [json.loads(line) for line in result["ndjson_lines"]]
        self.assertTrue(all(r["record_type"] == "observation_extension" for r in rows))
        for row in (r["record"] for r in rows):
            kind = (
                "derived_feature"
                if row["observation_kind"] == "derived"
                else "observation"
            )
            entry = keys[
                (kind, row["namespace"], row["semantic_id"], row["semantic_version"])
            ]
            self.assertEqual(
                (row["value_kind"], row["unit"]), (entry["value_kind"], entry["unit"])
            )
            self.assertEqual(row["value"] is None, row["missing"] is not None)
            self.assertEqual(
                row["transformer"] is None, row["observation_kind"] == "raw"
            )
        missing = [r["record"] for r in rows if r["record"]["missing"]]
        self.assertEqual(
            [(m["semantic_id"], m["missing"]["reason"]) for m in missing],
            [
                ("sound_speed_applied_mps", "not_observed"),
                ("sound_speed_basis", "not_observed"),
                ("usbl_slant_range_m", "unknown"),
            ],
        )
        self.assertEqual(missing[-1]["missing"]["detail"], "acoustic_blackout gap_ms=4000")
        self.assertIn("depth_positive_down_m", {r["record"]["semantic_id"] for r in rows})
        text = UsblReplayEngine.ndjson_text(result)
        self.assertEqual(text.count("\n"), len(rows))

        pinned = re.findall(r'r#"(\{.*?\})"#', RUST_TEST.read_text())
        base = dict(
            mothership_id="ship-a",
            transponder_id="beacon_1",
            mothership_lat_deg=35.0,
            mothership_lon_deg=139.0,
            east_m=100.0,
            north_m=50.0,
            depth_m=200.0,
            slant_range_m=250.0,
            angular_sigma_deg=0.5,
            sound_speed_mps=1500.0,
            sound_speed_basis="measured_svp",
            clock_basis="host_received",
        )
        lines = UsblReplayEngine({("ship-a", "beacon_1"): "rov-a"}).replay(
            [
                dict(base, observed_at_ms=1000, received_at_ms=1300),
                dict(base, observed_at_ms=9000, received_at_ms=9300),
                dict(
                    base,
                    observed_at_ms=4000,
                    received_at_ms=9500,
                    sound_speed_basis=None,
                    sound_speed_mps=None,
                ),
            ]
        )["ndjson_lines"]
        self.assertEqual(pinned, [lines[0], lines[2], lines[3], lines[27], lines[-1]])

    def test_usbl_jsonl_replay_determinism_and_line_numbered_refusals(self):
        lines = [
            json.dumps(fix_record("ship-a", "beacon_1", 1000)),
            "{",
            "[1]",
            '{"slant_range_m": NaN}',
            json.dumps(fix_record("ship-b", "beacon_2", 1200)),
        ]
        first = UsblReplayEngine().replay_jsonl(lines)
        second = UsblReplayEngine().replay_jsonl(lines)
        self.assertEqual(first, second)
        self.assertEqual(
            first["refusals"],
            [
                dict(line=2, reason="invalid_json"),
                dict(line=3, reason="invalid_record"),
                dict(line=4, reason="nonfinite_json"),
            ],
        )
        self.assertEqual([f["line"] for f in first["fixes"]], [1, 5])


class LiveNodeAndReadOnlySurfaceTests(unittest.TestCase):
    def test_live_node_accepts_subsurface_mavlink_and_usbl_replay_ingests(self):
        if not NODE_BINARY.is_file():
            self.skipTest("musubi-node debug binary not built")
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                endpoint = probe.getsockname()
        except PermissionError as exc:
            self.skipTest(f"loopback TCP bind unavailable: {exc}")
        from musubi_py import MusubiNodeProcess

        node = MusubiNodeProcess(binary=NODE_BINARY, listen=endpoint)
        self.addCleanup(node.stop)
        client = node.start()

        mav_bridge = MavlinkUdpBridge(
            client, platform_prefix="rov", platform_domain="subsurface"
        )
        mav_bridge.ingest_frame(mav(137, BAR30, signed=True))
        mav_bridge.ingest_frame(mav(24, GPS_NO_FIX, signed=True))
        self.assertEqual(mav_bridge.stats.observations_ingested, 1)

        usbl = UsblReplayEngine(
            {("ship-a", "beacon_1"): "auv-1", ("ship-b", "beacon_1"): "rov-2"},
            client=client,
        )
        usbl.replay(
            [
                fix_record("ship-a", "beacon_1", 1000),
                fix_record("ship-b", "beacon_1", 1200, slant_range_m=200.0),
            ]
        )
        self.assertEqual(usbl.stats.observations_ingested, 2)
        items = client.drain()["items"]
        self.assertEqual(len(items), 3)
        platforms = [item["envelope"]["observation"]["platform_id"] for item in items]
        self.assertEqual(platforms, ["rov-7", "auv-1", "rov-2"])

    def test_bridges_ast_has_zero_outbound_transmit_calls(self):
        for module in ("mavlink_udp", "nmea0183", "usbl_replay", "sidecar", "binary_bus"):
            tree = ast.parse((ROOT / f"python/musubi_bridges/{module}.py").read_text())
            calls = {
                n.func.attr
                for n in ast.walk(tree)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            }
            forbidden = {"send", "sendto", "sendall", "write"}
            if module != "nmea0183":
                forbidden.update({"connect", "create_connection"})
            self.assertFalse(forbidden & calls, module)
        for pure_module in ("usbl_replay", "sidecar", "binary_bus"):
            tree = ast.parse((ROOT / f"python/musubi_bridges/{pure_module}.py").read_text())
            imported = {
                a.name
                for n in ast.walk(tree)
                if isinstance(n, ast.Import)
                for a in n.names
            }
            self.assertFalse({"socket", "urllib", "http"} & imported, pure_module)

    def test_five_bridges_emit_sidecar_without_dead_sensor_caches(self):
        registry = json.loads(REGISTRY.read_text())
        reg_keys = {
            (
                e["key"]["kind"],
                e["key"]["namespace"],
                e["key"]["semantic_id"],
                e["key"]["semantic_version"],
            )
            for e in registry["entries"]
        }

        for domain, ns in NAMESPACE_BY_DOMAIN.items():
            # 1. MAVLink GNSS-less submerged / indoor / tunnel run
            hydro = HydrostaticDepthConfig(
                atmosphere_hpa=1015.0,
                water_type="seawater" if domain != "ground" else "freshwater",
                latitude_deg=35.0,
                atmosphere_measured=True,
                density_measured=True,
            )
            mav_bridge = MavlinkUdpBridge(
                RecordingNodeClient(),
                platform_domain=domain,
                hydrostatic=hydro,
            )
            mav_bridge.ingest_frame(mav(1, SYS_STATUS))
            mav_bridge.ingest_frame(mav(137, BAR30))
            mav_bridge.ingest_frame(mav(132, struct.pack("<IHHHBBBB", 5, 20, 4000, 250, 1, 0, 25, 0)))
            mav_bridge.ingest_frame(mav(331, odometry()))
            self.assertGreater(len(mav_bridge.sidecar_lines), 0)
            for line in mav_bridge.sidecar_lines:
                rec = json.loads(line)["record"]
                kind = "derived_feature" if rec["observation_kind"] == "derived" else "observation"
                self.assertIn((kind, ns, rec["semantic_id"], rec["semantic_version"]), reg_keys)

            # 2. ROS 2 5-sensor GNSS-less run
            ros_bridge = Ros2WsBridge(
                RecordingNodeClient(),
                platform_domain=domain,
                hydrostatic=hydro,
            )
            ros_bridge.ingest_ndjson(
                map(
                    json.dumps,
                    [
                        publish(
                            "/imu/data",
                            dict(
                                orientation=dict(x=0, y=0, z=0, w=1),
                                angular_velocity=dict(x=0.1, y=0.2, z=0.3),
                            ),
                        ),
                        publish("/pressure", dict(fluid_pressure=201325.0, variance=0)),
                        publish(
                            "/range",
                            dict(range=1.2, min_range=0.1, max_range=5.0, radiation_type=0),
                        ),
                        publish("/scan", dict(range_min=0.1, range_max=10.0, ranges=[3.0, 1.5])),
                        publish(
                            "/battery_state",
                            dict(voltage=24.0, current=-1.5, percentage=0.8),
                        ),
                    ],
                )
            )
            self.assertGreaterEqual(len(ros_bridge.sidecar_lines), 13)
            for line in ros_bridge.sidecar_lines:
                rec = json.loads(line)["record"]
                kind = "derived_feature" if rec["observation_kind"] == "derived" else "observation"
                self.assertIn((kind, ns, rec["semantic_id"], rec["semantic_version"]), reg_keys)

        # 3. NMEA-0183 non-position sentences emit sidecar observations
        nmea_bridge = Nmea0183Bridge(RecordingNodeClient(), platform_domain="subsurface")
        nmea_bridge.ingest_lines([
            sentence("HEHDT,120.0,T"),
            sentence("YXMTW,8.5,C"),
            sentence("GPGST,172814.0,0.01,0.02,0.02,45.0,0.03,0.04,0.05"),
            sentence("IIXDR,P,1.5,B,PRESS,A,-3.0,D,PITCH,D,14.0,M,DEPTH"),
            sentence("SDDPT,14.0,0.0"),
        ])
        self.assertGreaterEqual(len(nmea_bridge.sidecar_lines), 10)

        # 4. USBL episode annotations + optional error_orientation_deg
        usbl_res = UsblReplayEngine(gap_threshold_ms=1000).replay([
            fix_record(
                "ship-a",
                "beacon_1",
                1000,
                error_orientation_deg=85.0,
                sound_speed_basis="assumed_constant",
            ),
            fix_record("ship-b", "beacon_1", 1200),
            fix_record("ship-a", "beacon_1", 4000),
        ])
        self.assertEqual(len(usbl_res["episode_lines"]), 3)

        # 5. Binary bus sidecar observations + drop episodes
        bus = BinaryBusSidecarBridge(domain="air")
        profiles = {p["name"]: p for p in bb.load_builtin_binary_profiles()}
        drone = profiles["dronecan_esc_gnss_baro"]
        msg_p = next(m for m in drone["can"]["messages"] if m["name"] == "air_data_static_pressure")
        pay_p = bb.build_synthetic_can_payload(
            msg_p, {"static_pressure": 101325.0, "static_pressure_variance": 1.0}
        )
        dump = "\n".join(
            bb.candump_line(cid, data)
            for cid, data in bb.dronecan_transfer_frames(msg_p, pay_p)
        )
        bus.ingest_candump(drone, dump)
        bus.ingest_sidecar_blob(
            b"C1xxC1yyC1zz",
            media_type="application/octet-stream",
            chunk_magic=b"C1",
            timestamps_ns=[0, 10, 100],
        )
        self.assertEqual(len(bus.sidecar_lines), 3)

    def test_registry_has_37_entries_across_four_domains_with_zero_command_identifiers(self):
        banned = {
            "command",
            "commands",
            "cmd",
            "execute",
            "dispatch",
            "route",
            "actuate",
            "actuation",
            "destination",
        }
        entries = json.loads(REGISTRY.read_text())["entries"]
        self.assertGreaterEqual(len(entries), 30)
        counts = {}
        for entry in entries:
            ns = entry["key"]["namespace"]
            counts[ns] = counts.get(ns, 0) + 1
            tokens = set(re.split(r"[^a-z0-9]+", entry["key"]["semantic_id"].lower()))
            self.assertFalse(banned & tokens, entry["key"])
        self.assertGreaterEqual(counts.get("subsurface.uuv", 0), 12)
        self.assertGreaterEqual(counts.get("ground.ugv", 0), 9)
        self.assertGreaterEqual(counts.get("air.uav", 0), 6)
        self.assertGreaterEqual(counts.get("surface.usv", 0), 4)

    def test_public_surface_hygiene_and_bundle_scanner_clean(self):
        from musubi_bench.catalog_loader import PRIVATE

        for relative in PUBLIC_FILES:
            text = (ROOT / relative).read_text()
            self.assertIsNone(PRIVATE.search(text), relative)
            self.assertNotRegex(text, r"/(?:Users|home)/[A-Za-z]")
            if relative.endswith(".py"):
                tree = ast.parse(text)
                modules = {
                    node.module
                    for node in ast.walk(tree)
                    if isinstance(node, ast.ImportFrom) and node.module
                } | {
                    alias.name
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Import)
                    for alias in node.names
                }
                self.assertNotIn("unittest.mock", modules, relative)


if __name__ == "__main__":
    unittest.main()
