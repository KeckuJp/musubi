"""Four-domain Studio: UAV / UGV / USV / UUV parameter reconstruction and the catalog-driven DRC.

Covers the domain payloads rebuilt from saved parameters (360-degree proximity LiDAR, VIO camera, subsea camera,
downward DVL, UAV gimbal), the 360-degree LiDAR horizon-ring occlusion check, family-prefix part classification
that lets added catalog parts join the rules, and Node <-> CPython parity of `ui/client_reconstruct.js` for them.
"""

from copy import deepcopy
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from musubi_bench.catalog_loader import PRIVATE, catalog
from musubi_bench.drc import (RAYS, is_360_scanner, is_external_compass, is_fc_or_imu, is_gnss_or_sky_sensor, ring_rays,
                               run_drc)
from musubi_bench.fc_params import export_qgc_patch, uart_allocations
from musubi_bench.rig_reconstruct import can_reconstruct_from_params, reconstruct_rig
from musubi_bench.spatial import normalize_rig, part

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "python" / "musubi_bench" / "ui"
CLIENT = (UI / "client_reconstruct.js").as_uri()
NODE = shutil.which("node")
TOUCHED = ("python/musubi_bench/rig_reconstruct.py", "python/musubi_bench/fc_params.py", "python/musubi_bench/drc.py",
           "python/musubi_bench/ui/client_reconstruct.js", "python/musubi_bench/ui/ui.js",
           "python/musubi_bench/ui/main.js", "python/musubi_bench/ui/styles.css", "tests/test_studio_static_demo.py",
           "tests/bench/test_four_domain_studio_drc.py")
# Browser DRC extensions beyond the Python reference rules (see tests/test_studio_static_demo.py).
JS_ONLY_CODES = {"DRC_GNSS_ZERO_LEVER_ARM", "DRC_LEVER_ARM_UNIT_TYPO"}


def rows(*lines):
    return "\r\n".join(lines) + "\r\n"


UGV = rows("CRUISE_SPEED,2.5", "PILOT_STEER_TYPE,0", "FRAME_CLASS,1", "GPS1_TYPE,1", "GPS_POS1_X,0.10", "GPS_POS1_Y,0.0",
           "GPS_POS1_Z,-0.10", "PRX1_TYPE,5", "PRX1_POS_X,0.04", "PRX1_POS_Y,0.0", "PRX1_POS_Z,-0.08", "VISO_TYPE,1",
           "VISO_POS_X,0.28", "VISO_POS_Y,0.0", "VISO_POS_Z,-0.04", "WENC_TYPE,1", "FENCE_ENABLE,1", "FENCE_RADIUS,80")
ROV = rows("SURFACE_DEPTH,-10", "FRAME_CONFIG,1", "AHRS_ORIENTATION,0", "VISO_TYPE,1", "VISO_POS_X,-0.06", "VISO_POS_Y,0.0",
           "VISO_POS_Z,0.09", "RNGFND1_TYPE,20", "RNGFND1_POS_X,0.08", "RNGFND1_POS_Y,0.0", "RNGFND1_POS_Z,0.09",
           "FENCE_ENABLE,1", "FENCE_ALT_MAX,30")
# A quad with a gimbal on SERIAL5 (protocol 8) and a 360-degree proximity LiDAR on SERIAL4 (protocol 11).
GIMBAL_QUAD = rows("FRAME_CLASS,1", "AHRS_ORIENTATION,0", "GPS1_TYPE,1", "GPS_POS1_X,-0.04", "GPS_POS1_Y,0",
                   "GPS_POS1_Z,-0.12", "MNT1_TYPE,6", "SERIAL5_PROTOCOL,8", "SERIAL5_BAUD,115", "PRX1_TYPE,5",
                   "SERIAL4_PROTOCOL,11", "SERIAL4_BAUD,115")
PLAIN_ROV = rows("SURFACE_DEPTH,-10", "FRAME_CONFIG,1")
USV_HEADING = rows("CRUISE_SPEED,3.0", "FRAME_CLASS,2", "GPS1_TYPE,17", "GPS2_TYPE,18", "GPS_POS1_X,0.25",
                   "GPS_POS1_Y,-0.22", "GPS_POS1_Z,-0.30", "GPS_POS2_X,0.25", "GPS_POS2_Y,0.22", "GPS_POS2_Z,-0.30")


def by_id(result):
    return {p["part_id"]: p for p in result["rig"]["parts"]}


def codes(report):
    return [(v["code"], v["part_id"], v["interfering_part_id"]) for v in report["violations"]]


def extended_catalog():
    """The built-in catalog plus parts named the way added catalog families are (in memory only)."""
    defs = deepcopy(catalog())
    for slug, base in (("gnss_l1l5_helical", "gnss"), ("compass_rm3100", "gnss"), ("ins_tactical", "imu"),
                       ("usbl_transponder_mini", "gnss"), ("fc_navigator_sub", "flight_controller"),
                       ("ahrs_marine", "imu")):
        row = deepcopy(defs["part_defs"][base])
        row["slug"] = slug
        defs["part_defs"][slug] = row
        defs["parts"].append(slug)
    return defs


def ring_rig(*extra, defs=None):
    return normalize_rig(dict(name="ring", chassis="hexacopter", safety_cage=dict(enabled=False), parts=[
        part("fc", "flight_controller", [0, 0, .02]),
        part("ring", "lidar_dome_360", [.16, 0, .05], connected_to="fc", binding="uart://telem2", fov_deg=360.),
        *extra]), asset_catalog=defs)


class FamilyClassification(unittest.TestCase):
    def test_family_prefixes_classify_built_in_and_added_parts(self):
        kind = lambda k: dict(kind=k)  # noqa: E731
        for k in ("gnss", "rtk_antenna", "gnss_rtk_dualband", "gnss_l1l5_helical", "rtk_base", "usbl_transponder_mini"):
            self.assertTrue(is_gnss_or_sky_sensor(kind(k)), k)
        for k in ("gnss", "gnss_l1l5_helical", "compass_rm3100", "rtk_antenna"):
            self.assertTrue(is_external_compass(kind(k)), k)
        for k in ("flight_controller", "fc_h7_redundant", "imu", "fc_navigator_sub", "imu_adis", "ins_tactical",
                  "ahrs_marine", "rov_navigator"):
            self.assertTrue(is_fc_or_imu(kind(k)), k)
        for k in ("camera", "lidar", "battery", "compute_box", "sonar"):
            self.assertFalse(is_gnss_or_sky_sensor(kind(k)) or is_external_compass(kind(k)) or is_fc_or_imu(kind(k)), k)

    def test_added_catalog_parts_join_the_sky_keepout_and_rotation_rules(self):
        defs = extended_catalog()
        rig = normalize_rig(dict(name="future", chassis="quadrotor", safety_cage=dict(enabled=False), parts=[
            part("fc", "fc_navigator_sub", [0, 0, .02], [0, 0, 30]),
            part("bat", "battery", [0, 0, -.032], connected_to="fc", binding="power://main"),
            part("helix", "gnss_l1l5_helical", [-.04, 0, .12], connected_to="fc", binding="serial://gps1"),
            part("mag", "compass_rm3100", [.02, 0, -.005], connected_to="fc", binding="i2c://0x23"),
            part("ins", "ins_tactical", [.05, .05, .02], connected_to="fc", binding="spi://ins")]), asset_catalog=defs)
        report = run_drc(rig, asset_catalog=defs)
        self.assertEqual([(c["part_id"], c["kind"]) for c in report["overlays"]["fov_cones"]], [("helix", "sky_cone")])
        roles = {z["compass_part_id"]: z["compass_role"] for z in report["overlays"]["magnetic_keepouts"]}
        self.assertEqual(roles, {"helix": "external_gnss_mag", "mag": "external_gnss_mag",
                                 "fc": "internal_fc_mag_backup", "ins": "internal_fc_mag_backup"})
        self.assertIn(("DRC_MAG_KEEPOUT", "mag", "bat"), codes(report))
        self.assertIn(("DRC_BOARD_ROTATION", "fc", None), codes(report))
        alloc = {r["part_id"]: r for r in uart_allocations(rig, defs)["allocations"]}
        self.assertEqual(alloc["helix"]["port_label"], "GPS1")
        self.assertEqual(alloc["helix"]["ardupilot_params"]["SERIAL3_PROTOCOL"], 5)


class HorizonRing(unittest.TestCase):
    def test_ring_rays_cover_the_scan_band_around_the_axis(self):
        rays = ring_rays([0, 0, 1])
        self.assertEqual(len(rays), RAYS)
        elevations = sorted({round(r[2], 9) for r in rays})
        self.assertEqual(len(elevations), 8)
        self.assertLess(elevations[0], 0)
        self.assertGreater(elevations[-1], 0)
        for r in rays:
            self.assertAlmostEqual(sum(v * v for v in r), 1., places=12)

    def test_a_box_beside_a_360_lidar_occludes_its_horizon_ring(self):
        clear = run_drc(ring_rig())
        ring = next(c for c in clear["overlays"]["fov_cones"] if c["part_id"] == "ring")
        self.assertEqual((ring["kind"], ring["status"], ring["range_m"], ring["half_angle_deg"]),
                         ("horizon_ring", "pass", .45, 100.))
        self.assertEqual(ring["origin_xyz_m"], [.16, 0, .065])
        blocked = run_drc(ring_rig(part("box", "compute_box", [.16, .09, .06])))
        ring = next(c for c in blocked["overlays"]["fov_cones"] if c["part_id"] == "ring")
        self.assertEqual((ring["status"], ring["occluding_parts"]), ("fail", ["box"]))
        self.assertGreater(ring["occlusion_pct"], 15)
        hit = next(v for v in blocked["violations"] if v["code"] == "DRC_SENSOR_OCCLUSION")
        self.assertEqual((hit["severity"], hit["part_id"], hit["interfering_part_id"]), ("error", "ring", "box"))
        self.assertIn("360° LiDAR horizon ring occluded", hit["title"])
        self.assertNotIn("DRC_PART_OVERLAP", {v["code"] for v in blocked["violations"]})

    def test_dome_disc_and_360_scanner_families_ring_while_a_camera_stays_a_frustum(self):
        rig = normalize_rig(dict(name="volumes", chassis="ugv", safety_cage=dict(enabled=False), parts=[
            part("fc", "flight_controller", [0, 0, .2]),
            part("dome", "lidar_dome", [.2, 0, .3], connected_to="fc", binding="uart://telem1"),
            part("disc", "lidar", [-.2, 0, .3], connected_to="fc", binding="uart://telem2"),
            part("mid", "lidar_dome_360", [0, .25, .3], connected_to="fc", binding="uart://telem3"),
            part("cam", "camera", [.3, 0, .25], connected_to="fc", binding="uart://telem4")]))
        kinds = {c["part_id"]: c["kind"] for c in run_drc(rig)["overlays"]["fov_cones"]}
        # The catalog lists lidar_dome_360 as a 70-degree cone, but its `*_360` family scans the whole horizon.
        self.assertEqual(kinds, {"dome": "horizon_ring", "disc": "horizon_ring", "mid": "horizon_ring", "cam": "frustum"})
        self.assertTrue(is_360_scanner(dict(kind="proximity_tof_array")))


class DomainReconstruction(unittest.TestCase):
    def test_ugv_rebuilds_lidar_vio_and_wheel_encoder_note(self):
        result = reconstruct_rig(UGV, source_name="ugv.param")
        parts = by_id(result)
        self.assertEqual(result["chassis"], "ugv")
        self.assertEqual(list(parts), ["fc-core", "battery", "gnss-primary", "lidar-360", "cam-vio"])
        lidar = parts["lidar-360"]
        self.assertEqual((lidar["kind"], lidar["label"], lidar["fov_deg"], lidar["mount_xyz_m"]),
                         ("lidar_dome_360", "360° Obstacle LiDAR", 360., [.04, 0, .08]))
        # The built-in flight controller has no Ethernet or CSI port, so payloads use a UART it can carry.
        self.assertEqual((lidar["binding"], parts["cam-vio"]["binding"]), ("serial://lidar", "serial://vio"))
        self.assertEqual(result["provenance"]["cam-vio"]["mount_xyz_m"], "VISO_POS_X/VISO_POS_Y/VISO_POS_Z")
        self.assertTrue(any(n.startswith("Wheel encoders enabled (WENC_TYPE)") for n in result["notes"]))
        self.assertLessEqual({"PRX1_TYPE", "VISO_TYPE", "WENC_TYPE", "PRX1_POS_X"}, set(result["recognized_keys"]))
        report = result["drc_report"]
        ring = next(c for c in report["overlays"]["fov_cones"] if c["part_id"] == "lidar-360")
        self.assertEqual((ring["kind"], ring["status"], ring["occluding_parts"]),
                         ("horizon_ring", "fail", ["gnss-primary", "battery"]))
        self.assertFalse(report["passed"])

    def test_rov_rebuilds_subsea_camera_and_downward_dvl(self):
        result = reconstruct_rig(ROV, source_name="rov.param")
        parts = by_id(result)
        self.assertEqual(result["chassis"], "rov")
        self.assertEqual(list(parts), ["fc-core", "battery", "rng-belly", "cam-rov", "dvl-belly"])
        self.assertEqual((parts["cam-rov"]["mount_xyz_m"], result["provenance"]["cam-rov"]["mount_xyz_m"]),
                         ([.21, 0, .02], "default_assumed"))
        dvl = parts["dvl-belly"]
        self.assertEqual((dvl["kind"], dvl["mount_xyz_m"], dvl["mount_rpy_deg"], dvl["binding"]),
                         ("sonar", [-.06, 0, -.09], [0, -90, 0], "serial://dvl"))
        cones = {c["part_id"]: c for c in result["drc_report"]["overlays"]["fov_cones"]}
        self.assertEqual(cones["dvl-belly"]["axis_xyz"], [0, 0, -1])
        self.assertEqual(cones["cam-rov"]["axis_xyz"], [1, 0, 0])
        self.assertTrue(any("no receiver mounted" in n for n in result["notes"]))
        # A Sub backup without VISO still gets the forward camera but no DVL.
        self.assertEqual(list(by_id(reconstruct_rig(PLAIN_ROV))), ["fc-core", "battery", "cam-rov"])

    def test_uav_gimbal_and_proximity_lidar_use_their_serial_protocol_ports(self):
        result = reconstruct_rig(GIMBAL_QUAD, source_name="quad.param")
        parts = by_id(result)
        self.assertEqual(result["chassis"], "quadrotor")
        gimbal = parts["gimbal-payload"]
        self.assertEqual((gimbal["kind"], gimbal["label"], gimbal["mount_xyz_m"], gimbal["binding"]),
                         ("thermal_gimbal", "Stabilized EO/IR Gimbal", [.1, 0, -.055], "serial://serial5?baud=115200"))
        self.assertEqual(parts["lidar-360"]["binding"], "serial://serial4?baud=115200")
        rows_ = {r["part_id"]: r for r in uart_allocations(result["rig"], catalog())["allocations"]}
        self.assertEqual(rows_["lidar-360"]["ardupilot_params"], {"SERIAL4_PROTOCOL": 11, "SERIAL4_BAUD": 115})
        audit = result["param_audit"]
        self.assertNotIn("SERIAL4_PROTOCOL", {f["parameter"] for f in audit["findings"]})
        self.assertNotIn("PARAM_PORT_MISMATCH", {f["kind"] for f in audit["findings"]})
        patch = export_qgc_patch(result["rig"], "ardupilot", baseline_param_text=GIMBAL_QUAD)
        self.assertNotIn("SERIAL4_PROTOCOL", patch["parameters"])
        # A gimbal on a ground vehicle is not reconstructed (MNT1 is read for air frames only).
        self.assertNotIn("gimbal-payload", by_id(reconstruct_rig("CRUISE_SPEED,2\nMNT1_TYPE,6\n")))

    def test_moving_baseline_driver_types_match_heading_receivers_only(self):
        heading = reconstruct_rig(USV_HEADING, source_name="usv.param")
        self.assertEqual(heading["chassis"], "usv")
        self.assertEqual({p["kind"] for p in heading["rig"]["parts"] if p["part_id"].startswith("gnss")},
                         {"gnss_rtk_dualband"})
        self.assertEqual([f for f in heading["param_audit"]["findings"] if f["parameter"].endswith("_TYPE")], [])
        # The safe patch keeps the backup's moving-baseline drivers instead of resetting them to auto (1).
        patch = export_qgc_patch(heading["rig"], "ardupilot", baseline_param_text=USV_HEADING)
        rows_ = {r["parameter"]: r for r in patch["rows"]}
        self.assertEqual([(rows_[k]["new_value"], rows_[k]["changed"]) for k in ("GPS1_TYPE", "GPS2_TYPE")],
                         [(17, False), (18, False)])
        self.assertNotIn("GPS1_TYPE", patch["parameters"])
        plain = reconstruct_rig("FRAME_CLASS,1\nGPS1_TYPE,1\nGPS_POS1_X,-0.05\n")
        rig = plain["rig"]
        from musubi_bench.fc_params import audit_fc_params
        self.assertFalse(audit_fc_params(rig, "GPS1_TYPE,17")["passed"])
        self.assertFalse(audit_fc_params(rig, "GPS1_TYPE,0")["passed"])
        self.assertTrue(audit_fc_params(rig, "GPS1_TYPE,1")["passed"])

    def test_new_keys_are_recognized_for_log_reconstruction(self):
        for key in ("PRX1_TYPE", "PRX_TYPE", "VISO_TYPE", "VISO_POS_X", "MNT1_POS_Z", "WENC_TYPE", "MOT_SKID_STEER",
                    "SURFACE_DEPTH", "FRAME_CONFIG", "PRX1_POS_Y", "MNT1_TYPE"):
            self.assertTrue(can_reconstruct_from_params({key: 1}), key)
        self.assertFalse(can_reconstruct_from_params({"MNT1_PITCH_MIN": -90}))


class PublicSurface(unittest.TestCase):
    def test_touched_files_carry_no_private_token(self):
        for rel in TOUCHED:
            self.assertIsNone(PRIVATE.search((ROOT / rel).read_text(encoding="utf-8")), rel)


PARITY_SCRIPT = f"""
import * as C from '{CLIENT}';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const req = JSON.parse(raw);
const out = {{ recon: [], drc: [] }};
for (const job of req.recon) {{
  const r = C.reconstructRig(job.text, req.catalog, job.name);
  out.recon.push({{ rig: r.rig, drc: r.drc_report, notes: r.notes, provenance: r.provenance, recognized: r.recognized_keys,
                    audit: r.param_audit }});
}}
for (const rig of req.rigs) out.drc.push(C.runDrc(rig, req.extended));
process.stdout.write(JSON.stringify(out));
"""


def mismatches(py, js, path="", out=None):
    """Differences between two JSON values; floats compare to 1e-9."""
    out = [] if out is None else out
    if isinstance(py, dict) and isinstance(js, dict):
        for key in sorted(set(py) | set(js)):
            if key not in py or key not in js:
                out.append(f"{path}.{key} only in {'js' if key in js else 'py'}")
            else:
                mismatches(py[key], js[key], f"{path}.{key}", out)
    elif isinstance(py, list) and isinstance(js, list):
        if len(py) != len(js):
            out.append(f"{path}: {len(py)} != {len(js)} items")
        for i, (a, b) in enumerate(zip(py, js)):
            mismatches(a, b, f"{path}[{i}]", out)
    elif isinstance(py, bool) or isinstance(js, bool) or not isinstance(py, (int, float)) or not isinstance(js, (int, float)):
        if py != js:
            out.append(f"{path}: {py!r} != {js!r}")
    elif abs(py - js) > 1e-9 * max(1., abs(py), abs(js)):
        out.append(f"{path}: {py!r} != {js!r}")
    return out


@unittest.skipUnless(NODE, "Node.js is not installed")
class BrowserParity(unittest.TestCase):
    """client_reconstruct.js mounts, rings and classifies exactly as the Python reference."""

    def test_domain_payloads_rings_and_added_parts_match_python(self):
        texts = dict(ugv=UGV, rov=ROV, gimbal=GIMBAL_QUAD, plain_rov=PLAIN_ROV, usv=USV_HEADING)
        defs, extended = catalog(), extended_catalog()
        rigs = [ring_rig(), ring_rig(part("box", "compute_box", [.16, .09, .06])),
                normalize_rig(dict(name="future", chassis="quadrotor", safety_cage=dict(enabled=False), parts=[
                    part("fc", "fc_navigator_sub", [0, 0, .02]),
                    part("bat", "battery", [0, 0, -.032], connected_to="fc", binding="power://main"),
                    part("helix", "gnss_l1l5_helical", [-.04, 0, .12], connected_to="fc", binding="serial://gps1"),
                    part("usbl", "usbl_transponder_mini", [.1, 0, -.08], connected_to="fc", binding="serial://usbl"),
                    part("mag", "compass_rm3100", [.02, 0, -.005], connected_to="fc", binding="i2c://0x23")]),
                    asset_catalog=extended)]
        payload = dict(catalog=defs, extended=extended, rigs=rigs,
                       recon=[dict(name=k, text=v) for k, v in texts.items()])
        done = subprocess.run([NODE, "--input-type=module", "-e", PARITY_SCRIPT], input=json.dumps(payload), cwd=ROOT,
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stderr)
        js = json.loads(done.stdout)
        for (name, text), j in zip(texts.items(), js["recon"]):
            py = reconstruct_rig(text, source_name=name)
            self.assertEqual(mismatches(py["rig"], j["rig"]), [], name)
            self.assertEqual(mismatches(py["notes"], j["notes"]), [], name)
            self.assertEqual(mismatches(py["provenance"], j["provenance"]), [], name)
            self.assertEqual(py["recognized_keys"], j["recognized"], name)
            self.assertEqual(mismatches(py["param_audit"], j["audit"]), [], name)
            p_drc, j_drc = py["drc_report"], j["drc"]
            self.assertEqual(mismatches(p_drc["overlays"], j_drc["overlays"]), [], name)
            kept = [v for v in j_drc["violations"] if v["code"] not in JS_ONLY_CODES]
            self.assertEqual(mismatches(p_drc["violations"], kept), [], name)
        for i, (rig, j) in enumerate(zip(rigs, js["drc"])):
            p = run_drc(rig, asset_catalog=extended)
            self.assertEqual(mismatches(p["overlays"], j["overlays"]), [], i)
            self.assertEqual(mismatches(p["violations"], j["violations"]), [], i)


UI_SCRIPT = f"""
import * as U from '{(UI / "ui.js").as_uri()}';
import {{ SAMPLE_PARAMS, PRESET_DOMAINS }} from '{CLIENT}';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const req = JSON.parse(raw);
const out = {{}};
for (const d of ['all', 'air', 'ground', 'surface', 'subsurface', 'space', 'bogus']) {{
  const v = U.catalogView(req.catalog, d);
  out[d] = {{ domain: v.domain, chassis: v.chassis.map((r) => r.slug), parts: v.parts.map((r) => r.slug), pills: v.pills }};
}}
out.grown = U.catalogView(req.grown, 'subsurface').pills;
out.families = Object.fromEntries(['subsea_camera_hd_tilt', 'ugv_motor_driver_can', 'ais_vhf_transceiver',
  'ctd_conductivity_temp_depth', 'fc_wing_fixed', 'gnss_helical_l1l2'].map((s) => [s, U.partDomains(s)]));
out.closed = U.catalogExplorerHtml(req.catalog, {{ open: false }});
out.open = U.catalogExplorerHtml(req.catalog, {{ open: true, domain: 'subsurface', sel: 'part:sonar' }});
out.presets = U.reconstructHtml('', SAMPLE_PARAMS.map((x) => ({{ ...x, domain: PRESET_DOMAINS[x.id] }})));
out.estimate = U.drcView({{ rig: req.rig, pre_arm: {{ checks: [] }} }}, req.catalog);
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "Node.js is not installed")
class CatalogExplorerUi(unittest.TestCase):
    """The Inspect Rig catalog drawer counts every catalog row by domain, including rows added later."""

    @classmethod
    def setUpClass(cls):
        defs = catalog()
        grown = deepcopy(defs)
        grown["chassis_defs"]["auv_glider_future"] = dict(deepcopy(defs["chassis_defs"]["rov"]),
                                                          slug="auv_glider_future", label="Thermal Glider AUV")
        grown["part_defs"]["dvl_600khz"] = dict(deepcopy(defs["part_defs"]["sonar"]), slug="dvl_600khz", label="DVL")
        grown["part_defs"]["thruster_t200"] = dict(deepcopy(defs["part_defs"]["battery"]), slug="thruster_t200",
                                                   label="Thruster", domains=["subsurface"])
        rig = ring_rig(part("box", "compute_box", [.16, .09, .06]))
        payload = dict(catalog=defs, grown=grown, rig=rig)
        done = subprocess.run([NODE, "--input-type=module", "-e", UI_SCRIPT], input=json.dumps(payload), cwd=ROOT,
                              capture_output=True, text=True, timeout=120)
        if done.returncode:
            raise AssertionError(done.stderr)
        cls.out = json.loads(done.stdout)

    def test_domain_filters_count_chassis_and_parts_from_the_catalog(self):
        o, defs = self.out, catalog()
        self.assertEqual((len(o["all"]["chassis"]), len(o["all"]["parts"])),
                         (len(defs["chassis_defs"]), len(defs["part_defs"])))
        self.assertEqual(o["air"]["chassis"], [
            "cinewhoop_ducted", "coaxial_x8", "fixed_wing", "fpv_quad_5in", "hexacopter",
            "octocopter_heavy", "quadrotor", "tailsitter_vtol", "vtol",
        ])
        self.assertEqual(o["ground"]["chassis"], [
            "humanoid_biped_torso", "ugv", "ugv_ackermann", "ugv_amr_warehouse",
            "ugv_mobile_manipulator", "ugv_quadruped", "ugv_tracked",
        ])
        self.assertEqual(o["surface"]["chassis"], ["usv", "usv_monohull", "usv_rib_harbor"])
        self.assertEqual(o["subsurface"]["chassis"], ["auv_torpedo", "rov", "rov_heavy_6dof"])
        # GNSS cannot reach a submerged vehicle; sonar is a marine part; the rest serve every domain.
        self.assertNotIn("gnss", o["subsurface"]["parts"])
        self.assertIn("sonar", o["subsurface"]["parts"])
        self.assertNotIn("sonar", o["air"]["parts"])
        self.assertEqual(o["bogus"]["domain"], "all")
        pills = {x["id"]: (x["chassis"], x["parts"]) for x in o["all"]["pills"]}
        self.assertEqual(list(pills), ["all", "air", "ground", "surface", "subsurface", "space"])
        self.assertEqual(pills["subsurface"], (len(o["subsurface"]["chassis"]), len(o["subsurface"]["parts"])))
        grown = {x["id"]: (x["chassis"], x["parts"]) for x in o["grown"]}
        self.assertEqual(grown["subsurface"],
                         (len(o["subsurface"]["chassis"]) + 1, len(o["subsurface"]["parts"]) + 2))
        self.assertEqual(grown["air"][1], len(o["air"]["parts"]))
        self.assertEqual(o["families"], {
            "subsea_camera_hd_tilt": ["subsurface"],
            "ugv_motor_driver_can": ["ground"],
            "ais_vhf_transceiver": ["surface"],
            "ctd_conductivity_temp_depth": ["surface", "subsurface"],
            "fc_wing_fixed": ["air"],
            "gnss_helical_l1l2": ["air", "ground", "surface"],
        })

    def test_drawer_is_one_row_collapsed_and_shows_specs_when_open(self):
        closed, opened = self.out["closed"], self.out["open"]
        self.assertIn("UxV Catalog Explorer", closed)
        self.assertIn('aria-expanded="false"', closed)
        self.assertNotIn("data-cat-domain", closed)
        for label in ("All", "Air UAV", "Ground UGV", "Surface USV", "Subsurface UUV", "Space SAT"):
            self.assertIn(f">{label}<i>", opened)
        self.assertIn('data-cat-domain="subsurface" aria-pressed="true"', opened)
        self.assertIn('data-cat-item="part:sonar" aria-expanded="true"', opened)
        self.assertIn("<dt>Sensor</dt><dd>cone · FOV 45° · 2.8 m</dd>", opened)
        self.assertIn("<dt>Mass</dt><dd>180 g</dd>", opened)
        self.assertNotIn("UxV".upper(), closed + opened)

    def test_preset_chips_carry_domain_badges(self):
        html = self.out["presets"]
        for badge, preset in (("UAV", "hex_rtk_gps2"), ("UGV", "ugv_lidar_occluded"), ("USV", "usv_rtk_survey"),
                              ("UUV", "rov_subsea_inspect")):
            self.assertIn(f'data-preset="{preset}"', html)
            self.assertIn(f">{badge}</span>", html)
        self.assertEqual(html.count('class="dbadge'), 6)

    def test_bundle_estimate_rings_a_360_lidar_without_a_drc_report(self):
        ring = next(c for c in self.out["estimate"]["cones"] if c["part_id"] == "ring")
        self.assertEqual((ring["kind"], ring["status"], ring["occluders"]), ("horizon_ring", "fail", ["box"]))
        rule = next(r for r in self.out["estimate"]["rules"] if r["id"] == "sensor_fov_occlusion")
        self.assertIn("360° ring", rule["detail"])


if __name__ == "__main__":
    unittest.main()
