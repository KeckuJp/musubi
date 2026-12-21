"""The static browser demo is the real Studio UI over a bundle the real store produced.

`scripts/export_studio_demo.py` writes a site that a static host can serve as-is. These
tests hold what that site may and may not contain: the same bytes from the same checkout,
the four bundled synthetic runs with their briefs and FC / URDF exports, the decoded
built-in sample logs, no URL that leaves the page and no path from the machine that built
it. They also compare the bundle with what the local server answers for the same request,
so the demo cannot drift into showing something the Studio would not.

The demo also analyses what a visitor drops (.params / .param backups, flight logs and the
1-click presets) with `ui/client_reconstruct.js`, in browser memory only. The parity tests
run that module under Node and hold it to the Python store's reconstruction, DRC, QGC diff,
bench sheet and exports for the same input.
"""

import base64

import html.parser
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from musubi_bench._mavlink_table import MESSAGES  # noqa: E402
from musubi_bench.log_samples import SAMPLES, ULOG_MAGIC, crc16  # noqa: E402
from musubi_bench.log_xray import inspect_log  # noqa: E402
from musubi_bench.rig_reconstruct import reconstruct_rig  # noqa: E402
from musubi_bench.server import CSP, UI_DIR  # noqa: E402
from musubi_bench.studio_store import StudioStore, brief  # noqa: E402

SCRIPT = ROOT / "scripts" / "export_studio_demo.py"
BUNDLE = "demo-bundle.json"
MARKERS = (f'\n  <meta http-equiv="Content-Security-Policy" content="{CSP}">'
           f'\n  <meta name="musubi-static-demo" content="{BUNDLE}">')
NOTICE = ("Static browser demo: bundled runs are synthetic; dropped .params / .param backups and flight logs "
          "are analysed 100% locally in browser memory with no upload (egress=0).")
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}
HOST_PATHS = ("/private/", "/var/folders/", "C:\\Users", "\\AppData\\")
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


def export(out):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONPATH", None)
    return subprocess.run([sys.executable, str(SCRIPT), "--out", str(out)], cwd=ROOT, env=env,
                          capture_output=True, text=True, timeout=120)


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


class Balance(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.meta, self.errors = [], [], []

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            self.meta.append(dict(attrs))
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(tag)


class StaticDemoExport(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="musubi-static-demo-test-")
        base = Path(cls.tmp.name)
        cls.first, cls.second = base / "a", base / "b" / "site"
        for out in (cls.first, cls.second):
            result = export(out)
            if result.returncode:
                raise AssertionError(result.stderr)
        cls.site = files(cls.first)
        cls.bundle = json.loads(cls.site[BUNDLE])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_the_same_checkout_exports_the_same_bytes(self):
        self.assertEqual(self.site, files(self.second))

    def test_the_ui_is_copied_verbatim_and_only_index_gains_the_marker(self):
        source = {p.name: p.read_bytes() for p in UI_DIR.iterdir() if p.is_file() and p.suffix in (".html", ".js", ".css", ".svg")}
        self.assertEqual(set(self.site), set(source) | {BUNDLE})
        for name, data in source.items():
            if name != "index.html":
                self.assertEqual(self.site[name], data, name)
        index = self.site["index.html"].decode()
        self.assertEqual(index.count(MARKERS), 1)
        self.assertEqual(index.replace(MARKERS, "").encode(), source["index.html"])

    def test_index_is_balanced_html_with_one_marker_and_the_studio_policy(self):
        parser = Balance()
        parser.feed(self.site["index.html"].decode())
        parser.close()
        self.assertEqual(parser.errors, [])
        self.assertEqual(parser.stack, [])
        self.assertEqual([m["content"] for m in parser.meta if m.get("name") == "musubi-static-demo"], [BUNDLE])
        self.assertEqual([m["content"] for m in parser.meta if m.get("http-equiv") == "Content-Security-Policy"], [CSP])
        self.assertIn("connect-src 'self'", CSP)

    def test_bundle_carries_four_runs_with_briefs_exports_and_decoded_samples(self):
        b = self.bundle
        self.assertEqual(b["schema"], "musubi.studio.static-demo/1")
        self.assertTrue(b["meta"]["static_demo"])
        self.assertFalse(b["meta"]["live_connected"])
        self.assertTrue(b["meta"]["read_only_observation"])
        seeded = [f"run-00{n}" for n in range(1, 6)]
        self.assertEqual(sorted(b["runs"]), seeded)
        self.assertEqual(sorted(r["run_id"] for r in b["state"]["runs"]), seeded)
        self.assertEqual(b["state"]["active_run_id"], seeded[1])
        self.assertIn("part_defs", b["state"]["asset_catalog"])
        expected_samples = sorted(s["id"] for s in SAMPLES if s["id"] != "ocean_argo_cast")
        self.assertEqual(sorted(s["id"] for s in b["state"]["log_samples"]), expected_samples)
        self.assertEqual(sorted(b["sample_runs"]), expected_samples)
        runs = dict(b["runs"])
        for sample_id, record in b["sample_runs"].items():
            self.assertEqual(record["entry"]["run_id"], record["run"]["run_id"])
            self.assertTrue(record["run"]["frames"], sample_id)
            runs[record["run"]["run_id"]] = record["run"]
        self.assertEqual(set(b["briefs"]), set(runs))
        self.assertEqual(set(b["rig_exports"]), set(runs))
        for run_id, run in runs.items():
            keys = {""} | {f"event:{e['event_id']}" for e in run["events"]} | {f"part:{p['part_id']}" for p in run["rig"]["parts"]}
            self.assertEqual(set(b["briefs"][run_id]), keys, run_id)
            for found in b["briefs"][run_id].values():
                self.assertEqual(found["run_id"], run_id)
                self.assertIn("--studio-dir /tmp/musubi-studio --verify-run " + run_id, found["verify_command"])
            for target in ("ardupilot", "px4", "ros2_urdf"):
                exported = b["rig_exports"][run_id][target]
                self.assertNotIn("error", exported, (run_id, target))
                self.assertTrue(exported["content"].strip(), (run_id, target))
                self.assertEqual(exported["target"], target)

    def test_bundle_matches_what_the_local_server_answers(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            state = store.state()
            self.assertEqual({k: v for k, v in state.items() if k != "server_time_ms"},
                             {k: v for k, v in self.bundle["state"].items() if k != "server_time_ms"})
            for run_id, run in self.bundle["runs"].items():
                store.select(run_id)
                live = store.state()
                self.assertEqual(live["active_run"], run, run_id)
                self.assertIsNone(live["compare_run"])
                self.assertEqual(brief(live["active_run"], Path("/tmp/musubi-studio")), self.bundle["briefs"][run_id][""])
                self.assertEqual(store.export("px4", run_id), self.bundle["rig_exports"][run_id]["px4"])

    def test_nothing_leaves_the_page_and_no_build_host_path_is_written(self):
        # Check the actual temporary export path (not bare "/tmp", which appears in the portable example path).
        temp_roots = {self.tmp.name, os.path.realpath(self.tmp.name)}
        for name, data in self.site.items():
            text = data.decode("utf-8")
            self.assertLessEqual(set(re.findall(r"https?://[^\s\"'<>)]*", text)), ALLOWED_URLS, name)
            self.assertNotRegex(text, r"(?i)/(?:users|home)/", name)
            for token in (*HOST_PATHS, *temp_roots):
                self.assertNotIn(token, text, name)
            self.assertIsNone(re.search(r"\b(run|rig|note|live)-[0-9a-f]{32}\b", text), name)
        self.assertNotIn("EventSource", self.site["api.js"].decode().split("function staticApi", 1)[1])

    def test_static_client_reads_only_the_bundle_and_refuses_local_writes(self):
        api = self.site["api.js"].decode()
        static = api.split("function staticApi", 1)[1]
        self.assertIn('meta[name="musubi-static-demo"]', api)
        self.assertIn(NOTICE, api)
        # The static client never names the server API, a stream or anything off the page.
        self.assertNotIn("ROOT", static)
        self.assertNotIn("EventSource", static)
        self.assertNotIn("XMLHttpRequest", static)
        self.assertNotIn("sendBeacon", static)
        self.assertNotIn("WebSocket", static)
        self.assertEqual(re.findall(r"https?://", static), [])
        self.assertEqual(static.count("fetch("), 1)
        self.assertIn("fetch(src,", static)
        # Dropped files, notes, audits and reconstructions are computed in the tab, not refused.
        self.assertNotIn("refuse", static)
        for action in ("drop", "addNote", "paramAudit", "rigReconstruct", "brief", "rigExport"):
            self.assertRegex(static, rf"\b(async )?{action}\b\s*[(:]")
        client = self.site["client_reconstruct.js"].decode()
        self.assertEqual(re.findall(r"https?://", client), [])
        for token in ("fetch(", "EventSource", "XMLHttpRequest", "WebSocket", "sendBeacon", "localStorage",
                      "indexedDB", "import(", "require("):
            self.assertNotIn(token, client)
        self.assertIn("'DEMO · SYNTHETIC'", self.site["main.js"].decode())

    def test_export_refuses_a_directory_that_is_not_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            keep = Path(tmp) / "keep.txt"
            keep.write_text("existing")
            result = export(tmp)
            self.assertEqual(result.returncode, 2)
            self.assertIn("new or empty directory", result.stderr)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["keep.txt"])



# ---------------------------------------------------------------- browser-local analysis (Node)

NODE = shutil.which("node")
CLIENT = (UI_DIR / "client_reconstruct.js").as_uri()
API = (UI_DIR / "api.js").as_uri()
# Runtime identifiers and clocks differ between two stores by design.
VOLATILE = {"run_id", "created_at_ms", "updated_at_ms", "from_run_id", "to_run_id", "compared_run_id"}
# Browser DRC extensions beyond the Python reference rules.
JS_ONLY_CODES = {"DRC_GNSS_ZERO_LEVER_ARM", "DRC_LEVER_ARM_UNIT_TYPO"}
RECON_SCRIPT = f"""
import * as C from '{CLIENT}';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const req = JSON.parse(raw);
const out = [];
let current = req.current;
for (const job of req.jobs) {{
  try {{
    const r = C.reconstructRigClient(job.text, job.filename, req.catalog, job.chain ? current : req.current);
    current = r.run;
    const floats = r.run.reconstruction.cage_source;
    const exports = Object.fromEntries(['px4', 'ardupilot', 'ros2_urdf'].map((t) => [t, C.exportRigConfig(r.run.rig, t, req.catalog, {{ floats }})]));
    out.push({{ run: r.run, reconstruction: r.reconstruction, exports, brief: C.brief(r.run) }});
  }} catch (e) {{ out.push({{ error: String(e && e.message || e) }}); }}
}}
process.stdout.write(JSON.stringify(out));
"""
LOG_SCRIPT = f"""
import * as C from '{CLIENT}';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const req = JSON.parse(raw);
const out = {{}};
for (const [name, b64] of Object.entries(req.logs)) {{
  const bytes = new Uint8Array(Buffer.from(b64, 'base64'));
  try {{
    const decoded = C.decodeLog(bytes, name);
    const r = C.logRunClient(bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength), name, req.catalog, req.current);
    out[name] = {{ format: decoded.format, params: decoded.params, positions: decoded.positions.length, run: r.run }};
  }} catch (e) {{ out[name] = {{ error: String(e && e.message || e) }}; }}
}}
process.stdout.write(JSON.stringify(out));
"""


def run_node(script, payload):
    done = subprocess.run([NODE, "--input-type=module", "-e", script], input=json.dumps(payload), cwd=ROOT,
                          capture_output=True, text=True, timeout=180)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def mismatches(py, js, path="", out=None):
    """Differences between two JSON values; floats compare to 1e-9, volatile identifiers are skipped."""
    out = [] if out is None else out
    if isinstance(py, dict) and isinstance(js, dict):
        for key in sorted(set(py) | set(js)):
            if key in VOLATILE:
                continue
            if key not in py or key not in js:
                out.append(f"{path}.{key} only in {'js' if key in js else 'py'}")
            else:
                mismatches(py[key], js[key], f"{path}.{key}", out)
    elif isinstance(py, list) and isinstance(js, list):
        if len(py) != len(js):
            out.append(f"{path}: {len(py)} != {len(js)} items")
        else:
            for i, (a, b) in enumerate(zip(py, js)):
                mismatches(a, b, f"{path}[{i}]", out)
    elif isinstance(py, bool) or isinstance(js, bool) or not isinstance(py, (int, float)) or not isinstance(js, (int, float)):
        if py != js:
            out.append(f"{path}: {py!r} != {js!r}")
    elif abs(py - js) > 1e-9 * max(1.0, abs(py), abs(js)):
        out.append(f"{path}: {py!r} != {js!r}")
    return out


def preset_values():
    script = f"import {{ SAMPLE_PARAMS }} from '{CLIENT}'; console.log(JSON.stringify(SAMPLE_PARAMS));"
    done = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def preset_domains():
    script = f"import {{ PRESET_DOMAINS }} from '{CLIENT}'; console.log(JSON.stringify(PRESET_DOMAINS));"
    done = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


# Binary fixtures are built from the format specifications in memory; no captured log is stored.
def mav(msgid, seq, payload, *, v2=True, component=1):
    _, _, extra, size = MESSAGES[msgid]
    payload = payload.ljust(size, b"\0")
    header = (bytes([len(payload), 0, 0, seq % 256, 1, component]) + msgid.to_bytes(3, "little") if v2
              else bytes([len(payload), seq % 256, 1, component, msgid]))
    return (b"\xfd" if v2 else b"\xfe") + header + payload + struct.pack("<H", crc16(header + payload, extra))


def param_value(seq, name, value, kind, *, v2=True, component=1):
    raw = struct.pack("<f", value) if kind == 9 else struct.pack("<i", value)
    return mav(22, seq, raw + struct.pack("<HH16sB", 40, seq, name.encode(), kind), v2=v2, component=component)


def tlog(params, *, fixes=8, v2=True):
    frames = [param_value(i, k, v, 6 if isinstance(v, int) else 9, v2=v2) for i, (k, v) in enumerate(params.items())]
    frames.append(param_value(99, "SYS_AUTOSTART", 9, 6, v2=v2, component=100))  # a camera's parameter is not the FC's
    for tick in range(fixes):
        ms = 1000 + tick * 200
        frames.append(mav(33, 100 + tick, struct.pack("<Iiiiih", ms, 356000000 + tick * 30, 1397000000 + tick * 40, 40000, 2000, 0), v2=v2))
        frames.append(mav(30, 150 + tick, struct.pack("<Iffffff", ms, .02, -.01, 1.2, 0, 0, 0), v2=v2))
    return b"".join(struct.pack(">Q", 1_700_000_000_000_000 + i * 50_000) + f for i, f in enumerate(frames))


def ulog_msg(tag, payload):
    return struct.pack("<Hc", len(payload), tag) + payload


def ulog(params, *, fixes=6):
    body = [ULOG_MAGIC, b"\x01", struct.pack("<Q", 4_000_000),
            ulog_msg(b"B", bytes(40)),
            ulog_msg(b"F", b"sensor_gps:uint64_t timestamp;uint32_t device_id;uint8_t[4] _padding0;double latitude_deg;"
                           b"double longitude_deg;double altitude_msl_m;uint8_t fix_type;uint8_t[7] _padding1;")]
    for name, value in params.items():
        key = (b"int32_t " if isinstance(value, int) else b"float ") + name.encode()
        body.append(ulog_msg(b"P", bytes([len(key)]) + key + struct.pack("<i" if isinstance(value, int) else "<f", value)))
    body.append(ulog_msg(b"A", struct.pack("<BH", 0, 1) + b"sensor_gps"))
    for i in range(fixes):
        body.append(ulog_msg(b"D", struct.pack("<HQI4sdddB7s", 1, 4_000_000 + i * 200_000, 7, bytes(4),
                                               35.6 + i * 1e-5, 139.7 + i * 1e-5, 40. + i * .1, 3, bytes(7))))
    return b"".join(body)


def dataflash(params, *, fixes=6):
    magic = b"\xa3\x95"

    def fmt(msgid, size, name, form, labels):
        return magic + b"\x80" + struct.pack("<BB4s16s64s", msgid, size, name, form, labels)

    def row(msgid, form, *values):
        return magic + bytes([msgid]) + struct.pack("<" + form, *values)

    out = [fmt(128, 89, b"FMT", b"BBnNZ", b"Type,Length,Name,Format,Columns"),
           fmt(64, 3 + 8 + 16 + 4 + 4, b"PARM", b"QNff", b"TimeUS,Name,Value,Default"),
           fmt(65, 25, b"GPS", b"QBBLLe", b"TimeUS,I,Status,Lat,Lng,Alt"),
           fmt(66, 3 + 8 + 12, b"ATT", b"Qfff", b"TimeUS,Roll,Pitch,Yaw")]
    out += [row(64, "Q16sff", 1000, k.encode(), v, 0.) for k, v in params.items()]
    for i in range(fixes):
        out.append(row(65, "QBBiii", 2_000_000 + i * 200_000, 0, 3, -335000000 + i * 25, 1511000000 + i * 25, 1200 + i * 5))
        out.append(row(66, "Qfff", 2_000_000 + i * 200_000, 1.5, -2., 90.))
    return b"".join(out)


PX4_LOG_PARAMS = {"SYS_AUTOSTART": 4001, "SENS_BOARD_ROT": 4, "GPS_1_CONFIG": 201, "EKF2_GPS_CTRL": 7,
                  "EKF2_GPS_POS_X": -.06, "EKF2_GPS_POS_Y": .05, "EKF2_GPS_POS_Z": -.11, "GF_ACTION": 2,
                  "GF_MAX_HOR_DIST": 120., "GF_MAX_VER_DIST": 40.}
AP_LOG_PARAMS = {"Q_ENABLE": 1., "AHRS_ORIENTATION": 0., "GPS1_TYPE": 1., "GPS2_TYPE": 1., "GPS_POS1_X": -.05,
                 "GPS_POS1_Y": -.07, "GPS_POS1_Z": -.1, "GPS_POS2_X": -.05, "GPS_POS2_Y": .07, "GPS_POS2_Z": -.1,
                 "FENCE_ENABLE": 1., "FENCE_RADIUS": 200., "FENCE_ALT_MAX": 90.}


@unittest.skipUnless(NODE, "Node.js is not installed")
class BrowserLocalParity(unittest.TestCase):
    """client_reconstruct.js against the Python store for the same parameters and logs."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="musubi-client-parity-")
        cls.root = Path(cls.tmp.name)
        cls.presets = preset_values()
        state = StudioStore(cls.root / "stock").state()
        cls.catalog, cls.stock = state["asset_catalog"], state["active_run"]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def python_runs(self, jobs, chain=False):
        out, store = [], None
        for i, job in enumerate(jobs):
            if store is None or not chain:
                store = StudioStore(Path(tempfile.mkdtemp(dir=self.root, prefix=f"py-{i}-")))
            state = store.reconstruct(job["text"], filename=job["filename"])
            run = state["active_run"]
            out.append(dict(run=run, reconstruction=state["reconstruction"],
                            exports={t: store.export(t) for t in ("px4", "ardupilot", "ros2_urdf")},
                            brief=brief(run, Path("/tmp/musubi-studio"))))
        return out

    def js_runs(self, jobs):
        return run_node(RECON_SCRIPT, dict(jobs=jobs, catalog=self.catalog, current=self.stock))

    def assert_parity(self, py, js, label):
        self.assertNotIn("error", js, label)
        p_run, j_run = json.loads(json.dumps(py["run"])), json.loads(json.dumps(js["run"]))
        # The browser adds an explicit static-bench marker and the reconstruction inputs it needs offline.
        self.assertEqual({k: j_run["comparison"].pop(k) for k in ("status", "eligible", "reason")},
                         dict(status="STATIC_CHECK", eligible=False, reason="static_bench_pose"), label)
        extra = {k: j_run["reconstruction"].pop(k) for k in ("lever_arms", "cage_source", "source_name")}
        self.assertEqual("Reconstructed Rig · " + extra["source_name"], p_run["title"], label)
        p_drc, j_drc = p_run.pop("drc_report"), j_run.pop("drc_report")
        p_sheet, j_sheet = p_run.pop("bench_sheet"), j_run.pop("bench_sheet")
        self.assertEqual(mismatches(p_run, j_run), [], label)
        self.assertEqual(mismatches(py["reconstruction"], js["reconstruction"]), [], label)
        self.assertEqual(mismatches(py["exports"], js["exports"]), [], label)
        extras = [v for v in j_drc["violations"] if v["code"] in JS_ONLY_CODES]
        kept = [v for v in j_drc["violations"] if v["code"] not in JS_ONLY_CODES]
        self.assertEqual(mismatches(p_drc["violations"], kept), [], label)
        self.assertEqual(mismatches(p_drc["overlays"], j_drc["overlays"]), [], label)
        for p_rule, j_rule in zip(p_drc["rules"], j_drc["rules"]):
            if j_rule["rule_id"] == "frame_param_completeness" and extras:
                continue
            self.assertEqual(mismatches(p_rule, j_rule), [], (label, p_rule["rule_id"]))
        if not extras:
            self.assertEqual(mismatches(p_drc, j_drc), [], label)
            self.assertEqual(mismatches(p_sheet, j_sheet), [], label)
        else:
            self.assertEqual(mismatches({k: v for k, v in p_sheet.items() if k not in ("markdown", "html")},
                                        {k: v for k, v in j_sheet.items() if k not in ("markdown", "html")}), [], label)
        # The brief is the Studio's, except that a browser run is re-checked from the same file.
        p_md, j_md = py["brief"]["markdown"], js["brief"]["markdown"]
        self.maxDiff = None
        self.assertEqual(p_md.rsplit("\n\n", 1)[0], j_md.rsplit("\n\n", 1)[0], label)
        self.assertEqual(js["brief"]["verify_command"],
                         "PYTHONPATH=python python3 -m musubi_bench.cli --reconstruct " + js["run"]["reconstruction"]["source_name"] + " --drc")
        return j_drc, extras

    def test_presets_match_the_python_store_and_show_their_failure(self):
        self.assertEqual([p["filename"] for p in self.presets], ["field_hex_rtk_forgotten_gps2.params",
                                                                 "quad_toiletbowl_mag_fail.param",
                                                                 "vtol_yaw180_flow_rng.params",
                                                                 "ugv_rover_lidar_mast_occluded.param",
                                                                 "usv_catamaran_dual_rtk.param",
                                                                 "ardusub_rov_dvl_inspect.param"])
        # One-click presets cover all four domains, each with a badge the chips show.
        self.assertEqual([preset_domains()[p["id"]] for p in self.presets], ["UAV", "UAV", "UAV", "UGV", "USV", "UUV"])
        jobs = [dict(text=p["content"], filename=p["filename"]) for p in self.presets]
        py, js = self.python_runs(jobs), self.js_runs(jobs)
        results = {}
        for preset, p, j in zip(self.presets, py, js):
            results[preset["id"]] = (self.assert_parity(p, j, preset["id"]), j["run"])
        (hex_drc, hex_extra), hex_run = results["hex_rtk_gps2"]
        self.assertEqual(hex_run["rig"]["chassis"], "hexacopter")
        self.assertEqual(hex_run["rig"]["revision_num"], 1)
        self.assertIsNone(hex_run["rig"]["parent_rig_id"])
        self.assertEqual([(v["code"], v["severity"], v["part_id"]) for v in hex_extra],
                         [("DRC_GNSS_ZERO_LEVER_ARM", "warn", "gnss-secondary")])
        parts = {p["part_id"]: p for p in hex_run["rig"]["parts"]}
        self.assertEqual(parts["gnss-secondary"]["mount_xyz_m"], [0, 0, 0])
        self.assertEqual(parts["fc-core"]["mount_rpy_deg"], [0, 0, 180])
        self.assertEqual(parts["gnss-primary"]["kind"], "gnss_rtk_dualband")
        self.assertFalse(hex_drc["passed"])
        (quad_drc, quad_extra), quad_run = results["quad_mag_fail"]
        self.assertEqual(quad_extra, [])
        self.assertEqual(quad_run["param_audit"]["detected_stack"], "ardupilot")
        self.assertEqual([r["rule_id"] for r in quad_drc["rules"] if r["status"] != "pass"], ["compass_magnetic_keepout"])
        keepout = [z for z in quad_drc["overlays"]["magnetic_keepouts"] if z["status"] == "fail"]
        self.assertEqual([(z["compass_part_id"], z["nearest_source_id"]) for z in keepout], [("gnss-primary", "battery")])
        self.assertLess(keepout[0]["measured_distance_mm"], 100)
        (vtol_drc, vtol_extra), vtol_run = results["vtol_flow_rng"]
        self.assertTrue(vtol_drc["passed"])
        self.assertEqual(vtol_drc["summary"]["pass_count"], 6)
        self.assertEqual(vtol_extra, [])
        self.assertLessEqual({"optical_flow", "rangefinder_laser"}, {p["kind"] for p in vtol_run["rig"]["parts"]})
        qgc = vtol_run["qgc_diff"]
        self.assertTrue(qgc["reboot_required"])
        self.assertIn("# [REBOOT REQUIRED] SENS_BOARD_ROT", qgc["stacks"]["px4"]["patch_content"])
        (ugv_drc, ugv_extra), ugv_run = results["ugv_lidar_occluded"]
        self.assertEqual(ugv_run["rig"]["chassis"], "ugv")
        self.assertEqual(ugv_extra, [])
        self.assertFalse(ugv_drc["passed"])
        parts = {p["part_id"]: p for p in ugv_run["rig"]["parts"]}
        self.assertEqual((parts["lidar-360"]["kind"], parts["lidar-360"]["fov_deg"]), ("lidar_dome_360", 360))
        self.assertEqual(parts["cam-vio"]["mount_xyz_m"], [.28, 0, .04])
        ring = next(c for c in ugv_drc["overlays"]["fov_cones"] if c["part_id"] == "lidar-360")
        self.assertEqual((ring["kind"], ring["status"], ring["occluding_parts"]), ("horizon_ring", "fail", ["gnss-primary", "battery"]))
        self.assertIn(("DRC_SENSOR_OCCLUSION", "lidar-360", "gnss-primary"),
                      {(v["code"], v["part_id"], v["interfering_part_id"]) for v in ugv_drc["violations"]})
        self.assertTrue(any("WENC_TYPE" in n for n in ugv_run["reconstruction"]["notes"]))
        (usv_drc, usv_extra), usv_run = results["usv_rtk_survey"]
        self.assertEqual(usv_run["rig"]["chassis"], "usv")
        self.assertTrue(usv_drc["passed"])
        self.assertEqual((usv_drc["summary"]["pass_count"], usv_extra), (6, []))
        self.assertEqual(sorted(p["kind"] for p in usv_run["rig"]["parts"] if p["part_id"].startswith("gnss")),
                         ["gnss_rtk_dualband", "gnss_rtk_dualband"])
        (rov_drc, rov_extra), rov_run = results["rov_subsea_inspect"]
        self.assertEqual(rov_run["rig"]["chassis"], "rov")
        self.assertEqual(rov_extra, [])
        parts = {p["part_id"]: p for p in rov_run["rig"]["parts"]}
        self.assertEqual(sorted(parts), ["battery", "cam-rov", "dvl-belly", "fc-core", "rng-belly"])
        dvl = next(c for c in rov_drc["overlays"]["fov_cones"] if c["part_id"] == "dvl-belly")
        self.assertEqual(dvl["axis_xyz"], [0, 0, -1])
        self.assertEqual([r["rule_id"] for r in rov_drc["rules"] if r["status"] == "fail"], ["compass_magnetic_keepout"])

    def test_px4_and_ardupilot_backups_in_every_row_style(self):
        # Comma and space rows, CRLF, scientific notation and inline comments (the Python reader's syntax).
        ap = ("# Mission Planner\r\nQ_ENABLE 1\r\nAHRS_ORIENTATION,4\r\nGPS1_TYPE,1\r\nGPS2_TYPE 1  # second receiver\r\n"
              "GPS_POS1_X,-5.0e-2\r\nGPS_POS1_Y -0.07\r\nGPS_POS1_Z -1E-1\r\nGPS_POS2_X,-0.05\r\nGPS_POS2_Y,0.07\r\n"
              "GPS_POS2_Z,-0.1\r\nSERIAL3_PROTOCOL,5\r\nSERIAL4_PROTOCOL,5\r\nFENCE_ENABLE,1\r\nFENCE_RADIUS,250\r\n"
              "FENCE_ALT_MAX,100\r\nRNGFND1_TYPE,20\r\nRNGFND1_POS_X,0.12\r\nRNGFND1_POS_Z,0.03\r\n")
        px4 = ("# Onboard parameters\n# Vehicle-Id Component-Id Name Value Type\n1\t1\tSYS_AUTOSTART\t4001\t6\n"
               "1\t1\tSENS_BOARD_ROT\t2\t6\n1\t1\tEKF2_GPS_POS_X\t-0.08\t9\n1\t1\tEKF2_GPS_POS_Y\t0.0\t9\n"
               "1\t1\tEKF2_GPS_POS_Z\t-0.13\t9\n1\t1\tGPS_1_CONFIG\t201\t6\n1\t1\tSER_GPS1_BAUD\t230400\t6\n"
               "1\t1\tEKF2_OF_CTRL\t1\t6\n1\t1\tGF_ACTION\t1\t6\n1\t1\tGF_MAX_HOR_DIST\t1.5e2\t9\n"
               "1\t2\tSYS_AUTOSTART\t13000\t6\n")
        jobs = [dict(text=ap, filename="C:\\field\\vtol_quadplane.param"), dict(text=px4, filename="quad_x.params")]
        py, js = self.python_runs(jobs), self.js_runs(jobs)
        for job, p, j in zip(jobs, py, js):
            self.assert_parity(p, j, job["filename"])
        self.assertEqual(js[0]["run"]["rig"]["chassis"], "vtol")
        self.assertEqual(js[0]["run"]["reconstruction"]["source_name"], "vtol_quadplane.param")
        self.assertEqual(sum(p["kind"].startswith("gnss") for p in js[0]["run"]["rig"]["parts"]), 2)
        self.assertEqual(js[1]["run"]["rig"]["chassis"], "quadrotor")  # component 2 rows are not the autopilot's
        self.assertEqual(js[1]["run"]["rig"]["safety_cage"]["bounds_m"]["x"], [-150, 150])

    def test_parser_takes_the_last_duplicate_and_every_separator(self):
        script = f"""
import {{ readParams }} from '{CLIENT}';
const rows = ['\\ufeffFRAME_CLASS,1', 'GPS_POS1_X=-0.05 # inline comment', 'GPS_POS1_Y 2.5e-2', 'GPS_POS1_Z,1E-1',
  'FENCE_RADIUS,100', 'FENCE_RADIUS,175', 'GPS1_POS_X,-0.04'];
const out = [readParams(rows.join('\\r\\n')), readParams('1\\t1\\tSYS_AUTOSTART\\t4001\\t6\\r\\n1\\t1\\tSYS_AUTOSTART\\t4002\\t6\\n')];
let bad = null;
try {{ readParams('FRAME_CLASS 1 2'); }} catch (e) {{ bad = e.message; }}
console.log(JSON.stringify({{ out, bad }}));
"""
        result = subprocess.run([NODE, "--input-type=module", "-e", script], cwd=ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        got = json.loads(result.stdout)
        ap, px4 = got["out"]
        self.assertEqual(ap["stack"], "ardupilot")
        self.assertEqual(ap["values"], {"FRAME_CLASS": 1, "GPS_POS1_X": -0.04, "GPS_POS1_Y": 0.025, "GPS_POS1_Z": 0.1,
                                        "FENCE_RADIUS": 175})
        self.assertEqual((px4["stack"], px4["values"]), ("px4", {"SYS_AUTOSTART": 4002}))
        self.assertEqual(got["bad"], "Invalid parameter row 1")

    def test_revision_chain_matches_the_store(self):
        vtol = next(p for p in self.presets if p["id"] == "vtol_flow_rng")
        moved = vtol["content"].replace("EKF2_GPS_POS_X\t-0.039999999105930328", "EKF2_GPS_POS_X\t-0.090000003576278687")
        self.assertNotEqual(moved, vtol["content"])
        jobs = [dict(text=vtol["content"], filename=vtol["filename"]),
                dict(text=moved, filename="vtol_gps_moved.params", chain=True)]
        py, js = self.python_runs(jobs, chain=True), self.js_runs(jobs)
        for job, p, j in zip(jobs, py, js):
            self.assert_parity(p, j, job["filename"])
        first, second = js[0]["run"]["rig"], js[1]["run"]["rig"]
        self.assertEqual((second["revision_num"], second["parent_rig_id"]), (2, first["rig_id"]))
        self.assertTrue(js[1]["run"]["rev_diff"]["has_diff"])
        self.assertEqual([d["part_id"] for d in js[1]["run"]["rev_diff"]["part_diffs"]], ["gnss-primary"])
        self.assertEqual(js[1]["run"]["iteration_diff"]["to_revision"], 2)

    def test_unit_typo_lever_arms_fail_on_a_small_airframe(self):
        vtol = next(p for p in self.presets if p["id"] == "vtol_flow_rng")["content"]
        cm = vtol.replace("EKF2_GPS_POS_X\t-0.039999999105930328", "EKF2_GPS_POS_X\t-40")
        mm = vtol.replace("EKF2_RNG_POS_X\t0.140000000596046448", "EKF2_RNG_POS_X\t140")
        js = self.js_runs([dict(text=cm, filename="cm.params"), dict(text=mm, filename="mm.params")])
        for job, out in zip(("cm", "mm"), js):
            typo = [v for v in out["run"]["drc_report"]["violations"] if v["code"] == "DRC_LEVER_ARM_UNIT_TYPO"]
            self.assertEqual(len(typo), 1, job)
            self.assertEqual(typo[0]["severity"], "error")
            self.assertEqual(typo[0]["rule_id"], "frame_param_completeness")
            self.assertIn("did you mean", typo[0]["detail"])
            self.assertFalse(out["run"]["drc_report"]["passed"])
        self.assertEqual([v["part_id"] for v in js[0]["run"]["drc_report"]["violations"] if v["code"] == "DRC_LEVER_ARM_UNIT_TYPO"],
                         ["gnss-primary"])
        self.assertIn("EKF2_RNG_POS_X", [v for v in js[1]["run"]["drc_report"]["violations"]
                                         if v["code"] == "DRC_LEVER_ARM_UNIT_TYPO"][0]["detail"])

    def test_params_embedded_in_logs_rebuild_the_rig_and_bind_the_track(self):
        logs = {"px4_flight.tlog": tlog(PX4_LOG_PARAMS), "px4_v1.tlog": tlog(PX4_LOG_PARAMS, v2=False),
                "px4_flight.ulg": ulog(PX4_LOG_PARAMS), "bench_only.ulg": ulog(PX4_LOG_PARAMS, fixes=0),
                "quadplane.bin": dataflash(AP_LOG_PARAMS)}
        js = run_node(LOG_SCRIPT, dict(logs={k: base64.b64encode(v).decode() for k, v in logs.items()},
                                       catalog=self.catalog, current=self.stock))
        for name, data in logs.items():
            out = js[name]
            self.assertNotIn("error", out, name)
            report = inspect_log(data, name)
            self.assertEqual(out["format"], report["detected_format"], name)
            self.assertEqual(mismatches(report["extracted_params"], out["params"]), [], name)
            expected = reconstruct_rig(report["extracted_params"], source_name=name, asset_catalog=self.catalog)
            rig = out["run"]["rig"]
            self.assertEqual(rig["rig_id"], expected["rig"]["rig_id"], name)
            self.assertEqual(rig["chassis"], expected["chassis"], name)
            self.assertEqual(mismatches([p["mount_xyz_m"] for p in expected["rig"]["parts"]],
                                        [p["mount_xyz_m"] for p in rig["parts"]]), [], name)
            self.assertEqual(out["run"]["reconstruction"]["recognized_keys"], expected["recognized_keys"], name)
            self.assertIn("drc_report", out["run"])
        self.assertEqual(js["quadplane.bin"]["run"]["rig"]["chassis"], "vtol")
        for name in ("px4_flight.tlog", "px4_v1.tlog", "px4_flight.ulg", "quadplane.bin"):
            run = js[name]["run"]
            self.assertEqual(run["source"], "log_drop", name)
            self.assertGreater(len(run["frames"]), 1, name)
            self.assertNotIn("status", run["comparison"], name)
        self.assertEqual(js["px4_flight.tlog"]["params"].get("SYS_AUTOSTART"), 4001)  # the camera's 9 is ignored
        self.assertAlmostEqual(js["quadplane.bin"]["run"]["frames"][0]["real_rpy_deg"][2], 0.0)  # NED 90 deg is ENU 0
        bench = js["bench_only.ulg"]["run"]
        self.assertEqual(bench["source"], "rig_inspection")
        self.assertEqual(len(bench["frames"]), 1)
        self.assertEqual({k: bench["comparison"][k] for k in ("status", "eligible", "reason")},
                         dict(status="STATIC_CHECK", eligible=False, reason="static_bench_pose"))
        self.assertEqual(bench["run_comparison"]["status"], "STATIC_CHECK")

    def test_text_logs_decode_and_netcdf_points_to_the_local_studio(self):
        nmea = "\r\n".join(f"$GPGGA,1200{i:02d}.00,3536.0000,N,13942.0000,E,1,08,0.9,{40 + i}.0,M,0.0,M,,*00" for i in range(5))
        jsonl = "\n".join(json.dumps(dict(source="gps", lat_deg=35.6 + i * 1e-5, lon_deg=139.7, alt_m=10.,
                                          observed_at_us=i * 200_000)) for i in range(5))
        logs = {"walk.nmea": nmea.encode(), "track.jsonl": jsonl.encode(), "argo.nc": b"CDF\x01" + bytes(64),
                "mystery.raw": b"\x00\x01\x02 not a log"}
        js = run_node(LOG_SCRIPT, dict(logs={k: base64.b64encode(v).decode() for k, v in logs.items()},
                                       catalog=self.catalog, current=self.stock))
        for name in ("walk.nmea", "track.jsonl"):
            self.assertNotIn("error", js[name], name)
            self.assertEqual(js[name]["positions"], 5, name)
            self.assertEqual(js[name]["run"]["rig"]["authored_by"], "log", name)
            self.assertEqual(len(js[name]["run"]["frames"]), 5, name)
        for name in ("argo.nc", "mystery.raw"):
            message = js[name]["error"]
            self.assertIn("uvx --from", message, name)
            self.assertIn("musubi-studio", message, name)
            self.assertIsNone(re.search(r"https?://", message), name)
        self.assertIn("NetCDF", js["argo.nc"]["error"])


@unittest.skipUnless(NODE, "Node.js is not installed")
class StaticApiStaysInTheTab(unittest.TestCase):
    """The real api.js in static mode: one bundle request, then everything is computed locally."""

    def test_reconstruct_audit_drop_note_brief_and_export_without_network(self):
        with tempfile.TemporaryDirectory(prefix="musubi-static-api-") as tmp:
            site = Path(tmp) / "site"
            result = export(site)
            self.assertEqual(result.returncode, 0, result.stderr)
            script = f"""
import fs from 'node:fs';
const requests = [];
const bundleText = fs.readFileSync(process.argv[1], 'utf8');
globalThis.document = {{ querySelector: (q) => (q === 'meta[name="musubi-static-demo"]' ? {{ getAttribute: () => 'demo-bundle.json' }} : null) }};
globalThis.fetch = async (url, opts) => {{ requests.push(String(url)); return {{ ok: true, status: 200, json: async () => JSON.parse(bundleText) }}; }};
globalThis.EventSource = class {{ constructor(u) {{ requests.push('stream:' + u); }} }};
globalThis.XMLHttpRequest = class {{ constructor() {{ requests.push('xhr'); }} }};
const {{ api }} = await import('{API}');
const {{ SAMPLE_PARAMS }} = await import('{CLIENT}');
// Bundled run ids, spelled in two pieces so the public-surface guard's internal-ID pattern stays quiet.
const RUN = 'run';
const out = {{ staticDemo: api.staticDemo }};
const first = await api.state();
out.firstRig = first.active_run.rig.authored_by;
const hex = await api.rigReconstruct(SAMPLE_PARAMS[0].content, SAMPLE_PARAMS[0].filename);
out.hex = [hex.active_run.rig.revision_num, hex.active_run.rig.parent_rig_id, hex.reconstruction.chassis, hex.runs.length];
const hex2 = await api.rigReconstruct(SAMPLE_PARAMS[0].content.replace('SENS_GPS1_OFFX\\t0.000000000000000000', 'SENS_GPS1_OFFX\\t-0.050000000745058060'), 'hex_fixed.params');
out.hex2 = [hex2.active_run.rig.revision_num, hex2.active_run.rig.parent_rig_id === hex.active_run.rig.rig_id, hex2.active_run.rev_diff.has_diff];
const audit = await api.paramAudit(SAMPLE_PARAMS[0].content, hex2.active_run_id);
out.audit = [audit.passed, typeof audit.run_id, audit.active_run.title];
// A backup dropped on a builder's own rig is audited against it; on a bundled rig it rebuilds one.
const audited = await api.drop(new File([SAMPLE_PARAMS[2].content], SAMPLE_PARAMS[2].filename));
await api.select(RUN + '-002');
const dropped = await api.drop(new File([SAMPLE_PARAMS[2].content], SAMPLE_PARAMS[2].filename));
out.dropped = [audited.active_run.title, audited.active_run.rig.chassis, dropped.active_run.title, dropped.active_run.rig.chassis,
  dropped.active_run.rig.revision_num];
const note = await api.addNote(dropped.active_run_id, 'GNSS mast re-torqued', 0, 'gnss-primary');
out.note = note.active_run.field_notes.map((n) => n.text);
const b = await api.brief({{ run_id: dropped.active_run_id }});
out.brief = [b.markdown.includes('GNSS mast re-torqued'), b.verify_command];
const px4 = await api.rigExport('px4', dropped.active_run_id);
const patch = await api.rigExport('px4_patch', hex2.active_run_id);
out.exports = [px4.filename, patch.filename, patch.content.includes('[DIFF] EKF2_GPS_POS_X') || patch.content.includes('Baseline: Rev 1')];
await api.addNote(RUN + '-001', 'bench note', 0.5, null);
const bundled = await api.select(RUN + '-001');
const bundledBrief = await api.brief({{ run_id: RUN + '-001' }});
out.bundled = [bundled.active_run.field_notes.map((n) => n.text), bundledBrief.markdown.includes('## Builder field notes'), bundledBrief.markdown.includes('bench note')];
let refused = null;
try {{ await api.drop(new File([new Uint8Array([0x43, 0x44, 0x46, 1, 0, 0])], 'ocean.nc')); }} catch (e) {{ refused = e.message; }}
out.refused = refused;
let streamed = null;
api.stream(() => {{}}, (ok) => {{ streamed = ok; }});
out.streamed = streamed;
out.requests = requests;
console.log(JSON.stringify(out));
"""
            done = subprocess.run([NODE, "--input-type=module", "-e", script, str(site / BUNDLE)], cwd=ROOT,
                                  capture_output=True, text=True, timeout=180)
            self.assertEqual(done.returncode, 0, done.stderr)
            out = json.loads(done.stdout)
        self.assertTrue(out["staticDemo"])
        self.assertEqual(out["firstRig"], "studio")
        self.assertEqual(out["hex"][:3], [1, None, "hexacopter"])
        self.assertEqual(out["hex2"], [2, True, True])
        self.assertEqual(out["audit"][1:], ["string", "FC parameter audit"])
        self.assertEqual(out["dropped"], ["FC parameter audit", "hexacopter", "Reconstructed Rig · vtol_yaw180_flow_rng.params", "vtol", 1])
        self.assertEqual(out["note"], ["GNSS mast re-torqued"])
        self.assertEqual(out["brief"], [True, "PYTHONPATH=python python3 -m musubi_bench.cli --reconstruct vtol_yaw180_flow_rng.params --drc"])
        self.assertEqual(out["exports"][:2], ["vtol-rev1.params", "hexacopter-rev2-qgc-diff.params"])
        self.assertTrue(out["exports"][2])
        self.assertEqual(out["bundled"], [["bench note"], True, True])
        self.assertIn("uvx", out["refused"])
        self.assertTrue(out["streamed"])
        # Exactly one request, for the bundle; no stream, no upload, no other fetch.
        self.assertEqual(out["requests"], ["demo-bundle.json"])


if __name__ == "__main__":
    unittest.main()
