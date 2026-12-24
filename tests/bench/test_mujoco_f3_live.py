import math
import os
import sys
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from musubi_bench.mechanism_graph import _body, _joint, _system, reference_systems
from musubi_bench.mjcf_export import assembly_to_mjcf, system_to_mjcf
from musubi_bench.multibody_dynamics import compute_rnea_inverse_dynamics, mjcf_to_system
from musubi_bench.system_assembly import create_assembly
from scripts.run_mujoco_f3_correlation import _inverse, _systems, run_all_mujoco_correlations


def mixed_tree():
    links = [_body(name, 500, [0.2, 0.3, 0.4], [0.02, 0.01, 0.03])
             for name in ("base", "arm", "slider", "tip")]
    links[1]["inertia_kg_m2"] = [
        [0.05, 0.001, 0.002], [0.001, 0.06, 0.003], [0.002, 0.003, 0.07],
    ]
    joints = [
        _joint("spin", "base", "arm", [0, 0, 0.1], "continuous", [1, 2, 3]),
        _joint("travel", "arm", "slider", [0.1, 0, 0], "prismatic", [2, 0, 0]),
        _joint("weld", "slider", "tip", [0, 0, 0.1]),
    ]
    joints[1].update(lower=-0.3, upper=0.3)
    return _system(links, joints, {"home": {"spin": 0, "travel": 0}}, [0.1, 0, -9])


class ExportTests(unittest.TestCase):
    def test_structure_and_purity(self):
        system = mixed_tree()
        system["environment_fields"].append({"gravity_m_s2": [0, 0.2, -0.5]})
        system["transducers"].append(dict(type="intermittent_contact", link_id="tip", xyz_m=[0, 0, 0]))
        with patch("builtins.open", side_effect=AssertionError), patch("socket.socket", side_effect=AssertionError):
            export = system_to_mjcf(system, model_name="test & rig")
        self.assertEqual(export, system_to_mjcf(system, model_name="test & rig"))
        self.assertEqual(export["schema"], "musubi.dynamics.mjcf_export/1")
        self.assertTrue(export["export_report"]["human_review_required"])
        self.assertEqual(export["export_report"]["non_ideal_f3_terms"], [])
        self.assertEqual(export["movable_joints"], ["spin", "travel"])
        doc = ET.fromstring(export["mjcf_xml"])
        self.assertEqual(doc.get("model"), "test & rig")
        self.assertEqual(doc.find("compiler").get("angle"), "radian")
        self.assertEqual(doc.find("option").get("gravity"), "0.1 0.2 -9.5")
        self.assertIsNone(doc.find("worldbody/body/joint"))
        self.assertIsNone(doc.find(".//body[@name='tip']/joint"))
        self.assertIsNone(doc.find(".//geom"))
        spin, travel = doc.findall(".//joint")
        self.assertEqual((spin.get("type"), spin.get("limited")), ("hinge", "false"))
        self.assertEqual((travel.get("type"), travel.get("range")), ("slide", "-0.3 0.3"))
        export = system_to_mjcf(system, damping=1.2, frictionloss=0.35, enable_ground_contact=True)
        doc = ET.fromstring(export["mjcf_xml"])
        self.assertEqual(doc.find("worldbody/geom").get("name"), "__ground__")
        self.assertEqual(doc.find(".//body[@name='tip']/geom").get("size"), "0.03")
        for joint in doc.findall(".//joint"):
            self.assertEqual((joint.get("damping"), joint.get("frictionloss")), ("1.2", "0.35"))

    def test_round_trip(self):
        for system in [mixed_tree(), *_systems().values()]:
            export = system_to_mjcf(system)
            restored = mjcf_to_system(export["mjcf_xml"])
            for rate in (0, 0.3):
                states = [dict.fromkeys(export["movable_joints"], value) for value in (0.1, rate, -rate)]
                for key in list(states[0]):
                    if key.endswith("_knee"):
                        states[0][key] = -0.2
                expected, actual = [compute_rnea_inverse_dynamics(model, *states) for model in (system, restored)]
                self.assertLess(math.dist(expected["com_xyz_m"], actual["com_xyz_m"]), 1e-12)
                for key, effort in expected["joint_generalized_forces"].items():
                    self.assertAlmostEqual(effort, actual["joint_generalized_forces"][key], delta=1e-12)

    def test_assembly(self):
        assembly = create_assembly({"host": reference_systems()["cubesat_6u_deployable_wings"]})
        exported = assembly_to_mjcf(assembly, model_name="assembly")
        self.assertEqual(exported["root_link"], "host::bus")
        self.assertEqual(ET.fromstring(exported["mjcf_xml"]).get("model"), "assembly")

    def test_refusals(self):
        for options in (dict(damping=-1), dict(frictionloss=math.inf), dict(timestep_s=0),
                        dict(ground_z_m=math.nan), dict(enable_ground_contact=1)):
            with self.assertRaises(ValueError):
                system_to_mjcf(mixed_tree(), **options)
        for changes in (dict(environment_fields=[]), dict(schema="bad"), dict(joints=[])):
            with self.assertRaises(ValueError):
                system_to_mjcf(dict(mixed_tree(), **changes))
        tree = mixed_tree()
        tree["joints"][0]["axis_xyz"] = [0, 0, 0]
        with self.assertRaises(ValueError):
            system_to_mjcf(tree)


class LiveEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        required = os.environ.get("MUSUBI_REQUIRE_MUJOCO") == "1" or Path(sys.prefix).name == "venv-mujoco"
        result = run_all_mujoco_correlations(require_mujoco=required)
        if result["status"] == "SKIPPED":
            raise unittest.SkipTest(result["reason"])
        cls.results = result["systems"]

    def test_ideal_and_friction(self):
        self.assertEqual(set(self.results), {
            "mobile_manipulator_arm_eye", "cubesat_6u_deployable_wings",
            "dual_arm_wheeled_manipulator", "dual_arm_subsea_rov",
            "legged_wheeled_humanoid", "osam_docked_capture",
        })
        self.assertEqual(self.results["osam_docked_capture"]["assembly_generation"], 2)
        for name, cases in self.results.items():
            with self.subTest(name=name):
                ideal = cases["ideal"]
                self.assertEqual([row["t_s"] for row in ideal["samples"]], [0, 0.05, 0.1, 0.15, 0.2])
                for row in ideal["samples"]:
                    for key in ("q", "dq", "ddq"):
                        self.assertTrue(all(row[key].values()))
                self.assertEqual(ideal["report"]["fidelity_verdict"], "MATCH")
                for key in ("max_torque_residual_nm", "max_force_residual_n", "max_com_residual_m"):
                    self.assertLessEqual(ideal["report"][key], 1e-9)
                self.assertEqual(ideal["maturity"]["achieved_stage"], "M4_EXTERNAL_SIM_CORRELATED")
                self.assertEqual(ideal["maturity"]["blocking_requirements"], ["dated hardware bench report"])
                self.assertIs(ideal["maturity"]["is_product_accepted"], False)
                self.assertEqual(cases["friction"]["report"]["fidelity_verdict"], "MISMATCH")
                self.assertEqual(cases["friction"]["maturity"]["achieved_stage"], "M3_CONFIG_SPACE_SCREENED")

    def test_plane_reaction(self):
        for name in ("legged_wheeled_humanoid", "mobile_manipulator_arm_eye"):
            contact = self.results[name]["contact"]
            self.assertGreater(contact["contacts"], 0)
            self.assertGreater(contact["upward_force_n"], 0)
            self.assertAlmostEqual(contact["report"]["residuals"][0]["joint_residuals"]["lift"],
                                   contact["upward_force_n"], delta=1e-9)
            self.assertEqual(contact["report"]["fidelity_verdict"], "MISMATCH")
            self.assertEqual(contact["maturity"]["achieved_stage"], "M3_CONFIG_SPACE_SCREENED")

    def test_rotated_slide_and_weld(self):
        import mujoco

        system = mixed_tree()
        for joint in system["joints"]:
            joint["origin_rpy_deg"] = [20, 35, -15]
        _inverse(mujoco, system, ideal=True)
