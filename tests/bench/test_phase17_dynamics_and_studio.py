"""Analytical dynamics, saved evidence and browser contracts. No server required."""

import json
from pathlib import Path
import subprocess
import unittest

from musubi_bench import mechanism_graph as graph
from musubi_bench.multibody_dynamics import (
    compare_external_simulation_evidence,
    compute_rnea_inverse_dynamics as rnea,
    evaluate_duty_coupled_mission_erc as mission,
    mjcf_to_system,
    sdf_to_system,
)
from musubi_bench.catalog_loader import catalog

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "python/musubi_bench/ui"


def node(script, data=None):
    result = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            """
        import fs from 'node:fs';
        import {evaluateArticulatedPoseJs as pose, REFERENCE_SYSTEMS_JS as systems,
          previewHbomSwapJs as swap} from './client_reconstruct.js';
        const input = JSON.parse(fs.readFileSync(0,'utf8'));
        """
            + script,
        ],
        input=json.dumps(data),
        cwd=UI,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def codes(result):
    return {f["code"] for f in result["findings"]}


class Dynamics(unittest.TestCase):
    def setUp(self):
        self.arm, self.sat = graph.reference_systems().values()

    def test_all_static_limits(self):
        for s in (self.arm, self.sat):
            for sample in graph.evaluate_configuration_space_drc(s)["samples"]:
                result = rnea(s, sample["q"])
                self.assertEqual(result["physics_fidelity"], "F2_tree_rnea_rigid_body")
                self.assertEqual(
                    result["joint_generalized_forces"].keys(),
                    sample["joint_effort"].keys(),
                )
                for k, tau in sample["joint_effort"].items():
                    self.assertAlmostEqual(
                        result["joint_generalized_forces"][k], tau, delta=1e-7
                    )
                if sample["support_margin_m"] is None:
                    self.assertIsNone(result["dynamic_zmp_margin_m"])
                else:
                    self.assertAlmostEqual(
                        result["dynamic_zmp_margin_m"], sample["support_margin_m"]
                    )

    def test_rotating_slider_and_applied_force(self):
        # Two kg at r=1, speed 3 rad/s, radial speed 2, acceleration 4.
        # Radial force = 2*(4-9), transverse = 2*2*3*2, before tip load.
        j = graph._joint("slide", "base", "tip", graph.Z, "prismatic", (1, 0, 0))
        j["max_effort_n"] = 5
        s = graph._system(
            [graph._body("base", 0, (1, 1, 1)), graph._body("tip", 2000, (1, 1, 1))],
            [j],
            {"home": {"slide": 1}},
            graph.Z,
        )
        result = rnea(
            s,
            dq={"slide": 2},
            ddq={"slide": 4},
            base_angular_vel_rad_s=[0, 0, 3],
            tip_wrenches={"tip": {"force_xyz_n": [1, 0, 0]}},
        )
        self.assertEqual(result["joint_generalized_forces"]["slide"], -11)
        self.assertEqual(result["joint_effort_utilization"]["slide"], 2.2)
        self.assertEqual(result["base_reaction_wrench"]["force_xyz_n"], [-11, 24, 0])
        self.assertEqual(result["base_reaction_wrench"]["torque_xyz_nm"], [0, 0, 24])
        self.assertIn("DRC_DYNAMIC_TORQUE_EXCEEDED", codes(result))

    def test_continuous_inertia_and_bus(self):
        self.sat["max_base_reaction_torque_nm"] = 0.001
        self.sat["joints"][0]["type"] = "continuous"
        result = rnea(self.sat, ddq={"left": 1000})
        self.assertAlmostEqual(
            result["joint_generalized_forces"]["left"],
            350 * (0.14**2 + (0.28**2 + 0.008**2) / 12),
        )
        self.assertTrue(
            {"DRC_DYNAMIC_TORQUE_EXCEEDED", "DRC_BASE_REACTION_TORQUE_EXCEEDED"}
            <= codes(result)
        )
        self.assertIsNone(result["dynamic_zmp_margin_m"])

    def test_acceleration_tipover_and_unknown_state(self):
        self.assertGreater(rnea(self.arm)["dynamic_zmp_margin_m"], 0)
        result = rnea(self.arm, base_linear_accel_m_s2=[40, 0, 0])
        self.assertLess(result["dynamic_zmp_margin_m"], 0)
        self.assertIn("DRC_DYNAMIC_ZMP_OUTSIDE_SUPPORT", codes(result))
        for bad in ({"bad": 0}, {"pan": float("nan")}):
            with self.assertRaises(ValueError):
                rnea(self.arm, dq=bad)
        self.arm["environment_fields"] = []
        with self.assertRaises(ValueError):
            rnea(self.arm)

    def test_duty_coupling(self):
        profile = dict(
            orbit_period_s=3600,
            sunlight_fraction=0.5,
            solar_power_w=60,
            base_power_w=10,
            battery_wh=20,
            max_dod=0.6,
            radiator_capacity_w=25,
            loads=[dict(power_w=100, duty=0.3, data_mbps=20)],
            downlink_mbps=10,
            pass_duration_s=60,
            recorder_capacity_gb=2,
        )
        result = mission(self.sat, profile)
        self.assertEqual(result["eclipse_dod"], 1)
        self.assertEqual(result["recorder_end_mbit"], 21000)
        self.assertEqual(result["energy_balance_wh"], -10)
        self.assertTrue(
            {
                "ERC_ORBIT_ECLIPSE_DOD_EXCEEDED",
                "ERC_THERMAL_DUTY_EXCEEDED",
                "ERC_DATA_RECORDER_OVERFLOW",
                "ERC_DOWNLINK_DEFICIT",
            }
            <= codes(result)
        )
        profile["loads"][0]["duty"] = 0
        self.assertFalse(mission(self.sat, profile)["findings"])
        with self.assertRaises(ValueError):
            mission(self.arm, {"cycle_s": 1, "payload_duty": 1.1})

    def test_xml_loss_and_units(self):
        s = mjcf_to_system("""<mujoco><worldbody><body name="base"><body name="tip" pos="1 0 0">
          <joint name="a" type="hinge" range="-90 90" axis="0 1 0"/>
          <inertial mass="2" pos="1 0 0" diaginertia="1 2 3"/><geom type="mesh"/>
          </body></body></worldbody></mujoco>""")
        self.assertAlmostEqual(s["joints"][0]["upper"], 1.57079632679)
        self.assertAlmostEqual(rnea(s)["joint_generalized_forces"]["a"], -19.62)
        self.assertIn("geom not evaluated", s["import_report"]["losses"])
        s = sdf_to_system("""<sdf><model name="m"><link name="a"/><link name="b">
          <pose>1 2 3 0 0 0</pose><inertial><mass>1.5</mass></inertial></link>
          <joint name="s" type="prismatic"><parent>a</parent><child>b</child>
          <axis><xyz>0 0 1</xyz></axis></joint><plugin/></model></sdf>""")
        self.assertIn("plugin not evaluated", s["import_report"]["losses"])
        self.assertEqual(s["joints"][0]["origin_xyz_m"], [1, 2, 3])
        s["environment_fields"] = [{"gravity_m_s2": [0, 0, -10]}]
        self.assertEqual(rnea(s)["joint_generalized_forces"]["s"], 15)
        for importer in (sdf_to_system, mjcf_to_system):
            with self.assertRaises(ValueError):
                importer("<!DOCTYPE xml><xml/>")

    def test_saved_residuals(self):
        q = self.arm["configurations"]["max_reach"]
        sample = graph.evaluate_configuration_space_drc(self.arm)["samples"][2]
        row = dict(
            t_s=0,
            q=q,
            dq=q,
            ddq=q,
            sim_joint_torques=sample["joint_effort"],
            sim_com_xyz_m=sample["com_xyz_m"],
        )
        compare = compare_external_simulation_evidence
        self.assertEqual(compare(self.arm, [row])["fidelity_verdict"], "MATCH")
        row["sim_joint_torques"]["pan"] += 2
        row["sim_com_xyz_m"][1] += 0.3
        result = compare(self.arm, [row])
        self.assertEqual(result["fidelity_verdict"], "MISMATCH")
        self.assertEqual(result["max_torque_residual_nm"], 2)
        self.assertAlmostEqual(result["max_com_residual_m"], 0.3)
        with self.assertRaises(ValueError):
            compare(self.arm, [row, row])
        with self.assertRaises(ValueError):
            compare(self.arm, [])


class Studio(unittest.TestCase):
    def test_all_browser_poses(self):
        data = node("""
          const output = {};
          for (const [id,s] of Object.entries(systems)) {
            output[id] = Object.fromEntries(Object.keys(s.configurations).map(k => [k,pose(s,k)]));
          }
          console.log(JSON.stringify(output));
        """)
        for name, s in graph.reference_systems().items():
            self.assertEqual(set(data[name]), set(s["configurations"]))
            for sample in graph.evaluate_configuration_space_drc(s, 0)["samples"]:
                js = data[name][sample["configuration"]]
                self.assertAlmostEqual(
                    js["support_margin_m"], sample["support_margin_m"], places=10
                )
                for x, y in zip(js["com_xyz_m"], sample["com_xyz_m"], strict=True):
                    self.assertAlmostEqual(x, y, places=10)
                for k, (p, r) in sample["poses"].items():
                    jp, jr = js["poses"][k]
                    for a, b in zip([p, *r], [jp, *jr], strict=True):
                        for x, y in zip(a, b, strict=True):
                            self.assertAlmostEqual(x, y, places=10)
                for a, b in zip(js["visibility"], sample["visibility"], strict=True):
                    for k in ("sensor_id", "blockers", "occlusion_fraction"):
                        self.assertEqual(a[k], b[k])

    def test_scene_and_preview(self):
        result = node("""
          import {Stage} from './scene.js';
          import {poseControlsHtml} from './ui.js';
          const s=systems.mobile_manipulator_arm_eye, batches=[];
          const stage={R:{upload:(h,b)=>batches.push(b.n)},dyn:{},span:1};
          Stage.prototype.setArticulatedPose.call(stage,pose(s,s.configurations.home));
          const hbom={components:[
            {instance_id:'a',depends_on:['x']},{instance_id:'b',depends_on:['y']},
            {instance_id:'x',supplier:'same'},{instance_id:'y',supplier:'same'}
          ].map(p=>({cost:1,lead_days:2,mass_g:10,...p}))};
          const preview=swap(hbom,'x',{supplier:'other',cost:3,lead_days:5,mass_g:15});
          console.log(JSON.stringify({batches,preview,original:hbom.components[2],
            html:poseControlsHtml(s,hbom,s.configurations.home)}));
        """)
        self.assertTrue(all(n > 0 for n in result["batches"]))
        self.assertIn('data-pose="max_reach"', result["html"])
        self.assertEqual(result["original"]["supplier"], "same")
        p = result["preview"]
        self.assertEqual(p["before"]["subtier_spof"], ["same"])
        self.assertFalse(p["after"]["subtier_spof"])
        self.assertEqual(p["after"]["cost_share_pct"]["x"], 50)
        self.assertEqual((p["delta_mass_g"], p["delta_lead_days"]), (5, 3))
        self.assertTrue(p["advisory_only"] and p["human_compliance_signoff_required"])
        self.assertFalse(p["legal_determination"])

    def test_catalog(self):
        definitions = catalog()
        for slug in [
            "humanoid_biped_torso",
            "microsat_50kg_bus",
            "ugv_mobile_manipulator",
        ]:
            self.assertIn(slug, definitions["chassis"])
        for slug in [
            "cold_gas_propulsion_pod",
            "control_moment_gyro_compact",
            "cryocooler_stirling_70k",
            "deployable_radiator_louvre",
            "eps_mppt_pcd_6u",
            "fiber_optic_gyro_space_3axis",
            "force_torque_6axis_wrist",
            "gripper_parallel_servo_2finger",
            "hall_thruster_xenon_compact",
            "harmonic_servo_brake_joint",
            "joint_quasi_direct_drive_actuator",
            "motorized_lightband_sep_ring",
            "obc_radtol_c2a_dualcore",
            "optical_isl_laser_terminal",
            "payload_eo_multispectral_pushbroom",
            "payload_mwir_lwir_cooled_imager",
            "payload_swir_ingaas_imager",
            "payload_xband_stripmap_sar",
            "space_battery_liion_80wh_heater",
            "sun_sensor_fine_digital",
            "xband_highrate_downlink_tx",
        ]:
            self.assertIn(slug, definitions["parts"])
