"""Phase 13 Track 1: Pluggable DomainRegime SPI, universal 8-axis evaluator, and 6U LEO CubeSat domain."""

from __future__ import annotations

import ast
from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest

from musubi_bench.asset_builder import check_asset
from musubi_bench.catalog_loader import BUILTIN, DOMAINS, DOMAIN_MODEL, PRIVATE, catalog
from musubi_bench.domain_regime import (
    DOMAIN_REGIMES,
    SCHEMA as EIGHT_AXIS_SCHEMA,
    UNIVERSAL_AXES,
    DomainRegime,
    evaluate_8axis_regime,
    get_domain_regime,
    list_domain_regimes,
    register_domain_regime,
)
from musubi_bench.drc import build_human_signoff, run_drc
from musubi_bench.spatial import normalize_rig, part
from musubi_bridges import atlas
from musubi_bridges import binary_bus
from musubi_bridges.sidecar import NAMESPACE_BY_DOMAIN, resolve_namespace
from musubi_bridges.synthesizer import RECORDED_DOMAINS, SYNTH_DOMAINS, synthesize_profile

ROOT = Path(__file__).resolve().parents[2]

TRACK1_FILES = (
    "python/musubi_bench/domain_regime.py",
    "python/musubi_bench/catalog_loader.py",
    "python/musubi_bench/spatial.py",
    "python/musubi_bench/drc.py",
    "python/musubi_bench/urdf_import.py",
    "python/musubi_bench/ui/ui.js",
    "python/musubi_bench/catalog/chassis/cubesat_6u_leo.json",
    "python/musubi_bench/catalog/parts/reaction_wheel_3axis.json",
    "python/musubi_bench/catalog/parts/magnetorquer_3axis.json",
    "python/musubi_bench/catalog/parts/star_tracker_baffled.json",
    "python/musubi_bench/catalog/parts/solar_panel_deployable_6u.json",
    "python/musubi_bench/catalog/parts/sband_patch_transceiver.json",
    "python/musubi_bridges/sidecar.py",
    "python/musubi_bridges/atlas.py",
    "python/musubi_bridges/synthesizer.py",
    "python/musubi_bridges/binary_bus.py",
    "python/musubi_bridges/profile_catalog/space_orbital_systems.json",
    "tests/bench/test_p13_domain_regime_and_space.py",
    "tests/bench/test_four_domain_studio_drc.py",
    "tests/test_phase10_atlas_and_synthesizer.py",
)

SPACE_PARTS = (
    "reaction_wheel_3axis",
    "magnetorquer_3axis",
    "star_tracker_baffled",
    "solar_panel_deployable_6u",
    "sband_patch_transceiver",
)


def nominal_cubesat_rig(**rig_overrides):
    """Balanced 6U LEO CubeSat rig that passes all 6 DRC rules and all 8 universal regime axes."""
    raw = dict(
        rig_id="rig-cubesat-6u",
        name="6U LEO Earth Observation Bus",
        chassis="cubesat_6u_leo",
        updated_at_ms=0,
        failsafe_mode="sun_pointing_safe_hold",
        orbit_altitude_km=550.0,
        eclipse_fraction=0.36,
        telemetry_kbps=64.0,
        pass_duration_min=9.0,
        sun_vector_body_xyz=[0.0, 0.0, 1.0],
        parts=[
            part("pdb", "can_pdb_hub", [0.02, 0.0, -0.045]),
            part("obc", "sensor_hub_stm32_can", [0.02, 0.0, 0.045],
                 connected_to="pdb", binding="can://can0?node=1"),
            part("eps_bat", "battery", [0.02, 0.0, -0.015],
                 connected_to="pdb", binding="power://bus28v"),
            part("wing_port", "solar_panel_deployable_6u", [0.0, 0.23, 0.04]),
            part("wing_stbd", "solar_panel_deployable_6u", [0.0, -0.23, 0.04]),
            part("rw", "reaction_wheel_3axis", [-0.105, 0.0, 0.0],
                 connected_to="pdb", binding="can://can0?node=2"),
            part("mtq", "magnetorquer_3axis", [0.01, 0.075, 0.0],
                 connected_to="obc", binding="i2c://0x32"),
            part("st", "star_tracker_baffled", [0.14, -0.05, 0.02], [0.0, 0.0, 0.0],
                 connected_to="obc", binding="uart://telem1"),
            part("sband", "sband_patch_transceiver", [0.15, 0.05, -0.04], [0.0, -90.0, 0.0],
                 connected_to="obc", binding="uart://telem2"),
        ],
    )
    raw.update(rig_overrides)
    return normalize_rig(raw)


def violation_codes(audit_or_report):
    return {v["code"] for v in audit_or_report["violations"]}


class DomainRegimeRegistryTests(unittest.TestCase):
    def test_five_builtin_regimes_registered_and_complete(self):
        self.assertEqual(DOMAINS, ("air", "ground", "surface", "subsurface", "space"))
        self.assertEqual(DOMAIN_MODEL["space"], "cubesat_6u_leo")
        self.assertEqual(tuple(DOMAIN_REGIMES), ("air", "ground", "surface", "subsurface", "space"))
        listed = list_domain_regimes()
        self.assertEqual([r["badge"] for r in listed], ["UAV", "UGV", "USV", "UUV", "SAT"])
        for dom in DOMAINS:
            regime = get_domain_regime(dom)
            data = regime.to_dict()
            self.assertEqual(tuple(data["universal_axes"]), UNIVERSAL_AXES)
            self.assertTrue(data["explicit_na"])
        space = get_domain_regime("space")
        self.assertEqual(space.environment["gravity_model"], "orbital_microgravity")
        self.assertEqual(space.environment["gravity_mps2"], 0.0)
        self.assertEqual(space.environment["reference_frame"], "lvlh_orbital")
        self.assertEqual(space.power_thermal["generation_mode"], "solar_eclipse_cycle")
        self.assertEqual(space.power_thermal["max_dod_fraction"], 0.35)
        self.assertEqual(space.power_thermal["thermal_limit_w_per_m2"], 280.0)
        self.assertEqual(space.structural_vibration["default_max_launch_grms"], 14.1)
        with self.assertRaises(ValueError):
            get_domain_regime("subterranean_mole")

    def test_sixth_synthetic_domain_plugs_in_without_core_engine_edits(self):
        saved = dict(DOMAIN_REGIMES)

        def restore():
            DOMAIN_REGIMES.clear()
            DOMAIN_REGIMES.update(saved)

        self.addCleanup(restore)

        # Incomplete regime missing explicit_na justification for disabled checks fails closed.
        incomplete = DomainRegime(
            domain="stratospheric_hale",
            badge="HALE",
            label="Stratospheric HALE Pseudo-Satellite",
            environment={
                "gravity_model": "uniform_surface_g",
                "gravity_mps2": 9.74,
                "mu_body_m3_s2": None,
                "nominal_altitude_km": 20.0,
                "medium": "stratospheric_rarefied_air",
                "medium_density_kg_m3": 0.088,
                "reference_frame": "enu_local",
                "max_speed_mps": 45.0,
            },
            power_thermal={
                "generation_mode": "solar_eclipse_cycle",
                "orbit_period_min": 1440.0,
                "default_eclipse_fraction": 0.45,
                "max_dod_fraction": 0.70,
                "max_voltage_sag_pct": 12.0,
                "default_internal_resistance_mohm": 25.0,
                "thermal_mode": "forced_convection",
                "thermal_limit_w_per_m2": 360.0,
            },
            structural_vibration={
                "load_envelope_kind": "high_aspect_aeroelastic_gust",
                "default_max_launch_grms": None,
                "requires_pressure_rating": False,
                "requires_ground_clearance": False,
            },
            observability={
                "primary_position_aids": ("gnss", "rtk"),
                "denied_fallback_aids": ("ins_", "camera_stereo_vio"),
                "attitude_aids": ("flight_controller", "fc_", "imu", "ins_"),
                "submerged_blocks_gnss": False,
                "requires_baffled_optical_attitude": False,
            },
            comms_link={
                "primary_medium": "rf_stratospheric_los",
                "blocked_part_prefixes": (),
                "default_pass_duty_cycle": 1.0,
            },
            failsafe={
                "default_mode": "loiter_glide",
                "allowed_modes": ("loiter_glide", "rtl"),
                "forbidden_modes": ("motor_cut_drop", "land_now"),
            },
            explicit_na={},
        )
        with self.assertRaisesRegex(ValueError, "explicit_na"):
            register_domain_regime(incomplete)

        hale = DomainRegime(
            **{
                **incomplete.__dict__,
                "explicit_na": {
                    "launch_random_vibration_grms": "Hand/winch runway launch has no rocket acoustic vibration stage.",
                    "hydrostatic_pressure_hull_rating": "Stratospheric flight has low ambient pressure, not seawater depth.",
                    "wheel_track_ground_clearance_ssf": "Airborne pseudo-satellite has no wheel rollover track.",
                    "star_tracker_sun_baffle_exclusion": "GNSS/INS attitude suffices without optical star camera.",
                    "reaction_wheel_momentum_desaturation": "Aerodynamic surfaces trim external moments continuously.",
                },
            }
        )
        register_domain_regime(hale)
        self.assertEqual(get_domain_regime("stratospheric_hale").badge, "HALE")

        defs = deepcopy(catalog())
        hale_chassis = deepcopy(defs["chassis_defs"]["fixed_wing"])
        hale_chassis.update(
            slug="hale_glider_20km",
            domain="stratospheric_hale",
            hover_power_w_per_kg=6.0,
            empty_mass_g=3200.0,
        )
        defs["chassis_defs"]["hale_glider_20km"] = hale_chassis
        defs["chassis"].append("hale_glider_20km")

        rig_underpowered = normalize_rig(
            dict(
                name="HALE night deficit",
                chassis="hale_glider_20km",
                failsafe_mode="loiter_glide",
                parts=[
                    part("fc", "flight_controller", [0.0, 0.0, 0.02]),
                    part("bat", "battery", [0.0, 0.0, -0.02], capacity_wh=120.0),
                    part("wing_solar", "solar_panel_deployable_6u", [0.0, 0.0, 0.04], solar_power_w=30.0),
                ],
            ),
            asset_catalog=defs,
        )
        audit = evaluate_8axis_regime(rig_underpowered, defs)
        self.assertEqual(audit["domain"], "stratospheric_hale")
        # Diurnal night cycle (1440 min * 0.45 = 10.8 h night) drains > 70% of a 120 Wh pack!
        self.assertIn("DRC_ECLIPSE_ENERGY_DEFICIT", violation_codes(audit))

        rig_nominal = normalize_rig(
            dict(
                name="HALE balanced",
                chassis="hale_glider_20km",
                failsafe_mode="loiter_glide",
                parts=[
                    part("fc", "flight_controller", [0.0, 0.0, 0.02]),
                    part("gps", "gnss", [-0.18, 0.0, 0.06], connected_to="fc", binding="serial://gps1"),
                    part("bat", "battery", [0.18, 0.0, -0.02], capacity_wh=600.0),
                    part("wing_solar_l", "solar_panel_deployable_6u", [0.0, 0.35, 0.04], solar_power_w=60.0),
                    part("wing_solar_r", "solar_panel_deployable_6u", [0.0, -0.35, 0.04], solar_power_w=60.0),
                ],
            ),
            asset_catalog=defs,
        )
        audit_ok = evaluate_8axis_regime(rig_nominal, defs)
        self.assertTrue(audit_ok["passed"], audit_ok["violations"])


class EightAxisCoupledEvaluationTests(unittest.TestCase):
    def test_nominal_cubesat_passes_6rule_and_8axis_drc(self):
        rig = nominal_cubesat_rig()
        legacy = run_drc(rig)
        self.assertTrue(legacy["passed"], legacy["violations"])
        self.assertNotIn("eight_axis_audit", legacy)
        self.assertEqual(legacy["summary"]["total_rules"], 6)

        full = run_drc(rig, include_8axis=True)
        self.assertTrue(full["passed"], full["violations"])
        self.assertEqual(full["summary"]["error_count"], 0)
        audit = full["eight_axis_audit"]
        self.assertEqual(audit["schema"], EIGHT_AXIS_SCHEMA)
        self.assertEqual([a["axis_id"] for a in audit["axes"]], list(UNIVERSAL_AXES))
        statuses = {a["axis_id"]: a["status"] for a in audit["axes"]}
        for ax in UNIVERSAL_AXES[:-1]:
            self.assertEqual(statuses[ax], "pass", ax)
        self.assertEqual(statuses["visual_closed_loop_evidence"], "pending_evidence")

    def test_axis1_rw_momentum_unmanaged_and_sitl_saturation(self):
        rig = nominal_cubesat_rig()
        rig["parts"] = [p for p in rig["parts"] if p["part_id"] != "mtq"]
        report = run_drc(rig, include_8axis=True)
        self.assertFalse(report["passed"])
        self.assertIn("DRC_RW_MOMENTUM_UNMANAGED", violation_codes(report))

        # Even with magnetorquer present, closed-loop SITL saturation triggers DRC_RW_MOMENTUM_UNMANAGED.
        clean = nominal_cubesat_rig()
        sat_audit = evaluate_8axis_regime(clean, sitl_card={"metrics": {"rw_momentum_pct": 98.5}})
        self.assertFalse(sat_audit["passed"])
        self.assertIn("DRC_RW_MOMENTUM_UNMANAGED", violation_codes(sat_audit))

    def test_axis2_voltage_sag_brownout_across_terrestrial_and_space(self):
        quad = normalize_rig(dict(
            name="High-IR Quad",
            chassis="quadrotor",
            internal_resistance_mohm=180.0,
            parts=[
                part("fc", "flight_controller", [0.0, 0.0, 0.02], voltage_range_v=[13.8, 26.0]),
                part("bat", "battery_4s_5000mah", [0.0, 0.0, -0.03], connected_to="fc", binding="power://14v8"),
                part("gps", "gnss", [-0.04, 0.0, 0.12], connected_to="fc", binding="serial://gps1"),
            ],
        ))
        audit = evaluate_8axis_regime(quad)
        self.assertIn("DRC_VOLTAGE_SAG_BROWNOUT", violation_codes(audit))

    def test_axis2_eclipse_energy_deficit_and_thermal_dissipation_exceeded(self):
        # Single 36 W solar wing + small 30 Wh battery violates both orbit-average generation and 35% LEO DoD.
        deficit = nominal_cubesat_rig()
        deficit["parts"] = [p for p in deficit["parts"] if p["part_id"] != "wing_stbd"]
        next(p for p in deficit["parts"] if p["part_id"] == "eps_bat")["capacity_wh"] = 30.0
        audit = evaluate_8axis_regime(deficit)
        self.assertIn("DRC_ECLIPSE_ENERGY_DEFICIT", violation_codes(audit))

        # Vacuum CubeSat with high-wattage AI compute and tiny radiator area exceeds 280 W/m^2 Stefan-Boltzmann limit.
        hot_sat = nominal_cubesat_rig(radiator_area_m2=0.10)
        hot_sat["parts"].append(part("gpu", "compute_box", [-0.04, 0.05, 0.0], power_w=95.0))
        self.assertIn("DRC_THERMAL_DISSIPATION_EXCEEDED", violation_codes(evaluate_8axis_regime(hot_sat)))

        # Sealed UUV hull with high-wattage compute exceeds 450 W/m^2 sealed-hull conduction limit.
        hot_uuv = normalize_rig(dict(
            name="Hot Sealed ROV",
            chassis="rov",
            radiator_area_m2=0.25,
            parts=[
                part("nav", "rov_navigator_controller", [0.0, 0.0, 0.0]),
                part("bat", "battery_subsea_4s_tube", [0.0, 0.0, -0.09]),
                part("dvl", "dvl_compact_rov", [0.12, 0.0, -0.10], connected_to="nav", binding="eth://10.0.0.2"),
                part("tether", "tether_interface_rov", [-0.12, 0.0, 0.08], connected_to="nav", binding="eth://10.0.0.3"),
                part("ai", "compute_subsea_bottle", [0.0, 0.08, -0.02], power_w=180.0),
            ],
        ))
        self.assertIn("DRC_THERMAL_DISSIPATION_EXCEEDED", violation_codes(evaluate_8axis_regime(hot_uuv)))

    def test_axis3_launch_grms_exceeded_and_resonance_coupled(self):
        # Heavy Falcon/rideshare random vibration environment (17.0 Grms) exceeds star tracker (15.0) & solar (14.5).
        heavy_launch = nominal_cubesat_rig(launch_grms_env=17.0)
        audit = evaluate_8axis_regime(heavy_launch)
        self.assertIn("DRC_LAUNCH_LOAD_EXCEEDED", violation_codes(audit))

        # Unisolated star tracker mounted right next to reaction wheel (< 30 mm gap) couples micro-vibration jitter.
        coupled = nominal_cubesat_rig()
        for p in coupled["parts"]:
            if p["part_id"] == "rw":
                p["mount_xyz_m"] = [0.04, -0.05, 0.02]
            elif p["part_id"] == "st":
                p["mount_xyz_m"] = [0.14, -0.05, 0.02]
        audit_vib = evaluate_8axis_regime(coupled)
        self.assertIn("DRC_RESONANCE_COUPLED", violation_codes(audit_vib))

        # Heavy cantilevered tip mass out on a deployable boom (> 0.75 * span and >= 12% of total mass)
        boom_sat = nominal_cubesat_rig()
        boom_sat["parts"].append(part("boom_mag_pod", "compute_box", [0.30, 0.0, 0.0], mass_g=1400.0, power_w=1.0))
        self.assertIn("DRC_RESONANCE_COUPLED", violation_codes(evaluate_8axis_regime(boom_sat)))

    def test_axis4_navigation_observability_and_star_tracker_baffle_blinding(self):
        # 1. Subsurface UUV with only GNSS (blocked underwater) and no DVL/USBL/sonar -> DRC_UNOBSERVABLE_AXIS.
        blind_uuv = normalize_rig(dict(
            name="GNSS-only ROV",
            chassis="rov",
            parts=[
                part("nav", "rov_navigator_controller", [0.0, 0.0, 0.0]),
                part("bat", "battery_subsea_4s_tube", [0.0, 0.0, -0.09]),
                part("gps", "gnss", [0.0, 0.0, 0.12], connected_to="nav", binding="serial://gps1"),
                part("tether", "tether_interface_rov", [-0.1, 0.0, 0.08], connected_to="nav", binding="eth://10.0.0.2"),
            ],
        ))
        self.assertIn("DRC_UNOBSERVABLE_AXIS", violation_codes(evaluate_8axis_regime(blind_uuv)))

        # 2. Space CubeSat without star_tracker* or imu* -> DRC_UNOBSERVABLE_AXIS.
        blind_sat = nominal_cubesat_rig()
        blind_sat["parts"] = [p for p in blind_sat["parts"] if p["part_id"] != "st"]
        self.assertIn("DRC_UNOBSERVABLE_AXIS", violation_codes(evaluate_8axis_regime(blind_sat)))

        # 3. Air UAV with gnss_denied=True and no optical_flow/lidar/VIO -> DRC_UNOBSERVABLE_AXIS.
        denied_uav = normalize_rig(dict(
            name="Denied Quad",
            chassis="quadrotor",
            gnss_denied=True,
            parts=[
                part("fc", "flight_controller", [0.0, 0.0, 0.02]),
                part("bat", "battery", [0.0, 0.0, -0.03]),
                part("gps", "gnss", [-0.04, 0.0, 0.12], connected_to="fc", binding="serial://gps1"),
            ],
        ))
        self.assertIn("DRC_UNOBSERVABLE_AXIS", violation_codes(evaluate_8axis_regime(denied_uav)))

        # 4. Star tracker pointed within 35 deg of sun_vector_body_xyz -> DRC_STAR_TRACKER_BAFFLE_BLINDED.
        sun_blinded = nominal_cubesat_rig(sun_vector_body_xyz=[1.0, 0.2, 0.0])
        self.assertIn("DRC_STAR_TRACKER_BAFFLE_BLINDED", violation_codes(evaluate_8axis_regime(sun_blinded)))

        # 5. Star tracker FOV cone physically blocked by a forward payload box -> DRC_STAR_TRACKER_BAFFLE_BLINDED.
        fov_blocked = nominal_cubesat_rig()
        fov_blocked["parts"].append(part("blocker", "mcu_node", [0.24, -0.05, 0.02]))
        self.assertIn("DRC_STAR_TRACKER_BAFFLE_BLINDED", violation_codes(evaluate_8axis_regime(fov_blocked)))

    def test_axis5_submerged_rf_antenna_masking_and_downlink_budget(self):
        # 1. Subsurface UUV relying solely on 900 MHz RF radio without acoustic/USBL/tether -> DRC_RF_SUBMERGED_INVALID.
        rf_uuv = normalize_rig(dict(
            name="RF-only ROV",
            chassis="rov",
            parts=[
                part("nav", "rov_navigator_controller", [0.0, 0.0, 0.0]),
                part("bat", "battery_subsea_4s_tube", [0.0, 0.0, -0.09]),
                part("dvl", "dvl_compact_rov", [0.12, 0.0, -0.10], connected_to="nav", binding="eth://10.0.0.2"),
                part("rf", "radio_900mhz_longrange", [-0.10, 0.0, 0.10], connected_to="nav", binding="serial://telem1"),
            ],
        ))
        self.assertIn("DRC_RF_SUBMERGED_INVALID", violation_codes(evaluate_8axis_regime(rf_uuv)))

        # 2. S-band patch transceiver mounted facing into a deployable solar panel -> DRC_ANTENNA_BODY_MASKED.
        masked_sat = nominal_cubesat_rig()
        for p in masked_sat["parts"]:
            if p["part_id"] == "sband":
                p["mount_xyz_m"] = [0.0, 0.12, 0.04]
                p["mount_rpy_deg"] = [0.0, 0.0, 90.0]  # +X rotated +90 yaw points +Y directly into wing_port at Y=0.22
        self.assertIn("DRC_ANTENNA_BODY_MASKED", violation_codes(evaluate_8axis_regime(masked_sat)))

        # 3. Continuous high-rate payload telemetry exceeds LEO pass downlink budget -> DRC_DOWNLINK_BUDGET_DEFICIT.
        over_budget = nominal_cubesat_rig(telemetry_kbps=512.0, pass_duration_min=6.0)
        self.assertIn("DRC_DOWNLINK_BUDGET_DEFICIT", violation_codes(evaluate_8axis_regime(over_budget)))

    def test_axis7_failsafe_domain_and_chassis_mismatches(self):
        # Fixed-wing forbidding land_now / motor_cut_drop
        fw = normalize_rig(dict(
            name="Fixed-wing bad failsafe",
            chassis="fixed_wing",
            failsafe_mode="land_now",
            parts=[
                part("fc", "fc_wing_fixed", [0.0, 0.0, 0.02]),
                part("bat", "battery", [0.0, 0.0, -0.02]),
                part("gps", "gnss", [-0.05, 0.0, 0.06], connected_to="fc", binding="serial://gps1"),
            ],
        ))
        self.assertIn("DRC_FAILSAFE_DOMAIN_MISMATCH", violation_codes(evaluate_8axis_regime(fw)))

        # Subsurface with motor_cut_drop & negative buoyancy
        sub_drop = normalize_rig(dict(
            name="Sinking ROV failsafe",
            chassis="rov",
            net_buoyancy_n=-15.0,
            failsafe_mode="motor_cut_drop",
            parts=[
                part("nav", "rov_navigator_controller", [0.0, 0.0, 0.0]),
                part("bat", "battery_subsea_4s_tube", [0.0, 0.0, -0.09]),
                part("dvl", "dvl_compact_rov", [0.12, 0.0, -0.10], connected_to="nav", binding="eth://10.0.0.2"),
                part("tether", "tether_interface_rov", [-0.1, 0.0, 0.08], connected_to="nav", binding="eth://10.0.0.3"),
            ],
        ))
        self.assertIn("DRC_FAILSAFE_DOMAIN_MISMATCH", violation_codes(evaluate_8axis_regime(sub_drop)))

        # Space CubeSat setting atmospheric "rtl" or "land"
        for bad_mode in ("rtl", "land"):
            sat = nominal_cubesat_rig(failsafe_mode=bad_mode)
            self.assertIn("DRC_FAILSAFE_DOMAIN_MISMATCH", violation_codes(evaluate_8axis_regime(sat)), bad_mode)

    def test_axis8_visual_evidence_human_signoff_gate(self):
        rig = nominal_cubesat_rig()
        signoff = build_human_signoff(rig, None, None)
        with_snap = evaluate_8axis_regime(rig, visual_evidence={"snapshot_sha256": "a" * 64, "human_signoff": signoff})
        ax8 = next(a for a in with_snap["axes"] if a["axis_id"] == "visual_closed_loop_evidence")
        self.assertEqual(ax8["status"], "pass")

        forged = deepcopy(signoff)
        forged["agent_auto_pass_allowed"] = True
        bad = evaluate_8axis_regime(rig, visual_evidence={"snapshot_sha256": "a" * 64, "human_signoff": forged})
        self.assertFalse(bad["passed"])
        self.assertIn("DRC_VISUAL_EVIDENCE_AUTO_PASS_FORBIDDEN", violation_codes(bad))

    def test_normalize_rig_keeps_legacy_dict_shape_when_optional_keys_omitted(self):
        plain = normalize_rig(dict(
            rig_id="rig-legacy",
            name="Legacy Quad",
            chassis="quadrotor",
            updated_at_ms=0,
            parts=[part("fc", "flight_controller", [0.0, 0.0, 0.02])],
        ))
        for opt in ("failsafe_mode", "gnss_denied", "orbit_altitude_km", "eclipse_fraction", "telemetry_kbps",
                    "pass_duration_min", "internal_resistance_mohm", "radiator_area_m2", "launch_grms_env",
                    "sun_vector_body_xyz", "control_gains"):
            self.assertNotIn(opt, plain)

        for bad_kwargs in (
            dict(gnss_denied="yes"),
            dict(eclipse_fraction=1.5),
            dict(sun_vector_body_xyz=[0.0, 0.0, 0.0]),
            dict(radiator_area_m2=-0.1),
            dict(control_gains={"bad-key!": 1.0}),
        ):
            with self.subTest(bad=bad_kwargs), self.assertRaises(ValueError):
                normalize_rig(dict(
                    name="Bad",
                    chassis="cubesat_6u_leo",
                    parts=[part("obc", "mcu_node", [0.0, 0.0, 0.0])],
                    **bad_kwargs,
                ))

    def test_axis6_envelope_and_all_five_domains_nominal_rigs_pass(self):
        # Safety cage exceeding orbital regime speed envelope triggers DRC_REGIME_ENVELOPE_EXCEEDED
        hyper = nominal_cubesat_rig(safety_cage={
            "bounds_m": {"x": [-500.0, 500.0], "y": [-500.0, 500.0], "z": [-500.0, 500.0]},
            "enabled": True,
            "max_speed_mps": 12000.0,
            "max_tilt_deg": 180.0,
            "max_divergence_m": 50.0,
        })
        audit_hyper = evaluate_8axis_regime(hyper)
        self.assertIn("DRC_REGIME_ENVELOPE_EXCEEDED", violation_codes(audit_hyper))
        ax6 = next(a for a in audit_hyper["axes"] if a["axis_id"] == "environmental_regime_envelope")
        self.assertEqual(ax6["metrics"]["gravity_model"], "orbital_microgravity")
        self.assertEqual(ax6["metrics"]["reference_frame"], "lvlh_orbital")

        # Representative clean rigs across air, ground, surface, subsurface, and space all pass 8-axis audit
        terrestrial_rigs = [
            normalize_rig(dict(name="Clean UAV", chassis="quadrotor", failsafe_mode="rtl", parts=[
                part("fc", "flight_controller", [0.0, 0.0, 0.02]),
                part("bat", "battery", [0.0, 0.0, -0.03]),
                part("gps", "gnss", [-0.04, 0.0, 0.14], connected_to="fc", binding="serial://gps1"),
            ])),
            normalize_rig(dict(name="Clean UGV", chassis="ugv", failsafe_mode="brake_hold", parts=[
                part("fc", "flight_controller", [0.0, 0.0, 0.20]),
                part("bat", "battery", [-0.08, 0.0, 0.12]),
                part("gps", "gnss", [-0.18, 0.0, 0.38], connected_to="fc", binding="serial://gps1"),
                part("odo", "ugv_wheel_encoder_pair", [0.10, 0.0, 0.12], connected_to="fc", binding="serial://telem1"),
            ])),
            normalize_rig(dict(name="Clean USV", chassis="usv", failsafe_mode="station_keep", parts=[
                part("fc", "flight_controller", [0.0, 0.0, 0.30]),
                part("bat", "battery", [0.0, 0.0, 0.18]),
                part("gps", "gnss", [-0.20, 0.0, 0.58], connected_to="fc", binding="serial://gps1"),
            ])),
            normalize_rig(dict(name="Clean UUV", chassis="auv_torpedo", failsafe_mode="positive_buoyancy_ascent", parts=[
                part("bottle", "compute_subsea_bottle", [0.05, 0.0, -0.02]),
                part("pack", "battery_12s_solidstate", [-0.30, 0.0, -0.04]),
                part("ins", "ins_fog_grade", [0.42, 0.0, 0.0], connected_to="bottle", binding="eth://10.1.0.10"),
                part("dvl", "dvl_janus_4beam", [0.65, 0.0, -0.04], connected_to="bottle", binding="eth://10.1.0.11"),
                part("modem", "acoustic_modem_subsea", [-0.60, 0.0, 0.2065], connected_to="bottle", binding="serial://ttyS1?baud=9600"),
                part("depth", "depth_pressure_100bar", [-0.55, 0.0, -0.1125], connected_to="bottle", binding="serial://ttyS4?baud=9600"),
            ])),
            nominal_cubesat_rig(),
        ]
        seen_domains = set()
        for rig in terrestrial_rigs:
            audit = evaluate_8axis_regime(rig)
            self.assertTrue(audit["passed"], (audit["domain"], audit["violations"]))
            self.assertEqual(audit["error_count"], 0)
            seen_domains.add(audit["domain"])
        self.assertEqual(seen_domains, set(DOMAINS))


class SpaceCatalogAndBridgesTests(unittest.TestCase):
    def test_builtin_space_chassis_and_five_parts_validate(self):
        defs = catalog()
        self.assertIn("cubesat_6u_leo", defs["chassis_defs"])
        self.assertEqual(defs["chassis_defs"]["cubesat_6u_leo"]["domain"], "space")
        c_path = BUILTIN / "chassis" / "cubesat_6u_leo.json"
        self.assertEqual(check_asset(c_path.read_text(encoding="utf-8"), c_path), {"passed": True, "findings": []})

        for slug in SPACE_PARTS:
            self.assertIn(slug, defs["part_defs"])
            p_path = BUILTIN / "parts" / f"{slug}.json"
            self.assertEqual(check_asset(p_path.read_text(encoding="utf-8"), p_path), {"passed": True, "findings": []})

    def test_bridges_sidecar_atlas_and_synthesizer_support_space(self):
        self.assertEqual(NAMESPACE_BY_DOMAIN["space"], "space.sat")
        self.assertEqual(resolve_namespace("space"), "space.sat")
        self.assertIn("space", atlas.DOMAINS)
        self.assertIn("space", SYNTH_DOMAINS)
        self.assertIn("space", RECORDED_DOMAINS)
        self.assertIn("space", binary_bus.DOMAINS)

        res = atlas.query_atlas(domain="space")
        self.assertGreaterEqual(res["matched_count"], 2)
        ids = {e["id"] for e in res["entries"]}
        self.assertLessEqual({"space.ccsds.cubesat_adcs_eps", "space.omm.leo_ephemeris_state"}, ids)

        for pid in ("space.ccsds.cubesat_adcs_eps", "space.omm.leo_ephemeris_state"):
            prof = atlas.get_profile(pid)
            decoded = atlas.decode_with_profile(pid, prof["golden_sample"])
            self.assertEqual(decoded["mark_status"], "OK")
            self.assertEqual(decoded["domain"], "space")
            self.assertEqual(decoded["egress"], 0)

        jsonl_hk = json.dumps(atlas.get_profile("space.ccsds.cubesat_adcs_eps")["golden_sample"]) + "\n"
        ident_hk = atlas.identify_and_decode(jsonl_hk)
        self.assertEqual(ident_hk["candidates"][0]["profile_id"], "space.ccsds.cubesat_adcs_eps")
        self.assertEqual(ident_hk["decoded"]["mark_status"], "OK")

        omm_sample = atlas.get_profile("space.omm.leo_ephemeris_state")["golden_sample"]
        omm_csv = ",".join(omm_sample.keys()) + "\n" + ",".join(str(v) for v in omm_sample.values()) + "\n"
        ident_omm = atlas.identify_and_decode(omm_csv)
        self.assertEqual(ident_omm["candidates"][0]["profile_id"], "space.omm.leo_ephemeris_state")
        self.assertEqual(ident_omm["decoded"]["mark_status"], "OK")

        sample_csv = "epoch_s,bus_voltage_v,rw_speed_rpm,solar_power_w\n100,28.2,3400,42.5\n101,28.1,3410,42.0\n"
        synth = synthesize_profile(sample_csv, name="leo_bus_hk", domain="space")
        self.assertEqual(synth["declarative_profile"]["domain"], "space")
        self.assertTrue(synth["conformance_self_test"]["passed"])
        self.assertEqual(json.loads(synth["recorded_profile_json"])["platform_domain"], "space")

    def test_public_surface_and_ast_import_hygiene(self):
        for rel in TRACK1_FILES:
            text = (ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(path=rel):
                self.assertIsNone(PRIVATE.search(text), rel)

        stdlib = getattr(sys, "stdlib_module_names", None)
        tree = ast.parse((ROOT / "python/musubi_bench/domain_regime.py").read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    continue
                names = [node.module.split(".")[0]]
            else:
                continue
            for name in names:
                self.assertNotIn(name, ("socket", "urllib", "http", "subprocess", "numpy", "scipy"))
                if stdlib is not None:
                    self.assertIn(name, stdlib | {"__future__"})


if __name__ == "__main__":
    unittest.main()
