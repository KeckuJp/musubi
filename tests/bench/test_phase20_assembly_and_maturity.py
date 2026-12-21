import json
import unittest
from copy import deepcopy

from musubi_bench.maturity_ladder import (
    AUTOMATED_SCREENING_CEILING,
    STAGES,
)
from musubi_bench.maturity_ladder import evaluate_evidence_maturity as maturity
from musubi_bench.mechanism_graph import evaluate_configuration_space_drc as drc
from musubi_bench.multibody_dynamics import compute_rnea_inverse_dynamics as rnea
from musubi_bench.open_hbom import evaluate_open_hbom_drc
from musubi_bench.system_assembly import (
    client_target_cubesat,
    create_assembly,
    cross_morphology_archetypes,
    dock_members,
    evaluate_system_assembly,
    separate_members,
)
from musubi_bench.system_assembly import compile_assembly_to_system as compile_system


class AssemblyTest(unittest.TestCase):
    def setUp(self):
        self.models = cross_morphology_archetypes()
        self.sat = self.models["orbital_servicing_osam_sat"]
        self.target = client_target_cubesat()
        self.a = create_assembly({"host": self.sat, "client": self.target})
        self.edge = {
            "attachment_id": "port",
            "parent_member": "host",
            "parent_link": "left_gripper",
            "child_member": "client",
            "child_link": "cube",
            "origin_xyz_m": [0.16, 0, 0.2],
            "origin_rpy_deg": [0, 0, 0],
            "latch_mode": "capture_grapple",
        }

    def test_shared_pipeline(self):
        self.assertEqual(
            set(self.models),
            {
                "dual_arm_wheeled_manipulator",
                "dual_arm_subsea_rov",
                "legged_wheeled_humanoid",
                "orbital_servicing_osam_sat",
            },
        )
        for key, s in self.models.items():
            with self.subTest(key=key):
                self.assertEqual(len(s["hbom"]["components"]), len(s["links"]))
                self.assertFalse(evaluate_open_hbom_drc(s["hbom"])["findings"])
                report = drc(s)
                self.assertEqual(report["coverage_verdict"], "SAMPLED_CLEAR")
                self.assertEqual(len(report["samples"]), 6)
                for row in report["samples"]:
                    self.assertFalse(rnea(s, q=row["q"])["findings"])
                    self.assertEqual(
                        len(row["harness"]), 2 + int(key == "dual_arm_subsea_rov")
                    )
                self.assertTrue(
                    {"left_gripper", "right_gripper"}
                    <= set(report["samples"][0]["poses"])
                )

    def test_capture_release(self):
        before = deepcopy(self.a)
        b = dock_members(self.a, **self.edge)
        c = separate_members(b, "port")
        self.assertEqual(self.a, before)
        replay = dock_members(
            json.loads(json.dumps(self.a, sort_keys=True)), **self.edge
        )
        self.assertEqual(b["assembly_digest"], replay["assembly_digest"])
        self.assertEqual(drc(compile_system(b)), drc(compile_system(replay)))
        self.assertEqual(len({x["assembly_digest"] for x in (self.a, b, c)}), 3)
        for gen, x in enumerate((b, c), 2):
            self.assertEqual(x["assembly_generation"], gen)
            self.assertEqual(x["revoked_generations"], [gen - 1])
            self.assertEqual(x["invalidated_calibrations"], ["host::star_tracker"])
        first, captured, last = [compile_system(x) for x in (self.a, b, c)]
        self.assertEqual(drc(first), drc(last))
        u, v = [drc(s)["samples"][0] for s in (first, captured)]
        self.assertEqual(v["mass_g"] - u["mass_g"], 4000)
        self.assertNotEqual(u["inertia_kg_m2"], v["inertia_kg_m2"])
        self.assertNotEqual(u["com_xyz_m"], v["com_xyz_m"])
        self.assertEqual(u["visibility"][0]["occlusion_fraction"], 0)
        self.assertEqual(v["visibility"][0]["blockers"], ["client::cube"])
        joint = "host::left_shoulder"
        x, y = [rnea(s, ddq={joint: 1}) for s in (first, captured)]
        self.assertGreater(
            y["joint_generalized_forces"][joint], x["joint_generalized_forces"][joint]
        )
        self.assertNotEqual(x["base_reaction_wrench"], y["base_reaction_wrench"])
        self.assertEqual(rnea(captured)["joint_generalized_forces"][joint], 0)

    def test_tool_mass_and_gravity(self):
        cart = self.models["dual_arm_wheeled_manipulator"]
        self.target["environment_fields"] = cart["environment_fields"]
        a = create_assembly({"host": cart, "client": self.target})
        b = dock_members(a, **dict(self.edge, latch_mode="tool_coupler"))
        s, t = map(compile_system, (a, b))
        self.assertEqual(len(t["environment_fields"]), 1)
        self.assertGreater(
            drc(s)["samples"][0]["support_margin_m"],
            drc(t)["samples"][0]["support_margin_m"],
        )
        joint = "host::left_shoulder"
        self.assertGreater(
            abs(rnea(t)["joint_generalized_forces"][joint]),
            abs(rnea(s)["joint_generalized_forces"][joint]),
        )

    def test_tool_exchange_and_collision(self):
        a = create_assembly(
            {"host": self.sat, "client": self.target, "spare": self.target}
        )
        first = dict(self.edge, operation="dock", latch_mode="tool_coupler")
        second = dict(first, child_member="spare", origin_xyz_m=[-0.86, -0.32, -0.2])
        result = evaluate_system_assembly(
            a, [first, {"operation": "separate", "attachment_id": "port"}, second]
        )
        self.assertEqual(result["assembly"]["assembly_generation"], 4)
        self.assertEqual(result["system"]["detached_members"], ["client"])
        self.assertTrue(
            any(
                f["code"] == "DRC_SELF_COLLISION"
                and set(f["subject"]) == {"host::bus", "spare::cube"}
                for f in result["drc"]["findings"]
            )
        )

    def test_incompatible_fields_and_unknown_sensor(self):
        self.target["environment_fields"] = [{"gravity_m_s2": [0, 0, -9.8]}]
        a = create_assembly({"host": self.sat, "client": self.target}, [self.edge])
        with self.assertRaises(ValueError):
            compile_system(a)
        self.sat["sensors"][0]["link_id"] = "missing"
        with self.assertRaises(ValueError):
            create_assembly({"host": self.sat})

    def test_tree_rejections(self):
        for patch in (
            {"parent_member": "missing"},
            {"child_member": "missing"},
            {"parent_link": "missing"},
            {"child_link": "missing"},
            {"latch_mode": "soft"},
            {"origin_xyz_m": [0, 0]},
            {"origin_rpy_deg": [0, True, 0]},
            {"origin_xyz_m": [0, 0, float("inf")]},
        ):
            with self.assertRaises(ValueError):
                dock_members(self.a, **dict(self.edge, **patch))
        b = dock_members(self.a, **self.edge)
        with self.assertRaises(ValueError):
            dock_members(b, "cycle", "client", "cube", "host", "bus")
        with self.assertRaises(ValueError):
            dock_members(b, **dict(self.edge, attachment_id="second"))
        with self.assertRaises(ValueError):
            separate_members(b, "missing")
        b["assembly_generation"] += 1
        with self.assertRaises(ValueError):
            compile_system(b)
        with self.assertRaises(ValueError):
            create_assembly({})

    def test_namespace_and_component_scope(self):
        x = create_assembly({"a": self.sat, "b": self.sat, "c": self.sat})
        y = dock_members(x, "joint", "a", "bus", "b", "bus", [2, 0, 0], [0, 0, 90])
        t = compile_system(y)
        self.assertEqual(t["detached_members"], ["c"])
        self.assertEqual(len(t["configurations"]), 4)
        self.assertEqual(len(y["invalidated_calibrations"]), 2)
        row = drc(t, 0)["samples"][0]
        self.assertEqual(len(row["harness"]), 4)
        self.assertAlmostEqual(row["poses"]["b::star_tracker"][0][0], 1.68)
        self.assertEqual(len(rnea(t)["joint_generalized_forces"]), t["internal_dof"])

    def test_stale_evidence_and_negative_screen(self):
        evidence = {
            "assembly_digest": self.a["assembly_digest"],
            "analytical_budget": {"mass": True, "power": True, "inertia": True},
        }
        self.assertEqual(
            evaluate_system_assembly(self.a, evidence=evidence)["maturity"][
                "achieved_stage"
            ],
            STAGES[2],
        )
        b = dock_members(self.a, **self.edge)
        with self.assertRaises(ValueError):
            evaluate_system_assembly(b, evidence=evidence)
        evidence.update(assembly_digest=b["assembly_digest"], config_space_passed=True)
        self.assertEqual(
            evaluate_system_assembly(b, evidence=evidence)["maturity"][
                "achieved_stage"
            ],
            STAGES[1],
        )


class MaturityTest(unittest.TestCase):
    def setUp(self):
        d = "a" * 64
        stamp = "2026-01-01T09:00:00+09:00"
        self.b = {
            "schema_valid": True,
            "assembly_digest": d,
            "analytical_budget": {"mass": True, "power": True, "inertia": True},
            "config_space_passed": True,
            "rnea_f2_passed": True,
            "external_simulation": {
                "physics_fidelity": "F3_external_sim_comparison",
                "fidelity_verdict": "MATCH",
                "residuals": [{"t_s": 0, "joint_residuals": {}, "com_residual_m": 0}],
                "max_com_residual_m": 0,
                "max_torque_residual_nm": 0,
                "max_force_residual_n": 0,
                "absolute_tolerance_si": 1e-6,
            },
            "hardware_bench": {"report_digest": d, "timestamp": stamp},
            "field_trial": {"sealed_log_digest": d},
            "public_boundary_scan_passed": True,
        }
        for role in ("acceptance", "legal", "export", "release_go"):
            self.b[role] = {
                "actor_type": "human",
                "signer_id": "fixture",
                "timestamp": stamp,
                "signature": role,
                "assembly_digest": d,
            }
        self.b["release_go"]["decision"] = "GO"

    @staticmethod
    def verifier(role, record, bundle):
        return record["signature"] == role

    def test_consecutive_gates(self):
        for i, key in enumerate(
            (
                "schema_valid",
                "analytical_budget",
                "rnea_f2_passed",
                "external_simulation",
                "hardware_bench",
                "field_trial",
                "acceptance",
                "legal",
                None,
            )
        ):
            b = deepcopy(self.b)
            b.pop(key, None)
            result = maturity(b, verify_human=self.verifier)
            self.assertEqual(result["achieved_stage"], STAGES[i - 1] if i else None)
            self.assertEqual(result["automated_ceiling"], AUTOMATED_SCREENING_CEILING)
            self.assertEqual(result["is_product_accepted"], i >= 7)
            self.assertEqual(result["is_release_authorized"], i == 8)
            self.assertEqual(bool(result["blocking_requirements"]), i < 8)

    def test_no_json_authority(self):
        result = maturity(self.b)
        self.assertEqual(result["achieved_stage"], STAGES[5])
        self.assertFalse(
            result["is_product_accepted"] or result["is_release_authorized"]
        )
        for claim in (
            {"claimed_stage": STAGES[6]},
            {"achieved_stage": STAGES[7]},
            {"is_product_accepted": True},
            {"is_release_authorized": True},
        ):
            with self.assertRaises(ValueError):
                maturity(self.b | claim)
        for patch in (
            {"actor_type": "ai"},
            {"ai_generated": True},
            {"automated": True},
            {"signature": ""},
            {"assembly_digest": "f" * 64},
            {"signature": "wrong"},
        ):
            b = deepcopy(self.b)
            b["acceptance"].update(patch)
            self.assertFalse(
                maturity(b, verify_human=self.verifier)["is_product_accepted"]
            )

    def test_incomplete_release(self):
        for key in ("export", "legal", "release_go", "public_boundary_scan_passed"):
            b = deepcopy(self.b)
            del b[key]
            self.assertFalse(
                maturity(b, verify_human=self.verifier)["is_release_authorized"]
            )
        self.b["release_go"]["decision"] = "HOLD"
        self.assertFalse(
            maturity(self.b, verify_human=self.verifier)["is_release_authorized"]
        )

    def test_malformed_records(self):
        for group, patch, index in (
            ("analytical_budget", {"power": 1}, 0),
            ("external_simulation", {"max_force_residual_n": 0.1}, 2),
            ("external_simulation", {"residuals": [{}]}, 2),
            ("external_simulation", {"absolute_tolerance_si": 1}, 2),
            ("hardware_bench", {"report_digest": "x"}, 3),
            ("hardware_bench", {"timestamp": "2026-01-01"}, 3),
            ("field_trial", {"sealed_log_digest": True}, 4),
        ):
            b = deepcopy(self.b)
            b[group].update(patch)
            self.assertEqual(maturity(b)["achieved_stage"], STAGES[index])
