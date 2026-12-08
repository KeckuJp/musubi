"""Real-world field pathology corpus: messy flight logs and parameter files.

Every capture is built in memory from the wire formats (PX4 ULog, ArduPilot DataFlash, MAVLink .tlog),
then pushed end to end through StudioStore.import_log() or StudioStore.reconstruct(). Each case checks
that the stored Studio state still serializes as strict JSON (allow_nan=False) and that the pathology is
reported on the responsible 3D part.
"""

import json
import math
import random
import struct
import tempfile
import unittest

from musubi_bench._mavlink_table import MESSAGES
from musubi_bench.drc import run_drc
from musubi_bench.log_samples import ULOG_MAGIC, crc16
from musubi_bench.log_xray import inspect_log
from musubi_bench.rig_reconstruct import reconstruct_rig
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.studio_replay import log_run
from musubi_bench.studio_store import StudioStore

START_US = 10_000_000
HOST_US = 1_700_000_000_000_000
NAN = float("nan")
INF = float("inf")
LAT, LON = 35.6, 139.7


def reject_constant(name):
    raise ValueError(f"non-finite JSON constant {name}")


def strict_json(test, obj):
    """The object serializes with allow_nan=False and parses back without any NaN/Infinity constant."""
    text = json.dumps(obj, allow_nan=False)
    test.assertEqual(json.loads(text, parse_constant=reject_constant), json.loads(text))
    return text


# ---------------------------------------------------------------- PX4 ULog

def ulog_record(tag, payload):
    return struct.pack("<Hc", len(payload), tag) + payload


class ULog:
    """Definitions, subscriptions, parameters, data and logged text in file order."""

    TOPICS = dict(
        sensor_gps=("double latitude_deg;double longitude_deg;double altitude_msl_m;uint8_t fix_type;float hdop;",
                    "dddBf"),
        sensor_mag=("float x;float y;float z;", "fff"),
        battery_status=("float voltage_v;float current_a;uint8_t warning;", "ffB"),
        vehicle_imu_status=("uint32_t[3] accel_clipping;float accel_vibration_metric;", "IIIf"),
    )

    def __init__(self, params=None, start_us=START_US):
        self.out = [ULOG_MAGIC + b"\x01" + struct.pack("<Q", start_us)]
        self.ids = {}
        for name, (fields, _) in self.TOPICS.items():
            self.out.append(ulog_record(b"F", f"{name}:uint64_t timestamp;{fields}".encode()))
        for key, value in (params or {}).items():
            kind = b"int32_t " if isinstance(value, int) else b"float "
            raw = struct.pack("<i" if isinstance(value, int) else "<f", value)
            name = kind + key.encode()
            self.out.append(ulog_record(b"P", bytes([len(name)]) + name + raw))

    def data(self, topic, us, *values, instance=0):
        if (topic, instance) not in self.ids:
            ident = self.ids[topic, instance] = len(self.ids)
            self.out.append(ulog_record(b"A", struct.pack("<BH", instance, ident) + topic.encode()))
        packed = struct.pack("<HQ" + self.TOPICS[topic][1], self.ids[topic, instance], us, *values)
        self.out.append(ulog_record(b"D", packed))

    def text(self, us, message, level=b"2"):
        self.out.append(ulog_record(b"L", level + struct.pack("<Q", us) + message.encode()))

    def gps(self, us, i, fix=3, hdop=.8, lat=None):
        self.data("sensor_gps", us, LAT + i * 1e-5 if lat is None else lat, LON + i * 1e-5, 40. + i * .1, fix, hdop)

    def bytes(self):
        return b"".join(self.out)


PX4_PARAMS = dict(SYS_AUTOSTART=4001, SENS_BOARD_ROT=0, GPS_1_CONFIG=201, EKF2_GPS_POS_X=-.05,
                  EKF2_GPS_POS_Y=.02, EKF2_GPS_POS_Z=-.12, EKF2_GPS_CTRL=7)


def px4_flight(ticks=30, step_us=200_000, hook=None, params=PX4_PARAMS, gps=None):
    """A 5 Hz PX4 flight with GNSS fixes; `hook(log, tick, us)` adds pathology records and `gps` replaces fixes."""
    log = ULog(params)
    for i in range(ticks):
        us = START_US + i * step_us
        (gps or (lambda log, i, us: log.gps(us, i)))(log, i, us)
        if hook:
            hook(log, i, us)
    return log.bytes()


# ---------------------------------------------------------------- ArduPilot DataFlash

BIN_DEFS = [("PARM", "QNf", "Q16sf", "TimeUS,Name,Value"),
            ("GPS", "QBBLLfC", "QBBiifH", "TimeUS,I,Status,Lat,Lng,Alt,HDop"),
            ("MAG", "QBhhh", "QBhhh", "TimeUS,I,MagX,MagY,MagZ"),
            ("BAT", "QBfff", "QBfff", "TimeUS,Inst,Volt,VoltR,Curr"),
            ("VIBE", "QfffIII", "QfffIII", "TimeUS,VibeX,VibeY,VibeZ,Clip0,Clip1,Clip2"),
            ("MSG", "QZ", "Q64s", "TimeUS,Message"),
            ("ERR", "QBB", "QBB", "TimeUS,Subsys,ECode"),
            ("CTUN", "Qfff", "Qfff", "TimeUS,Alt,DAlt,ThO")]
BIN_IDS = {name: i for i, (name, *_) in enumerate(BIN_DEFS, 1)}
AP_PARAMS = dict(FRAME_CLASS=1, AHRS_ORIENTATION=0, GPS1_TYPE=1, GPS_POS1_X=-.05, GPS_POS1_Y=.02, GPS_POS1_Z=-.12)


def bin_row(name, *values):
    return b"\xa3\x95" + bytes([BIN_IDS[name]]) + struct.pack("<" + BIN_DEFS[BIN_IDS[name] - 1][2], *values)


def bin_gps(i, us, status=3, hdop=.8):
    return bin_row("GPS", us, 0, status, int((LAT + i * 1e-5) * 1e7), int((LON + i * 1e-5) * 1e7), 40. + i * .1,
                   round(hdop * 100))


def ap_flight(ticks=30, hook=None, params=AP_PARAMS, gps=bin_gps):
    """A 5 Hz ArduPilot flight; `hook(tick, us)` returns extra rows and `gps(tick, us)` the receiver row."""
    out = []
    for i, (name, form, wire, labels) in enumerate(BIN_DEFS, 1):
        out.append(b"\xa3\x95\x80" + struct.pack("<BB4s16s64s", i, 3 + struct.calcsize("<" + wire), name.encode(),
                                                 form.encode(), labels.encode()))
    out += [bin_row("PARM", 1000, key.encode(), value) for key, value in params.items()]
    for i in range(ticks):
        us = 2_000_000 + i * 200_000
        out.append(gps(i, us))
        if hook:
            out.extend(hook(i, us))
    return b"".join(out)


# ---------------------------------------------------------------- MAVLink .tlog

def mav(msgid, seq, payload, system=1, component=1):
    _, _, extra, size = MESSAGES[msgid]
    frame = bytes([size, seq % 256, system, component, msgid]) + payload.ljust(size, b"\0")
    return b"\xfe" + frame + struct.pack("<H", crc16(frame, extra))


def tlog(rows, base_us=HOST_US):
    """rows: (seconds, system, msgid, payload) -> host-stamped MAVLink 1 records."""
    seqs, out = {}, []
    for t, system, msgid, payload in rows:
        seq = seqs[system] = seqs.get(system, -1) + 1
        out.append(struct.pack(">Q", base_us + round(t * 1e6)) + mav(msgid, seq, payload, system))
    return b"".join(out)


def global_pos(i, lat=LAT, lon=LON, alt_mm=40_000):
    return struct.pack("<Iiiiihhh H", 1000 + i * 200, int((lat + i * 1e-5) * 1e7), int((lon + i * 1e-5) * 1e7),
                       alt_mm + i * 100, 2000, 0, 0, 0, 0)


def gps_raw(i, fix=3, hdop=.8):
    return struct.pack("<QiiiHHHHBB", i * 200_000, int((LAT + i * 1e-5) * 1e7), int((LON + i * 1e-5) * 1e7),
                       40_300, round(hdop * 100), 120, 0, 0, fix, 12)


def sys_status(current_a, mv=15_800):
    return struct.pack("<IIIHHhHHHHHHb", 0, 0, 0, 0, mv, round(current_a * 100), 0, 0, 0, 0, 0, 0, 80)


def raw_imu(mag):
    return struct.pack("<Q9h", 0, 0, 0, -1000, 0, 0, 0, *mag)


def vibration(vib, clips):
    return struct.pack("<Q3f3I", 0, *vib, *clips)


def statustext(severity, text):
    return struct.pack("<B50s", severity, text.encode())


def param_value(name, value, index, kind):
    raw = struct.pack("<i", value) if kind == 6 else struct.pack("<f", value)
    return raw + struct.pack("<HH16sB", 7, index, name.encode(), kind)


MAV_PARAMS = [("SYS_AUTOSTART", 4001, 6), ("GPS_1_CONFIG", 201, 6), ("EKF2_GPS_POS_X", -.05, 9),
              ("EKF2_GPS_POS_Y", .02, 9), ("EKF2_GPS_POS_Z", -.12, 9)]


def mav_flight(ticks=30, hook=None, params=True, system=1, position=global_pos):
    """A 5 Hz host-stamped flight; `hook(tick, t)` returns extra rows and `position(tick)` the fused fix."""
    rows = [(0., system, 22, param_value(n, v, i, k)) for i, (n, v, k) in enumerate(MAV_PARAMS)] if params else []
    for i in range(ticks):
        t = .1 + i * .2
        rows.append((t, system, 33, position(i)))
        if hook:
            rows.extend(hook(i, t))
    return rows


# ---------------------------------------------------------------- Studio fixtures

class StoreCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StudioStore(tmp.name)

    def drop(self, data, filename, **kw):
        """Import through the Studio store, then reload the stored run and the full state as strict JSON."""
        result = self.store.import_log(data, filename, **kw)
        strict_json(self, result)
        state = self.store.state()
        strict_json(self, state)
        run = self.store.get(result["run_id"])
        strict_json(self, run)
        self.assertEqual(state["active_run_id"], result["run_id"])
        return run

    def events(self, run, kind):
        return [e for e in run["events"] if e["kind"] == kind]

    def part_ids(self, run):
        return {p["part_id"]: p for p in run["rig"]["parts"]}

    def assert_monotonic(self, run):
        times = [f["t_s"] for f in run["frames"]]
        self.assertEqual(times, sorted(times))
        self.assertGreaterEqual(times[0], 0)
        self.assertGreaterEqual(run["duration_s"], 0)


# ---------------------------------------------------------------- 1. Truncation and power-cut recovery

class TruncationCorpus(StoreCase):
    def test_ulog_cut_mid_payload_recovers_every_prior_record(self):
        data = px4_flight()
        intact = inspect_log(data, "intact.ulg")
        cut = data[:-7]
        report = inspect_log(cut, "crash.ulg")
        self.assertEqual(len(report["positions"]), len(intact["positions"]) - 1)
        tail = report["anomalies"][-1]
        self.assertEqual(tail["kind"], "TRUNCATED_TAIL")
        note = next(d for d in report["summary"]["diagnostics"] if d["code"] == "LOG_TRUNCATED")
        self.assertEqual((note["severity"], note["trailing_bytes"]), ("warn", len(cut) - tail["offset_bytes"]))
        self.assertEqual(note["recovered_records"], report["summary"]["records_total"])
        run = self.drop(cut, "crash.ulg")
        truncated = self.events(run, "LOG_TRUNCATED")
        self.assertEqual(len(truncated), 1)
        self.assertEqual((truncated[0]["severity"], truncated[0]["part_id"]), ("warn", "fc-core"))
        self.assertIn("Log truncated", run["summary"]["headline"])
        self.assertEqual(run["field_diagnostics"]["notes"][0]["code"], "LOG_TRUNCATED")

    def test_ulog_cut_inside_message_header(self):
        data = px4_flight()
        report = inspect_log(data + b"\x10", "header-cut.ulg")
        self.assertEqual(report["anomalies"][-1]["kind"], "TRUNCATED_TAIL")
        self.assertEqual(report["summary"]["diagnostics"][0]["trailing_bytes"], 1)
        self.assertEqual(inspect_log(ULOG_MAGIC + b"\x01\x00", "stub.ulg")["anomalies"][0]["kind"], "TRUNCATED_TAIL")
        run = self.drop(data + b"\x10", "header-cut.ulg")
        self.assertGreater(len(run["frames"]), 10)

    def test_dataflash_cut_mid_record(self):
        data = ap_flight()
        report = inspect_log(data[:-5], "cut.bin")
        self.assertEqual(report["detected_format"], "ardupilot_bin")
        self.assertEqual(report["anomalies"][-1]["kind"], "TRUNCATED_TAIL")
        self.assertEqual(len(report["positions"]), len(inspect_log(data)["positions"]) - 1)
        run = self.drop(data[:-5], "cut.bin")
        self.assertEqual(self.events(run, "LOG_TRUNCATED")[0]["part_id"], "fc-core")
        self.assertEqual(run["reconstruction"]["detected_stack"], "ardupilot")

    def test_dataflash_erased_flash_tail_after_power_cut(self):
        data = ap_flight() + b"\xff" * 300
        report = inspect_log(data, "erased.bin")
        kinds = [a["kind"] for a in report["anomalies"]]
        self.assertEqual(kinds, ["TRUNCATED_TAIL"])
        self.assertIn("Blank storage", report["anomalies"][0]["detail"])
        self.assertEqual(report["summary"]["diagnostics"][0]["trailing_bytes"], 300)
        zero = inspect_log(ap_flight() + bytes(64), "zeroed.bin")
        self.assertEqual([a["kind"] for a in zero["anomalies"]], ["TRUNCATED_TAIL"])
        self.drop(data, "erased.bin")

    def test_tlog_cut_mid_frame_and_mid_timestamp(self):
        data = tlog(mav_flight())
        for cut in (data[:-9], data[:-(len(mav(33, 0, b"")) + 3)], data + b"\x00\x01\x02"):
            report = inspect_log(cut, "cut.tlog")
            self.assertEqual(report["detected_format"], "mavlink_tlog")
            self.assertEqual(report["anomalies"][-1]["kind"], "TRUNCATED_TAIL")
            self.assertTrue(any(d["code"] == "LOG_TRUNCATED" for d in report["summary"]["diagnostics"]))
            strict_json(self, report)
        run = self.drop(data[:-9], "cut.tlog")
        self.assertEqual(self.events(run, "LOG_TRUNCATED")[0]["part_id"], "fc-core")

    def test_every_truncation_offset_is_survivable(self):
        """A crash can cut a capture at any byte: no offset may raise or emit non-finite JSON."""
        captures = dict(ulg=px4_flight(ticks=6), bin=ap_flight(ticks=6), tlog=tlog(mav_flight(ticks=6)))
        for ext, data in captures.items():
            for end in range(0, len(data), 3):
                with self.subTest(ext=ext, end=end):
                    report = inspect_log(data[:end], f"cut.{ext}")
                    strict_json(self, report)
                    self.assertGreaterEqual(report["summary"]["duration_s"], 0)
            run = log_run(data[: len(data) * 2 // 3], f"cut.{ext}")
            strict_json(self, run)


# ---------------------------------------------------------------- 2. NaN / Inf sanitization

class NonFiniteCorpus(StoreCase):
    def test_ulog_nan_and_inf_never_leak(self):
        def hook(log, i, us):
            if i in (5, 6):
                log.data("sensor_gps", us + 1, NAN, LON, 40., 3, NAN)
            if i == 9:
                log.data("sensor_gps", us + 1, LAT, INF, -INF, 3, INF)
            log.data("sensor_mag", us, NAN if i == 11 else .2, 0., .4)
            log.data("battery_status", us, 15.8, INF if i == 12 else 4., 0)
        data = px4_flight(hook=hook)
        report = inspect_log(data, "nan.ulg")
        strict_json(self, report)
        self.assertEqual(len(report["positions"]), 30)
        self.assertGreaterEqual(report["summary"]["nonfinite_values_dropped"], 5)
        run = self.drop(data, "nan.ulg")
        nonfinite = self.events(run, "NONFINITE_SAMPLES")
        self.assertEqual(len(nonfinite), 1)
        self.assertEqual(nonfinite[0]["part_id"], "fc-core")
        self.assertIn("NaN or infinite", nonfinite[0]["detail"])
        for f in run["frames"]:
            self.assertTrue(all(math.isfinite(v) for v in f["real_xyz_m"]))

    def test_dataflash_nan_and_inf_never_leak(self):
        def hook(i, us):
            rows = [bin_row("BAT", us, 0, NAN if i == 4 else 16., 16., INF if i == 5 else 5.),
                    bin_row("VIBE", us, NAN, 3., INF, 0, 0, 0),
                    bin_row("CTUN", us, NAN, 10., .4)]
            if i == 7:
                rows.append(bin_row("GPS", us + 1, 0, 3, int(LAT * 1e7), int(LON * 1e7), NAN, 80))
            return rows
        data = ap_flight(hook=hook)
        report = inspect_log(data, "nan.bin")
        strict_json(self, report)
        self.assertGreater(report["summary"]["nonfinite_values_dropped"], 0)
        run = self.drop(data, "nan.bin")
        self.assertEqual(len(self.events(run, "NONFINITE_SAMPLES")), 1)

    def test_tlog_nan_and_inf_never_leak(self):
        nan_local = struct.pack("<I6f", 0, NAN, 1., -2., 0, 0, 0)

        def hook(i, t):
            return [(t + .01, 1, 241, vibration((NAN, INF, 3.), (0, 0, 0))), (t + .02, 1, 32, nan_local)]
        data = tlog(mav_flight(hook=hook))
        report = inspect_log(data, "nan.tlog")
        strict_json(self, report)
        self.assertGreater(report["summary"]["nonfinite_values_dropped"], 0)
        self.drop(data, "nan.tlog")

    def test_nan_bit_flips_anywhere_stay_strict_json(self):
        """Overwrite random 4- and 8-byte windows with NaN/Inf patterns in every format."""
        patterns = [struct.pack("<f", NAN), struct.pack("<f", INF), struct.pack("<d", NAN), struct.pack("<d", -INF)]
        captures = dict(ulg=px4_flight(ticks=10), bin=ap_flight(ticks=10), tlog=tlog(mav_flight(ticks=10)))
        rng = random.Random(20261207)
        for ext, data in captures.items():
            for _ in range(60):
                blob = bytearray(data)
                pattern = rng.choice(patterns)
                at = rng.randrange(0, len(blob) - len(pattern))
                blob[at:at + len(pattern)] = pattern
                with self.subTest(ext=ext, at=at):
                    strict_json(self, inspect_log(bytes(blob), f"flip.{ext}"))
                    strict_json(self, log_run(bytes(blob), f"flip.{ext}"))


# ---------------------------------------------------------------- 3. Clock resets and preambles

class ClockCorpus(StoreCase):
    def test_ulog_boot_clock_reset_stays_monotonic(self):
        log = ULog(PX4_PARAMS)
        for i in range(15):
            log.gps(START_US + i * 200_000, i)
        # The logger keeps writing after a controller reboot: the clock restarts near zero.
        for i in range(15, 30):
            log.gps(300_000 + (i - 15) * 200_000, i)
        data = log.bytes()
        report = inspect_log(data, "reboot.ulg")
        times = [p[0] for p in report["positions"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(report["summary"]["clock_resets"], 1)
        # The first post-reboot stamp marks the reset point and continues the timeline from 2.8 s.
        self.assertAlmostEqual(report["summary"]["duration_s"], 5.6, places=3)
        self.assertIn("CLOCK_JUMP", [a["kind"] for a in report["anomalies"]])
        run = self.drop(data, "reboot.ulg")
        self.assert_monotonic(run)
        reset = self.events(run, "CLOCK_RESET")
        self.assertEqual(len(reset), 1)
        self.assertEqual(reset[0]["part_id"], "fc-core")
        self.assertIn("-", reset[0]["detail"])

    def test_ulog_single_glitched_stamp_is_not_a_reset(self):
        def hook(log, i, us):
            if i == 10:
                log.data("sensor_mag", 2**63 + 5, .2, 0., .4)
        report = inspect_log(px4_flight(hook=hook), "glitch.ulg")
        self.assertEqual(report["summary"]["clock_resets"], 0)
        self.assertAlmostEqual(report["summary"]["duration_s"], 5.8, places=3)

    def test_tlog_host_clock_steps_backwards(self):
        rows = mav_flight(ticks=15)
        rows += [(t - 60., s, m, p) for t, s, m, p in mav_flight(ticks=30, params=False)[15:]]
        data = tlog(rows)
        report = inspect_log(data, "ntp.tlog")
        times = [p[0] for p in report["positions"]]
        self.assertEqual(times, sorted(times))
        self.assertEqual(report["summary"]["clock_resets"], 1)
        self.assertLess(report["summary"]["duration_s"], 10)
        self.assertNotIn("SILENCE_WINDOW", [a["kind"] for a in report["anomalies"]])
        run = self.drop(data, "ntp.tlog")
        self.assert_monotonic(run)
        self.assertEqual(len(self.events(run, "CLOCK_RESET")), 1)

    def test_observation_rows_keep_multi_day_gaps(self):
        """Clock rebasing is for flight logs only: sparse JSONL observations keep their literal spacing."""
        rows = [dict(platform_id="buoy-7", lat_deg=35., lon_deg=139. + d * .01, alt_m=0., received_at_ms=1_700_000_000_000 +
                     d * 86_400_000) for d in (0, 2, 4)]
        data = "\n".join(json.dumps(row) for row in rows).encode()
        report = inspect_log(data, "buoy.jsonl")
        self.assertEqual(report["summary"]["duration_s"], 345600.)
        self.assertEqual([p[0] for p in report["positions"]], [0., 172800., 345600.])
        self.assertEqual(report["summary"]["clock_resets"], 0)
        run = self.drop(data, "buoy.jsonl")
        self.assertEqual(run["duration_s"], 345600.)

    def test_tlog_zero_timestamp_preamble(self):
        rows = mav_flight()
        data = b"".join(struct.pack(">Q", 0) + mav(22, i, param_value(n, v, i, k))
                        for i, (n, v, k) in enumerate(MAV_PARAMS)) + tlog(rows[len(MAV_PARAMS):])
        report = inspect_log(data, "preamble.tlog")
        self.assertLess(report["summary"]["duration_s"], 10)
        self.assertEqual(report["positions"][0][0], 0)
        self.assertNotIn("ABSENCE_WINDOW", [a["kind"] for a in report["anomalies"]])
        run = self.drop(data, "preamble.tlog")
        self.assert_monotonic(run)
        self.assertLess(run["duration_s"], 10)


# ---------------------------------------------------------------- 4. Compass x high-current interference

class CompassCorpus(StoreCase):
    def assert_interference(self, run, receiver):
        found = self.events(run, "COMPASS_INTERFERENCE")
        self.assertEqual(len(found), 1, run["events"])
        self.assertEqual((found[0]["severity"], found[0]["part_id"]), ("error", receiver))
        self.assertIn("drew", found[0]["detail"])
        self.assertIn("keep-out", found[0]["fix_hint"])
        self.assertEqual(self.part_ids(run)[receiver]["status"], "error")
        return found[0]

    def test_ulog_toilet_bowl_under_throttle(self):
        def hook(log, i, us):
            loaded = 12 <= i < 20
            log.data("battery_status", us, 15.6, 42. if loaded else 3.5, 0)
            mag = (.31, .07, .55) if loaded else (.2, 0., .4)
            log.data("sensor_mag", us + 100, *mag)
        run = self.drop(px4_flight(hook=hook), "bowl.ulg")
        found = self.assert_interference(run, "gnss-primary")
        self.assertIn("42.0 A", found["detail"])
        self.assertAlmostEqual(found["t_s"], 2.4, places=1)

    def test_dataflash_mag_shift_with_current(self):
        def hook(i, us):
            loaded = 10 <= i < 16
            return [bin_row("BAT", us, 0, 16., 16., 38. if loaded else 2.),
                    bin_row("MAG", us, 0, *((310, 80, 520) if loaded else (200, 0, 400)))]
        run = self.drop(ap_flight(hook=hook), "bowl.bin")
        self.assert_interference(run, "gnss-primary")

    def test_tlog_raw_imu_mag_with_sys_status_current(self):
        def hook(i, t):
            loaded = 10 <= i < 16
            return [(t + .01, 1, 1, sys_status(35. if loaded else 2.5)),
                    (t + .02, 1, 27, raw_imu((330, 60, 540) if loaded else (200, 0, 400)))]
        run = self.drop(tlog(mav_flight(hook=hook)), "bowl.tlog")
        self.assert_interference(run, "gnss-primary")

    def test_shift_without_current_is_a_warning_and_steady_field_is_clean(self):
        def shifted(log, i, us):
            log.data("sensor_mag", us, *((.3, .1, .55) if 12 <= i < 16 else (.2, 0., .4)))
        report = inspect_log(px4_flight(hook=shifted), "idle.ulg")
        found = [e for e in report["field_events"] if e["kind"] == "COMPASS_INTERFERENCE"]
        self.assertEqual([e["severity"] for e in found], ["warn"])

        def steady(log, i, us):
            log.data("sensor_mag", us, .2, .01 * (i % 3), .4)
            log.data("battery_status", us, 15.6, 30. if i > 12 else 3., 0)
        self.assertFalse(inspect_log(px4_flight(hook=steady), "steady.ulg")["field_events"])


# ---------------------------------------------------------------- 5. IMU vibration clipping

class VibrationCorpus(StoreCase):
    def assert_clipping(self, run, total):
        found = self.events(run, "VIBRATION_CLIPPING")
        self.assertEqual(len(found), 1, run["events"])
        self.assertEqual(found[0]["part_id"], "fc-core")
        self.assertIn(f"clipped {total} time(s)", found[0]["detail"])
        self.assertIn("m/s²", found[0]["detail"])
        return found[0]

    def test_ulog_vehicle_imu_status_clipping(self):
        def hook(log, i, us):
            clips = (0, 0, 0) if i < 10 else (i - 9, 0, 2 * (i - 9))
            log.data("vehicle_imu_status", us, *clips, 45.5 if i >= 10 else 8.)
        run = self.drop(px4_flight(hook=hook), "vibe.ulg")
        found = self.assert_clipping(run, 60)
        self.assertIn("X 20, Y 0, Z 40", found["detail"])
        self.assertIn("45.5 m/s²", found["detail"])
        self.assertEqual(found["severity"], "error")

    def test_dataflash_vibe_clip_counters(self):
        def hook(i, us):
            return [bin_row("VIBE", us, 12. + i, 14., 33. if i > 20 else 20., 0, 0, max(0, i - 25))]
        run = self.drop(ap_flight(hook=hook), "vibe.bin")
        found = self.assert_clipping(run, 4)
        self.assertEqual(found["severity"], "warn")
        self.assertTrue(self.events(run, "HIGH_VIBRATION"))

    def test_tlog_vibration_message_241(self):
        def hook(i, t):
            return [(t + .01, 1, 241, vibration((18., 22., 61. if i > 15 else 9.), (0, 0, 3 * max(0, i - 15))))]
        run = self.drop(tlog(mav_flight(hook=hook)), "vibe.tlog")
        found = self.assert_clipping(run, 42)
        self.assertIn("61.0 m/s²", found["detail"])
        self.assertEqual(found["severity"], "error")

    def test_vibration_without_clipping_keeps_existing_high_vibration_contract(self):
        def hook(i, t):
            return [(t + .01, 1, 241, vibration((32., 0., 0.), (0, 0, 0)))]
        report = inspect_log(tlog(mav_flight(hook=hook)), "loud.tlog")
        self.assertFalse([e for e in report["field_events"] if e["kind"] == "VIBRATION_CLIPPING"])
        self.assertTrue(any(e["kind"] == "HIGH_VIBRATION" for e in report["subsystem_events"]))


# ---------------------------------------------------------------- 6. Critical failsafe text

class FailsafeTextCorpus(StoreCase):
    def test_ulog_logged_messages_are_deduplicated(self):
        def hook(log, i, us):
            if i % 2:
                log.text(us, "Failsafe enabled: no RC", b"2")
            if i == 20:
                log.text(us, "Battery critical, landing", b"1")
                log.text(us, "Takeoff detected", b"6")
        data = px4_flight(hook=hook)
        report = inspect_log(data, "failsafe.ulg")
        messages = [a for a in report["anomalies"] if a["kind"] == "LOG_MESSAGE"]
        self.assertEqual(len(messages), 2)
        self.assertIn("repeated 14 more times", messages[0]["detail"])
        run = self.drop(data, "failsafe.ulg")
        logged = self.events(run, "LOG_MESSAGE")
        self.assertEqual({e["part_id"] for e in logged}, {"fc-core"})
        self.assertEqual({e["severity"] for e in logged}, {"error"})

    def test_dataflash_msg_and_err_records(self):
        def hook(i, us):
            rows = []
            if i == 8:
                rows.append(bin_row("MSG", us, b"Radio Failsafe - Disarming"))
                rows.append(bin_row("ERR", us, 5, 1))
            if i == 9:
                rows.append(bin_row("ERR", us, 5, 0))
                rows.append(bin_row("MSG", us, b"Frame: QUAD/X"))
            if i in (12, 13, 14):
                rows.append(bin_row("MSG", us, b"EKF variance"))
            return rows
        run = self.drop(ap_flight(hook=hook), "failsafe.bin")
        texts = self.events(run, "FC_STATUSTEXT")
        details = [e["detail"] for e in texts]
        self.assertIn("Radio Failsafe - Disarming", details)
        self.assertIn("ERR FAILSAFE_RADIO: error code 1.", details)
        self.assertIn("EKF variance (repeated 2 more times)", details)
        self.assertNotIn("Frame: QUAD/X", details)
        self.assertEqual({e["part_id"] for e in texts}, {"fc-core"})

    def test_tlog_statustext_flood_is_capped(self):
        def hook(i, t):
            rows = [(t + .01, 1, 253, statustext(2, "PreArm: Compass not calibrated")),
                    (t + .02, 1, 253, statustext(6, "Mission: 3 WP"))]
            if i == 25:
                rows.append((t + .03, 1, 253, statustext(0, "Crash: Disarming")))
            return rows
        run = self.drop(tlog(mav_flight(hook=hook)), "flood.tlog")
        texts = self.events(run, "FC_STATUSTEXT")
        self.assertEqual(len(texts), 2)
        self.assertIn("repeated 29 more times", texts[0]["detail"])
        self.assertEqual(texts[1]["detail"], "Crash: Disarming")
        many = tlog(mav_flight(hook=lambda i, t: [(t + .01, 1, 253, statustext(4, f"Warning {i} {j}"))
                                                  for j in range(4)]))
        report = inspect_log(many, "many.tlog")
        statuses = [e for e in report["subsystem_events"] if e["kind"] == "FC_STATUSTEXT"]
        self.assertLessEqual(len(statuses), 64)
        self.assertTrue(any(d["code"] == "TEXT_MESSAGES_CAPPED" for d in report["summary"]["diagnostics"]))

    def test_warning_flood_never_drops_a_later_critical_message(self):
        rows = mav_flight(hook=lambda i, t: [(t + .01, 1, 253, statustext(4, f"Warning {i} {j}")) for j in range(3)])
        rows.append((6.5, 1, 253, statustext(0, "Crash: Disarming")))
        run = self.drop(tlog(rows), "flood-then-crash.tlog")
        crash = [e for e in self.events(run, "FC_STATUSTEXT") if e["detail"] == "Crash: Disarming"]
        self.assertEqual([(e["severity"], e["part_id"]) for e in crash], [("error", "fc-core")])
        self.assertLessEqual(len(self.events(run, "FC_STATUSTEXT")), 65)

        def hook(log, i, us):
            for j in range(4):
                log.text(us, f"Preflight warning {i} {j}", b"4")
            if i == 29:
                log.text(us + 1, "Emergency: motor failure", b"0")
        report = inspect_log(px4_flight(hook=hook), "flood-then-crash.ulg")
        messages = [a for a in report["anomalies"] if a["kind"] == "LOG_MESSAGE"]
        self.assertEqual(messages[-1]["detail"], "Emergency: motor failure")
        self.assertEqual(sum(m["severity"] == "warn" for m in messages), 64)


# ---------------------------------------------------------------- 7. GNSS dropout and HDOP glitch

class GnssCorpus(StoreCase):
    def test_tlog_fix_dropout_and_hdop_glitch(self):
        def hook(i, t):
            fix = 0 if 10 <= i < 14 else 3
            hdop = 7.5 if 20 <= i < 23 else .8
            return [(t + .01, 1, 24, gps_raw(i, fix, hdop))]

        def position(i):
            # Some autopilots publish 0/0 while the receiver has no fix.
            return struct.pack("<Iiiiihhh H", 0, 0, 0, 0, 0, 0, 0, 0, 0) if 10 <= i < 14 else global_pos(i)
        data = tlog(mav_flight(hook=hook, position=position))
        report = inspect_log(data, "dropout.tlog")
        self.assertTrue(all(abs(p[1] - LAT) < .01 for p in report["positions"]))
        run = self.drop(data, "dropout.tlog")
        steps = [math.dist(a["real_xyz_m"], b["real_xyz_m"]) for a, b in zip(run["frames"], run["frames"][1:])]
        self.assertLess(max(steps), 5)
        drop = self.events(run, "GNSS_DROPOUT")
        self.assertEqual(len(drop), 1)
        self.assertIn("3 -> 0 -> 3", drop[0]["detail"])
        self.assertIn("0.80 s", drop[0]["detail"])
        self.assertEqual(drop[0]["part_id"], "gnss-primary")
        glitch = self.events(run, "GNSS_HDOP_GLITCH")
        self.assertEqual(len(glitch), 1)
        self.assertIn("0.80 to 7.50", glitch[0]["detail"])
        self.assertEqual(glitch[0]["part_id"], "gnss-primary")

    def test_ulog_dropout_without_fix_never_jumps_the_track(self):
        def gps(log, i, us):
            if 12 <= i < 15:
                log.data("sensor_gps", us, 0., 0., 0., 0, 99.)
            else:
                log.gps(us, i)
        data = px4_flight(gps=gps)
        report = inspect_log(data, "nofix.ulg")
        self.assertEqual(len(report["positions"]), 27)
        self.assertTrue(all(abs(p[1] - LAT) < .01 for p in report["positions"]))
        run = self.drop(data, "nofix.ulg")
        steps = [math.dist(a["real_xyz_m"], b["real_xyz_m"]) for a, b in zip(run["frames"], run["frames"][1:])]
        self.assertLess(max(steps), 5)
        drop = self.events(run, "GNSS_DROPOUT")
        self.assertEqual(len(drop), 1)
        self.assertIn("lost for 0.60 s", drop[0]["detail"])

    def test_dataflash_status_dropout_and_hdop(self):
        def gps(i, us):
            if 8 <= i < 11:
                return bin_row("GPS", us, 0, 1, 0, 0, 0., 9999)
            return bin_gps(i, us, hdop=8.2 if 15 <= i < 18 else .8)
        data = ap_flight(gps=gps)
        report = inspect_log(data, "dropout.bin")
        kinds = [e["kind"] for e in report["field_events"]]
        self.assertEqual(kinds.count("GNSS_DROPOUT"), 1)
        self.assertEqual(kinds.count("GNSS_HDOP_GLITCH"), 1)
        run = self.drop(data, "dropout.bin")
        self.assertEqual({e["part_id"] for e in run["events"] if e["kind"].startswith("GNSS_")}, {"gnss-primary"})


# ---------------------------------------------------------------- 8. Multi-vehicle captures

class MultiVehicleCorpus(StoreCase):
    def test_tlog_sysid_mix_tracks_only_the_primary_vehicle(self):
        rows = mav_flight()
        # A second vehicle 3 km away shares the radio link and its own compass flaps under load.
        rows += [(t + .05, 2, 33, global_pos(i, LAT + .03, LON + .03)) for i, (t, *_) in enumerate(rows[5:])]
        rows += [(1. + i * .2, 2, 27, raw_imu((900, 0, 0) if i > 10 else (200, 0, 400))) for i in range(20)]
        rows += [(1. + i * .2, 2, 253, statustext(2, "Other vehicle failsafe")) for i in range(3)]
        data = tlog(sorted(rows, key=lambda row: row[0]))
        report = inspect_log(data, "mixed.tlog")
        self.assertTrue(all(abs(p[1] - LAT) < .01 for p in report["positions"]))
        self.assertEqual((report["summary"]["vehicle_systems"], report["summary"]["primary_system_id"]), ([1, 2], 1))
        self.assertTrue(any(d["code"] == "MULTI_VEHICLE" for d in report["summary"]["diagnostics"]))
        run = self.drop(data, "mixed.tlog")
        steps = [math.dist(a["real_xyz_m"], b["real_xyz_m"]) for a, b in zip(run["frames"], run["frames"][1:])]
        self.assertLess(max(steps), 5)
        self.assertFalse(self.events(run, "COMPASS_INTERFERENCE"))
        self.assertFalse(self.events(run, "FC_STATUSTEXT"))
        self.assertEqual(run["field_diagnostics"]["primary_system_id"], 1)


# ---------------------------------------------------------------- 9. Messy parameter files

QGC_MESSY = ("\ufeff# Onboard parameters for Vehicle 1\r\n"
             "# Vehicle-Id\tComponent-Id\tName\tValue\tType\r\n"
             "1\t1\tSYS_AUTOSTART\t4001\t6\r\n"
             "1 1  SENS_BOARD_ROT   0   6\r\n"
             "1\t1\tGPS_1_CONFIG\t201\t6   # receiver on GPS1\r\n"
             "1\t1\tEKF2_GPS_POS_X\t-5.0e-2\t9\r\n"
             "1\t1\tEKF2_GPS_POS_Y\t1.5e-2\t9\r\n"
             "1\t1\tEKF2_GPS_POS_Z\t-0.12\t9\r\n"
             "1\t1\tEKF2_GPS_POS_X\t-6.0e-2\t9\r\n"
             "1\t100\tSYS_AUTOSTART\t9\t6\r\n"
             "2\t1\tSYS_AUTOSTART\t6001\t6\r\n"
             "1\t1\tCAL_MAG0_XOFF\tnan\t9\r\n")
MP_MESSY = ('\ufeffFRAME_CLASS,1\r\n'
            'AHRS_ORIENTATION = 0 ; level\r\n'
            '"GPS1_TYPE","1"\r\n'
            'GPS_POS1_X,-4e-2  # tape-measured\r\n'
            'GPS_POS1_Y\t0.03\r\n'
            'GPS_POS1_Z,-1.1E-1\r\n'
            'GPS_POS1_Y,0.035\r\n'
            'BRD_SERIAL_NUM,"bench unit"\r\n'
            '\r\n')


class MessyParamsCorpus(StoreCase):
    def reconstruct(self, text, filename):
        state = self.store.reconstruct(text, filename=filename)
        strict_json(self, state)
        return state, {p["part_id"]: p for p in state["active_run"]["rig"]["parts"]}

    def test_qgc_bom_crlf_tabs_comments_scientific_and_duplicates(self):
        state, parts = self.reconstruct(QGC_MESSY, "field.params")
        meta = state["reconstruction"]
        self.assertEqual((meta["detected_stack"], meta["chassis"]), ("px4", "quadrotor"))
        note = next(n for n in meta["notes"] if "tolerant parsing" in n)
        for fragment in ("byte-order mark", "EKF2_GPS_POS_X", "CAL_MAG0_XOFF", "other system(s) 2"):
            self.assertIn(fragment, note)
        self.assertEqual(parts["gnss-primary"]["mount_xyz_m"], [-.06, -.015, .12])
        drc = state["active_run"]["drc_report"]
        frame = [v for v in drc["violations"] if v["rule_id"] == "frame_param_completeness"]
        self.assertFalse([v for v in frame if v["severity"] == "error"], frame)

    def test_mission_planner_comma_equals_quotes_and_override(self):
        state, parts = self.reconstruct(MP_MESSY, "field.param")
        meta = state["reconstruction"]
        self.assertEqual(meta["detected_stack"], "ardupilot")
        self.assertEqual(parts["gnss-primary"]["mount_xyz_m"], [-.04, -.035, .11])
        note = next(n for n in meta["notes"] if "tolerant parsing" in n)
        self.assertIn("GPS_POS1_Y", note)
        self.assertIn("unreadable row(s) 8", note)

    def test_millimeters_entered_as_meters_fail_drc_with_camera_safe_mount(self):
        text = QGC_MESSY.replace("EKF2_GPS_POS_X\t-6.0e-2", "EKF2_GPS_POS_X\t120.0")
        result = reconstruct_rig(text, source_name="typo.params")
        gnss = {p["part_id"]: p for p in result["rig"]["parts"]}["gnss-primary"]
        self.assertEqual(gnss["mount_xyz_m"], [.12, -.015, .12])
        self.assertEqual(result["provenance"]["gnss-primary"]["unit_typo_raw_xyz_m"], [120., -.015, .12])
        self.assertEqual(result["unit_typos"][0]["entries"][0]["unit"], "mm")
        rule = result["drc_report"]["rules"][3]
        self.assertEqual((rule["status"], rule["severity"]), ("fail", "error"))
        typo = next(v for v in result["drc_report"]["violations"] if v["code"] == "DRC_UNIT_TYPO")
        self.assertIn("120.0 m entered — did you mean 0.120 m (120 mm)?", typo["detail"])
        self.assertEqual((typo["part_id"], typo["metrics"]["parameter"]), ("gnss-primary", "EKF2_GPS_POS_X"))
        # The stored run re-derives the same failure from its saved parameter audit on every read.
        state, parts = self.reconstruct(text, "typo.params")
        self.assertLess(max(abs(v) for p in parts.values() for v in p["mount_xyz_m"]), 1)
        stored = state["active_run"]["drc_report"]
        self.assertFalse(stored["passed"])
        self.assertTrue(any(v["code"] == "DRC_UNIT_TYPO" and "(120 mm)" in v["detail"] for v in stored["violations"]))
        self.assertTrue(any("120 mm entered as meters" in n for n in state["reconstruction"]["notes"]))

    def test_centimeters_entered_as_meters_in_mission_planner_file(self):
        result = reconstruct_rig(MP_MESSY.replace("GPS_POS1_X,-4e-2", "GPS_POS1_X,-12"), source_name="cm.param")
        gnss = {p["part_id"]: p for p in result["rig"]["parts"]}["gnss-primary"]
        self.assertEqual(gnss["mount_xyz_m"][0], -.12)
        typo = next(v for v in result["drc_report"]["violations"] if v["code"] == "DRC_UNIT_TYPO")
        self.assertIn("-12.0 m entered — did you mean -0.120 m (-12 cm)?", typo["detail"])
        self.assertFalse(result["drc_report"]["passed"])

    def test_absurd_lever_arm_falls_back_to_default_mount(self):
        result = reconstruct_rig(dict(SYS_AUTOSTART=4001, GPS_1_CONFIG=201, EKF2_GPS_POS_X=7.5e4),
                                 source_name="absurd")
        self.assertEqual(result["provenance"]["gnss-primary"]["mount_xyz_m"], "default_assumed")
        self.assertTrue(any("not a body lever arm" in n for n in result["notes"]))

    def test_unknown_board_rotation_code_is_flagged_not_fatal(self):
        state, parts = self.reconstruct(QGC_MESSY.replace("SENS_BOARD_ROT   0", "SENS_BOARD_ROT   99"), "rot.params")
        self.assertEqual(parts["fc-core"]["mount_rpy_deg"], [0, 0, 0])
        self.assertTrue(any("SENS_BOARD_ROT 99 is not a standard board rotation" in n
                            for n in state["reconstruction"]["notes"]))
        drc = state["active_run"]["drc_report"]
        rotation = next(v for v in drc["violations"] if v["code"] == "DRC_BOARD_ROTATION_CODE")
        self.assertEqual((rotation["severity"], rotation["part_id"]), ("error", "fc-core"))
        self.assertEqual(rotation["metrics"]["raw_value"], 99)
        self.assertEqual(drc["rules"][3]["status"], "fail")
        direct = reconstruct_rig(dict(SYS_AUTOSTART=4001, SENS_BOARD_ROT=38))
        flagged = next(v for v in direct["drc_report"]["violations"] if v["code"] == "DRC_BOARD_ROTATION_CODE")
        self.assertEqual(flagged["severity"], "warn")

    def test_unreadable_parameter_text_still_raises(self):
        with self.assertRaises(ValueError):
            self.store.reconstruct("this is not\na parameter file at all\n", filename="junk.params")
        with self.assertRaises(ValueError):
            reconstruct_rig("SYS_AUTOSTART,4001\nFRAME_CLASS,1\n")


# ---------------------------------------------------------------- 10. Composed rigs and log-embedded typos

class MountRangeCorpus(StoreCase):
    def test_composed_rig_with_meter_typo_fails_frame_rule(self):
        rig = normalize_rig(dict(name="typo quad", chassis="quadrotor", safety_cage=dict(enabled=False), parts=[
            part("fc-core", "flight_controller", [0, 0, .02]),
            part("gnss", "gnss", [120., 0, .12], connected_to="fc-core", binding="serial://gps1")]))
        report = run_drc(rig)
        found = next(v for v in report["violations"] if v["code"] == "DRC_MOUNT_OUT_OF_RANGE")
        self.assertEqual(found["part_id"], "gnss")
        self.assertIn("did you mean 0.120 m (120 mm)?", found["detail"])
        self.assertEqual(report["rules"][3]["status"], "fail")
        strict_json(self, report)

    def test_log_embedded_unit_typo_mounts_camera_safe(self):
        params = dict(PX4_PARAMS, EKF2_GPS_POS_X=120.)
        run = self.drop(px4_flight(params=params), "typo.ulg")
        gnss = self.part_ids(run)["gnss-primary"]
        self.assertEqual(gnss["mount_xyz_m"][0], .12)
        self.assertTrue(any("120 mm entered as meters" in n for n in run["reconstruction"]["notes"]))


if __name__ == "__main__":
    unittest.main()
