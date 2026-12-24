"""Cross-layer regression tests for fixed rigs, URDF loss, and simulation evidence."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch

from musubi_bench.domain_regime import _orbital_period_min, evaluate_8axis_regime, get_domain_regime
from musubi_bench.drc import ground_checks, run_drc
from musubi_bench.sitl_harness import Mission, run_id, run_sitl_verification
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.urdf_import import import_urdf

ROOT = Path(__file__).resolve().parents[2]


def fixed(chassis, **kwargs):
    return normalize_rig(dict(name="Fixed", rig_id="fixed", chassis=chassis, updated_at_ms=0,
                              parts=[part("bat", "battery", [0., 0., 0.])], **kwargs))


def attach(child, parent="base_link", kind="fixed", extra="", inertial=""):
    return (f'<link name="{child}">{inertial}</link><joint name="mount_{child}" type="{kind}">'
            f'<parent link="{parent}"/><child link="{child}"/>{extra}</joint>')


def imported(*links):
    return import_urdf('<robot name="platform"><link name="base_link"/>' + "".join(links) + "</robot>")


def codes(rig, card=None):
    return {(v["rule_id"], v["code"]) for v in evaluate_8axis_regime(rig, sitl_card=card)["violations"]}


class SeamRepairs(unittest.TestCase):
    def test_a_loss_and_dof(self):
        camera = attach("camera", kind="revolute",
                        extra='<axis xyz="0 0 1"/><limit lower="-1" upper="2" effort="3" velocity="4"/>',
                        inertial='<inertial><mass value=".2"/><inertia ixx="1" ixy=".1" ixz=".2" '
                                 'iyy="2" iyz=".3" izz="3"/></inertial>')
        loss = imported(camera, attach("arm", kind="floating"), attach("slide", kind="planar"),
                        attach("imu", extra='<origin xyz="0 0 .1"/>'))["import_loss_report"]
        self.assertEqual(loss["dropped_DoF_count"], 10)
        kept = loss["preserved_features"]
        self.assertEqual(kept["link_masses_kg"], {"camera": .2})
        self.assertEqual(kept["fixed_mounts"][0]["xyz"], [0, 0, .1])
        approx = loss["approximated_features"]
        joint = approx["flattened_joints"][0]
        self.assertEqual((joint["name"], joint["type"], joint["axis"]), ("mount_camera", "revolute", [0, 0, 1]))
        self.assertEqual(joint["limit"], dict(lower=-1, upper=2, effort=3, velocity=4))
        self.assertEqual(approx["link_inertias"][0]["inertia_kg_m2"], [[1, .1, .2], [.1, 2, .3], [.2, .3, 3]])
        self.assertEqual(imported(attach("camera"))["import_loss_report"]["dropped_DoF_count"], 0)
        with self.assertRaises(ValueError):
            imported(camera.replace('effort="3"', 'effort="nan"'))

    def test_b_space_and_leg_chains(self):
        for name in ("cubesat", "satellite", "spacecraft", "reaction_wheel_3axis", "mtq", "magnetorquer",
                     "star_tracker", "solar_panel", "sband"):
            self.assertEqual(imported(attach(name), attach("imu"))["domain"], "space", name)
        for flat in (False, True):
            for sides in (("left", "right"), ("fl", "fr", "rl", "rr")):
                links = [attach("imu")]
                for side in sides:
                    hip = side + "_hip"
                    links.extend([attach(hip), attach(side + "_knee", "base_link" if flat else hip)])
                inf = imported(*links)["chassis_inference"]
                self.assertEqual(inf["actuator_counts"]["legs"], len(sides))
                self.assertEqual(inf["chassis"], "ugv" if len(sides) == 2 else "ugv_quadruped")

    def test_c_signed_support_and_node_parity(self):
        # Execute the actual browser function with the same budget, including an asymmetric track.
        cases, expected = [], []
        for center, y in ((0, 0), (0, .25), (0, .28), (0, -.28), (.125, .125), (.125, .405)):
            chassis = dict(bounds_m=[[0, center - .25, 0], [1, center + .25, 1]], default_span_m=1)
            args = [dict(chassis_span_m=1, parts=[]), {}, dict(cog_xyz_m=[0, y, .4]), chassis]
            metrics = {}
            findings = ground_checks(*args, metrics)
            self.assertAlmostEqual(metrics["lateral_support_margin_m"], .25 - abs(y - center))
            if center == y:
                self.assertEqual((metrics["ssf"], metrics["tipover_angle_deg"], findings), (.625, 32., []))
            else:
                self.assertLessEqual(metrics["tipover_angle_deg"], 0)
                self.assertEqual((findings[0]["code"], findings[0]["severity"]), ("DRC_UGV_ROLLOVER_RISK", "error"))
            cases.append(args)
            expected.append([metrics, findings])
        source = (ROOT / "python/musubi_bench/ui/client_reconstruct.js").read_text()
        source += """
const cases = JSON.parse(process.argv[2]);
console.log(JSON.stringify(cases.map(args => {
  const metrics = {};
  return [metrics, groundChecks(...args, metrics)];
})));
"""
        out = subprocess.check_output(["node", "--input-type=module", "-", json.dumps(cases)], input=source, text=True,
                                      cwd=ROOT / 'python/musubi_bench/ui')
        self.assertEqual(json.loads(out), expected)

    def test_d_failsafe_default_and_explicit(self):
        mismatch = ("safe_degradation_failsafe", "DRC_FAILSAFE_DOMAIN_MISMATCH")
        for mode in (None, "positive_buoyancy_ascent"):
            for net in (None, -1., -5.):
                self.assertEqual(mismatch in codes(fixed("rov", net_buoyancy_n=net, failsafe_mode=mode)), net == -5.)

    def test_e_real_saturation_and_both_vocabularies(self):
        rig = fixed("cubesat_6u_leo")
        rig["parts"].extend([part("rw", "reaction_wheel_3axis", [0, 0, 0], max_momentum_nms=.00001),
                             part("mtq", "magnetorquer_3axis", [0, .05, 0])])
        violation = ("rigid_body_control_allocation", "DRC_RW_MOMENTUM_UNMANAGED")
        self.assertNotIn(violation, codes(rig))
        card = run_sitl_verification(rig, duration_s=2)
        self.assertEqual(card["metrics"]["max_rw_momentum_pct"], 100.)
        self.assertGreater(card["event_counts"]["MOMENTUM_SATURATION"], 0)
        self.assertIn(violation, codes(rig, card))
        for key in ("rw_momentum_pct", "max_rw_momentum_pct"):
            self.assertIn(violation, codes(rig, {"metrics": {key: 95}}))
        for key in ("events", "diagnosed_events"):
            for kind in ("RW_MOMENTUM_SATURATION", "MOMENTUM_SATURATION"):
                self.assertIn(violation, codes(rig, {"events": [], key: [{"kind": kind}]}))

    def test_f_altitude_aliases(self):
        rig = fixed("cubesat_6u_leo")
        primary = dict(rig, orbit_altitude_km=1000)
        alias = dict(rig, orbital_altitude_km=1000)
        self.assertEqual(normalize_rig(primary), normalize_rig(alias))
        self.assertEqual(normalize_rig(primary), normalize_rig(dict(alias, orbit_altitude_km=1000)))
        with self.assertRaises(ValueError):
            run_sitl_verification(dict(alias, orbit_altitude_km=550), duration_s=1)
        period, _ = _orbital_period_min(alias, get_domain_regime("space"))
        card = run_sitl_verification(alias, duration_s=1)
        self.assertAlmostEqual(period * 60, card["mission"]["orbital_period_s"], delta=.051)
        self.assertEqual(card["mission"]["orbital_altitude_km"], 1000)
        self.assertEqual(card["run_id"], run_sitl_verification(primary, duration_s=1)["run_id"])

    def test_g_identity(self):
        rig = fixed("ugv")
        fault = dict(kind="gnss_dropout", start_s=1, end_s=2, severity=.5, part_id="a", azimuth_deg=0)
        def identity(r=rig, f=fault):
            return run_id(r, 4, .1, [f], 42)
        baseline = identity()
        for key, val in dict(start_s=.9, end_s=3, severity=1, part_id="b", azimuth_deg=10).items():
            self.assertNotEqual(baseline, identity(f={**fault, key: val}))
        for key, val in dict(orbit_altitude_km=900, eclipse_fraction=.3, initial_soc_pct=40, solar_power_w=5).items():
            self.assertNotEqual(baseline, identity({**rig, key: val}))
        cage = rig["safety_cage"]
        for key in cage:
            self.assertNotEqual(baseline, identity(dict(rig, safety_cage={**cage, key: None})))
        self.assertEqual(baseline, identity(f=dict(reversed(list(fault.items())))))

    def test_g_subframe_excursions(self):
        original = Mission.position
        def impulse(mission, t):
            xyz = original(mission, t)
            if round(t, 6) in (.03, .07):
                xyz[1] += .1
            return xyz
        with patch.object(Mission, "position", impulse):
            card = run_sitl_verification(fixed("ugv"), duration_s=1, physics_mode="rigid_body_6dof")
        blocks = [e for e in card["diagnosed_events"] if e["kind"] == "SAFETY_CAGE_BLOCK"]
        self.assertEqual([e["t_s"] for e in blocks], [.03, .07])
        self.assertEqual(card["metrics"]["safety_cage_breaches"], 2)
        self.assertEqual(card["metrics"]["safety_cage_breach_s"], .04)
        self.assertTrue(card["run"]["frames"][1]["guard_blocked"])
        self.assertFalse(card["run"]["frames"][2]["guard_blocked"])

    def test_fixed_golden(self):
        # Baseline normalized rig, six-rule report and eight-axis evaluation, excluding the new metric.
        golden = {
            "quadrotor": "dd74d8d939bf47809fa4a28c72eb6e1be489ad186d309a105460d2857a491e88",
            "ugv": "e3d988d7397aca4d1bafcd7f7217c4ef612906a45665c22028073ef1784a2eac",
            "usv": "9bba75c03765a79160aae1ae13438780f925fdf8d075684d0f078c70278850d2",
            "rov": "4f94882fdf05fbf0ceb167237efb2f8c9c9e6884e4c4673e64325b7315d3c95b",
            "cubesat_6u_leo": "406031c1279e21727b98499803ccaee4964285167dd7337c1ae5b7f2a01d0c20",
        }
        for chassis, digest in golden.items():
            rig = fixed(chassis)
            report = run_drc(rig)
            if chassis == "ugv":
                report["rules"][1]["metrics"].pop("lateral_support_margin_m")
            data = json.dumps([rig, report, evaluate_8axis_regime(rig)], sort_keys=True)
            self.assertEqual(sha256(data.encode()).hexdigest(), digest, chassis)
