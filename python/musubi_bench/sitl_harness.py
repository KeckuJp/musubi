"""Headless four-domain SITL closed-loop verification with DRC-coupled physics and fault injection.

Offline, deterministic and read-only (egress=0): no socket is opened and nothing is sent to a vehicle. The
harness flies one mission per domain against a point-mass vehicle with actuator lag, drag, gusts and a
per-axis Kalman estimator (IMU prediction; GNSS, barometer / depth, wheel odometry, DVL, USBL and magnetometer
updates), then scores how closely the vehicle followed the mission reference.

Physical rig flaws found by the DRC are not reported beside the simulation; they enter it:

* `DRC_MAG_KEEPOUT` (compass inside the 100 mm high-current keep-out) biases the magnetometer heading in
  proportion to throttle (15 to 45 degrees at full throttle for a violation). The controller rotates its
  commands by the heading error, which is the classic toilet-bowl spiral, and the magnetometer and GNSS
  innovations spike.
* `DRC_SENSOR_OCCLUSION` on a GNSS sky cone inflates HDOP and adds multipath bias; on a 360-degree LiDAR horizon
  ring it opens a blind sector in which mission obstacles go unseen; on any other sensor it blinds that sensor.
* `DRC_UNIT_TYPO`, `DRC_PARAM_MISMATCH` (lever-arm keys) and `DRC_MOUNT_OUT_OF_RANGE` (GNSS) leave the
  estimator compensating a lever arm that differs from the antenna's real offset. During turns the
  angular-rate x lever-arm velocity and the rotating position offset diverge from the prediction.
* Thrust-to-weight (`DRC_THRUST_MARGIN`), CoG offset (`DRC_COG_OFFSET`) and, for underwater hulls, a
  harness-derived buoyancy and metacentric check limit the actuator authority and the attitude loop: altitude
  sag, motor saturation and roll / pitch instability.

The result is a deterministic scorecard (`musubi.sitl.verification/1`) with a Studio run (frames plus
part-bound events) and JSONL observation records that are read back through `log_xray.inspect_log` (and,
when every part is a built-in catalog part, `studio_replay.log_run`). A passing scorecard is simulation
evidence only: it does not approve a parameter write, a flight or a bench sign-off.
"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
import json
import math
import random

from .catalog_loader import catalog
from .drc import is_360_scanner, is_external_compass, is_fc_or_imu, is_gnss_or_sky_sensor, run_drc
from .fc_params import audit_fc_params
from .log_xray import inspect_log, project
from .provenance import recording_comparison
from .rig_reconstruct import SCHEMA as RECONSTRUCT_SCHEMA, reconstruct_rig
from .rigid_body_6dof import (
    DOMAIN_MAX_SPEED_MPS,
    PHYSICS_FIDELITY_6DOF,
    PHYSICS_FIDELITY_LEGACY,
    analyze_control_allocation,
    battery_electrical_model,
    compute_inertia_tensor,
    has_rate_pid_params,
    model_assumptions_for,
    simulate_6dof_screening,
)
from .spatial import PART_OPTIONAL, RIG_OPTIONAL, cage_reasons, event, frame, make_run, normalize_rig, orbit_altitude_km

SCHEMA = "musubi.sitl.verification/1"
COMPARE_SCHEMA = "musubi.sitl.revision-compare/1"
URDF_SCHEMA = "musubi.uxv.urdf-import/1"
G = 9.80665
EARTH_M = 6378137
GEO_ORIGIN = (36.0, 140.0, 0.0)
FAULT_KINDS = ("compass_emi_spike", "gnss_dropout", "dvl_bottom_lock_loss", "imu_vibration_clipping",
               "lidar_sector_occlusion", "actuator_degradation")
# Outage faults drop that fraction of fixes; the others scale an effect. Defaults when severity is omitted.
DEFAULT_SEVERITY = dict(compass_emi_spike=.5, gnss_dropout=1., dvl_bottom_lock_loss=1., imu_vibration_clipping=.5,
                        lidar_sector_occlusion=.5, actuator_degradation=.5)
EVENT_KINDS = ("COMPASS_INTERFERENCE", "SAFETY_CAGE_BLOCK", "VIBRATION_CLIPPING", "GNSS_GLITCH", "SENSOR_BLIND_ZONE",
               "ATTITUDE_OSCILLATION", "MOMENTUM_SATURATION", "POWER_BROWNOUT")
MISSIONS = dict(air="UAV figure-8 with altitude hold", ground="UGV waypoint corridor with slope traverse",
                surface="USV hydrographic lawnmower survey", subsurface="UUV dive and constant-depth box transect",
                space="LEO LVLH attitude slew and sunlit-eclipse pass")
PHYSICS_MODES = ("auto", "rigid_body_6dof", "point_mass_legacy")
RIG_6DOF_EXT = ("control_gains", "orbital_altitude_km", "eclipse_fraction", "initial_soc_pct",
                "solar_power_w", "internal_resistance_mohm")
PART_6DOF_EXT = ("internal_resistance_mohm", "max_torque_nm", "max_momentum_nms", "solar_power_w",
                 "thrust_n", "thrust_axis_xyz", "axes", "half_extents_m", "enabled")
# Per-domain vehicle model: mission speed, horizontal / vertical authority (m/s^2), linear drag (1/s), PID gains,
# actuator lag (s), gust and current strength (m/s^2), vertical sensor noise (m) and lateral obstacle offset (m).
DOMAIN = dict(
    air=dict(speed=3., accel=None, accel_z=None, drag=.25, kp=1.1, kd=1.9, ki=.05, kp_z=1.4, kd_z=2.2, tau=.25,
             gust=.35, sigma_z=.35, obstacle_offset=4., detect_m=12., settle_s=6.),
    ground=dict(speed=1.4, accel=2.5, accel_z=None, drag=.4, kp=1.0, kd=1.8, ki=.15, kp_z=0., kd_z=0., tau=.3,
                gust=.05, sigma_z=.05, obstacle_offset=2.5, detect_m=10., settle_s=2.),
    surface=dict(speed=1.5, accel=.9, accel_z=None, drag=.3, kp=.55, kd=1.3, ki=.08, kp_z=0., kd_z=0., tau=.6,
                 gust=.12, sigma_z=.05, obstacle_offset=6., detect_m=20., settle_s=3.),
    subsurface=dict(speed=.6, accel=.5, accel_z=.45, drag=.3, kp=.7, kd=1.5, ki=.12, kp_z=.9, kd_z=1.6, tau=.5,
                    gust=.04, sigma_z=.03, obstacle_offset=3., detect_m=10., settle_s=4.),
)
STEP_S = .02
GNSS_PERIOD_S, ODOM_PERIOD_S, USBL_PERIOD_S, SLAM_PERIOD_S = .2, .1, 1., .5
GATE = 5.
RESET_S = 5.
MAG_SIGMA_DEG, MAG_TAU_S = 2., 2.
BASE_HDOP, HDOP_GLITCH = .8, 2.
THROTTLE_REF = .6
SLOPE_DEG = 6.
TURN_SHARE = .4
BALLAST_RESERVE = 1.
DRIVE_PAYLOAD = 2.
# Numeric guard: no vehicle in the catalog exceeds this speed (m/s).
MAX_SPEED = 60.
# Actuator degradation at severity 1 removes this share of thrust; vibration clipping rectifies to a bias of
# CLIP_BIAS * severity (m/s^2) that the estimator, unaware of the clipping, integrates as real acceleration.
DEGRADE_SHARE = .7
CLIP_BIAS, CLIP_NOISE = 3., 8.
# Hydrostatic roll stiffness per metre of metacentric height, against the vehicle's own roll authority.
GM_STIFFNESS, MAX_STIFFNESS = 2000., 400.
SEABED_BELOW_CAGE_M = 3.
GNSS_DEPTH_M = .3
NOISE = 24
TOLERANCE_FACTOR = .4
# A condition clear for this long ends its episode; at most EVENT_CAP diagnosed events are kept per kind.
HOLD_S = 2.
EVENT_CAP = 8


# ------------------------------------------------------------------------------------------- inputs

def check_number(value, name, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or not low <= value <= high:
        raise ValueError(f"{name} must be a number in [{low:g}, {high:g}]")
    return float(value)


def check_faults(faults, duration):
    if faults is None:
        return []
    if not isinstance(faults, list) or len(faults) > 32:
        raise ValueError("faults must be a list of at most 32 fault objects")
    out = []
    for raw in faults:
        if not isinstance(raw, dict) or raw.keys() - {"kind", "start_s", "end_s", "severity", "part_id", "azimuth_deg"}:
            raise ValueError("a fault has kind, start_s, end_s and optional severity, part_id, azimuth_deg")
        kind = raw.get("kind")
        if kind not in FAULT_KINDS:
            raise ValueError("unknown fault kind; expected one of " + ", ".join(FAULT_KINDS))
        start = check_number(raw.get("start_s"), "fault start_s", 0, duration)
        end = check_number(raw.get("end_s"), "fault end_s", 0, 1e6)
        if end <= start:
            raise ValueError("fault end_s must be after start_s")
        severity = check_number(raw.get("severity", DEFAULT_SEVERITY[kind]), "fault severity", 0, 1)
        azimuth = check_number(raw.get("azimuth_deg", 180.), "fault azimuth_deg", -360, 360)
        part_id = raw.get("part_id")
        if part_id is not None and not isinstance(part_id, str):
            raise ValueError("fault part_id must be a part identifier")
        out.append(dict(kind=kind, start_s=start, end_s=end, severity=severity, part_id=part_id, azimuth_deg=azimuth))
    return out


def check_control_gains(control_gains):
    if control_gains is None:
        return None
    if not isinstance(control_gains, dict):
        raise ValueError("control_gains must be a mapping of numeric gain overrides")
    allowed = {
        "kp_angle", "kp_angle_roll", "kp_angle_pitch", "kp_angle_yaw",
        "kp_rate", "kp_rate_roll", "kp_rate_pitch", "kp_rate_yaw",
        "ki_rate", "ki_rate_roll", "ki_rate_pitch", "ki_rate_yaw",
        "kd_rate", "kd_rate_roll", "kd_rate_pitch", "kd_rate_yaw",
        "actuator_tau_s", "gyro_tau_s",
    }
    unknown = set(control_gains) - allowed
    if unknown:
        raise ValueError("unsupported control_gains key(s): " + ", ".join(sorted(unknown)))
    out = {}
    for k, v in control_gains.items():
        low = 0.001 if k.endswith("_tau_s") else 0.0
        out[k] = check_number(v, f"control_gains.{k}", low, 1e4)
    return out


def load_rig(rig_or_params, asset_catalog, baseline_params):
    """(rig, sim_rig, DRC report, parameter audit, catalog, input kind, param_text, has_rig_gains)."""
    definitions = asset_catalog
    if isinstance(rig_or_params, dict) and rig_or_params.get("schema") == URDF_SCHEMA:
        if definitions is None:
            from .urdf_import import merged_catalog
            definitions = merged_catalog(rig_or_params.get("custom_catalog"))
        rig_or_params = rig_or_params["rig"]
    definitions = definitions if definitions is not None else catalog()
    if isinstance(rig_or_params, str):
        rebuilt = reconstruct_rig(rig_or_params, source_name="sitl-params", asset_catalog=definitions)
        rig = rebuilt["rig"]
        return rig, deepcopy(rig), rebuilt["drc_report"], rebuilt["param_audit"], definitions, "params", rig_or_params, False
    if isinstance(rig_or_params, dict) and rig_or_params.get("schema") == RECONSTRUCT_SCHEMA:
        rig = rig_or_params["rig"]
        return rig, deepcopy(rig), rig_or_params["drc_report"], rig_or_params.get("param_audit"), definitions, "params", baseline_params, False
    if not isinstance(rig_or_params, dict):
        raise ValueError("expected a rig object, a reconstruct / URDF import result or .params / .param text")
    source = deepcopy(rig_or_params)
    altitude = orbit_altitude_km(source)
    source.pop("orbital_altitude_km", None)
    if altitude is not None:
        source["orbit_altitude_km"] = altitude
    has_rig_gains = "control_gains" in source and source["control_gains"] is not None
    if has_rig_gains:
        source["control_gains"] = check_control_gains(source["control_gains"])
    if "rig_id" not in source or "updated_at_ms" not in source:
        # A rig without an identity gets one derived from its content, so the same rig always replays identically.
        basis = json.dumps(source, sort_keys=True, separators=(",", ":"), default=repr).encode()
        source.setdefault("rig_id", "rig-sitl-" + sha256(basis).hexdigest()[:32])
        source.setdefault("updated_at_ms", 0)
    rig_ext = {k: source.pop(k) for k in RIG_6DOF_EXT if k in source and k not in RIG_OPTIONAL}
    part_ext = {}
    if isinstance(source.get("parts"), list):
        for idx, raw_p in enumerate(source["parts"]):
            if isinstance(raw_p, dict):
                key_id = raw_p.get("part_id", idx)
                ext = {k: raw_p.pop(k) for k in PART_6DOF_EXT if k in raw_p and k not in PART_OPTIONAL}
                if ext:
                    part_ext[key_id] = ext
    rig = normalize_rig(source, asset_catalog=definitions)
    sim_rig = deepcopy(rig)
    sim_rig.update(rig_ext)
    for idx, p in enumerate(sim_rig["parts"]):
        ext = part_ext.get(p["part_id"]) or part_ext.get(idx)
        if ext:
            p.update(ext)
    audit = None
    if baseline_params:
        try:
            audit = audit_fc_params(rig, baseline_params, asset_catalog=definitions)
        except ValueError as exc:
            if not (has_rate_pid_params(baseline_params) and "No comparable rig parameters" in str(exc)):
                raise
    return rig, sim_rig, run_drc(rig, asset_catalog=definitions, param_audit=audit), audit, definitions, "rig", baseline_params, has_rig_gains


# ------------------------------------------------------------------------------------------ missions

def smooth(x):
    x = max(0., min(1., x))
    return x * x * (3 - 2 * x)


class RoundedLoop:
    """A closed waypoint loop with circular fillets, evaluated by arc length."""

    def __init__(self, points, radius):
        n = len(points)
        self.segments = []
        corners = []
        for i in range(n):
            a, b, c = points[i - 1], points[i], points[(i + 1) % n]
            u1 = self.unit(b[0] - a[0], b[1] - a[1])
            u2 = self.unit(c[0] - b[0], c[1] - b[1])
            turn = math.atan2(u1[0] * u2[1] - u1[1] * u2[0], u1[0] * u2[0] + u1[1] * u2[1])
            room = min(math.dist(a, b), math.dist(b, c)) / 2
            r = min(radius, room / max(math.tan(abs(turn) / 2), 1e-9))
            d = r * math.tan(abs(turn) / 2)
            entry = (b[0] - u1[0] * d, b[1] - u1[1] * d)
            exit_ = (b[0] + u2[0] * d, b[1] + u2[1] * d)
            side = 1 if turn > 0 else -1
            center = (entry[0] - side * u1[1] * r, entry[1] + side * u1[0] * r)
            corners.append((entry, exit_, center, r, turn))
        for i in range(n):
            entry, exit_, center, r, turn = corners[i]
            start = corners[i - 1][1]
            if math.dist(start, entry) > 1e-9:
                self.segments.append(("line", start, entry, math.dist(start, entry)))
            if abs(turn) > 1e-9 and r > 1e-9:
                a0 = math.atan2(entry[1] - center[1], entry[0] - center[0])
                self.segments.append(("arc", center, r, a0, turn, r * abs(turn)))
        self.length = sum(s[-1] for s in self.segments)

    @staticmethod
    def unit(x, y):
        n = math.hypot(x, y) or 1.
        return x / n, y / n

    def at(self, s):
        s %= self.length
        for seg in self.segments:
            if s <= seg[-1]:
                if seg[0] == "line":
                    _, a, b, length = seg
                    u = s / length
                    return a[0] + (b[0] - a[0]) * u, a[1] + (b[1] - a[1]) * u
                _, center, r, a0, turn, length = seg
                angle = a0 + math.copysign(s / r, turn)
                return center[0] + r * math.cos(angle), center[1] + r * math.sin(angle)
            s -= seg[-1]
        return self.at(0.)


class Mission:
    """Reference trajectory for each domain, sized from the rig's own safety cage.

    The mission depends only on the chassis cage and the domain model, never on the mounted parts, so two
    revisions of one rig fly the identical reference. Turn radii and speed keep the nominal vehicle within
    TURN_SHARE of its authority.
    """

    def __init__(self, domain, cage):
        self.domain, self.cage = domain, cage
        model = DOMAIN[domain]
        bounds = cage["bounds_m"]
        center = [(bounds[a][0] + bounds[a][1]) / 2 for a in "xy"]
        half = min((bounds[a][1] - bounds[a][0]) / 2 for a in "xy")
        speed = model["speed"]
        if cage["max_speed_mps"] > 0:
            speed = min(speed, .5 * cage["max_speed_mps"])
        zlo, zhi = bounds["z"]
        self.ramp = model["settle_s"]
        if domain == "air":
            home = all(bounds[a][0] < 0 < bounds[a][1] for a in "xy")
            self.start = [0., 0.] if home else center
            self.altitude = max(.5, min(10., .5 * zhi)) if zhi > 0 else 0.
            self.amp = max(1., min(.45 * half, speed * 48 / 6.1))
            self.speed = speed
            self.omega = speed / (self.amp * 1.2)
            self.takeoff = model["settle_s"]
            return
        if domain == "ground":
            width = max(4., .8 * half)
            pts = [(0, 0), (width, 0), (width, width / 2), (0, width / 2)]
            self.slope = (.3 * width, .7 * width)
            self.terrain_top = max(0., min(1., .4 * zhi, math.tan(math.radians(SLOPE_DEG)) * .4 * width))
        elif domain == "surface":
            length = max(8., 1.2 * half)
            s = length / 4
            pts = [(0, 0), (length, 0), (length, s), (0, s), (0, 2 * s), (length, 2 * s), (length, 3 * s),
                   (-s, 3 * s), (-s, 0)]
            self.terrain_top = 0.
        else:
            side = max(4., .5 * half)
            pts = [(0, 0), (side, 0), (side, side), (0, side)]
            self.depth = -max(1., min(5., .4 * abs(zlo))) if zlo < 0 else 0.
            self.dive_s = max(2., abs(self.depth) / .25)
            self.terrain_top = 0.
        radius = min(math.dist(pts[i], pts[i - 1]) for i in range(len(pts))) / 2
        if all(bounds[a][0] < 0 < bounds[a][1] for a in "xy"):
            # The cage is relative to home, so the route starts at home and is scaled to keep 15 % of the cage
            # clear on every side of it (a log replayed relative to its first fix then sees the same cage).
            sx, sy = RoundedLoop(pts, radius).at(0.)
            pts = [(x - sx, y - sy) for x, y in pts]
            factor = 1.
            for k, a in enumerate("xy"):
                lo_b, hi_b = bounds[a]
                for q in pts:
                    if q[k] > 1e-9:
                        factor = min(factor, .85 * hi_b / q[k])
                    elif q[k] < -1e-9:
                        factor = min(factor, .85 * lo_b / q[k])
            pts = [(x * factor, y * factor) for x, y in pts]
            radius *= factor
            if domain == "ground":
                self.slope = (self.slope[0] * factor, self.slope[1] * factor)
                self.terrain_top = min(self.terrain_top, math.tan(math.radians(SLOPE_DEG)) * .4 * width * factor)
        else:
            lo = [min(q[k] for q in pts) for k in (0, 1)]
            hi = [max(q[k] for q in pts) for k in (0, 1)]
            shift = [center[k] - (lo[k] + hi[k]) / 2 for k in (0, 1)]
            pts = [(x + shift[0], y + shift[1]) for x, y in pts]
        self.origin = list(pts[0])
        self.loop = RoundedLoop(pts, radius)
        self.start = list(self.loop.at(0.))
        self.speed = min(speed, math.sqrt(TURN_SHARE * model["accel"] * radius))

    def progress(self, t, delay):
        """Arc length (or phase time) with a smooth ramp-in, continuous in velocity."""
        tau = max(0., t - delay)
        ramp = self.ramp
        return self.speed * (tau * tau / (2 * ramp) if tau < ramp else tau - ramp / 2)

    def terrain(self, x, y):
        if self.domain != "ground":
            return 0.
        lo, hi = self.slope
        u = (x - self.origin[0] - lo) / (hi - lo)
        return self.terrain_top * smooth(u)

    def position(self, t):
        if self.domain == "air":
            tau = max(0., t - self.takeoff)
            ramp = self.ramp
            phase = self.omega * (tau * tau / (2 * ramp) if tau < ramp else tau - ramp / 2)
            x = self.start[0] + self.amp * math.sin(phase)
            y = self.start[1] + self.amp / 2 * math.sin(2 * phase)
            return [x, y, self.altitude * smooth(t / self.takeoff)]
        if self.domain == "subsurface":
            s = self.progress(t, self.dive_s)
            x, y = self.loop.at(s)
            return [x, y, self.depth * smooth(t / self.dive_s)]
        x, y = self.loop.at(self.progress(t, 0.))
        return [x, y, self.terrain(x, y)]

    def reference(self, t, h=.01):
        p0, p1, pm = self.position(t), self.position(t + h), self.position(max(0., t - h))
        span = t + h - max(0., t - h)
        v = [(b - a) / span for a, b in zip(pm, p1)]
        a = [(b - 2 * c + d) / (h * h) if t >= h else 0. for b, c, d in zip(p1, p0, pm)]
        return p0, v, a


# ------------------------------------------------------------------------------------- rig couplings

def wrap(deg):
    return (deg + 180.) % 360. - 180.


def first(parts, test):
    return next((p for p in parts if test(p)), None)


def axis_of(parameter):
    """(FLU axis index, sign) of a lever-arm parameter name in FRD."""
    last = parameter.rstrip("_")[-1]
    return {"X": (0, 1.), "Y": (1, -1.), "Z": (2, -1.)}.get(last, (0, 1.))


def unit_divisor(value):
    return 1000. if abs(value) >= 50 else 100.


def couplings(rig, drc, audit, definitions):
    """Physics parameters derived from the rig geometry, its budget and its DRC violations."""
    parts = rig["parts"]
    gnss = first(parts, lambda p: is_gnss_or_sky_sensor(p) and not p["kind"].startswith("usbl"))
    imu = first(parts, lambda p: p["kind"] == "imu") or first(parts, is_fc_or_imu)
    fc = first(parts, is_fc_or_imu)
    compass = first(parts, is_external_compass) or fc
    scanner = first(parts, is_360_scanner) or first(parts, lambda p: p["kind"].startswith("lidar"))
    # A DVL part, or a sonar pitched toward the seabed (how parameter reconstruction mounts a DVL).
    dvl = first(parts, lambda p: p["kind"].startswith("dvl")) or first(
        parts, lambda p: p["kind"].startswith("sonar") and p["mount_rpy_deg"][1] <= -60)
    usbl = first(parts, lambda p: p["kind"].startswith("usbl"))
    by_id = {p["part_id"]: p for p in parts}
    imu_xyz = imu["mount_xyz_m"] if imu else [0., 0., 0.]
    out = dict(gnss=gnss, imu=imu, fc=fc, compass=compass, scanner=scanner, dvl=dvl, usbl=usbl, applied=[],
               mag_bias_deg=0., hdop=BASE_HDOP, multipath_m=0., blind=[], blinded=[], lever_true=[0., 0., 0.],
               lever_cfg=[0., 0., 0.])
    applied = out["applied"]
    if gnss:
        true_mount = list(gnss["mount_xyz_m"])
        out["lever_true"] = [a - b for a, b in zip(true_mount, imu_xyz)]
        out["lever_cfg"] = list(out["lever_true"])
    violations = drc["violations"]
    # Compass x high-current keep-out: worst violation on the active compass.
    worst = 0.
    for v in violations:
        if v["code"] != "DRC_MAG_KEEPOUT":
            continue
        mm = v["metrics"].get("measured_distance_mm") or 0.
        if v["severity"] == "error":
            bias = 15. + 30. * max(0., min(1., (100. - mm) / 100.))
        else:
            bias = 5. + 10. * max(0., min(1., (125. - mm) / 25.))
        if bias > worst:
            worst = bias
            out["compass"] = by_id.get(v["part_id"], compass)
            applied.append(dict(code=v["code"], part_id=v["part_id"], source_part_id=v["interfering_part_id"],
                                effect="throttle-proportional magnetometer heading bias",
                                measured_distance_mm=mm, max_heading_bias_deg=round(bias, 2)))
    out["mag_bias_deg"] = worst
    # Sensor occlusion: GNSS sky cone, 360-degree horizon ring and other sensor cones.
    cones = {c["part_id"]: c for c in drc["overlays"]["fov_cones"]}
    for v in violations:
        if v["code"] != "DRC_SENSOR_OCCLUSION":
            continue
        cone = cones.get(v["part_id"])
        pct = v["metrics"].get("occlusion_pct", 0.)
        owner = by_id.get(v["part_id"])
        if cone is None or owner is None:
            continue
        if cone["kind"] == "sky_cone":
            out["hdop"] = max(out["hdop"], BASE_HDOP / max(.2, 1 - pct / 100.) ** 2)
            out["multipath_m"] = max(out["multipath_m"], .03 * pct)
            if gnss is None or owner["part_id"] != gnss["part_id"]:
                continue
            applied.append(dict(code=v["code"], part_id=owner["part_id"], source_part_id=v["interfering_part_id"],
                                effect="GNSS HDOP inflation and multipath bias", cone=cone["kind"], occlusion_pct=pct,
                                hdop=round(out["hdop"], 3), multipath_sigma_m=round(out["multipath_m"], 3)))
        elif cone["kind"] == "horizon_ring":
            blocker = by_id.get(v["interfering_part_id"])
            center = 0.
            if blocker:
                dx = blocker["mount_xyz_m"][0] - owner["mount_xyz_m"][0]
                dy = blocker["mount_xyz_m"][1] - owner["mount_xyz_m"][1]
                center = math.degrees(math.atan2(dy, dx))
            width = min(360., 3.6 * pct)
            out["blind"].append(dict(part_id=owner["part_id"], center_deg=center, width_deg=width, source="drc"))
            out["scanner"] = owner
            applied.append(dict(code=v["code"], part_id=owner["part_id"], source_part_id=v["interfering_part_id"],
                                effect="LiDAR obstacle-range blind sector", cone=cone["kind"], occlusion_pct=pct,
                                blind_center_deg=round(center, 2), blind_width_deg=round(width, 2)))
        else:
            out["blinded"].append(dict(part_id=owner["part_id"], pct=pct, by=v["interfering_part_id"],
                                       cone=cone["kind"]))
            applied.append(dict(code=v["code"], part_id=owner["part_id"], source_part_id=v["interfering_part_id"],
                                effect=f"{cone['kind']} blind zone", cone=cone["kind"], occlusion_pct=pct))
    # Lever arms the estimator compensates differently from the physical antenna offset.
    findings = {f["parameter"]: f for f in (audit or {}).get("findings", [])}
    delta = [0., 0., 0.]
    for v in violations:
        code, metrics = v["code"], v["metrics"]
        parameter = metrics.get("parameter") or ""
        if code == "DRC_UNIT_TYPO":
            entered = metrics.get("entered_m", 0.)
            axis, sign = axis_of(parameter)
            error = entered - entered / unit_divisor(entered)
        elif code == "DRC_PARAM_MISMATCH" and "_POS" in parameter and parameter in findings:
            f = findings[parameter]
            if not all(isinstance(f.get(k), (int, float)) for k in ("actual", "expected")):
                continue
            axis, sign = axis_of(parameter)
            error = f["actual"] - f["expected"]
        elif code == "DRC_MOUNT_OUT_OF_RANGE" and gnss and v["part_id"] == gnss["part_id"]:
            limit = metrics.get("limit_m", 2.5)
            true_mount = [m / unit_divisor(m) if abs(m) > limit else m for m in gnss["mount_xyz_m"]]
            out["lever_true"] = [a - b for a, b in zip(true_mount, imu_xyz)]
            applied.append(dict(code=code, part_id=v["part_id"], effect="lever-arm compensation offset",
                                lever_error_m=round(math.dist(out["lever_true"], out["lever_cfg"]), 4)))
            continue
        else:
            continue
        if "IMU" in parameter or "INS_POS" in parameter:
            sign = -sign
        delta[axis] += sign * error
        applied.append(dict(code=code, part_id=v["part_id"], parameter=parameter,
                            effect="lever-arm compensation offset", lever_error_m=round(abs(error), 4)))
    out["lever_cfg"] = [a + d for a, d in zip(out["lever_cfg"], delta)]
    budget = rig["budget"]
    chassis = definitions["chassis_defs"][rig["chassis"]]
    out["mass_g"] = budget["total_mass_g"]
    out["twr"] = budget["thrust_to_weight"]
    out["cog_ratio"] = budget["cog_offset_xy_m"] / budget["cog_limit_m"] if budget["cog_limit_m"] else 0.
    out["cog_xyz"] = budget["cog_xyz_m"]
    out["load_ratio"] = budget["total_mass_g"] / chassis["empty_mass_g"]
    for v in violations:
        if v["code"] == "DRC_THRUST_MARGIN":
            applied.append(dict(code=v["code"], part_id=None, effect="thrust saturation and altitude sag",
                                thrust_to_weight=round(out["twr"], 3)))
        elif v["code"] == "DRC_COG_OFFSET":
            applied.append(dict(code=v["code"], part_id=None, effect="trim torque and roll / pitch instability",
                                cog_offset_ratio=round(out["cog_ratio"], 3)))
    # Underwater hulls: ballast trims a payload up to the empty hull mass to +1 % buoyancy; beyond that it is heavy.
    # The center of buoyancy sits 30 % up the hull; a center of gravity above it is a metacentric inversion.
    out["buoyancy_accel"] = 0.
    out["metacentric_m"] = None
    if chassis["domain"] == "subsurface":
        payload = budget["payload_mass_g"]
        reserve = BALLAST_RESERVE * chassis["empty_mass_g"]
        net = .01 * budget["total_mass_g"] if payload <= reserve else -(payload - reserve)
        out["buoyancy_accel"] = G * net / budget["total_mass_g"]
        cob = .3 * chassis["bounds_m"][1][2] * rig["chassis_span_m"] / chassis["default_span_m"]
        out["metacentric_m"] = cob - out["cog_xyz"][2]
        if payload > reserve:
            applied.append(dict(code="SITL_BUOYANCY_DEFICIT", part_id=None, effect="negative buoyancy depth sag",
                                net_buoyancy_g=round(net, 1)))
        if out["metacentric_m"] < 0:
            applied.append(dict(code="SITL_BUOYANCY_INVERSION", part_id=None,
                                effect="center of gravity above center of buoyancy: roll instability",
                                metacentric_height_m=round(out["metacentric_m"], 4)))
    return out


# ------------------------------------------------------------------------------------------ estimator

class Axis:
    """One-axis position / velocity Kalman filter."""

    def __init__(self, p, sigma_p=.5, sigma_v=.2):
        self.p, self.v = p, 0.
        self.P = [sigma_p * sigma_p, 0., sigma_v * sigma_v]

    def predict(self, a, h, q):
        p00, p01, p11 = self.P
        self.p += self.v * h + .5 * a * h * h
        self.v += a * h
        p00 = p00 + 2 * h * p01 + h * h * p11 + q * h ** 4 / 4
        p01 = p01 + h * p11 + q * h ** 3 / 2
        p11 = p11 + q * h * h
        self.P = [p00, p01, p11]

    def ratio_p(self, z, r):
        return (z - self.p) / math.sqrt(self.P[0] + r)

    def ratio_v(self, z, r):
        return (z - self.v) / math.sqrt(self.P[2] + r)

    def update_p(self, z, r):
        p00, p01, p11 = self.P
        s = p00 + r
        k0, k1 = p00 / s, p01 / s
        y = z - self.p
        self.p += k0 * y
        self.v += k1 * y
        self.P = [p00 - k0 * p00, p01 - k0 * p01, p11 - k1 * p01]

    def update_v(self, z, r):
        p00, p01, p11 = self.P
        s = p11 + r
        k0, k1 = p01 / s, p11 / s
        y = z - self.v
        self.p += k0 * y
        self.v += k1 * y
        self.P = [p00 - k0 * p01, p01 - k0 * p11, p11 - k1 * p11]

    def reset(self, p, v, r):
        self.p, self.v = p, v
        self.P = [r, 0., max(r * .25, .01)]


def rotate(vec, deg):
    c, s = math.cos(math.radians(deg)), math.sin(math.radians(deg))
    return [c * vec[0] - s * vec[1], s * vec[0] + c * vec[1]]


def geodetic(xyz):
    lat0, lon0, alt0 = GEO_ORIGIN
    lat = lat0 + math.degrees(xyz[1] / EARTH_M)
    lon = lon0 + math.degrees(xyz[0] / (EARTH_M * math.cos(math.radians(lat0))))
    return round(lat, 10), round(lon, 10), round(alt0 + xyz[2], 4)


# --------------------------------------------------------------------------------------------- run

def t_s(fault):
    return f"{fault['start_s']:g} s to {fault['end_s']:g} s"


def active(faults, kind, t):
    return [f for f in faults if f["kind"] == kind and f["start_s"] <= t < f["end_s"]]


def in_sector(bearing, sectors):
    return any(abs(wrap(bearing - s["center_deg"])) <= s["width_deg"] / 2 for s in sectors)


def obstacles(mission, count=4):
    """Fixed obstacle points beside the route, alternating sides."""
    model = DOMAIN[mission.domain]
    out = []
    for k in range(count):
        t0 = (k + .5) / count * 48 + (mission.takeoff if mission.domain == "air" else 0.)
        p, v, _ = mission.reference(t0)
        heading = math.atan2(v[1], v[0]) if math.hypot(v[0], v[1]) > 1e-6 else 0.
        side = 1 if k % 2 == 0 else -1
        off = model["obstacle_offset"] * side
        out.append([p[0] - math.sin(heading) * off, p[1] + math.cos(heading) * off, p[2]])
    return out


class Episodes:
    """Onset tracking: a condition must stay clear for HOLD_S before a recurrence counts as a new episode."""

    def __init__(self):
        self.on, self.last = {}, {}
        self.t = 0.

    def rise(self, key, condition):
        if condition:
            self.last[key] = self.t
            if not self.on.get(key):
                self.on[key] = True
                return True
            return False
        if self.on.get(key) and self.t - self.last.get(key, 0.) >= HOLD_S:
            self.on[key] = False
        return False


def simulate(rig, drc, audit, definitions, *, duration_s, dt_s, faults, seed, sim_rig=None):
    chassis = definitions["chassis_defs"][rig["chassis"]]
    domain = chassis["domain"]
    max_speed = DOMAIN_MAX_SPEED_MPS.get(domain, MAX_SPEED)
    eval_rig = rig if sim_rig is None else sim_rig
    inertia_info = compute_inertia_tensor(eval_rig, definitions)
    alloc_info = analyze_control_allocation(eval_rig, definitions, inertia_info=inertia_info)
    elec = battery_electrical_model(eval_rig, definitions, domain)
    soc_leg = elec["initial_soc_pct"]
    v_nom_leg = elec["nominal_voltage_v"]
    r_ohm_leg = elec["internal_resistance_mohm"] / 1000.0
    cap_wh_leg = elec["capacity_wh"]
    nom_prop_w_leg = inertia_info["mass_kg"] * float(chassis.get("hover_power_w_per_kg", 150.0) or 0.0)
    min_voltage_leg = v_nom_leg
    max_sag_pct_leg = 0.0
    min_soc_leg = soc_leg
    trace = dict(
        t_s=[], roll_deg=[], pitch_deg=[], yaw_deg=[],
        roll_ref_deg=[], pitch_ref_deg=[], yaw_ref_deg=[],
        max_actuator_pct=[], voltage_v=[], soc_pct=[], rw_momentum_pct=[],
    )
    model = DOMAIN[domain]
    cage = deepcopy(rig["safety_cage"])
    notes = []
    if not cage["enabled"]:
        cage = deepcopy(chassis["default_safety_cage"])
        notes.append("The rig cage is disabled; the chassis default cage is the verification envelope.")
    mission = Mission(domain, cage)
    c = couplings(rig, drc, audit, definitions)
    rng = random.Random(seed)
    parts = rig["parts"]
    anchor = c["fc"] or parts[0]
    vehicle_part = anchor["part_id"]
    applicable = []
    for f in faults:
        target = {"compass_emi_spike": c["compass"], "gnss_dropout": c["gnss"], "dvl_bottom_lock_loss": c["dvl"],
                  "imu_vibration_clipping": c["imu"], "lidar_sector_occlusion": c["scanner"],
                  "actuator_degradation": anchor}[f["kind"]]
        if f["part_id"] is not None:
            target = next((p for p in parts if p["part_id"] == f["part_id"]), None)
        f["target"] = target["part_id"] if target else None
        f["applicable"] = target is not None
        if target is None:
            notes.append(f"{f['kind']}: no matching part on this rig; the fault has no effect.")
        applicable.append(f)
    faults = [f for f in applicable if f["applicable"]]
    # Vehicle authority.
    twr = c["twr"]
    hover_capable = domain == "air" and twr is not None
    if domain == "air" and twr is None:
        notes.append("Air chassis without vertical rotors: aerodynamic authority of 3 m/s^2 assumed.")
    accel_h = model["accel"] if model["accel"] is not None else 3.
    # Ground and marine drives are sized for a payload up to the empty vehicle mass; beyond it F = m a bites.
    load = max(1., c["load_ratio"])
    if domain != "air":
        accel_h *= min(1., DRIVE_PAYLOAD / load)
    accel_z = model["accel_z"] if model["accel_z"] is not None else 3.
    if domain == "subsurface":
        accel_z *= min(1., DRIVE_PAYLOAD / load)
    cog_ratio = c["cog_ratio"]
    # Rotors beside an off-center CoG carry (1 + d / arm) of their share of the weight, so the usable thrust and
    # the attitude headroom shrink by that factor. Drives on the ground and in water lose a little to the trim.
    lift = [r for r in chassis["rotors"] if r["axis"] == "z"]
    scale = rig["chassis_span_m"] / chassis["default_span_m"]
    arm = (sum(math.hypot(r["pos_m"][0], r["pos_m"][1]) for r in lift) / len(lift) * scale) if lift else 1.
    trim_share = 1. / (1. + rig["budget"]["cog_offset_xy_m"] / arm) if domain == "air" else 1. - min(.6, .1 * cog_ratio)
    # Report what an actuator fault leaves, so a fault absorbed by the thrust margin is visible, not silent.
    for f in faults:
        if f["kind"] != "actuator_degradation":
            continue
        share = 1. - DEGRADE_SHARE * f["severity"]
        f["remaining_authority_share"] = round(share, 4)
        if hover_capable:
            left = twr * share * trim_share
            f["remaining_thrust_to_weight"] = round(left, 3)
            verdict = "the margin absorbs it apart from throttle" if left >= 1.25 else "little or no margin is left"
            notes.append(f"actuator_degradation: {left:.2f} thrust-to-weight remains from {t_s(f)} "
                         f"(hover needs 1.00; {verdict}).")
        else:
            notes.append(f"actuator_degradation: {100 * share:.0f} % of the drive authority remains from {t_s(f)}.")
    # Estimator and sensors.
    sensors = dict(gnss=c["gnss"] is not None, baro=domain == "air", depth=domain == "subsurface",
                   odom=domain == "ground", dvl=domain == "subsurface" and c["dvl"] is not None,
                   usbl=domain == "subsurface" and c["usbl"] is not None,
                   slam=domain == "ground" and c["scanner"] is not None)
    if not sensors["gnss"]:
        notes.append("No GNSS receiver mounted: no absolute horizontal position source at the surface.")
    if domain == "subsurface" and not (sensors["dvl"] or sensors["usbl"]):
        notes.append("No DVL or USBL mounted: the submerged estimate dead-reckons on the IMU alone.")
    p = [mission.start[0], mission.start[1], mission.terrain(*mission.start)]
    seabed = cage["bounds_m"]["z"][0] - SEABED_BELOW_CAGE_M
    v = [0., 0., 0.]
    act = [0., 0., 0.]
    gust = [0., 0., 0.]
    integral = [0., 0., 0.]
    # The filter has converged on the pad before arming (horizontal covariance near its GNSS steady state).
    # Aerial vehicles arm on the ground (home height) and underwater hulls at the surface (depth zeroed): the
    # vertical state starts known to the centimetre instead of being learnt from the first noisy samples.
    est = [Axis(p[0], .15, .05), Axis(p[1], .15, .05),
           Axis(p[2], .01, .01) if domain in ("air", "subsurface") else Axis(p[2], .1, .05)]
    yaw_err = 0.
    yaw_ref_prev = None
    yaw_true_prev = None
    attitude = [0., 0.]
    rate = [0., 0.]
    multipath = [0., 0.]
    accel_bias = [rng.gauss(0, .03) for _ in range(3)]
    reject_since = None
    world_obstacles = obstacles(mission)
    sectors_static = c["blind"]
    steps_per_frame = max(1, math.ceil(dt_s / STEP_S - 1e-9))
    h = dt_s / steps_per_frame
    total = int(round(duration_s / dt_s))
    events, frames, records = [], [], []
    episodes = Episodes()
    peaks = dict(gnss=0., mag=0., velocity=0., usbl=0.)
    stats = dict(saturated=0, steps=0, rejections=0, resets=0, blind_encounters=0, clip_events=0, events_omitted=0,
                 breaches=0, breach_s=0.)
    errors, est_errors, attitude_errors, vertical_errors = [], [], [], []
    max_heading = 0.
    tilt_limit = cage["max_tilt_deg"]
    t = 0.
    prev_frame = None
    statuses_ok = {pid: "ok" for pid in {x["part_id"] for x in (c["gnss"], c["compass"], c["imu"], c["scanner"],
                                                                     c["dvl"], anchor) if x}}

    def emit(kind, pid, title, detail, hint, severity, xyz=None):
        if sum(e["kind"] == kind for e in events) >= EVENT_CAP:
            stats["events_omitted"] += 1
            return
        pose = dict(t_s=round(t, 6), real_xyz_m=[round(x, 4) for x in p])
        event(events, pose, kind, pid, title, detail, hint, severity, xyz)

    # Static blind zones from occluded sensor cones show from the first frame.
    for b in c["blinded"]:
        emit("SENSOR_BLIND_ZONE", b["part_id"], "Sensor view blocked",
             f"{b['by']} blocks {b['pct']}% of the {b['part_id']} {b['cone'].replace('_', ' ')} for the whole mission.",
             "Move the occluding part out of the sensor field of view.", "warn")
    if sensors["gnss"] and c["hdop"] >= HDOP_GLITCH:
        emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS sky view degraded",
             f"Sky-cone occlusion raises HDOP to {c['hdop']:.2f} with {c['multipath_m']:.2f} m multipath bias.",
             "Raise the GNSS mast or relocate the occluding payload outside the upper sky cone.", "warn")

    # The t = 0 observation carries the height set at arming (home height / surface depth zero), before the first
    # integration step; its horizontal position is the first navigation fix, like an EKF origin.
    armed_height = est[2].p
    for step in range(total * steps_per_frame + 1):
        t = step * h
        episodes.t = t
        noise = [rng.gauss(0., 1.) for _ in range(NOISE)]
        uniform = [rng.random() for _ in range(4)]
        ref_p, ref_v, ref_a = mission.reference(t)
        speed_ref = math.hypot(ref_v[0], ref_v[1])
        yaw_ref = math.degrees(math.atan2(ref_v[1], ref_v[0])) if speed_ref > .05 else (yaw_ref_prev or 0.)
        yaw_rate_ref = 0. if yaw_ref_prev is None else wrap(yaw_ref - yaw_ref_prev) / h
        yaw_ref_prev = yaw_ref
        # Faults active now.
        degrade = 1. - DEGRADE_SHARE * max([f["severity"] for f in active(faults, "actuator_degradation", t)], default=0.)
        spike = 45. * max([f["severity"] for f in active(faults, "compass_emi_spike", t)], default=0.)
        vibration = max([f["severity"] for f in active(faults, "imu_vibration_clipping", t)], default=0.)
        gnss_lost = any(uniform[0] < f["severity"] for f in active(faults, "gnss_dropout", t))
        dvl_lost = any(uniform[1] < f["severity"] for f in active(faults, "dvl_bottom_lock_loss", t))
        sectors = sectors_static + [dict(part_id=f["target"], center_deg=f["azimuth_deg"], width_deg=180. * f["severity"],
                                         source="fault") for f in active(faults, "lidar_sector_occlusion", t)]
        # Control from the estimate.
        p_est = [a.p for a in est]
        v_est = [a.v for a in est]
        cmd = [0., 0., 0.]
        for i in range(3):
            if i == 2 and domain in ("ground", "surface"):
                continue
            kp, kd = (model["kp_z"], model["kd_z"]) if i == 2 else (model["kp"], model["kd"])
            e = ref_p[i] - p_est[i]
            integral[i] = max(-4., min(4., integral[i] + e * h))
            cmd[i] = ref_a[i] + kp * e + kd * (ref_v[i] - v_est[i]) + model["ki"] * integral[i] + model["drag"] * ref_v[i]
        if domain == "subsurface":
            cmd[2] -= c["buoyancy_accel"]
        if domain == "ground":
            # The drive compensates the slope it measures through its own pitch.
            grade = (mission.terrain(p_est[0] + .05, p_est[1]) - mission.terrain(p_est[0] - .05, p_est[1])) / .1
            cmd[0] += G * math.sin(math.atan(grade))
        # The controller maps world commands to the body with its own (biased) heading.
        horiz = rotate(cmd[:2], -yaw_err)
        saturated = False
        if hover_capable:
            fmax = twr * G * degrade * trim_share
            fz = G + cmd[2]
            fh = math.hypot(*horiz)
            if fz > fmax:
                fz, saturated = fmax, True
            fz = max(0., fz)
            room = math.sqrt(max(0., fmax * fmax - fz * fz))
            tilt_room = fz * math.tan(math.radians(min(45., tilt_limit + 10.)))
            limit = min(room, tilt_room)
            if fh > limit:
                horiz = [x * limit / fh for x in horiz]
                saturated = True
            # Throttle (and the current the magnetometer sees) is measured against the thrust still available.
            throttle = min(1., math.hypot(fz, math.hypot(*horiz)) / max(fmax, 1e-9))
            applied = [horiz[0], horiz[1], fz - G]
        else:
            ah = accel_h * degrade * trim_share
            fh = math.hypot(*horiz)
            if fh > ah:
                horiz = [x * ah / fh for x in horiz]
                saturated = True
            az = 0.
            if domain in ("subsurface", "air"):
                az = cmd[2]
                limit_z = accel_z * degrade
                if abs(az) > limit_z:
                    az, saturated = math.copysign(limit_z, az), True
            throttle = min(1., max(fh / max(ah, 1e-9), abs(az) / max(accel_z, 1e-9)))
            applied = [horiz[0], horiz[1], az]
        stats["saturated"] += saturated
        stats["steps"] += 1
        # Heading: magnetometer bias follows throttle (current draw) plus any injected EMI spike.
        mag_bias = c["mag_bias_deg"] * min(1., throttle / THROTTLE_REF) + spike
        mag_err = mag_bias + MAG_SIGMA_DEG * noise[0]
        innovation = wrap(mag_err - yaw_err)
        peaks["mag"] = max(peaks["mag"], abs(innovation) / math.hypot(MAG_SIGMA_DEG, 1.))
        yaw_err += .002 * noise[1] * h + innovation * min(1., h / MAG_TAU_S)
        yaw_true = wrap(yaw_ref - yaw_err)
        yaw_rate = 0. if yaw_true_prev is None else wrap(yaw_true - yaw_true_prev) / h
        yaw_true_prev = yaw_true
        max_heading = max(max_heading, abs(yaw_err))
        # Attitude loop: trim torque from the CoG offset, gusts, saturation and (underwater) metacentric stiffness.
        stiffness, gain = 0., 6.
        if domain == "subsurface" and c["metacentric_m"] is not None:
            stiffness = max(-MAX_STIFFNESS, min(MAX_STIFFNESS, GM_STIFFNESS * c["metacentric_m"]))
            gain = 1.
        elif domain in ("ground", "surface"):
            stiffness = 25.
        if hover_capable:
            # Attitude headroom is what the most loaded rotor has left above hover.
            headroom = 1. - 1. / max(1e-6, twr * degrade * trim_share)
            authority = 60. * max(.05, min(1., headroom / .5))
        else:
            authority = (60. if domain == "air" else 25.) * degrade * trim_share
        trim = 3. * cog_ratio * (2.5 if domain == "air" else 1.)
        for i in range(2):
            if domain == "air" and p[2] <= 0. and applied[2] <= 0.:
                attitude[i] = rate[i] = 0.
                continue
            disturbance = trim * (1 if i == 0 else .5) + 6. * noise[2 + i] + (20. if saturated else 0.) * noise[4 + i]
            control = max(-authority, min(authority, -gain * attitude[i] - 4. * rate[i]))
            accel = -stiffness * attitude[i] - .8 * rate[i] + control + disturbance
            rate[i] += accel * h
            attitude[i] = max(-90., min(90., attitude[i] + rate[i] * h))
        # Physics: lagged actuators, drag, gusts / current, slope gravity, buoyancy and tilt coupling.
        for i in range(3):
            act[i] += (applied[i] - act[i]) * min(1., h / model["tau"])
            gust[i] += -gust[i] * h / 3. + model["gust"] * math.sqrt(h) * noise[6 + i]
        a_true = [act[i] - model["drag"] * v[i] + gust[i] for i in range(3)]
        airborne = domain != "air" or p[2] > 0. or applied[2] > 0.
        if domain == "air" and airborne:
            side = [-math.sin(math.radians(yaw_true)), math.cos(math.radians(yaw_true))]
            lean = G * math.sin(math.radians(attitude[0])) * .15
            a_true[0] += side[0] * lean
            a_true[1] += side[1] * lean
        if domain == "ground":
            slope = (mission.terrain(p[0] + .05, p[1]) - mission.terrain(p[0] - .05, p[1])) / .1
            a_true[0] -= G * math.sin(math.atan(slope))
        if domain == "subsurface":
            a_true[2] += c["buoyancy_accel"]
        for i in range(3):
            v[i] = max(-max_speed, min(max_speed, v[i] + a_true[i] * h))
            p[i] += v[i] * h
        if domain == "air" and p[2] <= 0:
            # On the ground the skids hold the vehicle until the thrust exceeds its weight.
            p[2], v[2] = 0., max(0., v[2])
            if not airborne:
                v[0] = v[1] = 0.
        if domain == "subsurface" and p[2] > 0:
            p[2], v[2] = 0., min(0., v[2])
        if domain == "subsurface" and p[2] < seabed:
            p[2], v[2] = seabed, max(0., v[2])
        if domain in ("ground", "surface"):
            p[2], v[2] = mission.terrain(p[0], p[1]), 0.
        # IMU prediction with the estimate's heading; vibration adds noise and a clipping rectification bias.
        sigma_a = .08 + CLIP_NOISE * vibration
        meas = rotate(a_true[:2], yaw_err)
        meas_z = a_true[2] + accel_bias[2] + sigma_a * noise[11] - CLIP_BIAS * vibration
        q = (.08 * 2) ** 2 + .05
        for i in range(2):
            est[i].predict(meas[i] + accel_bias[i] + sigma_a * noise[9 + i], h, q)
        est[2].predict(meas_z, h, q)
        if vibration and episodes.rise("vibe", True):
            stats["clip_events"] += 1
            target = next((f["target"] for f in active(faults, "imu_vibration_clipping", t)), vehicle_part)
            emit("VIBRATION_CLIPPING", target, "IMU vibration clipping",
                 f"Accelerometers saturating: {CLIP_NOISE * vibration:.1f} m/s^2 vibration noise and "
                 f"{CLIP_BIAS * vibration:.2f} m/s^2 "
                 "rectified vertical bias.", "Soft-mount the flight controller and balance the propellers.", "error")
        elif not vibration:
            episodes.rise("vibe", False)
        tick = lambda period: step % max(1, int(round(period / h))) == 0  # noqa: E731
        # Vertical references: barometer, depth gauge or known terrain / waterline.
        if (sensors["baro"] or sensors["depth"] or domain in ("ground", "surface")) and tick(ODOM_PERIOD_S):
            est[2].update_p(p[2] + model["sigma_z"] * noise[12], model["sigma_z"] ** 2)
        # State constraints, applied by projection: a ground or surface hull rides on the known terrain / waterline,
        # an underwater hull cannot rise above the waterline and an aircraft cannot sink below its home field.
        if domain in ("ground", "surface"):
            est[2].p, est[2].v = mission.terrain(est[0].p, est[1].p), 0.
        elif domain == "subsurface" and est[2].p > 0.:
            est[2].p, est[2].v = 0., min(0., est[2].v)
        elif domain == "air" and est[2].p < 0.:
            # The figure-8 is flown over the flat home field: the vehicle cannot be below the ground it left.
            est[2].p, est[2].v = 0., max(0., est[2].v)
        # GNSS fixes (surface only for underwater hulls).
        surfaced = domain != "subsurface" or p[2] > -GNSS_DEPTH_M
        gnss_state = "ok"
        if sensors["gnss"] and tick(GNSS_PERIOD_S):
            sigma = .6 * c["hdop"]
            for i in range(2):
                multipath[i] += -multipath[i] * GNSS_PERIOD_S / 20. + c["multipath_m"] * math.sqrt(
                    2 * GNSS_PERIOD_S / 20.) * noise[13 + i]
            if gnss_lost or not surfaced:
                # Below the surface the antenna is expected to be dark; only a dropout fault is a loss of signal.
                gnss_state = "silent" if gnss_lost else "submerged"
            else:
                arm_true = rotate(c["lever_true"][:2], yaw_true)
                arm_cfg = rotate(c["lever_cfg"][:2], yaw_true + yaw_err)
                omega = math.radians(yaw_rate)
                z_pos = [p[i] + arm_true[i] + multipath[i] + sigma * noise[15 + i] for i in range(2)]
                z_vel = [v[0] - omega * arm_true[1] + .1 * noise[17], v[1] + omega * arm_true[0] + .1 * noise[18]]
                exp_off = arm_cfg
                exp_vel = [-omega * arm_cfg[1], omega * arm_cfg[0]]
                pos_meas = [z_pos[i] - exp_off[i] for i in range(2)]
                vel_meas = [z_vel[i] - exp_vel[i] for i in range(2)]
                rp, rv = sigma * sigma + c["multipath_m"] ** 2, .1 ** 2 + .05
                ratio = max(max(abs(est[i].ratio_p(pos_meas[i], rp)) for i in range(2)),
                            max(abs(est[i].ratio_v(vel_meas[i], rv)) for i in range(2)))
                peaks["gnss"] = max(peaks["gnss"], ratio)
                if ratio > GATE:
                    stats["rejections"] += 1
                    gnss_state = "warn"
                    reject_since = t if reject_since is None else reject_since
                    if t - reject_since >= RESET_S:
                        for i in range(2):
                            est[i].reset(pos_meas[i], vel_meas[i], rp)
                        stats["resets"] += 1
                        reject_since = None
                else:
                    reject_since = None
                    for i in range(2):
                        est[i].update_p(pos_meas[i], rp)
                        est[i].update_v(vel_meas[i], rv)
        elif sensors["gnss"] and (gnss_lost or not surfaced):
            gnss_state = "silent" if gnss_lost else "submerged"
        if sensors["gnss"] and episodes.rise("gnss", gnss_state == "warn"):
            emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS innovation rejected",
                 f"Position / velocity innovation {peaks['gnss']:.1f} sigma exceeds the {GATE:g} sigma gate; the "
                 "estimator is coasting on the IMU.",
                 "Check the antenna lever arm, its units and the sky view.", "error")
        if episodes.rise("gnss_fault", bool(active(faults, "gnss_dropout", t))) and c["gnss"]:
            emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS dropout",
                 "Injected GNSS outage: fixes are lost and the estimate dead-reckons.",
                 "Inspect the antenna cable, its sky view and interference sources.", "warn")
        # Body-frame velocity aids: wheel odometry (ground) and DVL bottom lock (underwater).
        if (sensors["odom"] or sensors["dvl"]) and tick(ODOM_PERIOD_S):
            if sensors["dvl"] and dvl_lost:
                pass
            else:
                sigma_v = .05 if sensors["odom"] else .02
                body = rotate(v[:2], -yaw_true)
                world = rotate(body, yaw_true + yaw_err)
                for i in range(2):
                    z = world[i] + sigma_v * noise[19 + i]
                    peaks["velocity"] = max(peaks["velocity"], abs(est[i].ratio_v(z, sigma_v ** 2)))
                    est[i].update_v(z, sigma_v ** 2)
        if sensors["dvl"] and episodes.rise("dvl", dvl_lost and bool(active(faults, "dvl_bottom_lock_loss", t))):
            emit("SENSOR_BLIND_ZONE", c["dvl"]["part_id"], "DVL bottom lock lost",
                 "Injected bottom-lock loss: the DVL returns no velocity and the estimate dead-reckons.",
                 "Check the DVL altitude above the seabed and its beam clearance.", "warn")
        if sensors["usbl"] and tick(USBL_PERIOD_S) and p[2] < -GNSS_DEPTH_M:
            sigma_u = .3 + .01 * math.hypot(p[0] - mission.start[0], p[1] - mission.start[1])
            for i in range(2):
                z = p[i] + sigma_u * noise[21 + i]
                ratio = abs(est[i].ratio_p(z, sigma_u ** 2))
                peaks["usbl"] = max(peaks["usbl"], ratio)
                if ratio <= GATE:
                    est[i].update_p(z, sigma_u ** 2)
        if sensors["slam"] and tick(SLAM_PERIOD_S):
            blind = sum(s["width_deg"] for s in sectors) / 360.
            sigma_s = .08 / max(.15, 1. - blind)
            for i in range(2):
                est[i].update_p(p[i] + sigma_s * noise[23 - i], sigma_s ** 2)
        # LiDAR obstacle range: obstacles inside a blind sector go unseen.
        blind_now = False
        if c["scanner"] is not None and sectors:
            for k, obstacle in enumerate(world_obstacles):
                dx, dy = obstacle[0] - p[0], obstacle[1] - p[1]
                distance = math.hypot(dx, dy)
                bearing = wrap(math.degrees(math.atan2(dy, dx)) - yaw_true)
                hidden = distance <= model["detect_m"] and in_sector(bearing, sectors)
                blind_now |= hidden
                if episodes.rise(("obstacle", k), hidden):
                    stats["blind_encounters"] += 1
                    width = max(s["width_deg"] for s in sectors if abs(wrap(bearing - s["center_deg"])) <= s["width_deg"] / 2)
                    emit("SENSOR_BLIND_ZONE", c["scanner"]["part_id"], "Obstacle inside LiDAR blind sector",
                         f"Obstacle {k + 1} at {distance:.1f} m, bearing {bearing:.0f} deg, is inside a {width:.0f} deg "
                         "blind sector and is not ranged.",
                         "Raise the LiDAR above, or move the occluding part out of, its 360-degree scan ring.",
                         "warn", obstacle)
        if episodes.rise("compass", abs(yaw_err) >= 5.):
            pid = c["compass"]["part_id"] if c["compass"] else vehicle_part
            emit("COMPASS_INTERFERENCE", pid, "Compass magnetic interference",
                 f"Heading estimate {abs(yaw_err):.1f} deg off (magnetometer bias {mag_bias:.1f} deg at throttle "
                 f"{throttle:.2f}); commands are rotated, the track spirals (toilet-bowl).",
                 "Move the compass or GNSS mast at least 125 mm from battery, ESC and power leads, then recalibrate.",
                 "error" if abs(yaw_err) >= 15. else "warn")
        else:
            episodes.rise("compass", False)
        # Metrics and frames at the frame rate.
        if step % steps_per_frame:
            continue
        p_est = [a.p for a in est]
        err = math.dist(p, ref_p)
        errors.append(err)
        est_errors.append(math.dist(p, p_est))
        vertical_errors.append(abs(p[2] - ref_p[2]))
        ref_tilt = [math.degrees(math.atan2(ref_a[1], G)), math.degrees(math.atan2(ref_a[0], G))] \
            if domain == "air" else [0., 0.]
        att_err = max(abs(attitude[0]), abs(attitude[1]), abs(yaw_err))
        attitude_errors.append(att_err)
        roll = ref_tilt[0] + attitude[0]
        pitch = -ref_tilt[1] + attitude[1]
        statuses = dict(statuses_ok)
        if c["gnss"]:
            statuses[c["gnss"]["part_id"]] = gnss_state if sensors["gnss"] and gnss_state != "submerged" else "ok"
        if c["compass"] and abs(yaw_err) >= 5.:
            statuses[c["compass"]["part_id"]] = "error" if abs(yaw_err) >= 15. else "warn"
        if vibration and c["imu"]:
            statuses[c["imu"]["part_id"]] = "error"
        if blind_now and c["scanner"]:
            statuses[c["scanner"]["part_id"]] = "warn"
        if c["dvl"] and sensors["dvl"] and dvl_lost:
            statuses[c["dvl"]["part_id"]] = "silent"
        f = frame(round(t, 6), [round(x, 4) for x in p], [round(x, 4) for x in ref_p],
                  real_rpy_deg=[round(roll, 3), round(pitch, 3), round(yaw_true, 3)],
                  ghost_rpy_deg=[round(ref_tilt[0], 3), round(-ref_tilt[1], 3), round(yaw_ref, 3)],
                  uncertainty_m=round(math.sqrt(est[0].P[0] + est[1].P[0]), 4),
                  signal_state="degraded" if gnss_state in ("silent", "warn") or (sensors["dvl"] and dvl_lost) else "ok",
                  part_statuses=statuses)
        reasons, contact = cage_reasons(f, prev_frame, cage)
        if max(abs(attitude[0] + ref_tilt[0]), abs(attitude[1] - ref_tilt[1])) > tilt_limit:
            reasons.append("observed tilt limit")
        f["guard_blocked"] = bool(reasons)
        if reasons and not (prev_frame and prev_frame["guard_blocked"]):
            stats["breaches"] += 1
            pose = dict(t_s=f["t_s"], real_xyz_m=f["real_xyz_m"])
            if sum(e["kind"] == "SAFETY_CAGE_BLOCK" for e in events) < EVENT_CAP:
                event(events, pose, "SAFETY_CAGE_BLOCK", vehicle_part, "Safety cage block",
                      ", ".join(reasons) + f" (tracking error {err:.2f} m).",
                      "Fix the rig flaw behind the divergence before flying this mission.", "error", contact)
        if f["guard_blocked"]:
            statuses[vehicle_part] = "error"
            stats["breach_s"] += dt_s
        frames.append(f)
        prev_frame = f
        p_w_leg = elec["avionics_load_w"] + nom_prop_w_leg * (0.2 + 1.1 * (throttle ** 1.3))
        v_term_leg = max(0.4 * v_nom_leg, v_nom_leg - (p_w_leg / max(1.0, v_nom_leg)) * r_ohm_leg)
        if step > 0:
            soc_leg = max(0.0, soc_leg - (p_w_leg * (dt_s / 3600.0) / max(1.0, cap_wh_leg)) * 100.0)
        min_voltage_leg = min(min_voltage_leg, v_term_leg)
        max_sag_pct_leg = max(max_sag_pct_leg, max(0.0, 100.0 * (v_nom_leg - v_term_leg) / max(1e-6, v_nom_leg)))
        min_soc_leg = min(min_soc_leg, soc_leg)
        trace["t_s"].append(f["t_s"])
        trace["roll_deg"].append(f["real_rpy_deg"][0])
        trace["pitch_deg"].append(f["real_rpy_deg"][1])
        trace["yaw_deg"].append(f["real_rpy_deg"][2])
        trace["roll_ref_deg"].append(f["ghost_rpy_deg"][0])
        trace["pitch_ref_deg"].append(f["ghost_rpy_deg"][1])
        trace["yaw_ref_deg"].append(f["ghost_rpy_deg"][2])
        trace["max_actuator_pct"].append(round(min(100.0, 100.0 * throttle), 2))
        trace["voltage_v"].append(round(v_term_leg, 3))
        f['act'] = dict(u_norm=[throttle] * alloc_info['actuator_count'], sat_pct=100. if saturated else 0.,
                        ceiling_flags=[saturated] * alloc_info['actuator_count'], yaw_scale=1., rw_momentum_nms=[0.]*3,
                        bus_v=v_term_leg, bus_a=p_w_leg/max(1., v_nom_leg))
        f['vib'] = dict(rms_mps2=CLIP_NOISE*vibration, dom_freq_hz=0., bands_mps2=[0., 0., CLIP_NOISE*vibration],
                        phase_lag_deg=0., imu_clip_pct=100. if vibration else 0.)
        trace["soc_pct"].append(round(soc_leg, 2))
        trace["rw_momentum_pct"].append(0.0)
        records.append(dict(platform_id=rig["rig_id"], source="sitl_estimator", node_id="sitl",
                            observed_at_us=int(round(t * 1e6)),
                            **dict(zip(("lat_deg", "lon_deg", "alt_m"),
                                       geodetic(p_est[:2] + [armed_height] if step == 0 else p_est)))))
    att_rms_leg = math.sqrt(sum(e * e for e in attitude_errors) / max(1, len(attitude_errors)))
    return dict(mission=mission, couplings=c, frames=frames, events=events, records=records, stats=stats,
                errors=errors, est_errors=est_errors, attitude_errors=attitude_errors, vertical_errors=vertical_errors,
                peaks=peaks, max_heading=max_heading, cage=cage, notes=notes, faults=applicable,
                tolerance=TOLERANCE_FACTOR * cage["max_divergence_m"], domain=domain, obstacles=world_obstacles,
                sensors=sensors, physics_fidelity=PHYSICS_FIDELITY_LEGACY,
                model_assumptions=model_assumptions_for(domain, PHYSICS_FIDELITY_LEGACY),
                inertia=inertia_info, control_allocation=alloc_info, telemetry_trace=trace,
                extra_metrics=dict(attitude_rms_deg=round(att_rms_leg, 3), attitude_oscillation_hz=0.0,
                                   min_voltage_v=round(min_voltage_leg, 3),
                                   max_voltage_sag_pct=round(max_sag_pct_leg, 2),
                                   min_soc_pct=round(min_soc_leg, 2), final_soc_pct=round(soc_leg, 2),
                                   max_rw_momentum_pct=0.0))


# ------------------------------------------------------------------------------------------- scoring

def score(sim, drc):
    stats = sim["stats"]
    errors = sim["errors"]
    rms = math.sqrt(sum(e * e for e in errors) / len(errors))
    worst = max(errors)
    attitude = max(sim["attitude_errors"])
    saturation = 100. * stats["saturated"] / max(1, stats["steps"])
    cage = sim["cage"]
    tol = sim["tolerance"]
    drc_errors = drc["summary"]["error_count"]
    drc_warns = drc["summary"]["warn_count"]
    diagnosed = [e for e in sim["events"] if e["severity"] in ("warn", "error")]
    penalties = dict(
        tracking_rms=35. * min(1., rms / (2 * tol)),
        tracking_max=15. * min(1., worst / (4 * tol)),
        attitude=10. * min(1., attitude / max(cage["max_tilt_deg"], 1.)),
        # Each breach onset and every second spent outside the cage count, so a vehicle that leaves the cage and
        # stays out does not score better than one that leaves it twice and recovers.
        cage_breaches=min(25., 12.5 * stats["breaches"] + 1.25 * stats["breach_s"]),
        saturation=10. * min(1., saturation / 20.),
        diagnosed_events=min(15., 2.5 * len(diagnosed)),
        drc=min(15., 5. * drc_errors + 1. * drc_warns),
    )
    extra = sim.get("extra_metrics") or {}
    closed_loop = (stats["breaches"] == 0 and rms <= tol and worst <= cage["max_divergence_m"]
                   and attitude <= cage["max_tilt_deg"] and saturation <= 10.)
    if sim.get("physics_fidelity") == PHYSICS_FIDELITY_6DOF:
        osc_hz = extra.get("attitude_oscillation_hz", 0.0)
        att_rms = extra.get("attitude_rms_deg", 0.0)
        rw_pct = extra.get("max_rw_momentum_pct", 0.0)
        min_soc = extra.get("min_soc_pct", 100.0)
        sag_pct = extra.get("max_voltage_sag_pct", 0.0)
        if osc_hz >= 1.5 and att_rms >= 2.5:
            penalties["attitude"] = min(25., penalties["attitude"] + 15. * min(1., att_rms / 10.))
            closed_loop = False
        if rw_pct >= 95.0 or stats.get("rw_sat_events", 0) > 0:
            penalties["saturation"] = min(20., penalties["saturation"] + 15. * min(1., max(0., rw_pct - 75.) / 25.))
            closed_loop = False
        if min_soc < 25.0 or sag_pct >= 28.0 or stats.get("brownout_events", 0) > 0:
            penalties["saturation"] = min(25., penalties["saturation"] + 12.)
            closed_loop = False
        if sim["domain"] == "space":
            point_lim = min(max(cage["max_tilt_deg"], 1.0), 15.0)
            if att_rms > 5.0 or attitude > point_lim:
                penalties["attitude"] = min(25., max(penalties["attitude"], 18. * min(1., attitude / point_lim)))
                closed_loop = False
    value = round(max(0., 100. - sum(penalties.values())), 1)
    metrics = dict(rms_position_error_m=round(rms, 4), max_position_error_m=round(worst, 4),
                   max_attitude_error_deg=round(attitude, 3),
                   attitude_rms_deg=extra.get("attitude_rms_deg", 0.0),
                   attitude_oscillation_hz=extra.get("attitude_oscillation_hz", 0.0),
                   ekf_innovation_peak=round(max(sim["peaks"].values()), 3),
                   safety_cage_breaches=stats["breaches"], motor_saturation_pct=round(saturation, 2),
                   safety_cage_breach_s=round(stats["breach_s"], 3),
                   rms_estimation_error_m=round(math.sqrt(sum(e * e for e in sim["est_errors"]) / len(errors)), 4),
                   max_vertical_error_m=round(max(sim["vertical_errors"]), 4),
                   max_heading_error_deg=round(sim["max_heading"], 3),
                   min_voltage_v=extra.get("min_voltage_v", 0.0),
                   max_voltage_sag_pct=extra.get("max_voltage_sag_pct", 0.0),
                   min_soc_pct=extra.get("min_soc_pct", 100.0),
                   max_rw_momentum_pct=extra.get("max_rw_momentum_pct", 0.0),
                   gnss_rejections=stats["rejections"], ekf_resets=stats["resets"],
                   blind_obstacle_encounters=stats["blind_encounters"], events_omitted=stats["events_omitted"],
                   innovation_peaks={k: round(v, 3) for k, v in sim["peaks"].items()})
    return value, closed_loop, drc_errors == 0, metrics, {k: round(v, 2) for k, v in penalties.items()}


def observation_check(records, sim, rig, definitions):
    """Read the JSONL back through the offline log inspector (and Studio replay for built-in parts)."""
    text = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)
    data = text.encode()
    report = inspect_log(data, "sitl-observations.jsonl", paired=False)
    points = report["positions"]
    origin = points[0][1:] if points else None
    first_est = None
    worst = 0.
    by_time = {round(r["observed_at_us"] / 1e6, 6): r for r in records}
    for t, *lla in points:
        r = by_time.get(round(t, 6))
        if r is None:
            continue
        local = project(origin, lla)
        here = project(GEO_ORIGIN, (r["lat_deg"], r["lon_deg"], r["alt_m"]))
        if first_est is None:
            first_est = project(GEO_ORIGIN, (records[0]["lat_deg"], records[0]["lon_deg"], records[0]["alt_m"]))
        expected = [a - b for a, b in zip(here, first_est)]
        worst = max(worst, math.dist(local, expected))
    out = dict(format=report["detected_format"], records=len(records), decoded_positions=len(points),
               duration_s=report["summary"]["duration_s"], max_reprojection_error_m=round(worst, 6),
               anomalies=len(report["anomalies"]), egress_bytes=0)
    builtin = catalog()
    if all(p["kind"] in builtin["part_defs"] for p in rig["parts"]) and rig["chassis"] in builtin["chassis_defs"]:
        from .studio_replay import log_run
        replay = log_run(data, "sitl-observations.jsonl", deepcopy(rig))
        out["studio_replay"] = dict(verdict=replay["verdict"], frames=len(replay["frames"]),
                                    source=replay["source"], comparison_mode=replay["comparison"]["mode"])
    return text, out


def run_id(rig, duration_s, dt_s, faults, seed, *, physics_fidelity=PHYSICS_FIDELITY_LEGACY, control_gains=None):
    payload = dict(rig=rig["rig_id"], parts=rig["parts"], chassis=rig["chassis"],
                   span=rig.get("chassis_span_m"), safety_cage=rig.get("safety_cage"),
                   environment={k: rig[k] for k in RIG_OPTIONAL if k in rig},
                   duration=duration_s, dt=dt_s, faults=faults, seed=seed)
    if physics_fidelity != PHYSICS_FIDELITY_LEGACY or control_gains is not None:
        payload["physics_fidelity"] = physics_fidelity
        payload["control_gains"] = control_gains
    basis = json.dumps(payload, sort_keys=True)
    return "sitl-" + sha256(basis.encode()).hexdigest()[:24]


def run_sitl_verification(rig_or_params, *, duration_s: float = 60.0, dt_s: float = 0.1,
                          faults: list[dict] | None = None, seed: int = 42, asset_catalog: dict | None = None,
                          baseline_params: str | None = None, physics_mode: str = "auto",
                          control_gains: dict | None = None) -> dict:
    """Fly the domain mission closed-loop with DRC-coupled physics and return a deterministic scorecard."""
    duration_s = check_number(duration_s, "duration_s", .5, 3600)
    dt_s = check_number(dt_s, "dt_s", .01, 1.)
    if duration_s / dt_s > 20000:
        raise ValueError("duration_s / dt_s exceeds 20000 frames")
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")
    if physics_mode not in PHYSICS_MODES:
        raise ValueError("physics_mode must be one of " + ", ".join(PHYSICS_MODES))
    checked_gains = check_control_gains(control_gains)
    faults = check_faults(faults, duration_s)
    rig, sim_rig, drc, audit, definitions, input_kind, param_text, has_rig_gains = load_rig(
        rig_or_params, asset_catalog, baseline_params
    )
    if checked_gains is not None:
        sim_rig["control_gains"] = checked_gains
    domain = definitions["chassis_defs"][rig["chassis"]]["domain"]
    use_6dof = (
        physics_mode == "rigid_body_6dof"
        or (physics_mode == "auto" and (
            domain == "space"
            or (rig['budget']['total_mass_g'] > 0 and analyze_control_allocation(sim_rig, definitions)['actuator_count'] > 0)
            or checked_gains is not None
            or has_rig_gains
            or has_rate_pid_params(param_text)
        ))
    )
    if not use_6dof and domain == "space":
        raise ValueError("point_mass_legacy does not support the space domain; use rigid_body_6dof or auto")
    if use_6dof:
        sim = simulate_6dof_screening(
            sim_rig, drc, audit, definitions,
            duration_s=duration_s, dt_s=dt_s, faults=deepcopy(faults), seed=seed, param_text=param_text,
            mission_factory=Mission, couplings_fn=couplings, axis_cls=Axis,
            obstacles_fn=obstacles, episodes_cls=Episodes, domain_models=DOMAIN,
        )
    else:
        sim = simulate(rig, drc, audit, definitions, duration_s=duration_s, dt_s=dt_s,
                       faults=deepcopy(faults), seed=seed, sim_rig=sim_rig)
    value, closed_loop, drc_ok, metrics, penalties = score(sim, drc)
    passed = closed_loop and drc_ok and value >= 70.
    identifier = run_id(sim_rig, duration_s, dt_s, faults, seed,
                        physics_fidelity=sim["physics_fidelity"], control_gains=sim_rig.get("control_gains"))
    comparison = recording_comparison(
        "command_vs_estimate", reference_label="SITL Physics Truth", secondary_label="Mission Reference",
        basis_note=("Deterministic headless SITL: the primary track is the simulated vehicle, the secondary track is "
                    "the mission reference it was commanded to follow."))
    headline = (f"{MISSIONS[sim['domain']]}: RMS tracking error {metrics['rms_position_error_m']:.2f} m, "
                f"{metrics['safety_cage_breaches']} cage breach(es), score {value:g}/100.")
    run = make_run(f"SITL · {rig['name']}"[:200], deepcopy(rig), sim["frames"], deepcopy(sim["events"]),
                   source="agent_sim", headline=headline, run_id=identifier, created=0, comparison=comparison,
                   asset_catalog=definitions, verdict=None if passed else "ISSUES_FOUND")
    jsonl, check = observation_check(sim["records"], sim, rig, definitions)
    events = [dict(e) for e in sim["events"]]
    faults_out = [{k: f[k] for k in ("kind", "start_s", "end_s", "severity", "part_id", "azimuth_deg", "target",
                                      "applicable", "remaining_authority_share", "remaining_thrust_to_weight")
                   if k in f} for f in sim["faults"]]
    mission = sim["mission"]
    mission_info = dict(name=MISSIONS[sim["domain"]], speed_mps=round(mission.speed, 3),
                        duration_s=duration_s, dt_s=dt_s, seed=seed,
                        tolerance_m=round(sim["tolerance"], 4),
                        obstacles_xyz_m=[[round(v, 3) for v in o] for o in sim["obstacles"]])
    if sim.get("orbital"):
        mission_info.update(sim["orbital"])
    return dict(schema=SCHEMA, run_id=identifier, passed=passed, score_0_100=value, domain=sim["domain"],
                chassis=rig["chassis"], rig_id=rig["rig_id"], revision_num=rig.get("revision_num", 1),
                input_kind=input_kind, physics_fidelity=sim["physics_fidelity"],
                model_assumptions=sim["model_assumptions"], inertia=sim["inertia"],
                control_allocation=sim["control_allocation"], telemetry_trace=sim["telemetry_trace"],
                mission=mission_info,
                closed_loop_passed=closed_loop, drc_passed=drc_ok, metrics=metrics, penalties=penalties,
                drc=dict(passed=drc["passed"], codes=sorted({v["code"] for v in drc["violations"]}),
                         error_count=drc["summary"]["error_count"], warn_count=drc["summary"]["warn_count"]),
                couplings=sim["couplings"]["applied"], sensors=sim["sensors"], faults=faults_out,
                diagnosed_events=events, event_counts={k: sum(e["kind"] == k for e in events) for k in EVENT_KINDS},
                notes=sim["notes"], run=run, observations_jsonl=jsonl, observation_check=check, egress_bytes=0,
                authority_note=("Simulation evidence only. It does not approve a parameter write, a reboot, a flight "
                                "or the human bench sign-off."))


def summary(card):
    return {k: card[k] for k in ("run_id", "passed", "score_0_100", "domain", "chassis", "rig_id", "revision_num",
                                 "physics_fidelity", "metrics", "drc", "couplings", "event_counts",
                                 "closed_loop_passed")}


def compare_sitl_revisions(rig_before, rig_after, *, duration_s: float = 60.0, faults: list[dict] | None = None,
                           seed: int = 42, dt_s: float = 0.1, asset_catalog: dict | None = None,
                           physics_mode: str = "auto", control_gains: dict | None = None) -> dict:
    """Fly the identical mission and fault profile on Rev N and Rev N+1 and report the quantitative change."""
    before = run_sitl_verification(rig_before, duration_s=duration_s, dt_s=dt_s, faults=faults, seed=seed,
                                   asset_catalog=asset_catalog, physics_mode=physics_mode,
                                   control_gains=control_gains)
    after = run_sitl_verification(rig_after, duration_s=duration_s, dt_s=dt_s, faults=faults, seed=seed,
                                  asset_catalog=asset_catalog, physics_mode=physics_mode,
                                  control_gains=control_gains)
    delta = round(after["score_0_100"] - before["score_0_100"], 1)
    rms_before = before["metrics"]["rms_position_error_m"]
    rms_after = after["metrics"]["rms_position_error_m"]
    reduction = round(100. * (rms_before - rms_after) / rms_before, 2) if rms_before > 0 else 0.
    att_before = before["metrics"]["attitude_rms_deg"]
    att_after = after["metrics"]["attitude_rms_deg"]
    att_reduction = round(100. * (att_before - att_after) / att_before, 2) if att_before > 1e-6 else 0.
    max_att_delta = round(after["metrics"]["max_attitude_error_deg"] - before["metrics"]["max_attitude_error_deg"], 3)
    old, new = set(before["drc"]["codes"]), set(after["drc"]["codes"])
    # A flip of the pass result decides. Otherwise the score must move by 2 points and the tracking / attitude error
    # must not contradict it, so a saturated score cannot call a worse flight better.
    att_fix_ok = (after["physics_fidelity"] == PHYSICS_FIDELITY_6DOF
                  and att_reduction >= 15. and rms_after <= after["mission"]["tolerance_m"])
    if after["passed"] and not before["passed"]:
        verdict, basis = "IMPROVED", "Rev N+1 passes and Rev N does not."
    elif before["passed"] and not after["passed"]:
        verdict, basis = "REGRESSED", "Rev N passes and Rev N+1 does not."
    elif delta >= 2. and (reduction >= -5. or att_fix_ok):
        verdict = "IMPROVED"
        basis = ("Score up by at least 2 points with reduced 6-DoF attitude RMS error."
                 if reduction < -5. else "Score up by at least 2 points without a worse RMS tracking error.")
    elif delta <= -2. and (reduction <= 5. or (after["physics_fidelity"] == PHYSICS_FIDELITY_6DOF and att_reduction <= -15.)):
        verdict, basis = "REGRESSED", "Score down by at least 2 points without a better RMS tracking error."
    elif abs(delta) >= 2.:
        verdict, basis = "UNCHANGED", "Score and RMS tracking error disagree; inspect both runs."
    else:
        verdict, basis = "UNCHANGED", "Score within 2 points."
    events = {k: after["event_counts"][k] - before["event_counts"][k] for k in EVENT_KINDS}
    return dict(schema=COMPARE_SCHEMA, verdict=verdict, verdict_basis=basis,
                physics_fidelity=after["physics_fidelity"], score_delta=delta,
                rms_error_reduction_pct=reduction, attitude_rms_reduction_pct=att_reduction,
                max_attitude_error_delta_deg=max_att_delta,
                resolved_drc_codes=sorted(old - new), introduced_drc_codes=sorted(new - old),
                event_count_delta=events, before=summary(before), after=summary(after),
                identical_profile=dict(duration_s=duration_s, dt_s=dt_s, seed=seed, faults=faults or []),
                egress_bytes=0)
