"""Field discovery triage, declarative binary / CAN decoding and the binary profile synthesizer.

Every fixture is synthetic and built in memory; hand-computed vectors are used wherever an encoder of
this project would otherwise check itself.
"""
import ast
import hashlib
import json
import math
import os
from pathlib import Path
import re
import struct
import tempfile
import unittest

from musubi_bench import field_triage as ft
from musubi_bench.catalog_loader import PRIVATE
from musubi_bench.field_triage import (SECTION_HEADINGS, credential_rules_hit, leak_rules_hit, mask_credentials,
                                       render_field_issue_markdown, sanitize_text, triage_field_input)
from musubi_bench.log_samples import MESSAGES, crc16 as mavlink_crc16, sample_bytes, tlog_frame
from musubi_bridges import binary_bus as bb
from musubi_bridges.binary_synthesizer import (CHECK_IDS, parse_c_struct, run_binary_conformance_self_test,
                                               synthesize_binary_profile)

ROOT = Path(__file__).resolve().parents[1]
PUBLIC_FILES = [
    "python/musubi_bench/field_triage.py",
    "docs/field-discovery-harness.md",
    "python/musubi_bridges/binary_bus.py",
    "python/musubi_bridges/binary_synthesizer.py",
    "python/musubi_bridges/binary_catalog/j1939_ugv_drivetrain.json",
    "python/musubi_bridges/binary_catalog/nmea2000_marine_nav_env.json",
    "python/musubi_bridges/binary_catalog/dronecan_esc_gnss_baro.json",
    "python/musubi_bridges/binary_catalog/modbus_rtu_ctd_weather.json",
    "python/musubi_bridges/binary_catalog/dvl_binary_pd0_summary.json",
    "docs/binary-and-can-bridges.md",
    "tests/test_phase11_field_and_binary.py",
]
TEMPLATE = ROOT / ".github/ISSUE_TEMPLATE/field_finding.yml"
MODULES = ["python/musubi_bench/field_triage.py", "python/musubi_bridges/binary_bus.py",
           "python/musubi_bridges/binary_synthesizer.py"]

DBC = '''VERSION ""
BS_:
BU_: ECU TOOL
BO_ 2566844672 CCVS1: 8 Vector__XXX
 SG_ WheelBasedVehicleSpeed : 8|16@1+ (0.00390625,0) [0|250.996] "km/h" Vector__XXX
BO_ 2565818913 PropA: 8 Vector__XXX
 SG_ Level : 0|8@1+ (0.5,0) [0|100] "%" TOOL
BO_ 256 MotorStatus: 8 ECU
 SG_ Mode M : 0|8@1+ (1,0) [0|0] "" TOOL
 SG_ Temp m0 : 8|16@1- (0.1,0) [-40|125] "degC" TOOL
 SG_ Speed m1 : 8|16@1+ (1,0) [0|5000] "rpm" TOOL
 SG_ Packed : 39|12@0+ (1,0) [0|0] "" TOOL
 SG_ Signed : 56|8@1- (2,-10) [-50|50] "V" TOOL,ECU
BO_ 512 FloatMsg: 8 ECU
 SG_ Pressure : 0|32@1- (1,0) [0|0] "Pa" TOOL
CM_ SG_ 256 Temp "A comment; with a semicolon
SG_ Fake : 0|8@1+ (1,0) [0|0] \\"\\" X";
BA_ "ProtocolType" "J1939";
SIG_VALTYPE_ 512 Pressure : 1;
VAL_ 256 Mode 0 "temperature" 1 "speed" ;
'''

C_STRUCT = """
#pragma pack(push, 1)
typedef struct __attribute__((packed)) {
    uint16_t sync;          /* 0xAA55 */
    int16_t  roll_cdeg;
    uint32_t pressure_pa;
    uint16_t crc16;
} imu_frame_t;
#pragma pack(pop)
"""


def home_path(*parts):
    """A personal-looking path assembled at run time (the literal form is kept out of public files)."""
    return "/" + "/".join(("Us" + "ers",) + parts)


def ref_crc16_ccitt(data, crc=0xFFFF):
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def ref_crc16_modbus(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return crc


def dronecan_pack(fields):
    """Independent DroneCAN v0 bit packer: (unsigned raw, bit length) pairs, MSB-first stream."""
    bits = []
    for raw, length in fields:
        nbytes = (length + 7) // 8
        storage = list(raw.to_bytes(nbytes, "little"))
        if length % 8:
            storage[-1] = (storage[-1] << (8 - length % 8)) & 0xFF
        stream = [(b >> (7 - i)) & 1 for b in storage for i in range(8)]
        bits.extend(stream[:length])
    bits += [0] * (-len(bits) % 8)
    return bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))


def half(value):
    return int.from_bytes(struct.pack("<e", value), "little")


def builtin(name):
    return next(p for p in bb.load_builtin_binary_profiles() if p["name"] == name)


def codes(report):
    return {(d["code"], d["subtype"]) for d in report["discoveries"]}


def modbus_frame(body):
    return body + ref_crc16_modbus(body).to_bytes(2, "little")


def pd0_ensemble(*, heading=12345, pitch=-150, roll=250, temperature=1525, depth_dm=123, ensemble=7,
                 ranges=(1000, 1010, 0, 1030), velocities=(100, -200, -32768, 50)):
    fixed = bytearray(59)
    fixed[8], fixed[9] = 4, 30
    fixed[10:12] = (1).to_bytes(2, "little")
    fixed[12:14] = (50).to_bytes(2, "little")
    variable = bytearray(65)
    variable[0:2] = (0x0080).to_bytes(2, "little")
    variable[2:4] = ensemble.to_bytes(2, "little")
    variable[14:16] = (1500).to_bytes(2, "little")
    variable[16:18] = depth_dm.to_bytes(2, "little")
    variable[18:20] = heading.to_bytes(2, "little")
    variable[20:22] = struct.pack("<h", pitch)
    variable[22:24] = struct.pack("<h", roll)
    variable[24:26] = (35).to_bytes(2, "little")
    variable[26:28] = struct.pack("<h", temperature)
    bottom = bytearray(85)
    bottom[0:2] = (0x0600).to_bytes(2, "little")
    for i, value in enumerate(ranges):
        bottom[16 + 2 * i:18 + 2 * i] = value.to_bytes(2, "little")
    for i, value in enumerate(velocities):
        bottom[24 + 2 * i:26 + 2 * i] = struct.pack("<h", value)
    header_len = 6 + 2 * 3
    offsets = [header_len, header_len + len(fixed), header_len + len(fixed) + len(variable)]
    total = offsets[2] + len(bottom)
    header = bytes([0x7F, 0x7F]) + total.to_bytes(2, "little") + bytes([0, 3]) + b"".join(
        o.to_bytes(2, "little") for o in offsets)
    body = header + fixed + variable + bottom
    return body + (sum(body) & 0xFFFF).to_bytes(2, "little")


class Checksums(unittest.TestCase):
    def test_published_check_values(self):
        data = b"123456789"
        expected = dict(crc8=0xF4, crc16_ccitt=0x29B1, crc16_modbus=0x4B37, crc32=0xCBF43926,
                        xor8=0x31, sum16=sum(data) & 0xFFFF, none=0)
        for kind, value in expected.items():
            with self.subTest(kind=kind):
                self.assertEqual(bb.compute_checksum(kind, data), value)
        self.assertEqual(bb.compute_checksum("fletcher16", b"abcde"), 0xC8F0)
        with self.assertRaises(ValueError):
            bb.compute_checksum("crc99", data)

    def test_modbus_request_example_crc_bytes(self):
        request = bytes.fromhex("01030000000A")
        crc = bb.compute_checksum("crc16_modbus", request)
        self.assertEqual(crc.to_bytes(2, "little"), bytes.fromhex("C5CD"))
        self.assertEqual(crc, ref_crc16_modbus(request))


class DbcDecoding(unittest.TestCase):
    def setUp(self):
        self.db = bb.parse_dbc(DBC)

    def message(self, name):
        return next(m for m in self.db["messages"] if m["name"] == name)

    def test_parse_messages_extended_flag_comments_and_j1939(self):
        names = [m["name"] for m in self.db["messages"]]
        self.assertEqual(names, ["CCVS1", "PropA", "MotorStatus", "FloatMsg"])
        ccvs = self.message("CCVS1")
        self.assertEqual((ccvs["frame_id"], ccvs["extended"], ccvs["pgn"]), (0x18FEF100, True, 0xFEF1))
        self.assertTrue(self.db["j1939_pgn_match"])
        motor = self.message("MotorStatus")
        self.assertEqual([s["name"] for s in motor["signals"]], ["Mode", "Temp", "Speed", "Packed", "Signed"])
        self.assertEqual(motor["signals"][4]["receivers"], ["TOOL", "ECU"])
        self.assertEqual(self.message("FloatMsg")["signals"][0]["value_type"], "float32")
        self.assertFalse(any(s["name"] == "Fake" for m in self.db["messages"] for s in m["signals"]))
        self.assertFalse(bb.parse_dbc(DBC.replace('BA_ "ProtocolType" "J1939";', ""))["j1939_pgn_match"])
        with self.assertRaises(ValueError):
            bb.parse_dbc("BO_ 1 Bad: 8 X\n SG_ broken : 0|99@1+ (1,0) [0|0] \"\" X\n")

    def test_intel_and_motorola_hand_vectors(self):
        self.assertEqual(bb.extract_bits(bytes.fromhex("1234"), 7, 16, "big_endian"), 0x1234)
        self.assertEqual(bb.extract_bits(bytes.fromhex("0ABC"), 3, 12, "big_endian"), 0xABC)
        self.assertEqual(bb.extract_bits(bytes.fromhex("3412"), 0, 16, "little_endian"), 0x1234)
        self.assertEqual(bb.extract_bits(bytes.fromhex("00F00F"), 12, 8, "little_endian"), 0xFF)
        payload = bytearray(8)
        bb.insert_bits(payload, 7, 16, "big_endian", 0x1234)
        self.assertEqual(bytes(payload[:2]), bytes.fromhex("1234"))
        frame = bb.decode_can_frame(self.db, 0x100, bytes.fromhex("00000000ABC000F6"))
        self.assertEqual(frame["signals"]["Packed"]["raw"], 0xABC)
        self.assertEqual(frame["signals"]["Signed"]["raw"], -10)
        self.assertEqual(frame["signals"]["Signed"]["value"], -30)

    def test_scaling_signed_and_range_flag_never_clips(self):
        payload = struct.pack("<Bh", 0, -400) + bytes(5)
        frame = bb.decode_can_frame(self.db, 0x100, payload)
        temp = frame["signals"]["Temp"]
        self.assertAlmostEqual(temp["value"], -40.0)
        self.assertEqual(temp["flags"], [])
        payload = struct.pack("<Bh", 0, 2000) + bytes(5)
        frame = bb.decode_can_frame(self.db, 0x100, payload)
        self.assertEqual(frame["status"], "DEGRADED")
        self.assertAlmostEqual(frame["signals"]["Temp"]["value"], 200.0)
        self.assertIn("out_of_declared_range", frame["signals"]["Temp"]["flags"])

    def test_multiplexer_selects_branch_and_value_table(self):
        temp = bb.decode_can_frame(self.db, 0x100, struct.pack("<Bh", 0, 215) + bytes(5))
        speed = bb.decode_can_frame(self.db, 0x100, struct.pack("<BH", 1, 1200) + bytes(5))
        self.assertIn("Temp", temp["signals"])
        self.assertNotIn("Speed", temp["signals"])
        self.assertEqual(speed["signals"]["Speed"]["value"], 1200)
        self.assertNotIn("Temp", speed["signals"])
        self.assertEqual(speed["signals"]["Mode"]["label"], "speed")
        self.assertEqual(temp["signals"]["Mode"]["label"], "temperature")
        # Out-of-DLC multiplexer selector fails closed with outside_payload instead of raising IndexError.
        bad_mux_dbc = ('BO_ 300 BadMux: 1 ECU\n SG_ Sel M : 16|8@1+ (1,0) [0|0] "" TOOL\n'
                       ' SG_ Val m0 : 0|8@1+ (1,0) [0|0] "" TOOL\n')
        out = bb.decode_can_frame(bad_mux_dbc, 300, b"\x2A")
        self.assertEqual(out["signals"]["Sel"]["flags"], ["outside_payload"])
        self.assertNotIn("Val", out["signals"])

    def test_float_signal_and_non_finite_sanitized(self):
        ok = bb.decode_can_frame(self.db, 0x200, struct.pack("<f", 101325.0) + bytes(4))
        self.assertEqual(ok["signals"]["Pressure"]["value"], 101325.0)
        for bits in (0x7FC00000, 0x7F800000, 0xFF800000):
            frame = bb.decode_can_frame(self.db, 0x200, struct.pack("<I", bits) + bytes(4))
            self.assertIsNone(frame["signals"]["Pressure"]["value"])
            self.assertEqual(frame["status"], "DEGRADED")
            json.dumps(frame, allow_nan=False)

    def test_j1939_pgn_match_other_source_and_pdu1_destination(self):
        frame = bb.decode_can_frame(self.db, 0x18FEF117, bytes.fromhex("0000320000000000"))
        self.assertEqual((frame["message"], frame["status"], frame["source_address"]), ("CCVS1", "VALID", 0x17))
        self.assertAlmostEqual(frame["signals"]["WheelBasedVehicleSpeed"]["value"], 0x3200 / 256)
        self.assertEqual(bb.j1939_pgn(0x18EF4A21), 0xEF00)
        self.assertEqual(bb.j1939_pgn(0x18FEF100), 0xFEF1)
        prop = bb.decode_can_frame(self.db, 0x18EF4A21, bytes([50]) + bytes(7))
        self.assertEqual((prop["message"], prop["signals"]["Level"]["value"]), ("PropA", 25.0))
        no_match = bb.decode_can_frame(bb.parse_dbc(DBC, j1939_pgn_match=False), 0x18FEF117, bytes(8))
        self.assertEqual(no_match["status"], "UNKNOWN")
        flagged = bb.decode_can_frame(self.db, 0x80000000 | 0x18FEF100, bytes(8))
        self.assertEqual((flagged["can_id"], flagged["extended"], flagged["message"]), (0x18FEF100, True, "CCVS1"))

    def test_truncated_unknown_and_invalid_identifier(self):
        self.assertEqual(bb.decode_can_frame(self.db, 0x100, bytes(7))["reason"], "truncated_frame")
        unknown = bb.decode_can_frame(self.db, 0x7AB, bytes(8))
        self.assertEqual((unknown["status"], unknown["can_id_hex"]), ("UNKNOWN", "0x7AB"))
        self.assertEqual(bb.decode_can_frame(self.db, 0x900, bytes(8), extended=False)["reason"], "invalid_identifier")

    def test_candump_layouts_and_socketcan_records_agree(self):
        compact = "(1700000001.250000) can0 18FEF100#0000320000000000\n(1700000001.350000) can0 100#00D7000000000000\n"
        spaced = "can0  18FEF100   [8]  00 00 32 00 00 00 00 00\ncan0  100   [8]  00 D7 00 00 00 00 00 00\n"
        socketcan = (struct.pack("<IB3x8s", 0x80000000 | 0x18FEF100, 8, bytes.fromhex("0000320000000000"))
                     + struct.pack("<IB3x8s", 0x100, 8, bytes.fromhex("00D7000000000000")))
        results = [bb.decode_candump(self.db, source) for source in (compact, spaced, socketcan)]
        for result in results:
            self.assertEqual(result["stats"]["valid"], 2)
            self.assertEqual([f["message"] for f in result["frames"]], ["CCVS1", "MotorStatus"])
            self.assertAlmostEqual(result["frames"][1]["signals"]["Temp"]["value"], 21.5)
            self.assertEqual(result["egress_packets_sent"], 0)
        self.assertEqual(results[0]["frames"][0]["timestamp_s"], 1700000001.25)

    def test_candump_malformed_remote_fd_and_error_records(self):
        text = ("(1.0) can0 100#R\n(1.1) can0 100#ABC\n(1.2) can0 100##1" + "00" * 12 + "\n"
                "(1.3) can0 9AB#00\n(1.35) can0 3FFFFFFF#00\nnot a frame at all\n(0.5) can0 7AB#01\n(3.9) can0 7AB#01\n")
        result = bb.decode_candump(self.db, text)
        stats = result["stats"]
        self.assertEqual(stats["remote_frames"], 1)
        self.assertEqual(stats["rejected_reasons"]["malformed_frame"], 1)
        self.assertEqual(stats["rejected_reasons"]["malformed_line"], 1)
        self.assertEqual(stats["rejected_reasons"]["invalid_identifier"], 2)
        self.assertEqual(stats["valid"], 1)  # the 12-byte CAN FD frame carries the 8-byte MotorStatus layout
        self.assertEqual(stats["unknown_ids"]["0x7AB"]["count"], 2)
        self.assertEqual(stats["timestamps_backwards"], 1)
        records = (struct.pack("<IB3x8s", 0x20000000 | 0x10, 8, bytes(8)) + struct.pack("<IB3x8s", 0x40000000 | 0x10, 0, bytes(8))
                   + struct.pack("<IB3x8s", 0x10, 9, bytes(8)) + b"\x01\x02")
        kinds = [r["kind"] for r in bb.iter_candump_frames(records)]
        self.assertEqual(kinds, ["error", "remote", "malformed", "malformed"])


class CommandQuarantine(unittest.TestCase):
    NAMES = ("cmd_vel", "set_throttle", "actuator_cmd", "arm_disarm", "write_register", "SetThrottle", "WriteRegister")

    def test_command_shape_tokens(self):
        for name in self.NAMES:
            with self.subTest(name=name):
                self.assertTrue(bb.is_command_shaped(name))
        for name in ("offset", "reset_count", "dataset", "driver_demand_engine_percent_torque", "cruise_control_active",
                     "armed_state", "settings_crc", "wheel_based_vehicle_speed"):
            with self.subTest(name=name):
                self.assertFalse(bb.is_command_shaped(name))

    def test_each_command_message_and_signal_is_quarantined(self):
        for index, name in enumerate(self.NAMES):
            as_message = f'BO_ {0x300 + index} {name}: 8 X\n SG_ value : 0|8@1+ (1,0) [0|0] "" X\n'
            as_signal = f'BO_ {0x300 + index} StatusFrame: 8 X\n SG_ {name} : 0|8@1+ (1,0) [0|0] "" X\n'
            for text in (as_message, as_signal):
                with self.subTest(name=name, text=text[:20]):
                    frame = bb.decode_can_frame(text, 0x300 + index, bytes(8))
                    self.assertEqual((frame["status"], frame["reason"]), ("QUARANTINED", "forbidden_command_frame"))
                    self.assertEqual(frame["signals"], {})

    def test_j1939_command_pgns_are_quarantined(self):
        profile = builtin("j1939_ugv_drivetrain")
        for can_id in (0x0C000021, 0x0C040021, 0x18EAFF21, 0x18FED821):
            with self.subTest(can_id=hex(can_id)):
                frame = bb.decode_can_frame(profile, can_id, bytes(8))
                self.assertEqual(frame["reason"], "forbidden_command_frame")
        result = bb.decode_candump(profile, "(1.0) can0 0C000021#FFFFFFFFFFFFFFFF\n")
        self.assertEqual((result["stats"]["quarantined"], result["frames"]), (1, []))

    def test_writable_profile_field_and_message_refused(self):
        profile = dict(builtin("modbus_rtu_ctd"), writable=True)
        result = bb.decode_binary_stream(profile, b"\x01\x03")
        self.assertEqual((result["status"], result["reason"]), ("REFUSED", "forbidden_command_frame"))
        field_writable = bb.load_builtin_binary_profiles()[2]
        doc = json.loads(json.dumps(field_writable))
        doc["fields"][0]["writable"] = True
        with self.assertRaises(bb.ProfileRefused) as caught:
            bb.validate_binary_profile(doc)
        self.assertEqual(caught.exception.reason, "forbidden_command_frame")
        can = json.loads(json.dumps(builtin("j1939_ugv_drivetrain")))
        can["can"]["messages"][0]["writable"] = True
        with self.assertRaises(bb.ProfileRefused):
            bb.validate_binary_profile(can)


class J1939AndNmea2000(unittest.TestCase):
    def test_eec1_and_et1_reported_vectors(self):
        profile = builtin("j1939_ugv_drivetrain")
        eec1 = bb.decode_can_frame(profile, 0x0CF00400, bytes.fromhex("f07d7d853e00f0ff"))
        self.assertEqual(eec1["message"], "eec1")
        self.assertEqual(eec1["signals"]["engine_speed"]["value"], 2000.625)
        self.assertEqual(eec1["signals"]["driver_demand_engine_percent_torque"]["value"], 0)
        self.assertEqual(eec1["signals"]["actual_engine_percent_torque"]["value"], 0)
        self.assertIsNone(eec1["signals"]["engine_demand_percent_torque"]["value"])
        self.assertEqual(eec1["signals"]["engine_demand_percent_torque"]["flags"], ["not_available"])
        et1 = bb.decode_can_frame(profile, 0x18FEEE00, bytes.fromhex("5a3bffffffffffff"))
        self.assertEqual(et1["signals"]["engine_coolant_temperature"]["value"], 50)
        self.assertEqual(et1["signals"]["engine_fuel_temperature"]["value"], 19)
        self.assertIsNone(et1["signals"]["engine_oil_temperature"]["value"])
        ccvs = bb.decode_can_frame(profile, 0x18FEF100, bytes.fromhex("0011223344556677"))
        self.assertAlmostEqual(ccvs["signals"]["wheel_based_vehicle_speed"]["value"], 0x2211 / 256)

    def test_nmea2000_heading_and_not_available_codes(self):
        profile = builtin("nmea2000_marine_nav_env")
        payload = bytes([7]) + (12345).to_bytes(2, "little") + (0x7FFF).to_bytes(2, "little") \
            + struct.pack("<h", -100) + bytes([0xFD])
        frame = bb.decode_can_frame(profile, 0x09F11223, payload)
        self.assertEqual(frame["message"], "vessel_heading")
        self.assertAlmostEqual(frame["signals"]["heading"]["value"], 1.2345)
        self.assertIsNone(frame["signals"]["deviation"]["value"])
        self.assertAlmostEqual(frame["signals"]["variation"]["value"], -0.01)
        self.assertEqual(frame["signals"]["heading_reference"]["value"], 1)
        depth = bb.decode_can_frame(profile, 0x0DF50B05, bytes([1]) + (1234).to_bytes(4, "little")
                                    + struct.pack("<h", -500) + bytes([10]))
        self.assertAlmostEqual(depth["signals"]["depth_below_transducer"]["value"], 12.34)
        self.assertAlmostEqual(depth["signals"]["transducer_offset"]["value"], -0.5)
        self.assertEqual(depth["signals"]["maximum_range_scale"]["value"], 100)
        self.assertEqual(bb.decode_can_frame(profile, 0x0DEDFF23, bytes(8))["reason"], "forbidden_command_frame")


class DroneCan(unittest.TestCase):
    def setUp(self):
        self.profile = builtin("dronecan_esc_gnss_baro")
        self.db = bb.prepare_can_database(self.profile)

    def test_signatures_recomputed_from_dsdl(self):
        node_status = ["saturated uint32 uptime_sec", "saturated uint2 health", "saturated uint3 mode",
                       "saturated uint3 sub_mode", "saturated uint16 vendor_specific_status_code"]
        self.assertEqual(bb.dronecan_signature("uavcan.protocol.NodeStatus", node_status), 0x0F0868D0C1A7C6F1)
        for message in self.profile["can"]["messages"]:
            with self.subTest(message=message["name"]):
                self.assertEqual(bb.dronecan_signature(message["dsdl_full_name"], message["dsdl_fields"]),
                                 int(message["data_type_signature"], 16))

    def test_node_status_bit_layout(self):
        payload = bytes([1, 0, 0, 0, 0b10_011_101, 0x34, 0x12])
        self.assertEqual([bb.extract_bits(payload, o, n, "dronecan") for o, n in ((0, 32), (32, 2), (34, 3), (37, 3))],
                         [1, 2, 3, 5])
        self.assertEqual(bb.extract_bits(payload, 40, 16, "dronecan"), 0x1234)
        self.assertEqual(dronecan_pack([(1, 32), (2, 2), (3, 3), (5, 3), (0x1234, 16)]), payload)

    def test_single_frame_static_pressure(self):
        payload = struct.pack("<f", 101325.0) + struct.pack("<e", 2.5) + bytes([0xC3])
        can_id = (16 << 24) | (1028 << 8) | 42
        frame = bb.decode_can_frame(self.profile, can_id, payload)
        self.assertEqual((frame["status"], frame["message"]), ("VALID", "air_data_static_pressure"))
        self.assertEqual(frame["signals"]["static_pressure"]["value"], 101325.0)
        self.assertEqual(frame["signals"]["static_pressure_variance"]["value"], 2.5)
        self.assertEqual(frame["dronecan"]["source_node_id"], 42)
        self.assertEqual(bb.decode_can_frame(self.profile, can_id, payload[:5] + payload[-1:])["reason"],
                         "truncated_frame")

    def test_multi_frame_esc_status_with_transfer_crc(self):
        rpm = -600 & ((1 << 18) - 1)
        body = dronecan_pack([(3, 32), (half(24.0), 16), (half(-2.0), 16), (half(300.0), 16), (rpm, 18), (127, 7),
                              (2, 5)])
        self.assertEqual(len(body), 14)
        message = next(m for m in self.db["messages"] if m["name"] == "esc_status")
        crc = ref_crc16_ccitt(int(message["data_type_signature"], 16).to_bytes(8, "little"))
        crc = ref_crc16_ccitt(body, crc)
        stream = crc.to_bytes(2, "little") + body
        can_id = (16 << 24) | (1034 << 8) | 10
        chunks = [stream[i:i + 7] for i in range(0, len(stream), 7)]
        lines = []
        for i, chunk in enumerate(chunks):
            tail = (0x80 if i == 0 else 0) | (0x40 if i == len(chunks) - 1 else 0) | ((i & 1) << 5) | 5
            lines.append(f"({1700000000 + i / 100:.6f}) can0 {can_id:08X}#{(chunk + bytes([tail])).hex().upper()}")
        result = bb.decode_candump(self.profile, "\n".join(lines))
        self.assertEqual(result["stats"]["valid"], 1)
        signals = result["frames"][0]["signals"]
        self.assertEqual({k: signals[k]["value"] for k in ("error_count", "voltage", "current", "temperature", "rpm",
                                                             "power_rating_pct", "esc_index")},
                         dict(error_count=3, voltage=24.0, current=-2.0, temperature=300.0, rpm=-600,
                              power_rating_pct=127, esc_index=2))
        self.assertEqual([(cid, payload) for cid, payload in bb.dronecan_transfer_frames(message, body, transfer_id=5)],
                         [(can_id, bytes.fromhex(line.split("#")[1])) for line in lines])
        self.assertEqual(bb.decode_can_frame(self.profile, can_id, bytes.fromhex(lines[0].split("#")[1]))["status"],
                         "FRAGMENT")

    def test_corrupt_transfer_crc_toggle_error_and_missing_end(self):
        message = next(m for m in self.db["messages"] if m["name"] == "gnss_auxiliary")
        frames = bb.dronecan_transfer_frames(message, bytes(range(16)), transfer_id=3)
        self.assertEqual(len(frames), 3)

        def dump(items):
            return "\n".join(bb.candump_line(c, p, timestamp_s=1.0 + i) for i, (c, p) in enumerate(items))
        self.assertEqual(bb.decode_candump(self.db, dump(frames))["stats"]["valid"], 1)
        broken = list(frames)
        broken[1] = (broken[1][0], bytes([broken[1][1][0] ^ 1]) + broken[1][1][1:])
        result = bb.decode_candump(self.db, dump(broken))
        self.assertEqual((result["stats"]["valid"], result["stats"]["rejected_reasons"]), (0, {"crc_mismatch": 1}))
        toggled = list(frames)
        toggled[1] = (toggled[1][0], toggled[1][1][:-1] + bytes([toggled[1][1][-1] ^ 0x20]))
        self.assertEqual(bb.decode_candump(self.db, dump(toggled))["stats"]["rejected_reasons"].get("toggle_error"), 1)
        self.assertEqual(bb.decode_candump(self.db, dump(frames[:-1]))["stats"]["rejected_reasons"], {"truncated_frame": 1})

    def test_service_requests_and_command_types_quarantined(self):
        request = (16 << 24) | (11 << 16) | (1 << 15) | (42 << 8) | (1 << 7) | 10
        response = request & ~(1 << 15)
        self.assertEqual(bb.decode_can_frame(self.profile, request, b"\x01\xc0")["reason"], "forbidden_command_frame")
        self.assertEqual(bb.decode_can_frame(self.profile, response, b"\x01\xc0")["status"], "UNKNOWN")
        raw_command = (16 << 24) | (1030 << 8) | 10
        self.assertEqual(bb.decode_can_frame(self.profile, raw_command, b"\x00\x10\xc0")["status"], "QUARANTINED")


def stream_profile(**overrides):
    profile = dict(schema=bb.SCHEMA, name="imu_uart", domain="air", bus="uart_binary", sync_hex="AA55",
                   endian="little", frame_len=10,
                   checksum=dict(kind="crc16_ccitt", start_offset=0, end_offset=-2, crc_offset=-2, crc_endian="little"),
                   fields=[dict(name="roll", offset=2, type="i16", scale=0.01, unit="deg", valid_range=[-180, 180]),
                           dict(name="pressure", offset=4, type="u32", unit="Pa")])
    profile.update(overrides)
    return profile


def imu_frame(roll_raw, pressure, *, corrupt=False):
    body = b"\xAA\x55" + struct.pack("<hI", roll_raw, pressure)
    crc = ref_crc16_ccitt(body) ^ (1 if corrupt else 0)
    return body + crc.to_bytes(2, "little")


class BinaryStreams(unittest.TestCase):
    def test_profile_validation_rejects_malformed_documents(self):
        bad = [dict(stream_profile(), schema="x"), dict(stream_profile(), extra=1), stream_profile(sync_hex="AZ"),
               stream_profile(frame_len={"length_field": {"offset": 2, "type": "u16"}, "max_frame_len": 5000}),
               stream_profile(checksum={"kind": "md5"}), stream_profile(domain="subterranean_magma"), stream_profile(bus="spi"),
               stream_profile(fields=[dict(name="Bad Name", offset=0, type="u8")]),
               stream_profile(fields=[dict(name="a", offset=0, type="u8"), dict(name="a", offset=1, type="u8")]),
               stream_profile(fields=[dict(name="a", offset=0, type="u128")])]
        for profile in bad:
            with self.subTest(profile=str(profile)[:80]), self.assertRaises(ValueError):
                bb.validate_binary_profile(profile)
        normalized = bb.validate_binary_profile(stream_profile())
        self.assertEqual(bb.validate_binary_profile(normalized)["fields"], normalized["fields"])

    def test_resync_crc_mismatch_and_scaled_values(self):
        data = b"\x00\x13" + imu_frame(-1234, 101325) + imu_frame(5, 7, corrupt=True) + imu_frame(4500, 99000)
        result = bb.decode_binary_stream(stream_profile(), data)
        self.assertEqual((result["frames_valid"], result["rejected_reasons"]), (2, {"crc_mismatch": 1}))
        self.assertEqual(result["resync_bytes_skipped"], 2 + 9)
        self.assertAlmostEqual(result["frames"][0]["fields"]["roll"]["value"], -12.34)
        self.assertEqual(result["frames"][0]["fields"]["pressure"]["value"], 101325)
        self.assertEqual(result["frames"][1]["offset"], 2 + 20)
        self.assertEqual(result["egress_packets_sent"], 0)

    def test_truncated_tail_and_mid_stream_cut(self):
        good = imu_frame(100, 2000)
        tail = bb.decode_binary_stream(stream_profile(), good + good[:6])
        self.assertEqual((tail["frames_valid"], tail["rejected_reasons"]), (1, {"truncated_frame": 1}))
        self.assertEqual(tail["trailing_bytes"], 6)
        cut = bb.decode_binary_stream(stream_profile(), good[:6] + good + good)
        self.assertEqual((cut["frames_valid"], cut["rejected_reasons"]), (2, {"truncated_frame": 1}))

    def test_non_finite_float_field_never_leaks(self):
        profile = stream_profile(fields=[dict(name="temp_c", offset=2, type="f32", unit="degC")], frame_len=8)
        for bits in (0x7FC00000, 0x7F800000, 0xFF800000):
            body = b"\xAA\x55" + struct.pack("<I", bits)
            frame = body + ref_crc16_ccitt(body).to_bytes(2, "little")
            result = bb.decode_binary_stream(profile, frame)
            self.assertEqual((result["frames_degraded"], result["nonfinite_values"]), (1, 1))
            self.assertIsNone(result["frames"][0]["fields"]["temp_c"]["value"])
            json.dumps(result, allow_nan=False)

    def test_bitfields_big_endian_and_valid_range(self):
        profile = dict(schema=bb.SCHEMA, name="flags_be", domain="ground", bus="udp_binary", endian="big",
                       frame_len=5, checksum={"kind": "xor8"},
                       fields=[dict(name="mode", offset=0, type="bitfield", bit_offset=4, bit_len=4),
                               dict(name="delta", offset=0, type="bitfield", bit_offset=0, bit_len=4, signed=True),
                               dict(name="speed_cms", offset=1, type="u16", scale=0.01, unit="m/s", valid_range=[0, 5]),
                               dict(name="level", offset=3, type="i8")])
        body = bytes([0x9E]) + (700).to_bytes(2, "big") + struct.pack(">b", -3)
        frame = body + bytes([body[0] ^ body[1] ^ body[2] ^ body[3]])
        fields = bb.decode_binary_stream(profile, frame)["frames"][0]["fields"]
        self.assertEqual((fields["mode"]["value"], fields["delta"]["value"], fields["level"]["value"]), (9, -2, -3))
        self.assertAlmostEqual(fields["speed_cms"]["value"], 7.0)
        self.assertEqual(fields["speed_cms"]["flags"], ["out_of_valid_range"])

    def test_length_field_invalid_length_resyncs(self):
        profile = stream_profile(frame_len={"length_field": {"offset": 2, "type": "u8", "adjust": 5},
                                            "min_frame_len": 6, "max_frame_len": 64},
                                 fields=[dict(name="value", offset=3, type="u16")])
        body = b"\xAA\x55\x02" + struct.pack("<H", 0x1020)
        good = body + ref_crc16_ccitt(body).to_bytes(2, "little")
        bad_length = b"\xAA\x55\xF0" + bytes(4)
        result = bb.decode_binary_stream(profile, bad_length + good)
        self.assertEqual(result["frames_valid"], 1)
        self.assertEqual(result["rejected_reasons"]["invalid_length"], 1)
        self.assertEqual(result["frames"][0]["fields"]["value"]["value"], 0x1020)

    def test_modbus_ctd_response_and_write_quarantine(self):
        profile = builtin("modbus_rtu_ctd")
        response = modbus_frame(bytes([1, 3, 12]) + struct.pack(">HhIHH", 4200, 15250, 1234567, 35000, 15000))
        write_reg = modbus_frame(bytes([1, 6, 0x00, 0x10, 0x10, 0x20]))
        write_multi_reg = modbus_frame(bytes([1, 0x10, 0x00, 0x10, 0x00, 0x01, 0x02, 0x10, 0x20]))
        write_coil_broadcast = modbus_frame(bytes([0, 5, 0x00, 0x01, 0xFF, 0x00]))
        write_coils_other_slave = modbus_frame(bytes([2, 0x0F, 0x00, 0x13, 0x00, 0x0A, 0x02, 0xCD, 0x01]))
        stream = write_reg + response + write_multi_reg + write_coil_broadcast + write_coils_other_slave + response
        result = bb.decode_binary_stream(profile, stream)
        self.assertEqual((result["frames_valid"], result["quarantined_frames"]), (2, 4))
        self.assertEqual(result["rejected_reasons"], {"forbidden_command_frame": 4})
        fields = result["frames"][0]["fields"]
        self.assertAlmostEqual(fields["conductivity"]["value"], 4.2)
        self.assertAlmostEqual(fields["temperature"]["value"], 15.25)
        self.assertAlmostEqual(fields["pressure"]["value"], 1234.567)
        self.assertAlmostEqual(fields["sound_velocity"]["value"], 1500.0)
        broken = bytearray(response)
        broken[5] ^= 0x01
        self.assertEqual(bb.decode_binary_stream(profile, bytes(broken))["rejected_reasons"], {"crc_mismatch": 1})

    def test_pd0_hand_built_ensemble(self):
        profile = builtin("rdi_pd0_ensemble_summary")
        ensemble = pd0_ensemble()
        result = bb.decode_binary_stream(profile, b"\x11\x22" + ensemble + ensemble[:40])
        self.assertEqual((result["frames_valid"], result["rejected_reasons"]), (1, {"truncated_frame": 1}))
        fields = result["frames"][0]["fields"]
        self.assertEqual(fields["ensemble_bytes"]["value"], len(ensemble) - 2)
        self.assertEqual((fields["data_type_count"]["value"], fields["beam_count"]["value"]), (3, 4))
        self.assertAlmostEqual(fields["heading"]["value"], 123.45)
        self.assertAlmostEqual(fields["pitch"]["value"], -1.5)
        self.assertAlmostEqual(fields["roll"]["value"], 2.5)
        self.assertAlmostEqual(fields["temperature"]["value"], 15.25)
        self.assertAlmostEqual(fields["transducer_depth"]["value"], 12.3)
        self.assertAlmostEqual(fields["depth_cell_length"]["value"], 0.5)
        self.assertAlmostEqual(fields["bt_range_beam1"]["value"], 10.0)
        self.assertIsNone(fields["bt_range_beam3"]["value"])
        self.assertAlmostEqual(fields["bt_velocity_beam2"]["value"], -0.2)
        self.assertEqual(fields["bt_velocity_beam3"]["flags"], ["not_available"])
        corrupt = bytearray(ensemble)
        corrupt[40] ^= 0x04
        self.assertEqual(bb.decode_binary_stream(profile, bytes(corrupt))["rejected_reasons"], {"crc_mismatch": 1})
        no_bottom = bytearray(pd0_ensemble())
        no_bottom[136:138] = b"\x00\x07"
        no_bottom[-2:] = (sum(no_bottom[:-2]) & 0xFFFF).to_bytes(2, "little")
        fields = bb.decode_binary_stream(profile, bytes(no_bottom))["frames"][0]["fields"]
        self.assertEqual(fields["bt_range_beam1"]["flags"], ["block_absent"])


class Catalog(unittest.TestCase):
    def test_builtin_profiles_load_with_domains_and_files(self):
        profiles = bb.load_builtin_binary_profiles()
        self.assertEqual([p["name"] for p in profiles],
                         ["dronecan_esc_gnss_baro", "j1939_ugv_drivetrain", "modbus_rtu_ctd", "modbus_rtu_weather",
                          "nmea2000_marine_nav_env", "rdi_pd0_ensemble_summary"])
        self.assertEqual({p["catalog_file"] for p in profiles},
                         {path.name for path in (ROOT / "python/musubi_bridges/binary_catalog").glob("*.json")})
        self.assertEqual({p["name"]: p["domain"] for p in profiles},
                         dict(dronecan_esc_gnss_baro="air", j1939_ugv_drivetrain="ground", modbus_rtu_ctd="subsurface",
                              modbus_rtu_weather="surface", nmea2000_marine_nav_env="surface",
                              rdi_pd0_ensemble_summary="subsurface"))
        for path in sorted((ROOT / "python/musubi_bridges/binary_catalog").glob("*.json")):
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema"], "musubi.binary-catalog/1")

    def test_builtin_profiles_pass_every_applicable_conformance_check(self):
        for profile in bb.load_builtin_binary_profiles():
            with self.subTest(profile=profile["name"]):
                report = run_binary_conformance_self_test(profile)
                self.assertTrue(report["passed"], report["checks"])
                self.assertEqual([c["id"] for c in report["checks"]], list(CHECK_IDS))
                expected = 4 if profile["name"] in ("j1939_ugv_drivetrain", "nmea2000_marine_nav_env") else 5
                self.assertEqual(report["applicable_checks"], expected)
                json.dumps(report, allow_nan=False)

    def test_builtin_profiles_do_not_quarantine_themselves(self):
        for profile in bb.load_builtin_binary_profiles():
            with self.subTest(profile=profile["name"]):
                if profile["bus"] in bb.CAN_BUSES:
                    self.assertEqual([m["name"] for m in profile["can"]["messages"] if m["command"]], [])
                else:
                    self.assertEqual(profile["command_fields"], [])


class Sidecar(unittest.TestCase):
    def test_chunks_gaps_and_artifact_reference(self):
        blob = b"".join(b"LDR1" + bytes([i]) * 60 for i in range(5))
        stamps = [0, 100_000_000, 200_000_000, 500_000_000, 600_000_000]
        index = bb.index_binary_sidecar(blob, media_type="application/octet-stream", chunk_magic=b"LDR1",
                                        timestamps_ns=stamps)
        self.assertEqual(index["sha256"], "sha256:" + hashlib.sha256(blob).hexdigest())
        self.assertEqual((index["byte_length"], index["chunk_count"]), (len(blob), 5))
        self.assertEqual((index["duration_ns"], index["max_gap_ns"], index["median_gap_ns"]),
                         (600_000_000, 300_000_000, 100_000_000))
        self.assertTrue(index["drop_detected"])
        self.assertEqual(index["artifact_ref"], dict(digest=index["sha256"], media_type="application/octet-stream",
                                                     role="raw_input"))
        self.assertNotIn(blob.hex(), json.dumps(index))
        steady = bb.index_binary_sidecar(blob, media_type="video/mp4", chunk_magic=b"LDR1",
                                         timestamps_ns=[i * 100 for i in range(5)])
        self.assertFalse(steady["drop_detected"])

    def test_backwards_timestamps_count_mismatch_and_validation(self):
        index = bb.index_binary_sidecar(b"abcabc", media_type="application/x-mcap", chunk_magic=b"abc",
                                        timestamps_ns=[0, 10, 5])
        self.assertEqual(index["timestamps_backwards"], 1)
        self.assertIn("chunk_timestamp_count_mismatch", index["drop_reasons"])
        self.assertEqual(bb.index_binary_sidecar(b"", media_type="text/plain")["chunk_count"], 0)
        for bad in (dict(media_type="nonsense"), dict(media_type="a/b", chunk_magic=b""),
                    dict(media_type="a/b", timestamps_ns=[1.5])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                bb.index_binary_sidecar(b"x", **bad)


class Synthesizer(unittest.TestCase):
    def test_c_struct_from_documentation(self):
        draft = synthesize_binary_profile(c_struct_text=C_STRUCT, name="imu_uart", domain="air")
        profile = draft["profile"]
        self.assertEqual(profile["sync_hex"], "55AA")
        self.assertEqual(profile["frame_len"], 10)
        self.assertEqual(profile["checksum"]["kind"], "crc16_ccitt")
        roll = next(f for f in profile["fields"] if f["name"] == "roll_cdeg")
        pressure = next(f for f in profile["fields"] if f["name"] == "pressure_pa")
        self.assertEqual((roll["unit"], roll["scale"], roll["type"]), ("deg", 0.01, "i16"))
        self.assertEqual((pressure["unit"], pressure["scale"], pressure["type"]), ("Pa", 1, "u32"))
        self.assertTrue(draft["conformance"]["passed"])
        self.assertEqual(draft["conformance"]["applicable_checks"], 5)
        self.assertEqual(draft["evidence_tier"], "vendor_gated_kit_ready")
        self.assertEqual(draft["egress_packets_sent"], 0)

    def test_samples_choose_sync_and_checksum(self):
        text = C_STRUCT.replace("/* 0xAA55 */", "").replace("crc16", "checksum")
        samples = []
        for roll, pressure in ((100, 101325), (-50, 99000)):
            body = bytes.fromhex("B562") + struct.pack("<hI", roll, pressure)
            samples.append((body + ref_crc16_modbus(body[2:]).to_bytes(2, "big")).hex())
        draft = synthesize_binary_profile(c_struct_text=text, sample_hex_frames=samples, name="vendor_imu")
        profile = draft["profile"]
        self.assertEqual(profile["sync_hex"], "B562")
        self.assertEqual((profile["checksum"]["kind"], profile["checksum"]["start_offset"],
                          profile["checksum"]["crc_endian"]), ("crc16_modbus", 2, "big"))
        self.assertEqual((draft["sample_check"]["samples"], draft["sample_check"]["decoded"]), (2, 2))
        self.assertTrue(draft["conformance"]["passed"])

    def test_arrays_bitfields_opaque_char_and_confirmation(self):
        parsed = parse_c_struct("""
        struct telemetry {
            uint8_t  header;   // 0x7E
            uint8_t  mode : 3;
            uint8_t  armed_state : 1;
            uint8_t  spare : 4;
            int16_t  accel_mg[3];
            char     label[4];
            float    depth_m;
            uint8_t  xor;
        };""")
        names = [m["name"] for m in parsed["members"]]
        self.assertEqual(names, ["header", "mode", "armed_state", "spare", "accel_mg", "label", "depth_m", "xor"])
        mode, spare = parsed["members"][1], parsed["members"][3]
        self.assertEqual((mode["offset"], mode["bit_offset"], mode["bit_len"]), (1, 0, 3))
        self.assertEqual((spare["offset"], spare["bit_offset"]), (1, 4))
        self.assertEqual(parsed["size"], 1 + 1 + 6 + 4 + 4 + 1)
        draft = synthesize_binary_profile(c_struct_text="""
        struct telemetry {
            uint8_t  header;   // 0x7E
            uint8_t  mode : 3;
            uint8_t  armed_state : 1;
            uint8_t  spare : 4;
            int16_t  accel_mg[3];
            char     label[4];
            float    depth_m;
            uint8_t  xor;
        };""", name="telemetry")
        profile = draft["profile"]
        self.assertEqual(profile["sync_hex"], "7E")
        self.assertEqual(profile["checksum"]["kind"], "xor8")
        self.assertEqual([f["name"] for f in profile["fields"]],
                         ["mode", "armed_state", "spare", "accel_mg_0", "accel_mg_1", "accel_mg_2", "depth_m"])
        accel = profile["fields"][3]
        self.assertEqual((accel["unit"], accel["scale"]), (None, 1))  # "mg" is ambiguous (milli-g or milligram)
        items = {(c["item"], c.get("field")) for c in draft["requires_human_confirmation"]}
        self.assertIn(("unit", "mode"), items)
        self.assertIn(("unit", "accel_mg_0"), items)
        self.assertIn(("bitfield_layout", None), items)
        self.assertTrue(any("opaque" in note for note in draft["notes"]))
        self.assertTrue(draft["conformance"]["passed"], draft["conformance"]["checks"])

    def test_c_struct_rejects_nested_and_unknown_types(self):
        for text in ("struct a { struct b inner; };", "struct a { union { int x; } u; };", "struct a { wchar_t x; };",
                     "int x;", "struct a { uint8_t big[100]; };"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_c_struct(text)

    def test_spec_field_list_and_unit_inference(self):
        draft = synthesize_binary_profile(spec={"sync_hex": "A5", "endian": "big",
                                                "checksum": {"kind": "crc8"},
                                                "fields": [{"name": "depth_mm", "type": "u16"},
                                                           {"name": "ch1", "type": "i16"},
                                                           {"name": "temp", "type": "f32", "unit": "degC"}]},
                                          name="probe", domain="subsurface")
        profile = draft["profile"]
        self.assertEqual([f["offset"] for f in profile["fields"]], [1, 3, 5])
        self.assertEqual(profile["checksum"]["crc_offset"], 9)
        self.assertEqual(profile["frame_len"], 10)
        depth = profile["fields"][0]
        self.assertEqual((depth["unit"], depth["scale"]), ("m", 0.001))
        self.assertIsNone(profile["fields"][1]["unit"])
        self.assertIn(("unit", "ch1"), {(c["item"], c.get("field")) for c in draft["requires_human_confirmation"]})
        self.assertEqual(draft["conformance"]["checks"][4]["probe"], "profile_float_field")
        self.assertTrue(draft["conformance"]["passed"])
        refused = synthesize_binary_profile(spec={"fields": [{"name": "x", "type": "u8"}], "writable": True})
        self.assertEqual((refused["profile"], refused["refused"]), (None, "forbidden_command_frame"))

    def test_dbc_definition_and_can_samples(self):
        draft = synthesize_binary_profile(dbc_text=DBC, sample_hex_frames=["18FEF117#0000320000000000", "7AB#00",
                                                                          "100#00D7000000000000", "zz"],
                                          name="vehicle_bus", domain="ground")
        self.assertEqual(draft["profile"]["bus"], "can_raw")
        self.assertEqual(draft["profile"]["protocol"], "j1939")
        self.assertTrue(draft["conformance"]["passed"], draft["conformance"]["checks"])
        self.assertEqual(draft["conformance"]["applicable_checks"], 4)
        statuses = [r["status"] for r in draft["sample_check"]["results"]]
        self.assertEqual(statuses, ["VALID", "UNKNOWN", "VALID", "REJECTED"])
        self.assertIn(("unit", "MotorStatus.Mode"),
                      {(c["item"], c.get("field")) for c in draft["requires_human_confirmation"]})

    def test_conformance_probe_details_and_argument_checks(self):
        report = run_binary_conformance_self_test(stream_profile())
        by_id = {c["id"]: c for c in report["checks"]}
        self.assertTrue(report["passed"])
        self.assertIn("crc_mismatch", by_id["corrupt_crc_fail_closed"]["detail"])
        self.assertIn("command_shaped_field=quarantined", by_id["command_quarantine"]["detail"])
        self.assertIn("writable_profile=quarantined", by_id["command_quarantine"]["detail"])
        self.assertEqual(by_id["non_finite_sanitization"]["probe"], "derived_probe")
        no_checksum = run_binary_conformance_self_test(stream_profile(checksum={"kind": "none"}, frame_len=8))
        self.assertFalse(no_checksum["checks"][1]["applicable"])
        self.assertTrue(no_checksum["passed"])
        refused = run_binary_conformance_self_test(dict(stream_profile(), writable=True))
        self.assertEqual((refused["passed"], refused["refused"]), (False, "forbidden_command_frame"))
        for kwargs in ({}, dict(spec={"fields": []}, dbc_text=DBC), dict(spec={"fields": [{"name": "a"}]}, name="Bad"),
                       dict(spec={"fields": [{"name": "a"}]}, domain="subterranean_magma")):
            with self.subTest(kwargs=str(kwargs)[:40]), self.assertRaises(ValueError):
                synthesize_binary_profile(**kwargs)


class Sanitizer(unittest.TestCase):
    def test_paths_addresses_tokens_and_coordinates(self):
        cases = {
            home_path("alice", "logs", "flight.ulg"): "<REDACTED_PATH>",
            "/" + "home" + "/bob/run.bin": "<REDACTED_PATH>",
            "C:" + "\\" + "Us" + "ers" + "\\carol\\Desktop\\a.tlog": "<REDACTED_PATH>",
            "link 192.168.10.20 up": "link <REDACTED_IP> up",
            "peer fe80::1ff:fe23:4567:890a ok": "peer <REDACTED_IP> ok",
            "mac 00:1A:2B:3C:4D:5E": "mac <REDACTED_MAC>",
            "ping operator@example.com": "ping <REDACTED_EMAIL>",
            "token=abc123SECRETxyz": "token=<REDACTED_TOKEN>",
            "key gh" + "p_" + "a1" * 18: "key <REDACTED_TOKEN>",
            "Authorization: Bearer sec_tok_987654": "Authorization: Bearer <REDACTED_TOKEN>",
            '{"wifi_psk": "correct horse battery", "x": 1}': '{"wifi_psk": "<REDACTED_TOKEN>", "x": 1}',
            "at 35.681236, 139.767125 now": "at <REDACTED_LATLON> now",
            "fix 4807.038,N,01131.000,E": "fix <REDACTED_LATLON>",
            "lat=35.6812 lon=139.7671": "lat=<REDACTED_LATLON> lon=<REDACTED_LATLON>",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw[:30]):
                self.assertEqual(sanitize_text(raw), expected)
                self.assertEqual(leak_rules_hit(sanitize_text(raw)), [])
        pem = "-----BEGIN " + "RSA PRIVATE KEY-----\nMIIB\n-----END " + "RSA PRIVATE KEY-----"
        self.assertEqual(sanitize_text(pem), "<REDACTED_KEY>")
        openssh = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaA==\n-----END " + "OPENSSH PRIVATE KEY-----"
        self.assertEqual(mask_credentials(openssh), "<REDACTED_KEY>")
        ssh_pub = "ssh-ed25519 " + "AAAAC3NzaC1lZDI1NTE5AAAAI" + "bcdefghijklmnop1234"
        self.assertEqual(mask_credentials(ssh_pub), "<REDACTED_KEY>")
        benign = "engine_speed 2000.625 rpm at 12:30:45, unit token such as _m, sha256:" + "ab" * 32 + " frame 0x18FEF100"
        self.assertEqual(sanitize_text(benign), benign)
        self.assertEqual(leak_rules_hit(benign), [])

    def test_counts_and_restricted_surface_fallback(self):
        counts = {}
        sanitize_text("a@b.co and 10.0.0.1 and 10.0.0.2", counts=counts)
        self.assertEqual(counts, {"email": 1, "ipv4": 2})
        line = "ok words " + home_path("dave")
        redacted, n = ft._redact_private_tokens(line)
        self.assertGreaterEqual(n, 1)
        self.assertIsNone(PRIVATE.search(redacted))
        self.assertTrue(redacted.startswith("ok words "))
        self.assertIn("restricted_name", leak_rules_hit(line))

    def test_safe_field_names(self):
        counts = {}
        self.assertEqual(ft._safe_name("motor.temp_c", 1, counts), "motor.temp_c")
        self.assertEqual(ft._safe_name("user@example.com", 2, counts), "<REDACTED_FIELD_2>")
        self.assertEqual(ft._safe_name("x" * 80, 3, counts), "<REDACTED_FIELD_3>")
        self.assertEqual(counts["field_name"], 2)


CANDUMP = """(1700000000.000000) can0 0CF00400#F07D7D853E00F0FF
(1700000000.100000) can0 18FEEE00#5A3BFFFFFFFFFFFF
(1700000000.200000) can0 18FF1234#0102030405060708
(1700000000.300000) can0 18FF1234#0102030405060708
(1700000000.400000) can0 7E1#0203
(1700000005.400000) can0 18FEF100#0011223344556677
can0 123#ABC
"""


class TriageFormats(unittest.TestCase):
    def assert_clean(self, report, *secrets):
        dumped = json.dumps(report, ensure_ascii=False, allow_nan=False)
        self.assertTrue(report["sanitized_clean"], report["leak_rules_hit"])
        self.assertEqual(leak_rules_hit(dumped), [])
        for secret in secrets:
            self.assertNotIn(secret, dumped)
            self.assertNotIn(secret, report["issue_markdown"])

    def assert_reproduces(self, report):
        for snippet in report["synthetic_reproducer"]["snippets"]:
            if snippet["encoding"] not in ("text", "hex"):
                continue
            data = snippet["content"] if snippet["encoding"] == "text" else bytes.fromhex(snippet["content"])
            again = triage_field_input(data)
            self.assertIn(snippet["for_code"], {d["code"] for d in again["discoveries"]}, snippet)

    def test_candump_unknown_ids_clock_and_malformed(self):
        report = triage_field_input(CANDUMP, source_name="bus capture", privacy_mode="redacted")
        self.assertEqual(report["privacy_mode"], "redacted")
        self.assertEqual((report["detected_format"], report["inferred_domain"]), ("candump", "ground"))
        self.assertIn(("UNKNOWN_MESSAGE_OR_FRAME_ID", "CAN_ARBITRATION_ID"), codes(report))
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "MALFORMED_LINES"), codes(report))
        self.assertIn(("CLOCK_PATHOLOGY", "MULTI_SECOND_GAP"), codes(report))
        unknown = next(d for d in report["discoveries"] if d["subtype"] == "CAN_ARBITRATION_ID")
        ids = {e["can_id"]: e for e in unknown["evidence_stats"]["unknown_ids"]}
        self.assertEqual(set(ids), {"0x18FF1234", "0x7E1"})
        self.assertEqual((ids["0x18FF1234"]["count"], ids["0x18FF1234"]["dlc_max"], ids["0x18FF1234"]["pgn"]),
                         (2, 8, 0xFF12))
        self.assertEqual(ids["0x7E1"]["dlc_max"], 2)
        self.assertEqual(report["representative_samples"], [])
        self.assert_clean(report, "0102030405060708", "F07D7D853E00F0FF")
        self.assert_reproduces(report)

    def test_socketcan_binary_capture(self):
        records = b"".join(struct.pack("<IB3x8s", 0x80000000 | can_id, 8, bytes(8))
                           for can_id in (0x18FEF100, 0x18FF5500, 0x18FF5500))
        report = triage_field_input(records)
        self.assertEqual(report["detected_format"], "socketcan_raw")
        unknown = next(d for d in report["discoveries"] if d["subtype"] == "CAN_ARBITRATION_ID")
        self.assertEqual(unknown["evidence_stats"]["unknown_ids"][0]["can_id"], "0x18FF5500")

    def test_nmea_unknown_sentences_checksum_and_withheld_vendor_codes(self):
        def sentence(body):
            return f"${body}*{ft._nmea_checksum(body)}"
        lines = [sentence("GPGST,120000.00,1.0,1.0,1.0,0.0,1.0,1.0,1.0"), sentence("GPZDA,201530.00,04,07,2002,00,00"),
                 sentence("PQRST,15.0,M,45.0"), sentence("ZZHDT,12.5,T"), "$GPHDT,12.5,T*00",
                 sentence("SDDBT,10.0,f,3.0,M,1.6,F"), sentence("GPGST,115950.00,1.0,1.0,1.0,0.0,1.0,1.0,1.0")]
        report = triage_field_input("\n".join(lines) + "\n", privacy_mode="redacted")
        self.assertEqual((report["detected_format"], report["inferred_domain"]), ("nmea0183", "surface"))
        unknown = next(d for d in report["discoveries"] if d["subtype"] == "NMEA_SENTENCE")
        self.assertEqual([(e["talker"], e["sentence"], e["field_count"]) for e in unknown["evidence_stats"]["unknown_sentences"]],
                         [("GP", "ZDA", 6)])
        self.assertEqual(unknown["evidence_stats"]["proprietary_sentences"], 1)
        self.assertEqual(unknown["evidence_stats"]["proprietary_manufacturer_codes"], "withheld")
        self.assertIn(("UNKNOWN_MESSAGE_OR_FRAME_ID", "NMEA_TALKER"), codes(report))
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "CHECKSUM_OR_MALFORMED"), codes(report))
        self.assertIn(("CLOCK_PATHOLOGY", "TIMESTAMP_BACKWARDS"), codes(report))
        self.assert_clean(report, "QRST", "201530")
        self.assert_reproduces(report)

    def test_ndjson_vendor_fields_never_leak_values(self):
        secret_ip = "10.20.30.40"
        rows = [{"time_ms": 0, "depth_m": 1.5, "vendor": {"gain": 12345.6, "note": "call operator@example.com"},
                 "label": "site " + secret_ip, "pos": "35.681236, 139.767125"},
                {"time_ms": 0, "depth_m": 1.6, "vendor": {"gain": float("nan"), "note": "x"}, "label": "y", "pos": "z"},
                {"time_ms": 1000, "depth_m": 1.7, "vendor": {"gain": -0.004, "note": "x"}, "label": "y", "pos": "z"},
                {"time_ms": 400, "depth_m": 1.7, "vendor": {"gain": 3, "note": "x"}, "label": "y", "pos": "z"}]
        text = "\n".join(json.dumps(r) for r in rows) + "\n{broken\n"
        report = triage_field_input(text.encode(), privacy_mode="redacted")
        vendor = next(d for d in report["discoveries"] if d["code"] == "UNMAPPED_VENDOR_FIELDS")
        self.assertIn("unit token such as", vendor["suggested_action"])
        fields = {f["name"]: f for f in vendor["evidence_stats"]["fields"]}
        self.assertEqual(set(fields), {"vendor.gain", "vendor.note", "label", "pos"})
        self.assertEqual((fields["vendor.gain"]["inferred_type"], fields["vendor.gain"]["magnitude_min"],
                          fields["vendor.gain"]["magnitude_max"]), ("float", "-1e-03", "1e+04"))
        self.assertEqual(fields["label"]["inferred_type"], "string")
        self.assertIsNone(fields["label"]["magnitude_min"])
        self.assertFalse(vendor["evidence_stats"]["values_included"])
        nonfinite = next(d for d in report["discoveries"] if d["code"] == "NON_FINITE_NUMERIC")
        self.assertEqual(nonfinite["evidence_stats"]["by_field"], {"vendor.gain": 1})
        subtypes = {d["subtype"] for d in report["discoveries"] if d["code"] == "CLOCK_PATHOLOGY"}
        self.assertEqual(subtypes, {"TIMESTAMP_BACKWARDS", "ZERO_TIMESTAMP_PREAMBLE"})
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "MALFORMED_LINES"), codes(report))
        self.assert_clean(report, secret_ip, "operator@example.com", "12345.6", "35.681236", "site")
        self.assert_reproduces(report)

    def test_csv_tsv_and_key_value(self):
        csv_report = triage_field_input("time_ms,motor_temp_c,ch7,gizmo\n1000,40,1,a\n2000,41,nan,b\n2500,41\n",
                                        privacy_mode="redacted")
        self.assertEqual(csv_report["detected_format"], "csv")
        names = {f["name"] for f in next(d for d in csv_report["discoveries"]
                                         if d["code"] == "UNMAPPED_VENDOR_FIELDS")["evidence_stats"]["fields"]}
        self.assertEqual(names, {"ch7", "gizmo"})
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "MALFORMED_LINES"), codes(csv_report))
        tsv_report = triage_field_input("epoch_s\twheel_rpm\tmystery\n10\t5\t1\n11\t5\t2\n",
                                        privacy_mode="redacted")
        self.assertEqual((tsv_report["detected_format"], tsv_report["inferred_domain"]), ("tsv", "ground"))
        kv_report = triage_field_input("time_ms=1000 airspeed_mps=12 blob=7\ntime_ms=900 airspeed_mps=inf blob=8\n",
                                       privacy_mode="redacted")
        self.assertEqual((kv_report["detected_format"], kv_report["inferred_domain"]), ("key_value", "air"))
        self.assertIn(("NON_FINITE_NUMERIC", "NON_FINITE_VALUES"), codes(kv_report))
        self.assertIn(("CLOCK_PATHOLOGY", "TIMESTAMP_BACKWARDS"), codes(kv_report))
        for report in (csv_report, tsv_report, kv_report):
            self.assert_clean(report)
            self.assert_reproduces(report)

    def test_boot_reset_and_gap_classification(self):
        rows = [f"time_s={t} sensor_raw=1" for t in (100, 101, 102, 0.2, 1.2, 9.5)]
        report = triage_field_input("\n".join(rows))
        subtypes = {d["subtype"] for d in report["discoveries"] if d["code"] == "CLOCK_PATHOLOGY"}
        self.assertEqual(subtypes, {"BOOT_CLOCK_RESET", "MULTI_SECOND_GAP"})
        gap = next(d for d in report["discoveries"] if d["subtype"] == "MULTI_SECOND_GAP")
        self.assertEqual(gap["evidence_stats"]["max_gap_s"], 8.3)

    def test_sidecar_ndjson_episodes_and_extensions_internal_and_redacted(self):
        digest = "sha256:" + "ab" * 32
        secret_bearer = "Bearer SidecarSecretToken987654"
        secret_ip = "192.168.77.42"
        secret_email = "diver@example.com"
        secret_path = home_path("operator", "dives", "cast01.ndjson")

        def obs(ns, sem, val, *, status="good", flags=None, src="ship-a/beacon_1"):
            return {
                "record_type": "observation_extension",
                "record": {
                    "schema_version": "1",
                    "namespace": ns,
                    "semantic_id": sem,
                    "semantic_version": "1.0.0",
                    "event_time_ns": 1_700_000_123_000_000_000,
                    "clock_basis": "host_received",
                    "source": {"source_id": src, "sensor_location": "usbl_transceiver"},
                    "observation_kind": "raw",
                    "value_kind": "f64",
                    "value": {"type": "f64", "value": val},
                    "missing": None,
                    "unit": "m",
                    "resolution": None,
                    "valid_range": None,
                    "quality": {"status": status, "score": None, "flags": list(flags or [])},
                    "raw_artifacts": [{"digest": digest, "media_type": "application/x-ndjson", "role": "raw_input"}],
                    "transformer": None,
                },
            }

        def episode(ep_id, label, *, ns="subsurface.uuv", annotator="bench_fixture"):
            return {
                "record_type": "episode_annotation",
                "record": {
                    "schema_version": "1",
                    "episode_id": ep_id,
                    "window_start_ns": 1_700_000_100_000_000_000,
                    "window_end_ns": 1_700_000_108_000_000_000,
                    "taxonomy_namespace": ns,
                    "taxonomy_version": "1.0.0",
                    "label": label,
                    "annotation_kind": "observation",
                    "certainty": "suspected",
                    "label_source": {"kind": "deterministic_injection"},
                    "annotator_id": annotator,
                    "evidence": [],
                },
            }

        records = [
            obs("subsurface.uuv", "usbl_slant_range_m", 245.5),
            obs("subsurface.uuv", "usbl_slant_range_m", 246.25, status="suspect", flags=["clock_skew"],
                src=f"node@{secret_ip} Authorization: {secret_bearer}"),
            obs("subsurface.uuv", "depth_positive_down_m", 312.75, status="bad", flags=["saturated"],
                src=secret_path),
            obs("vendor.sonar", "ping_echo_intensity", 88.25),
            obs("subsurface.uuv", "x_custom_turbidity", 14.125),
            episode("ep_blackout_01", "acoustic_blackout", annotator=secret_email),
            episode("ep_collision_02", "transponder_slot_collision"),
            episode("ep_backwards_03", "timestamps_backwards"),
            episode("ep_gap_04", "gap_exceeds_1.5x_median"),
        ]
        payload = "\n".join(json.dumps(r, separators=(",", ":")) for r in records) + "\n"

        # 1. Clean canonical sidecar record alone yields zero false-positive discoveries.
        clean_only = triage_field_input(json.dumps(records[0]) + "\n", privacy_mode="redacted")
        self.assertEqual((clean_only["detected_format"], clean_only["inferred_domain"]), ("ndjson", "subsurface"))
        self.assertEqual(clean_only["discoveries"], [])

        # 2. Internal mode keeps real engineering context while masking credentials and keeping owners 未定.
        internal = triage_field_input(payload, privacy_mode="internal")
        self.assertEqual((internal["detected_format"], internal["inferred_domain"]), ("ndjson", "subsurface"))
        self.assertTrue(internal["sanitized_clean"], internal["leak_rules_hit"])
        self.assertTrue(internal["credentials_clean"])
        self.assertFalse(internal["routing"]["auto_submit_allowed"])
        self.assertEqual(
            (internal["routing"]["owner"], internal["routing"]["reviewer"], internal["routing"]["observer"]),
            ("未定", "未定", "未定"),
        )
        internal_codes = codes(internal)
        self.assertIn(("CLOCK_PATHOLOGY", "EPISODE_ACOUSTIC_BLACKOUT"), internal_codes)
        self.assertIn(("CLOCK_PATHOLOGY", "EPISODE_TIMESTAMPS_BACKWARDS"), internal_codes)
        self.assertIn(("CLOCK_PATHOLOGY", "EPISODE_GAP_EXCEEDS_1_5X_MEDIAN"), internal_codes)
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "EPISODE_TRANSPONDER_SLOT_COLLISION"), internal_codes)
        self.assertIn(("CLOCK_PATHOLOGY", "SIDECAR_CLOCK_SKEW"), internal_codes)
        self.assertIn(("PHYSICAL_OR_DRC_FINDING", "SIDECAR_SENSOR_QUALITY"), internal_codes)
        self.assertIn(("UNMAPPED_VENDOR_FIELDS", "SIDECAR_VENDOR_EXTENSION"), internal_codes)
        dumped_internal = json.dumps(internal, ensure_ascii=False)
        self.assertIn("88.25", dumped_internal)
        self.assertIn("ep_blackout_01", dumped_internal)
        self.assertNotIn("SidecarSecretToken987654", dumped_internal)
        self.assertNotIn("SidecarSecretToken987654", internal["issue_markdown"])

        # 3. Redacted mode strips values, IPs, emails, paths, episode IDs, and round-trips synthetic reproducers.
        redacted = triage_field_input(payload, privacy_mode="redacted")
        self.assertEqual((redacted["detected_format"], redacted["inferred_domain"]), ("ndjson", "subsurface"))
        self.assertTrue(redacted["zero_leak_clean"])
        self.assertFalse(redacted["routing"]["auto_submit_allowed"])
        self.assertEqual(
            (redacted["routing"]["owner"], redacted["routing"]["reviewer"], redacted["routing"]["observer"]),
            ("未定", "未定", "未定"),
        )
        self.assertEqual(codes(redacted), internal_codes)
        vendor_disc = next(d for d in redacted["discoveries"] if d["subtype"] == "SIDECAR_VENDOR_EXTENSION")
        unmapped_names = {f["name"] for f in vendor_disc["evidence_stats"]["fields"]}
        self.assertEqual(unmapped_names, {"vendor.sonar/ping_echo_intensity", "subsurface.uuv/x_custom_turbidity"})
        self.assertFalse(vendor_disc["evidence_stats"]["values_included"])
        self.assert_clean(
            redacted,
            "SidecarSecretToken987654",
            secret_ip,
            secret_email,
            secret_path,
            "88.25",
            "14.125",
            "246.25",
            "312.75",
            "ep_blackout_01",
            "1700000123000000000",
        )
        self.assert_reproduces(redacted)


class TriageBinaryLogs(unittest.TestCase):
    def test_builtin_samples(self):
        tlog = triage_field_input(sample_bytes("tlog_crc_and_dropout"))
        self.assertEqual(tlog["detected_format"], "mavlink_tlog")
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "CRC_MISMATCH"), codes(tlog))
        self.assertIn(("CLOCK_PATHOLOGY", "MULTI_SECOND_GAP"), codes(tlog))
        ulog = triage_field_input(sample_bytes("px4_ulog_ekf"))
        self.assertIn(("CLOCK_PATHOLOGY", "TIMESTAMP_JUMP"), codes(ulog))
        dataflash = triage_field_input(sample_bytes("ardupilot_bin_tail"))
        truncated = next(d for d in dataflash["discoveries"] if d["subtype"] == "LOG_TRUNCATED")
        self.assertEqual((truncated["severity"], truncated["evidence_stats"]["trailing_bytes"]), ("high", 4))
        for report in (tlog, ulog, dataflash):
            self.assertEqual(report["inferred_domain"], "air")
            self.assertTrue(report["sanitized_clean"])

    def test_unknown_mavlink_message_ids(self):
        frames = b"".join(ft._mavlink_frame(42000 + (i % 2), bytes(range(10 + i % 2)), i) for i in range(6))
        report = triage_field_input(frames)
        self.assertEqual(report["detected_format"], "mavlink_raw")
        unknown = next(d for d in report["discoveries"] if d["subtype"] == "MAVLINK_MSGID")
        ids = {e["msgid"]: e for e in unknown["evidence_stats"]["unknown_ids"]}
        self.assertEqual(set(ids), {42000, 42001})
        self.assertEqual((ids[42001]["count"], ids[42001]["payload_len_max"], ids[42001]["mavlink_version"]), (3, 11, 2))
        snippet = next(s for s in report["synthetic_reproducer"]["snippets"] if s["format"] == "mavlink_raw")
        self.assertNotIn(bytes(range(10)).hex().upper(), snippet["content"])
        again = triage_field_input(bytes.fromhex(snippet["content"]))
        self.assertEqual({d["subtype"] for d in again["discoveries"]}, {"MAVLINK_MSGID"})

    def test_drc_from_param_value_records_in_tlog(self):
        def param(name, value, index):
            return struct.pack("<fHH16sB", value, 3, index, name.encode(), 9)
        data = b"".join(tlog_frame(22, i, 1_700_000_000_000_000 + i * 1000, param(n, v, i))
                        for i, (n, v) in enumerate((("SYS_AUTOSTART", 4001.0), ("GPS_1_CONFIG", 201.0),
                                                     ("EKF2_GPS_POS_X", 120.0))))
        self.assertEqual(MESSAGES[22][3], 25)
        internal_report = triage_field_input(data)
        self.assertEqual(internal_report["privacy_mode"], "internal")
        internal_typo = next(d for d in internal_report["discoveries"] if d["subtype"] == "DRC_UNIT_TYPO")
        self.assertEqual(internal_typo["evidence_stats"]["parameter_value"], 120.0)
        self.assertEqual(internal_report["parameter_snapshot"]["EKF2_GPS_POS_X"], 120.0)
        report = triage_field_input(data, privacy_mode="redacted")
        typo = next(d for d in report["discoveries"] if d["subtype"] == "DRC_UNIT_TYPO")
        self.assertEqual((typo["code"], typo["severity"]), ("PHYSICAL_OR_DRC_FINDING", "high"))
        self.assertEqual(typo["evidence_stats"]["parameter"], "EKF2_GPS_POS_X")
        self.assertNotIn("120.0 m", json.dumps(report))
        self.assertEqual(report["parameter_snapshot"], {})
        snippet = next(s for s in report["synthetic_reproducer"]["snippets"] if s["format"] == "fc_params")
        self.assertIn("EKF2_GPS_POS_X 120.0", snippet["content"])
        self.assertIn(("PHYSICAL_OR_DRC_FINDING", "DRC_UNIT_TYPO"), codes(triage_field_input(snippet["content"])))

    def test_crc16_helper_matches_mavlink_frames(self):
        frame = ft._mavlink_frame(0, bytes(9), 0, v2=False, extra=MESSAGES[0][2])
        self.assertEqual(struct.unpack("<H", frame[-2:])[0], mavlink_crc16(frame[1:-2], MESSAGES[0][2]))


class TriageDirectoriesAndBinary(unittest.TestCase):
    def test_directory_with_params_capture_hidden_symlink_and_names_withheld(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "aaa_customer_secret_name.params").write_text(
                "# saved\nSYS_AUTOSTART 4001\nGPS_1_CONFIG 201\nEKF2_GPS_POS_X 120.0\n")
            (root / "bus.log").write_text(CANDUMP)
            (root / ".hidden.log").write_text("ignored")
            (root / "nested").mkdir()
            (root / "nested" / "extra.jsonl").write_text('{"time_ms": 1, "zork": 2}\n')
            os.symlink(root / "bus.log", root / "zz_link.log")
            report = triage_field_input(root, source_name="dir run")
        self.assertEqual(report["detected_format"], "directory_aggregate")
        self.assertEqual(report["detected_formats"], ["candump", "fc_params", "ndjson"])
        self.assertEqual(len(report["input_items"]), 3)
        self.assertEqual(report["input_files_skipped"], 1)
        self.assertIn(("PHYSICAL_OR_DRC_FINDING", "DRC_UNIT_TYPO"), codes(report))
        self.assertIn(("UNMAPPED_VENDOR_FIELDS", "VENDOR_KEYS"), codes(report))
        dumped = json.dumps(report)
        for name in ("customer_secret", "bus.log", "extra.jsonl", "nested"):
            self.assertNotIn(name, dumped)
        self.assertTrue(report["input_sha256"].startswith("sha256:"))

    def test_directory_file_limit_and_byte_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            for i in range(20):
                Path(tmp, f"f{i:02d}.csv").write_text(f"time_ms,thing\n{i},1\n")
            report = triage_field_input(Path(tmp))
            single = triage_field_input(Path(tmp, "f00.csv"))
            expected = hashlib.sha256(b"".join(Path(tmp, f"f{i:02d}.csv").read_bytes() for i in range(16))).hexdigest()
        self.assertEqual((len(report["input_items"]), report["input_files_skipped"]), (16, 4))
        self.assertEqual(report["input_sha256"], "sha256:" + expected)
        self.assertEqual(single["detected_format"], "csv")
        self.assertEqual(report["input_bytes"], sum(e["bytes"] for e in report["input_items"]))

    def test_unknown_binary_sync_header_and_reproducer(self):
        frame = bytes.fromhex("B562") + bytes([0x33, 0x44, 0x55, 0x66, 0x77, 0x88, 0x99, 0xAA])
        report = triage_field_input(b"\x00" + frame * 8)
        unknown = next(d for d in report["discoveries"] if d["subtype"] == "BINARY_SYNC_HEADER")
        self.assertEqual((unknown["evidence_stats"]["sync_header_hex"], unknown["evidence_stats"]["frame_len_mode"]),
                         ("B562", 10))
        snippet = report["synthetic_reproducer"]["snippets"][0]
        self.assertNotIn("33445566", snippet["content"])
        self.assertEqual({d["subtype"] for d in triage_field_input(bytes.fromhex(snippet["content"]))["discoveries"]},
                         {"BINARY_SYNC_HEADER"})
        bare = triage_field_input(bytes(range(256)) * 2)
        self.assertIn(("UNKNOWN_MESSAGE_OR_FRAME_ID", "UNRECOGNIZED_BINARY"), codes(bare))

    def test_builtin_binary_profiles_recognized_in_unknown_input(self):
        response = modbus_frame(bytes([1, 3, 12]) + struct.pack(">HhIHH", 4200, 15250, 1234567, 35000, 15000))
        write = modbus_frame(bytes([1, 6, 0x00, 0x10, 0x10, 0x20]))
        report = triage_field_input(response + write + response)
        self.assertEqual((report["detected_format"], report["inferred_domain"]), ("modbus_rtu_ctd", "subsurface"))
        quarantined = next(d for d in report["discoveries"] if d["code"] == "FRAMING_OR_CRC_ANOMALY")
        self.assertEqual(quarantined["subtype"], "COMMAND_FRAMES_QUARANTINED")
        pd0 = triage_field_input(pd0_ensemble() + pd0_ensemble()[:50])
        self.assertEqual(pd0["detected_format"], "rdi_pd0_ensemble_summary")
        self.assertIn(("FRAMING_OR_CRC_ANOMALY", "LOG_TRUNCATED"), codes(pd0))

    def test_unknown_text_and_empty_input(self):
        report = triage_field_input("lorem ipsum dolor\nsit amet consectetur\n")
        self.assertIn(("UNKNOWN_MESSAGE_OR_FRAME_ID", "UNRECOGNIZED_TEXT"), codes(report))
        empty = triage_field_input(b"")
        self.assertEqual((empty["detected_format"], empty["discoveries"]), ("empty", []))
        self.assertIn("No synthetic reproducer", empty["issue_markdown"])


class RoutingAndIssue(unittest.TestCase):
    def test_routing_defaults_and_onboard_contexts(self):
        report = triage_field_input(CANDUMP)
        routing = report["routing"]
        self.assertEqual(routing["target"], "core_bridge_studio_tracker")
        self.assertEqual((routing["owner"], routing["observer"], routing["reviewer"], routing["assignees"],
                          routing["auto_submit_allowed"]), ("未定", "未定", "未定", [], False))
        self.assertIn("- オブザーバー / Observer: 未定", report["issue_markdown"])
        for context in ("onboard_bench", "jetson", "module_swap"):
            with self.subTest(context=context):
                self.assertEqual(triage_field_input(CANDUMP, bench_context=context)["routing"]["target"],
                                 "onboard_bench_tracker")
        self.assertEqual(len(ft.ONBOARD_CONTEXT_DIGESTS), 4)
        self.assertTrue(ft.ONBOARD_CONTEXT_DIGESTS <= PRIVATE._SEEDS | {
            hashlib.sha256(c.encode()).hexdigest() for c in ft.ONBOARD_CONTEXTS})
        with self.assertRaises(ValueError):
            triage_field_input(CANDUMP, bench_context="Bad Context!")

    def test_domain_hint_aliases(self):
        for hint, expected in (("UUV", "subsurface"), ("usv", "surface"), ("UAV", "air"), ("UGV", "ground"),
                               ("CubeSat", "space"), ("space", "space"),
                               ("Cross-Domain", "unknown"), ("ground", "ground")):
            with self.subTest(hint=hint):
                report = triage_field_input(CANDUMP, domain_hint=hint)
                self.assertEqual(report["inferred_domain"], expected)
                self.assertEqual(report["domain_basis"][0]["source"], "domain_hint")
        with self.assertRaises(ValueError):
            triage_field_input(CANDUMP, domain_hint="subterranean_magma")

    def test_issue_markdown_sections_match_the_issue_form(self):
        for mode in ("internal", "redacted"):
            with self.subTest(mode=mode):
                report = triage_field_input(CANDUMP, privacy_mode=mode)
                markdown = report["issue_markdown"]
                positions = [markdown.index("## " + heading) for heading in SECTION_HEADINGS]
                self.assertEqual(positions, sorted(positions))
                if (ROOT / "TRACEABILITY.md").is_file() or TEMPLATE.is_file():
                    template = TEMPLATE.read_text(encoding="utf-8")
                    for heading in SECTION_HEADINGS:
                        self.assertIn(heading, template)
                for required in ("発見サマリー", "入力フィンガープリント（生ログ貼付禁止）", "検出された気づき一覧",
                                 "合成再現スニペット（機微情報ゼロ）", "振り分け先と担当（初期値：未定）"):
                    self.assertIn(required, markdown)
                self.assertIn(report["input_sha256"], markdown)
                self.assertIn("未定", markdown)
                self.assertIn("auto_submit_allowed = false", markdown)
                self.assertEqual(render_field_issue_markdown(report), markdown)
                self.assertEqual(credential_rules_hit(markdown), [])
                if mode == "redacted":
                    self.assertEqual(leak_rules_hit(markdown), [])

    def test_issue_form_structure(self):
        if not (ROOT / "TRACEABILITY.md").is_file() and not TEMPLATE.is_file():
            self.skipTest("private-tracker Issue Form is not projected to the public tree")
        text = TEMPLATE.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertEqual(lines[0], 'name: "実機・実ログ気づきレポート（Field Discovery）"')
        self.assertIn('title: "[FIELD] "', lines)
        self.assertFalse(any(re.match(r"\s*assignees\s*:", line) for line in lines))
        self.assertIn("> [!WARNING]", text)
        self.assertIn("--field-triage --redact", text)
        self.assertIn('privacy_mode="internal"', text)
        for option in ("UAV", "UGV", "USV", "UUV", "Cross-Domain", "core_bridge_studio_tracker", "onboard_bench_tracker"):
            self.assertIn(f'- "{option}"', text)
        ids = re.findall(r"^\s+id: (\S+)$", text, re.M)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue({"privacy_mode", "domain", "detected_format", "routing_target", "discoverer",
                         "technical_reviewer", "synthetic_reproducer"} <= set(ids))
        self.assertEqual(text.count('value: "未定"'), 2)
        self.assertIn('label: "発見者/担当 (Discoverer / Owner)"', text)
        self.assertIn('label: "技術確認担当 (Technical Reviewer)"', text)
        self.assertNotIn("\t", text)

    def test_report_shape_determinism_and_input_types(self):
        first = triage_field_input(CANDUMP)
        second = triage_field_input(CANDUMP.encode())
        self.assertEqual(first, second)
        self.assertEqual(first["schema"], "musubi.field-triage/1")
        self.assertEqual(first["privacy_mode"], "internal")
        self.assertEqual(first["input_bytes"], len(CANDUMP.encode()))
        self.assertEqual(first["input_sha256"], "sha256:" + hashlib.sha256(CANDUMP.encode()).hexdigest())
        self.assertEqual(first["egress_packets_sent"], 0)
        self.assertTrue(first["synthetic_reproducer"]["synthetic"])
        self.assertFalse(first["synthetic_reproducer"]["contains_input_values"])
        for discovery in first["discoveries"]:
            self.assertEqual(set(discovery) >= {"code", "severity", "category", "summary", "evidence_stats",
                                                "suggested_action"}, True)
            self.assertIn(discovery["code"], ft.CODES)
            self.assertIn(discovery["severity"], ("high", "medium", "low"))
        severities = [ft.SEVERITY_RANK[d["severity"]] for d in first["discoveries"]]
        self.assertEqual(severities, sorted(severities))
        with self.assertRaises(TypeError):
            triage_field_input(12345)
        with self.assertRaises(ValueError):
            triage_field_input(CANDUMP, privacy_mode="public")
        self.assertEqual(triage_field_input("x", source_name=home_path("eve", "a"),
                                            privacy_mode="redacted")["source_name"], "<REDACTED_PATH>")
        self.assertEqual(triage_field_input("x", source_name=home_path("eve", "a"))["source_name"],
                         home_path("eve", "a"))


class PrivacyModes(unittest.TestCase):
    def test_internal_default_preserves_real_context_and_masks_all_credentials(self):
        bearer = "Bearer LiveSecretBearer987654"
        api_key = "s" + "k-LiveApiSecretKey1234567890"
        wifi_psk = "VesselDeckWPA2Passphrase!"
        ssh_key = "-----BEGIN " + "OPENSSH PRIVATE KEY-----\nb3BlbnNzaC1rZXktdjE=\n-----END " + "OPENSSH PRIVATE KEY-----"
        rows = [
            {"time_ms": 1000, "lat": 35.681236, "lon": 139.767125, "ctd_cond_raw": 42.75,
             "host_ip": "192.168.50.11", "auth_header": "Authorization: " + bearer,
             "api_key": api_key, "wifi_psk": wifi_psk, "ssh_blob": ssh_key},
            {"time_ms": 950, "lat": 35.681240, "lon": 139.767130, "ctd_cond_raw": 43.10,
             "host_ip": "192.168.50.11", "auth_header": "ok", "api_key": api_key,
             "wifi_psk": wifi_psk, "ssh_blob": "none"},
            {"time_ms": 4500, "lat": 35.681250, "lon": 139.767140, "ctd_cond_raw": 41.25,
             "host_ip": "192.168.50.11", "auth_header": "ok", "api_key": api_key,
             "wifi_psk": wifi_psk, "ssh_blob": "none"},
        ]
        ndjson = "\n".join(json.dumps(r) for r in rows) + "\n"
        internal = triage_field_input(ndjson)
        self.assertEqual(internal["privacy_mode"], "internal")
        self.assertTrue(internal["sanitized_clean"], internal["leak_rules_hit"])
        self.assertTrue(internal["credentials_clean"])
        self.assertFalse(internal["zero_leak_clean"])
        dumped_internal = json.dumps(internal, ensure_ascii=False)
        # Real engineering values, coordinates, IPs and timestamps stay intact in internal mode:
        for kept in ("35.681236", "139.767125", "192.168.50.11", "42.75", "43.1", "41.25"):
            self.assertIn(kept, dumped_internal)
            self.assertIn(kept, internal["issue_markdown"])
        clock_disc = next(d for d in internal["discoveries"] if d["subtype"] == "TIMESTAMP_BACKWARDS")
        self.assertEqual(clock_disc["evidence_stats"]["sample_deltas"],
                         [{"prev_s": 1.0, "cur_s": 0.95, "delta_s": -0.05}])
        # Every credential / secret is masked in both JSON report and Issue Markdown:
        for secret in ("LiveSecretBearer987654", api_key, wifi_psk, "b3BlbnNzaC1rZXktdjE="):
            self.assertNotIn(secret, dumped_internal)
            self.assertNotIn(secret, internal["issue_markdown"])

        # Switching the exact same log to privacy_mode="redacted" strips coordinates, IPs and values too:
        redacted = triage_field_input(ndjson, privacy_mode="redacted")
        self.assertEqual(redacted["privacy_mode"], "redacted")
        self.assertTrue(redacted["sanitized_clean"])
        self.assertTrue(redacted["zero_leak_clean"])
        dumped_redacted = json.dumps(redacted, ensure_ascii=False)
        for stripped in ("35.681236", "139.767125", "192.168.50.11", "42.75", "LiveSecretBearer987654",
                         api_key, wifi_psk, "b3BlbnNzaC1rZXktdjE="):
            self.assertNotIn(stripped, dumped_redacted)
            self.assertNotIn(stripped, redacted["issue_markdown"])

    def test_internal_mode_masks_positional_csv_secret_columns(self):
        csv_text = ("time_ms,wifi_psk,password,sonar_raw,lat,lon\n"
                    "1000,DeckWifiSecret99!,AdminPass42!,884.5,35.123456,139.654321\n"
                    "2000,DeckWifiSecret99!,AdminPass42!,891.2,35.123457,139.654322\n")
        report = triage_field_input(csv_text)
        dumped = json.dumps(report, ensure_ascii=False)
        self.assertNotIn("DeckWifiSecret99!", dumped)
        self.assertNotIn("AdminPass42!", dumped)
        self.assertIn("884.5", dumped)
        self.assertIn("35.123456", dumped)
        self.assertTrue(report["credentials_clean"])

    def test_internal_mode_candump_and_nmea_keep_offending_frames_bounded_to_20_lines_and_48kb(self):
        # 60 distinct unknown CAN IDs + 40 vendor JSON columns to stress both bounds (<= 20 lines, <= 48 KiB).
        can_lines = [f"({1700000000 + i * 0.1:.6f}) can0 {0x18FF0000 + (i << 8):08X}#DEADBEEF{i:08X}"
                     for i in range(60)]
        can_report = triage_field_input("\n".join(can_lines) + "\n")
        self.assertEqual(can_report["privacy_mode"], "internal")
        self.assertLessEqual(len(can_report["representative_samples"]), 20)
        self.assertGreaterEqual(len(can_report["representative_samples"]), 15)
        self.assertIn("DEADBEEF00000000", can_report["issue_markdown"])
        self.assertLessEqual(len(can_report["issue_markdown"].encode("utf-8")), 48 * 1024)

        # Large multi-file directory stress test for the 48 KiB Issue Markdown cap.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "01_can.candump").write_text("\n".join(can_lines) + "\n")
            big_rows = [{f"vendor_sensor_{j}": 100.25 + i + j for j in range(32)} | {"time_ms": 1000 - i * 10}
                        for i in range(40)]
            (root / "02_records.jsonl").write_text("\n".join(json.dumps(r) for r in big_rows) + "\n{broken\n")
            (root / "03_fc.params").write_text(
                "SYS_AUTOSTART 4001\nGPS_1_CONFIG 201\nEKF2_GPS_POS_X 120.0\n"
                + "\n".join(f"CUSTOM_PARAM_{k} {k * 1.5}" for k in range(80)) + "\n")
            agg = triage_field_input(root)
        self.assertLessEqual(len(agg["representative_samples"]), 20)
        self.assertLessEqual(len(agg["issue_markdown"].encode("utf-8")), 48 * 1024)
        for heading in SECTION_HEADINGS:
            self.assertIn("## " + heading, agg["issue_markdown"])


class PublicSurfaceAndBoundaries(unittest.TestCase):
    INTERNAL_ID = re.compile(r"\b(?:EC-\d{3}|UN-\d{3}|CAP-\d+|AUD2-\d+|ADR-\d+|SFA-\d+|DR-\d+|WP-[0-9A-Za-z]+|"
                             r"MUS-UX-\d+)\b")

    def test_projected_files_pass_the_restricted_surface_guard(self):
        extra = [str(TEMPLATE.relative_to(ROOT))] if TEMPLATE.is_file() else []
        for rel in PUBLIC_FILES + extra:
            with self.subTest(file=rel):
                text = (ROOT / rel).read_text(encoding="utf-8")
                self.assertIsNone(PRIVATE.search(text))
                self.assertIsNone(self.INTERNAL_ID.search(text))
                self.assertIsNone(re.search(r"(?:[A-Za-z]:)?[\\/](?:Users|home)[\\/][A-Za-z0-9._-]", text))
                self.assertIsNone(re.search(r"https?://", text))

    def test_modules_have_no_network_or_transmit_surface(self):
        forbidden_imports = {"socket", "urllib", "http", "requests", "subprocess", "ssl", "asyncio", "smtplib"}
        forbidden_calls = {"send", "sendto", "sendall", "connect", "create_connection", "urlopen", "write", "post"}
        for rel in MODULES:
            with self.subTest(module=rel):
                tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
                imported = {alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import)
                            for alias in node.names}
                imported |= {(node.module or "").split(".")[0] for node in ast.walk(tree)
                             if isinstance(node, ast.ImportFrom)}
                self.assertFalse(imported & forbidden_imports)
                calls = {node.func.attr for node in ast.walk(tree)
                         if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
                self.assertFalse(calls & forbidden_calls)

    def test_modules_have_no_placeholder_statements(self):
        for rel in MODULES + ["tests/test_phase11_field_and_binary.py"]:
            with self.subTest(module=rel):
                tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
                self.assertFalse(any(isinstance(node, ast.Pass) for node in ast.walk(tree)))
                raised = [node for node in ast.walk(tree) if isinstance(node, ast.Raise) and node.exc is not None
                          and "NotImplementedError" in ast.dump(node.exc)]
                self.assertEqual(raised, [])
                mock_imports = [
                    alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
                    if "mock" in alias.name.lower()
                ] + [
                    node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
                    if "mock" in node.module.lower()
                ]
                self.assertEqual(mock_imports, [])

    def test_catalog_documents_are_strict_json(self):
        for path in sorted((ROOT / "python/musubi_bridges/binary_catalog").glob("*.json")):
            with self.subTest(path=path.name):
                document = json.loads(path.read_text(encoding="utf-8"),
                                      parse_constant=lambda c: self.fail(f"non-finite constant {c}"))
                self.assertTrue(document["profiles"])
                self.assertTrue(all(isinstance(p.get("source_basis"), str) and p["source_basis"]
                                    for p in document["profiles"]))

    def test_triage_values_are_finite(self):
        report = triage_field_input('{"time_ms": 1, "odd": Infinity}\n{"time_ms": 2, "odd": -Infinity}\n')
        json.dumps(report, allow_nan=False)
        self.assertEqual(next(d for d in report["discoveries"] if d["code"] == "NON_FINITE_NUMERIC")
                         ["evidence_stats"]["by_field"], {"odd": 2})
        self.assertFalse(any(isinstance(v, float) and not math.isfinite(v) for v in _walk(report)))


def _walk(obj):
    if isinstance(obj, dict):
        for value in obj.values():
            yield from _walk(value)
    elif isinstance(obj, list):
        for value in obj:
            yield from _walk(value)
    else:
        yield obj


if __name__ == "__main__":
    unittest.main()
