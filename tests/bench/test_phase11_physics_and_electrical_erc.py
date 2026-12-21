"""Domain physics DRC and electrical ERC inside the six canonical rules, with Node <-> CPython parity.

`mass_cog_thrust` gains subsurface hydrostatics (CB vs CG, net buoyancy trim, depth rating) and ground static
rollover / belly clearance; `bus_port_conflict` gains supply-voltage, flight-controller 5 V BEC and CAN termination
checks. Optional inputs (`target_depth_m`, `max_depth_m`, `supply_voltage_v`, `can_terminated`, ...) are validated
directly through `normalize_rig` / `normalizeRig`.
"""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import unittest

from musubi_bench.catalog_loader import PRIVATE, catalog
from musubi_bench.drc import (BEC_HINT, RULES, SCHEMA, binding_voltage, buoyancy_center, pack_voltage, run_drc)
from musubi_bench.rig_reconstruct import reconstruct_rig
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.studio_samples import sample_rig

ROOT = Path(__file__).resolve().parents[2]
CLIENT = (ROOT / "python" / "musubi_bench" / "ui" / "client_reconstruct.js").as_uri()
NODE = shutil.which("node")
TOUCHED = ("python/musubi_bench/drc.py", "python/musubi_bench/spatial.py",
           "python/musubi_bench/ui/client_reconstruct.js", "python/musubi_bench/ui/ui.js",
           "tests/bench/test_phase11_physics_and_electrical_erc.py", "docs/domain-physics-and-electrical-erc.md")
CANONICAL = ("rotor_mount_clearance", "mass_cog_thrust", "bus_port_conflict", "frame_param_completeness",
             "sensor_fov_occlusion", "compass_magnetic_keepout")
NEW_CODES = {"DRC_BUOYANCY_INVERTED", "DRC_BUOYANCY_MARGIN_LOW", "DRC_BUOYANCY_TRIM", "DRC_DEPTH_RATING_EXCEEDED",
             "DRC_UGV_ROLLOVER_RISK", "DRC_GROUND_CLEARANCE", "DRC_VOLTAGE_MISMATCH", "DRC_BEC_OVERCURRENT",
             "DRC_CAN_TERMINATION"}


def sibling(name):
    """Load a sibling test module by path so this file runs under discover or a dotted module name."""
    loader = importlib.util.spec_from_file_location(f"_p11_{name}", Path(__file__).with_name(f"{name}.py"))
    module = importlib.util.module_from_spec(loader)
    loader.loader.exec_module(module)
    return module


COVERAGE = sibling("test_catalog_110_coverage")
FOUR_DOMAIN = sibling("test_four_domain_studio_drc")
mismatches = FOUR_DOMAIN.mismatches


def wired(pid, kind, xyz, host=None, binding=None, rpy=(0, 0, 0), **extra):
    return part(pid, kind, xyz, rpy, connected_to=host, binding=binding, **extra)


def build(chassis, parts, defs=None, **extra):
    return normalize_rig(dict(name=f"{chassis} p11", rig_id=f"p11-{chassis}", updated_at_ms=0, chassis=chassis,
                              parts=parts, **extra), asset_catalog=defs)


def stock(slug):
    return build(slug, deepcopy(COVERAGE.RIGS[slug]))


def with_part_fields(rig, pid, **fields):
    raw = deepcopy(rig)
    raw.pop("budget", None)
    next(p for p in raw["parts"] if p["part_id"] == pid).update(fields)
    return normalize_rig(raw)


def new_codes(report):
    return [(v["code"], v["severity"], v["part_id"], v["interfering_part_id"]) for v in report["violations"]
            if v["code"] in NEW_CODES]


def rule(report, rule_id):
    return next(r for r in report["rules"] if r["rule_id"] == rule_id)


def rov(*extra, **fields):
    return build("rov", [wired("nav", "rov_navigator_controller", [0, 0, 0]),
                         wired("pack", "battery_subsea_4s_tube", [0, 0, -.09]), *extra], **fields)


def ugv(*extra, **fields):
    return build("ugv", [wired("fc", "flight_controller", [0, 0, .2]), *extra], **fields)


def quad(*extra, **fields):
    return build("quadrotor", [wired("fc", "flight_controller", [0, 0, .02]), *extra], **fields)


class CanonicalContract(unittest.TestCase):
    def test_six_rules_keep_their_order_schema_and_sample_metrics(self):
        self.assertEqual(tuple(r[0] for r in RULES), CANONICAL)
        self.assertEqual(SCHEMA, "musubi.uxv.drc/1")
        report = run_drc(sample_rig(1))
        self.assertEqual(report["summary"], dict(error_count=0, warn_count=0, pass_count=6, total_rules=6))
        self.assertEqual([r["rule_id"] for r in report["rules"]], list(CANONICAL))
        self.assertEqual(report["rules"][5]["metrics"], dict(keepout_radius_mm=100.0, min_measured_mm=152.2))
        balance = report["rules"][1]["metrics"]
        # Air vehicles keep exactly the four balance metrics; no hydrostatic or rollover keys leak in.
        self.assertEqual(set(balance), {"total_mass_g", "thrust_to_weight", "cog_offset_mm", "cog_limit_mm"})
        self.assertEqual(report["rules"][2]["metrics"]["max_bec_current_a"], .12)

    def test_built_in_domain_rigs_stay_clean_with_new_metrics(self):
        for slug in COVERAGE.RIGS:
            with self.subTest(chassis=slug):
                report = run_drc(stock(slug))
                self.assertEqual(report["violations"], [])
                self.assertEqual(report["summary"]["pass_count"], 6)
        metrics = rule(run_drc(stock("rov_heavy_6dof")), "mass_cog_thrust")["metrics"]
        self.assertEqual((metrics["cb_source"], metrics["metacentric_dz_mm"], metrics["target_depth_m"]),
                         ("derived", 273.4, 120.0))
        metrics = rule(run_drc(stock("auv_torpedo")), "mass_cog_thrust")["metrics"]
        self.assertGreaterEqual(metrics["metacentric_dz_mm"], 0)
        self.assertEqual(metrics["target_depth_m"], 150.0)
        tracked = rule(run_drc(stock("ugv_tracked")), "mass_cog_thrust")["metrics"]
        # The stock payload shifts the CoG 0.956 mm to port.
        self.assertAlmostEqual(tracked["lateral_support_margin_m"], .325 - .000955806334182745)
        self.assertEqual((tracked["ssf"], tracked["tipover_angle_deg"]), (3.720, 75.0))
        surface = rule(run_drc(stock("usv_monohull")), "mass_cog_thrust")["metrics"]
        self.assertIn("cb_xyz_m", surface)
        self.assertNotIn("metacentric_dz_mm", surface)

    def test_stock_reconstructions_have_no_physics_findings(self):
        for name in ("UGV", "ROV", "PLAIN_ROV", "USV_HEADING"):
            with self.subTest(preset=name):
                report = reconstruct_rig(getattr(FOUR_DOMAIN, name), source_name=name)["drc_report"]
                self.assertEqual(new_codes(report), [])
        ugv_metrics = rule(reconstruct_rig(FOUR_DOMAIN.UGV)["drc_report"], "mass_cog_thrust")["metrics"]
        self.assertGreaterEqual(ugv_metrics["tipover_angle_deg"], 26.)


class SubsurfaceHydrostatics(unittest.TestCase):
    def test_derived_center_of_buoyancy_rides_above_the_cog_on_stock_rovs(self):
        defs = catalog()
        rig = rov()
        cb, source = buoyancy_center(rig, defs["chassis_defs"]["rov"], defs)
        self.assertEqual(source, "derived")
        self.assertGreater(cb[2] - rig["budget"]["cog_xyz_m"][2], .05)

    def test_a_heavy_part_high_on_the_frame_inverts_the_vehicle(self):
        report = run_drc(rov(wired("lead", "battery", [0, 0, .2], mass_g=40000)))
        self.assertIn(("DRC_BUOYANCY_INVERTED", "error", None, None), new_codes(report))
        self.assertLess(rule(report, "mass_cog_thrust")["metrics"]["metacentric_dz_mm"], 0)
        self.assertFalse(report["passed"])

    def test_an_explicit_center_of_buoyancy_is_held_to_the_righting_margin(self):
        base = rov()
        cog_z = base["budget"]["cog_xyz_m"][2]
        low = run_drc(rov(buoyancy_center_xyz_m=[0, 0, cog_z + .005]))
        self.assertEqual(new_codes(low), [("DRC_BUOYANCY_MARGIN_LOW", "warn", None, None)])
        self.assertEqual(rule(low, "mass_cog_thrust")["metrics"]["cb_source"], "explicit")
        inverted = run_drc(rov(buoyancy_center_xyz_m=[0, 0, cog_z - .02]))
        self.assertEqual(new_codes(inverted), [("DRC_BUOYANCY_INVERTED", "error", None, None)])
        self.assertEqual(new_codes(run_drc(rov(buoyancy_center_xyz_m=[0, 0, cog_z + .05]))), [])
        # A chassis definition may state its CB too (catalog copy in memory only).
        defs = deepcopy(catalog())
        defs["chassis_defs"]["rov"]["buoyancy_center_xyz_m"] = [0, 0, cog_z + .002]
        rig = build("rov", [wired("nav", "rov_navigator_controller", [0, 0, 0]),
                            wired("pack", "battery_subsea_4s_tube", [0, 0, -.09])], defs)
        self.assertEqual(new_codes(run_drc(rig, asset_catalog=defs)), [("DRC_BUOYANCY_MARGIN_LOW", "warn", None, None)])

    def test_net_buoyancy_trim_band(self):
        cases = {-10.: [], -30.: ["warn"], -60.: ["error"], 45.: ["warn"], 75.: ["error"], 40.: []}
        for net, expected in cases.items():
            with self.subTest(net=net):
                report = run_drc(rov(net_buoyancy_n=net))
                found = [v for v in report["violations"] if v["code"] == "DRC_BUOYANCY_TRIM"]
                self.assertEqual([v["severity"] for v in found], expected)
                self.assertEqual(rule(report, "mass_cog_thrust")["metrics"]["net_buoyancy_n"], net)
        heavy_rov = lambda **kw: rov(wired("ballast", "battery", [0, 0, -.15], mass_g=12000), **kw)  # noqa: E731
        mass_kg = heavy_rov()["budget"]["total_mass_g"] / 1000.
        # Displaced volume that leaves the ballasted vehicle 100 N heavy in seawater.
        volume_l = (mass_kg * 9.80665 - 100.) / (1025. * 9.80665) * 1000.
        report = run_drc(heavy_rov(displaced_volume_l=volume_l))
        self.assertEqual(rule(report, "mass_cog_thrust")["metrics"]["net_buoyancy_n"], -100.)
        trim = next(v for v in report["violations"] if v["code"] == "DRC_BUOYANCY_TRIM")
        self.assertEqual((trim["severity"], trim["metrics"]), ("error", dict(net_buoyancy_n=-100.)))
        self.assertIn("sinks", trim["detail"])

    def test_depth_rating_against_the_cage_floor_and_explicit_targets(self):
        # The stock ROV cage floor is 22 m; a 30 bar (300 m) sensor clears it.
        depth = wired("depth", "depth_pressure_30bar", [-.1, .1, .05], "nav", "i2c://0x76")
        self.assertEqual(new_codes(run_drc(rov(depth))), [])
        report = run_drc(rov(depth, target_depth_m=400))
        hit = next(v for v in report["violations"] if v["code"] == "DRC_DEPTH_RATING_EXCEEDED")
        self.assertEqual((hit["severity"], hit["part_id"], hit["metrics"]),
                         ("error", "depth", dict(target_depth_m=400.0, rated_depth_m=300.0)))
        self.assertIn("rated to 300 m but the mission reaches 400 m", hit["detail"])
        explicit = with_part_fields(rov(wired("cam", "camera", [.2, 0, 0], "nav", "uart://telem1")), "cam",
                                    max_depth_m=10)
        hit = next(v for v in run_drc(explicit)["violations"] if v["code"] == "DRC_DEPTH_RATING_EXCEEDED")
        self.assertEqual(hit["metrics"], dict(target_depth_m=22.0, rated_depth_m=10.0))
        defs = deepcopy(catalog())
        defs["part_defs"]["camera"]["max_depth_m"] = 5
        rig = build("rov", [wired("nav", "rov_navigator_controller", [0, 0, 0]),
                            wired("cam", "camera", [.2, 0, 0], "nav", "uart://telem1")], defs)
        self.assertEqual(new_codes(run_drc(rig, asset_catalog=defs)),
                         [("DRC_DEPTH_RATING_EXCEEDED", "error", "cam", None)])

    def test_open_air_sensors_cannot_dive_unless_housed(self):
        for kind in ("airspeed_pitot_probe", "optical_flow", "lidar_2d_safety_ugv", "gas_methane_laser_sensor"):
            with self.subTest(kind=kind):
                report = run_drc(rov(wired("open", kind, [.2, 0, -.05], "nav", "uart://telem2")))
                hit = [v for v in report["violations"] if v["code"] == "DRC_DEPTH_RATING_EXCEEDED"]
                self.assertEqual([(v["severity"], v["part_id"]) for v in hit], [("error", "open")])
                self.assertEqual(hit[0]["metrics"]["rated_depth_m"], 0.)
                housed = with_part_fields(rov(wired("open", kind, [.2, 0, -.05], "nav", "uart://telem2")), "open",
                                          enclosure="pressure_housing")
                self.assertEqual([c for c in new_codes(run_drc(housed)) if c[0] == "DRC_DEPTH_RATING_EXCEEDED"], [])
        # Surfaced mast parts are not flagged without an explicit rating; surface vessels skip the depth check.
        self.assertEqual(new_codes(run_drc(rov(wired("mast", "gnss_m9n_mast", [0, 0, .2], "nav", "uart://telem1")))),
                         [])
        usv = build("usv", [wired("fc", "flight_controller", [0, 0, .25]),
                            wired("flow", "optical_flow", [.2, 0, .2], "fc", "i2c://0x42")])
        self.assertEqual(new_codes(run_drc(usv)), [])


class GroundStability(unittest.TestCase):
    def test_rollover_angle_warns_then_fails_as_mass_climbs(self):
        clean = run_drc(ugv())
        self.assertEqual(new_codes(clean), [])
        self.assertGreaterEqual(rule(clean, "mass_cog_thrust")["metrics"]["tipover_angle_deg"], 26.)
        warn = run_drc(ugv(wired("mast", "battery", [0, 0, .9], mass_g=200000)))
        self.assertEqual(new_codes(warn), [("DRC_UGV_ROLLOVER_RISK", "warn", None, None)])
        metrics = rule(warn, "mass_cog_thrust")["metrics"]
        self.assertTrue(20. <= metrics["tipover_angle_deg"] < 26.)
        rig = ugv(wired("mast", "battery", [0, 0, .9], mass_g=200000))
        height = rig["budget"]["cog_xyz_m"][2]  # the ugv contact plane is z = 0
        self.assertEqual(metrics["ssf"], round(.35 / height, 3))
        self.assertEqual(warn["violations"][0]["metrics"], dict(ssf=metrics["ssf"],
                                                               tipover_angle_deg=metrics["tipover_angle_deg"]))
        fail = run_drc(ugv(wired("mast", "battery", [0, 0, 1.2], mass_g=200000)))
        self.assertEqual(new_codes(fail), [("DRC_UGV_ROLLOVER_RISK", "error", None, None)])
        self.assertLess(rule(fail, "mass_cog_thrust")["metrics"]["tipover_angle_deg"], 20.)

    def test_a_part_below_the_contact_plane_strikes_the_ground(self):
        report = run_drc(ugv(wired("belly", "sonar", [0, 0, .01], "fc", "uart://telem1")))
        hit = next(v for v in report["violations"] if v["code"] == "DRC_GROUND_CLEARANCE")
        self.assertEqual((hit["severity"], hit["part_id"]), ("error", "belly"))
        self.assertGreater(hit["metrics"]["protrusion_mm"], 0)
        # Air vehicles have no ground plane rule; the same low mount there is legal.
        self.assertEqual([c for c in new_codes(run_drc(quad(wired("belly", "sonar", [0, 0, -.05], "fc",
                                                                   "uart://telem1")))) if c[0] == "DRC_GROUND_CLEARANCE"],
                         [])


class ElectricalErc(unittest.TestCase):
    def test_binding_voltage_parser(self):
        cases = {"power://24v": 24., "power://48V": 48., "power://3v3": 3.3, "smbus://12v": 12., "power://5v": 5.,
                 "uart://telem1?v=24": 24., "can://can0?node=3&voltage=48": 48., "power://main": None,
                 "power://lamp-1": None, "power://aux": None, "uart://telem1": None, None: None,
                 "power://lamp-12v": 12., "uart://12v": None, "power://12.5v": 12.5}
        for binding, volts in cases.items():
            with self.subTest(binding=binding):
                self.assertEqual(binding_voltage(binding), volts)
        defs = catalog()
        self.assertEqual([pack_voltage(dict(kind=k), defs) for k in
                          ("battery_12s_solidstate", "battery_ugv_48v_lifepo4", "battery_6s_16000mah_heavy",
                           "battery")], [44.4, 51.2, 22.2, None])

    def test_high_voltage_rail_into_a_5v_logic_device(self):
        rig = ugv(wired("pdb", "can_pdb_hub", [-.2, 0, .2]),
                  wired("gnss", "gnss_m9n_mast", [-.1, 0, .4], "pdb", "power://24v"))
        hit = next(v for v in run_drc(rig)["violations"] if v["code"] == "DRC_VOLTAGE_MISMATCH")
        self.assertEqual((hit["severity"], hit["part_id"], hit["interfering_part_id"], hit["fix_hint"], hit["metrics"]),
                         ("error", "gnss", "pdb", BEC_HINT, dict(supply_v=24.0, max_rated_v=5.5)))
        self.assertEqual(hit["detail"], "pdb feeds 24 V into gnss, rated 4.5-5.5 V.")
        # Wide-input industrial loads, and logic devices on a 5 V rail, are fine.
        fine = ugv(wired("pdb", "can_pdb_hub", [-.2, 0, .2]),
                   wired("box", "compute_rugged_ip67_ai", [.1, 0, .3], "pdb", "power://24v"),
                   wired("gnss", "gnss_m9n_mast", [-.1, 0, .4], "pdb", "power://5v"))
        self.assertEqual(new_codes(run_drc(fine)), [])
        # An explicit rated range or supply voltage on the part wins.
        rated = with_part_fields(deepcopy(rig), "gnss", voltage_range_v=[4.5, 36])
        self.assertEqual(new_codes(run_drc(rated)), [])
        supply = with_part_fields(ugv(wired("imu", "imu", [.05, 0, .2], "fc", "spi://imu")), "imu",
                                  supply_voltage_v=12)
        self.assertEqual(new_codes(run_drc(supply)), [("DRC_VOLTAGE_MISMATCH", "error", "imu", "fc")])

    def test_battery_wired_straight_to_the_flight_controller(self):
        for kind, volts in (("battery_12s_solidstate", 44.4), ("battery_ugv_48v_lifepo4", 51.2),
                            ("battery_6s_16000mah_heavy", 22.2)):
            with self.subTest(kind=kind):
                rig = ugv(wired("pack", kind, [-.2, 0, .25], "fc", "uart://telem1"))
                hit = next(v for v in run_drc(rig)["violations"] if v["code"] == "DRC_VOLTAGE_MISMATCH")
                self.assertEqual((hit["part_id"], hit["interfering_part_id"], hit["metrics"]),
                                 ("pack", "fc", dict(supply_v=volts, max_rated_v=5.5)))
                self.assertEqual(hit["fix_hint"], BEC_HINT)
        through_module = ugv(wired("pack", "battery_12s_solidstate", [-.2, 0, .25], "fc", "power://main"))
        self.assertEqual(new_codes(run_drc(through_module)), [])
        rail = ugv(wired("pack", "battery_12s_solidstate", [-.2, 0, .25], "fc", "power://48v"))
        self.assertEqual(new_codes(run_drc(rail)), [("DRC_VOLTAGE_MISMATCH", "error", "pack", "fc")])
        to_pdb = ugv(wired("pdb", "can_pdb_hub", [-.2, .1, .2]),
                     wired("pack", "battery_12s_solidstate", [-.2, -.1, .25], "pdb", "can://can0"))
        self.assertEqual(new_codes(run_drc(to_pdb)), [])

    def test_flight_controller_bec_budget(self):
        def loads(a_w, b_w, **host):
            rig = quad(wired("rx", "radio", [-.08, .06, .03], "fc", "uart://telem1", power_w=a_w),
                       wired("son", "sonar", [-.08, -.06, .03], "fc", "uart://telem2", power_w=b_w),
                       # Ethernet, power-bus and self-powered hosts never draw on the FC 5 V BEC.
                       wired("eth", "camera_gige_machine", [.12, 0, .02], "fc", "eth://10.0.0.5"),
                       wired("esc", "esc_4in1_60a", [0, 0, -.03], "fc", "power://esc"))
            if host:
                rig = with_part_fields(rig, "fc", **host)
            return run_drc(rig)
        clean = loads(3, 4)
        self.assertEqual(new_codes(clean), [])
        self.assertEqual(rule(clean, "bus_port_conflict")["metrics"]["max_bec_current_a"], 1.4)
        warn = loads(6, 6)
        hit = next(v for v in warn["violations"] if v["code"] == "DRC_BEC_OVERCURRENT")
        self.assertEqual((hit["severity"], hit["part_id"], hit["metrics"]),
                         ("warn", "fc", dict(bec_current_a=2.4, bec_limit_a=3.0)))
        self.assertIn("2 peripheral(s) at 12 W", hit["detail"])
        fail = loads(8, 8)
        self.assertEqual(new_codes(fail), [("DRC_BEC_OVERCURRENT", "error", "fc", None)])
        self.assertEqual(rule(fail, "bus_port_conflict")["metrics"]["max_bec_current_a"], 3.2)
        self.assertEqual(new_codes(loads(8, 8, bec_limit_a=5)), [("DRC_BEC_OVERCURRENT", "warn", "fc", None)])

    def test_can_termination(self):
        def bus(**fields):
            return ugv(wired("hub", "sensor_hub_stm32_can", [-.2, 0, .2]),
                       wired("radar", "radar_mmwave_77ghz_ugv", [.45, 0, .2], "hub", "can://can0?node=10"),
                       wired("odo", "ugv_wheel_encoder_pair", [-.3, 0, .1], "hub", "can://can0?node=2"), **fields)
        self.assertEqual(new_codes(run_drc(bus())), [])
        off = run_drc(bus(can_terminated=False))
        hit = next(v for v in off["violations"] if v["code"] == "DRC_CAN_TERMINATION")
        self.assertEqual((hit["severity"], hit["part_id"], hit["metrics"]), ("warn", None, dict(can_node_count=2)))
        self.assertIn("120-ohm terminators", hit["fix_hint"])
        host_off = with_part_fields(bus(), "hub", can_terminated=False)
        self.assertEqual(new_codes(run_drc(host_off)), [("DRC_CAN_TERMINATION", "warn", "hub", None)])
        single = ugv(wired("hub", "sensor_hub_stm32_can", [-.2, 0, .2]),
                     wired("radar", "radar_mmwave_77ghz_ugv", [.45, 0, .2], "hub", "can://can0?node=10"),
                     can_terminated=False)
        self.assertEqual(new_codes(run_drc(single)), [])


def parity_jobs():
    """(name, catalog key, rig) cases covering every new code plus the clean built-in rigs."""
    defs = deepcopy(catalog())
    # The ext rig below has its CoG on the body origin, so a 4 mm CB sits inside the 10 mm righting margin.
    defs["chassis_defs"]["rov"]["buoyancy_center_xyz_m"] = [0, 0, .004]
    cog_z = rov()["budget"]["cog_xyz_m"][2]
    defs["part_defs"]["camera"]["max_depth_m"] = 5
    jobs = [(slug, "base", stock(slug)) for slug in COVERAGE.RIGS]
    jobs += [(f"sample{n}", "base", sample_rig(n)) for n in (1, 3, 4)]
    jobs += [
        ("rov_clean", "base", rov()),
        ("rov_inverted", "base", rov(wired("lead", "battery", [0, 0, .2], mass_g=40000))),
        ("rov_margin", "base", rov(buoyancy_center_xyz_m=[0, 0, cog_z + .006])),
        ("rov_explicit_inverted", "base", rov(buoyancy_center_xyz_m=[0, 0, cog_z - .03])),
        ("rov_trim_warn", "base", rov(net_buoyancy_n=-30)),
        ("rov_trim_volume", "base", rov(displaced_volume_l=3.1)),
        ("rov_depth", "base", rov(wired("depth", "depth_pressure_30bar", [-.1, .1, .05], "nav", "i2c://0x76"),
                                  target_depth_m=400)),
        ("rov_open_air", "base", rov(wired("pitot", "airspeed_pitot_probe", [.2, 0, -.05], "nav", "i2c://0x28"),
                                     wired("flow", "optical_flow", [-.2, 0, -.05], "nav", "i2c://0x42"))),
        ("rov_catalog_cb_depth", "ext", build("rov", [wired("nav", "rov_navigator_controller", [0, 0, 0]),
                                                      wired("cam", "camera", [.2, 0, 0], "nav", "uart://telem1")],
                                              defs)),
        ("usv_flow", "base", build("usv", [wired("fc", "flight_controller", [0, 0, .25]),
                                           wired("flow", "optical_flow", [.2, 0, .2], "fc", "i2c://0x42")])),
        ("ugv_warn", "base", ugv(wired("mast", "battery", [0, 0, .9], mass_g=200000))),
        ("ugv_fail_belly", "base", ugv(wired("mast", "battery", [0, 0, 1.2], mass_g=200000),
                                       wired("belly", "sonar", [0, 0, .01], "fc", "uart://telem1"))),
        ("ugv_volts", "base", ugv(wired("pdb", "can_pdb_hub", [-.2, 0, .2]),
                                  wired("gnss", "gnss_m9n_mast", [-.1, 0, .4], "pdb", "power://24v"),
                                  wired("pack", "battery_12s_solidstate", [-.2, .2, .25], "fc", "uart://telem1"),
                                  wired("box", "compute_rugged_ip67_ai", [.1, 0, .3], "pdb", "power://3v3"))),
        ("ugv_can", "base", ugv(wired("hub", "sensor_hub_stm32_can", [-.2, 0, .2]),
                                wired("radar", "radar_mmwave_77ghz_ugv", [.45, 0, .2], "hub", "can://can0?node=10"),
                                wired("odo", "ugv_wheel_encoder_pair", [-.3, 0, .1], "hub", "can://can0?node=2"),
                                can_terminated=False)),
        ("quad_bec_fail", "base", quad(wired("rx", "radio", [-.08, .06, .03], "fc", "uart://telem1", power_w=8),
                                       wired("son", "sonar", [-.08, -.06, .03], "fc", "uart://telem2", power_w=8))),
        ("quad_bec_warn", "base", quad(wired("rx", "radio", [-.08, .06, .03], "fc", "uart://telem1", power_w=6),
                                       wired("son", "sonar", [-.08, -.06, .03], "fc", "uart://telem2?v=12",
                                             power_w=6))),
    ]
    jobs = [
        (name, key, with_part_fields(rig, "box", supply_voltage_v=72) if name == "ugv_volts"
         else with_part_fields(rig, "hub", can_terminated=False) if name == "ugv_can" else rig)
        for name, key, rig in jobs
    ]
    return jobs, defs


PARITY_SCRIPT = f"""
import * as C from '{CLIENT}';
let raw = '';
for await (const chunk of process.stdin) raw += chunk;
const req = JSON.parse(raw);
const out = req.jobs.map(([name, key, rig]) => C.runDrc(rig, req.catalogs[key]));
process.stdout.write(JSON.stringify(out));
"""


@unittest.skipUnless(NODE, "Node.js is not installed")
class BrowserParity(unittest.TestCase):
    """`runDrc` in client_reconstruct.js returns the same report as `run_drc` for every new check."""

    def test_full_reports_match_python(self):
        jobs, ext = parity_jobs()
        payload = dict(catalogs=dict(base=catalog(), ext=ext), jobs=jobs)
        done = subprocess.run([NODE, "--input-type=module", "-e", PARITY_SCRIPT], input=json.dumps(payload), cwd=ROOT,
                              capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stderr)
        seen = set()
        for (name, key, rig), js in zip(jobs, json.loads(done.stdout)):
            with self.subTest(job=name):
                py = run_drc(rig, asset_catalog=ext if key == "ext" else None)
                for field in ("violations", "rules", "summary", "overlays", "passed", "exit_code", "schema"):
                    self.assertEqual(mismatches(py[field], js[field]), [], field)
                seen.update(v["code"] for v in py["violations"])
        self.assertLessEqual(NEW_CODES, seen)


class PublicSurface(unittest.TestCase):
    def test_touched_files_carry_no_private_token(self):
        for rel in TOUCHED:
            self.assertIsNone(PRIVATE.search((ROOT / rel).read_text(encoding="utf-8")), rel)


if __name__ == "__main__":
    unittest.main()
