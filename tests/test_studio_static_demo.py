"""The static browser demo is the real Studio UI over a bundle the real store produced.

`scripts/export_studio_demo.py` writes a site that a static host can serve as-is. These
tests hold what that site may and may not contain: the same bytes from the same checkout,
the four bundled synthetic runs with their briefs and FC / URDF exports, the decoded
built-in sample logs, no URL that leaves the page and no path from the machine that built
it. They also compare the bundle with what the local server answers for the same request,
so the demo cannot drift into showing something the Studio would not.
"""

import html.parser
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))

from musubi_bench.log_samples import SAMPLES  # noqa: E402
from musubi_bench.server import CSP, UI_DIR  # noqa: E402
from musubi_bench.studio_store import StudioStore, brief  # noqa: E402

SCRIPT = ROOT / "scripts" / "export_studio_demo.py"
BUNDLE = "demo-bundle.json"
MARKERS = (f'\n  <meta http-equiv="Content-Security-Policy" content="{CSP}">'
           f'\n  <meta name="musubi-static-demo" content="{BUNDLE}">')
NOTICE = "Static browser demo (synthetic runs). Run locally with musubi_bench.cli to drop logs or connect MCP."
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}
HOST_PATHS = ("/Users/", "/home/", "/private/", "/var/folders/", "C:\\Users", "\\AppData\\")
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
        seeded = [f"run-00{n}" for n in range(1, 5)]
        self.assertEqual(sorted(b["runs"]), seeded)
        self.assertEqual(sorted(r["run_id"] for r in b["state"]["runs"]), seeded)
        self.assertEqual(b["state"]["active_run_id"], "run-002")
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
            for token in (*HOST_PATHS, *temp_roots):
                self.assertNotIn(token, text, name)
            self.assertIsNone(re.search(r"\b(run|rig|note|live)-[0-9a-f]{32}\b", text), name)
        self.assertNotIn("EventSource", self.site["api.js"].decode().split("function staticApi", 1)[1])

    def test_static_client_reads_only_the_bundle_and_refuses_local_writes(self):
        api = self.site["api.js"].decode()
        static = api.split("function staticApi", 1)[1]
        self.assertIn('meta[name="musubi-static-demo"]', api)
        self.assertIn(NOTICE, api)
        self.assertNotIn("ROOT", static)
        for action in ("drop", "addNote", "paramAudit"):
            self.assertRegex(static, rf"\b{action}: refuse,")
        self.assertIn("'DEMO · SYNTHETIC'", self.site["main.js"].decode())

    def test_export_refuses_a_directory_that_is_not_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            keep = Path(tmp) / "keep.txt"
            keep.write_text("existing")
            result = export(tmp)
            self.assertEqual(result.returncode, 2)
            self.assertIn("new or empty directory", result.stderr)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["keep.txt"])


if __name__ == "__main__":
    unittest.main()
