"""Coverage, hygiene and anti-clone checks for the 4-domain built-in UxV catalog."""

from collections import Counter
import json
import unittest

from musubi_bench.asset_builder import check_asset
from musubi_bench.catalog_loader import BUILTIN, MATERIALS, PRIVATE, SHAPES, VOLUMES, catalog
from musubi_bench.drc import run_drc
from musubi_bench.spatial import normalize_rig, part

ORIGINAL_CHASSIS = ("quadrotor", "hexacopter", "vtol", "fixed_wing", "ugv", "usv", "rov")
ORIGINAL_PARTS = ("compute_box", "flight_controller", "fc_h7_redundant", "gnss", "rtk_antenna", "gnss_rtk_dualband",
                  "mcu_node", "camera", "thermal_gimbal", "lidar", "lidar_dome", "lidar_dome_360", "optical_flow",
                  "rangefinder_laser", "sonar", "imu", "radio", "battery")
NEW_CHASSIS = {
    "air": ("fpv_quad_5in", "cinewhoop_ducted", "octocopter_heavy", "coaxial_x8", "tailsitter_vtol"),
    "ground": ("ugv_tracked", "ugv_ackermann", "ugv_quadruped", "ugv_amr_warehouse"),
    "surface": ("usv_monohull", "usv_rib_harbor"),
    "subsurface": ("rov_heavy_6dof", "auv_torpedo"),
}
NEW_PARTS = {
    "avionics": ("fc_cube_triple_imu", "fc_mini_f7", "fc_wing_fixed", "ugv_motor_driver_can",
                 "rov_navigator_controller", "can_pdb_hub", "pwm_servo_rail", "esc_4in1_60a", "esc_heavy_120a_can",
                 "thruster_esc_subsea"),
    "navigation": ("gnss_helical_l1l2", "gnss_chokering_base", "gnss_m9n_mast", "compass_external_rm3100",
                   "imu_tactical_mems", "ins_fog_grade", "ahrs_subsea_titanium", "dvl_janus_4beam", "dvl_compact_rov",
                   "usbl_transponder", "usbl_transceiver_head", "depth_pressure_30bar", "depth_pressure_100bar",
                   "airspeed_pitot_probe", "ugv_wheel_encoder_pair", "ugv_ground_doppler_radar", "uwb_anchor_tag"),
    "perception": ("lidar_3d_16ch", "lidar_3d_128ch", "lidar_solidstate_fwd", "lidar_2d_safety_ugv",
                   "lidar_slam_tilted", "camera_stereo_vio", "camera_rgb_nadir", "camera_multispectral_ag",
                   "camera_eo_ir_gimbal_heavy", "camera_gige_machine", "camera_fpv_lowlat", "subsea_camera_hd_tilt",
                   "subsea_led_lumen_pair", "sonar_imaging_multibeam", "sonar_sidescan_transducer",
                   "echosounder_singlebeam", "echosounder_multibeam_bathymetry", "ctd_conductivity_temp_depth",
                   "svp_sound_velocity_probe", "do_dissolved_oxygen_optode", "turbidity_fluorometer_probe",
                   "altimeter_radar_60ghz", "radar_mmwave_77ghz_ugv", "ultrasonic_bumper_ugv",
                   "gas_methane_laser_sensor", "weather_ultrasonic_anemometer"),
    "compute": ("compute_edge_orin_compact", "compute_rugged_ip67_ai", "compute_subsea_bottle", "companion_sbc_linux",
                "fpga_vision_bridge", "sensor_hub_stm32_can", "eth_ptp_rugged_switch", "nvme_mission_recorder",
                "blackbox_sd_logger"),
    "communications": ("radio_900mhz_longrange", "radio_mesh_mimo_ip", "modem_lte_5g_dual", "satcom_iridium_sbd",
                       "ais_vhf_transceiver", "acoustic_modem_subsea", "tether_interface_rov",
                       "rc_elrs_diversity_rx"),
    "power": ("battery_4s_5000mah", "battery_6s_16000mah_heavy", "battery_12s_solidstate", "battery_ugv_48v_lifepo4",
              "battery_subsea_4s_tube", "power_hall_sensor_200a", "subsea_grabber_2jaw"),
}
NEW_CHASSIS_SLUGS = tuple(s for group in NEW_CHASSIS.values() for s in group)
NEW_PART_SLUGS = tuple(s for group in NEW_PARTS.values() for s in group)
# Sensor volumes the catalog contract fixes: (kind, default_fov_deg or None, elevation_deg or None).
VOLUME_SPEC = {
    "dvl_janus_4beam": ("downward_beam", 60, None), "dvl_compact_rov": ("downward_beam", 50, None),
    "usbl_transponder": ("dome", 140, [10, 90]), "usbl_transceiver_head": ("downward_beam", 120, None),
    "ugv_ground_doppler_radar": ("cone", None, None),
    "lidar_3d_16ch": ("dome", None, None), "lidar_3d_128ch": ("dome", None, None),
    "lidar_solidstate_fwd": ("frustum", None, None), "lidar_2d_safety_ugv": ("disc", 270, None),
    "lidar_slam_tilted": ("dome", None, None), "camera_stereo_vio": ("frustum", None, None),
    "camera_rgb_nadir": ("downward_beam", None, None), "camera_multispectral_ag": ("downward_beam", None, None),
    "camera_eo_ir_gimbal_heavy": ("frustum", None, None), "camera_gige_machine": ("frustum", None, None),
    "camera_fpv_lowlat": ("frustum", None, None), "subsea_camera_hd_tilt": ("frustum", None, None),
    "subsea_led_lumen_pair": ("cone", None, None), "sonar_imaging_multibeam": ("frustum", 120, None),
    "sonar_sidescan_transducer": ("downward_beam", 150, None), "echosounder_singlebeam": ("downward_beam", 12, None),
    "echosounder_multibeam_bathymetry": ("downward_beam", 130, None),
    "altimeter_radar_60ghz": ("downward_beam", None, None), "radar_mmwave_77ghz_ugv": ("frustum", None, None),
    "ultrasonic_bumper_ugv": ("cone", None, None), "gas_methane_laser_sensor": ("downward_beam", None, None),
}
VEHICLE_SHAPES = {"air": 10, "ground": 10, "surface": 10, "subsurface": 10}


def manifest_path(category, slug):
    return BUILTIN / ("chassis" if category == "chassis" else "parts") / f"{slug}.json"


class CatalogCoverageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.defs = catalog()

    def test_catalog_reaches_115_builtin_assets(self):
        chassis, parts = self.defs["chassis"], self.defs["parts"]
        self.assertEqual(len(NEW_CHASSIS_SLUGS), 13)
        self.assertEqual(len(NEW_PART_SLUGS), 77)
        self.assertGreaterEqual(len(chassis), 20)
        self.assertGreaterEqual(len(parts), 95)
        self.assertGreaterEqual(len(chassis) + len(parts), 115)
        self.assertLessEqual({*ORIGINAL_CHASSIS, *NEW_CHASSIS_SLUGS}, set(chassis))
        self.assertLessEqual({*ORIGINAL_PARTS, *NEW_PART_SLUGS}, set(parts))
        # Studio keeps the curated original order first and then lists every added asset exactly once.
        self.assertEqual(tuple(chassis[:len(ORIGINAL_CHASSIS)]), ORIGINAL_CHASSIS)
        self.assertEqual(tuple(parts[:len(ORIGINAL_PARTS)]), ORIGINAL_PARTS)
        self.assertEqual(len(chassis), len(set(chassis)))
        self.assertEqual(len(parts), len(set(parts)))
        self.assertEqual(set(parts), set(self.defs["part_defs"]))
        self.assertEqual(set(chassis), set(self.defs["chassis_defs"]))

    def test_every_domain_has_a_real_lineup(self):
        domains = Counter(row["domain"] for row in self.defs["chassis_defs"].values())
        self.assertGreaterEqual(domains["air"], 8)
        self.assertGreaterEqual(domains["ground"], 5)
        self.assertGreaterEqual(domains["surface"], 3)
        self.assertGreaterEqual(domains["subsurface"], 3)
        for domain, slugs in NEW_CHASSIS.items():
            for slug in slugs:
                self.assertEqual(self.defs["chassis_defs"][slug]["domain"], domain, slug)
        for category, slugs in NEW_PARTS.items():
            for slug in slugs:
                self.assertEqual(self.defs["part_defs"][slug]["category"], category, slug)

    def test_every_builtin_asset_passes_check_asset_and_public_surface_guard(self):
        rows = [("chassis", s) for s in self.defs["chassis"]] + [("part", s) for s in self.defs["parts"]]
        self.assertGreaterEqual(len(rows), 115)
        for category, slug in rows:
            path = manifest_path(category, slug)
            source = path.read_text(encoding="utf-8")
            with self.subTest(slug=slug):
                self.assertEqual(check_asset(source, path), {"passed": True, "findings": []})
                self.assertIsNone(PRIVATE.search(source))
                self.assertEqual(json.loads(source)["slug"], slug)

    def test_new_chassis_are_physically_plausible_vehicles(self):
        for slug in NEW_CHASSIS_SLUGS:
            row = self.defs["chassis_defs"][slug]
            with self.subTest(slug=slug):
                shapes = row["primitives"]
                self.assertGreaterEqual(len(shapes), VEHICLE_SHAPES[row["domain"]])
                self.assertGreaterEqual(len({p["op"] for p in shapes}), 2)
                self.assertGreaterEqual(len({p["material"] for p in shapes}), 3)
                self.assertTrue(all(p["op"] in SHAPES and p["material"] in MATERIALS for p in shapes))
                self.assertGreater(row["empty_mass_g"], 0)
                self.assertGreater(row["hover_power_w_per_kg"], 0)
                self.assertGreater(row["cog_limit_m"], 0)
                self.assertTrue(row["supports"])
                lo, hi = row["bounds_m"]
                self.assertLessEqual(row["default_span_m"], 1.2 * max(b - a for a, b in zip(lo, hi)))
                cage = row["default_safety_cage"]
                self.assertTrue(cage["enabled"])
                self.assertGreater(cage["bounds_m"]["z"][1], 0)
                if row["domain"] == "air":
                    self.assertGreaterEqual(len(row["rotors"]), 4)
                    self.assertGreater(row["max_thrust_g"], 1.8 * row["empty_mass_g"])
                    self.assertEqual(sum(r["dir"] for r in row["rotors"]), 0)
                else:
                    self.assertEqual(row["rotors"], [])
                    self.assertIsNone(row["max_thrust_g"])
        air = self.defs["chassis_defs"]
        self.assertEqual(len(air["octocopter_heavy"]["rotors"]), 8)
        self.assertEqual(len(air["coaxial_x8"]["rotors"]), 8)
        self.assertEqual(sorted({r["pos_m"][2] for r in air["coaxial_x8"]["rotors"]}).__len__(), 2)
        self.assertEqual({r["axis"] for r in air["tailsitter_vtol"]["rotors"]}, {"x"})
        self.assertIn("wing", {p["op"] for p in air["tailsitter_vtol"]["primitives"]})

    def test_new_parts_are_distinct_engineered_models(self):
        seen = Counter()
        for slug in NEW_PART_SLUGS:
            row = self.defs["part_defs"][slug]
            with self.subTest(slug=slug):
                shapes = row["primitives"]
                self.assertGreaterEqual(len(shapes), 3)
                self.assertGreaterEqual(len({p["material"] for p in shapes}), 2)
                self.assertGreater(row["mass_g"], 0)
                self.assertGreaterEqual(row["power_w"], 0)
                self.assertGreaterEqual(row["capacity_wh"], 0)
                self.assertIn(row["bus_kind"], (None, "uart", "can", "spi", "i2c", "csi", "eth", "usb", "power"))
                self.assertIsInstance(row["ports_provided"], dict)
                self.assertGreaterEqual(len(row["description"]), 80)
                volume = row["sensor_volume"]
                self.assertTrue(volume is None or volume["kind"] in VOLUMES)
                # Density of the declared envelope stays between foam-light antennas and solid metal.
                half = row["half_extents_m"]
                density = row["mass_g"] / (8e6 * half[0] * half[1] * half[2])
                self.assertTrue(0.05 <= density <= 3.0, density)
            seen[(row["mass_g"], tuple(row["half_extents_m"]))] += 1
        self.assertEqual([k for k, n in seen.items() if n > 1], [])
        for slug, (kind, fov, elevation) in VOLUME_SPEC.items():
            volume = self.defs["part_defs"][slug]["sensor_volume"]
            with self.subTest(slug=slug):
                self.assertEqual(volume["kind"], kind)
                if fov is not None:
                    self.assertEqual(volume["default_fov_deg"], fov)
                if elevation is not None:
                    self.assertEqual(volume["elevation_deg"], elevation)
        cap = {s: self.defs["part_defs"][s]["capacity_wh"] for s in NEW_PARTS["power"]}
        self.assertAlmostEqual(cap["battery_4s_5000mah"], 14.8 * 5)
        self.assertAlmostEqual(cap["battery_6s_16000mah_heavy"], 22.2 * 16)
        self.assertAlmostEqual(cap["battery_12s_solidstate"], 44.4 * 22)
        self.assertAlmostEqual(cap["battery_ugv_48v_lifepo4"], 51.2 * 40)
        self.assertAlmostEqual(cap["battery_subsea_4s_tube"], 14.8 * 18)
        for slug in ("gnss_helical_l1l2", "gnss_chokering_base", "gnss_m9n_mast"):
            self.assertEqual(self.defs["part_defs"][slug]["datum_hint"], "explicit_msl_or_hae")


def wired(pid, kind, xyz, host=None, binding=None, rpy=(0, 0, 0)):
    return part(pid, kind, xyz, rpy, connected_to=host, binding=binding)


RIGS = {
    "octocopter_heavy": [
        wired("fc", "fc_cube_triple_imu", [0, 0, .1715]),
        wired("gnss", "gnss_helical_l1l2", [-.08, 0, .338], "fc", "serial://gps1?baud=230400"),
        wired("hall", "power_hall_sensor_200a", [0, -.1, -.047], "fc", "i2c://0x45"),
        wired("pack", "battery_6s_16000mah_heavy", [-.06, 0, -.07]),
        wired("edge", "compute_edge_orin_compact", [0, .1, -.054]),
        wired("turret", "camera_eo_ir_gimbal_heavy", [.3, 0, -.1645], "edge", "eth://192.168.20.11"),
        wired("mesh", "radio_mesh_mimo_ip", [0, .06, .2455], "edge", "eth://192.168.20.12"),
    ],
    "ugv_tracked": [
        wired("box", "compute_rugged_ip67_ai", [-.15, 0, .3015]),
        wired("pack", "battery_ugv_48v_lifepo4", [0, 0, .13]),
        wired("canhub", "can_pdb_hub", [-.15, -.12, .2675]),
        wired("lidar", "lidar_3d_128ch", [.0, 0, .64], "box", "eth://192.168.30.10"),
        wired("safety", "lidar_2d_safety_ugv", [.46, 0, .34], "box", "eth://192.168.30.11"),
        wired("radar", "radar_mmwave_77ghz_ugv", [.432, 0, .21], "canhub", "can://can0?node=10"),
        wired("drive", "ugv_motor_driver_can", [.1, .12, .2825], "canhub", "can://can0?node=1"),
        wired("odo", "ugv_wheel_encoder_pair", [-.3, 0, .1], "canhub", "can://can0?node=2"),
        wired("sonic", "ultrasonic_bumper_ugv", [-.43, 0, .15], "canhub", "can://can0?node=3", (0, 0, 180)),
        wired("gnss", "gnss_helical_l1l2", [-.46, .20, .48], "box", "serial://ttyS1?baud=230400"),
        wired("lte", "modem_lte_5g_dual", [-.15, .12, .3205], "box", "usb://1-1"),
    ],
    "ugv_quadruped": [
        wired("edge", "compute_edge_orin_compact", [-.05, 0, .6255]),
        wired("pack", "battery_12s_solidstate", [0, 0, .5]),
        wired("slam", "lidar_slam_tilted", [.1, 0, .675], "edge", "eth://192.168.40.10"),
        wired("vio", "camera_stereo_vio", [.378, 0, .44], "edge", "usb://2-1"),
        wired("ch4", "gas_methane_laser_sensor", [.15, 0, .3815], "edge", "serial://ttyTHS1?baud=115200"),
        wired("uwb", "uwb_anchor_tag", [-.2, .06, .6145], "edge", "serial://ttyTHS2?baud=921600"),
    ],
    "usv_monohull": [
        wired("box", "compute_rugged_ip67_ai", [-.35, 0, .2715]),
        wired("pack", "battery_ugv_48v_lifepo4", [-.75, 0, .3405]),
        wired("hub", "sensor_hub_stm32_can", [-.35, .15, .2385], "box", "can://can0?node=5"),
        wired("mbes", "echosounder_multibeam_bathymetry", [.15, 0, -.44], "box", "eth://192.168.50.10"),
        wired("mesh", "radio_mesh_mimo_ip", [.1, .12, .5505], "box", "eth://192.168.50.11"),
        wired("sbes", "echosounder_singlebeam", [.5, 0, -.39], "hub", "serial://uart1?baud=4800"),
        wired("ais", "ais_vhf_transceiver", [.1, -.12, .5505], "hub", "serial://uart2?baud=38400"),
        wired("wind", "weather_ultrasonic_anemometer", [.32, 0, 1.261], "hub", "serial://uart3?baud=9600"),
        wired("gnss-port", "gnss_helical_l1l2", [-.1, .18, 1.005], "box", "serial://ttyS1?baud=230400"),
        wired("gnss-stbd", "gnss_helical_l1l2", [-.1, -.18, 1.005], "box", "serial://ttyS2?baud=230400"),
    ],
    "rov_heavy_6dof": [
        wired("bottle", "compute_subsea_bottle", [0, 0, -.3]),
        wired("switch", "eth_ptp_rugged_switch", [0, 0, -.38], "bottle", "eth://10.0.0.2"),
        wired("power", "can_pdb_hub", [-.3, .25, -.3]),
        wired("dvl", "dvl_janus_4beam", [-.35, 0, -.36], "switch", "eth://10.0.0.20"),
        wired("fls", "sonar_imaging_multibeam", [.68, 0, .5425], "switch", "eth://10.0.0.21"),
        wired("cam", "subsea_camera_hd_tilt", [.83, .2, -.1], "switch", "eth://10.0.0.22"),
        wired("tether", "tether_interface_rov", [.1, .25, .5005], "switch", "eth://10.0.0.23"),
        wired("lamps", "subsea_led_lumen_pair", [.8, -.2, -.1], "power", "power://lamp-1"),
        wired("ahrs", "ahrs_subsea_titanium", [.3, 0, -.3], "bottle", "serial://ttyS1?baud=115200"),
        wired("usbl", "usbl_transponder", [-.5, .3, .6205], "bottle", "serial://ttyS2?baud=9600"),
        wired("depth", "depth_pressure_100bar", [-.5, -.3, .5255], "bottle", "serial://ttyS3?baud=9600"),
        wired("grab", "subsea_grabber_2jaw", [.8825, 0, -.3], "bottle", "serial://ttyS4?baud=57600"),
    ],
    "auv_torpedo": [
        wired("bottle", "compute_subsea_bottle", [.05, 0, 0]),
        wired("pack", "battery_12s_solidstate", [-.3, 0, 0]),
        wired("ins", "ins_fog_grade", [.42, 0, 0], "bottle", "eth://10.1.0.10"),
        wired("dvl", "dvl_janus_4beam", [.65, 0, -.04], "bottle", "eth://10.1.0.11"),
        wired("sss", "sonar_sidescan_transducer", [.1, 0, -.11], "bottle", "eth://10.1.0.12"),
        wired("modem", "acoustic_modem_subsea", [-.6, 0, .2065], "bottle", "serial://ttyS1?baud=9600"),
        wired("sbd", "satcom_iridium_sbd", [-.25, 0, .114], "bottle", "serial://ttyS2?baud=19200"),
        wired("ctd", "ctd_conductivity_temp_depth", [.6, 0, .13], "bottle", "serial://ttyS3?baud=9600"),
        wired("depth", "depth_pressure_100bar", [-.55, 0, -.1125], "bottle", "serial://ttyS4?baud=9600"),
    ],
}


class RepresentativeRigDrcTests(unittest.TestCase):
    """Each new vehicle domain assembles a realistic multi-part rig that clears every DRC rule."""

    @classmethod
    def setUpClass(cls):
        cls.defs = catalog()

    def test_new_vehicle_rigs_pass_all_six_rules_without_findings(self):
        covered = {self.defs["chassis_defs"][slug]["domain"] for slug in RIGS}
        self.assertEqual(covered, {"air", "ground", "surface", "subsurface"})
        for slug, parts in RIGS.items():
            with self.subTest(chassis=slug):
                kinds = {p["kind"] for p in parts}
                self.assertLessEqual(kinds, set(NEW_PART_SLUGS))
                rig = normalize_rig(dict(name=f"{slug} coverage rig", chassis=slug, parts=parts),
                                     asset_catalog=self.defs)
                report = run_drc(rig, asset_catalog=self.defs)
                self.assertTrue(report["passed"], report["violations"])
                self.assertEqual(report["exit_code"], 0)
                self.assertEqual(report["summary"]["error_count"], 0, report["violations"])
                self.assertEqual(report["summary"]["warn_count"], 0, report["violations"])
                self.assertEqual(report["summary"]["pass_count"], report["summary"]["total_rules"])
                self.assertEqual(report["violations"], [])
                budget = rig["budget"]
                self.assertLessEqual(budget["cog_offset_xy_m"], budget["cog_limit_m"])
                if budget["thrust_to_weight"] is not None:
                    self.assertGreaterEqual(budget["thrust_to_weight"], 1.8)
                # The same rig always yields the same report.
                self.assertEqual(run_drc(rig, asset_catalog=self.defs), report)

    def test_sensor_cones_are_tested_for_the_new_sensors(self):
        rig = normalize_rig(dict(name="auv", chassis="auv_torpedo", parts=RIGS["auv_torpedo"]),
                            asset_catalog=self.defs)
        cones = {c["part_id"]: c for c in run_drc(rig, asset_catalog=self.defs)["overlays"]["fov_cones"]}
        self.assertEqual(set(cones), {"dvl", "sss"})
        self.assertTrue(all(c["kind"] == "downward_cone" and c["status"] == "pass" for c in cones.values()))
        self.assertEqual(cones["sss"]["half_angle_deg"], 75.0)
        rig = normalize_rig(dict(name="rov", chassis="rov_heavy_6dof", parts=RIGS["rov_heavy_6dof"]),
                            asset_catalog=self.defs)
        cones = {c["part_id"]: c["kind"] for c in run_drc(rig, asset_catalog=self.defs)["overlays"]["fov_cones"]}
        self.assertEqual(cones, {"dvl": "downward_cone", "fls": "frustum", "cam": "frustum", "lamps": "frustum",
                                 "usbl": "sky_cone"})

    def test_a_crowded_rig_on_a_new_chassis_is_still_caught(self):
        parts = [dict(p) for p in RIGS["octocopter_heavy"]]
        # Push the turret into the battery and hang the mesh radio inside a rotor disc.
        parts[5] = dict(parts[5], mount_xyz_m=[-.06, 0, -.09])
        parts[6] = dict(parts[6], mount_xyz_m=[.555, .23, .1])
        rig = normalize_rig(dict(name="crowded", chassis="octocopter_heavy", parts=parts), asset_catalog=self.defs)
        report = run_drc(rig, asset_catalog=self.defs)
        codes = {v["code"] for v in report["violations"]}
        self.assertFalse(report["passed"])
        self.assertIn("DRC_PART_OVERLAP", codes)
        self.assertIn("DRC_ROTOR_STRIKE", codes)


if __name__ == "__main__":
    unittest.main()
