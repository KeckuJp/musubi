"""Studio UI layout and review-inspector checks.

The left rail keeps the run list to a bounded, collapsible share so the UxV parts list is
always on screen. The inspector separates the automated Agent ERC/DRC panel from the
Human Sign-Off panel (Rev diff, QGC diff with a [REBOOT] gate, bench sheet), and a bench
or static run is never scored as a flight drift regression. The static checks read the UI
sources; the behaviour checks run the real `ui.js` under Node when Node is installed,
against runs the real store produced and against runs shaped like the headless reports.
"""

import html.parser
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "python"))

from musubi_bench.server import UI_DIR  # noqa: E402
from musubi_bench.studio_store import StudioStore  # noqa: E402

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
NODE = shutil.which("node")


def read(name):
    return (UI_DIR / name).read_text(encoding="utf-8")


def css_rule(css, selector):
    found = re.findall(r"(?:^|\n)" + re.escape(selector) + r"\s*\{([^}]*)\}", css)
    if not found:
        raise AssertionError(f"no CSS rule for {selector}")
    return found[0]


class Balance(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.meta, self.errors, self.ids = [], [], [], {}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "meta":
            self.meta.append(a)
        if "id" in a:
            self.ids[a["id"]] = (tag, a)
        if tag not in VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(tag)


class RailLayout(unittest.TestCase):
    def test_runs_are_capped_and_scroll_while_parts_keep_the_rest(self):
        css = read("styles.css")
        runs = css_rule(css, "#rail .runs")
        self.assertRegex(runs, r"max-height:\s*40%")
        self.assertRegex(runs, r"min-height:\s*0")
        self.assertRegex(css_rule(css, "#runList"), r"overflow-y:\s*auto")
        self.assertRegex(css_rule(css, "#rail .runs.collapsed #runList"), r"display:\s*none")
        parts = css_rule(css, "#rail .parts")
        self.assertRegex(parts, r"flex:\s*1 1")
        self.assertRegex(parts, r"min-height:\s*1[0-9]{2}px")
        self.assertRegex(css_rule(css, "#partList"), r"min-height:\s*0")

    def test_section_heads_are_not_uppercased(self):
        self.assertNotIn("uppercase", css_rule(read("styles.css"), ".sechead"))

    def test_uxv_is_spelled_one_way(self):
        for name in ("index.html", "main.js", "ui.js", "geo.js", "scene.js", "styles.css"):
            self.assertNotIn("UXV", read(name), name)
        self.assertIn("UxV Parts", read("index.html"))
        self.assertIn("`UxV Parts (${count(parts)})`", read("main.js"))

    def test_runs_toggle_and_static_badge_are_wired(self):
        main = read("main.js")
        self.assertIn("runsToggle", main)
        self.assertIn('class="rtag static">STATIC CHECK<', main)
        self.assertIn("isStaticRun", main)


class IndexMarkup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = Balance()
        cls.parser.feed(read("index.html"))
        cls.parser.close()

    def test_index_is_balanced_with_one_utf8_charset(self):
        self.assertEqual(self.parser.errors, [])
        self.assertEqual(self.parser.stack, [])
        self.assertEqual([m for m in self.parser.meta if "charset" in m], [{"charset": "utf-8"}])
        self.assertEqual(read("index.html").count('<meta charset="utf-8">'), 1)

    def test_runs_toggle_controls_the_run_list(self):
        tag, a = self.parser.ids["runsToggle"]
        self.assertEqual(tag, "button")
        self.assertEqual(a.get("aria-controls"), "runList")
        self.assertEqual(a.get("aria-expanded"), "true")
        self.assertIn("runList", self.parser.ids)
        self.assertIn("runCount", self.parser.ids)
        self.assertEqual(self.parser.ids["partsHead"][0], "span")

    def test_bench_sheet_modal_is_a_hidden_dialog_with_its_actions(self):
        tag, a = self.parser.ids["benchModal"]
        self.assertEqual(tag, "div")
        self.assertEqual(a.get("role"), "dialog")
        self.assertEqual(a.get("aria-modal"), "true")
        self.assertIn("hidden", a)
        self.assertIn("benchBody", self.parser.ids)
        self.assertIn("benchClose", self.parser.ids)
        src = read("index.html")
        for action in ("md", "html", "print", "close"):
            self.assertIn(f'data-bench="{action}"', src)
        for label in ("Download .md", "Download .html", "Print Sheet", "Close"):
            self.assertIn(label, src)

    def test_overlay_layers_exist(self):
        src = read("index.html")
        for layer in ("cones", "keepout", "revGhost"):
            self.assertIn(f'data-layer="{layer}"', src)


class SurfaceAndRendering(unittest.TestCase):
    def test_ui_sources_hold_no_url_host_path_or_cdn(self):
        for p in sorted(UI_DIR.iterdir()):
            if p.suffix not in (".html", ".js", ".css"):
                continue
            text = p.read_text(encoding="utf-8")
            self.assertIsNone(re.search(r"https?://", text), p.name)
            self.assertNotRegex(text, r"(?i)/(?:users|home)/", p.name)
            for token in ("/private/", "cdn.", "unpkg", "jsdelivr"):
                self.assertNotIn(token, text, p.name)

    def test_review_overlays_are_drawn_on_demand(self):
        geo, scene, main = read("geo.js"), read("scene.js"), read("main.js")
        for fn in ("buildConeVolume", "buildMeasure", "buildArrow"):
            self.assertIn(f"export function {fn}(", geo)
            self.assertIn(fn, scene)
        self.assertIn("setReview(", scene)
        for key in ("keepouts", "revDiffs", "revGhost"):
            self.assertIn(key, scene)
        self.assertIn("stage.setReview(", main)
        self.assertIn("document.body.dataset.renderIdle = '1'", main)
        self.assertIn("'DEMO · SYNTHETIC'", main)

    def test_inspector_wording_and_local_forwarding_target(self):
        ui = read("ui.js")
        for text in ("Agent ERC/DRC", "Human Sign-Off", "[REBOOT]", "STATIC CHECK", "127.0.0.1:14445",
                     "1-Page Bench Wiring &amp; Caliper Sheet", "Agent auto-pass prohibited"):
            self.assertIn(text, ui)


HARNESS = r"""
import fs from 'node:fs';
import * as U from './ui.js';
const fx = JSON.parse(fs.readFileSync(process.argv[2], 'utf8'));
const out = {};
const bad = (s) => /undefined|NaN|\[object Object\]|https?:/.test(s);
for (const [name, c] of Object.entries(fx.cases)) {
  const run = c.run;
  const drc = U.drcView(run, fx.catalog);
  const qgc = U.qgcDiffView(run, c.exports || {}, c.stack || null);
  const rev = U.revDiffView(run, c.compare || null);
  const bench = U.benchSheetView(run, fx.catalog, qgc);
  const so = U.signoffView(run, c.checked || {});
  const iter = U.iterationHtml(run.iteration_diff, run);
  const html = U.drcPanelHtml(drc, { bv: U.budgetView(run.rig?.budget), pv: U.preArmView(run.pre_arm), layers: { cones: true, keepout: true } })
    + U.signoffPanelHtml(so, rev, qgc, bench, { open: { rev: true, qgc: true, bench: true }, exports: U.EXPORTS, layers: {}, guideOpen: true })
    + U.reviewBarHtml(drc, so, U.budgetView(run.rig?.budget)) + U.benchModalHtml(bench);
  out[name] = {
    static: U.isStaticRun(run), iter,
    drc: drc && { estimate: drc.estimate, status: drc.status, ids: drc.rules.map((r) => r.id), statuses: drc.rules.map((r) => r.status), cli: drc.cli,
      cones: drc.cones.map((x) => [x.part_id, x.kind, x.status]), keepouts: drc.keepouts.map((x) => [x.part_id, x.measuredMm, x.status]) },
    qgc: { source: qgc.source, rows: qgc.rows.map((r) => [r.parameter, r.reboot]), rebootRequired: qgc.rebootRequired, patch: qgc.patch, target: qgc.guide.target },
    rev: { source: rev.source, hasDiff: rev.hasDiff, fromRev: rev.fromRev, toRev: rev.toRev, ghosts: rev.ghosts.map((d) => d.part_id), arrows: rev.diffs.filter((d) => d.arrow).map((d) => d.part_id), tag: U.revTag(rev) },
    bench: bench && { source: bench.source, caliper: bench.caliper.length, md: bench.markdown, html: bench.html },
    signoff: { done: so.done, total: so.total, complete: so.complete, keys: so.sections.flatMap((s) => s.items.map((i) => i.key)) },
    html, bad: bad(html) || bad(iter) || (bench ? bad(bench.markdown) || bad(bench.html) : false),
  };
}
process.stdout.write(JSON.stringify(out));
"""

DRC_IDS = ["rotor_mount_clearance", "mass_cog_thrust", "bus_port_conflict", "frame_param_completeness",
           "sensor_fov_occlusion", "compass_magnetic_keepout"]


def rule(rule_id, status="pass"):
    return {"rule_id": rule_id, "label": rule_id.replace("_", " "), "status": status,
            "severity": "ok" if status == "pass" else "error", "detail": f"{rule_id} {status}", "affected_parts": [], "metrics": {}}


def enrich(run):
    """A run shaped like the headless reports (the documented contract fields)."""
    r = json.loads(json.dumps(run))
    gnss = next(p for p in r["rig"]["parts"] if p["kind"] in ("gnss", "rtk_antenna"))
    xyz = gnss["mount_xyz_m"]
    r["drc_report"] = {
        "schema": "musubi.uxv.drc/1", "passed": False, "exit_code": 1,
        "cli_command": "PYTHONPATH=python python3 -m musubi_bench.cli --drc --json",
        "rules": [rule(i, "fail" if i == "sensor_fov_occlusion" else "pass") for i in DRC_IDS],
        "overlays": {
            "fov_cones": [{"part_id": gnss["part_id"], "kind": "sky_cone", "origin_xyz_m": xyz, "axis_xyz": [0, 0, 1],
                           "half_angle_deg": 65.0, "range_m": 0.28, "status": "fail", "occlusion_pct": 42.5,
                           "occluding_parts": ["battery"]}],
            "magnetic_keepouts": [{"compass_part_id": gnss["part_id"], "center_xyz_m": xyz, "keepout_radius_m": 0.1,
                                   "keepout_radius_mm": 100.0, "nearest_source_id": "battery", "measured_distance_m": 0.1502,
                                   "measured_distance_mm": 150.2, "status": "pass"}],
        },
    }
    rows = [{"stack": "px4", "parameter": "SENS_BOARD_ROT", "old_value": None, "old_display": "stock / rev-base",
             "new_value": 0, "new_display": "0", "changed": True, "part_id": "fc-core",
             "meaning": "Board orientation in FRD body frame", "reboot_required": True},
            {"stack": "px4", "parameter": "EKF2_GPS_POS_X", "old_value": 0.0, "old_display": "0.0",
             "new_value": -0.055, "new_display": "-0.055", "changed": True, "part_id": gnss["part_id"],
             "meaning": "GNSS antenna lever arm", "reboot_required": False}]
    r["qgc_diff"] = {
        "schema": "musubi.studio.qgc-diff/1", "active_stack": "px4", "reboot_required": True, "reboot_params": ["SENS_BOARD_ROT"],
        "uart_allocations": [], "port_conflicts": [], "rows": rows,
        "stacks": {"px4": {"filename": "quadrotor-rev2-qgc-diff.params", "patch_content": "# Safe QGC Parameter Patch (PX4)\nSENS_BOARD_ROT 0\n",
                           "rows": [], "reboot_required": True, "reboot_count": 1, "changed_count": 2}},
        "forwarding_guide": {"qgc_forwarding_target": "127.0.0.1:14445", "steps": ["Keep QGC as the primary GCS."]},
    }
    r["rev_diff"] = {
        "schema": "musubi.studio.rev-diff/1", "has_diff": True, "from_revision": 1, "to_revision": 2,
        "part_diffs": [{"part_id": gnss["part_id"], "kind": gnss["kind"], "label": gnss["label"], "change": "moved",
                        "from_xyz_m": [xyz[0] - 0.04, xyz[1], xyz[2] - 0.03], "to_xyz_m": xyz, "distance_mm": 50.0,
                        "from_rpy_deg": [0, 0, 0], "to_rpy_deg": [0, 0, 0]}],
        "cog_diff": {"from_xyz_m": [-0.003, 0, -0.01], "to_xyz_m": [-0.001, 0, -0.008], "delta_mm": 2.8},
    }
    r["human_signoff_checklist"] = {
        "schema": "musubi.studio.human-signoff/1", "status": "HUMAN_REVIEW_REQUIRED", "agent_auto_pass_allowed": False,
        "sections": [{"id": "qgc_param_reboot", "title": "QGC Safe Patch & Reboot Approval", "requires_reboot": True,
                      "items": [{"id": "confirm_qgc_diff", "label": "Approve QGC diff patch", "checked": True},
                                {"id": "confirm_fc_reboot", "label": "Acknowledge [REBOOT] parameters", "checked": True}]}],
    }
    r["run_comparison"] = {"schema": "musubi.studio.run-comparison/1", "status": "FLIGHT_SINGLE", "is_static_check": False,
                           "comparable_drift": True}
    return r


def strip_reports(run):
    """Simulate a legacy or partial payload lacking the headless backend contract keys."""
    r = json.loads(json.dumps(run))
    for key in ("drc_report", "qgc_diff", "rev_diff", "bench_sheet", "run_comparison", "human_signoff_checklist"):
        r.pop(key, None)
    return r


def parked(run):
    """The same run with every frame at one spot: a bench / static check."""
    r = strip_reports(run)
    for f in r["frames"]:
        f["real_xyz_m"] = [0.0, 0.0, 0.0]
    r["iteration_diff"] = {"from_run_id": "baseline", "to_run_id": r["run_id"], "from_revision": 1, "to_revision": 2,
                           "rig_changes": ["GNSS moved 40 mm aft"],
                           "outcome_changes": {"from_verdict": "NOMINAL", "to_verdict": "ISSUES_FOUND",
                                               "from_max_divergence_m": 0.06, "to_max_divergence_m": 36.75,
                                               "from_safety_blocks": 0, "to_safety_blocks": 1}}
    return r


@unittest.skipUnless(NODE, "node is not installed")
class ReviewViewsUnderNode(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            store = StudioStore(tmp)
            state = store.state()
            catalog = state["asset_catalog"]
            # The first two seeded runs: a clean baseline and the run after a GNSS swap.
            base_id, swap_id = sorted(r["run_id"] for r in state["runs"])[:2]
            store.select(base_id)
            first = store.state()["active_run"]
            store.select(swap_id)
            second = store.state()["active_run"]
            px4 = store.export("px4", swap_id)
        moved = json.loads(json.dumps(first))
        moved["rig"]["revision_num"] = 0
        mover = next(p for p in moved["rig"]["parts"] if p["kind"] in ("gnss", "rtk_antenna"))
        mover["mount_xyz_m"] = [mover["mount_xyz_m"][0] - 0.05, mover["mount_xyz_m"][1], mover["mount_xyz_m"][2]]
        cls.mover = mover["part_id"]
        static_only = json.loads(json.dumps(second))
        static_only["iteration_diff"] = dict(parked(second)["iteration_diff"], comparison_status="STATIC_CHECK", comparable_drift=False)
        bare = strip_reports(second)
        cases = {
            "live_store": {"run": second},
            "plain": {"run": bare, "exports": {"px4": px4}, "compare": moved},
            "plain_loading": {"run": bare},
            "enriched": {"run": enrich(bare), "checked": {"qgc_param_reboot/confirm_qgc_diff": True}},
            "parked": {"run": parked(second)},
            "static_status": {"run": static_only},
        }
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            for name in ("ui.js", "m3.js"):
                shutil.copyfile(UI_DIR / name, work / name)
            (work / "package.json").write_text('{"type": "module"}\n')
            (work / "harness.mjs").write_text(HARNESS)
            (work / "fixtures.json").write_text(json.dumps({"catalog": catalog, "cases": cases}))
            done = subprocess.run([NODE, "harness.mjs", "fixtures.json"], cwd=work, capture_output=True, text=True, timeout=60)
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_every_view_renders_without_holes_or_urls(self):
        for name, o in self.out.items():
            self.assertFalse(o["bad"], name)
            self.assertIn("Agent ERC/DRC", o["html"], name)
            self.assertIn("Human Sign-Off", o["html"], name)
            self.assertIn("127.0.0.1:14445", o["html"], name)
            self.assertIn('data-signoff="', o["html"], name)

    def test_a_flight_run_is_not_static(self):
        self.assertFalse(self.out["plain"]["static"])
        self.assertNotIn("STATIC CHECK", self.out["plain"]["iter"])

    def test_a_parked_run_is_a_static_check_and_never_scored_as_a_drift(self):
        for name in ("parked", "static_status"):
            iter_html = self.out[name]["iter"]
            self.assertIn("STATIC CHECK", iter_html, name)
            self.assertIn("flight drift comparison N/A", iter_html, name)
            for word in ("IMPROVED", "REGRESSED", "Max Δ"):
                self.assertNotIn(word, iter_html, name)
        self.assertTrue(self.out["parked"]["static"])

    def test_without_a_report_the_drc_is_a_labelled_estimate(self):
        drc = self.out["plain"]["drc"]
        self.assertTrue(drc["estimate"])
        self.assertEqual(drc["ids"], DRC_IDS)
        self.assertEqual(drc["cli"], "PYTHONPATH=python python3 -m musubi_bench.cli --drc --json")
        self.assertIn("Studio estimate", self.out["plain"]["html"])

    def test_a_report_drives_the_drc_and_a_failed_report_is_never_shown_as_pass(self):
        drc = self.out["enriched"]["drc"]
        self.assertFalse(drc["estimate"])
        self.assertEqual(drc["ids"], DRC_IDS)
        self.assertEqual(drc["status"], "fail")
        self.assertEqual(drc["statuses"][4], "fail")
        self.assertEqual([c[1:] for c in drc["cones"]], [["sky_cone", "fail"]])
        self.assertEqual([k[1:] for k in drc["keepouts"]], [[150.2, "pass"]])

    def test_qgc_diff_gates_reboot_parameters(self):
        q = self.out["enriched"]["qgc"]
        self.assertEqual(q["source"], "report")
        self.assertEqual(q["rows"], [["SENS_BOARD_ROT", True], ["EKF2_GPS_POS_X", False]])
        self.assertTrue(q["rebootRequired"])
        self.assertTrue(q["patch"]["content"].startswith("# Safe QGC Parameter Patch"))
        self.assertIn("[REBOOT]", self.out["enriched"]["html"])
        plain = self.out["plain"]["qgc"]
        self.assertEqual(plain["source"], "export")
        self.assertTrue(plain["rows"])
        self.assertIsNone(plain["patch"])
        self.assertEqual(plain["target"], "127.0.0.1:14445")
        self.assertEqual(self.out["plain_loading"]["qgc"]["rows"], [])

    def test_rev_diff_ghosts_moved_parts(self):
        rev = self.out["enriched"]["rev"]
        self.assertEqual((rev["source"], rev["hasDiff"], rev["fromRev"], rev["toRev"]), ("report", True, 1, 2))
        self.assertEqual(rev["ghosts"], rev["arrows"])
        self.assertEqual(len(rev["ghosts"]), 1)
        self.assertEqual(rev["tag"], "Rev 1→2")
        fallback = self.out["plain"]["rev"]
        self.assertEqual(fallback["source"], "compare")
        self.assertIn(self.mover, fallback["ghosts"])
        self.assertIn(self.mover, fallback["arrows"])

    def test_human_sign_off_ignores_any_checked_state_in_the_payload(self):
        so = self.out["enriched"]["signoff"]
        self.assertEqual((so["done"], so["total"], so["complete"]), (1, 2, False))
        self.assertEqual(so["keys"], ["qgc_param_reboot/confirm_qgc_diff", "qgc_param_reboot/confirm_fc_reboot"])
        default = self.out["plain"]["signoff"]
        self.assertEqual((default["done"], default["total"]), (0, 6))

    def test_live_store_contracts_feed_every_ui_view_directly(self):
        live = self.out["live_store"]
        self.assertFalse(live["drc"]["estimate"])
        self.assertEqual(live["drc"]["ids"], DRC_IDS)
        self.assertEqual(live["qgc"]["source"], "report")
        self.assertTrue(live["qgc"]["rebootRequired"])
        self.assertEqual(live["qgc"]["target"], "127.0.0.1:14445")
        self.assertEqual(live["rev"]["source"], "report")
        self.assertEqual(live["bench"]["source"], "report")
        self.assertGreater(live["bench"]["caliper"], 0)
        self.assertEqual(live["signoff"]["done"], 0)
        self.assertGreaterEqual(live["signoff"]["total"], 5)

    def test_bench_sheet_is_generated_offline_for_an_unenriched_run(self):
        bench = self.out["plain"]["bench"]
        self.assertEqual(bench["source"], "estimate")
        self.assertGreater(bench["caliper"], 0)
        for heading in ("FC [0, 0, 0] FLU Caliper Offset Table", "Port / Bus Wiring Matrix", "Target CoG [mm]",
                        "Props-Off Attitude Sign Table"):
            self.assertIn(heading, bench["md"])
            self.assertIn(heading, bench["html"])
        self.assertTrue(bench["html"].startswith("<!doctype html>"))


if __name__ == "__main__":
    unittest.main()
