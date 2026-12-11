import base64
import errno
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import zlib
import threading
import time
import math
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from types import SimpleNamespace
from unittest.mock import Mock, patch

from musubi_bench import cli
from musubi_bench._mavlink_table import MESSAGES
from musubi_bench.fc_params import audit_fc_params, export_rig_config
from musubi_bench.engine import BenchEngine
from musubi_bench.live import connect
from musubi_bench.log_samples import SAMPLES, sample_bytes, tlog_frame
from musubi_bench.log_xray import MAX_LOG, inspect_log
from musubi_bench.sample_rig import RIGS
from musubi_bench.server import CSP, BODY_SIZE, Handler, make_server, validate_bind
from musubi_bench.asset_builder import check_asset
from musubi_bench.catalog_loader import catalog
from musubi_bench.rotor_clearance import attach_point
from musubi_bench.spatial import forward_vec, inspection, normalize_rig, part
from musubi_bench.studio_samples import sample_rig
from musubi_bench.studio import Studio
from musubi_bench.studio_store import StudioStore
from musubi_bench.studio_replay import log_run
from musubi_bench.swap_diff import node_diff, module_diff
from musubi_ocean import netcdf3, read_argo_netcdf, write_oceangliders_netcdf
from musubi_py import MusubiNodeProcess


ROOT = Path(__file__).resolve().parents[2]


def sample_id(n):
    return "run" + f"-{n:03}"


class Clock:
    def __init__(self):
        self.now = 1700000000.0

    def __call__(self):
        return self.now


def kinds(row):
    return {f["kind"] for f in row["findings"]}


class RigTests(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.engine = BenchEngine(clock=self.clock, wall=self.clock)

    def test_every_rig_and_stage(self):
        for scenario in RIGS:
            with self.subTest(scenario=scenario):
                e = self.engine
                e.set_scenario(scenario)
                self.assertEqual(e.meta()["sample_stage"], "after_swap_faults")
                diff = e.swap_diff()
                self.assertEqual(diff["verdict"], "REGRESSION_DETECTED")
                self.assertTrue(
                    {"LATENCY_REGRESSION", "MEMORY_SPIKE", "PROVENANCE_DEGRADED"}
                    <= kinds(diff["module_diff"])
                )
                nodes = {n["node_id"]: n for n in diff["node_diffs"]}
                if scenario == "edge_mcu_x3_compute":
                    self.assertTrue(
                        {
                            "DATUM_MISMATCH",
                            "UNIT_MISMATCH",
                            "RATE_DROP",
                            "CRC_FAILURE_SPIKE",
                            "JITTER_SPIKE",
                            "MARK_DEGRADED",
                            "SIGMA_LOST",
                        }
                        <= kinds(nodes["edge-gnss-02"])
                    )
                    self.assertIn("CLOCK_SKEW_GROWTH", kinds(nodes["edge-gnss-03"]))
                    self.assertEqual(nodes["edge-gnss-02"]["metrics"]["crc_fail_pct"]["after"], 14.2)
                if scenario == "quad_gnss_swap":
                    self.assertIn("CLOCK_SKEW_GROWTH", kinds(nodes["quad-gnss"]))
                    self.assertIn("ekf-innovation-warning", e.snapshot()["nodes"][0]["mark_reasons"])
                if scenario == "ocean_ctd_cast":
                    view = e.snapshot()["nodes"][1]["vertical_profile"]
                    self.assertEqual(view["summary_bytes"], 168)
                    self.assertGreater(view["temp_c"][0], view["temp_c"][-1])
                    self.assertLess(view["salinity_psu"][0], view["salinity_psu"][-1])
                clean = e.set_stage("clean_baseline")
                self.assertEqual(e.swap_diff()["verdict"], "NOMINAL_MATCH")
                self.clock.now += 0.4
                animated = e.snapshot()["nodes"][0]
                self.assertNotEqual(clean["nodes"][0]["fields"], animated["fields"])
                self.assertEqual(
                    len(set(len(v) for k, v in animated["series"].items() if k != "primary_label")), 1
                )
                e.set_stage("ddil_link_cut")
                self.clock.now += 3
                held = e.snapshot()["wal"]
                self.assertEqual(held["link_state"], "BUFFERING_DDIL")
                self.assertGreater(held["queued_count"], 1)
                replay = e.set_stage("wal_recovery")["wal"]
                self.assertEqual(replay["link_state"], "REPLAYING")
                self.clock.now += 0.5
                replay = e.snapshot()["wal"]
                self.assertLess(replay["queued_count"], held["queued_count"])
                self.assertEqual(replay["queued_count"] + replay["replayed_total"], held["queued_count"])
                self.clock.now += 10
                self.assertEqual(e.snapshot()["wal"]["queued_count"], 0)

    def test_diff_thresholds_identity_and_missing_values(self):
        n = self.engine.snapshot()["nodes"][0]
        self.assertEqual(node_diff(n, None)["change_status"], "REMOVED")
        self.assertEqual(node_diff(None, n)["change_status"], "ADDED")
        n.update(clock_skew_ms=-10.0, rate_hz=10.0, jitter_ms=12.0)
        other = dict(n, clock_skew_ms=-60.0, rate_hz=8.0, jitter_ms=24.0)
        self.assertEqual(node_diff(n, other)["findings"], [])
        other.update(clock_basis="boot", clock_skew_ms=-61.0, jitter_ms=24.1)
        result = node_diff(n, other)
        self.assertEqual(result["change_status"], "WARN")
        self.assertEqual(kinds(result), {"CLOCK_BASIS_CHANGED", "CLOCK_SKEW_GROWTH", "JITTER_SPIKE"})
        old = self.engine.snapshot()["module_bench"]
        self.assertIn("CHAIN_BROKEN", kinds(module_diff(old, dict(old, chain_valid=False))))
        self.assertTrue(all(f["hint"] for f in result["findings"]))

    def test_concurrent_pins_and_scenario_changes(self):
        e = self.engine

        def action(i):
            if i % 3 == 0:
                return e.pin(str(i))["has_baseline"]
            if i % 3 == 1:
                return e.set_scenario(list(RIGS)[i % len(RIGS)])["baseline"]["pinned"]
            return e.swap_diff()["has_baseline"]

        with ThreadPoolExecutor(5) as pool:
            self.assertTrue(all(pool.map(action, range(48))))
        self.assertFalse(e.clear()["has_baseline"])
        self.assertIsNone(e.snapshot()["baseline"]["pinned_at_ms"])


class LogTests(unittest.TestCase):
    def test_table_matches_pinned_definitions(self):
        self.assertEqual(len(MESSAGES), 307)
        self.assertEqual(MESSAGES[74], ("common.xml", "VFR_HUD", 20, 20))
        ref = next(
            (p for p in sorted((ROOT / "crates").glob("*/src/tlog.rs")) if "reference" not in p.parent.parent.name),
            None,
        )
        self.assertIsNotNone(ref)
        rows = re.findall(
            r"^\s*(\d+) => \((Minimal|Standard|Common|ArduPilotMega), (\d+), (\d+)\),\s*// (\w+)\s*$",
            ref.read_text(),
            re.M,
        )
        self.assertEqual(
            MESSAGES,
            {
                int(mid): (dialect.lower() + ".xml", name, int(extra), int(size))
                for mid, dialect, extra, size, name in rows
            },
        )

    def test_crc_independent_bitwise_oracle_v1_v2(self):
        for v2 in (False, True):
            payload = bytes(range(20)) if not v2 else b"\x01"
            header = b"\x01\x00\x00\xff\x02\x01\x4a\x00\x00" if v2 else b"\x14\xff\x02\x01\x4a"
            crc = 65535
            for octet in header + payload + b"\x14":
                crc ^= octet
                for _ in range(8):
                    crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
            prefix = struct.pack(">Q", 1700000000000000) + (b"\xfd" if v2 else b"\xfe") + header + payload
            intact = prefix + struct.pack("<H", crc)
            clean = inspect_log(intact)
            self.assertEqual(clean["verdict"], "CLEAN")
            self.assertEqual(clean["summary"]["crc_verified"], 1)
            corrupt = inspect_log(prefix + struct.pack("<H", crc ^ 1))
            self.assertEqual(corrupt["anomalies"][0]["offset_bytes"], len(prefix))
            self.assertEqual(corrupt["anomalies"][0]["kind"], "CRC_MISMATCH")
            self.assertFalse(corrupt["channels"][0]["crc_ok"])

    def test_five_samples_and_tails(self):
        expected = [
            ("mavlink_tlog", {"CRC_MISMATCH", "SEQUENCE_DISCONTINUITY", "ABSENCE_WINDOW"}),
            ("px4_ulog", {"CLOCK_JUMP", "DROPOUT", "LOG_MESSAGE"}),
            ("ardupilot_bin", {"TRUNCATED_TAIL"}),
            ("unknown_raw", set()),
            ("netcdf3", {"PROFILE_QC"}),
        ]
        for s, (fmt, issues) in zip(SAMPLES, expected):
            with self.subTest(fmt=fmt):
                data = sample_bytes(s["id"])
                self.assertEqual(data, sample_bytes(s["id"]))
                report = inspect_log(data, s["filename"])
                self.assertEqual(report["detected_format"], fmt)
                self.assertEqual(report["sha256"], "sha256:" + hashlib.sha256(data).hexdigest())
                self.assertEqual({a["kind"] for a in report["anomalies"]}, issues)
                self.assertEqual(
                    sum(b["count"] for b in report["timeline_buckets"]), report["summary"]["records_total"]
                )
                if fmt == "mavlink_tlog":
                    gap = next(a for a in report["anomalies"] if a["kind"] == "ABSENCE_WINDOW")
                    self.assertIn("4.800s", gap["detail"])
                if fmt in ("px4_ulog", "mavlink_tlog"):
                    self.assertEqual(inspect_log(data[:-1])["anomalies"][-1]["kind"], "TRUNCATED_TAIL")
                if fmt == "ardupilot_bin":
                    tail = report["anomalies"][-1]["offset_bytes"]
                    self.assertEqual(inspect_log(data[:tail])["verdict"], "CLEAN")
                if fmt == "netcdf3":
                    self.assertEqual(report["summary"]["vertical_profile"]["summary_bytes"], 168)
                    frame = bytes.fromhex(report["summary"]["summary_hex"])
                    self.assertEqual((len(frame), frame[:4]), (168, b"MSOP"))
                    self.assertEqual(zlib.crc32(frame[:-4]), int.from_bytes(frame[-4:], "little"))
                    self.assertIn("probably_bad", report["summary"]["vertical_profile"]["qc_flags"])
                self.assertEqual(report["adapter_handoff"]["needed"], fmt == "unknown_raw")
        handoff = inspect_log(b"\x00\xff<script>\x1b")["adapter_handoff"]
        self.assertNotIn("<", "".join(handoff["preview_lines"]))
        self.assertIn("--name custom-uart-sensor", handoff["init_command"])

    def test_signed_v2_unknown_and_rollover(self):
        record = bytearray(tlog_frame(74, 255, 1000000, v2=True))
        record[10] = 1
        from musubi_bench.log_samples import crc16

        record[-2:] = struct.pack("<H", crc16(record[9:-2], 20))
        data = bytes(record) + bytes(13) + tlog_frame(74, 0, 1200000)
        self.assertEqual(inspect_log(data)["verdict"], "CLEAN")
        unknown = bytearray(tlog_frame(74, 1, 1300000, v2=True))
        unknown[15:18] = (42000).to_bytes(3, "little")
        result = inspect_log(data + unknown)
        self.assertIsNone(result["channels"][-1]["crc_ok"])
        self.assertEqual(result["summary"]["unqualified_msgids"], 1)

    def test_netcdf_64bit_offsets_oceangliders_and_invalid_profile(self):
        words = (0, 10, 1, 1, 0x6E000000, 2, 0, 0, 11, 1, 1, 0x78000000, 1, 0, 0, 0, 4, 8, 0, 84, 7, 9)
        raw = b"CDF\x02" + struct.pack(">22I", *words)
        self.assertEqual(netcdf3.loads(raw).variables["x"].data, (7, 9))
        self.assertEqual(inspect_log(raw)["anomalies"][0]["kind"], "INVALID_PROFILE")
        profile = read_argo_netcdf(sample_bytes("ocean_argo_cast"))["profile"]
        for level in profile["levels"]:
            level["depth_m"] = level["pressure_dbar"] / 1.007
        glider = inspect_log(write_oceangliders_netcdf(profile))
        self.assertEqual(glider["summary"]["profile_format"], "OceanGliders")
        self.assertAlmostEqual(glider["summary"]["vertical_profile"]["depths_m"][-1], 80)
        self.assertEqual(inspect_log(b"CDF\x02\x00")["detected_format"], "netcdf3")

    def test_observation_text_and_custom_uart(self):
        row = dict(platform_id="float", lat_deg=45, received_at_ms=1000)
        data = (json.dumps(row) + "\n" + json.dumps(dict(row, received_at_ms=2000))).encode()
        result = inspect_log(data)
        self.assertEqual(result["detected_format"], "jsonl")
        self.assertEqual(result["channels"][0]["count"], 2)
        self.assertEqual(result["summary"]["duration_s"], 1)
        self.assertEqual(inspect_log(b"platform_id,lat_deg\na,45\n")["detected_format"], "csv")
        self.assertTrue(inspect_log(b"a,b,c\n1,2,3")["adapter_handoff"]["needed"])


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


def request(engine, method, path, body=b"", headers=None, ui_dir=None):
    if isinstance(body, dict):
        body = json.dumps(body).encode()
        headers = {"Content-Type": "application/json", **(headers or {})}
    headers = {"Host": "127.0.0.1", BODY_SIZE: str(len(body)), **(headers or {})}
    head = f"{method} {path} HTTP/1.1\r\n" + "".join(f"{k}: {v}\r\n" for k, v in headers.items())
    sock = MemorySocket((head + "\r\n").encode() + body)
    Handler(
        sock,
        ("127.0.0.1", 4242),
        SimpleNamespace(engine=engine, ui_dir=ui_dir or ROOT / "python/musubi_bench/ui"),
    )
    head, data = bytes(sock.output).split(b"\r\n\r\n", 1)
    lines = head.decode().split("\r\n")
    headers = dict(line.split(": ", 1) for line in lines[1:])
    return (
        int(lines[0].split()[1]),
        headers,
        json.loads(data) if headers["Content-Type"].startswith("application/json") else data,
    )


class WireTests(unittest.TestCase):
    def setUp(self):
        self.engine = Studio()
        self.addCleanup(self.engine.close)

    def call(self, method, name, *args, **kwargs):
        return request(self.engine, method, "/api/v1/" + name, *args, **kwargs)

    def test_optional_provider_hook(self):
        extension = SimpleNamespace(
            module_bench=Mock(
                return_value=dict(
                    available=True,
                    module_id="flow",
                    active_version="1.0",
                    previous_version=None,
                    chain_valid=True,
                    records_count=0,
                    versions=[],
                    recent_runs=[],
                )
            )
        )
        with patch.dict(sys.modules, musubi_bench_ext=extension), tempfile.TemporaryDirectory() as tmp:
            engine = BenchEngine(node="/tmp/example.sock", module_state_dir=tmp)
            with patch.object(engine.live, "poll"):
                view = engine.snapshot()["module_bench"]
                self.assertTrue(view["available"])
                self.assertEqual(view["module_id"], "flow")
                extension.module_bench.assert_called_once_with(Path(tmp))

    def test_routes_and_input_limits(self):
        meta = self.call("GET", "meta")[2]
        self.assertEqual((meta["schema"], meta["version"], meta["mode"]), ("musubi.studio.meta/1", "0.2.0", "studio"))
        state = self.call("GET", "state")[2]
        self.assertEqual((state["active_run_id"], state["compare_run_id"], state["revision"]), (sample_id(2), sample_id(1), 4))
        self.assertEqual(state["asset_catalog"], meta["asset_catalog"])
        self.assertEqual(len(state["log_samples"]), 4)
        result = self.call("POST", "runs/select", {"run_id": sample_id(3), "compare_run_id": sample_id(1)})[2]
        self.assertEqual(result["active_run"]["rig"]["chassis"], "ugv")
        self.assertEqual(result["compare_run"]["frames"][0].keys(), {"real_xyz_m", "real_rpy_deg", "t_s"})
        self.assertEqual(self.call("POST", "runs/select", {"run_id": sample_id(3), "compare_run_id": None})[2]["compare_run"], None)
        self.assertEqual(self.call("POST", "runs/select", {"run_id": "../../escape"})[0], 400)
        self.assertEqual(self.call("GET", "runs/select")[0], 405)
        self.assertEqual(self.call("POST", "meta")[0], 405)
        self.assertEqual(self.call("GET", "missing")[0], 404)
        for bad in ("evil.example", "bad@localhost", "127.0.0.1:99", "localhost/path"):
            self.assertEqual(self.call("GET", "state", headers={"Host": bad})[0], 403)
        self.assertEqual(self.call("GET", "state", headers={"Origin": "http://invalid.example"})[0], 403)
        self.assertEqual(self.call("POST", "log-drop", headers={BODY_SIZE: str(MAX_LOG + 1)})[0], 413)
        self.assertEqual(self.call("POST", "log-drop", {"filename": "x", "content_base64": "!"})[0], 400)
        for sample in state["log_samples"]:
            run = self.call("POST", "log-sample", {"id": sample["id"]})[2]["active_run"]
            self.assertEqual(run["comparison"]["mode"], "single_observation")
            self.assertIsNone(run["comparison"]["secondary_short"])
            if sample["id"] == "unknown_custom_uart":
                self.assertIn("display-only bench pose", run["comparison"]["basis_note"])
                self.assertEqual(run["verdict"], "ADAPTER_NEEDED")
                self.assertEqual([f["real_xyz_m"] for f in run["frames"]], [[0, 0, .5]])
                brief = self.call("GET", "agent-brief?part_id=capture&event_id=ev-1")[2]
                for detail in ("a5 00 ff", "--name custom-uart-sensor", "mount_xyz_m", "read-only", run["run_id"]):
                    self.assertIn(detail, brief["markdown"])
            else:
                self.assertGreater(len(run["frames"]), 1)
                self.assertNotEqual(run["frames"][0]["real_xyz_m"], run["frames"][-1]["real_xyz_m"])
        raw = sample_bytes("ardupilot_bin_tail")
        a = self.call("POST", "log-drop", raw, {"Content-Type": "application/octet-stream", "X-Filename": "tail.bin"})[2]["active_run"]
        b = self.call("POST", "log-drop", {"filename": "tail.bin", "content_base64": base64.b64encode(raw).decode()})[2]["active_run"]
        self.assertEqual(a["frames"], b["frames"])
        self.assertEqual([e["kind"] for e in b["events"]], ["TRUNCATED_TAIL"])
        self.assertEqual(b["title"], "tail.bin")
        with patch.object(self.engine.stop, "wait", return_value=True):
            status, headers, stream = self.call("GET", "stream")
        self.assertEqual((status, headers["Content-Type"]), (200, "text/event-stream"))
        self.assertEqual(json.loads(stream.split(b"event: state\ndata: ")[1])["active_run_id"], b["run_id"])

    def test_assets_csp_fallback_and_containment(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "site"
            root.mkdir()

            def get(path):
                return request(self.engine, "GET", path, ui_dir=root)

            self.assertIn(b"Musubi Studio", get("/")[2])
            (root / "index.html").write_bytes(b"frontend")
            (root / "style.css").write_bytes(b"p{}")
            (root / "assets").mkdir()
            (root / "assets" / "logo.svg").write_bytes(b"<svg/>")
            (Path(d) / "outside").write_bytes(b"outside")
            (root / "escape").symlink_to(Path(d) / "outside")
            self.assertEqual(get("/")[2], b"frontend")
            self.assertEqual(get("/")[1]["Content-Security-Policy"], CSP)
            self.assertEqual(get("/assets/style.css")[2], get("/style.css")[2])
            self.assertEqual(get("/assets/logo.svg")[1]["Content-Type"], "image/svg+xml")
            for path in ("/assets/%2e%2e/outside", "/../outside", "/escape", "/assets/%5c.."):
                self.assertEqual(get(path)[0], 403)
            self.assertEqual(get("/app.js")[0], 404)

    def test_endpoint_validation_and_browser_opt_in(self):
        for host in ("0.0.0.0", "::", "192.0.2.1"):
            with self.assertRaises(ValueError):
                validate_bind(host, False)
        for url in (
            "http://example.org:8000",
            "https://127.0.0.1",
            "http://192.0.2.1",
            "http://name@127.0.0.1",
            "unix://other/path",
            "http://localhost/path",
        ):
            with self.assertRaises(ValueError):
                connect(url)
        self.assertEqual(connect("http://localhost:8800")[0].listen, ("127.0.0.1", 8800))
        self.assertEqual(connect("http://[::1]:8800")[0].listen, ("::1", 8800))
        for flags, opened in (([], False), (["--open-browser", "--allow-ssh-bind"], True)):
            with patch("musubi_bench.cli.make_server") as make, patch("webbrowser.open") as browser:
                make.return_value.server_address = ("127.0.0.1", 4567)
                cli.main(["--port", "0", *flags])
                self.assertEqual(make.call_args.args[0].mode, "studio")
                self.assertEqual(browser.called, opened)
                make.call_args.args[0].close()


def probe(case, family, addr):
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(addr)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EPERM):
                case.skipTest("socket binding denied by environment")
            raise
        return sock.getsockname()


class LiveTests(unittest.TestCase):
    def test_loopback_http_server(self):
        probe(self, socket.AF_INET, ("127.0.0.1", 0))
        with make_server(Studio(), port=0) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                conn = HTTPConnection(*server.server_address, timeout=2)
                conn.request("GET", "/api/v1/meta")
                self.assertTrue(json.load(conn.getresponse())["read_only_observation"])
                conn.close()
            finally:
                server.shutdown()
                thread.join()

    def real_node(self, tcp):
        binary = shutil.which("musubi-node")
        if not binary:
            self.skipTest("musubi-node binary unavailable")
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            if tcp:
                addr = probe(self, socket.AF_INET, ("127.0.0.1", 0))
                proc = MusubiNodeProcess(binary, listen=addr)
                endpoint = f"http://127.0.0.1:{addr[1]}"
            else:
                probe(self, socket.AF_UNIX, tmp + "/probe")
                endpoint = tmp + "/node"
                proc = MusubiNodeProcess(binary, unix=endpoint)
            with proc as node:
                obs = dict(
                    platform_id="float",
                    source="nav",
                    lat_deg=43.0,
                    lon_deg=20.0,
                    clock_basis="gnss_utc",
                    alt_m=12.0,
                    observed_at_us=1000000,
                )
                self.assertTrue(node.ingest(**obs, received_at_ms=1000, sigma_m=1.4, alt_datum="MSL")["ok"])
                engine = Studio(node=endpoint)
                self.addCleanup(engine.close)
                engine.poll()
                obs.update(observed_at_us=2000000, alt_m=48.7)
                result = node.ingest(**obs, received_at_ms=2000, alt_datum="HAE")
                self.assertEqual(result["mark"], "DEGRADED")
                engine.poll()
                run = engine.store.get()
                self.assertEqual(run["mode_badge"], "GUARDED LIVE")
                self.assertAlmostEqual(run["frames"][-1]["real_xyz_m"][2], 36.7)
                self.assertTrue(run["events"])
                self.assertEqual(node.stats()["pending_len"], 2)

    def test_real_node_unix(self):
        self.real_node(False)

    def test_real_node_http(self):
        self.real_node(True)

    def test_live_arrivals_staleness_profile_and_read_errors(self):
        clock = Clock()
        engine = BenchEngine(node="/tmp/example.sock", clock=clock, wall=clock)
        stats = dict(
            link="up",
            pending_len=0,
            held_count=0,
            replayed_total=0,
            evicted_total=0,
            expired_total=0,
            capacity=10,
        )
        feed = dict(ok=True, instance="a", stats=stats, cursor=0, items=[])
        engine.live.client.observations = Mock(return_value=feed)
        self.assertEqual(engine.meta()["available_stages"], [])
        start = int(clock.now * 1000)
        obs = dict(
            platform_id="a",
            source="b",
            adapter="uart",
            alt_m=12.4,
            sigma_m=1.4,
            alt_datum="MSL",
            clock_basis="gnss_utc",
            platform_domain="surface",
        )

        def append(seq, ms, obs, reason="normalized"):
            feed["items"].append(
                dict(
                    seq=seq,
                    arrival_ms=ms,
                    envelope=dict(
                        observation=obs,
                        mark=dict(status="OK" if reason == "normalized" else "DEGRADED", reason_code=reason),
                        content_digest=f"{seq:064x}",
                    ),
                )
            )
            feed["cursor"] = seq

        for seq, ms in enumerate((start - 200, start - 100, start), 1):
            append(seq, ms, dict(obs, received_at_ms=ms, observed_at_us=ms * 1000))
        initial = engine.snapshot()["nodes"][0]
        self.assertEqual(
            (initial["rate_hz"], initial["jitter_ms"], initial["clock_skew_ms"]), (10.0, 0.0, 0.0)
        )
        engine.pin("reference")
        append(
            4,
            start + 100,
            dict(
                obs,
                sigma_m=None,
                alt_datum="HAE",
                received_at_ms=start + 100,
                observed_at_us=(start + 480) * 1000,
            ),
            "field-missing:sigma",
        )
        clock.now += 0.1
        diff = engine.swap_diff()
        self.assertTrue({"DATUM_MISMATCH", "CLOCK_SKEW_GROWTH", "SIGMA_LOST"} <= kinds(diff["node_diffs"][0]))
        profile = read_argo_netcdf(sample_bytes("ocean_argo_cast"))["profile"]
        append(5, start + 100, dict(vertical_profile=profile, source="ctd"))
        self.assertEqual(engine.snapshot()["nodes"][1]["vertical_profile"]["summary_bytes"], 168)
        self.assertEqual(engine.snapshot()["nodes"][1]["domain"], "unknown")
        clock.now += 3
        self.assertEqual(engine.snapshot()["nodes"][0]["mark"], "STALE")
        clock.now += 10
        self.assertEqual(engine.snapshot()["nodes"][0]["mark"], "ABSENCE")
        self.assertEqual(engine.snapshot()["summary"]["total_hz"], 0.0)
        engine.live.client.observations.side_effect = ConnectionError()
        wal = engine.snapshot()["wal"]
        self.assertEqual(wal["link_state"], "UNAVAILABLE")
        self.assertIsNone(wal["queued_count"])


class StudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.engine = Studio(self.tmp.name)
        self.addCleanup(self.engine.close)
        self.store = self.engine.store

    def test_reference_runs_and_axes(self):
        for angles, expected in (([0, 0, 0], [1, 0, 0]), ([40, -30, 0], [3**.5 / 2, 0, -.5]),
                                 ([0, 0, 90], [0, 1, 0])):
            for a, b in zip(forward_vec(angles), expected):
                self.assertAlmostEqual(a, b)
        for n, verdict in enumerate(("NOMINAL", "ISSUES_FOUND", "ISSUES_FOUND", "WARN"), 1):
            run = self.store.get(sample_id(n))
            self.assertEqual(run["verdict"], verdict)
            self.assertEqual([f["t_s"] for f in run["frames"]], [i / 5 for i in range(91)])
        clean = self.store.get(sample_id(1))
        self.assertLess(max(math.dist(f["real_xyz_m"], f["ghost_xyz_m"]) for f in clean["frames"]), .15)
        self.assertTrue(all(p["status"] == "ok" for p in clean["rig"]["parts"]))
        quad = self.store.get(sample_id(2))
        self.assertEqual(quad["frames"][20]["part_statuses"]["gnss-right"], "ok")
        fault = quad["frames"][21]
        self.assertAlmostEqual(fault["ghost_xyz_m"][2] - fault["real_xyz_m"][2], 36.7)
        self.assertEqual(fault["part_statuses"]["compute-main"], "warn")
        block = next(e for e in quad["events"] if e["kind"] == "SAFETY_CAGE_BLOCK")
        self.assertEqual((block["t_s"], block["xyz_m"][2]), (9.4, 22.))
        self.assertTrue(quad["frames"][47]["guard_blocked"])
        self.assertLessEqual(max(f["real_xyz_m"][2] for f in quad["frames"]), 22.)
        rover = self.store.get(sample_id(3))
        first = next(f for f in rover["frames"] if f["guard_blocked"])
        self.assertGreater(math.dist(first["real_xyz_m"], first["ghost_xyz_m"]), 2.5)
        boat = self.store.get(sample_id(4))
        silent = [f for f in boat["frames"] if f["signal_state"] == "silent"]
        self.assertEqual((silent[0]["t_s"], silent[-1]["t_s"]), (6., 10.8))
        self.assertEqual((silent[0]["uncertainty_m"], silent[-1]["uncertainty_m"]), (.4, 4.8))

    def test_sample_measurement_basis_and_previous_format(self):
        for n, (mode, ref, other, delta) in enumerate([
                ("sensor_cross_check", "FC Fused (MSL)", "Starboard GNSS (MSL)", "Cross-Sensor Δ"),
                ("sensor_cross_check", "FC Fused (MSL)", "Swapped GNSS + Planner (HAE)", "Datum / Planner Δ"),
                ("sim_ground_truth", "SITL Physics Truth", "Estimator (+90° IMU)", "SITL↔Est Δ"),
                ("command_vs_estimate", "Post-Fix GNSS Track", "Dead-Reckoned Hold", "Hold Drift Δ")], 1):
            run = self.store.get(sample_id(n))
            c = run.pop("comparison")
            self.assertEqual((c["mode"], c["reference_short"], c["secondary_short"], c["delta_label"]),
                             (mode, ref, other, delta))
            self.assertTrue(c["has_secondary"])
            # Older saved files lack comparison metadata. Keep their pose evidence intact.
            path = self.store.path(run["run_id"])
            path.write_text(json.dumps(run))
            restored = self.store.get(run["run_id"])
            self.assertEqual(restored, dict(run, comparison=c))
            brief = self.store.inspect(run["run_id"])["agent_brief"]
            for label in (c["basis_note"], c["reference_label"], c["secondary_label"], delta):
                self.assertIn(label, brief)
        self.store.compose(sample_rig(1))
        report = self.store.inspect()
        self.assertEqual(report["comparison"]["reference_short"], "Bench Inspection Pose")
        self.assertIn(report["comparison"]["basis_note"], report["agent_brief"])
        self.assertNotIn("Maximum", report["agent_brief"])

    def test_independent_writers_and_retry(self):
        from musubi_bench.studio_store import atomic_json
        with ThreadPoolExecutor(5) as pool:
            futures = [pool.submit(StudioStore(self.tmp.name).record, str(i),
                       [dict(t_s=0, real_xyz_m=[0, 0, 1], ghost_xyz_m=[0, 0, 1])], None, sample_id(1))
                       for i in range(10)]
            ids = {future.result()["run_id"] for future in futures}
        state = self.store.state()
        self.assertEqual(state["revision"], 14)
        self.assertEqual(len(ids), 10)
        self.assertTrue(ids <= {r["run_id"] for r in state["runs"]})
        with self.assertRaises(ValueError):
            self.store.select(sample_id(1), "missing")
        self.assertEqual(self.store.state()["revision"], 14)
        with tempfile.TemporaryDirectory() as tmp:
            writes = []
            def interrupted(path, data):
                if len(writes) == 1:
                    raise OSError("interrupted seed")
                writes.append(path)
                atomic_json(path, data)
            with patch("musubi_bench.studio_store.atomic_json", side_effect=interrupted), self.assertRaises(OSError):
                StudioStore(tmp)
            self.assertEqual(len(StudioStore(tmp).state()["runs"]), 5)

    def test_fix_projection_crc_and_source_identity(self):
        rows = [dict(source="same", platform_id=pid, received_at_ms=t, lat_deg=lat, lon_deg=lon, alt_m=z)
                for pid, t, lat, lon, z in (("a", 1000, 0, 10, 100), ("b", 1200, 75, 80, 300),
                                            ("a", 2000, .001, 10.001, 102))]
        data = "\n".join(map(json.dumps, rows)).encode()
        run = log_run(data, "input.jsonl")
        last = run["frames"][-1]["real_xyz_m"]
        for actual, expected in zip(last, [111.31949, 111.31949, 2.]):
            self.assertAlmostEqual(actual, expected, places=4)
        self.assertLessEqual(max(f["real_xyz_m"][2] for f in run["frames"]), 2)
        self.assertGreater(len(run["frames"]), 2)
        for row in rows:
            row["node_id"] = row.pop("platform_id")
        data = "\n".join(map(json.dumps, rows)).encode()
        self.assertEqual(log_run(data, "nodes.jsonl")["frames"], run["frames"])
        # A quiet heartbeat must not mark a continuously reporting position stream silent.
        packets = [tlog_frame(0, 0, 0)]
        for tick in range(20):
            payload = struct.pack("<IiiiihhhH", 0, 350000000, 1390000000, tick * 1000, 0, 0, 0, 0, 0)
            packets.append(tlog_frame(33, tick + 1, tick * 200000, payload))
        packets.append(tlog_frame(0, 21, 3800000))
        r = log_run(b"".join(packets), "heartbeat.tlog")
        self.assertIn("ABSENCE_WINDOW", {e["kind"] for e in r["events"]})
        self.assertFalse(any(f["signal_state"] == "silent" for f in r["frames"]))
        self.assertEqual(r["summary"]["silence_windows_count"], 0)
        bad = bytearray(packets[-2])
        bad[-1] ^= 1
        r = log_run(b"".join(packets[:-2]) + bad, "bad.tlog")
        self.assertEqual(r["frames"][-1]["real_xyz_m"][2], 18.)
        self.assertEqual(r["verdict"], "ISSUES_FOUND")

    def test_native_local_axes_and_depth_section(self):
        packets = [tlog_frame(32, i, i * 1000000, struct.pack("<Iffffff", i * 1000, north, east, down, 0, 0, 0))
                   for i, (north, east, down) in enumerate([(8, 12, -4), (10, 15, -5)])]
        run = log_run(b"".join(packets), "local.tlog")
        self.assertEqual(run["frames"][-1]["real_xyz_m"], [3, 2, 1])
        profile = read_argo_netcdf(sample_bytes("ocean_argo_cast"))["profile"]
        for level in profile["levels"]:
            level["depth_m"] = level["pressure_dbar"] / 1.007
        run = log_run(write_oceangliders_netcdf(profile), "section.nc")
        self.assertGreater(len(run["frames"]), 1)
        self.assertAlmostEqual(run["frames"][-1]["real_xyz_m"][2],
                               profile["levels"][0]["depth_m"] - profile["levels"][-1]["depth_m"], places=3)

    def test_interrupted_live_update_finishes_as_one_revision(self):
        run = self.store.get(sample_id(1))
        run.update(title="Revised", run_id="live-test")
        self.store.save(run)
        run["title"] = "Next observation"
        original = os.replace
        def interrupted(src, dest):
            if Path(dest) == self.store.index:
                raise OSError("interrupted before index commit")
            original(src, dest)
        with patch("musubi_bench.studio_store.os.replace", side_effect=interrupted), self.assertRaises(OSError):
            self.store.save(run)
        state = StudioStore(self.tmp.name).state()
        self.assertEqual(state["revision"], 6)
        self.assertEqual(state["runs"][0]["title"], state["active_run"]["title"])
        self.assertEqual(state["active_run"]["title"], "Next observation")
        self.assertFalse(self.store.pending.exists())

    def test_live_display_pose_has_no_observed_position(self):
        engine = Studio(self.tmp.name, "/tmp/studio-test.sock")
        self.addCleanup(engine.close)
        engine.client = Mock()
        engine.client.observations.return_value = dict(ok=True, instance="a", items=[])
        engine.poll()
        run = engine.store.get()
        self.assertFalse(run["comparison"]["has_secondary"])
        self.assertIn("display-only bench pose", run["comparison"]["basis_note"])
        self.assertIn("no usable 3D fix", engine.store.inspect()["agent_brief"])

    def test_live_journal_reread_disconnect_and_recovery(self):
        engine = Studio(self.tmp.name, "/tmp/studio-test.sock")
        self.addCleanup(engine.close)
        def row(seq, t, alt):
            return dict(seq=seq, arrival_ms=t, envelope=dict(mark=dict(status="OK"),
                        observation=dict(source="receiver", platform_id="v", lat_deg=35, lon_deg=135, alt_m=alt)))
        responses = [dict(ok=True, instance="a", items=[row(1, 1000, 4), row(2, 1200, 7)]),
                     dict(ok=True, instance="a", items=[]), ConnectionError(),
                     dict(ok=True, instance="b", items=[]), dict(ok=True, instance="b", items=[row(1, 1000, 25)])]
        engine.client = Mock()
        engine.client.observations.side_effect = responses
        engine.poll()
        run = self.store.get()
        self.assertEqual([f["real_xyz_m"][2] for f in run["frames"]], [0, 3])
        self.assertEqual(run["mode_badge"], "GUARDED LIVE")
        self.assertEqual(run["comparison"]["reference_short"], "Reported Observation")
        self.assertFalse(run["comparison"]["has_secondary"])
        engine.last_receipt -= 3.
        engine.poll()
        self.assertEqual(self.store.get()["frames"][-1]["signal_state"], "silent")
        engine.poll()
        self.assertFalse(engine.meta()["live_connected"])
        engine.poll()
        self.assertTrue(engine.meta()["live_connected"])
        self.assertNotEqual(run["run_id"], self.store.get()["run_id"])
        self.assertEqual(self.store.get()["frames"][0]["real_xyz_m"], [0, 0, 0])
        self.assertEqual([c[0][0] for c in engine.client.observations.call_args_list], [0, 2, 2, 2, 0])
        self.assertTrue(all(c[0] == "observations" for c in engine.client.method_calls))

    def test_external_mcp_write_to_open_sse(self):
        import queue
        events = queue.Queue()
        class StreamSocket(MemorySocket):
            def sendall(sock, data):
                for prefix in (b"event: state\ndata: ", b": keepalive"):
                    if data.startswith(prefix):
                        events.put((time.monotonic(), data))
        sock = StreamSocket(b"GET /api/v1/stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        server = SimpleNamespace(engine=self.engine)
        thread = threading.Thread(target=Handler, args=(sock, ("127.0.0.1", 1), server))
        thread.start()
        try:
            def state():
                stamp, wire = events.get(timeout=3)
                return stamp, json.loads(wire.split(b"data: ")[1])
            _, first = state()
            self.assertEqual(first["revision"], 4)
            _, heartbeat = events.get(timeout=3)
            self.assertEqual(heartbeat, b": keepalive\n\n")
            # Separate process, real MCP stdio; the open stream predates the agent.
            args = [sys.executable, "-B", "-m", "musubi_mcp.server", "--studio-dir", self.tmp.name]
            with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1) as proc:
                def send(message):
                    proc.stdin.write(json.dumps(dict(jsonrpc="2.0", **message)) + "\n")
                    proc.stdin.flush()

                try:
                    send(dict(id=1, method="initialize", params=dict(protocolVersion="2024-11-05")))
                    self.assertIn("result", json.loads(proc.stdout.readline()))
                    send(dict(method="notifications/initialized"))
                    calls = [("musubi_compose_uxv", dict(name="Rover", chassis="ugv", parts_json=json.dumps([
                                dict(part_id="box", kind="compute_box", mount_xyz_m=[0, 0, .2])]))),
                             ("musubi_record_run", dict(title="Receipt", frames_json=json.dumps([
                                dict(t_s=0, real_xyz_m=[0, 0, .5], ghost_xyz_m=[0, 0, .5])])))]
                    for revision, (name, arguments) in enumerate(calls, 5):
                        start = time.monotonic()
                        send(dict(id=revision, method="tools/call", params=dict(name=name, arguments=arguments)))
                        response = json.loads(proc.stdout.readline())["result"]
                        self.assertFalse(response.get("isError"), response)
                        result = json.loads(response["content"][0]["text"])
                        stamp, after = state()
                        self.assertEqual((after["revision"], after["active_run_id"]), (revision, result["run_id"]))
                        self.assertLess(stamp - start, .2, name)
                finally:
                    proc.stdin.close()
        finally:
            self.engine.stop.set()
            thread.join(2)
            self.assertFalse(thread.is_alive())


class AssetCatalogTests(unittest.TestCase):
    def test_manifests_and_sample_mounts(self):
        defs = catalog()
        expected = {"quadrotor": (.65, "air", 4), "hexacopter": (.85, "air", 6),
                    "fixed_wing": (1.8, "air", 1), "vtol": (1.8, "air", 5),
                    "ugv": (.92, "ground", 0), "usv": (1.4, "surface", 0), "rov": (.58, "subsurface", 0)}
        parts = set("compute_box flight_controller gnss rtk_antenna mcu_node camera thermal_gimbal "
                    "lidar lidar_dome optical_flow sonar imu radio battery "
                    "fc_h7_redundant gnss_rtk_dualband lidar_dome_360 rangefinder_laser".split())
        self.assertLessEqual(set(expected), set(defs["chassis"]))
        self.assertLessEqual(parts, set(defs["parts"]))
        self.assertEqual(set(defs["parts"]), set(defs["part_defs"]))
        for slug, (span, domain, count) in expected.items():
            row = defs["chassis_defs"][slug]
            self.assertEqual((row["default_span_m"], row["domain"], len(row["rotors"])), (span, domain, count))
            self.assertGreater(len(row["primitives"]), 1)
            rig = normalize_rig(dict(name="test", chassis=slug, parts=[part("unit", "compute_box", [0, 0, 0])]))
            self.assertEqual(rig["chassis_span_m"], span)
            self.assertEqual(rig["safety_cage"], row["default_safety_cage"])
        for slug, half, volume in (("rtk_antenna", [.022, .022, .045], None),
                                   ("thermal_gimbal", [.028, .028, .034], "frustum"),
                                   ("lidar_dome", [.033, .033, .03], "dome"),
                                   ("optical_flow", [.018, .016, .008], "downward_beam")):
            row = defs["part_defs"][slug]
            self.assertEqual(row["half_extents_m"], half)
            self.assertEqual((row["sensor_volume"] or {}).get("kind"), volume)
            self.assertTrue(row["requires_wiring"])
        self.assertEqual(defs["part_defs"]["rtk_antenna"]["datum_hint"], "explicit_msl_or_hae")
        rotor_angles = sorted(round(math.degrees(math.atan2(*r["pos_m"][1::-1])))
                              for r in defs["chassis_defs"]["hexacopter"]["rotors"])
        self.assertEqual(rotor_angles, [-150, -90, -30, 30, 90, 150])
        self.assertEqual(sorted(r["axis"] for r in defs["chassis_defs"]["vtol"]["rotors"]), list("xzzzz"))
        for n in (1, 2):
            mounted = {p["part_id"]: p["mount_xyz_m"] for p in sample_rig(n)["parts"]}
            self.assertEqual(mounted["gnss-left"], [-.055, .052, .135])
            self.assertEqual(mounted["gnss-right"], [-.055, -.052, .135])
            for pid in ("gnss-left", "gnss-right"):
                xyz = mounted[pid]
                support = attach_point(xyz, defs["chassis_defs"]["quadrotor"]["supports"])
                self.assertEqual(support[:2], xyz[:2])
                self.assertAlmostEqual(support[2], .053)
        clean = inspection(sample_rig(1))
        self.assertEqual((clean["verdict"], clean["events"]), ("NOMINAL", []))
        for n, mounts in [(3, {"fc-core": [0, 0, .198], "compute-main": [-.14, 0, .206],
                               "imu-nav": [.14, 0, .195], "lidar-top": [0, 0, .31], "cam-front": [.41, 0, .145]}),
                          (4, {"compute-main": [-.07, 0, .27], "gnss-mast": [-.088, 0, .76],
                               "radio-link": [-.088, .105, .53], "sonar-bow": [.35, 0, -.09]})]:
            self.assertEqual({p["part_id"]: p["mount_xyz_m"] for p in sample_rig(n)["parts"]}, mounts)

    def test_body_and_post_strikes_in_both_planes(self):
        cases = [("quadrotor", .65, [.372, .2287, .099]),  # only the part envelope overlaps
                 ("quadrotor", .65, [.2287, .2287, .3]),  # post crosses the disc
                 ("fixed_wing", 1.8, [-.64, .14, .012]),
                 ("fixed_wing", 1.8, [-.85, 0, .012]),
                 ("quadrotor", 1.30, [.4574, .4574, .35])]
        for chassis, span, xyz in cases:
            with self.subTest(chassis=chassis, xyz=xyz):
                rig = normalize_rig(dict(name="clearance", chassis=chassis, chassis_span_m=span,
                                         parts=[part("unit", "compute_box", xyz)]))
                result = inspection(rig)
                event, = result["events"]
                self.assertEqual((event["kind"], event["severity"], event["part_id"]),
                                 ("ROTOR_INTERFERENCE", "error", "unit"))
                self.assertEqual(result["rig"]["parts"][0]["issue_title"], "Rotor keep-out interference")
                self.assertEqual(result["frames"][0]["part_statuses"]["unit"], "error")
                self.assertEqual(result["verdict"], "ISSUES_FOUND")
        rig["parts"][0]["mount_xyz_m"] = [0, 0, .25]
        cleared = inspection(rig)
        self.assertEqual((cleared["events"], cleared["verdict"]), ([], "NOMINAL"))

    def test_local_overlay_meta_state_and_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            studio = Studio(tmp)
            self.addCleanup(studio.close)
            assets = Path(tmp) / "catalog"
            (assets / "chassis").mkdir(parents=True)
            (assets / "parts").mkdir()
            row = dict(catalog()["chassis_defs"]["ugv"], slug="cart", default_span_m=1.25)
            (assets / "chassis/cart.json").write_text(json.dumps(row))
            rx = dict(catalog()["part_defs"]["gnss"], requires_wiring=False, label="Roof receiver")
            (assets / "parts/gnss.json").write_text(json.dumps(rx))
            actual = studio.meta()["asset_catalog"]
            self.assertEqual(studio.store.state()["asset_catalog"], actual)
            self.assertEqual(actual["part_defs"]["gnss"], rx)
            self.assertNotIn("cart", catalog()["chassis"])
            result = studio.store.compose(dict(name="Custom cart", chassis="cart", parts=[part("rx", "gnss", [0, 0, .2])]))
            self.assertEqual(result["warnings"], [])
            self.assertEqual(studio.store.get()["rig"]["chassis_span_m"], 1.25)
            (assets / "parts/gnss.json").write_text(json.dumps(dict(rx, slug="other")))
            with self.assertRaisesRegex(ValueError, "filename"):
                studio.meta()

    def test_symlinks_at_each_overlay_level(self):
        for which in ("catalog", "catalog/parts", "catalog/parts/probe.json"):
            with self.subTest(which=which), tempfile.TemporaryDirectory() as tmp:
                dest = Path(tmp) / which
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.symlink_to(Path(tmp) / "absent")
                with self.assertRaises(ValueError):
                    catalog(tmp)

    def test_manifest_schema_and_geometry_fail_closed(self):
        def checked(obj):
            return check_asset(json.dumps(obj), Path(obj["slug"] + ".json"))["passed"]
        p = catalog()["part_defs"]["lidar_dome"]
        basic = p["primitives"][0]
        for bad in [dict(p, schema="other"), dict(p, extra=True), dict(p, half_extents_m=[0, .1, .1]),
                    dict(p, requires_wiring=1), dict(p, primitives=[basic]*97),
                    dict(p, primitives=[dict(basic, pos_m=[1, 0, 0])]),
                    dict(p, primitives=[dict(op="box", pos_m=[0, 0, 0], size_m=[4, 4, 4], material="shell")]),
                    dict(p, primitives=[dict(op="box", pos_m=[0, 0, 0], size_m=[.06, .06, .01],
                                             rpy_deg=[0, 0, 45], material="shell")]),
                    dict(p, primitives=[dict(basic, radius_m=-1)]), dict(p, primitives=[dict(basic, op="script")]),
                    dict(p, primitives=[dict(basic, material="unknown")]),
                    dict(p, sensor_volume=dict(p["sensor_volume"], elevation_deg=[52, -7]))]:
            self.assertFalse(checked(bad))
        c = catalog()["chassis_defs"]["quadrotor"]
        r = c["rotors"][0]
        for bad in [dict(c, default_span_m=float("inf")), dict(c, bounds_m=[[0, 0, 0], [0, 0, 0]]),
                    dict(c, rotors=[dict(r, axis="y")]), dict(c, rotors=[dict(r, dir=True)]),
                    dict(c, rotors=[dict(r, keepout_z_m=[.01, .02])]),
                    dict(c, supports=[dict(seg_m=[[0, 0, 0]]*2, radius_m=.01)]),
                    dict(c, supports=[dict(box_m=[[.1, 0, 0], [-.1, 1, 1]])])]:
            self.assertFalse(checked(bad))

    def test_builder_commands_and_rejections(self):
        script = ROOT / "scripts/musubi_uxv_asset.py"
        def execute(*args):
            return subprocess.run([sys.executable, "-B", script, *args], cwd=ROOT, text=True, capture_output=True)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve() / "catalog" / "parts"
            args = ["init", "--slug", "survey_eye", "--category", "part", "--target-dir", directory]
            self.assertEqual(execute(*args).returncode, 0)
            path = directory / "survey_eye.json"
            original = path.read_text()
            self.assertNotEqual(execute(*args).returncode, 0)
            self.assertEqual(path.read_text(), original)
            self.assertIn("survey_eye", json.loads(execute("list", "--studio-dir", tmp).stdout)["parts"])
            self.assertEqual(json.loads(execute("check", path).stdout), {"passed": True, "findings": []})
            good = json.loads(original)
            probes = (
                "".join(("D", "R-001")),
                "".join(("U", "N-001")),
                "https://" + "cdn.example.com/lib.js",
                "https://" + "unpkg.com/pkg",
                "/" + "home/example_builder/secret",
            )
            for term in probes:
                path.write_text(json.dumps(dict(good, description=term)))
                result = execute("check", path)
                self.assertEqual(result.returncode, 1, term)
                self.assertFalse(json.loads(result.stdout)["passed"])
            path.write_text(original)
            result = execute("init", "--slug", "float_demo", "--category", "chassis", "--domain", "surface",
                             "--target-dir", directory.parent / "chassis")
            self.assertEqual(result.returncode, 0)
            self.assertEqual(json.loads(Path(json.loads(result.stdout)["path"]).read_text())["domain"], "surface")
            self.assertNotEqual(execute("check", directory / ".." / "parts" / path.name).returncode, 0)
            link = directory.parent / "link"
            link.symlink_to(directory, target_is_directory=True)
            self.assertNotEqual(execute("init", "--slug", "fresh", "--category", "part", "--target-dir", link).returncode, 0)
            self.assertNotEqual(execute("check", link / path.name).returncode, 0)
            self.assertNotEqual(execute("init", "--slug", "../escape", "--category", "part").returncode, 0)


class BudgetExportTests(unittest.TestCase):
    def test_budget_sources_energy_moments_and_ports(self):
        rig = sample_rig(1)
        b = rig["budget"]
        self.assertEqual((b["empty_mass_g"], b["payload_mass_g"], b["total_mass_g"]), (680, 1017, 1697))
        self.assertAlmostEqual(b["thrust_to_weight"], 4200/1697)
        self.assertAlmostEqual(b["avionics_power_w"], 20.4)
        self.assertAlmostEqual(b["est_total_power_w"], 308.89)
        self.assertAlmostEqual(b["est_endurance_min"], 60*.8*133.2/308.89)
        self.assertEqual(b["port_usage"]["fc-core"]["uart"], {"used": 1, "limit": 4})
        self.assertEqual(b["thrust_center_xy_m"], [0, 0])
        self.assertLessEqual(b["cog_offset_xy_m"], b["cog_limit_m"])
        self.assertEqual(inspection(rig)["events"], [])
        rig["parts"][-1].update(mass_g=2000, capacity_wh=80, power_w=4)
        rig["parts"][-1]["mount_xyz_m"][0] = 1
        heavy = normalize_rig(rig)
        self.assertEqual(heavy["budget"]["payload_mass_g"], 2397)
        self.assertAlmostEqual(heavy["budget"]["avionics_power_w"], 24.4)
        self.assertEqual(heavy["budget"]["battery_capacity_wh"], 80)
        self.assertAlmostEqual(heavy["budget"]["cog_xyz_m"][0], (5.855 + 2000) / 3077)
        findings = {e["kind"]: e["severity"] for e in inspection(heavy)["events"]}
        self.assertEqual(findings, {"THRUST_SHORTFALL": "warn", "COG_IMBALANCE": "error"})
        rig["parts"][-1]["mass_g"] = 4000
        self.assertIn(("THRUST_SHORTFALL", "error"), [(e["kind"], e["severity"]) for e in inspection(rig)["events"]])

    def test_catalog_defaults_validation_and_scaled_thrust_center(self):
        from musubi_bench.catalog_loader import PHYSICAL, validate_manifest
        definitions = catalog()
        for group in ("chassis", "part"):
            for row in definitions[group + "_defs"].values():
                self.assertTrue(set(PHYSICAL[group]) <= row.keys())
                self.assertTrue(validate_manifest({k: v for k, v in row.items() if k not in PHYSICAL[group]}))
        for key, value in [("empty_mass_g", 0), ("max_thrust_g", -1), ("hover_power_w_per_kg", True),
                           ("cog_limit_m", float("nan")), ("mass_g", -1), ("power_w", True), ("capacity_wh", -1),
                           ("bus_kind", "wire"), ("ports_provided", {"usb": -1}), ("ports_provided", {"spi": True})]:
            group = "chassis" if key in PHYSICAL["chassis"] else "part"
            row = next(iter(definitions[group + "_defs"].values()))
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_manifest(row | {key: value})
        rig = normalize_rig(dict(name="Wing", chassis="vtol", chassis_span_m=3.6, parts=[part("box", "compute_box", [0,0,0])]))
        self.assertAlmostEqual(rig["budget"]["thrust_center_xy_m"][0], -.03)
        self.assertIsNone(rig["budget"]["est_endurance_min"])
        with self.assertRaises(ValueError):
            normalize_rig(rig | {"parts": [rig["parts"][0] | {"mass_g": True}]})

    def test_domain_category_defaults_and_instance_overrides(self):
        from musubi_bench.asset_builder import scaffold_source
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for folder, category, slug, domain in (("chassis", "chassis", "harbor", "surface"),
                                                   ("parts", "part", "probe", None)):
                path = root / "catalog" / folder
                path.mkdir(parents=True)
                (path / (slug + ".json")).write_text(scaffold_source(category, slug, domain))
            defs = catalog(root)
            self.assertEqual(defs["chassis_defs"]["harbor"]["empty_mass_g"], 4800)
            self.assertEqual(defs["part_defs"]["probe"]["mass_g"], 45)
            rig = normalize_rig(dict(name="Cast", chassis="harbor", parts=[
                part("probe", "probe", [1, 0, 0], mass_g=100, power_w=3, capacity_wh=20)]), root)
            self.assertEqual(rig["budget"]["total_mass_g"], 4900)
            self.assertEqual(rig["budget"]["battery_capacity_wh"], 20)
            self.assertAlmostEqual(rig["budget"]["cog_offset_xy_m"], 100 / 4900)

    def test_board_and_external_imu_and_depth_ceiling(self):
        rig = sample_rig(3)
        rig["parts"][0]["mount_rpy_deg"][0] = 180
        report = export_rig_config(rig)
        self.assertEqual(report["parameters"]["AHRS_ORIENTATION"], 8)
        self.assertEqual(report["parameters"]["INS_POS1_X"], .14)
        audit = audit_fc_params(rig, "AHRS_ORIENTATION 6\nINS_POS1_X 1")
        self.assertEqual([row["part_id"] for row in audit["findings"]], ["fc-core", "imu-nav"])
        self.assertIn("FLU vs FRD", audit_fc_params(sample_rig(1), "GPS1_POS_Z .135")["findings"][0]["detail"])
        sub = normalize_rig(dict(name="Depth", chassis="rov", parts=[part("box", "compute_box", [0, 0, 0])]))
        profile = export_rig_config(sub, "px4")
        self.assertTrue(profile["limitations"])
        self.assertNotIn("GF_MAX_VER_DIST", profile["parameters"])
        self.assertFalse(audit_fc_params(sub, profile["content"])["complete"])

    def test_physical_binding_schemes_and_gates(self):
        host = part("fc", "flight_controller", [0, 0, .2])
        children = [part("sensor" + str(i), "gnss", [i*.001, 0, .1], connected_to="fc", binding=b)
                    for i, b in enumerate(("serial://a", "uart://b", "vendor://c", "local://d", "unix://e",
                                            "smbus://f", "power://g", "can://h", "i2c://i", "spi://j", "usb://k"))]
        rig = normalize_rig(dict(name="Bus fixture", chassis="ugv", parts=[host, *children]))
        usage = rig["budget"]["port_usage"]["fc"]
        self.assertEqual({k: v["used"] for k, v in usage.items()}, dict(uart=3, can=1, spi=1, i2c=1, power=2, usb=1))
        run = inspection(rig)
        self.assertEqual([(e["kind"], e["part_id"]) for e in run["events"]], [("PORT_EXHAUSTED", "fc")])
        checks = run["pre_arm"]["checks"]
        self.assertEqual([c["id"] for c in checks], ["clearance", "balance", "ports", "fc_sync", "stream"])
        self.assertEqual((checks[2]["status"], run["pre_arm"]["status"]), ("fail", "NO_GO"))
        self.assertIsNone(rig["budget"]["thrust_to_weight"])
        self.assertEqual(inspection(sample_rig(1))["pre_arm"]["status"], "PROPS_OFF_CHECK_NEEDED")
        from musubi_bench.spatial import recorded
        pose = dict(t_s=0, real_xyz_m=[0, 0, 0], ghost_xyz_m=[0, 0, 0])
        self.assertEqual(recorded("Trial", sample_rig(1), [pose])["pre_arm"]["status"], "READY")
        self.assertEqual(recorded("Trial", sample_rig(1), [pose | {"part_statuses": {"fc-core": "error"}}])["pre_arm"]["status"], "NO_GO")

    def test_frd_axes_rotations_and_urdf(self):
        from xml.etree import ElementTree as ET
        rig = sample_rig(1)
        fc = rig["parts"][0]
        for rpy, code in [([0,0,0],0), ([0,0,90],6), ([0,0,-90],2), ([0,0,270],2),
                          ([0,0,180],4), ([0,0,-180],4), ([180,0,0],8)]:
            fc["mount_rpy_deg"] = rpy
            self.assertEqual(export_rig_config(rig)["parameters"]["AHRS_ORIENTATION"], code)
            self.assertEqual(export_rig_config(rig, "px4")["parameters"]["SENS_BOARD_ROT"], code)
        fc["mount_rpy_deg"] = [3,4,5]
        with self.assertRaises(ValueError):
            export_rig_config(rig)
        fc["mount_rpy_deg"] = [0,0,0]
        rig["parts"].append(part("eye", "optical_flow", [.1,.2,-.3], connected_to="fc-core"))
        rig = normalize_rig(rig)
        ap = export_rig_config(rig)["parameters"]
        px = export_rig_config(rig, "px4")["parameters"]
        for prefix in ("RNGFND1_POS", "FLOW_POS"):
            self.assertEqual([ap[prefix+"_"+k] for k in "XYZ"], [.1,-.2,.3])
        self.assertEqual([ap[k] for k in ("GPS_POS1_Y","GPS_POS2_Y","GPS_POS1_Z","INS_POS1_Z")], [-.052,.052,-.135,-.02])
        self.assertEqual([px[k] for k in ("EKF2_GPS_POS_Y","EKF2_IMU_POS_Z","EKF2_OF_POS_Z")], [-.052,-.02,.3])
        self.assertEqual([px[k] for k in ("GF_MAX_VER_DIST","GF_MAX_HOR_DIST")], [22,15])
        robot = ET.fromstring(export_rig_config(rig, "ros2_urdf")["content"])
        self.assertEqual(len(robot.findall("joint")), len(rig["parts"]))
        inertial = robot.find("link[@name='base_link']/inertial")
        self.assertAlmostEqual(float(inertial.find("mass").get("value")), rig["budget"]["total_mass_g"]/1000)
        for value, expected in zip(inertial.find("origin").get("xyz").split(), rig["budget"]["cog_xyz_m"]):
            self.assertAlmostEqual(float(value), expected)
        self.assertGreater(float(inertial.find("inertia").get("izz")), 0)
        eye = robot.find("joint[@name='mount_eye']/origin")
        self.assertEqual(list(map(float, eye.get("xyz").split())), [.1,.2,-.3])
        cam = robot.find("joint[@name='mount_cam-front']/origin")
        self.assertAlmostEqual(float(cam.get("rpy").split()[1]), math.pi/6)

    def test_audit_formats_attribution_and_tolerances(self):
        rig = sample_rig(1)
        for stack in ("ardupilot", "px4"):
            output = export_rig_config(rig, stack)
            audit = audit_fc_params(rig, output["content"])
            self.assertTrue(audit["passed"] and audit["complete"])
            self.assertEqual(audit["checked_count"], len(output["parameters"]))
        audit = audit_fc_params(rig, "AHRS_ORIENTATION 6 # board\nGPS_POS2_Y,-0.052\nFENCE_ALT_MAX,23\nFENCE_ENABLE,0")
        self.assertEqual([(f["kind"], f["part_id"]) for f in audit["findings"]],
                         [("PARAM_ORIENTATION_MISMATCH","fc-core"), ("PARAM_LEVER_ARM_MISMATCH","gnss-right"),
                          ("PARAM_FENCE_MISMATCH","fc-core"), ("PARAM_FENCE_MISMATCH","fc-core")])
        self.assertIn("FLU vs FRD sign flip", audit["findings"][1]["detail"])
        self.assertTrue(audit_fc_params(rig, "GPS_POS1_Y -0.022\nFENCE_ALT_MAX 22.5")["passed"])
        self.assertFalse(audit_fc_params(rig, "1\t1\tGF_MAX_VER_DIST\t0\t9")["passed"])
        self.assertFalse(audit_fc_params(rig, "GPS1_TYPE,0")["passed"])
        for text in ("", "SENS_BOARD_ROT nan", "bad row with extras", "FENCE_ENABLE 0\nFENCE_ENABLE 1"):
            with self.assertRaises(ValueError):
                audit_fc_params(rig, text)


def mav_capture(rows):
    from musubi_bench.log_samples import crc16
    result = bytearray()
    seq = {}
    for stamp, system, msgid, payload in rows:
        packet = bytearray(tlog_frame(msgid, seq.get(system, 0), int(stamp*1e6), payload))
        seq[system] = seq.get(system, 0) + 1
        packet[11] = system
        packet[-2:] = struct.pack("<H", crc16(packet[9:-2], MESSAGES[msgid][2]))
        result.extend(packet)
    return bytes(result)


def dataflash(defs, rows):
    out = bytearray()
    sync = bytes.fromhex("a395")
    for i, (name, fmt, wire, labels) in enumerate(defs, 1):
        out.extend(sync + bytes([128]) + struct.pack("<BB4s16s64s", i, 3+struct.calcsize("<"+wire),
                                                     name.encode(), fmt.encode(), labels.encode()))
    for i, values in rows:
        out.extend(sync + bytes([i]) + struct.pack("<"+defs[i-1][2], *values))
    return bytes(out)


def px_log(topics, rows):
    def record(tag, payload):
        return struct.pack("<Hc", len(payload), tag) + payload
    out = bytearray(b"ULog\x01\x12\x35\x01" + bytes(8))
    for i, (topic, fields, _) in enumerate(topics):
        out.extend(record(b"F", (topic+":uint64_t timestamp;"+fields).encode()))
        out.extend(record(b"A", struct.pack("<BH", 0, i)+topic.encode()))
    for i, values in rows:
        out.extend(record(b"D", struct.pack("<HQ"+topics[i][2], i, *values)))
    return bytes(out)


class CaptureV3Tests(unittest.TestCase):
    def test_tlog_setpoint_frame_mask_subsystems_and_active_cage(self):
        local = struct.pack("<I6f", 0, 8,12,-4,0,0,0)
        def target(east, frame_id=1, mask=0):
            return struct.pack("<I11fHB", 0, 8,east,-5,*([0]*8), mask,frame_id)
        battery = bytearray(31)
        struct.pack_into("<H",battery,14,9900)
        battery[30] = 11
        rows = [(0,1,85,target(111,8)), (0,1,85,target(222,1,7)), (0,1,32,local),
                (0,1,85,target(13)), (.2,1,241,struct.pack("<Q3f3I", 0,32,0,0,0,0,0)),
                (.3,1,1,battery), (.4,1,253,struct.pack("<B50s",2,b"EKF warning")),
                (.6,2,253,struct.pack("<B50s",2,b"Another system")),
                (1,1,85,target(17)), (1,1,32,local)]
        data = mav_capture(rows)
        report = inspect_log(data)
        self.assertEqual(report["secondary_positions"], [(0,13,8,5), (1,17,8,5)])
        self.assertEqual(report["secondary_frame"], "local_enu")
        self.assertEqual(len(report["subsystem_events"]),3)
        rig = sample_rig(1)
        rig["parts"].append(part("imu", "imu", [0,0,.04], connected_to="fc-core"))
        run = log_run(data, "flight.tlog", rig)
        self.assertEqual(run["comparison"]["mode"], "command_vs_estimate")
        mid = next(f for f in run["frames"] if f["t_s"] == .4)
        self.assertEqual(mid["ghost_xyz_m"], [2.6,0,1])
        targets = {e["kind"]: e["part_id"] for e in run["events"]}
        self.assertEqual(targets, dict(HIGH_VIBRATION="imu", BATTERY_SAG="battery",
                                      FC_STATUSTEXT="fc-core", SAFETY_CAGE_BLOCK=None))
        self.assertEqual(rig["parts"][0]["status"], "ok")
        self.assertFalse(log_run(data,"flight.tlog")["comparison"]["has_secondary"])

    def test_tlog_comparison_overlap_and_source_identity(self):
        def local(x):
            return struct.pack("<I6f",0,x,0,0,0,0,0)
        target = struct.pack("<I11fHB",0,1,0,0,*([0]*8),0,1)
        rig = sample_rig(1)
        rig["safety_cage"]["max_speed_mps"] = 1
        rows = [(0,1,32,local(0)), (1,1,85,target), (2,1,85,target), (3,1,32,local(0))]
        data = mav_capture(rows)
        run = log_run(data, "local.tlog",rig)
        self.assertFalse(any(e["kind"] == "SAFETY_CAGE_BLOCK" for e in run["events"]))
        self.assertEqual(run["summary"]["max_divergence_m"], 1)
        rows[-1] = (3,1,32,local(9))
        run = log_run(mav_capture(rows), "moving.tlog", rig)
        self.assertTrue(any("speed limit" in e["detail"] for e in run["events"]))
        fused = struct.pack("<IiiiihhhH",0,100,200,3000,0,0,0,0,0)
        gps = struct.pack("<QiiiHHHHBB",0,100,200,5000,0,0,0,0,3,12)
        rows = [(t,g,msg,p) for t in (0,1,2) for g,msg,p in [(1,24,gps),(1,33,fused)]]
        rows += [(3,1,32,local(0)), (4,1,85,target)]
        run = log_run(mav_capture(rows), "paired.tlog",rig)
        self.assertEqual(run["comparison"]["mode"], "sensor_cross_check")
        self.assertEqual(run["summary"]["max_divergence_m"],2)
        split = mav_capture([(0,1,33,fused),(1,2,24,gps),(2,2,24,gps)])
        self.assertFalse(inspect_log(split)["secondary_positions"])
        corrupt = bytearray(mav_capture([(0,2,24,gps)]))
        corrupt[-1] ^= 255
        data = mav_capture([(0,1,32,local(0))])+corrupt
        self.assertIn("CRC_MISMATCH", [e["kind"] for e in inspect_log(data)["anomalies"]])
        self.assertFalse(log_run(data, "mixed.tlog",rig)["events"])

    def test_dataflash_pairs_instances_climb_and_subsystems(self):
        defs = [("GPS","QBLLf","QBiif","TimeUS,I,Lat,Lng,Alt"), ("POS","QLLf","Qiif","TimeUS,Lat,Lng,Alt"),
                ("CTUN","Qff","Qff","TimeUS,Alt,DAlt"), ("VIBE","QfffI","QfffI","TimeUS,VibeX,VibeY,VibeZ,Clip0"),
                ("BAT","Qff","Qff","TimeUS,Volt,VoltR"), ("MSG","QZ","Q64s","TimeUS,Message"),
                ("GPS2","QLLf","Qiif","TimeUS,Lat,Lng,Alt")]
        raw = [(1,(t,0,0,t//1000,12.)) for t in (0,1000000)]
        pos = [(2,(t,0,t//1000,10.)) for t in (0,1000000)]
        second = [(1,(t,1,0,t//1000,14.)) for t in (0,1000000)]
        for additions, delta in [(pos,2), (second,2), ([(7,(t,0,t//1000,17.)) for t in (0,1000000)],5)]:
            r = log_run(dataflash(defs,raw+additions),"pair.bin",sample_rig(1))
            self.assertEqual(r["comparison"]["mode"], "sensor_cross_check")
            self.assertEqual(r["summary"]["max_divergence_m"],delta)
        rows = raw + [(3,(0,4.,5.)),(3,(1000000,5.,9.)),(4,(100000,0.,0.,0.,1)),
                      (5,(200000,12.,12.)),(5,(400000,9.,9.)),(6,(500000,b"PreArm check"))]
        report = inspect_log(dataflash(defs, rows))
        self.assertEqual(report["comparison_hint"]["secondary_short"], "Desired Climb (CTUN.DAlt)")
        self.assertEqual({e["kind"] for e in report["subsystem_events"]},
                         {"HIGH_VIBRATION","BATTERY_SAG","FC_STATUSTEXT"})
        r = log_run(dataflash(defs,rows),"climb.bin",sample_rig(1))
        self.assertEqual(r["summary"]["max_divergence_m"],4)
        self.assertEqual(r["frames"][-1]["ghost_xyz_m"][:2], r["frames"][-1]["real_xyz_m"][:2])

    def test_ulog_local_target_types_gps_and_battery(self):
        for topic, fmt in [("vehicle_local_position_setpoint","float x;float y;float z;"),
                           ("trajectory_setpoint","float[3] position;")]:
            topics = [("vehicle_local_position","float x;float y;float z;","3f"),(topic,fmt,"3f"),
                      ("battery_status","uint8_t warning;","B")]
            rows = [(j,(t,*xyz)) for t in (0,1000000) for j, xyz in [(0,(1,2,-3)),(1,(1,4,-3))]]
            report = inspect_log(px_log(topics,rows + [(2,(500000,2))]))
            self.assertEqual(report["secondary_positions"][-1], (1,4,1,3))
            self.assertEqual(report["subsystem_events"][0]["target_role"], "battery")
        for gps in ("vehicle_gps_position","sensor_gps"):
            topics = [(gps,"int32_t lat;int32_t lon;int32_t alt;uint8_t fix_type;","iiiB"),
                      ("vehicle_global_position","double lat;double lon;float alt;","ddf")]
            rows = [(j,(t,*xyz)) for t in (0,1000000) for j,xyz in [(0,(0,0,23000,3)),(1,(0.,0.,20.))]]
            r = log_run(px_log(topics,rows),"gps.ulg",sample_rig(1))
            self.assertEqual(r["comparison"]["mode"], "sensor_cross_check")
            self.assertEqual(r["summary"]["max_divergence_m"],3)

    def test_bounded_messages_retain_critical_status_and_count(self):
        rows = [(0, 1, 32, bytes(28))]
        rows.extend((i / 1000, 1, 1, bytes(31)) for i in range(1025))
        rows.append((1.1, 1, 253, struct.pack("<B50s", 2, b"Critical controller fault")))
        report = inspect_log(mav_capture(rows))
        self.assertEqual(report["subsystem_events"][-1]["detail"], "Critical controller fault")
        self.assertEqual(report["summary"]["subsystem_events_omitted"], 513)

    def test_secondary_receiver_fix_loss_and_standalone_legacy_stream(self):
        defs = [("GPS2", "QBLLf", "QBiif", "TimeUS,Status,Lat,Lng,Alt"),
                ("POS", "QLLf", "Qiif", "TimeUS,Lat,Lng,Alt")]
        rows = [(1, (0, 3, 0, 0, 10)), (2, (0, 0, 0, 15)), (1, (500000, 1, 0, 0, 0)),
                (1, (1000000, 3, 0, 0, 11)), (2, (1000000, 0, 0, 18))]
        data = dataflash(defs, rows)
        standalone = log_run(data, "dual.bin")
        self.assertEqual(standalone["frames"][-1]["real_xyz_m"][2], 1)
        bound = log_run(data, "dual.bin", sample_rig(1))
        self.assertEqual(bound["frames"][-1]["real_xyz_m"][2], 3)
        loss = next(e for e in bound["events"] if e["kind"] == "GNSS_FIX_LOSS")
        self.assertEqual(loss["part_id"], "gnss-right")

    def test_adapter_and_domain_fallback(self):
        rig = sample_rig(1)
        run = log_run(sample_bytes("unknown_custom_uart"),"sensor.raw",rig)
        self.assertEqual((run["verdict"], run["events"][0]["part_id"]),("ADAPTER_NEEDED","capture"))
        data = b'{"source":"gnss","lat_deg":1,"lon_deg":2,"alt_m":3}'
        self.assertEqual(log_run(data,"fix.jsonl",rig)["rig"]["rig_id"],rig["rig_id"])
        self.assertEqual(log_run(sample_bytes("ocean_argo_cast"),"section.nc",rig)["rig"]["authored_by"],"log")


class StoreV3Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StudioStore(tmp.name)

    def test_lineage_archive_diff_and_concurrent_composition(self):
        self.assertEqual(self.store.state()["revision"], 4)
        one = self.store.compose(sample_rig(3))
        parent = self.store.get(one["run_id"])["rig"]
        self.assertEqual(parent["revision_num"], 2)
        edited = json.loads(json.dumps(parent))
        edited["parts"][2]["mount_rpy_deg"][2] = 0
        edited["parts"][2]["mount_xyz_m"][0] += .01
        two = self.store.compose(edited)
        self.assertNotEqual(one["rig_id"], two["rig_id"])
        self.assertEqual((two["revision_num"], two["parent_rig_id"]), (3, one["rig_id"]))
        self.assertEqual(json.loads(self.store.rig_path(one["rig_id"]).read_text()), parent)
        report = self.store.inspect()
        diff = report["iteration_diff"]
        self.assertEqual(diff["from_run_id"], one["run_id"])
        self.assertEqual(report["rig_diff"], diff["rig_changes"])
        self.assertTrue(any("rotated yaw" in change for change in diff["rig_changes"]))
        self.assertTrue(any("moved" in change for change in diff["rig_changes"]))
        self.assertIn("## Iteration diff", report["agent_brief"])
        self.store.select(two["run_id"], sample_id(2))
        self.assertEqual(self.store.state()["active_run"]["iteration_diff"]["outcome_changes"]["from_safety_blocks"], 1)
        with ThreadPoolExecutor(3) as pool:
            results = list(pool.map(self.store.compose, [edited]*3))
        self.assertEqual(sorted(r["revision_num"] for r in results), [4,5,6])
        self.assertEqual(self.store.state()["revision"], 10)

    def test_note_concurrency_recovery_and_live_preservation(self):
        rid = sample_id(1)
        with ThreadPoolExecutor(4) as pool:
            notes = list(pool.map(lambda i: self.store.add_note(rid, f"Observation {i}", i/5, "fc-core"), range(8)))
        self.assertEqual(len({n["note_id"] for n in notes}),8)
        self.assertTrue(all(n["author"] == "builder" and n["created_at_ms"] > 0 for n in notes))
        self.assertEqual(self.store.state()["active_run_id"],sample_id(2))
        before = self.store.state()["revision"]
        for args in [("",0,None), ("  ",0,None), ("x"*1025,0,None), ("ok",-1,None), ("ok",0,"missing"),
                     ("/"+"home/example_builder/private",0,None)]:
            with self.assertRaises(ValueError):
                self.store.add_note(rid,*args)
        self.assertEqual(self.store.state()["revision"],before)
        run = self.store.get(rid)
        run["field_notes"] = []
        self.store.save(run,activate=False)
        self.assertEqual(len(self.store.inspect(rid)["field_notes"]),8)
        original = os.replace
        def interrupted(src,dst):
            if Path(dst) == self.store.index:
                raise OSError("interrupted")
            original(src,dst)
        with patch("musubi_bench.studio_store.os.replace",side_effect=interrupted), self.assertRaises(OSError):
            self.store.add_note(rid,"Retest passed")
        reopened = StudioStore(self.store.root)
        report = reopened.inspect(rid)
        self.assertEqual(len(report["field_notes"]),9)
        self.assertIn("## Builder field notes",report["agent_brief"])
        self.assertIn("Retest passed",report["agent_brief"])
        self.assertEqual(reopened.state()["revision"],before+2)

    def test_interrupted_archive_recovers_revision_and_parent(self):
        original = os.replace
        def interrupted(src, dst):
            if Path(dst).parent == self.store.rig_dir:
                raise OSError("archive interrupted")
            original(src, dst)
        with patch("musubi_bench.studio_store.os.replace", side_effect=interrupted), self.assertRaises(OSError):
            self.store.compose(sample_rig(1))
        state = StudioStore(self.store.root).state()
        self.assertEqual(state["revision"], 5)
        rig = state["active_run"]["rig"]
        self.assertEqual(json.loads(self.store.rig_path(rig["rig_id"]).read_bytes()), rig)
        self.assertEqual(rig["parent_rig_id"], "survey-2")
        self.assertEqual(state["active_run"]["iteration_diff"]["from_run_id"], sample_id(2))

    def test_v2_state_reads_through_v3(self):
        path = self.store.path(sample_id(1))
        row = json.loads(path.read_bytes())
        for key in ("budget","revision_num","parent_rig_id"):
            del row["rig"][key]
        for key in ("field_notes","pre_arm"):
            del row[key]
        path.write_text(json.dumps(row))
        upgraded = self.store.inspect(sample_id(1))
        self.assertEqual(upgraded["rig"]["revision_num"],1)
        self.assertEqual(upgraded["field_notes"],[])
        self.assertEqual(upgraded["pre_arm"]["status"],"READY")
        self.assertEqual(self.store.state()["revision"],4)

    def test_http_export_audit_note_and_log_binding(self):
        engine = Studio(self.store.root)
        self.addCleanup(engine.close)
        def call(method,route,*args):
            return request(engine,method,"/api/v1/"+route,*args)
        def post(route,payload):
            status,_,obj = call("POST",route,payload)
            self.assertEqual(status,200,obj)
            return obj
        exported = call("GET","rig-export?target=px4&run_id="+sample_id(1))[2]
        self.assertEqual(exported["filename"],"quadrotor-rev1.params")
        self.assertEqual(call("GET","rig-export?target=no")[0],400)
        self.assertEqual(call("GET","rig-export?target=px4&target=px4")[0],400)
        self.assertEqual(call("POST","param-audit",dict(param_text="bad"))[0],400)
        audit = post("param-audit",dict(param_text=exported["content"],run_id=sample_id(1),record_run=False))
        self.assertTrue(audit["passed"])
        self.assertEqual(self.store.state()["revision"],4)
        run = post("param-audit",dict(param_text="GPS_POS1_Z .135",run_id=sample_id(1)))["active_run"]
        self.assertEqual(run["pre_arm"]["status"],"NO_GO")
        self.assertEqual(next(c for c in run["pre_arm"]["checks"] if c["id"] == "fc_sync")["status"],"fail")
        noted = post("runs/note",dict(run_id=run["run_id"],t_s=.5,text="Mast checked",part_id="gnss-left"))
        self.assertEqual(noted["active_run"]["field_notes"][0]["text"],"Mast checked")
        custom = self.store.compose(sample_rig(1))
        path = b'{"source":"gps","lat_deg":0,"lon_deg":0,"alt_m":0}'
        payload = dict(filename="track.jsonl",content_base64=base64.b64encode(path).decode())
        bound = post("log-drop",payload | {"baseline_run_id":sample_id(1)})["active_run"]
        self.assertEqual(bound["rig"]["rig_id"], custom["rig_id"])
        self.assertEqual(bound["iteration_diff"]["from_run_id"],sample_id(1))
        self.assertEqual(post("log-drop",payload | {"bind_rig":False})["active_run"]["rig"]["authored_by"],"log")
        headers = {"Content-Type":"application/octet-stream","X-Filename":"track.jsonl","X-Bind-Rig":"1"}
        self.assertEqual(call("POST","log-drop",path,headers)[2]["active_run"]["rig"]["rig_id"], custom["rig_id"])
        self.assertEqual(call("POST","log-drop",path,headers | {"X-Bind-Rig":"yes"})[0],400)
        post("runs/select",dict(run_id=sample_id(1)))
        for name in ("saved.param","saved.params"):
            text = self.store.export("px4" if name.endswith("params") else "ardupilot",sample_id(1))["content"]
            obj = call("POST","log-drop",text.encode(),headers | {"X-Filename":name})[2]
            self.assertTrue(obj["active_run"]["param_audit"]["passed"])
            self.assertEqual(obj["active_run"]["rig"]["rig_id"],"survey-1")
            self.assertEqual(obj["active_run"]["pre_arm"]["checks"][3]["status"],"pass")
        post("log-sample",dict(id="unknown_custom_uart"))
        self.assertEqual(call("GET","agent-brief?part_id=capture&event_id=ev-1")[0],200)


class PublicSurfaceTests(unittest.TestCase):
    def test_public_files_and_workflow_disclosure_scan(self):
        paths = [ROOT / "docs/musubi-bench.md", ROOT / "scripts/musubi_uxv_asset.py",
                 ROOT / "docs/build-a-uxv-asset.md", ROOT / "docs/mcp-server.md",
                 ROOT / "python/pyproject.toml"]
        for dirname in ("python/musubi_bench", "python/musubi_mcp", "tests/bench"):
            paths += [
                p
                for p in (ROOT / dirname).rglob("*")
                if (p.is_file() or p.is_symlink()) and "__pycache__" not in p.parts
            ]
        from musubi_bench.catalog_loader import PRIVATE
        prefixes = re.compile(rb"(?:EC-[0-9]{3}|UN-[0-9]{3}|CAP-[0-9]+|AUD2-[0-9]+|ADR-[0-9]+|SFA-[0-9]+|DR-[0-9]+|WP-[0-9A-Za-z]+|MUS-UX-[0-9]+)")
        for p in paths:
            self.assertFalse(p.is_symlink(), p.name)
            data = os.fsencode(p.relative_to(ROOT)) + b"\n" + p.read_bytes()
            self.assertIsNone(prefixes.search(data), p.name)
            folded = data.lower()
            if p.name != "test_musubi_bench.py":
                self.assertIsNone(PRIVATE.search(data.decode("utf-8", errors="replace")), p.name)
            self.assertIsNone(re.search(rb"(?:https?:)?//(?:cdn|unpkg[.]|[^/\s]*[.]cdn[.]|(?:[^/\s]+[.])?jsdelivr[.]net)", folded), p.name)
        ci = next(
            p for p in sorted(ROOT.rglob("ci.yml"))
            if ".git" not in p.parts and "The public tree passes the disclosure seed scan" in p.read_text()
        )
        workflow = ci.read_text().split("The public tree passes the disclosure seed scan", 1)[1]
        program = textwrap.dedent(workflow.split("|| status=$?\n", 1)[1].split("\n          PYTHON", 1)[0])
        # An isolated index lets the original CI scanner include newly authored files.
        with tempfile.TemporaryDirectory() as tmp:
            for path in paths:
                dest = Path(tmp) / path.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, dest)
            subprocess.run(["git", "init", "-q"], cwd=tmp, check=True)
            subprocess.run(["git", "add", "--force", "."], cwd=tmp, check=True)
            subprocess.run([sys.executable, "-"], cwd=tmp, input=program.encode(), check=True)


if __name__ == "__main__":
    unittest.main()
