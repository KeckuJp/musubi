"""Real-world log parameters and reverse rig reconstruction.

Every binary fixture here is built in memory from the format specifications, so the
repository carries no captured logs.
"""

import contextlib
import io
import json
import math
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from musubi_bench import cli
from musubi_bench._mavlink_table import MESSAGES
from musubi_bench.asset_builder import check_asset
from musubi_bench.catalog_loader import PRIVATE, catalog
from musubi_bench.drc import run_drc
from musubi_bench.fc_params import BOARD_ROTATIONS, export_rig_config, rotation_code
from musubi_bench.log_samples import ULOG_MAGIC, crc16
from musubi_bench.log_xray import MAX_PARAMS, inspect_log, param_value, ulog_layout, ulog_sizes
from musubi_bench.rig_reconstruct import SCHEMA, board_rpy, can_reconstruct_from_params, reconstruct_rig
from musubi_bench.server import BODY_SIZE, Handler
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.studio import Studio
from musubi_bench.studio_replay import log_run

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "python/musubi_bench/ui"
PARTS_DIR = ROOT / "python/musubi_bench/catalog/parts"
NEW_PARTS = ("fc_h7_redundant", "gnss_rtk_dualband", "lidar_dome_360", "rangefinder_laser")
START_US = 4_000_000


def close(test, actual, expected, tol=1e-3):
    test.assertEqual(len(actual), len(expected))
    for a, b in zip(actual, expected):
        test.assertAlmostEqual(a, b, delta=tol)


def by_id(result):
    return {p["part_id"]: p for p in result["rig"]["parts"]}


def px4_dump(values):
    rows = ["# Onboard parameters for Vehicle 1", "# Vehicle-Id Component-Id Name Value Type"]
    rows += [f"1\t1\t{k}\t{v}\t{6 if isinstance(v, int) else 9}" for k, v in values.items()]
    return "\n".join(rows) + "\n"


# ---------------------------------------------------------------- MAVLink fixtures

def mav(msgid, seq, payload, *, v2=True, component=1, system=1):
    _, _, extra, size = MESSAGES[msgid]
    payload = payload.ljust(size, b"\0")
    if v2:
        header = bytes([len(payload), 0, 0, seq % 256, system, component]) + msgid.to_bytes(3, "little")
    else:
        header = bytes([len(payload), seq % 256, system, component, msgid])
    frame = header + payload
    return (b"\xfd" if v2 else b"\xfe") + frame + struct.pack("<H", crc16(frame, extra))


def param_frame(seq, name, value, kind, *, bytewise=True, component=1, v2=True):
    if kind in (9, 10):
        raw = struct.pack("<f", value)
    elif bytewise:
        raw = struct.pack("<i" if value < 0 else "<I", value)
    else:
        raw = struct.pack("<f", float(value))
    payload = raw + struct.pack("<HH16sB", 40, seq, name.encode(), kind)
    return mav(22, seq, payload, component=component, v2=v2)


MAV_PARAMS = [("SYS_AUTOSTART", 4001, 6, True), ("SENS_BOARD_ROT", 0, 6, False), ("GPS_1_CONFIG", 201, 6, True),
              ("EKF2_GPS_POS_X", -.05, 9, True), ("EKF2_GPS_POS_Y", .02, 9, True), ("EKF2_GPS_POS_Z", -.12, 9, True),
              ("EKF2_GPS_CTRL", 7, 6, False)]


def mavlink_stream(stamped):
    """Parameters, then fused and raw GNSS fixes at 5 Hz, as a .tlog or a raw MAVLink 2 capture."""
    frames = [param_frame(i, name, value, kind, bytewise=bytewise)
              for i, (name, value, kind, bytewise) in enumerate(MAV_PARAMS)]
    # A camera component's parameters must not mix with the autopilot's.
    frames.append(param_frame(7, "SYS_AUTOSTART", 9, 6, component=100))
    seq = 8
    for tick in range(10):
        ms = 1000 + tick * 200
        lat, lon = 356000000 + tick * 30, 1397000000 + tick * 40
        frames.append(mav(33, seq, struct.pack("<Iiiii", ms, lat, lon, 40000, 2000)))
        frames.append(mav(24, seq + 1, struct.pack("<Qiii", ms * 1000, lat + 5, lon + 5, 40300)
                          + bytes(8) + bytes([3, 12])))
        seq += 2
    if not stamped:
        return b"".join(frames)
    return b"".join(struct.pack(">Q", 1_700_000_000_000_000 + i * 50_000) + f for i, f in enumerate(frames))


# ---------------------------------------------------------------- ULog fixtures

def ulog_msg(tag, payload):
    return struct.pack("<Hc", len(payload), tag) + payload


def ulog_param(name, value, *, default=False):
    kind = b"int32_t " if isinstance(value, int) else b"float "
    key = kind + name.encode()
    raw = struct.pack("<i" if isinstance(value, int) else "<f", value)
    return ulog_msg(b"Q" if default else b"P", (b"\x01" if default else b"") + bytes([len(key)]) + key + raw)


GPS_FORM = (b"sensor_gps:uint64_t timestamp;uint32_t device_id;uint8_t[4] _padding0;double latitude_deg;"
            b"double longitude_deg;double altitude_msl_m;uint8_t fix_type;uint8_t[7] _padding1;")
ULOG_PARAMS = dict(SYS_AUTOSTART=4001, SENS_BOARD_ROT=4, GPS_1_CONFIG=201, GPS_2_CONFIG=202,
                   EKF2_GPS_POS_X=-.06, EKF2_GPS_POS_Y=.05, EKF2_GPS_POS_Z=-.11, EKF2_GPS_CTRL=7)


def ulog_header(incompat=0, appended=0):
    flags = bytes(8) + bytes([incompat]) + bytes(7) + struct.pack("<3Q", appended, 0, 0)
    return ULOG_MAGIC + b"\x01" + struct.pack("<Q", START_US) + ulog_msg(b"B", flags)


def ulog_body(params=ULOG_PARAMS, extra=b""):
    body = [ulog_msg(b"F", GPS_FORM),
            ulog_msg(b"I", bytes([len(b"char[4] ver_sw")]) + b"char[4] ver_sw" + b"v115"),
            ulog_msg(b"M", b"\x00" + bytes([len(b"char[3] perf_top")]) + b"char[3] perf_top" + b"cpu"),
            *(ulog_param(k, v) for k, v in params.items()), extra,
            ulog_msg(b"A", struct.pack("<BH", 0, 1) + b"sensor_gps"),
            ulog_msg(b"A", struct.pack("<BH", 1, 2) + b"sensor_gps")]
    for i in range(6):
        stamp = START_US + i * 200_000
        for ident, shift in ((1, 0.), (2, .000004)):
            body.append(ulog_msg(b"D", struct.pack("<HQI4sdddB7s", ident, stamp, 7, bytes(4), 35.6 + i * 1e-5 + shift,
                                                   139.7 + i * 1e-5, 40. + i * .1, 3, bytes(7))))
    return b"".join(body)


def px4_ulog(**kw):
    return ulog_header() + ulog_body(**kw)


# ---------------------------------------------------------------- DataFlash fixtures

def bin_log(params, *, clocked_parm=True):
    magic = b"\xa3\x95"

    def fmt(msgid, size, name, form, labels):
        return magic + b"\x80" + struct.pack("<BB4s16s64s", msgid, size, name, form, labels)

    def row(msgid, form, *values):
        return magic + bytes([msgid]) + struct.pack("<" + form, *values)

    parm_form, parm_labels = (b"QNff", b"TimeUS,Name,Value,Default") if clocked_parm else (b"Nf", b"Name,Value")
    parm_size = 3 + struct.calcsize("<" + parm_form.decode().replace("N", "16s"))
    out = [fmt(128, 89, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns"),
           fmt(66, 76, b"UNIT", b"QbZ", b"TimeUS,Id,Label"),
           fmt(67, 20, b"MULT", b"Qbd", b"TimeUS,Id,Mult"),
           fmt(68, 44, b"FMTU", b"QBNN", b"TimeUS,FmtType,UnitIds,MultIds"),
           fmt(64, parm_size, b"PARM", parm_form, parm_labels),
           fmt(65, 25, b"GPS", b"QBBLLe", b"TimeUS,I,Status,Lat,Lng,Alt"),
           row(66, "Qb64s", 0, ord("d"), b"deg"),
           row(67, "Qbd", 0, ord("7"), 1e-7),
           row(68, "QB16s16s", 0, 65, b"s#-DUU", b"F--GGB")]
    for name, value in params.items():
        if clocked_parm:
            out.append(row(64, "Q16sff", 1000, name.encode(), value, 0.))
        else:
            out.append(row(64, "16sf", name.encode(), value))
    for i in range(6):
        for instance, shift in ((0, 0), (1, 40)):
            out.append(row(65, "QBBiii", 2_000_000 + i * 200_000, instance, 3,
                           -335000000 + i * 25 + shift, 1511000000 + i * 25, 1200 + i * 5))
    return b"".join(out)


AP_PARAMS = dict(Q_ENABLE=1, AHRS_ORIENTATION=0, GPS1_TYPE=1, GPS2_TYPE=1, GPS1_POS_X=-.05, GPS1_POS_Y=-.07,
                 GPS1_POS_Z=-.1, GPS2_POS_X=-.05, GPS2_POS_Y=.07, GPS2_POS_Z=-.1, FENCE_ENABLE=0)


# ---------------------------------------------------------------- HTTP helper

class MemorySocket:
    def __init__(self, wire):
        self.input = io.BytesIO(wire)
        self.output = bytearray()

    def makefile(self, *args):
        return self.input

    def sendall(self, data):
        self.output.extend(data)

    def settimeout(self, seconds):
        pass


def request(engine, method, path, body=b"", headers=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **(headers or {})}
    headers = {"Host": "127.0.0.1", BODY_SIZE: str(len(body)), **(headers or {})}
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    sock = MemorySocket((head + "\r\n").encode() + body)
    Handler(sock, ("127.0.0.1", 4242), SimpleNamespace(engine=engine, ui_dir=UI))
    head, data = bytes(sock.output).split(b"\r\n\r\n", 1)
    lines = head.decode().split("\r\n")
    fields = dict(line.split(": ", 1) for line in lines[1:])
    return int(lines[0].split()[1]), json.loads(data) if fields["Content-Type"].startswith("application/json") else data


def authored_rig():
    """A dual-GNSS quadrotor with a yawed controller, flow sensor and an armed geofence."""
    return normalize_rig(dict(
        name="bench quad", chassis="quadrotor",
        safety_cage=dict(enabled=True, bounds_m=dict(x=[-40, 40], y=[-40, 40], z=[0, 30]), max_speed_mps=8,
                         max_tilt_deg=35, max_divergence_m=2.5),
        parts=[part("fc-core", "flight_controller", [.01, 0, .03], [0, 0, -90], label="FC"),
               part("battery", "battery", [0, 0, -.032], connected_to="fc-core", binding="power://main"),
               part("gnss-a", "gnss", [-.06, .04, .12], connected_to="fc-core", binding="serial://gps1"),
               part("gnss-b", "gnss", [-.06, -.07, .12], connected_to="fc-core", binding="serial://gps2"),
               part("flow", "optical_flow", [.07, 0, -.03], connected_to="fc-core", binding="i2c://0x42")]))


class CatalogPartTests(unittest.TestCase):
    def test_new_parts_validate_and_compose(self):
        defs = catalog()
        for slug in NEW_PARTS:
            path = PARTS_DIR / f"{slug}.json"
            self.assertEqual(check_asset(path.read_text(), path), {"passed": True, "findings": []}, slug)
            row = defs["part_defs"][slug]
            self.assertGreater(len(row["primitives"]), 2, slug)
            self.assertIsNone(PRIVATE.search(path.read_text()), slug)
        self.assertEqual(defs["part_defs"]["rangefinder_laser"]["sensor_volume"]["kind"], "downward_beam")
        self.assertEqual(defs["part_defs"]["lidar_dome_360"]["sensor_volume"]["kind"], "cone")
        self.assertEqual(defs["part_defs"]["gnss_rtk_dualband"]["datum_hint"], "explicit_msl_or_hae")
        self.assertGreaterEqual(defs["part_defs"]["fc_h7_redundant"]["ports_provided"]["uart"], 6)
        rig = normalize_rig(dict(name="new parts", chassis="hexacopter", safety_cage=dict(enabled=False), parts=[
            part("fc", "fc_h7_redundant", [0, 0, .02]),
            part("rtk", "gnss_rtk_dualband", [-.1, 0, .16], connected_to="fc", binding="serial://gps1"),
            part("dome", "lidar_dome_360", [.16, 0, .05], connected_to="fc", binding="eth://lidar"),
            part("alt", "rangefinder_laser", [.05, 0, -.06], connected_to="fc", binding="serial://telem2")]))
        self.assertEqual(sum(defs["part_defs"][p["kind"]]["mass_g"] for p in rig["parts"]), 76 + 54 + 265 + 18)
        self.assertGreater(rig["budget"]["total_mass_g"], 76 + 54 + 265 + 18)
        codes = {v["code"] for v in run_drc(rig)["violations"]}
        self.assertNotIn("DRC_PART_OVERLAP", codes)


class ReconstructTests(unittest.TestCase):
    def test_every_board_rotation_round_trips(self):
        for code in BOARD_ROTATIONS.values():
            self.assertEqual(rotation_code(dict(part_id="fc", mount_rpy_deg=board_rpy(code))), code)

    def test_px4_export_round_trips_frd_to_flu(self):
        rig = authored_rig()
        text = export_rig_config(rig, "px4")["content"]
        text += px4_dump(dict(SYS_AUTOSTART=4001, GPS_1_CONFIG=201, GPS_2_CONFIG=202, EKF2_OF_CTRL=1)).split("\n", 2)[2]
        result = reconstruct_rig(text, source_name="captures\\bench/quad.params")
        parts = by_id(result)
        self.assertEqual((result["schema"], result["detected_stack"], result["chassis"]), (SCHEMA, "px4", "quadrotor"))
        self.assertEqual(result["source_name"], "quad.params")
        self.assertEqual(result["rig"]["authored_by"], "reconstruct")
        self.assertEqual(parts["fc-core"]["mount_rpy_deg"], [0, 0, -90])
        close(self, parts["fc-core"]["mount_xyz_m"], [.01, 0, .03])
        close(self, parts["gnss-primary"]["mount_xyz_m"], [-.06, .04, .12])
        close(self, parts["flow-belly"]["mount_xyz_m"], [.07, 0, -.03])
        # PX4 stores one GNSS lever arm, so the second receiver is placed on a default mast.
        self.assertEqual(result["provenance"]["gnss-secondary"]["mount_xyz_m"], "default_assumed")
        self.assertEqual([parts[k]["binding"] for k in ("gnss-primary", "gnss-secondary", "flow-belly")],
                         ["serial://gps1", "serial://gps2", "i2c://0x42"])
        cage = result["rig"]["safety_cage"]
        self.assertTrue(cage["enabled"])
        self.assertEqual((cage["bounds_m"]["x"], cage["bounds_m"]["z"][1]), ([-40., 40.], 30.))
        self.assertTrue(result["param_audit"]["passed"], result["param_audit"]["findings"])
        self.assertEqual(result["param_audit"]["findings"], [])
        self.assertIn("SYS_AUTOSTART", result["recognized_keys"])

    def test_ardupilot_export_round_trips_both_receivers(self):
        rig = authored_rig()
        text = export_rig_config(rig, "ardupilot")["content"] + "SERIAL3_PROTOCOL,5\nSERIAL4_PROTOCOL,5\nFLOW_TYPE,6\n"
        result = reconstruct_rig(text, source_name="quad.param")
        parts = by_id(result)
        self.assertEqual((result["detected_stack"], result["chassis"]), ("ardupilot", "quadrotor"))
        self.assertEqual(parts["fc-core"]["mount_rpy_deg"], [0, 0, -90])
        close(self, parts["fc-core"]["mount_xyz_m"], [.01, 0, .03])
        close(self, parts["gnss-primary"]["mount_xyz_m"], [-.06, .04, .12])
        close(self, parts["gnss-secondary"]["mount_xyz_m"], [-.06, -.07, .12])
        close(self, parts["flow-belly"]["mount_xyz_m"], [.07, 0, -.03])
        self.assertEqual(parts["gnss-primary"]["binding"], "serial://serial3")
        self.assertEqual(parts["gnss-secondary"]["binding"], "serial://serial4")
        self.assertTrue(result["rig"]["safety_cage"]["enabled"])
        self.assertTrue(result["param_audit"]["passed"], result["param_audit"]["findings"])
        self.assertEqual(result["provenance"]["gnss-secondary"]["mount_xyz_m"], "GPS_POS2_X/GPS_POS2_Y/GPS_POS2_Z")

    def test_forgotten_lever_arm_fails_drc(self):
        base = dict(SYS_AUTOSTART=4001, GPS_1_CONFIG=201, GPS_2_CONFIG=202, EKF2_GPS_POS_X=0., EKF2_GPS_POS_Y=0.,
                    EKF2_GPS_POS_Z=0.)
        for imu in ({}, dict(EKF2_IMU_POS_X=0., EKF2_IMU_POS_Y=0., EKF2_IMU_POS_Z=0.)):
            result = reconstruct_rig(px4_dump(base | imu))
            violations = [v for v in result["drc_report"]["violations"] if "gnss-primary" in
                          (v["part_id"], v.get("interfering_part_id"))]
            self.assertFalse(result["drc_report"]["passed"])
            self.assertTrue({"DRC_PART_OVERLAP", "DRC_MAG_KEEPOUT"} & {v["code"] for v in violations}, violations)
            self.assertTrue(any("[0, 0, 0]" in n for n in result["notes"]))
        measured = reconstruct_rig(px4_dump(base | dict(EKF2_GPS_POS_X=-.04, EKF2_GPS_POS_Z=-.12)))
        self.assertTrue(measured["drc_report"]["passed"], measured["drc_report"]["violations"])

    def test_stock_default_dumps(self):
        ap = dict(FRAME_CLASS=1, AHRS_ORIENTATION=0, GPS_TYPE=1, GPS_TYPE2=0, GPS_POS1_X=-.04, GPS_POS1_Y=0,
                  GPS_POS1_Z=-.12, GPS_POS2_X=0, GPS_POS2_Y=0, GPS_POS2_Z=0, SERIAL1_PROTOCOL=2, SERIAL2_PROTOCOL=2,
                  SERIAL3_PROTOCOL=5, SERIAL4_PROTOCOL=5, SERIAL5_PROTOCOL=-1, FENCE_ENABLE=0, FENCE_RADIUS=300,
                  FENCE_ALT_MAX=100)
        result = reconstruct_rig("".join(f"{k},{v}\n" for k, v in ap.items()))
        parts = by_id(result)
        # Stock SERIAL3/SERIAL4 GPS ports do not add a receiver that GPS_TYPE2 0 disables.
        self.assertNotIn("gnss-secondary", parts)
        self.assertEqual(parts["gnss-primary"]["binding"], "serial://serial3")
        self.assertFalse(result["rig"]["safety_cage"]["enabled"])
        self.assertTrue(result["param_audit"]["passed"], result["param_audit"]["findings"])
        self.assertIn("gnss-secondary", by_id(reconstruct_rig({k: v for k, v in ap.items() if k != "GPS_TYPE2"})))
        px4 = dict(SYS_AUTOSTART=4001, SENS_BOARD_ROT=0, GPS_1_CONFIG=201, GPS_2_CONFIG=0, MAV_0_CONFIG=101,
                   RC_PORT_CONFIG=300, EKF2_GPS_CTRL=7, EKF2_GPS_POS_X=-.04, EKF2_GPS_POS_Y=0., EKF2_GPS_POS_Z=-.12,
                   EKF2_RNG_CTRL=1, EKF2_OF_CTRL=0, GF_ACTION=2, GF_MAX_HOR_DIST=0., GF_MAX_VER_DIST=0.)
        result = reconstruct_rig(px4_dump(px4))
        audit = result["param_audit"]
        self.assertEqual(sorted(by_id(result)), ["battery", "fc-core", "gnss-primary"])
        self.assertFalse(result["rig"]["safety_cage"]["enabled"])
        self.assertTrue(audit["passed"], audit["findings"])
        self.assertEqual([f["parameter"] for f in audit["waived_findings"]], ["GF_ACTION"])
        self.assertTrue(any("waived_findings" in n for n in result["notes"]))
        self.assertTrue(result["drc_report"]["passed"], result["drc_report"]["violations"])
        # A warn-only action with distances still differs from the blocking rig cage.
        warn = reconstruct_rig(px4_dump(px4 | dict(GF_ACTION=1, GF_MAX_HOR_DIST=80., GF_MAX_VER_DIST=40.)))
        self.assertEqual([f["parameter"] for f in warn["param_audit"]["findings"]], ["GF_ACTION"])
        self.assertNotIn("waived_findings", warn["param_audit"])

    def test_corrupt_offsets_fall_back_to_defaults(self):
        result = reconstruct_rig({"SYS_AUTOSTART": 4001, "GPS_1_CONFIG": 201, "EKF2_GPS_POS_X": 1e300,
                                  "EKF2_IMU_POS_Z": -1e30, "EKF2_OF_CTRL": 1, "EKF2_OF_POS_Y": 1e6, "GF_ACTION": 2,
                                  "GF_MAX_HOR_DIST": 1e300, "GF_MAX_VER_DIST": 60.})
        for pid in ("fc-core", "gnss-primary", "flow-belly"):
            self.assertEqual(result["provenance"][pid]["mount_xyz_m"], "default_assumed", pid)
        self.assertEqual(sum("not a body lever arm" in n for n in result["notes"]), 3)
        cage = result["rig"]["safety_cage"]
        self.assertTrue(cage["enabled"])
        self.assertEqual((cage["bounds_m"]["x"], cage["bounds_m"]["z"][1]), ([-15, 15], 60.))
        self.assertTrue(any("not a usable cage bound" in n for n in result["notes"]))

    def test_detection_heuristics(self):
        cases = [("Q_ENABLE,1\nFRAME_CLASS,1\n", "vtol"), ("FRAME_CLASS,2\nCRUISE_SPEED,2\n", "usv"),
                 ("FRAME_CLASS,1\nCRUISE_SPEED,2\n", "ugv"), ("SURFACE_DEPTH,-10\nFRAME_CONFIG,1\n", "rov"),
                 ("PTCH2SRV_TCONST,0.5\nAHRS_ORIENTATION,0\n", "fixed_wing"), ("FRAME_CLASS,2\n", "hexacopter"),
                 ("SYS_AUTOSTART,13000\n", "vtol"), ("SYS_AUTOSTART,6001\n", "hexacopter"),
                 ("SYS_AUTOSTART,2100\n", "fixed_wing")]
        for text, chassis in cases:
            self.assertEqual(reconstruct_rig(text)["chassis"], chassis, text)
        unknown = reconstruct_rig("GPS_1_CONFIG,201\n")
        self.assertEqual(unknown["chassis"], "quadrotor")
        self.assertTrue(any("assuming a quadrotor" in n for n in unknown["notes"]))

    def test_receiver_and_rangefinder_evidence(self):
        plain = by_id(reconstruct_rig("SYS_AUTOSTART,4001\nGPS_1_CONFIG,201\nEKF2_GPS_CTRL,7\nEKF2_RNG_CTRL,1\n"))
        self.assertEqual(plain["gnss-primary"]["kind"], "gnss")
        self.assertNotIn("gnss-secondary", plain)
        self.assertNotIn("rng-belly", plain)
        heading = reconstruct_rig("SYS_AUTOSTART,4001\nGPS_1_CONFIG,201\nEKF2_GPS_CTRL,15\nEKF2_HGT_REF,2\n")
        parts = by_id(heading)
        self.assertEqual(parts["gnss-primary"]["kind"], "gnss_rtk_dualband")
        self.assertIn("gnss-secondary", parts)
        self.assertEqual(parts["rng-belly"]["kind"], "rangefinder_laser")
        self.assertIn("EKF2_GPS_POS_Z", export_rig_config(heading["rig"], "px4")["content"])
        self.assertTrue(any(c["part_id"] == "gnss-primary" for c in heading["drc_report"]["overlays"]["fov_cones"]))
        driver = by_id(reconstruct_rig("SYS_AUTOSTART,4001\nSENS_TFMINI_CFG,102\nSER_TEL2_BAUD,115200\n"))
        self.assertEqual(driver["rng-belly"]["binding"], "serial://telem2?baud=115200")
        # A full ArduPilot backup lists GPS_POS2 at zero without a second receiver.
        single = by_id(reconstruct_rig("FRAME_CLASS,1\nGPS1_TYPE,1\nGPS2_TYPE,0\nGPS_POS2_X,0\nGPS_POS2_Y,0\n"
                                       "GPS_POS2_Z,0\nRNGFND1_TYPE,8\nSERIAL4_PROTOCOL,9\nSERIAL4_BAUD,115\n"))
        self.assertNotIn("gnss-secondary", single)
        self.assertEqual(single["rng-belly"]["binding"], "serial://serial4?baud=115200")
        busy = reconstruct_rig("SYS_AUTOSTART,4001\n" + "".join(
            f"{k},{v}\n" for k, v in dict(GPS_1_CONFIG=201, GPS_2_CONFIG=202, MAV_0_CONFIG=101, MAV_1_CONFIG=102,
                                          SENS_TFMINI_CFG=103, RC_PORT_CONFIG=300).items()))
        self.assertEqual(by_id(busy)["fc-core"]["kind"], "fc_h7_redundant")
        self.assertEqual(busy["provenance"]["fc-core"]["uart_peripherals"], 6)

    def test_dict_input_and_gate(self):
        self.assertFalse(can_reconstruct_from_params({}))
        self.assertFalse(can_reconstruct_from_params({"MC_ROLL_P": 6.5}))
        self.assertFalse(can_reconstruct_from_params([("SYS_AUTOSTART", 4001)]))
        self.assertTrue(can_reconstruct_from_params({"GPS2_POS_X": .1}))
        self.assertTrue(can_reconstruct_from_params({"SYS_AUTOSTART": 4001, "bad key": 1, "X": math.nan}))
        result = reconstruct_rig({"SYS_AUTOSTART": 4001, "SENS_BOARD_ROT": 2, "bad key": 1, "NAN_KEY": math.nan,
                                  "FLAG": True})
        self.assertEqual(result["parameter_count"], 2)
        self.assertEqual(by_id(result)["fc-core"]["mount_rpy_deg"], [0, 0, -90])
        mixed = reconstruct_rig({"SENS_BOARD_ROT": 0, "FENCE_ENABLE": 1})
        self.assertIsNone(mixed["param_audit"])
        self.assertTrue(mixed["notes"][0].startswith("Parameter audit skipped"))
        with self.assertRaises(ValueError):
            reconstruct_rig(42)


class LogParameterTests(unittest.TestCase):
    def test_ulog_parameters_and_dual_gps_reconstruction(self):
        data = px4_ulog()
        report = inspect_log(data, "flight.ulg")
        self.assertEqual(report["detected_format"], "px4_ulog")
        self.assertEqual(report["extracted_params"], ULOG_PARAMS)
        self.assertEqual(report["extracted_param_count"], len(ULOG_PARAMS))
        self.assertFalse([a for a in report["anomalies"] if a["severity"] == "error"], report["anomalies"])
        run = log_run(data, "flight.ulg")
        parts = by_id(run)
        self.assertEqual(run["rig"]["authored_by"], "reconstruct")
        self.assertEqual(run["reconstruction"]["chassis"], "quadrotor")
        self.assertEqual(parts["fc-core"]["mount_rpy_deg"], [0, 0, 180])
        close(self, parts["gnss-primary"]["mount_xyz_m"], [-.06, -.05, .11])
        self.assertIn("gnss-secondary", parts)
        self.assertEqual((run["comparison"]["reference_label"], run["comparison"]["secondary_label"]),
                         ("Primary GNSS", "Secondary GNSS"))
        self.assertIn("rig reconstructed from 8 embedded px4 parameters", run["summary"]["headline"])

    def test_ulog_layout_skips_padding_and_nested_types(self):
        forms = {"inner": "float a;float b;", "outer": "uint64_t timestamp;inner[2] pair;uint8_t[3] _padding0;"
                 "double latitude_deg;;"}
        layout = ulog_layout(forms["outer"], ulog_sizes(forms))
        self.assertEqual(layout["latitude_deg"], ("<d", 8 + 16 + 3))
        self.assertNotIn("_padding0", layout)
        self.assertNotIn("latitude_deg", ulog_layout(forms["outer"]))

    def test_ulog_defaults_flags_and_appended_data(self):
        defaults = ulog_param("SYS_AUTOSTART", 0, default=True) + ulog_param("EKF2_GPS_CTRL", 1, default=True)
        report = inspect_log(px4_ulog(extra=defaults), "flight.ulg")
        self.assertEqual(report["extracted_params"]["SYS_AUTOSTART"], 4001)
        self.assertEqual(report["extracted_params"]["EKF2_GPS_CTRL"], 7)
        only_default = inspect_log(px4_ulog(params={}, extra=ulog_param("SENS_BOARD_ROT", 2, default=True)), "d.ulg")
        self.assertEqual(only_default["extracted_params"], {"SENS_BOARD_ROT": 2})
        bounded = inspect_log(px4_ulog(params={f"P{i}": i for i in range(MAX_PARAMS + 4)}), "many.ulg")
        self.assertEqual(bounded["extracted_param_count"], MAX_PARAMS)
        unknown = inspect_log(ulog_header(incompat=2) + ulog_body(), "new.ulg")
        self.assertIn("UNSUPPORTED_FLAGS", {a["kind"] for a in unknown["anomalies"]})
        self.assertEqual(unknown["extracted_params"], {})
        head = ulog_header(incompat=1, appended=1)
        body = ulog_body()
        offset = len(head) + len(body)
        appended = ulog_header(incompat=1, appended=offset) + body + b"\x05\x00D\x01\x00\xff"
        report = inspect_log(appended, "appended.ulg")
        self.assertEqual(report["summary"]["appended_bytes"], 6)
        self.assertNotIn("TRUNCATED_TAIL", {a["kind"] for a in report["anomalies"]})
        self.assertEqual(report["extracted_params"], ULOG_PARAMS)

    def test_ardupilot_bin_parameters_and_vtol_reconstruction(self):
        data = bin_log(AP_PARAMS)
        report = inspect_log(data, "flight.bin")
        self.assertEqual(report["detected_format"], "ardupilot_bin")
        self.assertEqual(report["extracted_params"], AP_PARAMS)
        self.assertEqual(report["extracted_params"]["GPS1_POS_Y"], -.07)
        self.assertEqual(inspect_log(bin_log(AP_PARAMS, clocked_parm=False), "old.bin")["extracted_params"],
                         AP_PARAMS)
        run = log_run(data, "flight.bin")
        parts = by_id(run)
        self.assertEqual((run["rig"]["chassis"], run["reconstruction"]["detected_stack"]), ("vtol", "ardupilot"))
        close(self, parts["gnss-primary"]["mount_xyz_m"], [-.05, .07, .1])
        close(self, parts["gnss-secondary"]["mount_xyz_m"], [-.05, -.07, .1])
        self.assertEqual(run["comparison"]["secondary_label"], "Secondary GNSS")
        self.assertTrue(any(f.get("comparison_valid") for f in run["frames"]))

    def test_param_value_decoding(self):
        def payload(raw, kind, name=b"X"):
            return raw + struct.pack("<HH16sB", 1, 0, name, kind)

        self.assertEqual(param_value(payload(struct.pack("<i", 4001), 6)), ("X", 4001))
        self.assertEqual(param_value(payload(struct.pack("<i", -1), 6)), ("X", -1))
        self.assertEqual(param_value(payload(struct.pack("<f", 4001.), 6)), ("X", 4001))
        self.assertEqual(param_value(payload(struct.pack("<f", 0.), 6)), ("X", 0))
        self.assertEqual(param_value(payload(struct.pack("<I", 0xFFFF), 3)), ("X", 65535))
        self.assertEqual(param_value(payload(struct.pack("<f", .1), 9)), ("X", .1))
        self.assertEqual(param_value(payload(bytes(4), 11)), ("X", None))

    def test_mavlink_tlog_and_raw_stream_parameters(self):
        expected = {name: value for name, value, _, _ in MAV_PARAMS}
        stamped = inspect_log(mavlink_stream(True), "flight.tlog")
        self.assertEqual(stamped["detected_format"], "mavlink_tlog")
        self.assertEqual(stamped["extracted_params"], expected)
        raw_bytes = mavlink_stream(False)
        raw = inspect_log(raw_bytes, "serial.mavlink")
        self.assertEqual(raw["detected_format"], "mavlink_raw")
        self.assertEqual(raw["summary"]["clock_basis"], "onboard_boot")
        self.assertEqual(raw["extracted_params"], expected)
        self.assertEqual(raw["summary"]["crc_corrupted"], 0)
        self.assertAlmostEqual(raw["summary"]["duration_s"], 1.8, places=3)
        # Line noise between later frames resynchronizes on the next marker.
        cut = 2 * len(param_frame(0, "SYS_AUTOSTART", 4001, 6))
        noisy = inspect_log(raw_bytes[:cut] + b"\x00\x11\x22" + raw_bytes[cut:], "noisy.mavlink")
        self.assertIn("RESYNC", {a["kind"] for a in noisy["anomalies"]})
        self.assertEqual(noisy["extracted_params"], expected)
        for data, name in ((raw_bytes, "serial.mavlink"), (mavlink_stream(True), "flight.tlog")):
            run = log_run(data, name)
            self.assertEqual(run["rig"]["authored_by"], "reconstruct", name)
            self.assertEqual(run["reconstruction"]["parameter_count"], len(expected))
            close(self, by_id(run)["gnss-primary"]["mount_xyz_m"], [-.05, -.02, .12])
        self.assertEqual(inspect_log(b"\xfd\x01" + bytes(20), "junk.mavlink")["detected_format"], "unknown_raw")

    def test_logs_without_parameters_keep_the_observation_rig(self):
        run = log_run(px4_ulog(params={}), "plain.ulg")
        self.assertNotIn("reconstruction", run)
        self.assertEqual(run["rig"]["authored_by"], "log")
        with patch("musubi_bench.studio_replay.reconstruct_rig", side_effect=ValueError("bad mount")):
            run = log_run(px4_ulog(), "flight.ulg")
        self.assertNotIn("reconstruction", run)
        self.assertEqual(run["rig"]["authored_by"], "log")
        self.assertIn("Embedded parameters could not rebuild a rig (bad mount).", run["summary"]["headline"])


class SurfaceTests(unittest.TestCase):
    def setUp(self):
        self.engine = Studio()
        self.addCleanup(self.engine.close)
        self.text = export_rig_config(authored_rig(), "px4")["content"] + "1\t1\tSYS_AUTOSTART\t4001\t6\n"

    def test_store_and_http_reconstruct(self):
        store = self.engine.store
        first = store.reconstruct(self.text, filename="bench.params")["reconstruction"]
        run = store.get(first["run_id"])
        self.assertEqual(run["reconstruction"]["chassis"], "quadrotor")
        self.assertEqual(run["title"], "Reconstructed Rig · bench.params")
        self.assertTrue(run["param_audit"]["passed"])
        self.assertEqual(json.loads((store.root / "rig.json").read_text())["rig_id"], first["rig_id"])
        status, body = request(self.engine, "POST", "/api/v1/rig-reconstruct",
                               {"param_text": self.text, "filename": "bench.params"})
        self.assertEqual(status, 200, body)
        second = body["reconstruction"]
        self.assertEqual(second["revision_num"], first["revision_num"] + 1)
        self.assertNotEqual(second["rig_id"], first["rig_id"])
        self.assertEqual(body["active_run"]["run_id"], second["run_id"])
        self.assertEqual(body["active_run"]["rig"]["parent_rig_id"], first["rig_id"])
        for bad in ({"param_text": self.text, "extra": 1}, {"filename": "x.params"}, {"param_text": "  "}):
            status, _ = request(self.engine, "POST", "/api/v1/rig-reconstruct", bad)
            self.assertEqual(status, 400, bad)

    def test_log_drop_reconstructs_when_no_rig_is_authored(self):
        status, body = request(self.engine, "POST", "/api/v1/log-drop", px4_ulog(),
                               {"Content-Type": "application/octet-stream", "X-Filename": "flight.ulg"})
        self.assertEqual(status, 200, body)
        run = self.engine.store.get(body["active_run_id"])
        self.assertEqual(run["reconstruction"]["detected_stack"], "px4")
        self.assertEqual(run["rig"]["authored_by"], "reconstruct")

    def test_cli_reconstruct(self):
        with tempfile.TemporaryDirectory() as tmp:
            params = Path(tmp) / "bench.params"
            params.write_text(self.text)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["--reconstruct", str(params), "--json"]), 0)
            result = json.loads(out.getvalue())
            self.assertEqual((result["schema"], result["chassis"]), (SCHEMA, "quadrotor"))
            log = Path(tmp) / "flight.ulg"
            log.write_bytes(px4_ulog())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["--reconstruct", str(log)]), 0)
            self.assertIn("Reconstructed quadrotor rig (px4) from flight.ulg", out.getvalue())
            studio = Path(tmp) / "studio"
            report = Path(tmp) / "out.json"
            self.assertEqual(cli.main(["--reconstruct", str(params), "--studio-dir", str(studio), "--json",
                                       "--out", str(report)]), 0)
            saved = json.loads(report.read_text())
            self.assertTrue(saved["run_id"] and saved["revision_num"] == 1)
            self.assertEqual(json.loads((studio / "rig.json").read_text())["rig_id"], saved["rig_id"])
            forgotten = Path(tmp) / "forgotten.params"
            forgotten.write_text(px4_dump(dict(SYS_AUTOSTART=4001, GPS_1_CONFIG=201, EKF2_GPS_POS_X=0.,
                                               EKF2_GPS_POS_Y=0., EKF2_GPS_POS_Z=0.)))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--reconstruct", str(forgotten), "--drc"]), 1)
            for argv in (["--reconstruct", str(params), "--rig", str(params)],
                         ["--reconstruct", str(Path(tmp) / "notes.txt")],
                         ["--reconstruct", str(params), "--format", "html"]):
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                    cli.main(argv)

    def test_ui_wiring(self):
        api = (UI / "api.js").read_text()
        self.assertIn("rigReconstruct: async (", api)
        self.assertIn("req('rig-reconstruct'", api)
        html = (UI / "index.html").read_text()
        self.assertIn('id="reconstructInput"', html)
        self.assertIn('data-act="reconstructPick"', (UI / "ui.js").read_text())
        main = (UI / "main.js").read_text()
        self.assertIn("lastParamFile", main)
        self.assertIn("rig from ${file.name} — Agent ERC/DRC updated", main)
        for name in ("api.js", "client_reconstruct.js", "index.html", "main.js", "ui.js", "styles.css"):
            text = (UI / name).read_text()
            self.assertNotIn("UxV".upper(), text, name)
            self.assertIsNone(PRIVATE.search(text), name)


if __name__ == "__main__":
    unittest.main()
