"""Headless UxV DRC, QGC safe patches and audits, the bench sheet and static-check comparisons."""

from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import Mock, patch

from musubi_bench import cli
from musubi_bench.bench_sheet import build_bench_sheet
from musubi_bench.catalog_loader import PRIVATE, catalog
from musubi_bench.drc import RULES, build_human_signoff, run_drc
from musubi_bench.fc_params import (audit_fc_params, build_qgc_diff, export_qgc_patch, export_rig_config,
                                    uart_allocations)
from musubi_bench.spatial import inspection, normalize_rig, part
from musubi_bench.studio_samples import sample_id, sample_rig
from musubi_bench.studio_store import ATTACHED, StudioStore, build_rev_diff, is_static_check

ROOT = Path(__file__).resolve().parents[2]
RULE_IDS = ["rotor_mount_clearance", "mass_cog_thrust", "bus_port_conflict", "frame_param_completeness",
            "sensor_fov_occlusion", "compass_magnetic_keepout"]
PROTECTED = re.compile(r"^(?:1\t1\t)?(?:CAL_|COMPASS_OFS|INS_ACCOFFS|INS_GYROFFS|RC|MC_|ATC_|MOT_)")
URL = re.compile(r"https?://")
NEW_FILES = ["python/musubi_bench/drc.py", "python/musubi_bench/bench_sheet.py", "python/musubi_bench/fc_params.py",
             "python/musubi_bench/studio_store.py", "python/musubi_bench/cli.py", "python/musubi_mcp/server.py",
             "python/musubi_mcp/tools.py", "python/musubi_mcp/tests/test_mcp_server.py",
             "python/musubi_bridges/cli.py", "docs/qgc-workflow.md", "tests/bench/test_drc_and_qgc.py"]


def edited(rig, **moves):
    """A renormalized copy with selected parts moved or rotated: part_id=(xyz, rpy)."""
    rig = deepcopy(rig)
    for p in rig["parts"]:
        if p["part_id"] in moves:
            xyz, rpy = moves[p["part_id"]]
            p["mount_xyz_m"] = list(xyz) if xyz is not None else p["mount_xyz_m"]
            p["mount_rpy_deg"] = list(rpy) if rpy is not None else p["mount_rpy_deg"]
    rig.pop("budget")
    return normalize_rig(rig)


def with_parts(rig, *extra, drop=()):
    rig = deepcopy(rig)
    rig["parts"] = [p for p in rig["parts"] if p["part_id"] not in drop] + list(extra)
    rig.pop("budget")
    return normalize_rig(rig)


def px4_dump(rig, **overrides):
    """A QGC-style full PX4 backup: header comments, other components and hundreds of keys."""
    params = dict(export_rig_config(rig, "px4")["parameters"])
    params.update(SYS_AUTOSTART=4001, GPS_1_CONFIG=201, GPS_2_CONFIG=0, EKF2_GPS_CTRL=7, SER_GPS1_BAUD=0,
                  CAL_ACC0_XOFF=0.0123, CAL_MAG0_ID=396825, RC1_MIN=1000, MC_ROLLRATE_P=0.15, MOT_ORDERING=0,
                  BAT1_N_CELLS=4)
    params.update({f"ZZ_UNUSED_{i:03}": i * 1.5e-3 for i in range(300)})
    params.update(overrides)
    lines = ["# Onboard parameters for Vehicle 1", "#", "# Stack: PX4 Pro", "# Vehicle: Multi-Rotor", "#",
             "# Vehicle-Id Component-Id Name Value Type"]
    for key, value in params.items():
        text = str(value) if isinstance(value, int) else f"{value:.9e}" if key.startswith("ZZ") else f"{value:.18f}"
        lines.append(f"1\t1\t{key}\t{text}\t{6 if isinstance(value, int) else 9}")
    lines += ["1\t100\tCAM_CAP_FBACK\t1\t6", "1\t100\tSENS_BOARD_ROT\t6\t6"]
    return "\n".join(lines) + "\n"


def ap_dump(rig, **overrides):
    params = dict(export_rig_config(rig, "ardupilot")["parameters"])
    params.update(SERIAL3_PROTOCOL=5, SERIAL3_BAUD=115, COMPASS_OFS_X=12.5, INS_ACCOFFS_X=0.01, ATC_RAT_RLL_P=0.135,
                  RC1_MIN=1100, MOT_SPIN_ARM=0.1, BATT_MONITOR=4)
    params.update({f"ZZ_UNUSED_{i:03}": i * 2e-4 for i in range(200)})
    params.update(overrides)
    return "#NOTE: saved backup\n" + "".join(f"{k},{v}\n" for k, v in params.items())


class DrcRuleTests(unittest.TestCase):
    def test_sample_rigs_pass_in_fixed_rule_order(self):
        report = run_drc(sample_rig(1))
        self.assertEqual(inspection(sample_rig(1))["verdict"], "NOMINAL")
        self.assertEqual(inspection(sample_rig(1))["events"], [])
        self.assertEqual([r["rule_id"] for r in report["rules"]], RULE_IDS)
        self.assertEqual([r[0] for r in RULES], RULE_IDS)
        self.assertEqual((report["schema"], report["passed"], report["exit_code"]), ("musubi.uxv.drc/1", True, 0))
        self.assertEqual(report["summary"], dict(error_count=0, warn_count=0, pass_count=6, total_rules=6))
        self.assertEqual(report["cli_command"], "PYTHONPATH=python python3 -m musubi_bench.cli --drc --json")
        self.assertEqual(report["violations"], [])
        for rule in report["rules"]:
            self.assertEqual((rule["status"], rule["severity"], rule["affected_parts"]), ("pass", "ok", []))
            self.assertEqual(set(rule), {"rule_id", "category", "label", "status", "severity", "detail",
                                         "affected_parts", "metrics"})
        balance = report["rules"][1]["metrics"]
        self.assertEqual((balance["total_mass_g"], balance["thrust_to_weight"], balance["cog_limit_mm"]),
                         (1697.0, 2.47, 28.0))
        cones = report["overlays"]["fov_cones"]
        self.assertEqual([(c["part_id"], c["kind"], c["occlusion_pct"]) for c in cones],
                         [("gnss-left", "sky_cone", 0.0), ("gnss-right", "sky_cone", 0.0), ("cam-front", "frustum", 0.0)])
        self.assertEqual(cones[0]["origin_xyz_m"], [-.055, .052, .145])
        self.assertEqual((cones[0]["axis_xyz"], cones[0]["half_angle_deg"], cones[0]["range_m"]), ([0., 0., 1.], 65., .35))
        self.assertEqual(cones[2]["axis_xyz"], [.866, 0., -.5])
        self.assertEqual(cones[2]["half_angle_deg"], 34.)
        mags = {z["compass_part_id"]: z for z in report["overlays"]["magnetic_keepouts"]}
        self.assertEqual(mags["gnss-left"]["compass_role"], "external_gnss_mag")
        self.assertEqual((mags["gnss-left"]["nearest_source_id"], mags["gnss-left"]["measured_distance_mm"]),
                         ("battery", 152.2))
        self.assertEqual((mags["fc-core"]["compass_role"], mags["fc-core"]["status"]), ("internal_fc_mag_backup", "pass"))
        self.assertLess(mags["fc-core"]["measured_distance_mm"], 100)
        self.assertEqual(report["rules"][5]["metrics"], dict(keepout_radius_mm=100.0, min_measured_mm=152.2))
        for n in (2, 3, 4):
            self.assertTrue(run_drc(sample_rig(n))["passed"], n)
        rover = run_drc(sample_rig(3))
        self.assertEqual(rover["rules"][3]["status"], "warn")
        self.assertEqual(rover["violations"][0]["code"], "DRC_IMU_SIDEWAYS")

    def test_report_is_deterministic_and_leaves_the_rig_untouched(self):
        rig = sample_rig(2)
        before = json.dumps(rig, sort_keys=True)
        first = json.dumps(run_drc(rig), sort_keys=True)
        self.assertEqual(first, json.dumps(run_drc(rig), sort_keys=True))
        self.assertEqual(before, json.dumps(rig, sort_keys=True))
        self.assertEqual(json.loads(first), run_drc(rig))
        self.assertIsNone(URL.search(first))

    def test_gnss_sky_cone_and_downward_occlusion(self):
        base = sample_rig(1)
        blocked = with_parts(base, part("lid", "compute_box", [-.055, .052, .2], connected_to="fc-core",
                                        binding="eth://lid"))
        report = run_drc(blocked)
        rule = report["rules"][4]
        self.assertEqual(rule["status"], "fail")
        cone = report["overlays"]["fov_cones"][0]
        self.assertEqual((cone["part_id"], cone["status"], cone["occluding_parts"]), ("gnss-left", "fail", ["lid"]))
        # The origin is the mount plus the unrotated face offset; only the axis follows the rotation.
        self.assertEqual(cone["origin_xyz_m"], [-.055, .052, .145])
        camera = run_drc(base)["overlays"]["fov_cones"][2]
        self.assertEqual(camera["origin_xyz_m"], [.175, 0., -.022])
        self.assertGreater(cone["occlusion_pct"], 15.)
        found = next(v for v in report["violations"] if v["rule_id"] == "sensor_fov_occlusion")
        self.assertEqual((found["code"], found["severity"], found["part_id"], found["interfering_part_id"]),
                         ("DRC_SENSOR_OCCLUSION", "error", "gnss-left", "lid"))
        self.assertEqual(found["metrics"]["occlusion_pct"], cone["occlusion_pct"])
        self.assertIn("gnss-left", rule["affected_parts"])
        self.assertFalse(report["passed"])
        small = with_parts(base, part("tag", "radio", [-.08, .08, .22], connected_to="compute-main",
                                      binding="serial://radio"))
        cone = run_drc(small)["overlays"]["fov_cones"][0]
        self.assertEqual(cone["status"], "warn")
        self.assertTrue(0 < cone["occlusion_pct"] <= 15.)
        flow = part("flow", "optical_flow", [.1, 0, -.02], connected_to="fc-core", binding="i2c://0x42")
        clear = run_drc(with_parts(base, flow))
        down = next(c for c in clear["overlays"]["fov_cones"] if c["part_id"] == "flow")
        self.assertEqual((down["kind"], down["axis_xyz"], down["half_angle_deg"], down["range_m"]),
                         ("downward_cone", [0., 0., -1.], 21., .3))
        self.assertEqual(down["origin_xyz_m"], [.1, 0., -.028])
        covered = run_drc(with_parts(base, flow, part("pack", "battery", [.1, 0, -.09], connected_to="fc-core",
                                                       binding="power://aux")))
        down = next(c for c in covered["overlays"]["fov_cones"] if c["part_id"] == "flow")
        self.assertEqual((down["status"], down["occluding_parts"]), ("fail", ["pack"]))

    def test_compass_keepout_against_high_current_parts(self):
        base = sample_rig(1)
        near = run_drc(edited(base, battery=([-.11, .1, .1], None)))
        rule = near["rules"][5]
        self.assertEqual(rule["status"], "fail")
        zone = near["overlays"]["magnetic_keepouts"][0]
        self.assertEqual((zone["compass_part_id"], zone["nearest_source_id"], zone["status"]), ("gnss-left", "battery", "fail"))
        self.assertAlmostEqual(zone["measured_distance_mm"], 28.4, delta=.2)
        found = next(v for v in near["violations"] if v["rule_id"] == "compass_magnetic_keepout")
        self.assertEqual((found["code"], found["severity"], found["interfering_part_id"]),
                         ("DRC_MAG_KEEPOUT", "error", "battery"))
        margin = run_drc(edited(base, battery=([0, 0, -.032 + .04], None)))
        statuses = {z["compass_part_id"]: z["status"] for z in margin["overlays"]["magnetic_keepouts"]}
        self.assertEqual(statuses["gnss-left"], "warn")
        self.assertEqual(margin["rules"][5]["status"], "warn")
        internal = run_drc(with_parts(base, drop=("gnss-left", "gnss-right")))
        zone = internal["overlays"]["magnetic_keepouts"][0]
        self.assertEqual((zone["compass_part_id"], zone["compass_role"], zone["status"]),
                         ("fc-core", "internal_fc_mag", "fail"))
        pdb = part("pdb", "mcu_node", [-.055, .052, .2], connected_to="fc-core", binding="smbus://pdb")
        self.assertEqual(run_drc(with_parts(base, pdb))["rules"][5]["status"], "fail")
        none = run_drc(with_parts(base, drop=("battery",)))
        self.assertEqual(none["rules"][5]["metrics"]["min_measured_mm"], None)
        self.assertEqual(none["rules"][5]["status"], "pass")

    def test_clearance_balance_ports_and_frame_rules(self):
        base = sample_rig(1)
        strike = run_drc(edited(base, **{"compute-main": ([.2287, .2287, .3], None)}))
        self.assertEqual(strike["rules"][0]["status"], "fail")
        self.assertIn("DRC_ROTOR_STRIKE", {v["code"] for v in strike["violations"]})
        overlap = run_drc(edited(base, **{"gnss-right": ([-.055, .03, .135], None)}))
        found = next(v for v in overlap["violations"] if v["code"] == "DRC_PART_OVERLAP")
        self.assertEqual((found["part_id"], found["interfering_part_id"], found["severity"]),
                         ("gnss-left", "gnss-right", "error"))
        heavy = deepcopy(base)
        heavy["parts"][-1]["mass_g"] = 2400
        heavy.pop("budget")
        report = run_drc(normalize_rig(heavy))
        self.assertEqual(report["rules"][1]["status"], "fail")
        self.assertEqual(report["violations"][0]["code"], "DRC_THRUST_MARGIN")
        crowded = with_parts(base, part("eye-a", "optical_flow", [.05, .05, -.01], connected_to="fc-core",
                                        binding="i2c://0x42"),
                             part("eye-b", "optical_flow", [.05, -.05, -.01], connected_to="fc-core",
                                  binding="i2c://0x42"))
        report = run_drc(crowded)
        self.assertEqual(report["rules"][2]["status"], "fail")
        self.assertEqual(report["rules"][2]["affected_parts"], ["eye-a", "eye-b"])
        rotated = edited(base, **{"fc-core": (None, [3, 4, 5])})
        report = run_drc(rotated)
        self.assertEqual(report["rules"][3]["status"], "fail")
        self.assertEqual(report["violations"][0]["code"], "DRC_BOARD_ROTATION")
        diff = build_qgc_diff(rotated)
        self.assertEqual(diff["stacks"]["px4"]["rows"], [])
        self.assertIn("No supported board rotation", diff["stacks"]["px4"]["error"])
        audit = audit_fc_params(base, "AHRS_ORIENTATION 6\nGPS_POS2_Y,-0.052")
        report = run_drc(base, param_audit=audit)
        self.assertEqual(report["rules"][3]["status"], "fail")
        self.assertEqual([v["metrics"]["parameter"] for v in report["violations"]], ["AHRS_ORIENTATION", "GPS_POS2_Y"])
        self.assertTrue(report["violations"][0]["metrics"]["reboot_required"])
        partial = run_drc(base, param_audit=audit_fc_params(base, "AHRS_ORIENTATION 0"))
        self.assertEqual((partial["passed"], partial["rules"][3]["status"]), (True, "warn"))

    def test_human_signoff_is_never_agent_approved(self):
        rig = sample_rig(1)
        moved = edited(rig, **{"gnss-right": ([-.015, -.052, .165], None)})
        rev = build_rev_diff(rig, moved)
        signoff = build_human_signoff(moved, build_qgc_diff(moved), rev)
        self.assertEqual((signoff["schema"], signoff["status"], signoff["agent_auto_pass_allowed"]),
                         ("musubi.studio.human-signoff/1", "HUMAN_REVIEW_REQUIRED", False))
        self.assertEqual([s["id"] for s in signoff["sections"]],
                         ["rev_geometry_intent", "qgc_param_reboot", "physical_bench_props_off"])
        self.assertEqual([i["id"] for s in signoff["sections"] for i in s["items"]],
                         ["confirm_3d_moves", "confirm_qgc_diff", "confirm_fc_reboot", "caliper_dims",
                          "wiring_antivib", "props_off_tilt_heading"])
        self.assertFalse(any(i["checked"] for s in signoff["sections"] for i in s["items"]))
        self.assertTrue(signoff["sections"][1]["requires_reboot"])
        self.assertIn("1 part change", signoff["sections"][0]["summary"])
        row = rev["part_diffs"][0]
        self.assertEqual((row["part_id"], row["change"], row["delta_xyz_mm"], row["distance_mm"]),
                         ("gnss-right", "moved", [40., 0., 30.], 50.))
        self.assertEqual(row["half_extents_m"], [.032, .032, .01])


class ParameterTests(unittest.TestCase):
    def test_existing_exports_still_audit_clean(self):
        rig = sample_rig(1)
        for stack in ("ardupilot", "px4", "ros2_urdf"):
            output = export_rig_config(rig, stack)
            if stack == "ros2_urdf":
                self.assertTrue(output["content"].startswith("<robot"))
                continue
            audit = audit_fc_params(rig, output["content"])
            self.assertTrue(audit["passed"] and audit["complete"])
            self.assertEqual(audit["checked_count"], len(output["parameters"]))
            self.assertEqual(audit["extended_checked_count"], 0)

    def test_uart_allocation_and_conflicts(self):
        definitions = catalog()
        for n in (1, 2):
            result = uart_allocations(sample_rig(n), definitions)
            self.assertEqual(result["port_conflicts"], [])
            left = result["allocations"][0]
            self.assertEqual((left["part_id"], left["host_id"], left["bus"], left["port_label"], left["baud"]),
                             ("gnss-left", "fc-core", "uart", "GPS1", 115200))
            self.assertEqual(left["px4_params"], {"GPS_1_CONFIG": 201, "SER_GPS1_BAUD": 115200})
            self.assertEqual(left["ardupilot_params"], {"SERIAL3_PROTOCOL": 5, "SERIAL3_BAUD": 115, "GPS1_TYPE": 1})
            right = result["allocations"][1]
            self.assertEqual((right["host_id"], right["px4_params"], right["conflict"]), ("compute-main", {}, False))
        dual = edited(sample_rig(1))
        dual["parts"][3].update(connected_to="fc-core", binding="serial://gps2?baud=230400")
        rows = {r["part_id"]: r for r in uart_allocations(dual, definitions)["allocations"]}
        self.assertEqual(rows["gnss-right"]["px4_params"], {"GPS_2_CONFIG": 202, "SER_GPS2_BAUD": 230400})
        self.assertEqual(rows["gnss-right"]["ardupilot_params"],
                         {"SERIAL4_PROTOCOL": 5, "SERIAL4_BAUD": 230, "GPS2_TYPE": 1})
        ranger = part("range", "lidar", [.05, 0, -.03], connected_to="fc-core", binding="uart://telem2")
        rows = {r["part_id"]: r for r in uart_allocations(with_parts(sample_rig(1), ranger), definitions)["allocations"]}
        self.assertEqual((rows["range"]["port_label"], rows["range"]["px4_params"]), ("TELEM2", {}))
        self.assertEqual(rows["range"]["ardupilot_params"], {"SERIAL2_PROTOCOL": 9, "SERIAL2_BAUD": 115})
        clash = with_parts(sample_rig(1),
                           part("eye-a", "optical_flow", [.05, .05, -.01], connected_to="fc-core", binding="i2c://0x42"),
                           part("eye-b", "optical_flow", [.05, -.05, -.01], connected_to="fc-core", binding="i2c://66"),
                           part("gps-x", "gnss", [-.1, 0, .14], connected_to="fc-core", binding="serial://gps1"),
                           part("can-a", "mcu_node", [-.1, .1, 0], connected_to="fc-core", binding="can://1"),
                           part("can-b", "mcu_node", [-.1, -.1, 0], connected_to="fc-core", binding="can://1"),
                           part("dup-a", "radio", [.1, .1, .05], connected_to="compute-main", binding="usb://radio"),
                           part("dup-b", "radio", [.1, -.1, .05], connected_to="compute-main", binding="usb://radio"))
        result = uart_allocations(clash, definitions)
        kinds = {(c["kind"], tuple(c["part_ids"])) for c in result["port_conflicts"]}
        self.assertIn(("i2c_address", ("eye-a", "eye-b")), kinds)
        self.assertIn(("duplicate_endpoint", ("dup-a", "dup-b")), kinds)
        self.assertNotIn("can-a", {pid for c in result["port_conflicts"] for pid in c["part_ids"]})
        rows = {r["part_id"]: r for r in result["allocations"]}
        self.assertEqual((rows["gps-x"]["port_label"], rows["gnss-left"]["port_label"]), ("GPS1", "GPS2"))
        # GNSS instances follow GPS port order, and the lever arms follow the instances.
        self.assertEqual((rows["gps-x"]["px4_params"], rows["gnss-left"]["px4_params"]),
                         ({"GPS_1_CONFIG": 201, "SER_GPS1_BAUD": 115200}, {"GPS_2_CONFIG": 202, "SER_GPS2_BAUD": 115200}))
        ap = export_qgc_patch(clash, "ardupilot")["parameters"]
        self.assertEqual([ap[k] for k in ("GPS1_TYPE", "GPS_POS1_X", "GPS2_TYPE", "GPS_POS2_Y")], [1, -.1, 1, -.052])
        self.assertEqual(export_qgc_patch(clash, "px4")["parameters"]["EKF2_GPS_POS_X"], -.1)
        lone = edited(sample_rig(1))
        lone["parts"][2]["binding"] = "serial://gps2"
        row = uart_allocations(normalize_rig(lone, asset_catalog=definitions), definitions)["allocations"][0]
        self.assertEqual((row["port_label"], row["px4_params"]), ("GPS2", {"GPS_1_CONFIG": 202, "SER_GPS2_BAUD": 115200}))
        self.assertTrue(rows["eye-a"]["conflict"])
        self.assertEqual(rows["eye-a"]["port_label"], "0x42")
        named = edited(sample_rig(1))
        named["parts"][2]["binding"] = "serial://gps1"
        named["parts"][3].update(connected_to="fc-core", binding="serial://gps1")
        result = uart_allocations(named, definitions)
        self.assertEqual([c["kind"] for c in result["port_conflicts"]], ["duplicate_endpoint", "serial_port"])
        full = with_parts(sample_rig(1), *(part(f"r{i}", "radio", [.1, .02 * i, .05], connected_to="fc-core",
                                                binding=f"serial://port{i}") for i in range(4)))
        exhausted = [c for c in uart_allocations(full, definitions)["port_conflicts"] if c["kind"] == "port_exhausted"]
        self.assertEqual(exhausted[0]["part_ids"], ["r3"])
        # TELEM3/TELEM4 numbering is board-specific: allocated and conflict-checked, but no parameters.
        late = with_parts(sample_rig(1), part("range", "lidar", [.05, 0, -.03], connected_to="fc-core",
                                              binding="uart://telem3"))
        row = next(r for r in uart_allocations(late, definitions)["allocations"] if r["part_id"] == "range")
        self.assertEqual((row["port_label"], row["px4_params"], row["ardupilot_params"]), ("TELEM3", {}, {}))

    def test_safe_patch_formats_and_preserved_parameters(self):
        rig = sample_rig(1)
        px4 = export_qgc_patch(rig, "px4")
        lines = px4["content"].splitlines()
        self.assertEqual(lines[0], "# Musubi Studio Safe QGC Parameter Patch (PX4)")
        self.assertIn("# Vehicle-Id Component-Id Name Value Type", lines)
        rows = [line.split("\t") for line in lines if not line.startswith("#")]
        self.assertTrue(all(len(r) == 5 and r[:2] == ["1", "1"] for r in rows))
        types = {r[2]: r[4] for r in rows}
        self.assertEqual([types[k] for k in ("SENS_BOARD_ROT", "GF_ACTION", "GPS_1_CONFIG", "SER_GPS1_BAUD")], ["6"] * 4)
        # ArduPilot GNSS types come only from receivers wired to the flight controller.
        self.assertIn("GPS2_TYPE", export_rig_config(rig, "ardupilot")["parameters"])
        ap = export_qgc_patch(rig, "ardupilot")["parameters"]
        self.assertEqual({k: v for k, v in ap.items() if k.endswith("_TYPE")}, {"GPS1_TYPE": 1})
        self.assertEqual([types[k] for k in ("EKF2_GPS_POS_Y", "GF_MAX_VER_DIST", "GF_MAX_HOR_DIST")], ["9"] * 3)
        self.assertEqual(set(px4["parameters"]), {r[2] for r in rows})
        self.assertIn("# [DIFF] EKF2_GPS_POS_Y: stock / rev-base -> -0.052", lines)
        self.assertEqual([line for line in lines if line.startswith("# [REBOOT REQUIRED]")],
                         ["# [REBOOT REQUIRED] SENS_BOARD_ROT", "# [REBOOT REQUIRED] GPS_1_CONFIG"])
        self.assertNotIn("SYS_AUTOSTART", px4["parameters"])
        self.assertEqual((px4["target"], px4["filename"]), ("px4_patch", "quadrotor-rev1-qgc-diff.params"))
        self.assertEqual(export_rig_config(rig, "px4_patch"), px4)
        self.assertTrue(audit_fc_params(rig, px4["content"])["passed"])
        ap = export_rig_config(rig, "ardupilot_patch")
        lines = ap["content"].splitlines()
        self.assertEqual(lines[0], "# Musubi Studio Safe Parameter Patch (ArduPilot)")
        self.assertEqual(ap["filename"], "quadrotor-rev1-mp-diff.param")
        self.assertIn("SERIAL3_PROTOCOL,5", lines)
        self.assertIn("# [REBOOT REQUIRED] AHRS_ORIENTATION", lines)
        self.assertNotIn("FRAME_CLASS", ap["parameters"])
        self.assertTrue(audit_fc_params(rig, ap["content"])["passed"])
        for patch_text in (px4["content"], ap["content"]):
            self.assertFalse([line for line in patch_text.splitlines() if PROTECTED.match(line)])
            self.assertIsNone(URL.search(patch_text))

    def test_patch_against_backup_and_previous_revision(self):
        rig = sample_rig(1)
        same = export_qgc_patch(rig, "px4", baseline_param_text=px4_dump(rig))
        self.assertEqual(same["parameters"], {})
        self.assertIn("# No parameter changes against the baseline.", same["content"])
        drifted = px4_dump(rig, EKF2_GPS_POS_Y=.052, SYS_AUTOSTART=6001)
        patch = export_qgc_patch(rig, "px4", baseline_param_text=drifted)
        self.assertEqual(patch["parameters"], {"EKF2_GPS_POS_Y": -.052})
        self.assertIn("# [DIFF] EKF2_GPS_POS_Y: 0.052 -> -0.052", patch["content"])
        self.assertFalse([line for line in patch["content"].splitlines() if PROTECTED.match(line)])
        ap = export_qgc_patch(rig, "ardupilot", baseline_param_text=ap_dump(rig, FRAME_CLASS=2))
        self.assertEqual(ap["parameters"], {"FRAME_CLASS": 1})
        self.assertEqual(ap["reboot_params"], ["FRAME_CLASS"])
        self.assertIn("# [REBOOT REQUIRED] FRAME_CLASS", ap["content"])
        with self.assertRaises(ValueError):
            export_qgc_patch(rig, "px4", baseline_param_text=ap_dump(rig))
        with self.assertRaises(ValueError):
            export_qgc_patch(rig, "inav")
        moved = edited(rig, **{"gnss-left": ([-.015, .052, .135], None), "fc-core": (None, [0, 0, 90])})
        px4 = export_qgc_patch(moved, "px4", prev_rig=rig)
        self.assertEqual(px4["parameters"], {"SENS_BOARD_ROT": 6, "EKF2_GPS_POS_X": -.015})
        self.assertEqual(px4["reboot_params"], ["SENS_BOARD_ROT"])
        diff = build_qgc_diff(moved, prev_rig=rig)
        self.assertEqual(diff["stacks"]["px4"]["changed_count"], 2)
        row = next(r for r in diff["rows"] if r["parameter"] == "SENS_BOARD_ROT")
        self.assertEqual((row["old_value"], row["new_value"], row["changed"], row["reboot_required"], row["part_id"]),
                         (0, 6, True, True, "fc-core"))
        unchanged = next(r for r in diff["rows"] if r["parameter"] == "GF_ACTION")
        self.assertFalse(unchanged["changed"])

    def test_qgc_diff_contract(self):
        diff = build_qgc_diff(sample_rig(1))
        self.assertEqual(set(diff), {"schema", "rig_id", "revision_num", "active_stack", "reboot_required",
                                     "reboot_params", "uart_allocations", "port_conflicts", "rows", "stacks",
                                     "forwarding_guide", "props_off_attitude_spec"})
        self.assertEqual((diff["schema"], diff["active_stack"], diff["reboot_params"]),
                         ("musubi.studio.qgc-diff/1", "px4", ["SENS_BOARD_ROT", "GPS_1_CONFIG"]))
        row = diff["rows"][0]
        self.assertEqual(set(row), {"stack", "parameter", "old_value", "old_display", "new_value", "new_display",
                                    "changed", "part_id", "meaning", "reboot_required"})
        self.assertEqual((row["parameter"], row["old_value"], row["old_display"], row["meaning"]),
                         ("SENS_BOARD_ROT", None, "stock / rev-base", "Board orientation in FRD body frame"))
        for stack, name in (("px4", "quadrotor-rev1-qgc-diff.params"), ("ardupilot", "quadrotor-rev1-mp-diff.param")):
            entry = diff["stacks"][stack]
            self.assertEqual(entry["filename"], name)
            self.assertEqual(entry["changed_count"], sum(r["changed"] for r in entry["rows"]))
            self.assertEqual(entry["reboot_count"], 2)
        guide = diff["forwarding_guide"]
        self.assertEqual((guide["mode"], guide["egress_bytes"], guide["qgc_forwarding_target"]),
                         ("read_only_co_observation", 0, "127.0.0.1:14445"))
        self.assertIn("--qgc-forwarding", guide["bridge_command"])
        self.assertEqual([c["id"] for c in diff["props_off_attitude_spec"]["checks"]],
                         ["pitch_sign", "roll_sign", "heading_align"])
        self.assertIsNone(URL.search(json.dumps(diff)))
        self.assertEqual(build_qgc_diff(sample_rig(1), active_stack="ardupilot")["reboot_params"],
                         ["AHRS_ORIENTATION", "SERIAL3_PROTOCOL"])

    def test_full_backup_audit_and_drift(self):
        rig = sample_rig(1)
        expected = len(export_rig_config(rig, "px4")["parameters"])
        audit = audit_fc_params(rig, px4_dump(rig))
        self.assertEqual((audit["passed"], audit["complete"], audit["detected_stack"]), (True, True, "px4"))
        self.assertEqual(audit["extended_checked_count"], 3)
        self.assertEqual(audit["checked_count"], expected + 3)
        bad = audit_fc_params(rig, px4_dump(rig, SYS_AUTOSTART=6001, EKF2_GPS_CTRL=0, EKF2_GPS_POS_Y=.052))
        found = {f["parameter"]: f for f in bad["findings"]}
        self.assertEqual(found["SYS_AUTOSTART"]["kind"], "PARAM_AIRFRAME_MISMATCH")
        self.assertEqual((found["SYS_AUTOSTART"]["expected"], found["SYS_AUTOSTART"]["expected_range"]),
                         (None, [4000, 4999]))
        self.assertIsNone(found["EKF2_GPS_CTRL"]["expected"])
        self.assertEqual(found["EKF2_GPS_CTRL"]["kind"], "PARAM_GPS_FUSION_MISMATCH")
        self.assertIn("FLU vs FRD sign flip", found["EKF2_GPS_POS_Y"]["detail"])
        self.assertEqual({k: f["reboot_required"] for k, f in found.items()},
                         {"SYS_AUTOSTART": True, "EKF2_GPS_CTRL": True, "EKF2_GPS_POS_Y": False})
        dual = edited(rig)
        dual["parts"][3].update(connected_to="fc-core", binding="serial:///dev/ttyACM1")
        missing = audit_fc_params(dual, px4_dump(dual))
        self.assertEqual([(f["kind"], f["parameter"], f["part_id"], f["reboot_required"]) for f in missing["findings"]],
                         [("PARAM_PORT_MISMATCH", "GPS_2_CONFIG", "gnss-right", True)])
        ap = audit_fc_params(rig, ap_dump(rig))
        self.assertEqual((ap["passed"], ap["complete"], ap["detected_stack"]), (True, True, "ardupilot"))
        ap = audit_fc_params(rig, ap_dump(rig, FRAME_CLASS=2, SERIAL3_PROTOCOL=2))
        self.assertEqual(sorted((f["kind"], f["parameter"]) for f in ap["findings"]),
                         [("PARAM_CONFIG_MISMATCH", "FRAME_CLASS"), ("PARAM_PORT_MISMATCH", "SERIAL3_PROTOCOL")])
        self.assertTrue(all(f["reboot_required"] for f in ap["findings"]))
        for text in ("", "# only comments\n", "SENS_BOARD_ROT nan", "SENS_BOARD_ROT inf", "bad row with extras",
                     "FENCE_ENABLE 0\nFENCE_ENABLE 1", "SENS_BOARD_ROT 0\nAHRS_ORIENTATION 0",
                     "1\t1\tSENS_BOARD_ROT\t0\t6\n2\t1\tGF_ACTION\t2\t6", "SENS_BOARD_ROT zero"):
            with self.assertRaises(ValueError):
                audit_fc_params(rig, text)


class BenchSheetTests(unittest.TestCase):
    def test_sheet_contract_offsets_and_wiring(self):
        rig = sample_rig(1)
        sheet = build_bench_sheet(rig, qgc_diff=build_qgc_diff(rig), drc_report=run_drc(rig))
        self.assertEqual(set(sheet), {"schema", "rig_id", "rig_name", "chassis", "revision_num", "origin_note",
                                      "reference_part_id", "reference_mount_xyz_m", "target_cog_mm", "total_mass_g",
                                      "caliper_rows", "wiring_matrix", "props_off_checks", "filename_md",
                                      "filename_html", "markdown", "html"})
        self.assertEqual(sheet["schema"], "musubi.studio.bench-sheet/1")
        self.assertEqual((sheet["reference_part_id"], sheet["reference_mount_xyz_m"]), ("fc-core", [0., 0., .02]))
        self.assertEqual(sheet["total_mass_g"], 1697.)
        self.assertEqual(sheet["target_cog_mm"], dict(x_mm=3.5, y_mm=0., z_mm=-15.6, xy_offset_mm=3.5, xy_limit_mm=28.))
        row = next(r for r in sheet["caliper_rows"] if r["part_id"] == "gnss-left")
        self.assertEqual(row, dict(part_id="gnss-left", label="Port Mast GNSS", kind="gnss", fwd_x_mm=-55.,
                                   left_y_mm=52., up_z_mm=115., body_xyz_mm=[-55., 52., 135.], rpy_deg=[0., 0., 0.],
                                   orientation_arrow="Fwd +X (0, 0, 0 deg)", mass_g=32.))
        camera = next(r for r in sheet["caliper_rows"] if r["part_id"] == "cam-front")
        self.assertEqual(camera["orientation_arrow"], "Fwd +X (0, -30, 0 deg)")
        wiring = sheet["wiring_matrix"][0]
        self.assertEqual((wiring["host_port"], wiring["device_id"], wiring["address_or_baud"]),
                         ("fc-core : UART1 (GPS1)", "gnss-left", "115200 bps"))
        self.assertEqual(wiring["qgc_params"], "PX4: GPS_1_CONFIG=201, SER_GPS1_BAUD=115200 | "
                                               "AP: SERIAL3_PROTOCOL=5, SERIAL3_BAUD=115, GPS1_TYPE=1")
        self.assertEqual([c["id"] for c in sheet["props_off_checks"]],
                         ["caliper_offsets", "harness_strain", "compass_keepout", "attitude_pitch_roll",
                          "heading_ned_enu"])
        self.assertEqual((sheet["filename_md"], sheet["filename_html"]),
                         ("quadrotor-rev1-bench-sheet.md", "quadrotor-rev1-bench-sheet.html"))
        self.assertTrue(sheet["html"].startswith("<!doctype html><html"))
        self.assertTrue(sheet["html"].rstrip().endswith("</html>"))
        self.assertIn("@page", sheet["html"])
        self.assertIn("SER_GPS1_BAUD=115200 \\| AP:", sheet["markdown"])
        self.assertIn("Agent DRC: PASS", sheet["markdown"])
        for text in (sheet["html"], sheet["markdown"]):
            self.assertIsNone(URL.search(text))
            self.assertNotIn("<script", text)
        self.assertEqual(sheet, build_bench_sheet(rig, qgc_diff=build_qgc_diff(rig), drc_report=run_drc(rig)))
        boat = build_bench_sheet(sample_rig(4))
        self.assertIsNone(boat["reference_part_id"])
        self.assertIn("no flight controller", boat["origin_note"])
        self.assertEqual(boat["caliper_rows"][0]["body_xyz_mm"], [-70., 0., 270.])


class StoreContractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StudioStore(tmp.name)

    def flight(self, title, rig=None, baseline=None, offset=0.):
        frames = [dict(t_s=t, real_xyz_m=[t, 0, 2], ghost_xyz_m=[t + offset, 0, 2]) for t in range(4)]
        return self.store.record(title, frames, rig, baseline)["run_id"]

    def test_entries_and_attached_contracts_are_deterministic(self):
        state = self.store.state()
        self.assertEqual({(e["run_kind"], e["is_static_check"]) for e in state["runs"]}, {("flight", False)})
        run = state["active_run"]
        for key in ATTACHED:
            self.assertIn(key, run)
        self.assertEqual(run["drc_report"]["rig_id"], "survey-2")
        self.assertTrue(run["drc_report"]["passed"])
        comparison = run["run_comparison"]
        self.assertEqual((comparison["status"], comparison["comparable_drift"], comparison["compared_run_id"]),
                         ("REGRESSED", True, sample_id(1)))
        diff = run["iteration_diff"]
        self.assertEqual((diff["comparison_status"], diff["comparable_drift"]), ("REGRESSED", True))
        for key in ("from_run_id", "to_run_id", "from_revision", "to_revision", "rig_changes", "outcome_changes"):
            self.assertIn(key, diff)
        self.assertEqual(set(diff["outcome_changes"]), {"from_verdict", "to_verdict", "from_max_divergence_m",
                                                        "to_max_divergence_m", "from_safety_blocks", "to_safety_blocks"})
        self.assertEqual((run["rev_diff"]["from_rig_id"], run["rev_diff"]["has_diff"]), ("survey-1", False))
        first = self.store.get(sample_id(1))
        self.assertEqual(first, self.store.get(sample_id(1)))
        self.assertEqual(json.dumps(first, sort_keys=True), json.dumps(self.store.get(sample_id(1)), sort_keys=True))
        self.assertEqual(first["run_comparison"]["status"], "FLIGHT_SINGLE")
        self.assertEqual(first["rev_diff"]["has_diff"], False)
        cog = first["rev_diff"]["cog_diff"]
        self.assertEqual((cog["from_xyz_m"], cog["delta_mm"]), (cog["to_xyz_m"], 0.))
        self.assertEqual(json.loads(json.dumps(state["active_run"])), state["active_run"])
        for run_id in (sample_id(n) for n in range(1, 5)):
            run = self.store.get(run_id)
            self.assertFalse(run["human_signoff_checklist"]["agent_auto_pass_allowed"])
            self.assertIsNone(URL.search(json.dumps({k: run[k] for k in ATTACHED})))
        stale = self.store.get(sample_id(3))
        path = self.store.path(sample_id(3))
        saved = json.loads(path.read_text())
        saved.update(drc_report=dict(passed=False), run_comparison=dict(status="IMPROVED"), bench_sheet={})
        path.write_text(json.dumps(saved))
        self.assertEqual(self.store.get(sample_id(3)), stale)

    def test_static_checks_never_count_as_flight_drift(self):
        one = self.store.compose(sample_rig(1))
        static = self.store.get(one["run_id"])
        entry = next(e for e in self.store.state()["runs"] if e["run_id"] == one["run_id"])
        self.assertEqual((entry["run_kind"], entry["is_static_check"]), ("static_check", True))
        self.assertTrue(is_static_check(static))
        comparison = static["run_comparison"]
        self.assertEqual((comparison["status"], comparison["badge_label"], comparison["comparable_drift"],
                          comparison["is_static_check"], comparison["travel_distance_m"]),
                         ("STATIC_CHECK", "STATIC CHECK", False, True, 0.))
        self.assertIsNone(comparison["delta_divergence_m"])
        diff = static["iteration_diff"]
        self.assertEqual((diff["from_run_id"], diff["comparison_status"], diff["comparable_drift"]),
                         (sample_id(2), "STATIC_CHECK", False))
        self.assertEqual((static["rev_diff"]["from_rig_id"], static["rev_diff"]["has_diff"]), ("survey-2", False))
        rig = static["rig"]
        first_flight = self.flight("Hover on Rev 2")
        params = self.store.export("px4", first_flight)["content"]
        self.store.audit(params, first_flight, record_run=True)
        moved = deepcopy(rig)
        gnss = next(p for p in moved["parts"] if p["part_id"] == "gnss-right")
        gnss["mount_xyz_m"] = [-.015, -.052, .165]
        two = self.store.compose(moved)
        second = self.store.get(two["run_id"])
        rev = second["rev_diff"]
        self.assertEqual((rev["from_rig_id"], rev["to_rig_id"], rev["has_diff"]), (one["rig_id"], two["rig_id"], True))
        self.assertEqual([(d["part_id"], d["change"], d["distance_mm"]) for d in rev["part_diffs"]],
                         [("gnss-right", "moved", 50.)])
        qgc = second["qgc_diff"]
        self.assertEqual(qgc["stacks"]["px4"]["changed_count"], 0)
        self.assertEqual(sorted(r["parameter"] for r in qgc["stacks"]["ardupilot"]["rows"] if r["changed"]),
                         ["GPS_POS2_X", "GPS_POS2_Z"])
        self.assertIn("1 part change", second["human_signoff_checklist"]["sections"][0]["summary"])
        later = self.flight("Hover on Rev 3")
        run = self.store.get(later)
        # The newest Rev 2 run is the recorded parameter check; the comparison skips it for the earlier flight.
        self.assertEqual(run["iteration_diff"]["from_run_id"], first_flight)
        self.assertEqual((run["run_comparison"]["status"], run["run_comparison"]["comparable_drift"]), ("UNCHANGED", True))
        self.assertEqual(run["iteration_diff"]["comparison_status"], "UNCHANGED")
        worse = self.store.get(self.flight("Drifting hover", offset=.5))
        self.assertEqual(worse["run_comparison"]["status"], "REGRESSED")
        pinned = self.store.get(self.flight("Pinned to bench check", baseline=one["run_id"]))
        self.assertEqual((pinned["run_comparison"]["status"], pinned["run_comparison"]["comparable_drift"]),
                         ("BASELINE_STATIC", False))
        self.assertEqual(pinned["iteration_diff"]["comparison_status"], "BASELINE_STATIC")

    def test_flight_without_an_earlier_flight_skips_static_parents(self):
        one = self.store.compose(sample_rig(1))
        rig = self.store.get(one["run_id"])["rig"]
        moved = deepcopy(rig)
        moved["parts"][0]["mount_rpy_deg"] = [0, 0, 90]
        self.store.compose(moved)
        run = self.store.get(self.flight("First flight on Rev 3"))
        self.assertNotIn("iteration_diff", run)
        self.assertEqual((run["run_comparison"]["status"], run["run_comparison"]["compared_run_id"]),
                         ("FLIGHT_SINGLE", None))
        self.assertEqual(run["rev_diff"]["part_diffs"][0]["change"], "rotated")
        self.assertEqual([r["parameter"] for r in run["qgc_diff"]["rows"] if r["changed"]], ["SENS_BOARD_ROT"])
        self.assertTrue(run["qgc_diff"]["reboot_required"])
        for stack in ("px4", "ardupilot"):
            exported = self.store.export(stack + "_patch", run["run_id"])
            self.assertEqual(exported["content"], run["qgc_diff"]["stacks"][stack]["patch_content"])
        self.assertEqual(self.store.export("px4_patch", run["run_id"])["parameters"], {"SENS_BOARD_ROT": 6})

    def test_unsupported_board_rotation_degrades_without_breaking_state(self):
        rig = edited(sample_rig(1), **{"fc-core": (None, [3, 4, 5])})
        self.store.compose(rig)
        run = self.store.state()["active_run"]
        self.assertEqual(run["drc_report"]["rules"][3]["status"], "fail")
        self.assertIsNotNone(run["qgc_diff"]["stacks"]["px4"]["error"])
        self.assertTrue(run["bench_sheet"]["markdown"].startswith("# 1-Page Bench Wiring & Caliper Sheet"))


class CommandLineTests(unittest.TestCase):
    def run_cli(self, *argv):
        output = io.StringIO()
        with redirect_stdout(output):
            code = cli.main(list(argv))
        return code, output.getvalue()

    def test_drc_and_bench_sheet_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            code, out = self.run_cli("--drc", "--json", "--studio-dir", tmp)
            report = json.loads(out)
            self.assertEqual((code, report["passed"], report["rig_id"]), (0, True, "survey-2"))
            code, out = self.run_cli("--drc", "--studio-dir", tmp, "--run-id", sample_id(3))
            self.assertEqual(code, 0)
            self.assertIn("[WARN] frame_param_completeness", out)
            rig = edited(sample_rig(1), battery=([-.11, .1, .1], None))
            path = Path(tmp) / "rig.json.in"
            path.write_text(json.dumps(rig))
            code, out = self.run_cli("--drc", "--json", "--rig", str(path))
            self.assertEqual((code, json.loads(out)["rules"][5]["status"]), (1, "fail"))
            params = Path(tmp) / "saved.params"
            params.write_text("1\t1\tSENS_BOARD_ROT\t6\t6\n")
            code, out = self.run_cli("--drc", "--json", "--studio-dir", tmp, "--run-id", sample_id(1),
                                     "--params", str(params))
            self.assertEqual((code, json.loads(out)["violations"][0]["code"]), (1, "DRC_PARAM_MISMATCH"))
            target = Path(tmp) / "sheet.html"
            code, out = self.run_cli("--bench-sheet", "--format", "html", "--studio-dir", tmp, "--run-id",
                                     sample_id(1), "--out", str(target))
            self.assertEqual((code, out), (0, ""))
            self.assertEqual(target.read_text(), StudioStore(tmp).get(sample_id(1))["bench_sheet"]["html"])
            code, out = self.run_cli("--bench-sheet", "--json", "--rig", str(path))
            self.assertEqual(json.loads(out)["schema"], "musubi.studio.bench-sheet/1")
            code, out = self.run_cli("--bench-sheet", "--studio-dir", tmp)
            self.assertTrue(out.startswith("# 1-Page Bench Wiring & Caliper Sheet"))
            for argv in (["--json"], ["--drc", "--sample"], ["--drc", "--rig", str(path), "--run-id", sample_id(1)],
                         ["--drc", "--studio-dir", tmp, "--run-id", "missing"], ["--drc", "--format", "pdf"]):
                with self.assertRaises(SystemExit) as exit_info, redirect_stdout(io.StringIO()), \
                        patch("sys.stderr", io.StringIO()):
                    cli.main(argv)
                self.assertEqual(exit_info.exception.code, 2, argv)

    def test_qgc_forwarding_bridge_preset_is_receive_only(self):
        from musubi_bridges import cli as bridge_cli
        client = Mock(**{"ingest.return_value": {"ok": True}})
        for argv, bind in ((["--qgc-forwarding"], ("127.0.0.1", 14445)), ([], ("127.0.0.1", 14550)),
                           (["--qgc-forwarding", "--bind", "127.0.0.1:15000"], ("127.0.0.1", 15000))):
            output = io.StringIO()
            with patch.object(bridge_cli, "make_node_client", return_value=client), \
                    patch.object(bridge_cli.MavlinkUdpBridge, "run") as run, redirect_stdout(output):
                code = bridge_cli.main(["mavlink-udp", *argv, "--max-frames", "0", "--node-unix", "synthetic.sock"])
            run.assert_called_once_with(*bind, max_frames=0)
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(output.getvalue())["egress_packets_sent"], 0)


class PublicSurfaceTests(unittest.TestCase):
    def test_new_files_are_clean_and_read_only(self):
        for rel in NEW_FILES:
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(PRIVATE.search(text), rel)
            self.assertIsNone(re.search(r"(?:https?:)?//(?:cdn|unpkg[.]|[^/\s]*[.]cdn[.]|(?:[^/\s]+[.])?jsdelivr[.]net)",
                                        text.lower()), rel)
        for rel in ("python/musubi_bench/drc.py", "python/musubi_bench/bench_sheet.py",
                    "python/musubi_bench/fc_params.py", "python/musubi_bench/studio_store.py", "docs/qgc-workflow.md"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(URL.search(text), rel)
            for token in ("import socket", "sendto(", "serial.Serial", "time.time(", "uuid4("):
                self.assertNotIn(token, text, rel)
        for rel in ("python/musubi_bench/drc.py", "python/musubi_bench/bench_sheet.py", "python/musubi_bench/fc_params.py"):
            text = (ROOT / rel).read_text(encoding="utf-8")
            for token in ("PARAM_SET", "COMMAND_LONG", "MISSION_ITEM", "now_ms"):
                self.assertNotIn(token, text, rel)
        doc = (ROOT / "docs/qgc-workflow.md").read_text(encoding="utf-8")
        for text in ("127.0.0.1:14445", "--qgc-forwarding", "[REBOOT REQUIRED]", "egress=0", "props-off", "--drc"):
            self.assertIn(text, doc)


if __name__ == "__main__":
    unittest.main()
