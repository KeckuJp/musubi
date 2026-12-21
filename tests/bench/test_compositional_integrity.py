"""Saved-only contracts across kinematics, supply, evidence and passive telemetry."""

import binascii
import json
import struct
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path

from musubi_bench import open_hbom as hb
from musubi_bench.catalog_loader import catalog
from musubi_bench.mechanism_graph import evaluate_configuration_space_drc as drc
from musubi_bench.mechanism_graph import (
    legacy_rig_to_system,
    reference_systems,
    urdf_to_system,
)
from musubi_bench.physics_budget import compute_budget
from musubi_bench.rigid_body_6dof import compute_inertia_tensor
from musubi_bench.spatial import normalize_rig, part
from musubi_bridges.binary_bus import decode_binary_stream
from musubi_bridges.space_ccsds_c2a import (
    ForbiddenCommandFrameError,
    SidecarWriter,
    decode_space_packet,
    import_c2a_tlm,
)


class Contracts(unittest.TestCase):
    def test_legacy(self):
        defs = catalog()
        for chassis in ("quadrotor", "ugv", "usv", "rov", "cubesat_6u_leo"):
            rig = normalize_rig(
                {
                    "name": "Fixed",
                    "rig_id": "fixed",
                    "chassis": chassis,
                    "updated_at_ms": 0,
                    "parts": [part("bat", "battery", [0.01, 0.02, 0.0])],
                }
            )
            system = legacy_rig_to_system(rig, defs)
            self.assertEqual(system["internal_dof"], 0)
            self.assertEqual(system["legacy_rig"], rig)
            self.assertEqual(system["budget"], compute_budget(rig, defs))
            expected = compute_inertia_tensor(rig, defs)
            result = drc(system)
            self.assertEqual(result["coverage_verdict"], "SAMPLED_CLEAR")
            self.assertTrue(result["human_review_required"])
            x = result["samples"][0]
            self.assertAlmostEqual(x["mass_g"], system["budget"]["total_mass_g"])
            for i in range(3):
                self.assertAlmostEqual(x["com_xyz_m"][i], expected["cog_xyz_m"][i])
                for j in range(3):
                    self.assertAlmostEqual(
                        x["inertia_kg_m2"][i][j], expected["inertia_kg_m2"][i][j]
                    )

    def test_mechanisms(self):
        cart, sat = reference_systems().values()
        for system, n in [(cart, 2), (sat, 1)]:
            result = drc(system)
            a, b = result["samples"][0], result["samples"][n]
            self.assertEqual(a["visibility"][0]["occlusion_fraction"], 0)
            self.assertEqual(b["visibility"][0]["occlusion_fraction"], 1)
            self.assertNotEqual(a["inertia_kg_m2"], b["inertia_kg_m2"])
            self.assertIn(
                "DRC_DYNAMIC_SELF_OCCLUSION", {f["code"] for f in result["findings"]}
            )
        result = drc(cart)
        self.assertGreater(result["samples"][0]["support_margin_m"], 0)
        self.assertLess(result["samples"][2]["support_margin_m"], 0)
        for code in (
            "COM_OUTSIDE_SUPPORT",
            "JOINT_EFFORT_MARGIN",
            "HARNESS_FLEX_VIOLATION",
            "REGEN_OVERVOLTAGE",
        ):
            self.assertIn("DRC_" + code, {f["code"] for f in result["findings"]})
        cart["links"][-1]["primitives"][0]["size_xyz_m"] = [3, 3, 3]
        self.assertTrue(
            {"DRC_SELF_COLLISION", "DRC_SWEPT_COLLISION"}
            <= {f["code"] for f in drc(cart)["findings"]}
        )
        cart["joints"][0]["parent"] = "wrist"
        with self.assertRaises(ValueError):
            drc(cart)

    def test_urdf(self):
        s = urdf_to_system(
            """<robot><link name="base"/><link name="arm"><inertial><origin xyz="1 0 0"/><mass value="2"/><inertia ixx="1" iyy="2" izz="3" ixy="0.1" ixz="0" iyz="0"/></inertial></link><joint name="j" type="revolute"><parent link="base"/><child link="arm"/><axis xyz="0 1 0"/><limit lower="-1" upper="2" effort="4" velocity="3"/></joint></robot>"""
        )
        self.assertTrue(s["import_report"]["losses"])
        self.assertEqual(s["joints"][0]["max_effort_nm"], 4)
        self.assertEqual(s["joints"][0]["axis_xyz"], [0, 1, 0])
        self.assertEqual(s["links"][1]["inertia_kg_m2"][0][1], 0.1)
        s["environment_fields"] = [{"gravity_m_s2": [0, 0, -10]}]
        self.assertAlmostEqual(drc(s)["samples"][0]["joint_effort"]["j"], -20)
        s["joints"][0].update(type="prismatic", axis_xyz=[0, 0, 1])
        s["configurations"]["home"]["j"] = 1
        x = drc(s)["samples"][0]
        self.assertEqual(x["com_xyz_m"], [1, 0, 1])
        self.assertEqual(x["joint_effort"]["j"], 20)

    def test_tm(self):
        class Sink(SidecarWriter):
            count = 0

            def emit_line(self, line):
                self.count += 1
                return line

        writer = Sink()

        def frame(first, data):
            b = struct.pack(">HHH", first, 0xC001, len(data) + 1) + data
            return b + struct.pack(">H", binascii.crc_hqx(b, 65535))

        for first in range(65536):
            if first & 4096:
                with self.assertRaises(ForbiddenCommandFrameError):
                    decode_space_packet(frame(first, b"x"), writer=writer)
        valid = frame(2049, bytes.fromhex("000000018000ff"))
        for bad in (
            valid[:-1],
            valid + b"x",
            valid[:-1] + bytes([valid[-1] ^ 1]),
            frame(8192, b"x"),
        ):
            with self.assertRaises(ValueError):
                decode_space_packet(bad, writer=writer, time_format="CUC")
        self.assertEqual(writer.count, 0)
        r = decode_space_packet(valid, time_format="CUC", writer=writer)
        self.assertEqual(
            (r["time_ns"], r["apid"], r["payload_hex"]), (1500000000, 1, "ff")
        )
        self.assertEqual(json.loads(r["sidecar"])["record"]["namespace"], "space.sat")
        self.assertEqual(writer.count, 1)
        self.assertEqual(
            decode_space_packet(
                frame(2049, bytes.fromhex("400001000003e8")), time_format="P"
            )["time_ns"],
            86401000000000,
        )

    def test_tlm(self):
        for text in [
            "name,type,offset,unit\ntemp,UINT16,0,K",
            '[{"name":"temp","type":"u16","unit":"K"}]',
        ]:
            report = import_c2a_tlm(text)
            for k in ("conformance", "binary_conformance"):
                self.assertEqual(len(report[k]["checks"]), 5)
                self.assertTrue(report[k]["passed"])
            self.assertIn(
                "258",
                json.dumps(decode_binary_stream(report["binary_profile"], b"\x01\x02")),
            )
        with self.assertRaises(ValueError):
            import_c2a_tlm("name,type,offset\na,u16,0\nb,u16,1")

    def guard(self, r):
        self.assertIs(r["advisory_only"], True)
        self.assertIs(r["legal_determination"], False)
        self.assertIs(r["human_compliance_signoff_required"], True)
        return r

    def test_inventory(self):
        h = {
            "components": [
                {"instance_id": "a", "depends_on": ["x"], "cost": 40, "lead_days": 1},
                {"instance_id": "b", "depends_on": ["x"], "cost": 30, "lead_days": 3},
                {
                    "instance_id": "x",
                    "supplier": "hidden",
                    "cost": 30,
                    "lead_days": 5,
                    "tags": ["synthetic_restricted", "synthetic_fraction"],
                    "forbidden_uses": ["orbit"],
                    "type": "firmware",
                    "battery": True,
                    "orbital": True,
                },
            ]
        }
        policy = {"end_use": "orbit", "de_minimis_pct": 25, "max_lead_days": 7}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "policy.json"
            path.write_text(json.dumps(policy))
            r = self.guard(hb.evaluate_open_hbom_drc(h, vault=path))
        self.assertEqual(r["critical_path"], ["b", "x"])
        self.assertEqual(r["de_minimis_pct"], 30)
        self.assertEqual(len({x["code"] for x in r["findings"]}), 7)
        doc = self.guard(hb.export_cyclonedx(h))["document"]
        h2 = self.guard(hb.import_cyclonedx(doc))
        self.assertEqual(hb.export_cyclonedx(h2)["document"], doc)
        self.assertEqual(hb.evaluate_open_hbom_drc(h2, policy), r)
        self.assertTrue(self.guard(hb.map_spdx_3_0_1(h))["loss_report"])
        self.guard(hb.rule_templates())
        salt = b"0" * 16
        e = self.guard(hb.seal_blinded_hbom(h, salt, policy))
        self.assertNotIn("hidden", json.dumps(e))
        self.assertTrue(
            self.guard(hb.verify_blinded_hbom(e, h, salt, policy))["verified"]
        )
        h["components"][2]["cost"] = 31
        self.assertFalse(hb.verify_blinded_hbom(e, h, salt, policy)["verified"])
        h["components"][2]["depends_on"] = ["a"]
        with self.assertRaises(ValueError):
            hb.evaluate_open_hbom_drc(h)

    def test_nested_identity(self):
        doc = {
            "bomFormat": "CycloneDX",
            "specVersion": "1.6",
            "components": [
                {
                    "type": "device",
                    "name": "motor",
                    "bom-ref": "motor-ref",
                    "properties": [{"name": "musubi:instance_id", "value": "elbow"}],
                    "components": [
                        {
                            "type": "firmware",
                            "name": "driver",
                            "version": "1",
                            "bom-ref": "fw",
                        }
                    ],
                }
            ],
            "dependencies": [{"ref": "motor-ref", "dependsOn": ["fw"]}],
        }
        h = hb.import_cyclonedx(doc)
        self.assertEqual(h["components"][0]["instance_id"], "elbow")
        self.assertEqual(h["components"][1]["parent_instance"], "elbow")
        self.assertEqual(
            hb.import_cyclonedx(hb.export_cyclonedx(h)["document"])["components"],
            h["components"],
        )
        self.assertEqual(
            {r["relationshipType"] for r in hb.map_spdx_3_0_1(h)["relationships"]},
            {"contains", "dependsOn"},
        )

    def test_swap(self):
        cart, sat = reference_systems().values()
        part = deepcopy(cart["links"][2])
        part["supplier"] = "hidden"
        self.assertNotIn(
            "hidden", json.dumps(self.guard(hb.export_blackbox_envelope(part)))
        )
        original = deepcopy(cart)
        r = self.guard(
            hb.evaluate_part_swap_impact(
                cart,
                {"components": [{"instance_id": "elbow"}]},
                "elbow",
                {
                    "mass_g": 900,
                    "tags": ["synthetic_restricted"],
                    "heritage": {
                        "temp": [-5, 20],
                        "cycles": 100,
                        "thermal": {"envelope": 100, "expired": True},
                    },
                },
                {"qualification": {"temp": [-10, 20], "cycles": 90, "thermal": 80}},
            )
        )
        self.assertNotEqual(r["before_digest"], r["after_digest"])
        self.assertEqual(cart, original)
        self.assertTrue(r["supply"]["added"])
        self.assertEqual(r["delta_qualification_tests"], ["temp", "thermal"])
        self.assertEqual(r["invalidated_calibrations"], ["tool_eye"])
        for field in ("support_margin_m", "joint_effort", "regen_margin_j"):
            self.assertNotEqual(
                *(r["physics"][k]["samples"][2][field] for k in ("before", "after"))
            )
        r = self.guard(
            hb.evaluate_part_swap_impact(
                sat,
                {"components": [{"instance_id": "battery"}]},
                "battery",
                {"capacity_wh": 20},
                {},
            )
        )
        self.assertEqual(
            [r["physics"][k]["eclipse_dod"] for k in ("before", "after")], [0.3, 0.6]
        )
        self.assertAlmostEqual(r["physics"]["delta"]["eclipse_dod"], 0.3)
        rw = hb.evaluate_part_swap_impact(
            sat, {"components": [{"instance_id": "rw"}]}, "rw", {"mass_g": 330}, {}
        )
        self.assertEqual(rw["invalidated_calibrations"], ["tracker"])
