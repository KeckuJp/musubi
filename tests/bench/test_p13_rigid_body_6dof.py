"""Unit tests for 6-DoF rigid-body inertia, control allocation, attitude oscillation, voltage sag and LEO CubeSat SITL."""

from __future__ import annotations

import ast
from copy import deepcopy
import json
import math
from pathlib import Path
import re
import sys
import time
import unittest

from musubi_bench.catalog_loader import PRIVATE, catalog, rotation_rows
from musubi_bench.rigid_body_6dof import (
    PHYSICS_FIDELITY_6DOF,
    PHYSICS_FIDELITY_LEGACY,
    YAW_DRAG_COEFF_M,
    analyze_control_allocation,
    compute_inertia_tensor,
    extract_rate_control_gains,
    simulate_6dof_screening,
)
from musubi_bench.sitl_harness import EVENT_KINDS, MISSIONS, compare_sitl_revisions, run_sitl_verification
from musubi_bench.spatial import normalize_rig, part

ROOT = Path(__file__).resolve().parents[2]
TRACK2_FILES = (
    "python/musubi_bench/rigid_body_6dof.py",
    "python/musubi_bench/sitl_harness.py",
    "tests/bench/test_p13_rigid_body_6dof.py",
)
TRACK2_MODULES = TRACK2_FILES[:2]


def quad_rig(*, extra=(), battery="battery", battery_xyz=(0.0, 0.0, -0.032), chassis="quadrotor", **rig_kw):
    return dict(
        name="6-DoF test multirotor",
        chassis=chassis,
        safety_cage=dict(enabled=True),
        parts=[
            part("fc", "flight_controller", [0.0, 0.0, 0.02]),
            part("battery", battery, list(battery_xyz), connected_to="fc", binding="power://main"),
            part("gnss", "gnss", [-0.04, 0.0, 0.12], connected_to="fc", binding="serial://gps1"),
            *extra,
        ],
        **rig_kw,
    )


def ugv_rig():
    return dict(
        name="6-DoF corridor rover",
        chassis="ugv",
        parts=[
            part("fc", "flight_controller", [0.0, 0.0, 0.2]),
            part("battery", "battery", [-0.1, 0.0, 0.12], connected_to="fc", binding="power://main"),
            part("gnss", "gnss", [-0.2, 0.0, 0.4], connected_to="fc", binding="serial://gps1"),
            part("lidar", "lidar_dome_360", [0.25, 0.0, 0.36], connected_to="fc", binding="uart://telem2", fov_deg=360.0),
        ],
    )


def usv_rig():
    return dict(
        name="6-DoF survey vessel",
        chassis="usv",
        parts=[
            part("fc", "flight_controller", [0.0, 0.0, 0.3]),
            part("battery", "battery", [0.0, 0.0, 0.2], connected_to="fc", binding="power://main"),
            part("gnss", "gnss", [-0.2, 0.0, 0.6], connected_to="fc", binding="serial://gps1"),
        ],
    )


def rov_rig():
    return dict(
        name="6-DoF inspection ROV",
        chassis="rov",
        parts=[
            part("fc", "rov_navigator_controller", [0.25, 0.15, -0.05]),
            part("battery", "battery_subsea_4s_tube", [-0.05, 0.0, -0.09], connected_to="fc", binding="power://main"),
            part("dvl", "dvl_compact_rov", [0.15, -0.15, -0.1], connected_to="fc", binding="eth://dvl"),
            part("gnss", "gnss", [-0.2, 0.2, 0.15], connected_to="fc", binding="serial://gps1"),
        ],
    )


def space_catalog() -> dict:
    """Self-contained custom asset catalog with a 6U LEO CubeSat chassis and spacecraft ADCS/power parts."""
    base = deepcopy(catalog())
    cubesat_6u = dict(
        schema="musubi.uxv.chassis/1",
        slug="cubesat_6u",
        label="6U LEO CubeSat Bus",
        domain="space",
        empty_mass_g=3400.0,
        max_thrust_g=None,
        hover_power_w_per_kg=1.2,
        cog_limit_m=0.025,
        description="6U aluminum dispenser bus (300 x 200 x 100 mm) for low-Earth-orbit nadir and target pointing.",
        default_span_m=0.30,
        bounds_m=[[-0.15, -0.10, -0.05], [0.15, 0.10, 0.05]],
        rotors=[],
        supports=[{"box_m": [[-0.14, -0.09, -0.045], [0.14, 0.09, 0.045]]}],
        default_safety_cage=dict(
            enabled=True,
            bounds_m=dict(x=[-40.0, 40.0], y=[-40.0, 40.0], z=[-40.0, 40.0]),
            max_speed_mps=6.0,
            max_tilt_deg=32.0,
            max_divergence_m=4.0,
        ),
        primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "alu", "size_m": [0.30, 0.20, 0.10]}],
    )
    space_parts = dict(
        adcs_obc=dict(
            schema="musubi.uxv.part/1",
            slug="adcs_obc",
            label="Spacecraft OBC / ADCS Controller",
            category="avionics",
            mass_g=280.0,
            power_w=5.5,
            capacity_wh=0.0,
            bus_kind=None,
            ports_provided=dict(uart=4, can=2, i2c=2, spi=2, power=4),
            description="Integrated flight computer and attitude determination controller.",
            half_extents_m=[0.045, 0.045, 0.012],
            requires_wiring=False,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "pcb", "size_m": [0.09, 0.09, 0.024]}],
        ),
        battery_space_28v=dict(
            schema="musubi.uxv.part/1",
            slug="battery_space_28v",
            label="28 V LEO Li-Ion Battery Pack",
            category="power",
            mass_g=680.0,
            power_w=0.0,
            capacity_wh=38.0,
            bus_kind="power",
            ports_provided={},
            description="28.0 V 38 Wh space-grade lithium-ion battery module with heater and bus protection.",
            half_extents_m=[0.045, 0.042, 0.022],
            requires_wiring=False,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "graphite", "size_m": [0.09, 0.084, 0.044]}],
        ),
        reaction_wheel_3axis=dict(
            schema="musubi.uxv.part/1",
            slug="reaction_wheel_3axis",
            label="3-Axis Reaction Wheel Triad",
            category="avionics",
            mass_g=540.0,
            power_w=3.5,
            capacity_wh=0.0,
            bus_kind="can",
            ports_provided={},
            description="Three-axis orthogonal reaction wheel assembly (2 mNm max torque, 30 mNms momentum capacity).",
            half_extents_m=[0.035, 0.035, 0.030],
            requires_wiring=True,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "anod", "size_m": [0.07, 0.07, 0.06]}],
        ),
        reaction_wheel_1axis=dict(
            schema="musubi.uxv.part/1",
            slug="reaction_wheel_1axis",
            label="Single-Axis Reaction Wheel",
            category="avionics",
            mass_g=190.0,
            power_w=1.4,
            capacity_wh=0.0,
            bus_kind="can",
            ports_provided={},
            description="1-axis modular reaction wheel aligned with its local +X spin axis.",
            half_extents_m=[0.024, 0.024, 0.015],
            requires_wiring=True,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "cyl", "pos_m": [0.0, 0.0, 0.0], "material": "anod", "radius_m": 0.024, "height_m": 0.03}],
        ),
        magnetorquer_3axis=dict(
            schema="musubi.uxv.part/1",
            slug="magnetorquer_3axis",
            label="3-Axis Magnetorquer Rods",
            category="avionics",
            mass_g=210.0,
            power_w=1.2,
            capacity_wh=0.0,
            bus_kind="i2c",
            ports_provided={},
            description="Three-axis magnetic torque rods for continuous LEO reaction wheel momentum desaturation.",
            half_extents_m=[0.04, 0.035, 0.012],
            requires_wiring=True,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "copper", "size_m": [0.08, 0.07, 0.024]}],
        ),
        solar_panel_1u_body=dict(
            schema="musubi.uxv.part/1",
            slug="solar_panel_1u_body",
            label="1U Body-Mounted Solar Patch (7 W)",
            category="power",
            mass_g=95.0,
            power_w=0.0,
            capacity_wh=0.0,
            bus_kind="power",
            ports_provided={},
            description="7 W body-mounted GaAs solar cell patch.",
            half_extents_m=[0.048, 0.048, 0.003],
            requires_wiring=False,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "glass", "size_m": [0.096, 0.096, 0.006]}],
        ),
        solar_array_6u_deployable=dict(
            schema="musubi.uxv.part/1",
            slug="solar_array_6u_deployable",
            label="6U Deployable GaAs Solar Wing (44 W)",
            category="power",
            mass_g=460.0,
            power_w=0.0,
            capacity_wh=0.0,
            bus_kind="power",
            ports_provided={},
            description="44 W dual-wing deployable triple-junction GaAs solar array for 6U LEO missions.",
            half_extents_m=[0.14, 0.09, 0.004],
            requires_wiring=False,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "glass", "size_m": [0.28, 0.18, 0.008]}],
        ),
        payload_imager=dict(
            schema="musubi.uxv.part/1",
            slug="payload_imager",
            label="Earth-Observation Multispectral Imager",
            category="perception",
            mass_g=1650.0,
            power_w=9.5,
            capacity_wh=0.0,
            bus_kind="uart",
            ports_provided={},
            description="Nadir optical imager payload.",
            half_extents_m=[0.045, 0.042, 0.038],
            requires_wiring=True,
            sensor_volume=dict(kind="frustum", default_fov_deg=20.0, default_range_m=5.0),
            datum_hint=None,
            primitives=[{"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "alu", "size_m": [0.09, 0.084, 0.076]}],
        ),
        cold_gas_thruster=dict(
            schema="musubi.uxv.part/1",
            slug="cold_gas_thruster",
            label="Cold-Gas Micro-Thruster",
            category="avionics",
            mass_g=320.0,
            power_w=1.5,
            capacity_wh=0.0,
            bus_kind="can",
            ports_provided={},
            description="100 mN aft station-keeping propulsion module.",
            half_extents_m=[0.025, 0.025, 0.02],
            requires_wiring=True,
            sensor_volume=None,
            datum_hint=None,
            primitives=[{"op": "cyl", "pos_m": [0.0, 0.0, 0.0], "material": "alu", "radius_m": 0.02, "height_m": 0.04}],
        ),
    )
    base["chassis"].append("cubesat_6u")
    base["chassis_defs"]["cubesat_6u"] = cubesat_6u
    for slug, pdef in space_parts.items():
        base["parts"].append(slug)
        base["part_defs"][slug] = pdef
    return base


class AnalyticInertiaAndAllocationTests(unittest.TestCase):
    def test_inertia_tensor_matches_analytic_parallel_axis_theorem(self):
        defs = space_catalog()
        # Symmetric 6U chassis box: m_c = 3.4 kg, bounds = [-0.15..0.15, -0.10..0.10, -0.05..0.05] -> centroid [0, 0, 0]
        # Half-extents h_c = [0.15, 0.10, 0.05].
        # Add one rotated offset payload box: m_p = 1.6 kg, h_p = [0.06, 0.04, 0.02], mount = [0.12, -0.07, 0.03],
        # mount_rpy_deg = [25, -35, 50], plus a near-point sensor mass m_s = 0.5 kg at [-0.09, 0.05, -0.02].
        rig = dict(
            name="Analytic inertia probe",
            chassis="cubesat_6u",
            chassis_span_m=0.30,
            parts=[
                dict(
                    part_id="box_payload",
                    kind="payload_imager",
                    mount_xyz_m=[0.12, -0.07, 0.03],
                    mount_rpy_deg=[25.0, -35.0, 50.0],
                    mass_g=1600.0,
                    half_extents_m=[0.06, 0.04, 0.02],
                ),
                dict(
                    part_id="point_mass",
                    kind="adcs_obc",
                    mount_xyz_m=[-0.09, 0.05, -0.02],
                    mount_rpy_deg=[0.0, 0.0, 0.0],
                    mass_g=500.0,
                    half_extents_m=[1e-7, 1e-7, 1e-7],
                ),
            ],
        )
        got = compute_inertia_tensor(rig, defs)

        m_c, pos_c, h_c = 3.4, [0.0, 0.0, 0.0], [0.15, 0.10, 0.05]
        m_p, pos_p, h_p = 1.6, [0.12, -0.07, 0.03], [0.06, 0.04, 0.02]
        m_s, pos_s = 0.5, [-0.09, 0.05, -0.02]
        m_tot = m_c + m_p + m_s
        cog_exp = [(m_c * pos_c[i] + m_p * pos_p[i] + m_s * pos_s[i]) / m_tot for i in range(3)]

        self.assertAlmostEqual(got["mass_kg"], m_tot, delta=1e-12)
        for g_c, e_c in zip(got["cog_xyz_m"], cog_exp):
            self.assertAlmostEqual(g_c, e_c, delta=1e-12)

        def hand_box_contrib(m, pos, rot, hx, hy, hz):
            loc = [m / 3.0 * (hy * hy + hz * hz), m / 3.0 * (hx * hx + hz * hz), m / 3.0 * (hx * hx + hy * hy)]
            r = [pos[i] - cog_exp[i] for i in range(3)]
            r2 = sum(v * v for v in r)
            out = [[0.0] * 3 for _ in range(3)]
            for i in range(3):
                for j in range(3):
                    rot_ij = sum(rot[i][k] * loc[k] * rot[j][k] for k in range(3))
                    pat_ij = m * ((r2 if i == j else 0.0) - r[i] * r[j])
                    out[i][j] = rot_ij + pat_ij
            return out

        eye = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
        i_c = hand_box_contrib(m_c, pos_c, eye, *h_c)
        i_p = hand_box_contrib(m_p, pos_p, rotation_rows([25.0, -35.0, 50.0]), *h_p)
        i_s = hand_box_contrib(m_s, pos_s, eye, 0.0, 0.0, 0.0)

        i_exp = [[i_c[r][c] + i_p[r][c] + i_s[r][c] for c in range(3)] for r in range(3)]
        for r in range(3):
            for c in range(3):
                self.assertAlmostEqual(got["inertia_kg_m2"][r][c], i_exp[r][c], delta=1e-10)
                self.assertAlmostEqual(got["inertia_kg_m2"][r][c], got["inertia_kg_m2"][c][r], delta=1e-15)

        # Verify principal moments preserve trace and determinant, and inverse * tensor = I_3.
        trace_i = sum(i_exp[k][k] for k in range(3))
        self.assertAlmostEqual(sum(got["principal_moments_kg_m2"]), trace_i, delta=1e-10)
        inv = got["inertia_inv_kg_m2"]
        for r in range(3):
            for c in range(3):
                prod_rc = sum(inv[r][k] * got["inertia_kg_m2"][k][c] for k in range(3))
                self.assertAlmostEqual(prod_rc, 1.0 if r == c else 0.0, delta=1e-11)

    def test_multirotor_control_allocation_rank_cog_trim_and_n_minus_1(self):
        defs = catalog()
        quad = normalize_rig(quad_rig(), asset_catalog=defs)
        hexa = normalize_rig(quad_rig(chassis="hexacopter"), asset_catalog=defs)

        q_alloc = analyze_control_allocation(quad, defs)
        h_alloc = analyze_control_allocation(hexa, defs)

        self.assertEqual(q_alloc["actuator_count"], 4)
        self.assertEqual(q_alloc["controllability_rank"], 4)
        self.assertEqual(q_alloc["yaw_drag_coeff_m"], YAW_DRAG_COEFF_M)
        self.assertTrue(q_alloc["hover_feasible"])
        self.assertFalse(q_alloc["n_minus_1_controllable"])
        self.assertEqual(q_alloc["n_minus_1_rank_min"], 3)

        self.assertEqual(h_alloc["actuator_count"], 6)
        self.assertEqual(h_alloc["controllability_rank"], 4)
        self.assertTrue(h_alloc["hover_feasible"])
        self.assertTrue(h_alloc["n_minus_1_controllable"])
        self.assertEqual(h_alloc["n_minus_1_rank_min"], 4)

        # Shift heavy payload toward +Y (left side): +Y rotors (0 and 2) must carry higher hover throttle than -Y (1, 3).
        left_heavy = normalize_rig(
            quad_rig(extra=[part("side_mass", "thermal_gimbal", [0.0, 0.16, -0.04], connected_to="fc",
                                 binding="uart://telem2", mass_g=550.0)]),
            asset_catalog=defs,
        )
        lh_alloc = analyze_control_allocation(left_heavy, defs)
        u = lh_alloc["hover_per_rotor_fraction"]
        self.assertGreater(u[0], u[1] + 0.08)
        self.assertGreater(u[2], u[3] + 0.08)
        self.assertGreater(lh_alloc["max_hover_rotor_pct"], q_alloc["max_hover_rotor_pct"] + 10.0)

        # Verify B @ u reproduces [m * g, 0, 0, 0]^T exactly.
        b_mat = lh_alloc["effectiveness_matrix"]
        m_kg = compute_inertia_tensor(left_heavy, defs)["mass_kg"]
        wrench = [sum(b_mat[row][j] * u[j] for j in range(4)) for row in range(4)]
        self.assertAlmostEqual(wrench[0], m_kg * 9.80665, delta=1e-4)
        for torque_axis in wrench[1:]:
            self.assertAlmostEqual(torque_axis, 0.0, delta=1e-5)

    def test_space_reaction_wheel_rank_desaturation_and_parasitic_thruster_torque(self):
        defs = space_catalog()
        full_3rw = dict(
            name="3-axis CubeSat",
            chassis="cubesat_6u",
            parts=[
                part("obc", "adcs_obc", [0.0, 0.0, 0.0]),
                part("batt", "battery_space_28v", [0.0, 0.0, -0.01], connected_to="obc", binding="power://bus"),
                part("rw", "reaction_wheel_3axis", [0.0, 0.0, 0.01], connected_to="obc", binding="can://adcs"),
                part("mtq", "magnetorquer_3axis", [0.04, 0.0, 0.0], connected_to="obc", binding="i2c://0x20"),
                dict(
                    part("thr", "cold_gas_thruster", [-0.14, 0.04, -0.02], connected_to="obc", binding="can://prop"),
                    thrust_n=0.5,
                ),
            ],
        )
        info_3 = compute_inertia_tensor(full_3rw, defs)
        alloc_3 = analyze_control_allocation(full_3rw, defs, inertia_info=info_3)
        self.assertEqual(alloc_3["controllability_rank"], 3)
        self.assertTrue(alloc_3["desaturation_capable"])

        # Analytic parasitic torque: r = mount - cog, F = [0.5, 0, 0] -> r x F = [0, r_z * 0.5, -r_y * 0.5].
        cog = info_3["cog_xyz_m"]
        ry = 0.04 - cog[1]
        rz = -0.02 - cog[2]
        expected_tau = math.hypot(0.5 * rz, -0.5 * ry)
        self.assertAlmostEqual(alloc_3["parasitic_cog_torque_nm"], expected_tau, delta=1e-11)

        # Degraded 2-wheel CubeSat (only X and Y single-axis wheels mounted, no magnetorquer) -> rank 2.
        degraded_2rw = dict(
            name="2-wheel degraded CubeSat",
            chassis="cubesat_6u",
            parts=[
                part("obc", "adcs_obc", [0.0, 0.0, 0.0]),
                part("rw_x", "reaction_wheel_1axis", [0.03, 0.0, 0.0], [0.0, 0.0, 0.0],
                     connected_to="obc", binding="can://rw1"),
                part("rw_y", "reaction_wheel_1axis", [0.0, 0.03, 0.0], [0.0, 0.0, 90.0],
                     connected_to="obc", binding="can://rw2"),
            ],
        )
        alloc_2 = analyze_control_allocation(degraded_2rw, defs)
        self.assertEqual(alloc_2["controllability_rank"], 2)
        self.assertFalse(alloc_2["desaturation_capable"])

    def test_terrestrial_surface_ground_and_subsurface_allocation_summaries(self):
        defs = catalog()
        for rig, expected_rank in ((ugv_rig(), 2), (usv_rig(), 2), (rov_rig(), 4)):
            norm = normalize_rig(rig, asset_catalog=defs)
            alloc = analyze_control_allocation(norm, defs)
            self.assertEqual(alloc["controllability_rank"], expected_rank)
            self.assertIn("static_trim_margin", alloc)
            self.assertIn("n_minus_1_controllable", alloc)


class Uav6DofOscillationAndVoltageSagTests(unittest.TestCase):
    def test_excessive_rate_gain_and_asymmetric_cog_oscillate_and_tuning_fixes_it(self):
        offset_payload = part(
            "offset_cam", "thermal_gimbal", [0.0, 0.14, -0.04],
            connected_to="fc", binding="uart://telem2", mass_g=480.0,
        )
        centered_payload = part(
            "offset_cam", "thermal_gimbal", [0.015, 0.0, -0.105],
            connected_to="fc", binding="uart://telem2", mass_g=480.0,
        )
        rev1 = quad_rig(
            revision_num=1,
            extra=[offset_payload],
            control_gains=dict(kp_angle=7.5, kp_rate=0.72, ki_rate=0.15, kd_rate=0.0, actuator_tau_s=0.045),
        )
        rev2 = quad_rig(
            revision_num=2,
            extra=[centered_payload],
            control_gains=dict(kp_angle=5.5, kp_rate=0.15, ki_rate=0.15, kd_rate=0.003, actuator_tau_s=0.035),
        )

        card1 = run_sitl_verification(rev1, duration_s=30.0, physics_mode="rigid_body_6dof")
        card2 = run_sitl_verification(rev2, duration_s=30.0, physics_mode="rigid_body_6dof")

        self.assertEqual(card1["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertFalse(card1["passed"])
        self.assertGreaterEqual(card1["metrics"]["attitude_oscillation_hz"], 2.0)
        self.assertGreater(card1["metrics"]["attitude_rms_deg"], 4.0)
        self.assertGreater(card1["metrics"]["motor_saturation_pct"], 8.0)
        self.assertGreater(card1["event_counts"]["ATTITUDE_OSCILLATION"], 0)

        self.assertTrue(card2["passed"], (card2["metrics"], card2["drc"]))
        self.assertEqual(card2["metrics"]["attitude_oscillation_hz"], 0.0)
        self.assertLess(card2["metrics"]["attitude_rms_deg"], 3.5)
        self.assertLess(card2["metrics"]["motor_saturation_pct"], 2.0)

        cmp_report = compare_sitl_revisions(rev1, rev2, duration_s=30.0)
        self.assertEqual(cmp_report["verdict"], "IMPROVED")
        self.assertEqual(cmp_report["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertGreater(cmp_report["attitude_rms_reduction_pct"], 50.0)
        self.assertGreater(cmp_report["score_delta"], 15.0)

    def test_px4_and_ardupilot_rate_params_auto_engage_6dof_oscillation_loop(self):
        px4_bad = "\n".join([
            "1\t1\tSYS_AUTOSTART\t4001\t6",
            "1\t1\tSENS_BOARD_ROT\t0\t6",
            "1\t1\tGPS_1_CONFIG\t201\t6",
            "1\t1\tEKF2_GPS_POS_X\t-0.04\t9",
            "1\t1\tEKF2_GPS_POS_Y\t0\t9",
            "1\t1\tEKF2_GPS_POS_Z\t-0.12\t9",
            "1\t1\tGF_ACTION\t2\t6",
            "1\t1\tGF_MAX_HOR_DIST\t15\t9",
            "1\t1\tGF_MAX_VER_DIST\t22\t9",
            "1\t1\tMC_ROLL_P\t8.0\t9",
            "1\t1\tMC_ROLLRATE_P\t0.78\t9",
            "1\t1\tMC_ROLLRATE_I\t0.15\t9",
            "1\t1\tMC_ROLLRATE_D\t0.0\t9",
            "1\t1\tMC_PITCHRATE_P\t0.78\t9",
            "1\t1\tMC_YAWRATE_P\t0.20\t9",
        ]) + "\n"
        px4_good = (
            px4_bad
            .replace("MC_ROLL_P\t8.0", "MC_ROLL_P\t5.5")
            .replace("MC_ROLLRATE_P\t0.78", "MC_ROLLRATE_P\t0.15")
            .replace("MC_ROLLRATE_D\t0.0", "MC_ROLLRATE_D\t0.003")
            .replace("MC_PITCHRATE_P\t0.78", "MC_PITCHRATE_P\t0.15")
        )
        gains_px4, src_px4 = extract_rate_control_gains({}, px4_bad)
        self.assertEqual(src_px4, "fc_params")
        self.assertAlmostEqual(gains_px4["kp_rate_roll"], 0.78, places=6)

        px4_cmp = compare_sitl_revisions(px4_bad, px4_good, duration_s=25.0)
        self.assertEqual(px4_cmp["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertFalse(px4_cmp["before"]["passed"])
        self.assertTrue(px4_cmp["after"]["passed"], px4_cmp["after"]["metrics"])
        self.assertEqual(px4_cmp["verdict"], "IMPROVED")

        ap_bad = "\n".join([
            "FRAME_CLASS,1",
            "AHRS_ORIENTATION,0",
            "GPS1_TYPE,1",
            "GPS_POS1_X,-0.04",
            "GPS_POS1_Y,0",
            "GPS_POS1_Z,-0.12",
            "SERIAL3_PROTOCOL,5",
            "FENCE_ENABLE,1",
            "FENCE_RADIUS,15",
            "FENCE_ALT_MAX,22",
            "ATC_ANG_RLL_P,8.0",
            "ATC_RAT_RLL_P,0.78",
            "ATC_RAT_RLL_I,0.135",
            "ATC_RAT_RLL_D,0.0",
            "ATC_RAT_PIT_P,0.78",
        ]) + "\n"
        ap_good = (
            ap_bad
            .replace("ATC_ANG_RLL_P,8.0", "ATC_ANG_RLL_P,4.5")
            .replace("ATC_RAT_RLL_P,0.78", "ATC_RAT_RLL_P,0.135")
            .replace("ATC_RAT_RLL_D,0.0", "ATC_RAT_RLL_D,0.0036")
            .replace("ATC_RAT_PIT_P,0.78", "ATC_RAT_PIT_P,0.135")
        )
        gains_ap, src_ap = extract_rate_control_gains({}, ap_bad)
        self.assertEqual(src_ap, "fc_params")
        self.assertAlmostEqual(gains_ap["kp_rate_roll"], 0.78, places=6)

        ap_cmp = compare_sitl_revisions(ap_bad, ap_good, duration_s=25.0)
        self.assertEqual(ap_cmp["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertFalse(ap_cmp["before"]["passed"])
        self.assertTrue(ap_cmp["after"]["passed"], ap_cmp["after"]["metrics"])
        self.assertEqual(ap_cmp["verdict"], "IMPROVED")

    def test_battery_internal_resistance_drives_dynamic_terminal_voltage_sag(self):
        low_r_rig = quad_rig()
        low_r_rig["parts"][1]["internal_resistance_mohm"] = 14.0
        high_r_rig = quad_rig()
        high_r_rig["parts"][1]["internal_resistance_mohm"] = 240.0

        low_card = run_sitl_verification(low_r_rig, duration_s=25.0, physics_mode="rigid_body_6dof")
        high_card = run_sitl_verification(high_r_rig, duration_s=25.0, physics_mode="rigid_body_6dof")

        self.assertLess(high_card["metrics"]["min_voltage_v"], low_card["metrics"]["min_voltage_v"] - 2.0)
        self.assertGreater(high_card["metrics"]["max_voltage_sag_pct"], low_card["metrics"]["max_voltage_sag_pct"] + 9.0)
        self.assertLessEqual(high_card["metrics"]["min_voltage_v"], min(high_card["telemetry_trace"]["voltage_v"]) + 0.05)


class SpaceCubeSat6DofVerificationTests(unittest.TestCase):
    def test_6u_leo_cubesat_momentum_saturation_and_eclipse_soc_fix_loop(self):
        defs = space_catalog()

        # Rev 1: Undersized 1U solar patch (7 W vs ~20 W load), no magnetorquer, and off-center imager CoG.
        rev1 = dict(
            name="6U LEO CubeSat Rev 1",
            chassis="cubesat_6u",
            revision_num=1,
            initial_soc_pct=68.0,
            parts=[
                part("obc", "adcs_obc", [-0.10, -0.04, 0.025]),
                part("batt", "battery_space_28v", [-0.10, 0.045, -0.02]),
                part("rw", "reaction_wheel_3axis", [-0.01, -0.04, 0.0], connected_to="obc", binding="can://adcs"),
                part("solar", "solar_panel_1u_body", [0.0, 0.0, 0.055]),
                part("imager", "payload_imager", [0.10, 0.052, 0.0], connected_to="obc", binding="uart://payload"),
            ],
        )

        # Rev 2: 6U deployable GaAs solar wing (44 W), 3-axis magnetorquer desaturation, and balanced CoG.
        rev2 = dict(
            name="6U LEO CubeSat Rev 2",
            chassis="cubesat_6u",
            revision_num=2,
            initial_soc_pct=68.0,
            parts=[
                part("obc", "adcs_obc", [-0.095, 0.045, 0.025]),
                part("batt", "battery_space_28v", [-0.095, -0.042, -0.02]),
                part("rw", "reaction_wheel_3axis", [-0.005, 0.042, 0.0], connected_to="obc", binding="can://adcs"),
                part("mtq", "magnetorquer_3axis", [-0.005, -0.045, 0.025], connected_to="obc", binding="i2c://0x20"),
                part("solar", "solar_array_6u_deployable", [-0.01, 0.0, 0.058]),
                part("imager", "payload_imager", [0.085, 0.0, 0.0], connected_to="obc", binding="uart://payload"),
            ],
        )

        card1 = run_sitl_verification(rev1, asset_catalog=defs, duration_s=60.0)
        card2 = run_sitl_verification(rev2, asset_catalog=defs, duration_s=60.0)

        # Auto-selects 6-DoF space regime with full LEO orbital speed (> 7500 m/s, no 60 m/s terrestrial cap).
        self.assertEqual(card1["domain"], "space")
        self.assertEqual(card1["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertEqual(card1["mission"]["name"], MISSIONS["space"])
        self.assertGreater(card1["mission"]["speed_mps"], 7500.0)
        self.assertAlmostEqual(card1["mission"]["orbital_speed_mps"], 7585.17, delta=2.0)

        # Rev 1 saturates reaction wheel momentum and sags battery SOC across eclipse -> fails.
        self.assertFalse(card1["passed"])
        self.assertGreaterEqual(max(card1["telemetry_trace"]["rw_momentum_pct"]), 99.0)
        self.assertLess(min(card1["telemetry_trace"]["soc_pct"]), 25.0)
        self.assertGreater(card1["event_counts"]["MOMENTUM_SATURATION"], 0)
        self.assertGreater(card1["event_counts"]["POWER_BROWNOUT"], 0)

        # Rev 2 keeps RW momentum bounded < 60%, battery SOC healthy across eclipse, and crisp LVLH slew tracking.
        self.assertTrue(card2["passed"], (card2["metrics"], card2["drc"]))
        self.assertLess(max(card2["telemetry_trace"]["rw_momentum_pct"]), 60.0)
        self.assertGreater(min(card2["telemetry_trace"]["soc_pct"]), 50.0)
        self.assertLess(card2["metrics"]["attitude_rms_deg"], 2.0)
        self.assertEqual(card2["event_counts"]["MOMENTUM_SATURATION"], 0)
        self.assertEqual(card2["event_counts"]["POWER_BROWNOUT"], 0)

        report = compare_sitl_revisions(rev1, rev2, asset_catalog=defs, duration_s=60.0)
        self.assertEqual(report["verdict"], "IMPROVED")
        self.assertEqual(report["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
        self.assertGreater(report["score_delta"], 25.0)


class CrossDomain6DofAndHygieneTests(unittest.TestCase):
    def test_all_terrestrial_domains_pass_in_explicit_6dof_mode_and_emit_traces(self):
        trace_keys = {
            "t_s", "roll_deg", "pitch_deg", "yaw_deg",
            "roll_ref_deg", "pitch_ref_deg", "yaw_ref_deg",
            "max_actuator_pct", "voltage_v", "soc_pct", "rw_momentum_pct",
        }
        for domain, rig in (("air", quad_rig()), ("ground", ugv_rig()), ("surface", usv_rig()), ("subsurface", rov_rig())):
            with self.subTest(domain=domain):
                legacy = run_sitl_verification(rig, physics_mode="point_mass_legacy", duration_s=30.0)
                self.assertEqual(legacy["physics_fidelity"], PHYSICS_FIDELITY_LEGACY)
                self.assertEqual(set(legacy["telemetry_trace"]), trace_keys)
                self.assertTrue(legacy["model_assumptions"])

                six_dof = run_sitl_verification(rig, duration_s=30.0, physics_mode="rigid_body_6dof")
                self.assertEqual(six_dof["physics_fidelity"], PHYSICS_FIDELITY_6DOF)
                self.assertTrue(six_dof["passed"], (domain, six_dof["metrics"], six_dof["drc"]))
                self.assertEqual(set(six_dof["telemetry_trace"]), trace_keys)
                n_frames = len(six_dof["run"]["frames"])
                self.assertTrue(all(len(v) == n_frames for v in six_dof["telemetry_trace"].values()))
                self.assertLessEqual({e["kind"] for e in six_dof["diagnosed_events"]}, set(EVENT_KINDS))

    def test_6dof_screening_60s_runtime_budget(self):
        defs = catalog()
        rig = normalize_rig(quad_rig(), asset_catalog=defs)
        from musubi_bench.drc import run_drc
        drc = run_drc(rig, asset_catalog=defs)
        # Warm-up call then timed 60 s screening run.
        simulate_6dof_screening(rig, drc, None, defs, duration_s=5.0, dt_s=0.1, faults=[], seed=42)
        t0 = time.perf_counter()
        sim = simulate_6dof_screening(rig, drc, None, defs, duration_s=60.0, dt_s=0.1, faults=[], seed=42)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(len(sim["frames"]), 601)
        self.assertLess(elapsed_ms, 1500.0, f"6-DoF 60s screening took {elapsed_ms:.1f} ms")

    def test_public_surface_guard_and_stdlib_ast_hygiene(self):
        for rel in TRACK2_FILES:
            text = (ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(file=rel):
                self.assertIsNone(PRIVATE.search(text))
                self.assertIsNone(re.search(r"/(?:Users|home)/[A-Za-z]", text))
                self.assertIsNone(re.search(r"\b(?:EC|UN|CAP|ADR|SFA|DR|WP|AUD2|MUS-UX)-\d", text))
                self.assertIsNone(re.search(r"https?://[^\s\"')]*(?:cdn|unpkg|jsdelivr)", text, re.IGNORECASE))

        stdlib = getattr(sys, "stdlib_module_names", None)
        for rel in TRACK2_MODULES:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        continue
                    names = [(node.module or "").split(".")[0]]
                else:
                    continue
                for name in names:
                    with self.subTest(module=rel, imported=name):
                        self.assertNotIn(name, ("numpy", "scipy", "trimesh", "lxml", "requests", "urllib3"))
                        if stdlib is not None:
                            self.assertIn(name, stdlib | {"__future__"})


if __name__ == "__main__":
    unittest.main()
