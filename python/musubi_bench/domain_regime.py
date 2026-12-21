"""Pluggable DomainRegime SPI and universal 8-axis coupled screening engine.

Implements domain-independent universal physical axes mapped through declarative
DomainRegime descriptors across atmospheric, ground, maritime surface, subsea,
orbital space, and caller-registered regimes without hardcoded domain branches.
Pure Python 3.10+ stdlib only, strictly read-only (egress=0).
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import math
import re

from .catalog_loader import SLUG, catalog, rotation_rows
from .physics_budget import compute_budget

SCHEMA = "musubi.uxv.eight-axis-audit/1"

UNIVERSAL_AXES = (
    "rigid_body_control_allocation",
    "energy_power_thermal",
    "structural_mechanical_vibration",
    "navigation_observability",
    "comms_link_occlusion",
    "environmental_regime_envelope",
    "safe_degradation_failsafe",
    "visual_closed_loop_evidence",
)

AXIS_LABELS = {
    "rigid_body_control_allocation": "Rigid-body & control allocation",
    "energy_power_thermal": "Energy, power sag & thermal balance",
    "structural_mechanical_vibration": "Structural, clearance & vibration loads",
    "navigation_observability": "Navigation & state observability",
    "comms_link_occlusion": "Comms medium, antenna FOV & pass budget",
    "environmental_regime_envelope": "Environmental regime & cage envelope",
    "safe_degradation_failsafe": "Safe degradation & failsafe compatibility",
    "visual_closed_loop_evidence": "Visual closed-loop & human sign-off evidence",
}

SOLAR_COSINE_MPPT_FACTOR = 0.88
EARTH_EQUATORIAL_RADIUS_KM = 6378.137
ANTENNA_MASK_LIMIT_PCT = 20.0
STAR_TRACKER_OCCLUSION_ERROR_PCT = 5.0
DEFAULT_SUN_EXCLUSION_DEG = 35.0
VIBRATION_COUPLING_GAP_M = 0.030
CANTILEVER_SPAN_RATIO = 0.75
CANTILEVER_MASS_FRACTION = 0.12
RAYS = 256
PACK_VOLTS_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?) V\b")

_ENV_REQUIRED = (
    "gravity_model",
    "gravity_mps2",
    "mu_body_m3_s2",
    "nominal_altitude_km",
    "medium",
    "medium_density_kg_m3",
    "reference_frame",
    "max_speed_mps",
)
_POWER_REQUIRED = (
    "generation_mode",
    "orbit_period_min",
    "default_eclipse_fraction",
    "max_dod_fraction",
    "max_voltage_sag_pct",
    "default_internal_resistance_mohm",
    "thermal_mode",
    "thermal_limit_w_per_m2",
)
_STRUCT_REQUIRED = (
    "load_envelope_kind",
    "default_max_launch_grms",
    "requires_pressure_rating",
    "requires_ground_clearance",
)
_OBS_REQUIRED = (
    "primary_position_aids",
    "denied_fallback_aids",
    "attitude_aids",
    "submerged_blocks_gnss",
    "requires_baffled_optical_attitude",
)
_COMMS_REQUIRED = (
    "primary_medium",
    "blocked_part_prefixes",
    "default_pass_duty_cycle",
)
_FAILSAFE_REQUIRED = (
    "default_mode",
    "allowed_modes",
    "forbidden_modes",
)

# Conditional physical subchecks: if inactive in a DomainRegime, explicit_na must justify why.
REGIME_CONDITIONAL_CHECKS = (
    (
        "orbital_eclipse_energy_balance",
        "energy_power_thermal",
        lambda r: r.power_thermal.get("generation_mode") == "solar_eclipse_cycle",
    ),
    (
        "launch_random_vibration_grms",
        "structural_mechanical_vibration",
        lambda r: r.structural_vibration.get("default_max_launch_grms") is not None,
    ),
    (
        "hydrostatic_pressure_hull_rating",
        "structural_mechanical_vibration",
        lambda r: bool(r.structural_vibration.get("requires_pressure_rating")),
    ),
    (
        "wheel_track_ground_clearance_ssf",
        "structural_mechanical_vibration",
        lambda r: bool(r.structural_vibration.get("requires_ground_clearance")),
    ),
    (
        "star_tracker_sun_baffle_exclusion",
        "navigation_observability",
        lambda r: bool(r.observability.get("requires_baffled_optical_attitude")),
    ),
    (
        "reaction_wheel_momentum_desaturation",
        "rigid_body_control_allocation",
        lambda r: r.environment.get("gravity_model") == "orbital_microgravity",
    ),
    (
        "aerodynamic_or_hydrostatic_lift_trim",
        "rigid_body_control_allocation",
        lambda r: r.environment.get("gravity_model") != "orbital_microgravity",
    ),
)

_SUBCHECK_AXIS = {sub_id: axis_id for sub_id, axis_id, _ in REGIME_CONDITIONAL_CHECKS}


def _r4(value: float) -> float:
    return round(float(value), 4) + 0.0


def _r2(value: float) -> float:
    return round(float(value), 2) + 0.0


def _r1(value: float) -> float:
    return round(float(value), 1) + 0.0


def _is_num(value: object) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _require(cond: bool, msg: str) -> None:
    if not cond:
        raise ValueError(msg)


def _json_clean(value: object) -> object:
    if isinstance(value, tuple):
        return [_json_clean(v) for v in value]
    if isinstance(value, list):
        return [_json_clean(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _json_clean(v) for k, v in value.items()}
    return value


@dataclass(frozen=True)
class DomainRegime:
    """Declarative physical regime specification spanning all 8 universal screening axes."""

    domain: str
    badge: str
    label: str
    environment: dict[str, object]
    power_thermal: dict[str, object]
    structural_vibration: dict[str, object]
    observability: dict[str, object]
    comms_link: dict[str, object]
    failsafe: dict[str, object]
    explicit_na: dict[str, str]

    def to_dict(self) -> dict[str, object]:
        return {
            "domain": self.domain,
            "badge": self.badge,
            "label": self.label,
            "universal_axes": list(UNIVERSAL_AXES),
            "environment": _json_clean(self.environment),
            "power_thermal": _json_clean(self.power_thermal),
            "structural_vibration": _json_clean(self.structural_vibration),
            "observability": _json_clean(self.observability),
            "comms_link": _json_clean(self.comms_link),
            "failsafe": _json_clean(self.failsafe),
            "explicit_na": dict(self.explicit_na),
        }


DOMAIN_REGIMES: dict[str, DomainRegime] = {}


def _validate_regime(regime: DomainRegime) -> None:
    _require(isinstance(regime, DomainRegime), "expected a DomainRegime instance")
    _require(isinstance(regime.domain, str) and bool(re.fullmatch(SLUG, regime.domain)),
             f"invalid domain slug {regime.domain!r}")
    _require(isinstance(regime.badge, str) and 1 <= len(regime.badge.strip()) <= 16, "invalid regime badge")
    _require(isinstance(regime.label, str) and 1 <= len(regime.label.strip()) <= 128, "invalid regime label")

    for section_name, required_keys in (
        ("environment", _ENV_REQUIRED),
        ("power_thermal", _POWER_REQUIRED),
        ("structural_vibration", _STRUCT_REQUIRED),
        ("observability", _OBS_REQUIRED),
        ("comms_link", _COMMS_REQUIRED),
        ("failsafe", _FAILSAFE_REQUIRED),
    ):
        section = getattr(regime, section_name)
        _require(isinstance(section, dict), f"{section_name} must be a dict")
        missing = sorted(set(required_keys) - section.keys())
        _require(not missing, f"{section_name} missing required keys: {', '.join(missing)}")

    env = regime.environment
    _require(env["gravity_model"] in ("uniform_surface_g", "orbital_microgravity"),
             f"unsupported gravity_model {env['gravity_model']!r}")
    _require(_is_num(env["gravity_mps2"]) and float(env["gravity_mps2"]) >= 0.0, "invalid gravity_mps2")
    _require(env["mu_body_m3_s2"] is None or (_is_num(env["mu_body_m3_s2"]) and float(env["mu_body_m3_s2"]) > 0.0),
             "invalid mu_body_m3_s2")
    _require(env["nominal_altitude_km"] is None
             or (_is_num(env["nominal_altitude_km"]) and float(env["nominal_altitude_km"]) >= 0.0),
             "invalid nominal_altitude_km")
    _require(isinstance(env["medium"], str) and bool(env["medium"].strip()), "invalid environment.medium")
    _require(_is_num(env["medium_density_kg_m3"]) and float(env["medium_density_kg_m3"]) >= 0.0,
             "invalid medium_density_kg_m3")
    _require(env["reference_frame"] in ("enu_local", "lvlh_orbital"),
             f"unsupported reference_frame {env['reference_frame']!r}")
    _require(_is_num(env["max_speed_mps"]) and float(env["max_speed_mps"]) > 0.0, "invalid max_speed_mps")

    pt = regime.power_thermal
    _require(pt["generation_mode"] in ("stored_battery", "solar_eclipse_cycle"),
             f"unsupported generation_mode {pt['generation_mode']!r}")
    _require(pt["orbit_period_min"] is None
             or (_is_num(pt["orbit_period_min"]) and float(pt["orbit_period_min"]) > 0.0),
             "invalid orbit_period_min")
    _require(_is_num(pt["default_eclipse_fraction"]) and 0.0 <= float(pt["default_eclipse_fraction"]) <= 1.0,
             "default_eclipse_fraction must be in [0, 1]")
    _require(_is_num(pt["max_dod_fraction"]) and 0.0 < float(pt["max_dod_fraction"]) <= 1.0,
             "max_dod_fraction must be in (0, 1]")
    _require(_is_num(pt["max_voltage_sag_pct"]) and 0.0 < float(pt["max_voltage_sag_pct"]) < 100.0,
             "max_voltage_sag_pct must be in (0, 100)")
    _require(_is_num(pt["default_internal_resistance_mohm"])
             and float(pt["default_internal_resistance_mohm"]) >= 0.0,
             "invalid default_internal_resistance_mohm")
    _require(pt["thermal_mode"] in (
        "forced_convection",
        "natural_convection",
        "marine_convection",
        "sealed_hull_conduction",
        "vacuum_stefan_boltzmann_radiation",
    ), f"unsupported thermal_mode {pt['thermal_mode']!r}")
    _require(_is_num(pt["thermal_limit_w_per_m2"]) and float(pt["thermal_limit_w_per_m2"]) > 0.0,
             "invalid thermal_limit_w_per_m2")

    sv = regime.structural_vibration
    _require(isinstance(sv["load_envelope_kind"], str) and bool(sv["load_envelope_kind"].strip()),
             "invalid load_envelope_kind")
    _require(sv["default_max_launch_grms"] is None
             or (_is_num(sv["default_max_launch_grms"]) and float(sv["default_max_launch_grms"]) > 0.0),
             "invalid default_max_launch_grms")
    _require(type(sv["requires_pressure_rating"]) is bool, "requires_pressure_rating must be bool")
    _require(type(sv["requires_ground_clearance"]) is bool, "requires_ground_clearance must be bool")

    obs = regime.observability
    for key in ("primary_position_aids", "denied_fallback_aids", "attitude_aids"):
        _require(isinstance(obs[key], (tuple, list)) and len(obs[key]) >= 1
                 and all(isinstance(s, str) and s.strip() for s in obs[key]),
                 f"observability.{key} must be a non-empty list/tuple of strings")
    _require(type(obs["submerged_blocks_gnss"]) is bool, "submerged_blocks_gnss must be bool")
    _require(type(obs["requires_baffled_optical_attitude"]) is bool,
             "requires_baffled_optical_attitude must be bool")

    cl = regime.comms_link
    _require(isinstance(cl["primary_medium"], str) and bool(cl["primary_medium"].strip()),
             "invalid comms_link.primary_medium")
    _require(isinstance(cl["blocked_part_prefixes"], (tuple, list))
             and all(isinstance(s, str) and s.strip() for s in cl["blocked_part_prefixes"]),
             "invalid blocked_part_prefixes")
    _require(_is_num(cl["default_pass_duty_cycle"]) and 0.0 < float(cl["default_pass_duty_cycle"]) <= 1.0,
             "default_pass_duty_cycle must be in (0, 1]")

    fs = regime.failsafe
    _require(isinstance(fs["default_mode"], str) and bool(fs["default_mode"].strip()), "invalid failsafe.default_mode")
    _require(isinstance(fs["allowed_modes"], (tuple, list)) and len(fs["allowed_modes"]) >= 1
             and all(isinstance(s, str) and s.strip() for s in fs["allowed_modes"]),
             "failsafe.allowed_modes must be non-empty")
    _require(fs["default_mode"] in fs["allowed_modes"], "failsafe.default_mode must be in allowed_modes")
    _require(isinstance(fs["forbidden_modes"], (tuple, list))
             and all(isinstance(s, str) and s.strip() for s in fs["forbidden_modes"]),
             "invalid failsafe.forbidden_modes")
    _require(not (set(fs["allowed_modes"]) & set(fs["forbidden_modes"])),
             "failsafe allowed_modes and forbidden_modes must be disjoint")

    _require(isinstance(regime.explicit_na, dict), "explicit_na must be a dict")
    for k, reason in regime.explicit_na.items():
        _require(isinstance(k, str) and bool(k.strip()), "explicit_na keys must be non-empty strings")
        _require(isinstance(reason, str) and bool(reason.strip()),
                 f"explicit_na[{k!r}] must carry a non-empty justification")

    for subcheck_id, _, is_active in REGIME_CONDITIONAL_CHECKS:
        if not is_active(regime):
            _require(subcheck_id in regime.explicit_na,
                     f"regime {regime.domain!r} disables {subcheck_id!r} without an explicit_na justification")


def register_domain_regime(regime: DomainRegime) -> None:
    """Validate 8-axis completeness and explicit N/A justifications, then register ``regime``."""
    _validate_regime(regime)
    DOMAIN_REGIMES[regime.domain] = regime


def get_domain_regime(domain: str) -> DomainRegime:
    """Return the registered ``DomainRegime`` for ``domain``, or raise ``ValueError`` (fail-closed)."""
    if not isinstance(domain, str) or domain not in DOMAIN_REGIMES:
        raise ValueError(f"unknown or unregistered domain regime: {domain!r}")
    return DOMAIN_REGIMES[domain]


def list_domain_regimes() -> list[dict[str, object]]:
    """Return deterministic dictionary representations of all registered ``DomainRegime`` entries."""
    return [regime.to_dict() for regime in DOMAIN_REGIMES.values()]


# ------------------------------------------------------------------ Built-in 5 UxV domain regimes

_BUILTIN_REGIMES = (
    DomainRegime(
        domain="air",
        badge="UAV",
        label="Air UAV",
        environment={
            "gravity_model": "uniform_surface_g",
            "gravity_mps2": 9.80665,
            "mu_body_m3_s2": None,
            "nominal_altitude_km": None,
            "medium": "tropospheric_air",
            "medium_density_kg_m3": 1.225,
            "reference_frame": "enu_local",
            "max_speed_mps": 60.0,
        },
        power_thermal={
            "generation_mode": "stored_battery",
            "orbit_period_min": None,
            "default_eclipse_fraction": 0.0,
            "max_dod_fraction": 0.80,
            "max_voltage_sag_pct": 12.0,
            "default_internal_resistance_mohm": 25.0,
            "thermal_mode": "forced_convection",
            "thermal_limit_w_per_m2": 1200.0,
        },
        structural_vibration={
            "load_envelope_kind": "aerodynamic_maneuver_rotor_wash",
            "default_max_launch_grms": None,
            "requires_pressure_rating": False,
            "requires_ground_clearance": False,
        },
        observability={
            "primary_position_aids": ("gnss", "rtk"),
            "denied_fallback_aids": ("optical_flow", "lidar", "camera_stereo_vio", "vio"),
            "attitude_aids": ("flight_controller", "fc_", "imu", "ins_", "ahrs_"),
            "submerged_blocks_gnss": False,
            "requires_baffled_optical_attitude": False,
        },
        comms_link={
            "primary_medium": "rf_line_of_sight",
            "blocked_part_prefixes": (),
            "default_pass_duty_cycle": 1.0,
        },
        failsafe={
            "default_mode": "rtl",
            "allowed_modes": ("rtl", "controlled_descent", "land", "loiter_glide"),
            "forbidden_modes": (
                "land_now",
                "motor_cut_drop",
                "brake_hold",
                "station_keep",
                "positive_buoyancy_ascent",
                "sun_pointing_safe_hold",
                "bdot_detumble_safe_hold",
            ),
            "chassis_forbidden_modes": {
                "fixed_wing": ("land_now", "motor_cut_drop"),
            },
        },
        explicit_na={
            "orbital_eclipse_energy_balance": "Tropospheric battery flight operates on single-sortie stored energy without orbital eclipse cycling.",
            "launch_random_vibration_grms": "Airborne vehicles self-launch under rotor or wing lift rather than expendable rocket acoustic launch loads.",
            "hydrostatic_pressure_hull_rating": "Open-air tropospheric operation experiences ambient atmospheric pressure without hydrostatic immersion.",
            "wheel_track_ground_clearance_ssf": "Airframes operate clear of terrain contact during flight; landing gear geometry governs touchdown only.",
            "star_tracker_sun_baffle_exclusion": "Daylight atmospheric scattering precludes strapdown star-tracker attitude determination at low altitude.",
            "reaction_wheel_momentum_desaturation": "Aerodynamic control surfaces and rotors provide continuous external torque without momentum storage saturation.",
        },
    ),
    DomainRegime(
        domain="ground",
        badge="UGV",
        label="Ground UGV",
        environment={
            "gravity_model": "uniform_surface_g",
            "gravity_mps2": 9.80665,
            "mu_body_m3_s2": None,
            "nominal_altitude_km": None,
            "medium": "terrestrial_surface",
            "medium_density_kg_m3": 1.225,
            "reference_frame": "enu_local",
            "max_speed_mps": 60.0,
        },
        power_thermal={
            "generation_mode": "stored_battery",
            "orbit_period_min": None,
            "default_eclipse_fraction": 0.0,
            "max_dod_fraction": 0.80,
            "max_voltage_sag_pct": 12.0,
            "default_internal_resistance_mohm": 25.0,
            "thermal_mode": "natural_convection",
            "thermal_limit_w_per_m2": 650.0,
        },
        structural_vibration={
            "load_envelope_kind": "terrain_shock_and_belly_clearance",
            "default_max_launch_grms": None,
            "requires_pressure_rating": False,
            "requires_ground_clearance": True,
        },
        observability={
            "primary_position_aids": ("gnss", "rtk", "ugv_wheel_encoder", "lidar", "camera_stereo_vio"),
            "denied_fallback_aids": ("ugv_wheel_encoder", "lidar", "camera_stereo_vio", "uwb", "radar", "vio"),
            "attitude_aids": ("flight_controller", "fc_", "imu", "ins_", "ahrs_", "compute_"),
            "submerged_blocks_gnss": False,
            "requires_baffled_optical_attitude": False,
        },
        comms_link={
            "primary_medium": "rf_terrestrial_mesh",
            "blocked_part_prefixes": (),
            "default_pass_duty_cycle": 1.0,
        },
        failsafe={
            "default_mode": "brake_hold",
            "allowed_modes": ("brake_hold", "safe_stop"),
            "forbidden_modes": (
                "rtl",
                "land",
                "land_now",
                "loiter_glide",
                "motor_cut_drop",
                "positive_buoyancy_ascent",
                "sun_pointing_safe_hold",
                "bdot_detumble_safe_hold",
            ),
            "chassis_forbidden_modes": {},
        },
        explicit_na={
            "orbital_eclipse_energy_balance": "Surface traction packs operate on stored energy without orbital sunlit/eclipse periodicity.",
            "launch_random_vibration_grms": "Ground vehicles endure terrain shock spectra rather than launch-vehicle random Grms qualification.",
            "hydrostatic_pressure_hull_rating": "Terrestrial operation is non-submerged; ingress protection (IP67) applies rather than depth bar rating.",
            "star_tracker_sun_baffle_exclusion": "Ground vehicles derive heading and attitude from IMU, wheel odometry, dual-GNSS, and SLAM rather than star trackers.",
            "reaction_wheel_momentum_desaturation": "Ground contact reaction forces absorb torque directly without angular momentum storage wheels.",
        },
    ),
    DomainRegime(
        domain="surface",
        badge="USV",
        label="Surface USV",
        environment={
            "gravity_model": "uniform_surface_g",
            "gravity_mps2": 9.80665,
            "mu_body_m3_s2": None,
            "nominal_altitude_km": None,
            "medium": "air_seawater_interface",
            "medium_density_kg_m3": 1025.0,
            "reference_frame": "enu_local",
            "max_speed_mps": 60.0,
        },
        power_thermal={
            "generation_mode": "stored_battery",
            "orbit_period_min": None,
            "default_eclipse_fraction": 0.0,
            "max_dod_fraction": 0.80,
            "max_voltage_sag_pct": 12.0,
            "default_internal_resistance_mohm": 25.0,
            "thermal_mode": "marine_convection",
            "thermal_limit_w_per_m2": 800.0,
        },
        structural_vibration={
            "load_envelope_kind": "wave_slamming_marine_spray",
            "default_max_launch_grms": None,
            "requires_pressure_rating": False,
            "requires_ground_clearance": False,
        },
        observability={
            "primary_position_aids": ("gnss", "rtk"),
            "denied_fallback_aids": ("lidar", "radar", "dvl", "ins_", "camera"),
            "attitude_aids": ("flight_controller", "fc_", "imu", "ins_", "ahrs_", "gnss_rtk_dualband", "compute_"),
            "submerged_blocks_gnss": False,
            "requires_baffled_optical_attitude": False,
        },
        comms_link={
            "primary_medium": "rf_marine_los_satcom",
            "blocked_part_prefixes": (),
            "default_pass_duty_cycle": 1.0,
        },
        failsafe={
            "default_mode": "station_keep",
            "allowed_modes": ("station_keep", "drift_safe_stop"),
            "forbidden_modes": (
                "land",
                "land_now",
                "loiter_glide",
                "motor_cut_drop",
                "brake_hold",
                "positive_buoyancy_ascent",
                "sun_pointing_safe_hold",
                "bdot_detumble_safe_hold",
            ),
            "chassis_forbidden_modes": {},
        },
        explicit_na={
            "orbital_eclipse_energy_balance": "Maritime surface vessels operate under terrestrial diurnal cycles rather than LEO eclipse periods.",
            "launch_random_vibration_grms": "Surface hulls experience wave-slamming loads rather than rocket launch random vibration.",
            "hydrostatic_pressure_hull_rating": "Displacement surface hulls float at 1 atm air-sea interface without deep hydrostatic immersion.",
            "wheel_track_ground_clearance_ssf": "Floating hulls are governed by waterline draft and metacentric stability rather than wheel track SSF.",
            "star_tracker_sun_baffle_exclusion": "Marine horizon spray and atmospheric sky brightness preclude strapdown star-tracker attitude sensing.",
            "reaction_wheel_momentum_desaturation": "Hydrodynamic hull righting moment and rudder/thruster vectors counteract external disturbances.",
        },
    ),
    DomainRegime(
        domain="subsurface",
        badge="UUV",
        label="Subsurface UUV",
        environment={
            "gravity_model": "uniform_surface_g",
            "gravity_mps2": 9.80665,
            "mu_body_m3_s2": None,
            "nominal_altitude_km": None,
            "medium": "seawater_column",
            "medium_density_kg_m3": 1025.0,
            "reference_frame": "enu_local",
            "max_speed_mps": 60.0,
        },
        power_thermal={
            "generation_mode": "stored_battery",
            "orbit_period_min": None,
            "default_eclipse_fraction": 0.0,
            "max_dod_fraction": 0.80,
            "max_voltage_sag_pct": 12.0,
            "default_internal_resistance_mohm": 25.0,
            "thermal_mode": "sealed_hull_conduction",
            "thermal_limit_w_per_m2": 450.0,
        },
        structural_vibration={
            "load_envelope_kind": "hydrostatic_external_pressure",
            "default_max_launch_grms": None,
            "requires_pressure_rating": True,
            "requires_ground_clearance": False,
        },
        observability={
            "primary_position_aids": ("dvl", "usbl", "sonar", "echosounder"),
            "denied_fallback_aids": ("dvl", "usbl", "sonar", "echosounder", "ins_"),
            "attitude_aids": ("rov_navigator", "ahrs_", "ins_", "imu", "flight_controller", "fc_"),
            "submerged_blocks_gnss": True,
            "requires_baffled_optical_attitude": False,
        },
        comms_link={
            "primary_medium": "acoustic_or_tether",
            "blocked_part_prefixes": ("rc_elrs", "radio"),
            "valid_submerged_prefixes": ("acoustic_modem", "usbl", "tether"),
            "default_pass_duty_cycle": 1.0,
        },
        failsafe={
            "default_mode": "positive_buoyancy_ascent",
            "allowed_modes": ("positive_buoyancy_ascent", "drop_weight_surface", "tether_hold"),
            "forbidden_modes": (
                "rtl",
                "land",
                "land_now",
                "loiter_glide",
                "motor_cut_drop",
                "brake_hold",
                "sun_pointing_safe_hold",
                "bdot_detumble_safe_hold",
            ),
            "chassis_forbidden_modes": {},
        },
        explicit_na={
            "orbital_eclipse_energy_balance": "Submerged vehicles carry sealed primary/secondary battery energy or umbilical power without solar insolation.",
            "launch_random_vibration_grms": "Subsea vehicles deploy via crane or A-frame rather than rocket launch acoustic vibration.",
            "wheel_track_ground_clearance_ssf": "Submerged hulls are governed by CB-CG metacentric righting margin rather than wheel rollover SSF.",
            "star_tracker_sun_baffle_exclusion": "Optical star fields are unobservable through the water column.",
            "reaction_wheel_momentum_desaturation": "Vectored thrusters, hydroplanes, and hydrostatic righting moment provide external restoring torques.",
        },
    ),
    DomainRegime(
        domain="space",
        badge="SAT",
        label="Space SAT",
        environment={
            "gravity_model": "orbital_microgravity",
            "gravity_mps2": 0.0,
            "mu_body_m3_s2": 3.986004418e14,
            "nominal_altitude_km": 550.0,
            "central_body_radius_km": EARTH_EQUATORIAL_RADIUS_KM,
            "medium": "leo_hard_vacuum",
            "medium_density_kg_m3": 0.0,
            "reference_frame": "lvlh_orbital",
            "max_speed_mps": 8500.0,
        },
        power_thermal={
            "generation_mode": "solar_eclipse_cycle",
            "orbit_period_min": 95.6,
            "default_eclipse_fraction": 0.36,
            "max_dod_fraction": 0.35,
            "max_voltage_sag_pct": 12.0,
            "default_internal_resistance_mohm": 25.0,
            "thermal_mode": "vacuum_stefan_boltzmann_radiation",
            "thermal_limit_w_per_m2": 280.0,
        },
        structural_vibration={
            "load_envelope_kind": "launch_random_vibration_gevs",
            "default_max_launch_grms": 14.1,
            "requires_pressure_rating": False,
            "requires_ground_clearance": False,
        },
        observability={
            "primary_position_aids": ("gnss", "star_tracker", "sband"),
            "denied_fallback_aids": ("star_tracker", "imu", "ins_"),
            "attitude_aids": ("star_tracker", "imu", "ins_"),
            "submerged_blocks_gnss": False,
            "requires_baffled_optical_attitude": True,
        },
        comms_link={
            "primary_medium": "rf_orbital_pass_window",
            "blocked_part_prefixes": (),
            "default_pass_duty_cycle": 0.12,
        },
        failsafe={
            "default_mode": "sun_pointing_safe_hold",
            "allowed_modes": ("sun_pointing_safe_hold", "bdot_detumble_safe_hold"),
            "forbidden_modes": (
                "rtl",
                "land",
                "land_now",
                "controlled_descent",
                "loiter_glide",
                "motor_cut_drop",
                "brake_hold",
                "safe_stop",
                "station_keep",
                "drift_safe_stop",
                "positive_buoyancy_ascent",
                "drop_weight_surface",
                "tether_hold",
            ),
            "chassis_forbidden_modes": {},
        },
        explicit_na={
            "hydrostatic_pressure_hull_rating": "Hard-vacuum LEO environment has zero external hydrostatic fluid pressure.",
            "wheel_track_ground_clearance_ssf": "Free-fall LVLH orbital flight has no terrain contact plane or static tip-over gravity vector.",
            "aerodynamic_or_hydrostatic_lift_trim": "Free-fall orbital mechanics balance gravity and centrifugal acceleration without aerodynamic or buoyant lift.",
        },
    ),
)

for _b in _BUILTIN_REGIMES:
    register_domain_regime(_b)


# ------------------------------------------------------------------ Geometry & physics helpers

def _part_spec(part: dict, definitions: dict) -> dict:
    return definitions["part_defs"][part["kind"]]


def _rotate(rpy_deg: list[float] | tuple[float, ...], vec: list[float] | tuple[float, ...]) -> list[float]:
    rows = rotation_rows(rpy_deg)
    return [sum(rows[i][j] * vec[j] for j in range(3)) for i in range(3)]


def _unit(vec: list[float] | tuple[float, ...]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _cross(a: list[float], b: list[float]) -> list[float]:
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def _aabb(part: dict, definitions: dict) -> tuple[list[float], list[float]]:
    half = _part_spec(part, definitions)["half_extents_m"]
    rows = rotation_rows(part["mount_rpy_deg"])
    ext = [sum(abs(rows[i][j]) * half[j] for j in range(3)) for i in range(3)]
    return ([c - e for c, e in zip(part["mount_xyz_m"], ext)],
            [c + e for c, e in zip(part["mount_xyz_m"], ext)])


def _box_gap_m(box_a: tuple[list[float], list[float]], box_b: tuple[list[float], list[float]]) -> float:
    gaps = [max(0.0, max(la - hb, lb - ha)) for la, ha, lb, hb in zip(box_a[0], box_a[1], box_b[0], box_b[1])]
    return math.sqrt(sum(g * g for g in gaps))


def _point_box_distance(point: list[float], box: tuple[list[float], list[float]]) -> float:
    lo, hi = box
    return math.dist(point, [min(h, max(l, p)) for p, l, h in zip(point, lo, hi)])


def _ray_box(origin: list[float], direction: list[float], box: tuple[list[float], list[float]],
             reach: float) -> float | None:
    near, far = 0.0, reach
    for o, d, lo, hi in zip(origin, direction, *box):
        if abs(d) < 1e-12:
            if o < lo or o > hi:
                return None
            continue
        a, b = (lo - o) / d, (hi - o) / d
        if a > b:
            a, b = b, a
        near, far = max(near, a), min(far, b)
        if near > far:
            return None
    return near if far > 1e-9 else None


def _cone_rays(axis: list[float], half_angle_deg: float) -> list[list[float]]:
    axis = _unit(axis)
    helper = [1.0, 0.0, 0.0] if abs(axis[0]) < 0.9 else [0.0, 1.0, 0.0]
    u = _unit(_cross(axis, helper))
    v = _cross(axis, u)
    low = math.cos(math.radians(half_angle_deg))
    golden = math.pi * (3.0 - math.sqrt(5.0))
    rays = []
    for k in range(RAYS):
        cos_t = 1.0 - (k + 0.5) / RAYS * (1.0 - low)
        sin_t = math.sqrt(max(0.0, 1.0 - cos_t * cos_t))
        c, s = math.cos(k * golden) * sin_t, math.sin(k * golden) * sin_t
        rays.append([cos_t * a + c * x + s * y for a, x, y in zip(axis, u, v)])
    return rays


def _cone_occlusion_pct(
    part: dict,
    definitions: dict,
    boxes: dict[str, tuple[list[float], list[float]]],
    *,
    base_axis: list[float],
    face_offset: list[float],
    half_angle_deg: float,
    reach_m: float,
) -> tuple[float, list[str]]:
    rpy = part["mount_rpy_deg"]
    rot_offset = _rotate(rpy, face_offset)
    origin = [c + o for c, o in zip(part["mount_xyz_m"], rot_offset)]
    axis = _unit(_rotate(rpy, base_axis))
    near = [(pid, box) for pid, box in boxes.items()
            if pid != part["part_id"] and _point_box_distance(origin, box) <= reach_m]
    hits: dict[str, int] = {}
    rays = _cone_rays(axis, half_angle_deg)
    for ray in rays:
        best: tuple[float, str] | None = None
        for pid, box in near:
            t = _ray_box(origin, ray, box, reach_m)
            if t is not None and (best is None or t < best[0]):
                best = (t, pid)
        if best is not None:
            hits[best[1]] = hits.get(best[1], 0) + 1
    pct = _r1(100.0 * sum(hits.values()) / len(rays))
    ranked = sorted(hits, key=lambda pid: (-hits[pid], pid))
    return pct, ranked


def _primitive_surface_area(prim: dict) -> float:
    op = prim.get("op")
    if op == "box":
        sx, sy, sz = prim["size_m"]
        return 2.0 * (sx * sy + sx * sz + sy * sz)
    if op == "cyl":
        r, h = prim["radius_m"], prim["height_m"]
        return 2.0 * math.pi * r * (h + r)
    if op == "sphere":
        r = prim["radius_m"]
        return 4.0 * math.pi * r * r
    if op == "cone":
        r0, r1, h = prim["r0_m"], prim["r1_m"], prim["height_m"]
        slant = math.hypot(r1 - r0, h)
        return math.pi * ((r0 + r1) * slant + r0 * r0 + r1 * r1)
    if op == "rod":
        a, b = prim["from_m"], prim["to_m"]
        return 2.0 * math.pi * prim["radius_m"] * math.dist(a, b)
    if op == "wing":
        return float(prim["root_m"] + prim["tip_m"]) * float(prim["span_m"])
    return 0.0


def _effective_thermal_area(rig: dict, chassis_def: dict, definitions: dict, regime: DomainRegime) -> tuple[float, str]:
    explicit = rig.get("radiator_area_m2")
    if explicit is not None:
        return float(explicit), "explicit_radiator_area_m2"
    scale = rig["chassis_span_m"] / chassis_def["default_span_m"]
    prim_area = sum(_primitive_surface_area(p) for p in chassis_def.get("primitives") or ()) * scale * scale
    for mounted in rig["parts"]:
        spec = _part_spec(mounted, definitions)
        prim_area += sum(_primitive_surface_area(p) for p in spec.get("primitives") or ())
    lo, hi = chassis_def["bounds_m"]
    dx, dy, dz = ((hi[i] - lo[i]) * scale for i in range(3))
    bbox_area = 2.0 * (dx * dy + dx * dz + dy * dz)
    thermal_mode = regime.power_thermal["thermal_mode"]
    if thermal_mode in ("vacuum_stefan_boltzmann_radiation", "sealed_hull_conduction"):
        area = prim_area if prim_area > 1e-4 else bbox_area
        return area, "derived_solid_surface_m2"
    return max(prim_area, bbox_area), "derived_convective_envelope_m2"


def _nominal_pack_voltage(part: dict, definitions: dict) -> float:
    row = _part_spec(part, definitions)
    for src in (part, row):
        v = src.get("nominal_voltage_v")
        if v is not None:
            return float(v)
    if part.get("supply_voltage_v") is not None:
        return float(part["supply_voltage_v"])
    match = PACK_VOLTS_RE.search(row.get("description") or "")
    if match:
        return float(match.group(1))
    cap = float(part.get("capacity_wh", row.get("capacity_wh", 0.0)) or 0.0)
    return 22.2 if cap >= 100.0 else 14.8


def _matches_aid(kind: str, prefixes: tuple[str, ...] | list[str]) -> bool:
    return any(kind == pref or kind.startswith(pref) or pref in kind for pref in prefixes)


def _violation(
    axis_id: str,
    code: str,
    severity: str,
    part_id: str | None,
    other: str | None,
    title: str,
    detail: str,
    fix_hint: str,
    **metrics: object,
) -> dict[str, object]:
    return {
        "rule_id": axis_id,
        "code": code,
        "severity": severity,
        "part_id": part_id,
        "interfering_part_id": other,
        "title": title,
        "detail": detail,
        "fix_hint": fix_hint,
        "metrics": metrics,
    }


def _orbital_period_min(rig: dict, regime: DomainRegime) -> tuple[float | None, str]:
    mu = regime.environment.get("mu_body_m3_s2")
    from .spatial import orbit_altitude_km
    alt_km = orbit_altitude_km(rig)
    if alt_km is None:
        alt_km = regime.environment.get("nominal_altitude_km")
    if mu is not None and alt_km is not None:
        body_r_km = float(regime.environment.get("central_body_radius_km", EARTH_EQUATORIAL_RADIUS_KM))
        a_m = (body_r_km + float(alt_km)) * 1000.0
        period_s = 2.0 * math.pi * math.sqrt((a_m ** 3) / float(mu))
        return period_s / 60.0, f"kepler_circular_alt_{float(alt_km):g}km"
    configured = regime.power_thermal.get("orbit_period_min")
    if configured is not None:
        return float(configured), "regime_default_period_min"
    return None, "non_periodic_sortie"


# ------------------------------------------------------------------ Universal 8-axis evaluator

def evaluate_8axis_regime(
    rig: dict,
    definitions: dict | None = None,
    *,
    drc_report: dict | None = None,
    sitl_card: dict | None = None,
    visual_evidence: dict | None = None,
) -> dict[str, object]:
    """Evaluate all 8 universal coupled screening axes over ``rig`` under its ``DomainRegime``."""
    if definitions is None:
        definitions = catalog()
    from .spatial import normalize_rig
    rig_norm = normalize_rig(deepcopy(rig), asset_catalog=definitions)
    if drc_report is None:
        from .drc import run_drc
        drc_report = run_drc(rig_norm, asset_catalog=definitions, include_8axis=False)

    chassis_def = definitions["chassis_defs"][rig_norm["chassis"]]
    domain = chassis_def["domain"]
    regime = get_domain_regime(domain)
    budget = rig_norm.get("budget") or compute_budget(rig_norm, definitions)
    parts = rig_norm["parts"]
    part_order = [p["part_id"] for p in parts]
    by_id = {p["part_id"]: p for p in parts}
    boxes = {p["part_id"]: _aabb(p, definitions) for p in parts}
    base_violations = list(drc_report.get("violations") or ())

    assumptions: list[str] = [
        f"domain_regime={domain} ({regime.label}, frame={regime.environment['reference_frame']}, "
        f"gravity_model={regime.environment['gravity_model']})",
    ]

    axes_out: list[dict[str, object]] = []
    all_violations: list[dict[str, object]] = []
    seen_keys: set[tuple[object, ...]] = set()

    def record_axis(
        axis_id: str,
        found: list[dict[str, object]],
        default_detail: str,
        metrics: dict[str, object],
        *,
        status_override: str | None = None,
    ) -> None:
        if status_override is not None:
            status = status_override
            severity = "error" if status == "fail" else "warn" if status == "warn" else "ok"
        else:
            severity = "error" if any(v["severity"] == "error" for v in found) else "warn" if found else "ok"
            status = {"error": "fail", "warn": "warn", "ok": "pass"}[severity]
        detail = " ".join(dict.fromkeys(v["detail"] for v in found)) if found else default_detail
        affected = {v.get(k) for v in found for k in ("part_id", "interfering_part_id")} & set(part_order)
        axis_na = {k: reason for k, reason in regime.explicit_na.items() if _SUBCHECK_AXIS.get(k) == axis_id}
        axes_out.append({
            "axis_id": axis_id,
            "label": AXIS_LABELS[axis_id],
            "status": status,
            "severity": severity,
            "detail": detail,
            "violation_codes": [str(v["code"]) for v in found],
            "affected_parts": [pid for pid in part_order if pid in affected],
            "metrics": metrics,
            "explicit_na": axis_na,
        })
        for v in found:
            key = (v["code"], v.get("part_id"), v.get("interfering_part_id"), v.get("title"))
            if key not in seen_keys:
                seen_keys.add(key)
                all_violations.append(v)

    # ------------------------------------------------------------------ 1. rigid_body_control_allocation
    ax1_codes = {
        "DRC_THRUST_MARGIN",
        "DRC_COG_OFFSET",
        "DRC_BUOYANCY_INVERTED",
        "DRC_BUOYANCY_MARGIN_LOW",
        "DRC_BUOYANCY_TRIM",
        "DRC_UGV_ROLLOVER_RISK",
    }
    ax1_found = [deepcopy(v) for v in base_violations if v["code"] in ax1_codes]

    rw_parts = [
        p for p in parts
        if "reaction_wheel" in p["kind"]
        or float(p.get("max_momentum_nms") or _part_spec(p, definitions).get("max_momentum_nms") or 0.0) > 0.0
    ]
    desat_parts = [
        p for p in parts
        if any(tok in p["kind"] for tok in ("magnetorquer", "mtq", "thruster", "rcs"))
    ]
    total_rw_momentum = sum(
        float(p.get("max_momentum_nms") or _part_spec(p, definitions).get("max_momentum_nms") or 0.0)
        for p in rw_parts
    )
    if rw_parts and not desat_parts:
        rw0 = rw_parts[0]
        ax1_found.append(_violation(
            "rigid_body_control_allocation",
            "DRC_RW_MOMENTUM_UNMANAGED",
            "error",
            rw0["part_id"],
            None,
            "Reaction wheel mounted without momentum desaturation actuator",
            f"{rw0['part_id']} stores up to {total_rw_momentum:g} Nms of angular momentum with no magnetorquer or "
            "thruster mounted to dump secular disturbance torque.",
            "Mount a 3-axis magnetorquer (for LEO magnetic desaturation) or reaction-control thruster cluster.",
            total_rw_momentum_nms=_r4(total_rw_momentum),
            desaturation_actuator_count=0,
        ))
    if isinstance(sitl_card, dict):
        s_metrics = sitl_card.get("metrics") if isinstance(sitl_card.get("metrics"), dict) else sitl_card
        peak = max(float(s_metrics.get(key) or 0.0) for key in ("rw_momentum_pct", "max_rw_momentum_pct"))
        rw_sat = bool(s_metrics.get("rw_saturated")) or peak >= 95.0 or any(
            isinstance(e, dict) and e.get("kind") in ("RW_MOMENTUM_SATURATION", "MOMENTUM_SATURATION")
            for key in ("events", "diagnosed_events") if isinstance(sitl_card.get(key), list)
            for e in sitl_card[key]
        )
        if rw_sat:
            rw_pid = rw_parts[0]["part_id"] if rw_parts else None
            ax1_found.append(_violation(
                "rigid_body_control_allocation",
                "DRC_RW_MOMENTUM_UNMANAGED",
                "error",
                rw_pid,
                None,
                "Reaction wheel momentum saturation in closed-loop simulation",
                "Closed-loop simulation saturated reaction-wheel momentum capacity (>= 95%) before desaturation.",
                "Increase reaction-wheel momentum capacity, reduce CoG solar-pressure offset, or add magnetorquer gain.",
                rw_momentum_pct=peak or None,
            ))
        if bool(s_metrics.get("motor_saturated")) or bool(s_metrics.get("attitude_oscillation")):
            ax1_found.append(_violation(
                "rigid_body_control_allocation",
                "DRC_CONTROL_AUTHORITY_SATURATED",
                "warn",
                None,
                None,
                "Closed-loop actuator saturation or attitude oscillation",
                "Simulation telemetry reported actuator saturation or under-damped attitude oscillation.",
                "Re-balance CoG, retune control_gains, or increase actuator authority.",
            ))

    ax1_metrics: dict[str, object] = {
        "total_mass_g": _r1(budget["total_mass_g"]),
        "cog_offset_mm": _r1(budget["cog_offset_xy_m"] * 1000.0),
        "cog_limit_mm": _r1(budget["cog_limit_m"] * 1000.0),
        "thrust_to_weight": None if budget["thrust_to_weight"] is None else _r2(budget["thrust_to_weight"]),
        "reaction_wheel_count": len(rw_parts),
        "desaturation_actuator_count": len(desat_parts),
        "total_rw_momentum_nms": _r4(total_rw_momentum),
    }
    record_axis(
        "rigid_body_control_allocation",
        ax1_found,
        "Mass, CoG, static stability and control-actuator desaturation margins are within regime bounds.",
        ax1_metrics,
    )

    # ------------------------------------------------------------------ 2. energy_power_thermal
    ax2_codes = {"DRC_VOLTAGE_MISMATCH", "DRC_BEC_OVERCURRENT"}
    ax2_found = [deepcopy(v) for v in base_violations if v["code"] in ax2_codes]

    total_power_w = float(budget["est_total_power_w"])
    capacity_wh = float(budget["battery_capacity_wh"])
    batteries = [
        p for p in parts
        if p["kind"].startswith("battery")
        or float(p.get("capacity_wh") or _part_spec(p, definitions).get("capacity_wh") or 0.0) > 0.0
    ]
    sag_limit_pct = float(regime.power_thermal["max_voltage_sag_pct"])
    r_mohm_cfg = rig_norm.get("internal_resistance_mohm")
    base_r_mohm = float(
        r_mohm_cfg if r_mohm_cfg is not None else regime.power_thermal["default_internal_resistance_mohm"]
    )
    peak_factor = 1.0 if regime.environment["gravity_model"] == "orbital_microgravity" else 1.25
    assumptions.append(
        f"power_sag: peak_load_factor={peak_factor:g}x est_total_power_w, R_int={base_r_mohm:g} mOhm "
        f"({'explicit' if r_mohm_cfg is not None else 'regime_default'})"
    )

    sag_pct = 0.0
    terminal_v: float | None = None
    nominal_v: float | None = None
    peak_current_a = 0.0
    if batteries:
        lead_bat = batteries[0]
        nominal_v = _nominal_pack_voltage(lead_bat, definitions)
        eff_r_ohm = (base_r_mohm / max(len(batteries), 1) if r_mohm_cfg is None else base_r_mohm) / 1000.0
        peak_current_a = (total_power_w * peak_factor) / max(nominal_v, 1e-3)
        v_drop = peak_current_a * eff_r_ohm
        terminal_v = max(0.0, nominal_v - v_drop)
        sag_pct = _r2(100.0 * (nominal_v - terminal_v) / max(nominal_v, 1e-3))

        min_host_v: float | None = None
        min_host_id: str | None = None
        for p in parts:
            vr = p.get("voltage_range_v") or _part_spec(p, definitions).get("voltage_range_v")
            if vr is not None:
                if p["part_id"] == lead_bat.get("connected_to") or p.get("connected_to") == lead_bat["part_id"]:
                    if min_host_v is None or float(vr[0]) > min_host_v:
                        min_host_v = float(vr[0])
                        min_host_id = p["part_id"]
                elif min_host_v is None:
                    min_host_v = float(vr[0])
                    min_host_id = p["part_id"]

        below_host = min_host_v is not None and terminal_v < min_host_v
        if sag_pct > sag_limit_pct or below_host:
            floor_v = max(nominal_v * (1.0 - sag_limit_pct / 100.0), min_host_v or 0.0)
            ax2_found.append(_violation(
                "energy_power_thermal",
                "DRC_VOLTAGE_SAG_BROWNOUT",
                "error",
                lead_bat["part_id"],
                min_host_id,
                f"Peak load voltage sag brownout ({terminal_v:.2f} V < {floor_v:.2f} V)",
                f"Peak load {peak_current_a:.1f} A across {eff_r_ohm * 1000.0:.1f} mOhm sags {lead_bat['part_id']} "
                f"from {nominal_v:.1f} V to {terminal_v:.2f} V ({sag_pct:.1f}% sag, limit {sag_limit_pct:g}%).",
                "Use a lower-impedance or higher-voltage battery pack, parallel packs, or shed peak load.",
                nominal_voltage_v=_r2(nominal_v),
                terminal_voltage_v=_r2(terminal_v),
                peak_current_a=_r2(peak_current_a),
                internal_resistance_mohm=_r2(eff_r_ohm * 1000.0),
                voltage_sag_pct=sag_pct,
                max_voltage_sag_pct=sag_limit_pct,
                min_host_voltage_v=min_host_v,
            ))

    # Orbit / diurnal solar-eclipse energy balance
    solar_power_w = sum(
        float(p.get("solar_power_w") if p.get("solar_power_w") is not None
              else (_part_spec(p, definitions).get("solar_power_w") or 0.0))
        for p in parts
    )
    period_min, period_basis = _orbital_period_min(rig_norm, regime)
    eclipse_frac = float(
        rig_norm["eclipse_fraction"] if rig_norm.get("eclipse_fraction") is not None
        else regime.power_thermal["default_eclipse_fraction"]
    )
    max_dod = float(regime.power_thermal["max_dod_fraction"])
    orbit_avg_gen_w: float | None = None
    eclipse_dod: float | None = None
    if regime.power_thermal["generation_mode"] == "solar_eclipse_cycle":
        eff_period_min = period_min if period_min is not None else 95.6
        orbit_avg_gen_w = solar_power_w * (1.0 - eclipse_frac) * SOLAR_COSINE_MPPT_FACTOR
        eclipse_hours = (eff_period_min / 60.0) * eclipse_frac
        eclipse_energy_wh = total_power_w * eclipse_hours
        eclipse_dod = (eclipse_energy_wh / capacity_wh) if capacity_wh > 0.0 else (1.0 if eclipse_energy_wh > 0.0 else 0.0)
        assumptions.append(
            f"solar_eclipse_balance: period={eff_period_min:.2f} min ({period_basis}), "
            f"eclipse_fraction={eclipse_frac:.3f}, cosine_mppt_factor={SOLAR_COSINE_MPPT_FACTOR}"
        )
        if orbit_avg_gen_w < total_power_w or eclipse_dod > max_dod:
            reasons = []
            if orbit_avg_gen_w < total_power_w:
                reasons.append(
                    f"orbit-average solar generation {orbit_avg_gen_w:.1f} W < load {total_power_w:.1f} W"
                )
            if eclipse_dod > max_dod:
                reasons.append(
                    f"eclipse discharge depth {eclipse_dod * 100.0:.1f}% exceeds safe cycle limit {max_dod * 100.0:g}% "
                    f"({eclipse_energy_wh:.1f} Wh needed across {eclipse_hours * 60.0:.1f} min eclipse)"
                )
            ax2_found.append(_violation(
                "energy_power_thermal",
                "DRC_ECLIPSE_ENERGY_DEFICIT",
                "error",
                batteries[0]["part_id"] if batteries else None,
                None,
                "Solar-eclipse orbit energy or battery DoD deficit",
                f"Spacecraft/solar energy balance negative: {'; '.join(reasons)}.",
                "Add deployable solar array wattage, increase battery Wh capacity to lower eclipse DoD, or duty-cycle payload power.",
                solar_power_w=_r2(solar_power_w),
                orbit_avg_generation_w=_r2(orbit_avg_gen_w),
                est_total_power_w=_r2(total_power_w),
                eclipse_fraction=_r4(eclipse_frac),
                eclipse_energy_wh=_r2(eclipse_energy_wh),
                battery_capacity_wh=_r2(capacity_wh),
                eclipse_dod_fraction=_r4(eclipse_dod),
                max_dod_fraction=max_dod,
            ))

    # Medium-coupled thermal dissipation check
    eff_area_m2, area_basis = _effective_thermal_area(rig_norm, chassis_def, definitions, regime)
    thermal_limit = float(regime.power_thermal["thermal_limit_w_per_m2"])
    thermal_flux = total_power_w / max(eff_area_m2, 1e-6)
    assumptions.append(
        f"thermal_dissipation: mode={regime.power_thermal['thermal_mode']}, "
        f"area={eff_area_m2:.4f} m^2 ({area_basis}), limit={thermal_limit:g} W/m^2"
    )
    if thermal_flux > thermal_limit:
        hottest = max(parts, key=lambda p: float(p.get("power_w", _part_spec(p, definitions)["power_w"])))
        ax2_found.append(_violation(
            "energy_power_thermal",
            "DRC_THERMAL_DISSIPATION_EXCEEDED",
            "error",
            hottest["part_id"],
            None,
            f"Thermal flux exceeds {regime.power_thermal['thermal_mode']} limit ({thermal_flux:.0f} > {thermal_limit:g} W/m^2)",
            f"Total dissipation {total_power_w:.1f} W across {eff_area_m2:.3f} m^2 ({area_basis}) produces "
            f"{thermal_flux:.1f} W/m^2, exceeding the {regime.power_thermal['thermal_mode']} limit of "
            f"{thermal_limit:g} W/m^2.",
            "Increase dedicated radiator surface area, thermally strap compute to the hull/radiator, or reduce continuous power draw.",
            est_total_power_w=_r2(total_power_w),
            effective_radiator_area_m2=_r4(eff_area_m2),
            area_basis=area_basis,
            thermal_flux_w_per_m2=_r1(thermal_flux),
            thermal_limit_w_per_m2=thermal_limit,
            thermal_mode=regime.power_thermal["thermal_mode"],
        ))

    ax2_metrics: dict[str, object] = {
        "est_total_power_w": _r2(total_power_w),
        "battery_capacity_wh": _r2(capacity_wh),
        "solar_power_w": _r2(solar_power_w),
        "nominal_voltage_v": None if nominal_v is None else _r2(nominal_v),
        "terminal_voltage_v": None if terminal_v is None else _r2(terminal_v),
        "voltage_sag_pct": sag_pct,
        "orbit_avg_generation_w": None if orbit_avg_gen_w is None else _r2(orbit_avg_gen_w),
        "eclipse_dod_fraction": None if eclipse_dod is None else _r4(eclipse_dod),
        "effective_radiator_area_m2": _r4(eff_area_m2),
        "thermal_flux_w_per_m2": _r1(thermal_flux),
        "thermal_limit_w_per_m2": thermal_limit,
    }
    record_axis(
        "energy_power_thermal",
        ax2_found,
        "Voltage sag, energy storage/solar-eclipse balance and medium-coupled thermal flux pass.",
        ax2_metrics,
    )

    # ------------------------------------------------------------------ 3. structural_mechanical_vibration
    ax3_codes = {
        "DRC_ROTOR_STRIKE",
        "DRC_PART_OVERLAP",
        "DRC_GROUND_CLEARANCE",
        "DRC_DEPTH_RATING_EXCEEDED",
        "DRC_MOUNT_OUT_OF_RANGE",
    }
    ax3_found = [deepcopy(v) for v in base_violations if v["code"] in ax3_codes]

    launch_env = rig_norm.get("launch_grms_env")
    if launch_env is None:
        launch_env = regime.structural_vibration.get("default_max_launch_grms")
    if launch_env is not None:
        req_grms = float(launch_env)
        assumptions.append(f"structural_vibration: launch_grms_env={req_grms:g} Grms qualification envelope")
        for p in parts:
            rated = p.get("launch_grms_rating")
            if rated is None:
                rated = _part_spec(p, definitions).get("launch_grms_rating")
            if rated is not None and float(rated) < req_grms:
                ax3_found.append(_violation(
                    "structural_mechanical_vibration",
                    "DRC_LAUNCH_LOAD_EXCEEDED",
                    "error",
                    p["part_id"],
                    None,
                    f"Part launch vibration rating exceeded ({float(rated):g} < {req_grms:g} Grms)",
                    f"{p['part_id']} ({p['kind']}) is qualified to {float(rated):g} Grms random vibration, below the "
                    f"{req_grms:g} Grms launch environment.",
                    "Select a space-qualified component rated above the launch Grms envelope or add a tuned vibration isolator.",
                    part_launch_grms_rating=float(rated),
                    required_launch_grms=req_grms,
                ))

    # Boom cantilever tip-mass resonance & actuator-to-sensor micro-vibration coupling
    span_m = float(rig_norm["chassis_span_m"])
    total_mass_g = float(budget["total_mass_g"])
    for p in parts:
        p_mass = float(p.get("mass_g", _part_spec(p, definitions)["mass_g"]))
        offset_m = math.sqrt(sum(c * c for c in p["mount_xyz_m"]))
        if offset_m > CANTILEVER_SPAN_RATIO * span_m and p_mass >= CANTILEVER_MASS_FRACTION * total_mass_g:
            sev = "error" if offset_m > 1.1 * span_m else "warn"
            ax3_found.append(_violation(
                "structural_mechanical_vibration",
                "DRC_RESONANCE_COUPLED",
                sev,
                p["part_id"],
                None,
                "Heavy cantilevered tip mass risks low-frequency boom resonance",
                f"{p['part_id']} ({p_mass:g} g, {100.0 * p_mass / total_mass_g:.1f}% of vehicle mass) is mounted "
                f"{offset_m:.3f} m from body origin (> {CANTILEVER_SPAN_RATIO * span_m:.3f} m), coupling structural "
                "bending modes into the attitude control loop.",
                "Move heavy mass inboard toward CoG or stiffen the deployable boom and notch-filter the bending mode.",
                offset_m=_r4(offset_m),
                span_m=_r4(span_m),
                mass_fraction=_r4(p_mass / total_mass_g),
            ))

    vib_sources = [
        p for p in parts
        if "reaction_wheel" in p["kind"]
        or ("esc" in p["kind"] and float(p.get("power_w", _part_spec(p, definitions)["power_w"])) >= 25.0)
    ]
    fine_attitude_sensors = [
        p for p in parts
        if (p["kind"].startswith(("star_tracker", "imu", "ins_")) or p["kind"] == "imu")
        and p.get("enclosure") != "vibration_isolated"
    ]
    for sens in fine_attitude_sensors:
        for src in vib_sources:
            if sens["part_id"] == src["part_id"]:
                continue
            gap_m = _box_gap_m(boxes[sens["part_id"]], boxes[src["part_id"]])
            if gap_m < VIBRATION_COUPLING_GAP_M:
                gap_mm = _r1(gap_m * 1000.0)
                ax3_found.append(_violation(
                    "structural_mechanical_vibration",
                    "DRC_RESONANCE_COUPLED",
                    "warn",
                    sens["part_id"],
                    src["part_id"],
                    f"Micro-vibration source adjacent to unisolated attitude sensor ({gap_mm:g} mm)",
                    f"{src['part_id']} sits {gap_mm:g} mm from unisolated {sens['part_id']} "
                    f"(< {VIBRATION_COUPLING_GAP_M * 1000.0:g} mm isolation keep-out), coupling wheel/drive harmonics into attitude sensing.",
                    "Separate the attitude sensor from the reaction wheel / drive stage by >= 30 mm or fit an elastomeric vibration isolator.",
                    clearance_mm=gap_mm,
                    min_isolation_mm=VIBRATION_COUPLING_GAP_M * 1000.0,
                ))

    ax3_metrics: dict[str, object] = {
        "load_envelope_kind": regime.structural_vibration["load_envelope_kind"],
        "launch_grms_env": None if launch_env is None else float(launch_env),
        "requires_pressure_rating": regime.structural_vibration["requires_pressure_rating"],
        "requires_ground_clearance": regime.structural_vibration["requires_ground_clearance"],
    }
    record_axis(
        "structural_mechanical_vibration",
        ax3_found,
        "Mechanical clearances, pressure/ground envelopes, launch vibration ratings and modal isolation pass.",
        ax3_metrics,
    )

    # ------------------------------------------------------------------ 4. navigation_observability
    ax4_codes = {"DRC_SENSOR_OCCLUSION", "DRC_MAG_KEEPOUT", "DRC_BOARD_ROTATION", "DRC_IMU_SIDEWAYS"}
    ax4_found = [deepcopy(v) for v in base_violations if v["code"] in ax4_codes]

    kinds = [p["kind"] for p in parts]
    obs_cfg = regime.observability
    has_primary_pos = any(_matches_aid(k, obs_cfg["primary_position_aids"]) for k in kinds)
    has_denied_fallback = any(_matches_aid(k, obs_cfg["denied_fallback_aids"]) for k in kinds)
    has_attitude = any(_matches_aid(k, obs_cfg["attitude_aids"]) for k in kinds)

    if obs_cfg.get("submerged_blocks_gnss") and not has_primary_pos:
        ax4_found.append(_violation(
            "navigation_observability",
            "DRC_UNOBSERVABLE_AXIS",
            "error",
            None,
            None,
            "Submerged 3D position/velocity unobservable without acoustic lock",
            f"Regime {domain!r} blocks RF GNSS signals underwater and no acoustic velocity/positioning aid "
            f"({', '.join(obs_cfg['primary_position_aids'])}) is mounted.",
            "Mount a downward Doppler Velocity Log (dvl_*), USBL transponder (usbl_*), or sonar lock sensor.",
            unobservable_state="submerged_position_velocity",
        ))

    if rig_norm.get("gnss_denied") is True and not has_denied_fallback:
        ax4_found.append(_violation(
            "navigation_observability",
            "DRC_UNOBSERVABLE_AXIS",
            "error",
            None,
            None,
            "Translational velocity/position unobservable in GNSS-denied mode",
            f"Rig declares gnss_denied=True in {domain!r}, but mounts none of the local navigation fallback aids "
            f"({', '.join(obs_cfg['denied_fallback_aids'])}).",
            "Mount an optical-flow sensor, 3D LiDAR SLAM unit, stereo VIO camera, wheel/DVL odometry, or UWB aid.",
            unobservable_state="gnss_denied_position_velocity",
        ))

    if obs_cfg.get("requires_baffled_optical_attitude"):
        has_star = any(k.startswith("star_tracker") for k in kinds)
        has_inertial = any(k == "imu" or k.startswith(("imu_", "ins_")) for k in kinds)
        if not has_star and not has_inertial:
            ax4_found.append(_violation(
                "navigation_observability",
                "DRC_UNOBSERVABLE_AXIS",
                "error",
                None,
                None,
                "3-axis orbital attitude unobservable without star tracker or IMU",
                f"Orbital regime {domain!r} mounts neither a baffled star tracker (star_tracker*) nor an inertial "
                "measurement unit (imu* / ins_*).",
                "Mount a baffled star tracker (star_tracker_baffled) and an inertial gyro/IMU reference.",
                unobservable_state="orbital_3axis_attitude",
            ))
        elif not has_star:
            ax4_found.append(_violation(
                "navigation_observability",
                "DRC_UNOBSERVABLE_AXIS",
                "warn",
                None,
                None,
                "Secular inertial attitude drift without optical star tracker",
                "Rate gyros damp angular velocity but drift unboundedly over multi-orbit arcs without a star tracker.",
                "Mount a baffled optical star tracker (star_tracker_baffled) for arcsecond inertial attitude updates.",
                unobservable_state="orbital_inertial_attitude_reference",
            ))
    elif not has_attitude:
        ax4_found.append(_violation(
            "navigation_observability",
            "DRC_UNOBSERVABLE_AXIS",
            "error",
            None,
            None,
            "Attitude state unobservable (no FC / IMU / AHRS mounted)",
            f"Rig mounts none of the attitude estimation units ({', '.join(obs_cfg['attitude_aids'])}).",
            "Mount an attitude/flight controller, AHRS, or IMU.",
            unobservable_state="attitude_orientation",
        ))

    # Star-tracker baffle FOV occlusion & solar exclusion check
    sun_vec = rig_norm.get("sun_vector_body_xyz")
    sun_unit = _unit(sun_vec) if sun_vec is not None else None
    cone_by_pid = {
        c["part_id"]: c for c in (drc_report.get("overlays", {}).get("fov_cones") or ())
        if isinstance(c, dict) and "part_id" in c
    }
    for p in parts:
        if not p["kind"].startswith("star_tracker"):
            continue
        row = _part_spec(p, definitions)
        half = row["half_extents_m"]
        vol = row.get("sensor_volume") or {}
        fov = float(p["fov_deg"] if p["fov_deg"] is not None else (vol.get("default_fov_deg") or 20.0))
        reach = float(p["range_m"] if p["range_m"] is not None else (vol.get("default_range_m") or 0.40))
        cone_info = cone_by_pid.get(p["part_id"])
        if cone_info is not None:
            occ_pct = float(cone_info["occlusion_pct"])
            occluders = list(cone_info.get("occluding_parts") or ())
        else:
            occ_pct, occluders = _cone_occlusion_pct(
                p, definitions, boxes, base_axis=[1.0, 0.0, 0.0], face_offset=[half[0], 0.0, 0.0],
                half_angle_deg=min(fov / 2.0, 45.0), reach_m=reach,
            )
        if occ_pct > 0.0:
            sev = "error" if occ_pct >= STAR_TRACKER_OCCLUSION_ERROR_PCT else "warn"
            blocker = occluders[0] if occluders else None
            ax4_found.append(_violation(
                "navigation_observability",
                "DRC_STAR_TRACKER_BAFFLE_BLINDED",
                sev,
                p["part_id"],
                blocker,
                f"Star tracker baffle FOV occluded ({occ_pct:g}%)",
                f"{p['part_id']} optical baffle cone is {occ_pct:g}% obstructed by "
                f"{', '.join(occluders) or 'structure'}, causing stray-light blinding and lost star lock.",
                "Relocate or cant the star tracker clear of deployable solar wings, antennas and bus bulkheads.",
                occlusion_pct=occ_pct,
            ))
        if sun_unit is not None:
            boresight = _unit(_rotate(p["mount_rpy_deg"], [1.0, 0.0, 0.0]))
            dot = max(-1.0, min(1.0, sum(a * b for a, b in zip(boresight, sun_unit))))
            sun_angle = math.degrees(math.acos(dot))
            excl = p.get("sun_exclusion_deg")
            if excl is None:
                excl = row.get("sun_exclusion_deg", DEFAULT_SUN_EXCLUSION_DEG)
            excl_deg = float(excl)
            if sun_angle < excl_deg:
                ax4_found.append(_violation(
                    "navigation_observability",
                    "DRC_STAR_TRACKER_BAFFLE_BLINDED",
                    "error",
                    p["part_id"],
                    None,
                    f"Star tracker boresight violates Sun exclusion cone ({sun_angle:.1f} < {excl_deg:g} deg)",
                    f"{p['part_id']} boresight points {sun_angle:.1f} deg from sun_vector_body_xyz, inside its "
                    f"{excl_deg:g} deg stray-light baffle exclusion half-angle.",
                    f"Re-orient {p['part_id']} (e.g. anti-Sun / zenith / canted) at least {excl_deg:g} deg away from the Sun vector.",
                    sun_angle_deg=_r1(sun_angle),
                    sun_exclusion_deg=excl_deg,
                ))

    ax4_metrics: dict[str, object] = {
        "has_primary_position_aid": has_primary_pos,
        "has_denied_fallback_aid": has_denied_fallback,
        "has_attitude_aid": has_attitude,
        "gnss_denied": bool(rig_norm.get("gnss_denied", False)),
    }
    record_axis(
        "navigation_observability",
        ax4_found,
        "Position, velocity and 3-axis attitude states are observable with clear optical/GNSS/magnetic fields.",
        ax4_metrics,
    )

    # ------------------------------------------------------------------ 5. comms_link_occlusion
    ax5_codes = {"DRC_PORT_CONFLICT", "DRC_PORT_EXHAUSTED", "DRC_UNWIRED_SENSOR", "DRC_CAN_TERMINATION"}
    ax5_found = [deepcopy(v) for v in base_violations if v["code"] in ax5_codes]

    comms_cfg = regime.comms_link
    blocked_prefixes = tuple(comms_cfg.get("blocked_part_prefixes") or ())
    valid_submerged = tuple(comms_cfg.get("valid_submerged_prefixes") or ("acoustic_modem", "usbl", "tether"))
    if blocked_prefixes:
        rf_parts = [p for p in parts if p["kind"].startswith(blocked_prefixes)]
        submerged_links = [p for p in parts if p["kind"].startswith(valid_submerged)]
        if rf_parts and not submerged_links:
            rf0 = rf_parts[0]
            ax5_found.append(_violation(
                "comms_link_occlusion",
                "DRC_RF_SUBMERGED_INVALID",
                "error",
                rf0["part_id"],
                None,
                "RF radio link cannot propagate underwater without acoustic or tether link",
                f"{rf0['part_id']} ({rf0['kind']}) uses RF propagation in {domain!r} with no acoustic_modem*, "
                "usbl* or tether* link mounted.",
                "Add an acoustic subsea modem (acoustic_modem_subsea), USBL transceiver, or ROV fiber/copper tether.",
                primary_medium=comms_cfg["primary_medium"],
            ))

    # Directional / patch transceiver hemisphere occlusion (> 20% masked by body / solar wings)
    comms_parts = [p for p in parts if _part_spec(p, definitions)["category"] == "communications"]
    max_ant_occ = 0.0
    for p in comms_parts:
        row = _part_spec(p, definitions)
        vol = row.get("sensor_volume")
        is_directional = (
            (isinstance(vol, dict) and vol.get("kind") in ("cone", "frustum", "dome"))
            or any(tok in p["kind"] for tok in ("patch", "sband", "directional"))
        )
        if not is_directional:
            continue
        half = row["half_extents_m"]
        v_kind = (vol or {}).get("kind") or "cone"
        fov = float(p["fov_deg"] if p["fov_deg"] is not None else ((vol or {}).get("default_fov_deg") or 70.0))
        reach = max(float(p["range_m"] if p["range_m"] is not None else ((vol or {}).get("default_range_m") or 0.35)), 0.35)
        if v_kind == "dome":
            base_ax, face_off, half_ang = [0.0, 0.0, 1.0], [0.0, 0.0, half[2]], min(fov / 2.0, 75.0)
        else:
            base_ax, face_off, half_ang = [1.0, 0.0, 0.0], [half[0], 0.0, 0.0], min(fov / 2.0, 75.0)
        occ_pct, blockers = _cone_occlusion_pct(
            p, definitions, boxes, base_axis=base_ax, face_offset=face_off, half_angle_deg=half_ang, reach_m=reach,
        )
        max_ant_occ = max(max_ant_occ, occ_pct)
        if occ_pct > ANTENNA_MASK_LIMIT_PCT:
            ax5_found.append(_violation(
                "comms_link_occlusion",
                "DRC_ANTENNA_BODY_MASKED",
                "error",
                p["part_id"],
                blockers[0] if blockers else None,
                f"Antenna radiation cone masked ({occ_pct:g}% > {ANTENNA_MASK_LIMIT_PCT:g}%)",
                f"{p['part_id']} hemisphere/cone is {occ_pct:g}% occluded by {', '.join(blockers)}, degrading link margin.",
                "Mount the patch/directional antenna on an unobstructed exterior face clear of deployable panels and payloads.",
                occlusion_pct=occ_pct,
                limit_pct=ANTENNA_MASK_LIMIT_PCT,
            ))

    # Pass-window downlink data budget check
    downlink_kbps = sum(
        float(p.get("downlink_kbps") if p.get("downlink_kbps") is not None
              else (_part_spec(p, definitions).get("downlink_kbps") or 0.0))
        for p in parts
    )
    telemetry_kbps = rig_norm.get("telemetry_kbps")
    downlink_margin_kb: float | None = None
    if telemetry_kbps is not None:
        telem_rate = float(telemetry_kbps)
        window_total_s = (period_min * 60.0) if period_min is not None else 3600.0
        if rig_norm.get("pass_duration_min") is not None:
            pass_s = float(rig_norm["pass_duration_min"]) * 60.0
            pass_basis = "explicit_pass_duration_min"
        else:
            pass_s = window_total_s * float(comms_cfg["default_pass_duty_cycle"])
            pass_basis = "regime_default_pass_duty_cycle"
        generated_kb = telem_rate * window_total_s
        capacity_kb = downlink_kbps * pass_s
        downlink_margin_kb = _r1(capacity_kb - generated_kb)
        assumptions.append(
            f"downlink_budget: cycle_s={window_total_s:.1f}, pass_s={pass_s:.1f} ({pass_basis}), "
            f"downlink_kbps={downlink_kbps:g}"
        )
        if generated_kb > capacity_kb:
            lead_comms = comms_parts[0]["part_id"] if comms_parts else None
            ax5_found.append(_violation(
                "comms_link_occlusion",
                "DRC_DOWNLINK_BUDGET_DEFICIT",
                "error",
                lead_comms,
                None,
                "Orbit/mission telemetry exceeds pass-window downlink capacity",
                f"Generated telemetry {generated_kb:.0f} kbit ({telem_rate:g} kbps x {window_total_s:.0f} s) exceeds "
                f"pass downlink capacity {capacity_kb:.0f} kbit ({downlink_kbps:g} kbps x {pass_s:.0f} s).",
                "Reduce continuous telemetry bitrate, add onboard compression/decimation, or upgrade to a higher-rate transceiver.",
                telemetry_kbps=telem_rate,
                downlink_kbps=downlink_kbps,
                generated_kbit=_r1(generated_kb),
                pass_capacity_kbit=_r1(capacity_kb),
                pass_window_s=_r1(pass_s),
                cycle_duration_s=_r1(window_total_s),
            ))

    ax5_metrics: dict[str, object] = {
        "primary_medium": comms_cfg["primary_medium"],
        "comms_part_count": len(comms_parts),
        "downlink_kbps": _r1(downlink_kbps),
        "max_antenna_occlusion_pct": max_ant_occ,
        "downlink_margin_kbit": downlink_margin_kb,
    }
    record_axis(
        "comms_link_occlusion",
        ax5_found,
        "Communications medium propagation, antenna FOV clearance and pass-window data budget pass.",
        ax5_metrics,
    )

    # ------------------------------------------------------------------ 6. environmental_regime_envelope
    ax6_codes = {"DRC_CAGE_LIMIT", "DRC_PARAM_MISMATCH", "DRC_PARAM_INCOMPLETE", "DRC_UNIT_TYPO", "DRC_BOARD_ROTATION_CODE"}
    ax6_found = [deepcopy(v) for v in base_violations if v["code"] in ax6_codes]

    cage = rig_norm["safety_cage"]
    regime_max_speed = float(regime.environment["max_speed_mps"])
    cage_speed = float(cage["max_speed_mps"])
    if cage["enabled"] and cage_speed > regime_max_speed:
        ax6_found.append(_violation(
            "environmental_regime_envelope",
            "DRC_REGIME_ENVELOPE_EXCEEDED",
            "warn",
            None,
            None,
            f"Safety cage speed exceeds {regime.label} envelope ({cage_speed:g} > {regime_max_speed:g} m/s)",
            f"Safety cage max_speed_mps={cage_speed:g} m/s exceeds the {domain!r} regime envelope of "
            f"{regime_max_speed:g} m/s.",
            f"Lower safety_cage.max_speed_mps within {regime_max_speed:g} m/s or register a custom high-speed regime.",
            cage_max_speed_mps=cage_speed,
            regime_max_speed_mps=regime_max_speed,
        ))

    ax6_metrics: dict[str, object] = {
        "gravity_model": regime.environment["gravity_model"],
        "gravity_mps2": regime.environment["gravity_mps2"],
        "reference_frame": regime.environment["reference_frame"],
        "medium": regime.environment["medium"],
        "medium_density_kg_m3": regime.environment["medium_density_kg_m3"],
        "max_speed_mps": regime_max_speed,
        "cage_max_speed_mps": cage_speed,
        "cage_enabled": cage["enabled"],
    }
    record_axis(
        "environmental_regime_envelope",
        ax6_found,
        f"Rig safety cage fits {regime.label} ({regime.environment['reference_frame']}, {regime.environment['gravity_model']}).",
        ax6_metrics,
    )

    # ------------------------------------------------------------------ 7. safe_degradation_failsafe
    ax7_found: list[dict[str, object]] = []
    fs_cfg = regime.failsafe
    allowed_modes = tuple(fs_cfg["allowed_modes"])
    forbidden_modes = tuple(fs_cfg["forbidden_modes"])
    chassis_forbidden = tuple((fs_cfg.get("chassis_forbidden_modes") or {}).get(rig_norm["chassis"], ()))
    declared_fs = rig_norm.get("failsafe_mode")
    effective_fs = declared_fs if declared_fs is not None else fs_cfg["default_mode"]

    if effective_fs is not None:
        net_buoy = rig_norm.get("net_buoyancy_n")
        neg_buoy = net_buoy is not None and float(net_buoy) < -1.0
        if effective_fs in chassis_forbidden:
            ax7_found.append(_violation(
                "safe_degradation_failsafe",
                "DRC_FAILSAFE_DOMAIN_MISMATCH",
                "error",
                None,
                None,
                f"Failsafe {effective_fs!r} forbidden on {rig_norm['chassis']} airframe",
                f"Chassis {rig_norm['chassis']!r} forbids failsafe_mode={effective_fs!r} (causes aerodynamic stall or uncontrolled impact); "
                f"allowed modes: {', '.join(m for m in allowed_modes if m not in chassis_forbidden)}.",
                f"Configure failsafe_mode to one of: {', '.join(m for m in allowed_modes if m not in chassis_forbidden)}.",
                declared_failsafe=declared_fs, effective_failsafe=effective_fs,
                allowed_modes=list(allowed_modes),
            ))
        elif effective_fs in forbidden_modes or effective_fs not in allowed_modes:
            extra_note = (
                f" Vehicle also carries negative net buoyancy ({float(net_buoy):g} N), so cutting thrust causes uncontrolled sinking."
                if neg_buoy else ""
            )
            ax7_found.append(_violation(
                "safe_degradation_failsafe",
                "DRC_FAILSAFE_DOMAIN_MISMATCH",
                "error",
                None,
                None,
                f"Failsafe {effective_fs!r} incompatible with {regime.label} regime",
                f"failsafe_mode={effective_fs!r} is invalid for domain {domain!r}.{extra_note} "
                f"Allowed modes: {', '.join(allowed_modes)}.",
                f"Set failsafe_mode to a domain-valid safe state ({', '.join(allowed_modes)}).",
                declared_failsafe=declared_fs, effective_failsafe=effective_fs,
                allowed_modes=list(allowed_modes),
            ))
        elif effective_fs == "positive_buoyancy_ascent" and neg_buoy:
            ax7_found.append(_violation(
                "safe_degradation_failsafe",
                "DRC_FAILSAFE_DOMAIN_MISMATCH",
                "error",
                None,
                None,
                "Passive buoyancy ascent failsafe impossible with negative net buoyancy",
                f"failsafe_mode='positive_buoyancy_ascent' cannot surface the vehicle when net_buoyancy_n={float(net_buoy):g} N < -1.0 N.",
                "Trim the hull to slightly positive buoyancy or use 'drop_weight_surface' / 'tether_hold'.",
                declared_failsafe=declared_fs, effective_failsafe=effective_fs,
                net_buoyancy_n=float(net_buoy),
            ))

    ax7_metrics: dict[str, object] = {
        "declared_failsafe_mode": declared_fs,
        "effective_failsafe_mode": effective_fs,
        "failsafe_source": "rig_declared" if declared_fs is not None else "regime_default",
        "allowed_modes": list(allowed_modes),
    }
    record_axis(
        "safe_degradation_failsafe",
        ax7_found,
        f"Failsafe mode {effective_fs!r} is physically valid for {regime.label} ({rig_norm['chassis']}).",
        ax7_metrics,
    )

    # ------------------------------------------------------------------ 8. visual_closed_loop_evidence
    ax8_found: list[dict[str, object]] = []
    ax8_override: str | None = None
    if visual_evidence is None:
        ax8_override = "pending_evidence"
        ax8_detail = "Standalone headless DRC run prior to 3D viewport snapshot rendering and human sign-off."
        ax8_metrics: dict[str, object] = {
            "evidence_attached": False,
            "agent_auto_pass_allowed": False,
        }
    else:
        _require(isinstance(visual_evidence, dict), "visual_evidence must be a dict or None")
        signoff = visual_evidence.get("human_signoff") if isinstance(visual_evidence.get("human_signoff"), dict) else visual_evidence
        auto_allowed = signoff.get("agent_auto_pass_allowed", visual_evidence.get("agent_auto_pass_allowed"))
        has_snapshot = bool(
            visual_evidence.get("snapshot")
            or visual_evidence.get("snapshot_sha256")
            or visual_evidence.get("snapshot_path")
            or visual_evidence.get("views")
        )
        if auto_allowed is not False:
            ax8_found.append(_violation(
                "visual_closed_loop_evidence",
                "DRC_VISUAL_EVIDENCE_AUTO_PASS_FORBIDDEN",
                "error",
                None,
                None,
                "Visual sign-off forbids agent_auto_pass_allowed",
                "Visual closed-loop evidence block must enforce agent_auto_pass_allowed == False for exclusive human authority.",
                "Attach a human sign-off block constructed via build_human_signoff with agent_auto_pass_allowed=False.",
            ))
            ax8_detail = "Visual sign-off evidence rejected because agent_auto_pass_allowed is not False."
        elif has_snapshot:
            ax8_override = "pass"
            ax8_detail = "3D visual snapshot evidence attached with exclusive human sign-off gate (agent_auto_pass_allowed=False)."
        else:
            ax8_override = "pending_evidence"
            ax8_detail = "Human sign-off gate present (agent_auto_pass_allowed=False); awaiting rendered 3D snapshot attachment."
        ax8_metrics = {
            "evidence_attached": has_snapshot,
            "agent_auto_pass_allowed": auto_allowed,
        }
    record_axis("visual_closed_loop_evidence", ax8_found, ax8_detail, ax8_metrics, status_override=ax8_override)

    error_count = sum(v["severity"] == "error" for v in all_violations)
    warn_count = sum(v["severity"] == "warn" for v in all_violations)
    return {
        "schema": SCHEMA,
        "rig_id": rig_norm["rig_id"],
        "chassis": rig_norm["chassis"],
        "domain": domain,
        "regime": regime.to_dict(),
        "passed": error_count == 0,
        "error_count": error_count,
        "warn_count": warn_count,
        "axes": axes_out,
        "violations": all_violations,
        "explicit_na": dict(regime.explicit_na),
        "model_assumptions": assumptions,
    }
