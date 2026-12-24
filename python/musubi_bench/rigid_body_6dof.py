"""Lightweight 6-DoF rigid-body inertia, control-allocation mixer and closed-loop attitude/orbital screening.

Offline, deterministic and strictly read-only (egress=0): pure Python standard library only. This module extends
point-mass trajectory verification with physical 3x3 rigid-body inertia tensors, actuator effectiveness matrices
around the composite center of gravity, cascaded angle/rate PID dynamics with motor/wheel lag, dynamic battery
terminal voltage sag, and LEO LVLH spacecraft attitude/momentum/eclipse screening.
"""

from __future__ import annotations

from copy import deepcopy
import math
import random
import re

from .catalog_loader import rotation_rows
from .drc import is_360_scanner, is_external_compass, is_fc_or_imu, is_gnss_or_sky_sensor
from .spatial import cage_reasons, event, frame, orbit_altitude_km

G = 9.80665
EARTH_RADIUS_M = 6378137.0
EARTH_MU_M3_S2 = 3.986004418e14
GEO_ORIGIN = (36.0, 140.0, 0.0)

PHYSICS_FIDELITY_6DOF = "rigid_body_6dof_screening_v1"
PHYSICS_FIDELITY_LEGACY = "coupled_point_mass_v1"

STEP_6DOF_S = 0.01
YAW_DRAG_COEFF_M = 0.025
RANK_TOL = 1e-5

DEFAULT_RW_MAX_TORQUE_NM = 0.002
DEFAULT_RW_MAX_MOMENTUM_NMS = 0.030
DEFAULT_MTQ_MAX_TORQUE_NM = 0.00015
DEFAULT_THRUSTER_FORCE_N = 0.10
DEFAULT_ORBIT_ALT_KM = 550.0
DEFAULT_ECLIPSE_FRACTION = 0.36
DEFAULT_INITIAL_SOC_PCT = 78.0
SPACE_SOC_BROWNOUT_PCT = 25.0

DOMAIN_MAX_SPEED_MPS = dict(air=60.0, ground=60.0, surface=60.0, subsurface=60.0, space=8500.0)

# Explicit PX4 and ArduPilot attitude/rate controller keys recognized from saved parameter dumps.
PX4_GAIN_KEYS = (
    "MC_ROLL_P", "MC_PITCH_P", "MC_YAW_P",
    "MC_ROLLRATE_P", "MC_ROLLRATE_I", "MC_ROLLRATE_D",
    "MC_PITCHRATE_P", "MC_PITCHRATE_I", "MC_PITCHRATE_D",
    "MC_YAWRATE_P", "MC_YAWRATE_I", "MC_YAWRATE_D",
)
AP_GAIN_KEYS = (
    "ATC_ANG_RLL_P", "ATC_ANG_PIT_P", "ATC_ANG_YAW_P",
    "ATC_RAT_RLL_P", "ATC_RAT_RLL_I", "ATC_RAT_RLL_D",
    "ATC_RAT_PIT_P", "ATC_RAT_PIT_I", "ATC_RAT_PIT_D",
    "ATC_RAT_YAW_P", "ATC_RAT_YAW_I", "ATC_RAT_YAW_D",
)
AUTO_6DOF_PARAM_KEYS = frozenset({
    "MC_ROLLRATE_P", "MC_PITCHRATE_P", "MC_YAWRATE_P",
    "MC_ROLLRATE_I", "MC_ROLLRATE_D", "MC_PITCHRATE_I", "MC_PITCHRATE_D",
    "ATC_RAT_RLL_P", "ATC_RAT_PIT_P", "ATC_RAT_YAW_P",
    "ATC_RAT_RLL_I", "ATC_RAT_RLL_D", "ATC_RAT_PIT_I", "ATC_RAT_PIT_D",
})

DOMAIN_DEFAULT_GAINS = dict(
    air=dict(kp_angle=5.5, kp_rate=0.15, ki_rate=0.15, kd_rate=0.003, kp_yaw_rate=0.20,
             actuator_tau_s=0.035, gyro_tau_s=0.018),
    ground=dict(kp_angle=3.2, kp_rate=0.35, ki_rate=0.08, kd_rate=0.005, kp_yaw_rate=0.45,
                actuator_tau_s=0.08, gyro_tau_s=0.02),
    surface=dict(kp_angle=2.4, kp_rate=0.30, ki_rate=0.06, kd_rate=0.006, kp_yaw_rate=0.38,
                 actuator_tau_s=0.14, gyro_tau_s=0.025),
    subsurface=dict(kp_angle=3.0, kp_rate=0.28, ki_rate=0.10, kd_rate=0.005, kp_yaw_rate=0.32,
                    actuator_tau_s=0.10, gyro_tau_s=0.02),
    space=dict(kp_angle=0.55, kp_rate=38.0, ki_rate=1.8, kd_rate=0.8, kp_yaw_rate=38.0,
               actuator_tau_s=0.025, gyro_tau_s=0.015),
)

_PACK_VOLTS_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*V\b")
_CELL_COUNT_RE = re.compile(r"\b([1-9][0-9]?)s\b", re.IGNORECASE)
_WATTS_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*W\b")
_PARAM_SPLIT_RE = re.compile(r"[\s,=]+")
_PARAM_COMMENT_RE = re.compile(r"[#;]")


def model_assumptions_for(domain: str, fidelity: str) -> list[str]:
    """Explicit physics provenance and excluded phenomena for scorecard transparency."""
    if fidelity == PHYSICS_FIDELITY_LEGACY:
        return [
            "Modeled: 3-DoF point-mass translation with first-order actuator lag, linear drag, stochastic gusts, "
            "decoupled roll/pitch trim proxy, and per-axis Kalman sensor fusion coupled to DRC violations.",
            "Static 6-DoF screening attached: composite 3x3 box inertia tensor via Parallel Axis Theorem and "
            "linear actuator control-allocation matrix around the composite center of gravity.",
            "Excluded: closed-loop 3x3 Euler gyroscopic coupling, per-actuator mixer saturation clipping in the "
            "rate loop, CFD rotor-wake interference, high-AoA aerodynamic stall, and flexible structural modes.",
        ]
    items = [
        "Modeled: 6-DoF rigid-body screening with composite 3x3 box inertia tensor (Parallel Axis Theorem), "
        "Euler angular dynamics I*omega_dot + omega x (I*omega) = tau, cascaded position/angle/rate PID control, "
        "first-order actuator and gyro filter lags, linear mixer allocation around true CoG with per-actuator "
        "saturation, and ohmic battery terminal voltage sag V_term = V_nom - I*R_int.",
        "Replay vibration uses injected acceleration RMS, high-band zero crossings, actuator lag and clipping-fault duty; "
        "generic drives share a throttle proxy. These envelopes are not measured spectra.",
    ]
    if domain == "space":
        items.append(
            "Modeled (space LVLH regime): circular LEO orbital kinematics, 3-axis reaction wheel momentum "
            "accumulation and saturation (dh_rw/dt = -tau_rw), geomagnetic cross-product magnetorquer momentum "
            "desaturation, and sunlit-to-eclipse solar/battery state-of-charge energy balance across one orbit pass."
        )
    items.append(
        "Excluded: CFD rotor-wake and hull-wave interference, high-AoA aerodynamic stall, flexible structural "
        "modes, propellant slosh, and full J2/SGP4 multi-orbit perturbation propagation."
    )
    return items


# ----------------------------------------------------------------------------------- small matrix algebra

def _cross3(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> list[float]:
    return [
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    ]


def _dot3(a: list[float] | tuple[float, ...], b: list[float] | tuple[float, ...]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _norm3(v: list[float] | tuple[float, ...]) -> float:
    return math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2])


def _unit3(v: list[float] | tuple[float, ...]) -> list[float]:
    n = _norm3(v)
    return [v[0] / n, v[1] / n, v[2] / n] if n > 1e-12 else [1.0, 0.0, 0.0]


def _mat3_vec(m: list[list[float]], v: list[float] | tuple[float, ...]) -> list[float]:
    return [
        m[0][0] * v[0] + m[0][1] * v[1] + m[0][2] * v[2],
        m[1][0] * v[0] + m[1][1] * v[1] + m[1][2] * v[2],
        m[2][0] * v[0] + m[2][1] * v[1] + m[2][2] * v[2],
    ]


def _inv3(m: list[list[float]]) -> list[list[float]]:
    """Exact 3x3 cofactor inverse with tiny diagonal regularization fallback if singular."""
    a00, a01, a02 = m[0]
    a10, a11, a12 = m[1]
    a20, a21, a22 = m[2]
    c00 = a11 * a22 - a12 * a21
    c01 = -(a10 * a22 - a12 * a20)
    c02 = a10 * a21 - a11 * a20
    det = a00 * c00 + a01 * c01 + a02 * c02
    if abs(det) <= 1e-18:
        eps = 1e-9
        return _inv3([[a00 + eps, a01, a02], [a10, a11 + eps, a12], [a20, a21, a22 + eps]])
    inv_d = 1.0 / det
    c10 = -(a01 * a22 - a02 * a21)
    c11 = a00 * a22 - a02 * a20
    c12 = -(a00 * a21 - a01 * a20)
    c20 = a01 * a12 - a02 * a11
    c21 = -(a00 * a12 - a02 * a10)
    c22 = a00 * a11 - a01 * a10
    return [
        [c00 * inv_d, c10 * inv_d, c20 * inv_d],
        [c01 * inv_d, c11 * inv_d, c21 * inv_d],
        [c02 * inv_d, c12 * inv_d, c22 * inv_d],
    ]


def _jacobi_eigenvalues_3x3(sym: list[list[float]]) -> list[float]:
    """Principal moments of a real symmetric 3x3 tensor via Jacobi rotations."""
    a = [list(row) for row in sym]
    for _ in range(25):
        p, q = 0, 1
        best = abs(a[0][1])
        for i, j in ((0, 2), (1, 2)):
            if abs(a[i][j]) > best:
                best = abs(a[i][j])
                p, q = i, j
        if best <= 1e-15:
            break
        diff = a[q][q] - a[p][p]
        if abs(a[p][q]) <= 1e-30 * abs(diff):
            t = a[p][q] / diff
        else:
            phi = diff / (2.0 * a[p][q])
            t = math.copysign(1.0 / (abs(phi) + math.hypot(1.0, phi)), phi)
        c = 1.0 / math.hypot(1.0, t)
        s = t * c
        tau = s / (1.0 + c)
        h = t * a[p][q]
        a[p][p] -= h
        a[q][q] += h
        a[p][q] = a[q][p] = 0.0
        r = 3 - p - q
        arp, arq = a[r][p], a[r][q]
        a[r][p] = a[p][r] = arp - s * (arq + tau * arp)
        a[r][q] = a[q][r] = arq + s * (arp - tau * arq)
    return sorted([a[0][0], a[1][1], a[2][2]])


def matrix_rank(matrix: list[list[float]], tol: float = RANK_TOL) -> int:
    """Numerical rank of an m x n matrix via Gaussian elimination with complete pivoting."""
    if not matrix or not matrix[0]:
        return 0
    m = len(matrix)
    n = len(matrix[0])
    work = [[float(v) for v in row] for row in matrix]
    rank = 0
    limit = min(m, n)
    while rank < limit:
        best_val = 0.0
        best_r, best_c = rank, rank
        for r in range(rank, m):
            for c in range(rank, n):
                val = abs(work[r][c])
                if val > best_val:
                    best_val = val
                    best_r, best_c = r, c
        if best_val <= tol:
            break
        if best_r != rank:
            work[rank], work[best_r] = work[best_r], work[rank]
        if best_c != rank:
            for r in range(m):
                work[r][rank], work[r][best_c] = work[r][best_c], work[r][rank]
        pivot = work[rank][rank]
        for r in range(rank + 1, m):
            factor = work[r][rank] / pivot
            if factor == 0.0:
                continue
            for c in range(rank, n):
                work[r][c] -= factor * work[rank][c]
        rank += 1
    return rank


def _solve_linear_square(a: list[list[float]], rhs_cols: list[list[float]]) -> list[list[float]]:
    """Solve A @ X = B for invertibly pivoted r x r matrix A and r x k right-hand side B."""
    r = len(a)
    if r == 0:
        return []
    k = len(rhs_cols[0])
    aug = [list(a[i]) + list(rhs_cols[i]) for i in range(r)]
    for col in range(r):
        piv = max(range(col, r), key=lambda row: abs(aug[row][col]))
        if abs(aug[piv][col]) <= 1e-15:
            aug[piv][col] = 1e-15
        if piv != col:
            aug[col], aug[piv] = aug[piv], aug[col]
        diag = aug[col][col]
        for j in range(col, r + k):
            aug[col][j] /= diag
        for row in range(r):
            if row == col:
                continue
            factor = aug[row][col]
            if factor == 0.0:
                continue
            for j in range(col, r + k):
                aug[row][j] -= factor * aug[col][j]
    return [row[r:] for row in aug]


def pseudo_inverse(matrix: list[list[float]], tol: float = 1e-8) -> list[list[float]]:
    """Exact Moore-Penrose pseudo-inverse B^+ (n x m) via pivoted row-space orthonormalization B = L Q."""
    if not matrix or not matrix[0]:
        return []
    m = len(matrix)
    n = len(matrix[0])
    candidates = [[float(v) for v in row] for row in matrix]
    used = [False] * m
    q_rows: list[list[float]] = []
    for _ in range(min(m, n)):
        best_idx = -1
        best_norm = 0.0
        for idx in range(m):
            if used[idx]:
                continue
            nrm = math.sqrt(sum(v * v for v in candidates[idx]))
            if nrm > best_norm:
                best_norm = nrm
                best_idx = idx
        if best_idx < 0 or best_norm <= tol:
            break
        used[best_idx] = True
        q = [v / best_norm for v in candidates[best_idx]]
        # Re-orthogonalize once for full double-precision accuracy.
        for prev in q_rows:
            proj = sum(a * b for a, b in zip(q, prev))
            q = [a - proj * b for a, b in zip(q, prev)]
        nrm2 = math.sqrt(sum(v * v for v in q))
        if nrm2 <= tol:
            continue
        q = [v / nrm2 for v in q]
        q_rows.append(q)
        for idx in range(m):
            if not used[idx]:
                proj = sum(a * b for a, b in zip(candidates[idx], q))
                candidates[idx] = [a - proj * b for a, b in zip(candidates[idx], q)]
    r = len(q_rows)
    if r == 0:
        return [[0.0] * m for _ in range(n)]
    # L = B @ Q^T (m x r), G = L^T @ L (r x r), solve G @ Y = L^T (r x m), then B^+ = Q^T @ Y (n x m).
    l_mat = [[sum(matrix[i][c] * q_rows[j][c] for c in range(n)) for j in range(r)] for i in range(m)]
    g_mat = [[sum(l_mat[i][a] * l_mat[i][b] for i in range(m)) for b in range(r)] for a in range(r)]
    l_t = [[l_mat[i][a] for i in range(m)] for a in range(r)]
    y_mat = _solve_linear_square(g_mat, l_t)
    return [[sum(q_rows[a][c] * y_mat[a][i] for a in range(r)) for i in range(m)] for c in range(n)]


def _mat_vec(mat: list[list[float]], vec: list[float]) -> list[float]:
    return [sum(row[j] * vec[j] for j in range(len(vec))) for row in mat]


def _solve_box_allocation(b_mat: list[list[float]], target: list[float],
                          lo: float = 0.0, hi: float = 1.0) -> tuple[list[float], list[float], float]:
    """Minimum-norm unconstrained solution u_ls = B^+ target and alternating-projection box solution in [lo, hi]."""
    if not b_mat or not b_mat[0]:
        return [], [], math.sqrt(sum(v * v for v in target))
    pinv = pseudo_inverse(b_mat)
    u_ls = _mat_vec(pinv, target)
    u_box = list(u_ls)
    if any(u < lo or u > hi for u in u_box):
        for _ in range(24):
            u_box = [min(hi, max(lo, u)) for u in u_box]
            residual_vec = [target[i] - sum(b_mat[i][j] * u_box[j] for j in range(len(u_box)))
                            for i in range(len(target))]
            if math.sqrt(sum(v * v for v in residual_vec)) <= 1e-7:
                break
            delta = _mat_vec(pinv, residual_vec)
            u_box = [u + d for u, d in zip(u_box, delta)]
        u_box = [min(hi, max(lo, u)) for u in u_box]
    achieved = _mat_vec(b_mat, u_box)
    res_norm = math.sqrt(sum((a - t) * (a - t) for a, t in zip(achieved, target)))
    return u_ls, u_box, res_norm


# ---------------------------------------------------------------------- 1. composite inertia tensor

def compute_inertia_tensor(rig: dict, definitions: dict) -> dict:
    """Compute composite mass_kg, cog_xyz_m, and full 3x3 inertia_kg_m2 about cog_xyz_m."""
    chassis_def = definitions["chassis_defs"][rig["chassis"]]
    default_span = float(chassis_def["default_span_m"])
    span = float(rig.get("chassis_span_m", default_span))
    scale = span / default_span
    bounds_lo, bounds_hi = chassis_def["bounds_m"]
    c_chassis = [0.5 * (float(bounds_lo[i]) + float(bounds_hi[i])) * scale for i in range(3)]
    h_chassis = [0.5 * (float(bounds_hi[i]) - float(bounds_lo[i])) * scale for i in range(3)]
    m_chassis = float(chassis_def["empty_mass_g"]) / 1000.0

    bodies: list[tuple[float, list[float], tuple[tuple[float, ...], ...], list[float]]] = [
        (m_chassis, c_chassis, ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0)), h_chassis)
    ]
    part_defs = definitions["part_defs"]
    for p in rig.get("parts", ()):
        spec = part_defs[p["kind"]]
        m_part = float(p.get("mass_g", spec["mass_g"])) / 1000.0
        xyz = [float(v) for v in p["mount_xyz_m"]]
        rpy = [float(v) for v in p.get("mount_rpy_deg", (0.0, 0.0, 0.0))]
        half = [float(v) for v in p.get("half_extents_m", spec["half_extents_m"])]
        bodies.append((m_part, xyz, rotation_rows(rpy), half))

    mass_kg = sum(b[0] for b in bodies)
    if mass_kg <= 0.0:
        raise ValueError("composite rig mass must be positive")
    cog = [sum(m * pos[i] for m, pos, _, _ in bodies) / mass_kg for i in range(3)]

    tensor = [[0.0, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]]
    for m, pos, rot, half in bodies:
        if m <= 0.0:
            continue
        hx, hy, hz = half
        i_local = (
            (m / 3.0) * (hy * hy + hz * hz),
            (m / 3.0) * (hx * hx + hz * hz),
            (m / 3.0) * (hx * hx + hy * hy),
        )
        r = (pos[0] - cog[0], pos[1] - cog[1], pos[2] - cog[2])
        r2 = r[0] * r[0] + r[1] * r[1] + r[2] * r[2]
        for i in range(3):
            for j in range(i, 3):
                rot_ij = (rot[i][0] * i_local[0] * rot[j][0]
                          + rot[i][1] * i_local[1] * rot[j][1]
                          + rot[i][2] * i_local[2] * rot[j][2])
                shift_ij = m * ((r2 if i == j else 0.0) - r[i] * r[j])
                tensor[i][j] += rot_ij + shift_ij
    tensor[1][0] = tensor[0][1]
    tensor[2][0] = tensor[0][2]
    tensor[2][1] = tensor[1][2]

    diag = [tensor[0][0], tensor[1][1], tensor[2][2]]
    return dict(
        mass_kg=mass_kg,
        cog_xyz_m=cog,
        chassis_centroid_xyz_m=c_chassis,
        inertia_kg_m2=tensor,
        diag_kg_m2=diag,
        principal_moments_kg_m2=_jacobi_eigenvalues_3x3(tensor),
        inertia_inv_kg_m2=_inv3(tensor),
    )


# ------------------------------------------------------------------ 2. control-allocation analysis

def _reaction_wheel_axes_for_part(p: dict, spec: dict) -> list[list[float]]:
    """Resolve 1-, 2- or 3-axis reaction wheel torque unit vectors in body FLU coordinates."""
    if p.get("status") in ("error", "silent") or p.get("enabled") is False:
        return []
    rot = rotation_rows(p.get("mount_rpy_deg", (0.0, 0.0, 0.0)))
    basis = [[rot[0][k], rot[1][k], rot[2][k]] for k in range(3)]

    explicit = p.get("axes") if p.get("axes") is not None else spec.get("axes")
    if isinstance(explicit, list) and explicit and isinstance(explicit[0], (list, tuple)):
        out = []
        for vec in explicit:
            local = _unit3([float(v) for v in vec])
            out.append(_unit3([
                rot[0][0] * local[0] + rot[0][1] * local[1] + rot[0][2] * local[2],
                rot[1][0] * local[0] + rot[1][1] * local[1] + rot[1][2] * local[2],
                rot[2][0] * local[0] + rot[2][1] * local[1] + rot[2][2] * local[2],
            ]))
        return out
    if explicit in ("3_axis", "3axis", "3-axis", 3):
        return basis
    if explicit in ("2_axis", "2axis", "2-axis", 2):
        return basis[:2]
    if explicit in ("1_axis", "1axis", "1-axis", 1):
        explicit = "1_axis"

    tag = f"{p['kind']} {p['part_id']} {spec.get('label', '')} {spec.get('description', '')}".lower()
    if explicit != "1_axis":
        if any(tok in tag for tok in ("2_axis", "2axis", "2-axis", "two-axis", "two_axis")):
            return basis[:2]
        if not any(tok in tag for tok in ("1_axis", "1axis", "1-axis", "single-axis", "single_axis")):
            if any(tok in tag for tok in ("3_axis", "3axis", "3-axis", "three-axis", "three_axis", "triad")):
                return basis

    rpy = p.get("mount_rpy_deg", (0.0, 0.0, 0.0))
    id_kind = f"{p['part_id']} {p['kind']}".lower()
    if all(abs(float(a)) <= 1e-9 for a in rpy):
        if id_kind.endswith(("_y", "-y", "wheel_y", "rw_y")) or "_y " in id_kind or "-y " in id_kind:
            return [[0.0, 1.0, 0.0]]
        if id_kind.endswith(("_z", "-z", "wheel_z", "rw_z")) or "_z " in id_kind or "-z " in id_kind:
            return [[0.0, 0.0, 1.0]]
    return [basis[0]]


def _is_reaction_wheel(p: dict) -> bool:
    k = p["kind"].lower()
    return "reaction_wheel" in k or k.startswith(("rw_", "wheel_momentum"))


def _is_magnetorquer(p: dict) -> bool:
    k = p["kind"].lower()
    return "magnetorquer" in k or k.startswith(("mtq", "torque_rod"))


def _is_space_thruster(p: dict) -> bool:
    k = p["kind"].lower()
    return "thruster" in k or "propulsion" in k or k.startswith("rcs_")


def analyze_control_allocation(rig: dict, definitions: dict, inertia_info: dict | None = None) -> dict:
    """Build the actuator effectiveness matrix around composite CoG and evaluate trim & N-1 redundancy."""
    info = compute_inertia_tensor(rig, definitions) if inertia_info is None else inertia_info
    cog = info["cog_xyz_m"]
    mass_kg = info["mass_kg"]
    chassis_def = definitions["chassis_defs"][rig["chassis"]]
    domain = chassis_def["domain"]
    scale = float(rig.get("chassis_span_m", chassis_def["default_span_m"])) / float(chassis_def["default_span_m"])
    part_defs = definitions["part_defs"]

    if domain == "air":
        rotors = chassis_def.get("rotors", ())
        n_rot = len(rotors)
        z_indices = [idx for idx, r in enumerate(rotors) if r["axis"] == "z"]
        n_z = len(z_indices)
        max_thrust_g = chassis_def.get("max_thrust_g")
        if max_thrust_g and n_z > 0:
            per_rotor_n = (float(max_thrust_g) / n_z) * G / 1000.0
        elif max_thrust_g and n_rot > 0:
            per_rotor_n = (float(max_thrust_g) / n_rot) * G / 1000.0
        else:
            per_rotor_n = 0.0

        # 4 x N effectiveness matrix mapping u_j in [0, 1] -> [Fz (N), tau_x (N*m), tau_y (N*m), tau_z (N*m)].
        b_mat = [[0.0] * n_rot for _ in range(4)]
        for j, r in enumerate(rotors):
            pos = [float(r["pos_m"][k]) * scale for k in range(3)]
            arm = [pos[k] - cog[k] for k in range(3)]
            f_hat = [0.0, 0.0, 1.0] if r["axis"] == "z" else [1.0, 0.0, 0.0]
            spin_dir = float(r["dir"])
            moment_unit = _cross3(arm, f_hat)
            yaw_react = [YAW_DRAG_COEFF_M * (-spin_dir) * f_hat[k] for k in range(3)]
            b_mat[0][j] = per_rotor_n * f_hat[2]
            b_mat[1][j] = per_rotor_n * (moment_unit[0] + yaw_react[0])
            b_mat[2][j] = per_rotor_n * (moment_unit[1] + yaw_react[1])
            b_mat[3][j] = per_rotor_n * (moment_unit[2] + yaw_react[2])

        rank = matrix_rank(b_mat, tol=RANK_TOL)
        weight_n = mass_kg * G
        hover_fractions = [0.0] * n_rot
        hover_feasible = False
        if n_z > 0 and per_rotor_n > 0.0:
            b_z = [[b_mat[row][j] for j in z_indices] for row in range(4)]
            u_ls, u_box, res4 = _solve_box_allocation(b_z, [weight_n, 0.0, 0.0, 0.0], 0.0, 1.0)
            res_ls = math.sqrt(sum(
                (sum(b_z[row][k] * u_ls[k] for k in range(n_z)) - (weight_n if row == 0 else 0.0)) ** 2
                for row in range(4)
            ))
            # Report unconstrained pseudo-inverse fractions when exact, or box-projected when nullspace shifts it in.
            chosen = u_ls if all(-1e-9 <= u <= 1.0 + 1e-9 for u in u_ls) or res4 > 1e-3 * weight_n else u_box
            for k, j in enumerate(z_indices):
                hover_fractions[j] = round(chosen[k], 6)
            hover_feasible = (
                rank >= 4
                and min(res_ls, res4) <= 1e-3 * max(1.0, weight_n)
                and all(-1e-6 <= chosen[k] <= 1.0 + 1e-6 for k in range(n_z))
            )

        max_hover_pct = round(100.0 * max(hover_fractions), 2) if hover_fractions else 0.0

        # N-1 single-rotor failure controllability across all lift rotors.
        n_minus_1_ok = n_z >= 5 and per_rotor_n > 0.0
        min_rem_rank = 0 if n_z <= 1 else 4
        if n_z >= 2 and per_rotor_n > 0.0:
            for drop_pos in range(n_z):
                rem = [z_indices[k] for k in range(n_z) if k != drop_pos]
                b4_rem = [[b_mat[row][j] for j in rem] for row in range(4)]
                b3_rem = b4_rem[:3]
                r4 = matrix_rank(b4_rem, tol=RANK_TOL)
                r3 = matrix_rank(b3_rem, tol=RANK_TOL)
                min_rem_rank = min(min_rem_rank, r4)
                _, u3_box, res3 = _solve_box_allocation(b3_rem, [weight_n, 0.0, 0.0], 0.0, 1.0)
                # Full fault-tolerant hover requires rank >= 3 on [Fz, tau_x, tau_y], full 4-axis rank 4 (or >=5
                # independent lift rotors), and strictly interior thrust margin (0 < u_i <= 1) on remaining rotors.
                feasible_drop = (
                    r3 >= 3
                    and r4 >= 4
                    and res3 <= 1e-3 * max(1.0, weight_n)
                    and all(0.005 <= u <= 1.0 + 1e-6 for u in u3_box)
                )
                if not feasible_drop:
                    n_minus_1_ok = False
        else:
            n_minus_1_ok = False
            min_rem_rank = 0

        static_margin = round(1.0 - max(hover_fractions), 4) if hover_feasible and hover_fractions else -1.0
        return dict(
            domain=domain,
            actuator_count=n_rot,
            lift_rotor_count=n_z,
            yaw_drag_coeff_m=YAW_DRAG_COEFF_M,
            per_rotor_max_thrust_n=round(per_rotor_n, 6),
            effectiveness_matrix=b_mat,
            controllability_rank=rank,
            hover_per_rotor_fraction=hover_fractions,
            max_hover_rotor_pct=max_hover_pct,
            hover_feasible=hover_feasible,
            n_minus_1_controllable=n_minus_1_ok,
            n_minus_1_rank_min=min_rem_rank,
            static_trim_margin=static_margin,
            cog_xyz_m=list(cog),
        )

    if domain == "space":
        wheel_axes: list[list[float]] = []
        wheel_positions = []
        wheel_torques: list[float] = []
        wheel_momenta: list[float] = []
        mtq_torques: list[float] = []
        parasitic_vec = [0.0, 0.0, 0.0]
        thruster_count = 0

        for p in rig.get("parts", ()):
            spec = part_defs[p["kind"]]
            if _is_reaction_wheel(p):
                axes = _reaction_wheel_axes_for_part(p, spec)
                t_max = float(p.get("max_torque_nm", spec.get("max_torque_nm", DEFAULT_RW_MAX_TORQUE_NM)))
                h_max = float(p.get("max_momentum_nms", spec.get("max_momentum_nms", DEFAULT_RW_MAX_MOMENTUM_NMS)))
                for ax in axes:
                    wheel_axes.append(ax)
                    wheel_positions.append(p['mount_xyz_m'])
                    wheel_torques.append(t_max)
                    wheel_momenta.append(h_max)
            elif _is_magnetorquer(p):
                if p.get("status") not in ("error", "silent") and p.get("enabled") is not False:
                    t_mtq = float(p.get("max_torque_nm", spec.get("max_torque_nm", DEFAULT_MTQ_MAX_TORQUE_NM)))
                    mtq_torques.append(t_mtq)
            elif _is_space_thruster(p):
                if p.get("status") not in ("error", "silent") and p.get("enabled") is not False:
                    thruster_count += 1
                    f_mag = float(p.get("thrust_n", spec.get("thrust_n", DEFAULT_THRUSTER_FORCE_N)))
                    rot = rotation_rows(p.get("mount_rpy_deg", (0.0, 0.0, 0.0)))
                    local_ax = p.get("thrust_axis_xyz", spec.get("thrust_axis_xyz", (1.0, 0.0, 0.0)))
                    local_u = _unit3([float(v) for v in local_ax])
                    f_dir = [
                        rot[0][0] * local_u[0] + rot[0][1] * local_u[1] + rot[0][2] * local_u[2],
                        rot[1][0] * local_u[0] + rot[1][1] * local_u[1] + rot[1][2] * local_u[2],
                        rot[2][0] * local_u[0] + rot[2][1] * local_u[1] + rot[2][2] * local_u[2],
                    ]
                    f_vec = [f_mag * f_dir[k] for k in range(3)]
                    arm = [float(p["mount_xyz_m"][k]) - cog[k] for k in range(3)]
                    tau_p = _cross3(arm, f_vec)
                    for k in range(3):
                        parasitic_vec[k] += tau_p[k]

        n_wheels = len(wheel_axes)
        # 3 x M effectiveness matrix mapping normalized wheel torque command [-1, 1] -> [tau_x, tau_y, tau_z] (N*m).
        b_mat = [[wheel_axes[j][row] * wheel_torques[j] for j in range(n_wheels)] for row in range(3)]
        rank = matrix_rank(b_mat, tol=1e-7) if n_wheels > 0 else 0
        n_minus_1_ok = False
        if n_wheels >= 4 and rank == 3:
            n_minus_1_ok = all(
                matrix_rank([[b_mat[row][j] for j in range(n_wheels) if j != drop] for row in range(3)], tol=1e-7) >= 3
                for drop in range(n_wheels)
            )
        desat = len(mtq_torques) > 0
        parasitic_nm = _norm3(parasitic_vec)
        rw_t_max = max(wheel_torques, default=0.0)
        rw_h_max = max(wheel_momenta, default=0.0)
        mtq_t_max = max(mtq_torques, default=0.0)
        cog_limit = float(chassis_def.get("cog_limit_m", 0.03) or 0.03)
        cog_off = _norm3(cog)
        static_margin = round(max(-1.0, 1.0 - cog_off / (2.0 * cog_limit)), 4) if rank == 3 else -1.0
        return dict(
            domain=domain,
            actuator_count=n_wheels + len(mtq_torques) + thruster_count,
            reaction_wheel_count=n_wheels,
            reaction_wheel_axes=wheel_axes,
            actuator_positions=wheel_positions,
            wheel_max_torques_nm=wheel_torques,
            wheel_max_momenta_nms=wheel_momenta,
            rw_max_torque_nm=rw_t_max,
            rw_max_momentum_nms=rw_h_max,
            desaturation_capable=desat,
            mtq_max_torque_nm=mtq_t_max,
            thruster_count=thruster_count,
            parasitic_cog_torque_xyz_nm=parasitic_vec,
            parasitic_cog_torque_nm=parasitic_nm,
            effectiveness_matrix=b_mat,
            controllability_rank=rank,
            n_minus_1_controllable=n_minus_1_ok,
            static_trim_margin=static_margin,
            cog_xyz_m=list(cog),
        )

    if domain == "subsurface":
        is_torpedo = "torpedo" in rig["chassis"] or "auv" in rig["chassis"]
        if is_torpedo:
            # Stern propulsor + cruciform elevator/rudder fins: [Fx, tau_y, tau_z].
            f_max = 35.0
            fin_arm = max(0.25, 0.4 * float(rig.get("chassis_span_m", chassis_def["default_span_m"])))
            b_mat = [
                [f_max, 0.0, 0.0],
                [0.0, 0.35 * f_max * fin_arm, 0.0],
                [0.0, 0.0, 0.35 * f_max * fin_arm],
            ]
            rank = matrix_rank(b_mat, tol=RANK_TOL)
            n_act = 3
            n_minus_1_ok = False
        else:
            # 6-thruster vectored ROV (4 horizontal at 35 deg + 2 vertical): [Fx, Fy, Fz, tau_z].
            f_thr = 22.0
            ang = math.radians(35.0)
            ca, sa = math.cos(ang), math.sin(ang)
            mounts = [
                ([-0.16 * scale, -0.178 * scale, -0.025 * scale], [ca, sa, 0.0]),
                ([0.16 * scale, -0.178 * scale, -0.025 * scale], [ca, -sa, 0.0]),
                ([-0.16 * scale, 0.178 * scale, -0.025 * scale], [ca, -sa, 0.0]),
                ([0.16 * scale, 0.178 * scale, -0.025 * scale], [ca, sa, 0.0]),
                ([-0.18 * scale, 0.0, 0.014 * scale], [0.0, 0.0, 1.0]),
                ([0.18 * scale, 0.0, 0.014 * scale], [0.0, 0.0, 1.0]),
            ]
            n_act = len(mounts)
            b_mat = [[0.0] * n_act for _ in range(4)]
            for j, (pos, f_hat) in enumerate(mounts):
                arm = [pos[k] - cog[k] for k in range(3)]
                mom = _cross3(arm, f_hat)
                b_mat[0][j] = f_thr * f_hat[0]
                b_mat[1][j] = f_thr * f_hat[1]
                b_mat[2][j] = f_thr * f_hat[2]
                b_mat[3][j] = f_thr * mom[2]
            rank = matrix_rank(b_mat, tol=RANK_TOL)
            n_minus_1_ok = all(
                matrix_rank([[b_mat[row][j] for j in range(n_act) if j != d] for row in range(4)], tol=RANK_TOL) >= 4
                for d in range(n_act)
            )
        empty_kg = float(chassis_def["empty_mass_g"]) / 1000.0
        payload_kg = max(0.0, mass_kg - empty_kg)
        cob_z = 0.3 * float(chassis_def["bounds_m"][1][2]) * scale
        gm = cob_z - cog[2]
        buoyancy_margin = 1.0 - max(0.0, payload_kg - empty_kg) / max(empty_kg, 0.1)
        static_margin = round(min(buoyancy_margin, 1.0 if gm >= 0.01 else gm / 0.01), 4)
        return dict(
            domain=domain,
            actuator_count=n_act,
            actuator_positions=[None]*3 if is_torpedo else [mount[0] for mount in mounts],
            effectiveness_matrix=b_mat,
            controllability_rank=rank,
            n_minus_1_controllable=n_minus_1_ok,
            static_trim_margin=max(-1.0, min(1.0, static_margin)),
            cog_xyz_m=list(cog),
        )

    # ground and surface planar differential / steered drives: [Fx, tau_z].
    bounds_lo, bounds_hi = chassis_def["bounds_m"]
    half_track = max(0.08, 0.5 * (float(bounds_hi[1]) - float(bounds_lo[1])) * scale)
    f_side = 0.5 * mass_kg * (3.0 if domain == "ground" else 1.4)
    y_right = -half_track - cog[1]
    y_left = half_track - cog[1]
    # Force [+1, 0, 0] at y produces yaw moment tau_z = x*Fy - y*Fx = -y * Fx.
    b_mat = [
        [f_side, f_side],
        [-y_right * f_side, -y_left * f_side],
    ]
    rank = matrix_rank(b_mat, tol=RANK_TOL)
    if domain == "ground":
        ground_z = float(bounds_lo[2]) * scale
        h_cog = max(0.01, cog[2] - ground_z)
        center_y = 0.5 * (bounds_lo[1] + bounds_hi[1]) * scale
        margin = 0.5 * (bounds_hi[1] - bounds_lo[1]) * scale - abs(cog[1] - center_y)
        tipover_deg = math.degrees(math.atan2(margin, h_cog))
        static_margin = round(max(-1.0, min(1.0, (tipover_deg - 20.0) / 25.0)), 4)
    else:
        cog_lim = float(chassis_def.get("cog_limit_m", 0.15) or 0.15)
        static_margin = round(max(-1.0, min(1.0, 1.0 - math.hypot(cog[0], cog[1]) / max(cog_lim, 1e-3))), 4)
    return dict(
        domain=domain,
        actuator_count=2,
        actuator_positions=[[0., -half_track, 0.], [0., half_track, 0.]],
        effectiveness_matrix=b_mat,
        controllability_rank=rank,
        n_minus_1_controllable=False,
        static_trim_margin=static_margin,
        cog_xyz_m=list(cog),
    )


# ----------------------------------------------------------------- 3. rate control gain extraction

def _parse_numeric_params(param_text: str | None) -> dict[str, float]:
    if not param_text or not isinstance(param_text, str):
        return {}
    out: dict[str, float] = {}
    for raw_line in param_text.splitlines():
        line = _PARAM_COMMENT_RE.split(raw_line, maxsplit=1)[0].strip()
        if not line:
            continue
        tokens = [t.strip("\"'") for t in _PARAM_SPLIT_RE.split(line) if t.strip("\"'")]
        if len(tokens) >= 5 and all(tokens[idx].isdecimal() for idx in (0, 1, 4)):
            if tokens[1] != "1":
                continue
            key, val_s = tokens[2], tokens[3]
        elif len(tokens) >= 2:
            key, val_s = tokens[0], tokens[1]
        else:
            continue
        try:
            val = float(val_s)
        except ValueError:
            continue
        if math.isfinite(val):
            out[key] = val
    return out


def has_rate_pid_params(param_text: str | None) -> bool:
    """True when saved parameter text specifies explicit rate-loop PID keys."""
    parsed = _parse_numeric_params(param_text)
    return bool(parsed.keys() & AUTO_6DOF_PARAM_KEYS)


def extract_rate_control_gains(rig: dict, param_text: str | None = None,
                               *, domain: str = "air") -> tuple[dict, str]:
    """Resolve cascaded angle/rate PID gains and actuator lag from rig override, FC params, or domain defaults."""
    defaults = dict(DOMAIN_DEFAULT_GAINS.get(domain, DOMAIN_DEFAULT_GAINS["air"]))
    gains = dict(
        kp_angle=defaults["kp_angle"],
        kp_angle_roll=defaults["kp_angle"],
        kp_angle_pitch=defaults["kp_angle"],
        kp_angle_yaw=max(0.4, 0.5 * defaults["kp_angle"]),
        kp_rate=defaults["kp_rate"],
        kp_rate_roll=defaults["kp_rate"],
        kp_rate_pitch=defaults["kp_rate"],
        kp_rate_yaw=defaults["kp_yaw_rate"],
        ki_rate=defaults["ki_rate"],
        ki_rate_roll=defaults["ki_rate"],
        ki_rate_pitch=defaults["ki_rate"],
        ki_rate_yaw=0.5 * defaults["ki_rate"],
        kd_rate=defaults["kd_rate"],
        kd_rate_roll=defaults["kd_rate"],
        kd_rate_pitch=defaults["kd_rate"],
        kd_rate_yaw=0.0,
        actuator_tau_s=defaults["actuator_tau_s"],
        gyro_tau_s=defaults["gyro_tau_s"],
    )

    override = rig.get("control_gains")
    if isinstance(override, dict) and override:
        if "kp_angle" in override:
            v = float(override["kp_angle"])
            gains["kp_angle"] = gains["kp_angle_roll"] = gains["kp_angle_pitch"] = v
            gains["kp_angle_yaw"] = float(override.get("kp_angle_yaw", max(0.3, 0.5 * v)))
        if "kp_rate" in override:
            v = float(override["kp_rate"])
            gains["kp_rate"] = gains["kp_rate_roll"] = gains["kp_rate_pitch"] = v
        if "ki_rate" in override:
            v = float(override["ki_rate"])
            gains["ki_rate"] = gains["ki_rate_roll"] = gains["ki_rate_pitch"] = v
        if "kd_rate" in override:
            v = float(override["kd_rate"])
            gains["kd_rate"] = gains["kd_rate_roll"] = gains["kd_rate_pitch"] = v
        for key in (
            "kp_angle_roll", "kp_angle_pitch", "kp_angle_yaw",
            "kp_rate_roll", "kp_rate_pitch", "kp_rate_yaw",
            "ki_rate_roll", "ki_rate_pitch", "ki_rate_yaw",
            "kd_rate_roll", "kd_rate_pitch", "kd_rate_yaw",
            "actuator_tau_s", "gyro_tau_s",
        ):
            if key in override and override[key] is not None:
                gains[key] = float(override[key])
        gains["kp_rate"] = max(gains["kp_rate_roll"], gains["kp_rate_pitch"])
        return gains, "rig_override"

    parsed = _parse_numeric_params(param_text)
    recognized = set(PX4_GAIN_KEYS) | set(AP_GAIN_KEYS)
    if parsed.keys() & recognized:
        # PX4 keys
        if "MC_ROLL_P" in parsed:
            gains["kp_angle_roll"] = parsed["MC_ROLL_P"]
        if "MC_PITCH_P" in parsed:
            gains["kp_angle_pitch"] = parsed["MC_PITCH_P"]
        elif "MC_ROLL_P" in parsed:
            gains["kp_angle_pitch"] = parsed["MC_ROLL_P"]
        if "MC_YAW_P" in parsed:
            gains["kp_angle_yaw"] = parsed["MC_YAW_P"]
        if "MC_ROLLRATE_P" in parsed:
            gains["kp_rate_roll"] = parsed["MC_ROLLRATE_P"]
            if "MC_PITCHRATE_P" not in parsed:
                gains["kp_rate_pitch"] = parsed["MC_ROLLRATE_P"]
        if "MC_PITCHRATE_P" in parsed:
            gains["kp_rate_pitch"] = parsed["MC_PITCHRATE_P"]
        if "MC_YAWRATE_P" in parsed:
            gains["kp_rate_yaw"] = parsed["MC_YAWRATE_P"]
        if "MC_ROLLRATE_I" in parsed:
            gains["ki_rate_roll"] = parsed["MC_ROLLRATE_I"]
            if "MC_PITCHRATE_I" not in parsed:
                gains["ki_rate_pitch"] = parsed["MC_ROLLRATE_I"]
        if "MC_PITCHRATE_I" in parsed:
            gains["ki_rate_pitch"] = parsed["MC_PITCHRATE_I"]
        if "MC_YAWRATE_I" in parsed:
            gains["ki_rate_yaw"] = parsed["MC_YAWRATE_I"]
        if "MC_ROLLRATE_D" in parsed:
            gains["kd_rate_roll"] = parsed["MC_ROLLRATE_D"]
            if "MC_PITCHRATE_D" not in parsed:
                gains["kd_rate_pitch"] = parsed["MC_ROLLRATE_D"]
        if "MC_PITCHRATE_D" in parsed:
            gains["kd_rate_pitch"] = parsed["MC_PITCHRATE_D"]
        if "MC_YAWRATE_D" in parsed:
            gains["kd_rate_yaw"] = parsed["MC_YAWRATE_D"]

        # ArduPilot keys
        if "ATC_ANG_RLL_P" in parsed:
            gains["kp_angle_roll"] = parsed["ATC_ANG_RLL_P"]
            if "ATC_ANG_PIT_P" not in parsed:
                gains["kp_angle_pitch"] = parsed["ATC_ANG_RLL_P"]
        if "ATC_ANG_PIT_P" in parsed:
            gains["ATC_ANG_PIT_P" if False else "kp_angle_pitch"] = parsed["ATC_ANG_PIT_P"]
        if "ATC_ANG_YAW_P" in parsed:
            gains["kp_angle_yaw"] = parsed["ATC_ANG_YAW_P"]
        if "ATC_RAT_RLL_P" in parsed:
            gains["kp_rate_roll"] = parsed["ATC_RAT_RLL_P"]
            if "ATC_RAT_PIT_P" not in parsed:
                gains["kp_rate_pitch"] = parsed["ATC_RAT_RLL_P"]
        if "ATC_RAT_PIT_P" in parsed:
            gains["kp_rate_pitch"] = parsed["ATC_RAT_PIT_P"]
        if "ATC_RAT_YAW_P" in parsed:
            gains["kp_rate_yaw"] = parsed["ATC_RAT_YAW_P"]
        if "ATC_RAT_RLL_I" in parsed:
            gains["ki_rate_roll"] = parsed["ATC_RAT_RLL_I"]
            if "ATC_RAT_PIT_I" not in parsed:
                gains["ki_rate_pitch"] = parsed["ATC_RAT_RLL_I"]
        if "ATC_RAT_PIT_I" in parsed:
            gains["ki_rate_pitch"] = parsed["ATC_RAT_PIT_I"]
        if "ATC_RAT_YAW_I" in parsed:
            gains["ki_rate_yaw"] = parsed["ATC_RAT_YAW_I"]
        if "ATC_RAT_RLL_D" in parsed:
            gains["kd_rate_roll"] = parsed["ATC_RAT_RLL_D"]
            if "ATC_RAT_PIT_D" not in parsed:
                gains["kd_rate_pitch"] = parsed["ATC_RAT_RLL_D"]
        if "ATC_RAT_PIT_D" in parsed:
            gains["kd_rate_pitch"] = parsed["ATC_RAT_PIT_D"]
        if "ATC_RAT_YAW_D" in parsed:
            gains["kd_rate_yaw"] = parsed["ATC_RAT_YAW_D"]

        gains["kp_angle"] = max(gains["kp_angle_roll"], gains["kp_angle_pitch"])
        gains["kp_rate"] = max(gains["kp_rate_roll"], gains["kp_rate_pitch"])
        gains["ki_rate"] = max(gains["ki_rate_roll"], gains["ki_rate_pitch"])
        gains["kd_rate"] = max(gains["kd_rate_roll"], gains["kd_rate_pitch"])
        return gains, "fc_params"

    return gains, "domain_default"


# ----------------------------------------------------------- battery, solar & orbital references

def _smooth(x: float) -> float:
    x = max(0.0, min(1.0, x))
    return x * x * (3.0 - 2.0 * x)


def _wrap_deg(deg: float) -> float:
    return (deg + 180.0) % 360.0 - 180.0


def _wrap_rad(rad: float) -> float:
    return (rad + math.pi) % (2.0 * math.pi) - math.pi


def battery_electrical_model(rig: dict, definitions: dict, domain: str) -> dict:
    """Extract battery nominal voltage, capacity_wh, internal_resistance_mohm, and solar generation."""
    part_defs = definitions["part_defs"]
    v_nom = None
    r_int_mohm = rig.get("internal_resistance_mohm")
    capacity_wh = 0.0
    solar_w = float(rig.get("solar_power_w", 0.0) or 0.0)
    consumer_w = 0.0

    for p in rig.get("parts", ()):
        spec = part_defs[p["kind"]]
        kind_l = p["kind"].lower()
        is_solar = "solar" in kind_l
        p_watts = float(p.get("power_w", spec["power_w"]))
        p_cap = float(p.get("capacity_wh", spec["capacity_wh"]))
        capacity_wh += p_cap

        if is_solar:
            if p.get("solar_power_w") is not None:
                solar_w += float(p["solar_power_w"])
            elif spec.get("solar_power_w") is not None:
                solar_w += float(spec["solar_power_w"])
            elif p_watts > 0.0:
                solar_w += p_watts
            else:
                text = f"{p.get('label', '')} {spec.get('label', '')} {spec.get('description', '')}"
                m_w = _WATTS_RE.search(text)
                if m_w:
                    solar_w += float(m_w.group(1))
                else:
                    half = p.get("half_extents_m", spec["half_extents_m"])
                    dims = sorted([2.0 * float(v) for v in half], reverse=True)
                    area_m2 = dims[0] * dims[1]
                    solar_w += area_m2 * 380.0
        else:
            consumer_w += p_watts
            if p.get("solar_power_w") is not None:
                solar_w += float(p["solar_power_w"])

        is_batt = kind_l.startswith("battery") or (spec.get("category") == "power" and p_cap > 0.0)
        if is_batt:
            if v_nom is None:
                for src in (p, spec):
                    if src.get("nominal_voltage_v") is not None:
                        v_nom = float(src["nominal_voltage_v"])
                        break
                if v_nom is None:
                    desc = f"{p.get('label', '')} {spec.get('label', '')} {spec.get('description', '')}"
                    m_v = _PACK_VOLTS_RE.search(desc)
                    if m_v:
                        v_nom = float(m_v.group(1))
                    else:
                        m_s = _CELL_COUNT_RE.search(f"{p['kind']} {desc}")
                        if m_s:
                            v_nom = 3.7 * int(m_s.group(1))
            if r_int_mohm is None:
                for src in (p, spec):
                    if src.get("internal_resistance_mohm") is not None:
                        r_int_mohm = float(src["internal_resistance_mohm"])
                        break

    if v_nom is None or v_nom <= 0.0:
        v_nom = dict(air=22.2, ground=22.2, surface=22.2, subsurface=14.8, space=28.0).get(domain, 22.2)
    if capacity_wh <= 0.0:
        capacity_wh = 40.0 if domain == "space" else 133.2
    if r_int_mohm is None:
        ah = max(0.5, capacity_wh / v_nom)
        r_int_mohm = max(12.0, min(180.0, 180.0 / ah))
    else:
        r_int_mohm = max(1.0, float(r_int_mohm))

    chassis_def = definitions["chassis_defs"][rig["chassis"]]
    base_bus_w = consumer_w
    if domain == "space":
        mass_kg = float(rig.get("budget", {}).get("total_mass_g", chassis_def["empty_mass_g"])) / 1000.0
        base_bus_w = max(8.0, consumer_w + mass_kg * float(chassis_def.get("hover_power_w_per_kg", 1.5) or 0.0))

    init_soc = float(rig.get("initial_soc_pct", DEFAULT_INITIAL_SOC_PCT if domain == "space" else 98.0))
    init_soc = max(5.0, min(100.0, init_soc))
    return dict(
        nominal_voltage_v=v_nom,
        capacity_wh=capacity_wh,
        internal_resistance_mohm=r_int_mohm,
        solar_power_w=solar_w,
        avionics_load_w=base_bus_w,
        initial_soc_pct=init_soc,
    )


class SpaceLvlhMission:
    """Deterministic LEO LVLH attitude slew, nadir/target pointing and station-keeping reference."""

    def __init__(self, cage: dict, duration_s: float, *, altitude_km: float = DEFAULT_ORBIT_ALT_KM,
                 eclipse_fraction: float = DEFAULT_ECLIPSE_FRACTION):
        self.domain = "space"
        self.cage = cage
        self.duration_s = max(1.0, float(duration_s))
        self.altitude_km = float(altitude_km)
        self.eclipse_fraction = max(0.05, min(0.65, float(eclipse_fraction)))
        self.orbital_radius_m = EARTH_RADIUS_M + self.altitude_km * 1000.0
        self.orbital_speed_mps = math.sqrt(EARTH_MU_M3_S2 / self.orbital_radius_m)
        self.orbital_period_s = 2.0 * math.pi * self.orbital_radius_m / self.orbital_speed_mps
        self.mean_motion_rad_s = self.orbital_speed_mps / self.orbital_radius_m
        self.speed = self.orbital_speed_mps

        bounds = cage["bounds_m"]
        half_xy = min((bounds["x"][1] - bounds["x"][0]) / 2.0, (bounds["y"][1] - bounds["y"][0]) / 2.0)
        half_z = min(abs(bounds["z"][1]), abs(bounds["z"][0])) if bounds["z"][0] < 0 < bounds["z"][1] else 0.0
        cage_speed = cage["max_speed_mps"] if cage["max_speed_mps"] > 0 else 2.0
        max_amp_by_speed = 0.25 * cage_speed * self.duration_s / (2.0 * math.pi)
        self.station_amp_xy_m = max(0.0, min(3.5, 0.25 * half_xy, max_amp_by_speed))
        self.station_amp_z_m = max(0.0, min(1.2, 0.2 * half_z, 0.5 * max_amp_by_speed))
        self.start = [0.0, 0.0, 0.0]
        tilt_cap = cage["max_tilt_deg"] if cage["max_tilt_deg"] > 0 else 30.0
        self.slew_deg = min(16.0, 0.48 * tilt_cap)
        self.yaw_slew_deg = min(22.0, 0.7 * tilt_cap)

    def terrain(self, _x: float, _y: float) -> float:
        return 0.0

    def is_sunlit(self, t: float) -> bool:
        return t <= (1.0 - self.eclipse_fraction) * self.duration_s

    def position(self, t: float) -> list[float]:
        u = max(0.0, min(1.0, t / self.duration_s))
        env = _smooth(min(1.0, t / max(2.0, 0.12 * self.duration_s)))
        phase = 2.0 * math.pi * u
        return [
            self.station_amp_xy_m * env * math.sin(phase),
            0.6 * self.station_amp_xy_m * env * (1.0 - math.cos(phase)),
            self.station_amp_z_m * env * math.sin(phase),
        ]

    def reference(self, t: float, h: float = 0.01) -> tuple[list[float], list[float], list[float]]:
        t_lo = max(0.0, t - h)
        t_hi = t + h
        p0, p1, pm = self.position(t), self.position(t_hi), self.position(t_lo)
        span = t_hi - t_lo
        vel = [(b - a) / span for a, b in zip(pm, p1)]
        acc = [(b - 2.0 * c + d) / (h * h) if t >= h else 0.0 for b, c, d in zip(p1, p0, pm)]
        return p0, vel, acc

    def attitude_deg(self, t: float) -> tuple[float, float, float]:
        """Smooth C1 multi-target LVLH pointing profile (roll_deg, pitch_deg, yaw_deg) in Studio convention."""
        T = self.duration_s
        t1 = 0.28 * T
        t2 = 0.56 * T
        t3 = (1.0 - 0.5 * self.eclipse_fraction) * T
        a = self.slew_deg
        ay = self.yaw_slew_deg
        if t <= t1:
            s = _smooth(t / max(t1, 1e-6))
            return (-0.7 * a * s, a * s, ay * s)
        if t <= t2:
            s = _smooth((t - t1) / max(t2 - t1, 1e-6))
            return (-0.7 * a + 1.2 * a * s, a - 1.6 * a * s, ay - 1.6 * ay * s)
        if t <= t3:
            s = _smooth((t - t2) / max(t3 - t2, 1e-6))
            return (0.5 * a * (1.0 - s), -0.6 * a * (1.0 - s), -0.6 * ay * (1.0 - s))
        return (0.0, 0.0, 0.0)

    def attitude_kinematics(self, t: float, h: float = 0.02) -> tuple[tuple[float, float, float], list[float], list[float]]:
        """(rpy_deg, right-handed FLU omega_ref rad/s, alpha_ref rad/s^2)."""
        r0, p0, y0 = self.attitude_deg(t)
        tl, th = max(0.0, t - h), min(self.duration_s, t + h)
        rl, pl, yl = self.attitude_deg(tl)
        rh, ph, yh = self.attitude_deg(th)
        span = max(1e-6, th - tl)
        # Right-handed FLU angles: phi = +roll, theta = -pitch, psi = +yaw.
        phi0, th0, psi0 = math.radians(r0), math.radians(-p0), math.radians(y0)
        phil, thl, psil = math.radians(rl), math.radians(-pl), math.radians(yl)
        phih, thh, psih = math.radians(rh), math.radians(-ph), math.radians(yh)
        w_ref = [(phih - phil) / span, (thh - thl) / span, (psih - psil) / span]
        if t - h >= 0.0 and t + h <= self.duration_s:
            inv_h2 = 1.0 / (h * h)
            a_ref = [
                (phih - 2.0 * phi0 + phil) * inv_h2,
                (thh - 2.0 * th0 + thl) * inv_h2,
                (psih - 2.0 * psi0 + psil) * inv_h2,
            ]
        else:
            a_ref = [0.0, 0.0, 0.0]
        return (r0, p0, y0), w_ref, a_ref


class _HystereticOscillationDetector:
    """Measures sustained high-frequency attitude limit-cycle oscillation frequency (Hz) on roll/pitch."""

    def __init__(self, deadband_deg: float = 1.6):
        self.deadband = deadband_deg
        self.lpf = [0.0, 0.0]
        self.sign = [0, 0]
        self.cross_times: list[list[float]] = [[], []]
        self.peak_ac = [0.0, 0.0]

    def observe(self, t: float, h: float, err_roll_deg: float, err_pitch_deg: float) -> tuple[bool, float]:
        alpha = min(1.0, h / 0.35)
        triggered = False
        inst_hz = 0.0
        for axis, val in enumerate((err_roll_deg, err_pitch_deg)):
            self.lpf[axis] += (val - self.lpf[axis]) * alpha
            ac = val - self.lpf[axis]
            if abs(ac) > self.peak_ac[axis]:
                self.peak_ac[axis] = abs(ac)
            new_sign = 1 if ac >= self.deadband else (-1 if ac <= -self.deadband else 0)
            if new_sign != 0 and new_sign != self.sign[axis]:
                if self.sign[axis] != 0:
                    self.cross_times[axis].append(t)
                    times = self.cross_times[axis]
                    if len(times) >= 6:
                        span = times[-1] - times[-6]
                        if span > 1e-6:
                            hz = 2.5 / span
                            if hz >= 1.5:
                                triggered = True
                                inst_hz = max(inst_hz, hz)
                self.sign[axis] = new_sign
        return triggered, inst_hz

    def dominant_hz(self) -> float:
        best_hz = 0.0
        best_count = 0
        for axis in (0, 1):
            times = self.cross_times[axis]
            if len(times) >= 6 and self.peak_ac[axis] >= 2.5:
                span = times[-1] - times[0]
                if span > 1e-6:
                    hz = 0.5 * (len(times) - 1) / span
                    if len(times) > best_count and hz >= 1.2:
                        best_count = len(times)
                        best_hz = hz
        return round(best_hz, 3)


# ------------------------------------------------------------ 4. closed-loop 6-DoF screening

def _geodetic(xyz: list[float]) -> tuple[float, float, float]:
    lat0, lon0, alt0 = GEO_ORIGIN
    lat = lat0 + math.degrees(xyz[1] / EARTH_RADIUS_M)
    lon = lon0 + math.degrees(xyz[0] / (EARTH_RADIUS_M * math.cos(math.radians(lat0))))
    return round(lat, 10), round(lon, 10), round(alt0 + xyz[2], 4)


def _rotate_2d(vec: list[float] | tuple[float, float], deg: float) -> list[float]:
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return [c * vec[0] - s * vec[1], s * vec[0] + c * vec[1]]


def simulate_6dof_screening(
    rig: dict,
    drc: dict,
    audit: dict | None,
    definitions: dict,
    *,
    duration_s: float,
    dt_s: float,
    faults: list[dict],
    seed: int,
    param_text: str | None = None,
    mission_factory=None,
    couplings_fn=None,
    axis_cls=None,
    obstacles_fn=None,
    episodes_cls=None,
    domain_models: dict | None = None,
) -> dict:
    """Run closed-loop 6-DoF rigid-body screening across air, ground, surface, subsurface and space."""
    # Lazy relative import fallback if called standalone outside sitl_harness.
    if couplings_fn is None or axis_cls is None or episodes_cls is None or mission_factory is None:
        from .sitl_harness import DOMAIN as _DOM, Axis as _Axis, Episodes as _Ep, Mission as _Mission
        from .sitl_harness import couplings as _couplings, obstacles as _obstacles
        mission_factory = mission_factory or _Mission
        couplings_fn = couplings_fn or _couplings
        axis_cls = axis_cls or _Axis
        obstacles_fn = obstacles_fn or _obstacles
        episodes_cls = episodes_cls or _Ep
        domain_models = domain_models or _DOM

    chassis = definitions["chassis_defs"][rig["chassis"]]
    domain = chassis["domain"]
    max_speed = DOMAIN_MAX_SPEED_MPS.get(domain, 60.0)
    cage = deepcopy(rig["safety_cage"])
    notes: list[str] = []
    if not cage["enabled"]:
        cage = deepcopy(chassis["default_safety_cage"])
        notes.append("The rig cage is disabled; the chassis default cage is the verification envelope.")

    if domain == "space":
        alt_km = orbit_altitude_km(rig, orbit_altitude_km(chassis, DEFAULT_ORBIT_ALT_KM))
        ecl_frac = float(rig.get("eclipse_fraction", chassis.get("eclipse_fraction", DEFAULT_ECLIPSE_FRACTION)))
        mission = SpaceLvlhMission(cage, duration_s, altitude_km=alt_km, eclipse_fraction=ecl_frac)
        model = dict(speed=mission.orbital_speed_mps, accel=0.25, accel_z=0.25, drag=0.02,
                     kp=0.55, kd=1.2, ki=0.03, kp_z=0.55, kd_z=1.2, tau=0.05,
                     gust=0.002, sigma_z=0.02, obstacle_offset=6.0, detect_m=15.0, settle_s=3.0)
    else:
        mission = mission_factory(domain, cage)
        model = domain_models[domain]

    inertia_info = compute_inertia_tensor(rig, definitions)
    alloc_info = analyze_control_allocation(rig, definitions, inertia_info=inertia_info)
    gains, gains_source = extract_rate_control_gains(rig, param_text, domain=domain)
    elec = battery_electrical_model(rig, definitions, domain)
    c = couplings_fn(rig, drc, audit, definitions)

    rng = random.Random(seed)
    parts = rig["parts"]
    anchor = c["fc"] or parts[0]
    vehicle_part = anchor["part_id"]
    power_part_id = next((p["part_id"] for p in parts if p["kind"].startswith("battery")), vehicle_part)
    rw_part_id = next((p["part_id"] for p in parts if _is_reaction_wheel(p)), vehicle_part)

    applicable = []
    for f in faults:
        target = {
            "compass_emi_spike": c["compass"],
            "gnss_dropout": c["gnss"],
            "dvl_bottom_lock_loss": c["dvl"],
            "imu_vibration_clipping": c["imu"],
            "lidar_sector_occlusion": c["scanner"],
            "actuator_degradation": anchor,
        }[f["kind"]]
        if f["part_id"] is not None:
            target = next((p for p in parts if p["part_id"] == f["part_id"]), None)
        f["target"] = target["part_id"] if target else None
        f["applicable"] = target is not None
        if target is None:
            notes.append(f"{f['kind']}: no matching part on this rig; the fault has no effect.")
        applicable.append(f)
    active_faults = [f for f in applicable if f["applicable"]]

    mass_kg = inertia_info["mass_kg"]
    i_mat = inertia_info["inertia_kg_m2"]
    i_inv = inertia_info["inertia_inv_kg_m2"]
    cog = inertia_info["cog_xyz_m"]
    scale = float(rig["chassis_span_m"]) / float(chassis["default_span_m"])

    # Precompute nominal Flight Controller mixer (around nominal rotor center, unaware of off-center payload CoG!)
    # and true physical actuator matrix (around real composite CoG).
    rotors = chassis.get("rotors", ())
    z_rot_idx = [idx for idx, r in enumerate(rotors) if r["axis"] == "z"]
    x_rot_idx = [idx for idx, r in enumerate(rotors) if r["axis"] == "x"]
    n_z = len(z_rot_idx)
    hover_capable = domain == "air" and n_z >= 3 and (chassis.get("max_thrust_g") or 0) > 0
    if domain == "air" and not hover_capable:
        notes.append("Air chassis without vertical multirotor lift: aerodynamic 6-DoF bank-to-turn authority modeled.")

    b_true_z: list[list[float]] = []
    b_fc_pinv_3: list[list[float]] = []
    b_fc_yaw_col: list[float] = []
    tau_scale_xyz = [1.0, 1.0, 1.0]
    if hover_capable:
        b_full = alloc_info["effectiveness_matrix"]
        b_true_z = [[b_full[row][j] for j in z_rot_idx] for row in range(4)]
        per_rot_n = alloc_info["per_rotor_max_thrust_n"]
        nom_cx = sum(float(rotors[j]["pos_m"][0]) * scale for j in z_rot_idx) / n_z
        nom_cy = sum(float(rotors[j]["pos_m"][1]) * scale for j in z_rot_idx) / n_z
        b_fc = [[0.0] * n_z for _ in range(4)]
        for k, j in enumerate(z_rot_idx):
            r = rotors[j]
            rx = float(r["pos_m"][0]) * scale - nom_cx
            ry = float(r["pos_m"][1]) * scale - nom_cy
            b_fc[0][k] = per_rot_n
            b_fc[1][k] = per_rot_n * ry
            b_fc[2][k] = per_rot_n * (-rx)
            b_fc[3][k] = per_rot_n * YAW_DRAG_COEFF_M * (-float(r["dir"]))
        b_fc_pinv_4 = pseudo_inverse(b_fc)
        b_fc_pinv_3 = pseudo_inverse(b_fc[:3])
        b_fc_yaw_col = [b_fc_pinv_4[k][3] for k in range(n_z)]
        tau_scale_xyz = [
            max(0.05, sum(abs(b_fc[1][k]) for k in range(n_z))),
            max(0.05, sum(abs(b_fc[2][k]) for k in range(n_z))),
            max(0.02, sum(abs(b_fc[3][k]) for k in range(n_z))),
        ]
    elif domain == "space":
        b_rw = alloc_info["effectiveness_matrix"]
        rw_pinv = pseudo_inverse(b_rw) if b_rw and b_rw[0] else []
        rw_t_max = alloc_info["rw_max_torque_nm"] or DEFAULT_RW_MAX_TORQUE_NM
        tau_scale_xyz = [rw_t_max, rw_t_max, rw_t_max]
    else:
        b_rw, rw_pinv = [], []
        tau_scale_xyz = [max(0.2, 8.0 * i_mat[0][0]), max(0.2, 8.0 * i_mat[1][1]), max(0.2, 6.0 * i_mat[2][2])]

    # Fault notes consistent with sitl_harness.
    twr = c["twr"]
    for f in active_faults:
        if f["kind"] != "actuator_degradation":
            continue
        share = 1.0 - 0.7 * f["severity"]
        f["remaining_authority_share"] = round(share, 4)
        span_note = f"{f['start_s']:g} s to {f['end_s']:g} s"
        if hover_capable and twr is not None:
            trim_factor = (1.0 / (n_z * max(alloc_info["hover_per_rotor_fraction"]))) * twr if max(
                alloc_info["hover_per_rotor_fraction"], default=0.0) > 0 else twr
            left = trim_factor * share
            f["remaining_thrust_to_weight"] = round(left, 3)
            verdict = "the margin absorbs it apart from throttle" if left >= 1.25 else "little or no margin is left"
            notes.append(f"actuator_degradation: {left:.2f} thrust-to-weight remains from {span_note} "
                         f"(hover needs 1.00; {verdict}).")
        else:
            notes.append(f"actuator_degradation: {100 * share:.0f} % of the actuator authority remains from {span_note}.")

    sensors = dict(
        gnss=c["gnss"] is not None or domain == "space",
        baro=domain == "air",
        depth=domain == "subsurface",
        odom=domain == "ground",
        dvl=domain == "subsurface" and c["dvl"] is not None,
        usbl=domain == "subsurface" and c["usbl"] is not None,
        slam=domain == "ground" and c["scanner"] is not None,
    )
    if not c["gnss"] and domain != "space":
        notes.append("No GNSS receiver mounted: no absolute horizontal position source at the surface.")
    if domain == "subsurface" and not (sensors["dvl"] or sensors["usbl"]):
        notes.append("No DVL or USBL mounted: the submerged estimate dead-reckons on the IMU alone.")
    if domain == "space":
        if alloc_info["controllability_rank"] < 3:
            notes.append(f"Spacecraft reaction wheel rank is {alloc_info['controllability_rank']}/3: "
                         "underactuated 3-axis attitude control.")
        if not alloc_info["desaturation_capable"]:
            notes.append("No magnetorquer mounted: secular disturbance momentum cannot be unloaded from reaction wheels.")

    p = [mission.start[0], mission.start[1], mission.terrain(mission.start[0], mission.start[1])]
    v = [0.0, 0.0, 0.0]
    seabed = cage["bounds_m"]["z"][0] - 3.0
    est = [
        axis_cls(p[0], 0.12 if domain == "space" else 0.15, 0.04 if domain == "space" else 0.05),
        axis_cls(p[1], 0.12 if domain == "space" else 0.15, 0.04 if domain == "space" else 0.05),
        axis_cls(p[2], 0.01 if domain in ("air", "subsurface", "space") else 0.1, 0.01),
    ]
    pos_int = [0.0, 0.0, 0.0]

    # 6-DoF rotational state in right-handed FLU: Euler (phi, theta, psi) rad, angular rate omega (rad/s).
    if domain == "space":
        init_yaw_deg = mission.attitude_deg(0.0)[2]
    else:
        t_dep = getattr(mission, "takeoff", 0.0) if domain == "air" else getattr(mission, "dive_s", 0.0)
        p_dep0 = mission.position(t_dep)
        p_dep1 = mission.position(t_dep + 0.25)
        dx_dep, dy_dep = p_dep1[0] - p_dep0[0], p_dep1[1] - p_dep0[1]
        init_yaw_deg = math.degrees(math.atan2(dy_dep, dx_dep)) if math.hypot(dx_dep, dy_dep) > 1e-6 else 0.0
    phi, theta, psi = 0.0, 0.0, math.radians(init_yaw_deg)
    omega = [0.0, 0.0, 0.0]
    omega_meas = [0.0, 0.0, 0.0]
    omega_prev_meas = [0.0, 0.0, 0.0]
    rate_int = [0.0, 0.0, 0.0]

    u_rotors = list(alloc_info["hover_per_rotor_fraction"]) if hover_capable else []
    if hover_capable:
        u_rotors = [min(1.0, max(0.0, alloc_info["hover_per_rotor_fraction"][j])) for j in z_rot_idx]
    n_rw = alloc_info.get("reaction_wheel_count", 0) if domain == "space" else 0
    tau_rw_act = [0.0] * n_rw
    h_rw = [0.0] * n_rw
    envelope = []
    act_generic = [0.0, 0.0, 0.0]
    tau_generic_act = [0.0, 0.0, 0.0]

    soc_pct = elec["initial_soc_pct"]
    v_nom = elec["nominal_voltage_v"]
    r_int_ohm = elec["internal_resistance_mohm"] / 1000.0
    cap_wh = elec["capacity_wh"]
    min_voltage_v = v_nom
    max_voltage_sag_pct = 0.0
    min_soc_pct = soc_pct
    max_rw_momentum_pct = 0.0

    orbit_time_scale = (max(1.0, mission.orbital_period_s / duration_s) if domain == "space" else 1.0)

    yaw_err = 0.0
    yaw_ref_prev = init_yaw_deg
    gust = [0.0, 0.0, 0.0]
    multipath = [0.0, 0.0]
    accel_bias = [rng.gauss(0.0, 0.03) for _ in range(3)]
    reject_since = None
    world_obstacles = [] if domain == "space" else obstacles_fn(mission)
    sectors_static = c["blind"]

    steps_per_frame = max(1, math.ceil(dt_s / STEP_6DOF_S - 1e-9))
    h = dt_s / steps_per_frame
    total_frames = int(round(duration_s / dt_s))

    events: list[dict] = []
    frames: list[dict] = []
    records: list[dict] = []
    episodes = episodes_cls()
    osc_detector = _HystereticOscillationDetector(deadband_deg=1.5 if domain != "space" else 1.0)
    peaks = dict(gnss=0.0, mag=0.0, velocity=0.0, usbl=0.0)
    stats = dict(saturated=0, steps=0, rejections=0, resets=0, blind_encounters=0, clip_events=0,
                 events_omitted=0, breaches=0, breach_s=0.0, osc_events=0, rw_sat_events=0, brownout_events=0)
    errors: list[float] = []
    est_errors: list[float] = []
    attitude_errors: list[float] = []
    vertical_errors: list[float] = []
    max_heading = 0.0
    tilt_limit = cage["max_tilt_deg"]
    previous_sample = None
    blocked_since_frame = False

    trace = dict(
        t_s=[], roll_deg=[], pitch_deg=[], yaw_deg=[],
        roll_ref_deg=[], pitch_ref_deg=[], yaw_ref_deg=[],
        max_actuator_pct=[], voltage_v=[], soc_pct=[], rw_momentum_pct=[],
    )

    tracked_parts = [x for x in (c["gnss"], c["compass"], c["imu"], c["scanner"], c["dvl"], anchor) if x]
    statuses_ok = {x["part_id"]: "ok" for x in tracked_parts}
    statuses_ok[power_part_id] = "ok"
    statuses_ok[rw_part_id] = "ok"

    t = 0.0

    def emit(kind: str, pid: str | None, title: str, detail: str, hint: str, severity: str, xyz=None):
        if sum(e["kind"] == kind for e in events) >= 8:
            stats["events_omitted"] += 1
            return
        pose = dict(t_s=round(t, 6), real_xyz_m=[round(x, 4) for x in p])
        event(events, pose, kind, pid, title, detail, hint, severity, xyz)

    for b in c["blinded"]:
        emit("SENSOR_BLIND_ZONE", b["part_id"], "Sensor view blocked",
             f"{b['by']} blocks {b['pct']}% of the {b['part_id']} {b['cone'].replace('_', ' ')} for the whole mission.",
             "Move the occluding part out of the sensor field of view.", "warn")
    if c["gnss"] and c["hdop"] >= 2.0:
        emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS sky view degraded",
             f"Sky-cone occlusion raises HDOP to {c['hdop']:.2f} with {c['multipath_m']:.2f} m multipath bias.",
             "Raise the GNSS mast or relocate the occluding payload outside the upper sky cone.", "warn")

    tau_act = max(0.004, gains["actuator_tau_s"])
    tau_gyro = max(0.002, gains["gyro_tau_s"])
    kp_ang = (gains["kp_angle_roll"], gains["kp_angle_pitch"], gains["kp_angle_yaw"])
    kp_rat = (gains["kp_rate_roll"], gains["kp_rate_pitch"], gains["kp_rate_yaw"])
    ki_rat = (gains["ki_rate_roll"], gains["ki_rate_pitch"], gains["ki_rate_yaw"])
    kd_rat = (gains["kd_rate_roll"], gains["kd_rate_pitch"], gains["kd_rate_yaw"])

    hover_pwr_per_kg = float(chassis.get("hover_power_w_per_kg", 150.0) or 0.0)
    nominal_prop_w = mass_kg * hover_pwr_per_kg
    u0_hover = min(0.95, max(0.1, (mass_kg * G) / max(1e-3, n_z * alloc_info.get("per_rotor_max_thrust_n", 1.0)))) \
        if hover_capable else 0.35

    _sin, _cos, _sqrt = math.sin, math.cos, math.sqrt
    _atan2, _hypot = math.atan2, math.hypot
    _rad, _deg = math.radians, math.degrees
    _tau = 2.0 * math.pi
    _pi = math.pi

    total_steps = total_frames * steps_per_frame
    # Precompute mission position table on the integration grid (eliminates 3x redundant trajectory evaluations).
    pos_grid = [mission.position(s * h) for s in range(total_steps + 2)]
    inv_2h = 0.5 / h
    inv_h2 = 1.0 / (h * h)
    space_att_grid = None
    if domain == "space":
        att_pts = [mission.attitude_deg(s * h) for s in range(total_steps + 2)]
        rad_pts = [(_rad(r), _rad(-pt), _rad(yw)) for r, pt, yw in att_pts]
        space_att_grid = []
        for s in range(total_steps + 1):
            r0, p0_d, y0 = att_pts[s]
            ph0, th0, ps0 = rad_pts[s]
            phl, thl, psl = rad_pts[s - 1] if s > 0 else rad_pts[0]
            phh, thh, psh = rad_pts[s + 1]
            span_inv = inv_2h if s > 0 else (1.0 / h)
            wr = ((phh - phl) * span_inv, (thh - thl) * span_inv, (psh - psl) * span_inv)
            ar = (((phh - 2.0 * ph0 + phl) * inv_h2,
                   (thh - 2.0 * th0 + thl) * inv_h2,
                   (psh - 2.0 * ps0 + psl) * inv_h2) if s > 0 else (0.0, 0.0, 0.0))
            space_att_grid.append((r0, p0_d, y0, ph0, th0, ps0, wr, ar))

    gnss_steps = max(1, int(round(0.2 / h)))
    odom_steps = max(1, int(round(0.1 / h)))
    usbl_steps = max(1, int(round(1.0 / h)))
    slam_steps = max(1, int(round(0.5 / h)))

    armed_height = est[2].p
    load_ratio = max(1.0, c["load_ratio"])
    # Pre-draw prime-length table of true Gaussian N(0, 1) variates from the seeded RNG for <50 ms 60s execution.
    G_MOD = 4099
    g_tab = [rng.gauss(0.0, 1.0) for _ in range(G_MOD)]
    u_tab = [rng.random() for _ in range(1031)]
    gi = 0
    ui = 0
    sqrt_h = _sqrt(h)
    alpha_act = min(1.0, h / tau_act)
    alpha_gyro = min(1.0, h / tau_gyro)
    alpha_mag = min(1.0, 0.5 * h)
    i00, i01, i02 = i_mat[0]
    i10, i11, i12 = i_mat[1]
    i20, i21, i22 = i_mat[2]
    v00, v01, v02 = i_inv[0]
    v10, v11, v12 = i_inv[1]
    v20, v21, v22 = i_inv[2]
    est0, est1, est2 = est
    kp_xy, kd_xy, ki_pos, drag_c = model["kp"], model["kd"], model["ki"], model["drag"]
    kp_z, kd_z = model["kp_z"], model["kd_z"]
    ep_on = episodes.on
    q_imu = (0.08 * 2.0) ** 2 + 0.05
    q_h2 = q_imu * h * h
    q_h3_2 = 0.5 * q_imu * (h ** 3)
    q_h4_4 = 0.25 * q_imu * (h ** 4)
    half_h2 = 0.5 * h * h
    inv_u0 = 1.0 / max(0.08, u0_hover)
    tan_max_lean = math.tan(_rad(min(42.0, tilt_limit + 6.0)))
    kpa0, kpa1, kpa2 = kp_ang
    kpr0, kpr1, kpr2 = kp_rat
    kir0, kir1, kir2 = ki_rat
    kdr0, kdr1, kdr2 = kd_rat
    ts0, ts1, ts2 = tau_scale_xyz
    ab0, ab1, ab2 = accel_bias
    inv_h = 1.0 / h
    inv_3600_cap = (h / 3600.0) / max(1.0, cap_wh) * 100.0
    osc_alpha = min(1.0, h / 0.35)
    osc_db = osc_detector.deadband
    osc_lpf = osc_detector.lpf
    osc_sign = osc_detector.sign
    osc_times = osc_detector.cross_times
    osc_peak = osc_detector.peak_ac
    has_active_faults = bool(active_faults)
    has_scanner_sectors = c["scanner"] is not None and (bool(sectors_static) or any(
        f["kind"] == "lidar_sector_occlusion" for f in active_faults
    ))
    mag_bias_base = c["mag_bias_deg"]
    gust_strength = model["gust"] * sqrt_h
    gust_decay = 1.0 - h / 3.0
    avionics_w = elec["avionics_load_w"]
    inv_v_nom = 1.0 / v_nom
    v_floor = 0.40 * v_nom
    v_prev_floor = 0.45 * v_nom
    inv_mass = 1.0 / mass_kg
    weight_arm_thresh = mass_kg * G * 0.98
    weight_n_exact = mass_kg * G
    g_rot_scale = 0.016 * model["gust"] * mass_kg
    d00, d11, d22 = 0.04 * i00, 0.04 * i11, 0.04 * i22
    ri0, ri1, ri2 = rate_int
    wm0, wm1, wm2 = omega_meas
    wpm0, wpm1, wpm2 = omega_prev_meas
    wx, wy, wz = omega
    px, py, pz = p
    vx, vy, vz = v
    gx, gy, gz = gust
    pi0, pi1, pi2 = pos_int
    u_mean_prev = (sum(u_rotors) / n_z) if (hover_capable and u_rotors) else u0_hover
    b0_z = b_true_z[0] if hover_capable else ()
    b1_z = b_true_z[1] if hover_capable else ()
    b2_z = b_true_z[2] if hover_capable else ()
    b3_z = b_true_z[3] if hover_capable else ()

    for step in range(total_steps + 1):
        t = step * h
        n_mag0 = g_tab[gi]
        n_mag1 = g_tab[(gi + 1) % G_MOD]
        n_gx = g_tab[(gi + 2) % G_MOD]
        n_gy = g_tab[(gi + 3) % G_MOD]
        n_gz = g_tab[(gi + 4) % G_MOD]
        n_ax = g_tab[(gi + 5) % G_MOD]
        n_ay = g_tab[(gi + 6) % G_MOD]
        n_az = g_tab[(gi + 7) % G_MOD]
        gi = (gi + 8) % G_MOD

        ref_p = pos_grid[step]
        p_next = pos_grid[step + 1]
        if step > 0:
            p_prev = pos_grid[step - 1]
            rv0 = (p_next[0] - p_prev[0]) * inv_2h
            rv1 = (p_next[1] - p_prev[1]) * inv_2h
            rv2 = (p_next[2] - p_prev[2]) * inv_2h
            ra0 = (p_next[0] - 2.0 * ref_p[0] + p_prev[0]) * inv_h2
            ra1 = (p_next[1] - 2.0 * ref_p[1] + p_prev[1]) * inv_h2
            ra2 = (p_next[2] - 2.0 * ref_p[2] + p_prev[2]) * inv_h2
        else:
            rv0 = (p_next[0] - ref_p[0]) * inv_h
            rv1 = (p_next[1] - ref_p[1]) * inv_h
            rv2 = (p_next[2] - ref_p[2]) * inv_h
            ra0 = ra1 = ra2 = 0.0

        # Active injected faults at time t.
        degrade = 1.0
        spike = 0.0
        vibration = 0.0
        gnss_lost = False
        dvl_lost = False
        sectors = sectors_static
        has_gnss_fault = False
        has_dvl_fault = False
        if has_active_faults:
            u_rand0 = u_tab[ui]
            u_rand1 = u_tab[(ui + 1) % 1031]
            ui = (ui + 2) % 1031
            deg_max = 0.0
            spk_max = 0.0
            vib_max = 0.0
            dyn_sectors = None
            for f in active_faults:
                if not (f["start_s"] <= t < f["end_s"]):
                    continue
                fk = f["kind"]
                sev = f["severity"]
                if fk == "actuator_degradation" and sev > deg_max:
                    deg_max = sev
                elif fk == "compass_emi_spike" and sev > spk_max:
                    spk_max = sev
                elif fk == "imu_vibration_clipping" and sev > vib_max:
                    vib_max = sev
                elif fk == "gnss_dropout":
                    has_gnss_fault = True
                    if u_rand0 < sev:
                        gnss_lost = True
                elif fk == "dvl_bottom_lock_loss":
                    has_dvl_fault = True
                    if u_rand1 < sev:
                        dvl_lost = True
                elif fk == "lidar_sector_occlusion":
                    if dyn_sectors is None:
                        dyn_sectors = list(sectors_static)
                    dyn_sectors.append(dict(part_id=f["target"], center_deg=f["azimuth_deg"],
                                            width_deg=180.0 * sev, source="fault"))
            degrade = 1.0 - 0.7 * deg_max
            spike = 45.0 * spk_max
            vibration = vib_max
            if dyn_sectors is not None:
                sectors = dyn_sectors

        # Outer navigation / position PID loop.
        err0 = ref_p[0] - est0.p
        err1 = ref_p[1] - est1.p
        pi0 += err0 * h
        pi1 += err1 * h
        pi0 = -4.0 if pi0 < -4.0 else (4.0 if pi0 > 4.0 else pi0)
        pi1 = -4.0 if pi1 < -4.0 else (4.0 if pi1 > 4.0 else pi1)
        cmd0 = ra0 + kp_xy * err0 + kd_xy * (rv0 - est0.v) + ki_pos * pi0 + drag_c * rv0
        cmd1 = ra1 + kp_xy * err1 + kd_xy * (rv1 - est1.v) + ki_pos * pi1 + drag_c * rv1
        if domain in ("ground", "surface"):
            cmd2 = 0.0
        else:
            err2 = ref_p[2] - est2.p
            pi2 += err2 * h
            pi2 = -4.0 if pi2 < -4.0 else (4.0 if pi2 > 4.0 else pi2)
            cmd2 = ra2 + kp_z * err2 + kd_z * (rv2 - est2.v) + ki_pos * pi2 + drag_c * rv2
        if domain == "subsurface":
            cmd2 -= c["buoyancy_accel"]
        elif domain == "ground":
            grade_est = (mission.terrain(est0.p + 0.05, est1.p) - mission.terrain(est0.p - 0.05, est1.p)) * 10.0
            cmd0 += G * _sin(math.atan(grade_est))

        # Battery OCV & voltage thrust scaling from prior terminal state.
        ocv_scale = 1.0 if soc_pct >= 25.0 else max(0.55, 0.70 + 0.30 * (soc_pct / 25.0))
        v_ocv = v_nom * ocv_scale

        saturated = False
        max_act_pct = 0.0
        yaw_scale = 1.0
        rw_pct_now = 0.0
        brownout_now = False

        if domain == "space":
            omega[0], omega[1], omega[2] = wx, wy, wz
            omega_meas[0], omega_meas[1], omega_meas[2] = wm0, wm1, wm2
            omega_prev_meas[0], omega_prev_meas[1], omega_prev_meas[2] = wpm0, wpm1, wpm2
            rate_int[0], rate_int[1], rate_int[2] = ri0, ri1, ri2
            p[0], p[1], p[2] = px, py, pz
            v[0], v[1], v[2] = vx, vy, vz
            gust[0], gust[1], gust[2] = gx, gy, gz
            cmd = [cmd0, cmd1, cmd2]
            roll_ref_deg, pitch_ref_deg, yaw_ref_deg, phi_ref, theta_ref, psi_ref, w_ref, alpha_ref = space_att_grid[step]

            e_ang = [
                (phi_ref - phi + _pi) % _tau - _pi,
                (theta_ref - theta + _pi) % _tau - _pi,
                (psi_ref - (psi - _rad(yaw_err)) + _pi) % _tau - _pi,
            ]
            w_cmd = [
                w_ref[k] + max(-0.12, min(0.12, kp_ang[k] * e_ang[k]))
                for k in range(3)
            ]
            e_rate = [w_cmd[k] - omega_meas[k] for k in range(3)]
            d_meas = [(omega_meas[k] - omega_prev_meas[k]) / h if step > 0 else 0.0 for k in range(3)]
            omega_prev_meas = list(omega_meas)

            # Feedforward I * alpha_ref + omega_ref x (I * omega_ref) plus rate PID.
            i_wref = _mat3_vec(i_mat, w_ref)
            ff_tau = [a + b for a, b in zip(_mat3_vec(i_mat, alpha_ref), _cross3(w_ref, i_wref))]
            tau_des = [0.0, 0.0, 0.0]
            for k in range(3):
                rate_int[k] = max(-0.4, min(0.4, rate_int[k] + e_rate[k] * h))
                pid_norm = kp_rat[k] * e_rate[k] + ki_rat[k] * rate_int[k] - kd_rat[k] * d_meas[k]
                tau_des[k] = ff_tau[k] + tau_scale_xyz[k] * pid_norm

            # Allocate across mounted reaction wheels with torque & momentum saturation.
            tau_body_rw = [0.0, 0.0, 0.0]
            wheel_axes = alloc_info["reaction_wheel_axes"]
            wheel_t_max = alloc_info["wheel_max_torques_nm"]
            wheel_h_max = alloc_info["wheel_max_momenta_nms"]
            power_scale = 0.25 if soc_pct < 12.0 else (0.65 if soc_pct < SPACE_SOC_BROWNOUT_PCT else 1.0)
            if n_rw > 0 and rw_pinv:
                u_norm = _mat_vec(rw_pinv, tau_des)
                for j in range(n_rw):
                    t_lim = wheel_t_max[j] * degrade * power_scale
                    u_j = u_norm[j]
                    if abs(u_j) > 1.0:
                        saturated = True
                    tau_cmd_j = max(-t_lim, min(t_lim, u_j * wheel_t_max[j] * degrade * power_scale))
                    tau_rw_act[j] += (tau_cmd_j - tau_rw_act[j]) * min(1.0, h / tau_act)
                    # Angular momentum conservation: dh_wheel/dt = -tau_body_from_wheel.
                    h_max_j = max(1e-6, wheel_h_max[j])
                    h_next = h_rw[j] - tau_rw_act[j] * h
                    if h_next > h_max_j:
                        tau_rw_act[j] = (h_rw[j] - h_max_j) / h
                        h_next = h_max_j
                        saturated = True
                    elif h_next < -h_max_j:
                        tau_rw_act[j] = (h_rw[j] + h_max_j) / h
                        h_next = -h_max_j
                        saturated = True
                    h_rw[j] = h_next
                    pct_j = 100.0 * abs(h_rw[j]) / h_max_j
                    if pct_j > rw_pct_now:
                        rw_pct_now = pct_j
                    act_pct_j = 100.0 * abs(tau_rw_act[j]) / max(1e-9, wheel_t_max[j])
                    if act_pct_j > max_act_pct:
                        max_act_pct = min(100.0, act_pct_j)
                    ax = wheel_axes[j]
                    tau_body_rw[0] += ax[0] * tau_rw_act[j]
                    tau_body_rw[1] += ax[1] * tau_rw_act[j]
                    tau_body_rw[2] += ax[2] * tau_rw_act[j]
            else:
                saturated = True

            # Secular LEO environmental + CoG-offset + parasitic thruster disturbance scaled over one orbit pass.
            cog_off_m = _norm3(cog)
            cog_lim = float(chassis.get("cog_limit_m", 0.03) or 0.03)
            cog_ratio_3d = cog_off_m / max(0.005, cog_lim)
            parasitic = alloc_info["parasitic_cog_torque_xyz_nm"]
            tau_sec_raw = [
                2.2e-6 + 5.8e-6 * cog_ratio_3d + 0.002 * parasitic[0],
                1.8e-6 + 4.4e-6 * cog_ratio_3d + 0.002 * parasitic[1],
                1.4e-6 + 3.0e-6 * cog_ratio_3d + 0.002 * parasitic[2],
            ]
            tau_ext = [orbit_time_scale * v_s for v_s in tau_sec_raw]

            # Magnetorquer cross-product momentum unloading perpendicular to inclined LEO geomagnetic dipole B(t).
            mtq_power_w = 0.0
            if alloc_info["desaturation_capable"] and n_rw > 0:
                orb_phase = 2.0 * math.pi * (t / max(1.0, duration_s))
                b_field = _unit3([
                    math.cos(orb_phase),
                    0.78 * math.sin(orb_phase),
                    -0.62 * math.sin(orb_phase + 0.5),
                ])
                h_body = [0.0, 0.0, 0.0]
                for j in range(n_rw):
                    ax = wheel_axes[j]
                    h_body[0] += ax[0] * h_rw[j]
                    h_body[1] += ax[1] * h_rw[j]
                    h_body[2] += ax[2] * h_rw[j]
                # Desired unloading external torque tau_mtq = -k_dump * h_body so PID drives dh_rw/dt = -k_dump * h_rw.
                mtq_lim = min(0.75 * (alloc_info["rw_max_torque_nm"] or DEFAULT_RW_MAX_TORQUE_NM),
                              orbit_time_scale * alloc_info["mtq_max_torque_nm"]) * power_scale
                k_dump = 0.16
                des_dump = [-k_dump * h_body[k] for k in range(3)]
                # Project perpendicular to local B-field: (I - b b^T) des_dump = (b x des_dump) x b.
                b_dot = _dot3(des_dump, b_field)
                perp = [des_dump[k] - b_dot * b_field[k] for k in range(3)]
                perp_n = _norm3(perp)
                if perp_n > mtq_lim > 0.0:
                    perp = [perp[k] * (mtq_lim / perp_n) for k in range(3)]
                for k in range(3):
                    tau_ext[k] += perp[k]
                mtq_power_w = 1.2 * (min(perp_n, mtq_lim) / max(mtq_lim, 1e-9))

            i_omega = _mat3_vec(i_mat, omega)
            gyro_c = _cross3(omega, i_omega)
            rhs = [
                tau_body_rw[0] + tau_ext[0] - gyro_c[0] - 0.0004 * omega[0],
                tau_body_rw[1] + tau_ext[1] - gyro_c[1] - 0.0004 * omega[1],
                tau_body_rw[2] + tau_ext[2] - gyro_c[2] - 0.0004 * omega[2],
            ]
            w_dot = _mat3_vec(i_inv, rhs)
            for k in range(3):
                omega_meas[k] += (omega[k] - omega_meas[k]) * min(1.0, h / tau_gyro)
                omega[k] = max(-4.0, min(4.0, omega[k] + w_dot[k] * h))

            # Euler angle kinematics.
            c_phi, s_phi = math.cos(phi), math.sin(phi)
            c_th = math.cos(theta)
            c_th_safe = math.copysign(max(0.08, abs(c_th)), c_th)
            t_th = math.sin(theta) / c_th_safe
            phi += (omega[0] + (omega[1] * s_phi + omega[2] * c_phi) * t_th) * h
            theta = max(-1.48, min(1.48, theta + (omega[1] * c_phi - omega[2] * s_phi) * h))
            psi = _wrap_rad(psi + ((omega[1] * s_phi + omega[2] * c_phi) / c_th_safe) * h)

            roll_deg = math.degrees(phi)
            pitch_deg = math.degrees(-theta)
            yaw_true = _wrap_deg(math.degrees(psi))
            throttle = max_act_pct / 100.0

            # LVLH translational station-keeping dynamics.
            ah = model["accel"] * degrade * power_scale
            horiz = _rotate_2d(cmd[:2], -yaw_err)
            fh = math.hypot(horiz[0], horiz[1])
            if fh > ah:
                horiz = [horiz[0] * ah / fh, horiz[1] * ah / fh]
            az = max(-ah, min(ah, cmd[2]))
            applied = [horiz[0], horiz[1], az]
            for i in range(3):
                act_generic[i] += (applied[i] - act_generic[i]) * min(1.0, h / 0.08)
                gust[i] += -gust[i] * h / 5.0 + model["gust"] * math.sqrt(h) * (n_gx if i == 0 else n_gy if i == 1 else n_gz)
                a_i = act_generic[i] - model["drag"] * v[i] + gust[i]
                v[i] = max(-max_speed, min(max_speed, v[i] + a_i * h))
                p[i] += v[i] * h
            a_true = [act_generic[i] - model["drag"] * v[i] + gust[i] for i in range(3)]

            # Sunlit vs eclipse solar array power and orbital SOC integration.
            point_err_rad = math.sqrt(e_ang[0] * e_ang[0] + e_ang[1] * e_ang[1] + 0.25 * e_ang[2] * e_ang[2])
            sun_cosine = max(0.0, math.cos(min(math.pi / 2.0, point_err_rad)))
            p_solar = elec["solar_power_w"] * sun_cosine if mission.is_sunlit(t) else 0.0
            rw_power_w = 1.5 + 4.5 * (max_act_pct / 100.0) + 2.0 * (rw_pct_now / 100.0)
            p_load = elec["avionics_load_w"] + rw_power_w + mtq_power_w
            p_net_batt = p_load - p_solar  # positive = discharging battery
            d_soc = -(p_net_batt * (h * orbit_time_scale / 3600.0) / max(1.0, cap_wh)) * 100.0
            soc_pct = max(0.0, min(100.0, soc_pct + d_soc))
            current_a = p_net_batt / max(1.0, v_nom)
            v_term = max(0.35 * v_nom, min(1.08 * v_nom, v_ocv - current_a * r_int_ohm))
            brownout_now = soc_pct < SPACE_SOC_BROWNOUT_PCT

            if rw_pct_now > max_rw_momentum_pct:
                max_rw_momentum_pct = rw_pct_now
            episodes.t = t
            if episodes.rise("rw_sat", rw_pct_now >= 98.5):
                stats["rw_sat_events"] += 1
                emit("MOMENTUM_SATURATION", rw_part_id, "Reaction wheel momentum saturated",
                     f"Reaction wheel stored momentum reached {rw_pct_now:.1f}% of capacity "
                     f"({alloc_info['rw_max_momentum_nms']:.3f} N*m*s); pointing authority lost.",
                     "Add 3-axis magnetorquer desaturation and balance the spacecraft CoG.", "error")
            elif rw_pct_now < 90.0:
                episodes.rise("rw_sat", False)
            wx, wy, wz = omega
            wm0, wm1, wm2 = omega_meas
            wpm0, wpm1, wpm2 = omega_prev_meas
            ri0, ri1, ri2 = rate_int
            px, py, pz = p
            vx, vy, vz = v
            gx, gy, gz = gust

        else:
            # Terrestrial 6-DoF domains: air, ground, surface, subsurface.
            speed_ref = _hypot(rv0, rv1)
            yaw_ref_deg = _deg(_atan2(rv1, rv0)) if speed_ref > 0.05 else yaw_ref_prev
            yaw_rate_ref_rad = _rad(((yaw_ref_deg - yaw_ref_prev + 180.0) % 360.0 - 180.0) * inv_h) if step > 0 else 0.0
            yaw_ref_prev = yaw_ref_deg

            # Controller operates in its estimated heading frame (psi_est = psi + radians(yaw_err)).
            psi_est_rad = psi + _rad(yaw_err)
            cpe, spe = _cos(psi_est_rad), _sin(psi_est_rad)
            bx_cmd = cpe * cmd0 + spe * cmd1
            by_cmd = -spe * cmd0 + cpe * cmd1

            if hover_capable:
                # Estimate prior terminal voltage sag to scale available motor thrust realistically.
                ru_prev = u_mean_prev * inv_u0
                p_est_w = avionics_w + nominal_prop_w * (ru_prev * _sqrt(ru_prev))
                v_prev = v_ocv - (p_est_w * inv_v_nom) * r_int_ohm
                if v_prev < v_prev_floor:
                    v_prev = v_prev_floor
                vr = v_prev * inv_v_nom
                v_thrust_scale = 1.0 if vr >= 1.0 else (0.35 if vr <= 0.43 else vr * _sqrt(_sqrt(vr)))

                a_up = G + cmd2
                if a_up < 0.5:
                    a_up = 0.5
                a_fwd = bx_cmd
                a_left = by_cmd
                a_horiz = _hypot(a_fwd, a_left)
                max_horiz = a_up * tan_max_lean
                if a_horiz > max_horiz:
                    scale_h = max_horiz / a_horiz
                    a_fwd *= scale_h
                    a_left *= scale_h
                    saturated = True

                # Right-handed FLU desired tilt: theta_ref > 0 pitches nose down (+a_fwd); phi_ref < 0 banks left (+a_left).
                theta_ref = _atan2(a_fwd, a_up)
                hypot_fu = _hypot(a_fwd, a_up)
                phi_ref = -_atan2(a_left, hypot_fu)
                psi_ref = _rad(yaw_ref_deg)
                roll_ref_deg = _deg(phi_ref)
                pitch_ref_deg = _deg(-theta_ref)

                fz_cmd = mass_kg * _hypot(a_left, hypot_fu)

                ea0 = (phi_ref - phi + _pi) % _tau - _pi
                ea1 = (theta_ref - theta + _pi) % _tau - _pi
                ea2 = (psi_ref - psi_est_rad + _pi) % _tau - _pi
                wc0 = kpa0 * ea0
                wc0 = -4.5 if wc0 < -4.5 else (4.5 if wc0 > 4.5 else wc0)
                wc1 = kpa1 * ea1
                wc1 = -4.5 if wc1 < -4.5 else (4.5 if wc1 > 4.5 else wc1)
                wc2_fb = kpa2 * ea2
                wc2_fb = -2.5 if wc2_fb < -2.5 else (2.5 if wc2_fb > 2.5 else wc2_fb)
                wc2 = yaw_rate_ref_rad + wc2_fb

                er0 = wc0 - wm0
                er1 = wc1 - wm1
                er2 = wc2 - wm2
                if step > 0:
                    dm0 = (wm0 - wpm0) * inv_h
                    dm1 = (wm1 - wpm1) * inv_h
                    dm2 = (wm2 - wpm2) * inv_h
                else:
                    dm0 = dm1 = dm2 = 0.0
                wpm0, wpm1, wpm2 = wm0, wm1, wm2

                airborne_now = pz > 0.002 or fz_cmd > weight_arm_thresh
                if airborne_now:
                    ri0 += er0 * h
                    ri1 += er1 * h
                    ri2 += er2 * h
                    ri0 = -0.45 if ri0 < -0.45 else (0.45 if ri0 > 0.45 else ri0)
                    ri1 = -0.45 if ri1 < -0.45 else (0.45 if ri1 > 0.45 else ri1)
                    ri2 = -0.45 if ri2 < -0.45 else (0.45 if ri2 > 0.45 else ri2)
                tc0 = ts0 * (kpr0 * er0 + kir0 * ri0 - kdr0 * dm0)
                tc1 = ts1 * (kpr1 * er1 + kir1 * ri1 - kdr1 * dm1)
                tc2 = ts2 * (kpr2 * er2 + kir2 * ri2 - kdr2 * dm2)

                # Allocate [Fz_cmd, tau_x_cmd, tau_y_cmd] first (roll/pitch priority), then layer yaw.
                yaw_scale = 1.0
                u_rp = [0.0] * n_z
                for k in range(n_z):
                    row_p = b_fc_pinv_3[k]
                    uk_rp = row_p[0] * fz_cmd + row_p[1] * tc0 + row_p[2] * tc1
                    u_rp[k] = uk_rp
                    if uk_rp < 0.0 or uk_rp > 1.0:
                        saturated = True
                    dy = b_fc_yaw_col[k] * tc2
                    if dy > 1e-9 and uk_rp + dy > 1.0:
                        ys = (1.0 - uk_rp) / dy
                        if ys < yaw_scale:
                            yaw_scale = 0.0 if ys < 0.0 else ys
                    elif dy < -1e-9 and uk_rp + dy < 0.0:
                        ys = -uk_rp / dy
                        if ys < yaw_scale:
                            yaw_scale = 0.0 if ys < 0.0 else ys

                # First-order motor/ESC spin-up lag + degradation & dynamic voltage thrust scaling.
                u_sum = 0.0
                p_prop_acc = 0.0
                max_act_pct = 0.0
                eff_scale = degrade * v_thrust_scale
                fz_true = 0.0
                tx_true = 0.0
                ty_true = 0.0
                tz_true = 0.0
                ytc = yaw_scale * tc2
                for k in range(n_z):
                    uk_raw = u_rp[k] + b_fc_yaw_col[k] * ytc
                    uk_cmd = 0.0 if uk_raw < 0.0 else (1.0 if uk_raw > 1.0 else uk_raw)
                    if uk_cmd > max_act_pct:
                        max_act_pct = uk_cmd
                    uk = u_rotors[k] + (uk_cmd - u_rotors[k]) * alpha_act
                    u_rotors[k] = uk
                    u_sum += uk
                    ratio_u = uk * inv_u0
                    p_prop_acc += ratio_u * _sqrt(ratio_u)
                    ue = uk * eff_scale
                    fz_true += b0_z[k] * ue
                    tx_true += b1_z[k] * ue
                    ty_true += b2_z[k] * ue
                    tz_true += b3_z[k] * ue
                u_mean_prev = u_sum / n_z
                max_act_pct *= 100.0
                if max_act_pct >= 99.9:
                    saturated = True

                fx_true = 0.0
                if x_rot_idx and speed_ref > 0.2:
                    fx_true = min(mass_kg * (a_fwd if a_fwd > 0.0 else 0.0) * 0.25,
                                  0.2 * alloc_info["per_rotor_max_thrust_n"])

                # Electrical load & terminal voltage sag from actual rotor effort.
                p_total_w = avionics_w + nominal_prop_w * (p_prop_acc / n_z)
                current_a = p_total_w * inv_v_nom
                v_term = v_ocv - current_a * r_int_ohm
                if v_term < v_floor:
                    v_term = v_floor
                soc_pct -= p_total_w * inv_3600_cap
                if soc_pct < 0.0:
                    soc_pct = 0.0
                throttle = u_mean_prev * inv_u0 * 0.35
                if throttle > 1.0:
                    throttle = 1.0

                # Integrate 3-axis Euler rigid-body rotational dynamics.
                if not airborne_now and pz <= 0.0 and fz_true <= weight_n_exact:
                    phi = theta = 0.0
                    wx = wy = wz = 0.0
                    wm0 = wm1 = wm2 = 0.0
                else:
                    iw0 = i00 * wx + i01 * wy + i02 * wz
                    iw1 = i10 * wx + i11 * wy + i12 * wz
                    iw2 = i20 * wx + i21 * wy + i22 * wz
                    rhs0 = tx_true + g_rot_scale * n_gx - (wy * iw2 - wz * iw1) - d00 * wx
                    rhs1 = ty_true + g_rot_scale * n_gy - (wz * iw0 - wx * iw2) - d11 * wy
                    rhs2 = tz_true + 0.375 * g_rot_scale * n_gz - (wx * iw1 - wy * iw0) - d22 * wz
                    wd0 = v00 * rhs0 + v01 * rhs1 + v02 * rhs2
                    wd1 = v10 * rhs0 + v11 * rhs1 + v12 * rhs2
                    wd2 = v20 * rhs0 + v21 * rhs1 + v22 * rhs2
                    wm0 += (wx - wm0) * alpha_gyro
                    wm1 += (wy - wm1) * alpha_gyro
                    wm2 += (wz - wm2) * alpha_gyro
                    nw0 = wx + wd0 * h
                    nw1 = wy + wd1 * h
                    nw2 = wz + wd2 * h
                    wx = -25.0 if nw0 < -25.0 else (25.0 if nw0 > 25.0 else nw0)
                    wy = -25.0 if nw1 < -25.0 else (25.0 if nw1 > 25.0 else nw1)
                    wz = -25.0 if nw2 < -25.0 else (25.0 if nw2 > 25.0 else nw2)
                    c_phi, s_phi = _cos(phi), _sin(phi)
                    c_th = _cos(theta)
                    c_th_safe = (0.08 if c_th >= 0.0 else -0.08) if -0.08 < c_th < 0.08 else c_th
                    wyz = wy * s_phi + wz * c_phi
                    n_phi = phi + (wx + wyz * (_sin(theta) / c_th_safe)) * h
                    phi = -1.52 if n_phi < -1.52 else (1.52 if n_phi > 1.52 else n_phi)
                    n_th = theta + (wy * c_phi - wz * s_phi) * h
                    theta = -1.48 if n_th < -1.48 else (1.48 if n_th > 1.48 else n_th)
                    psi = (psi + (wyz / c_th_safe) * h + _pi) % _tau - _pi

                roll_deg = _deg(phi)
                pitch_deg = _deg(-theta)
                yaw_true = (_deg(psi) + 180.0) % 360.0 - 180.0
                # Direct Rz(psi) * Ry(theta) * Rx(phi) body-to-world force transform.
                cp_r, sp_r = _cos(phi), _sin(phi)
                ct_r, st_r = _cos(theta), _sin(theta)
                cy_r, sy_r = _cos(psi), _sin(psi)
                fw0 = (cy_r * ct_r) * fx_true + (cy_r * st_r * cp_r + sy_r * sp_r) * fz_true
                fw1 = (sy_r * ct_r) * fx_true + (sy_r * st_r * cp_r - cy_r * sp_r) * fz_true
                fw2 = (-st_r) * fx_true + (ct_r * cp_r) * fz_true
                gx = gx * gust_decay + gust_strength * n_gx
                gy = gy * gust_decay + gust_strength * n_gy
                gz = gz * gust_decay + gust_strength * n_gz
                at0 = fw0 * inv_mass - drag_c * vx + gx
                at1 = fw1 * inv_mass - drag_c * vy + gy
                at2 = fw2 * inv_mass - G - drag_c * vz + gz
            else:
                omega[0], omega[1], omega[2] = wx, wy, wz
                omega_meas[0], omega_meas[1], omega_meas[2] = wm0, wm1, wm2
                omega_prev_meas[0], omega_prev_meas[1], omega_prev_meas[2] = wpm0, wpm1, wpm2
                rate_int[0], rate_int[1], rate_int[2] = ri0, ri1, ri2
                p[0], p[1], p[2] = px, py, pz
                v[0], v[1], v[2] = vx, vy, vz
                gust[0], gust[1], gust[2] = gx, gy, gz
                cmd = [cmd0, cmd1, cmd2]
                body_xy_cmd = [bx_cmd, by_cmd]
                psi_est_deg = (_deg(psi_est_rad) + 180.0) % 360.0 - 180.0
                # Fixed-wing air, ground UGV, surface USV, subsurface ROV/AUV with 3x3 rigid-body attitude dynamics.
                accel_h = (model["accel"] if model["accel"] is not None else 3.0)
                if domain != "air":
                    accel_h *= min(1.0, 2.0 / load_ratio)
                accel_z = (model["accel_z"] if model["accel_z"] is not None else 3.0)
                if domain == "subsurface":
                    accel_z *= min(1.0, 2.0 / load_ratio)
                trim_share = 1.0 - min(0.55, 0.1 * c["cog_ratio"])

                i_prev_a = (elec["avionics_load_w"] + 0.6 * nominal_prop_w) / v_nom
                v_prev = max(0.45 * v_nom, v_ocv - i_prev_a * r_int_ohm)
                v_scale = max(0.4, min(1.0, v_prev / v_nom))

                ah = accel_h * degrade * trim_share * v_scale
                world_xy = _rotate_2d(body_xy_cmd, math.degrees(psi))
                fh = math.hypot(world_xy[0], world_xy[1])
                if fh > ah:
                    world_xy = [world_xy[0] * ah / fh, world_xy[1] * ah / fh]
                    saturated = True
                az = 0.0
                if domain in ("subsurface", "air"):
                    az = cmd[2]
                    lim_z = accel_z * degrade * v_scale
                    if abs(az) > lim_z:
                        az = math.copysign(lim_z, az)
                        saturated = True
                throttle = min(1.0, max(fh / max(ah, 1e-9), abs(az) / max(accel_z, 1e-9)))
                max_act_pct = min(100.0, 100.0 * throttle)
                applied = [world_xy[0], world_xy[1], az]

                # Reference roll/pitch: terrain slope for UGV, coordinated bank for fixed-wing, level for USV/UUV.
                if domain == "ground":
                    slope_here = (mission.terrain(p[0] + 0.05, p[1]) - mission.terrain(p[0] - 0.05, p[1])) / 0.1
                    pitch_ref_deg = math.degrees(math.atan(slope_here)) * math.cos(psi)
                    roll_ref_deg = -math.degrees(math.atan(slope_here)) * math.sin(psi)
                elif domain == "air":
                    roll_ref_deg = -math.degrees(math.atan2(body_xy_cmd[1], G))
                    pitch_ref_deg = math.degrees(math.atan2(az, max(1.0, speed_ref)))
                else:
                    roll_ref_deg = 0.0
                    pitch_ref_deg = 0.0

                phi_ref = math.radians(roll_ref_deg)
                theta_ref = math.radians(-pitch_ref_deg)
                psi_ref = math.radians(yaw_ref_deg)
                e_ang = [
                    _wrap_rad(phi_ref - phi),
                    _wrap_rad(theta_ref - theta),
                    _wrap_rad(psi_ref - math.radians(psi_est_deg)),
                ]
                w_cmd = [
                    kp_ang[0] * e_ang[0],
                    kp_ang[1] * e_ang[1],
                    yaw_rate_ref_rad + kp_ang[2] * e_ang[2],
                ]
                e_rate = [w_cmd[k] - omega_meas[k] for k in range(3)]
                d_meas = [(omega_meas[k] - omega_prev_meas[k]) / h if step > 0 else 0.0 for k in range(3)]
                omega_prev_meas = list(omega_meas)

                # Hydrostatic / suspension restoring torque + active rate control.
                tau_rest = [0.0, 0.0, 0.0]
                if domain == "subsurface" and c["metacentric_m"] is not None:
                    gm_stiff = mass_kg * G * c["metacentric_m"] * 8.0
                    tau_rest[0] = -gm_stiff * math.sin(phi)
                    tau_rest[1] = -gm_stiff * math.sin(theta)
                elif domain in ("ground", "surface"):
                    k_surf = 35.0 * i_mat[0][0]
                    tau_rest[0] = -k_surf * (phi - phi_ref) - 0.35 * mass_kg * body_xy_cmd[1] * max(0.05, cog[2])
                    tau_rest[1] = -k_surf * (theta - theta_ref)

                active_axes = (0, 1, 2) if domain == "air" else ((2,) if domain in ("ground", "surface") else (0, 1, 2))
                for k in range(3):
                    if k in active_axes:
                        rate_int[k] = max(-0.4, min(0.4, rate_int[k] + e_rate[k] * h))
                        u_k = max(-1.0, min(1.0, kp_rat[k] * e_rate[k] + ki_rat[k] * rate_int[k] - kd_rat[k] * d_meas[k]))
                        if abs(u_k) >= 0.999:
                            saturated = True
                        cmd_t = tau_scale_xyz[k] * u_k * degrade
                        if domain == "subsurface" and k < 2:
                            cmd_t *= 0.25
                    else:
                        cmd_t = 0.0
                    tau_generic_act[k] += (cmd_t - tau_generic_act[k]) * min(1.0, h / tau_act)

                i_omega = _mat3_vec(i_mat, omega)
                gyro_c = _cross3(omega, i_omega)
                d_damp = 4.5 if domain in ("ground", "surface", "subsurface") else 0.4
                rhs = [
                    tau_generic_act[0] + tau_rest[0] - gyro_c[0] - d_damp * i_mat[0][0] * omega[0],
                    tau_generic_act[1] + tau_rest[1] - gyro_c[1] - d_damp * i_mat[1][1] * omega[1],
                    tau_generic_act[2] + tau_rest[2] - gyro_c[2] - 1.2 * i_mat[2][2] * omega[2],
                ]
                w_dot = _mat3_vec(i_inv, rhs)
                for k in range(3):
                    omega_meas[k] += (omega[k] - omega_meas[k]) * min(1.0, h / tau_gyro)
                    omega[k] = max(-15.0, min(15.0, omega[k] + w_dot[k] * h))
                phi = max(-1.52, min(1.52, phi + omega[0] * h))
                theta = max(-1.48, min(1.48, theta + omega[1] * h))
                psi = _wrap_rad(psi + omega[2] * h)
                roll_deg = math.degrees(phi)
                pitch_deg = math.degrees(-theta)
                yaw_true = _wrap_deg(math.degrees(psi))

                for i in range(3):
                    act_generic[i] += (applied[i] - act_generic[i]) * min(1.0, h / model["tau"])
                gust[0] += -gust[0] * h / 3.0 + model["gust"] * math.sqrt(h) * n_gx
                gust[1] += -gust[1] * h / 3.0 + model["gust"] * math.sqrt(h) * n_gy
                gust[2] += -gust[2] * h / 3.0 + model["gust"] * math.sqrt(h) * n_gz
                a_true = [act_generic[i] - model["drag"] * v[i] + gust[i] for i in range(3)]
                if domain == "ground":
                    slope_true = (mission.terrain(p[0] + 0.05, p[1]) - mission.terrain(p[0] - 0.05, p[1])) / 0.1
                    a_true[0] -= G * math.sin(math.atan(slope_true))
                if domain == "subsurface":
                    a_true[2] += c["buoyancy_accel"]

                p_drive_w = elec["avionics_load_w"] + nominal_prop_w * (0.2 + 1.4 * (throttle ** 1.3))
                current_a = p_drive_w / v_nom
                v_term = max(0.40 * v_nom, v_ocv - current_a * r_int_ohm)
                soc_pct = max(0.0, soc_pct - (p_drive_w * (h / 3600.0) / max(1.0, cap_wh)) * 100.0)
                at0, at1, at2 = a_true
                wx, wy, wz = omega
                wm0, wm1, wm2 = omega_meas
                wpm0, wpm1, wpm2 = omega_prev_meas
                ri0, ri1, ri2 = rate_int
                gx, gy, gz = gust

            # Integrate translational kinematics & domain surface/seabed constraints.
            nv0 = vx + at0 * h
            nv1 = vy + at1 * h
            nv2 = vz + at2 * h
            vx = -max_speed if nv0 < -max_speed else (max_speed if nv0 > max_speed else nv0)
            vy = -max_speed if nv1 < -max_speed else (max_speed if nv1 > max_speed else nv1)
            vz = -max_speed if nv2 < -max_speed else (max_speed if nv2 > max_speed else nv2)
            px += vx * h
            py += vy * h
            pz += vz * h
            if domain == "air":
                if pz <= 0.0:
                    pz = 0.0
                    if vz < 0.0:
                        vz = 0.0
                    if at2 <= 0.0:
                        vx = vy = 0.0
            elif domain == "subsurface":
                if pz > 0.0:
                    pz = 0.0
                    if vz > 0.0:
                        vz = 0.0
                elif pz < seabed:
                    pz = seabed
                    if vz < 0.0:
                        vz = 0.0
            elif domain in ("ground", "surface"):
                pz = mission.terrain(px, py)
                vz = 0.0

        if saturated:
            stats["saturated"] += 1
        stats["steps"] += 1

        if v_term < min_voltage_v:
            min_voltage_v = v_term
        sag_pct = 100.0 * (v_nom - v_term) * inv_v_nom
        if sag_pct < 0.0:
            sag_pct = 0.0
        if sag_pct > max_voltage_sag_pct:
            max_voltage_sag_pct = sag_pct
        if soc_pct < min_soc_pct:
            min_soc_pct = soc_pct

        if brownout_now or sag_pct >= 28.0:
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("brownout", True):
                stats["brownout_events"] += 1
                detail = (f"Battery SOC dropped to {soc_pct:.1f}% (below {SPACE_SOC_BROWNOUT_PCT:g}% orbital DOD floor) "
                          f"at {v_term:.2f} V." if brownout_now else
                          f"Battery terminal voltage sagged {sag_pct:.1f}% to {v_term:.2f} V under load.")
                hint = ("Increase deployable solar array area or battery capacity for eclipse survival."
                        if domain == "space" else
                        "Select a lower-impedance battery pack with higher continuous discharge rating.")
                emit("POWER_BROWNOUT", power_part_id, "Electrical bus brownout / deep discharge", detail, hint, "error")
        elif ep_on.get("brownout") and sag_pct < 20.0:
            episodes.t = t
            episodes.rise("brownout", False)

        # Sustained attitude limit-cycle oscillation check (inlined for 6000-step hot path).
        osc_hit = False
        osc_hz_now = 0.0
        er_d = roll_deg - roll_ref_deg
        ep_d = pitch_deg - pitch_ref_deg
        osc_lpf[0] += (er_d - osc_lpf[0]) * osc_alpha
        osc_lpf[1] += (ep_d - osc_lpf[1]) * osc_alpha
        ac0 = er_d - osc_lpf[0]
        ac1 = ep_d - osc_lpf[1]
        aac0 = -ac0 if ac0 < 0.0 else ac0
        aac1 = -ac1 if ac1 < 0.0 else ac1
        if aac0 > osc_peak[0]:
            osc_peak[0] = aac0
        if aac1 > osc_peak[1]:
            osc_peak[1] = aac1
        ns0 = 1 if ac0 >= osc_db else (-1 if ac0 <= -osc_db else 0)
        if ns0 != 0 and ns0 != osc_sign[0]:
            if osc_sign[0] != 0:
                t_list0 = osc_times[0]
                t_list0.append(t)
                if len(t_list0) >= 6:
                    sp0 = t - t_list0[-6]
                    if sp0 > 1e-6 and 2.5 / sp0 >= 1.5:
                        osc_hit = True
                        osc_hz_now = 2.5 / sp0
            osc_sign[0] = ns0
        ns1 = 1 if ac1 >= osc_db else (-1 if ac1 <= -osc_db else 0)
        if ns1 != 0 and ns1 != osc_sign[1]:
            if osc_sign[1] != 0:
                t_list1 = osc_times[1]
                t_list1.append(t)
                if len(t_list1) >= 6:
                    sp1 = t - t_list1[-6]
                    if sp1 > 1e-6 and 2.5 / sp1 >= 1.5:
                        osc_hit = True
                        if 2.5 / sp1 > osc_hz_now:
                            osc_hz_now = 2.5 / sp1
            osc_sign[1] = ns1
        if osc_hit:
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("att_osc", True):
                stats["osc_events"] += 1
                emit("ATTITUDE_OSCILLATION", vehicle_part, "High-frequency attitude limit-cycle oscillation",
                     f"Roll/pitch oscillating at {osc_hz_now:.1f} Hz (peak excursion "
                     f"{max(osc_peak):.1f} deg); rate loop phase margin exhausted.",
                     "Reduce rate P gain (MC_ROLLRATE_P / ATC_RAT_RLL_P), tune rate D damping, and center CoG.",
                     "error")
        elif ep_on.get("att_osc"):
            episodes.t = t
            episodes.rise("att_osc", False)

        # Magnetometer heading error coupling (throttle-proportional DRC_MAG_KEEPOUT + EMI spikes).
        thr_share = throttle * 1.6666666667
        mag_bias = mag_bias_base * (1.0 if thr_share > 1.0 else thr_share) + spike
        mag_err = mag_bias + 2.0 * n_mag0
        innovation = (mag_err - yaw_err + 180.0) % 360.0 - 180.0
        mag_ratio = (-innovation if innovation < 0.0 else innovation) * 0.4472135955
        if mag_ratio > peaks["mag"]:
            peaks["mag"] = mag_ratio
        yaw_err += 0.002 * n_mag1 * h + innovation * alpha_mag
        aye = -yaw_err if yaw_err < 0.0 else yaw_err
        if aye > max_heading:
            max_heading = aye

        # Kalman IMU prediction + vibration clipping bias (inlined 1D state propagation).
        if domain == "space":
            at0, at1, at2 = a_true
        sigma_a = 0.08 + 8.0 * vibration
        ye_rad = _rad(yaw_err)
        cye, sye = _cos(ye_rad), _sin(ye_rad)
        ax_m = cye * at0 - sye * at1 + ab0 + sigma_a * n_ax
        ay_m = sye * at0 + cye * at1 + ab1 + sigma_a * n_ay
        az_m = at2 + ab2 + sigma_a * n_az - 3.0 * vibration
        P0 = est0.P
        est0.p += est0.v * h + ax_m * half_h2
        est0.v += ax_m * h
        P0[0] = P0[0] + 2.0 * h * P0[1] + h * h * P0[2] + q_h4_4
        P0[1] = P0[1] + h * P0[2] + q_h3_2
        P0[2] = P0[2] + q_h2
        P1 = est1.P
        est1.p += est1.v * h + ay_m * half_h2
        est1.v += ay_m * h
        P1[0] = P1[0] + 2.0 * h * P1[1] + h * h * P1[2] + q_h4_4
        P1[1] = P1[1] + h * P1[2] + q_h3_2
        P1[2] = P1[2] + q_h2
        P2 = est2.P
        est2.p += est2.v * h + az_m * half_h2
        est2.v += az_m * h
        P2[0] = P2[0] + 2.0 * h * P2[1] + h * h * P2[2] + q_h4_4
        P2[1] = P2[1] + h * P2[2] + q_h3_2
        P2[2] = P2[2] + q_h2
        if vibration:
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("vibe", True):
                stats["clip_events"] += 1
                target = next((f["target"] for f in active_faults
                               if f["kind"] == "imu_vibration_clipping" and f["start_s"] <= t < f["end_s"]),
                              vehicle_part)
                emit("VIBRATION_CLIPPING", target, "IMU vibration clipping",
                     f"Accelerometers saturating: {8.0 * vibration:.1f} m/s^2 vibration noise and "
                     f"{3.0 * vibration:.2f} m/s^2 rectified vertical bias.",
                     "Soft-mount the flight controller and balance the propellers.", "error")
        elif ep_on.get("vibe"):
            episodes.t = t
            episodes.rise("vibe", False)

        # Barometer / depth / LVLH vertical updates.
        if step % odom_steps == 0:
            if sensors["baro"] or sensors["depth"] or domain in ("ground", "surface", "space"):
                n_bz = g_tab[gi]
                gi = (gi + 1) % G_MOD
                est2.update_p(pz + model["sigma_z"] * n_bz, model["sigma_z"] ** 2)
        if domain in ("ground", "surface"):
            est2.p, est2.v = mission.terrain(est0.p, est1.p), 0.0
        elif domain == "subsurface" and est2.p > 0.0:
            est2.p, est2.v = 0.0, (0.0 if est2.v > 0.0 else est2.v)
        elif domain == "air" and est2.p < 0.0:
            est2.p, est2.v = 0.0, (0.0 if est2.v < 0.0 else est2.v)

        # GNSS / orbital navigation fixes.
        surfaced = domain != "subsurface" or pz > -0.3
        gnss_state = "ok"
        if sensors["gnss"] and step % gnss_steps == 0:
            p[0], p[1], p[2] = px, py, pz
            v[0], v[1], v[2] = vx, vy, vz
            sigma = (0.08 if domain == "space" else 0.6) * c["hdop"]
            for i in range(2):
                n_mp = g_tab[(gi + i) % G_MOD]
                multipath[i] += (-multipath[i] * 0.01 + c["multipath_m"] * 0.141421356 * n_mp)
            gi = (gi + 2) % G_MOD
            if gnss_lost or not surfaced:
                gnss_state = "silent" if gnss_lost else "submerged"
            else:
                arm_true = _rotate_2d(c["lever_true"][:2], yaw_true)
                arm_cfg = _rotate_2d(c["lever_cfg"][:2], yaw_true + yaw_err)
                z_pos = [p[i] + arm_true[i] + multipath[i] + sigma * g_tab[(gi + i) % G_MOD] for i in range(2)]
                z_vel = [vx - wz * arm_true[1] + 0.1 * g_tab[(gi + 2) % G_MOD],
                         vy + wz * arm_true[0] + 0.1 * g_tab[(gi + 3) % G_MOD]]
                gi = (gi + 4) % G_MOD
                pos_meas = [z_pos[i] - arm_cfg[i] for i in range(2)]
                vel_meas = [z_vel[0] - (-wz * arm_cfg[1]), z_vel[1] - (wz * arm_cfg[0])]
                rp, rv = sigma * sigma + c["multipath_m"] ** 2, 0.06
                ratio = max(max(abs(est[i].ratio_p(pos_meas[i], rp)) for i in range(2)),
                            max(abs(est[i].ratio_v(vel_meas[i], rv)) for i in range(2)))
                if ratio > peaks["gnss"]:
                    peaks["gnss"] = ratio
                if ratio > 5.0:
                    stats["rejections"] += 1
                    gnss_state = "warn"
                    reject_since = t if reject_since is None else reject_since
                    if t - reject_since >= 5.0:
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

        if c["gnss"] and (gnss_state == "warn" or ep_on.get("gnss")):
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("gnss", gnss_state == "warn"):
                emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS innovation rejected",
                     f"Position / velocity innovation {peaks['gnss']:.1f} sigma exceeds the 5 sigma gate; the "
                     "estimator is coasting on the IMU.",
                     "Check the antenna lever arm, its units and the sky view.", "error")
        if (has_gnss_fault or ep_on.get("gnss_fault")) and c["gnss"]:
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("gnss_fault", has_gnss_fault):
                emit("GNSS_GLITCH", c["gnss"]["part_id"], "GNSS dropout",
                     "Injected GNSS outage: fixes are lost and the estimate dead-reckons.",
                     "Inspect the antenna cable, its sky view and interference sources.", "warn")

        if (sensors["odom"] or sensors["dvl"]) and step % odom_steps == 0:
            if not (sensors["dvl"] and dvl_lost):
                sigma_v = 0.05 if sensors["odom"] else 0.02
                body_v = _rotate_2d((vx, vy), -yaw_true)
                world_v = _rotate_2d(body_v, yaw_true + yaw_err)
                for i in range(2):
                    z = world_v[i] + sigma_v * g_tab[(gi + i) % G_MOD]
                    rv_rat = abs(est[i].ratio_v(z, sigma_v * sigma_v))
                    if rv_rat > peaks["velocity"]:
                        peaks["velocity"] = rv_rat
                    est[i].update_v(z, sigma_v * sigma_v)
                gi = (gi + 2) % G_MOD
        if sensors["dvl"] and ((dvl_lost and has_dvl_fault) or ep_on.get("dvl")):
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("dvl", dvl_lost and has_dvl_fault):
                emit("SENSOR_BLIND_ZONE", c["dvl"]["part_id"], "DVL bottom lock lost",
                     "Injected bottom-lock loss: the DVL returns no velocity and the estimate dead-reckons.",
                     "Check the DVL altitude above the seabed and its beam clearance.", "warn")
        if sensors["usbl"] and step % usbl_steps == 0 and pz < -0.3:
            sigma_u = 0.3 + 0.01 * _hypot(px - mission.start[0], py - mission.start[1])
            p_xy = (px, py)
            for i in range(2):
                z = p_xy[i] + sigma_u * g_tab[(gi + i) % G_MOD]
                ratio = abs(est[i].ratio_p(z, sigma_u * sigma_u))
                if ratio > peaks["usbl"]:
                    peaks["usbl"] = ratio
                if ratio <= 5.0:
                    est[i].update_p(z, sigma_u * sigma_u)
            gi = (gi + 2) % G_MOD
        if sensors["slam"] and step % slam_steps == 0:
            blind_frac = sum(s["width_deg"] for s in sectors) / 360.0
            sigma_s = 0.08 / max(0.15, 1.0 - blind_frac)
            p_xy = (px, py)
            for i in range(2):
                est[i].update_p(p_xy[i] + sigma_s * g_tab[(gi + i) % G_MOD], sigma_s * sigma_s)
            gi = (gi + 2) % G_MOD

        blind_now = False
        if has_scanner_sectors and sectors:
            for k, obstacle in enumerate(world_obstacles):
                dx, dy = obstacle[0] - px, obstacle[1] - py
                distance = _hypot(dx, dy)
                bearing = _wrap_deg(_deg(_atan2(dy, dx)) - yaw_true)
                hidden = distance <= model["detect_m"] and any(
                    abs(_wrap_deg(bearing - s["center_deg"])) <= s["width_deg"] / 2.0 for s in sectors
                )
                blind_now |= hidden
                if hidden or ep_on.get(("obstacle", k)):
                    p[0], p[1], p[2] = px, py, pz
                    episodes.t = t
                    if episodes.rise(("obstacle", k), hidden):
                        stats["blind_encounters"] += 1
                        width = max(s["width_deg"] for s in sectors
                                    if abs(_wrap_deg(bearing - s["center_deg"])) <= s["width_deg"] / 2.0)
                        emit("SENSOR_BLIND_ZONE", c["scanner"]["part_id"], "Obstacle inside LiDAR blind sector",
                             f"Obstacle {k + 1} at {distance:.1f} m, bearing {bearing:.0f} deg, is inside a "
                             f"{width:.0f} deg blind sector and is not ranged.",
                             "Raise the LiDAR above, or move the occluding part out of, its 360-degree scan ring.",
                             "warn", obstacle)

        if aye >= 5.0:
            p[0], p[1], p[2] = px, py, pz
            episodes.t = t
            if episodes.rise("compass", True):
                pid = c["compass"]["part_id"] if c["compass"] else vehicle_part
                emit("COMPASS_INTERFERENCE", pid, "Compass magnetic interference",
                     f"Heading estimate {aye:.1f} deg off (magnetometer bias {mag_bias:.1f} deg at throttle "
                     f"{throttle:.2f}); commands are rotated, the track spirals (toilet-bowl).",
                     "Move the compass or GNSS mast at least 125 mm from battery, ESC and power leads, then recalibrate.",
                     "error" if aye >= 15.0 else "warn")
        elif ep_on.get("compass"):
            episodes.t = t
            episodes.rise("compass", False)

        # Check unrounded truth and reference at integration cadence. Keep episode edges
        # separate from the display latch so two short excursions remain two breaches.
        sample = dict(t_s=t, real_xyz_m=(px, py, pz), ghost_xyz_m=ref_p,
                      ghost_rpy_deg=(roll_ref_deg, pitch_ref_deg), comparison_valid=True)
        reasons, contact = cage_reasons(sample, previous_sample, cage, observed=True)
        if max(abs(roll_deg), abs(pitch_deg)) > tilt_limit:
            reasons.append("observed tilt limit")
        sample["guard_blocked"] = bool(reasons)
        if reasons:
            blocked_since_frame = True
            if step:
                stats["breach_s"] += h
            if previous_sample is None or not previous_sample["guard_blocked"]:
                stats["breaches"] += 1
                if stats["breaches"] <= 8:
                    err = math.dist(sample["real_xyz_m"], ref_p)
                    event(events, sample, "SAFETY_CAGE_BLOCK", vehicle_part, "Safety cage block",
                          ", ".join(reasons) + f" (tracking error {err:.2f} m).",
                          "Fix the rig flaw behind the divergence before flying this mission.", "error", contact)
                else:
                    stats["events_omitted"] += 1
        previous_sample = sample

        # Downsampled frame & telemetry trace emission at dt_s.
        envelope.append((8.0*vibration*n_az, saturated, bool(vibration)))
        if step % steps_per_frame:
            continue

        p[0], p[1], p[2] = px, py, pz

        p_est = [est[0].p, est[1].p, est[2].p]
        err = math.dist(p, ref_p)
        errors.append(err)
        est_errors.append(math.dist(p, p_est))
        vertical_errors.append(abs(p[2] - ref_p[2]))
        e_roll = abs(_wrap_deg(roll_deg - roll_ref_deg))
        e_pitch = abs(_wrap_deg(pitch_deg - pitch_ref_deg))
        e_yaw = abs(_wrap_deg(yaw_true - yaw_ref_deg))
        att_err = max(e_roll, e_pitch, e_yaw)
        attitude_errors.append(att_err)

        statuses = dict(statuses_ok)
        if c["gnss"]:
            statuses[c["gnss"]["part_id"]] = gnss_state if gnss_state != "submerged" else "ok"
        if c["compass"] and abs(yaw_err) >= 5.0:
            statuses[c["compass"]["part_id"]] = "error" if abs(yaw_err) >= 15.0 else "warn"
        if vibration and c["imu"]:
            statuses[c["imu"]["part_id"]] = "error"
        if blind_now and c["scanner"]:
            statuses[c["scanner"]["part_id"]] = "warn"
        if c["dvl"] and sensors["dvl"] and dvl_lost:
            statuses[c["dvl"]["part_id"]] = "silent"
        if rw_pct_now >= 98.5:
            statuses[rw_part_id] = "error"
        if brownout_now or sag_pct >= 28.0:
            statuses[power_part_id] = "error"

        t_round = round(t, 6)
        f = frame(
            t_round,
            [round(x, 4) for x in p],
            [round(x, 4) for x in ref_p],
            real_rpy_deg=[round(roll_deg, 3), round(pitch_deg, 3), round(yaw_true, 3)],
            ghost_rpy_deg=[round(roll_ref_deg, 3), round(pitch_ref_deg, 3), round(_wrap_deg(yaw_ref_deg), 3)],
            uncertainty_m=round(math.sqrt(est[0].P[0] + est[1].P[0]), 4),
            signal_state="degraded" if gnss_state in ("silent", "warn") or (sensors["dvl"] and dvl_lost) else "ok",
            part_statuses=statuses,
        )
        f["guard_blocked"] = blocked_since_frame
        levels = [min(1., max(0., throttle))] * alloc_info['actuator_count']
        if hover_capable:
            for index, value in zip(z_rot_idx, u_rotors):
                levels[index] = value
            for index in x_rot_idx:
                levels[index] = fx_true / (len(x_rot_idx) * per_rot_n)
        momentum = [0.] * 3
        if n_rw:
            levels = [abs(value)/max(limit, 1e-9) for value, limit in zip(tau_rw_act, wheel_t_max)]
            momentum = [sum(value*axis[index] for value, axis in zip(h_rw, wheel_axes)) for index in range(3)]
        f['act'] = dict(u_norm=levels, sat_pct=100*sum(row[1] for row in envelope)/len(envelope),
                        ceiling_flags=[value >= .999 for value in levels], yaw_scale=yaw_scale,
                        rw_momentum_nms=momentum, bus_v=v_term, bus_a=current_a)
        rms = math.sqrt(sum(row[0]**2 for row in envelope)/len(envelope))
        crossings = sum(left[0]*right[0] < 0 for left, right in zip(envelope, envelope[1:]))
        frequency = crossings/(2*h*max(1, len(envelope)-1))
        f['vib'] = dict(rms_mps2=rms, dom_freq_hz=frequency, bands_mps2=[0., 0., rms],
                        phase_lag_deg=math.degrees(math.atan(2*math.pi*frequency*model['tau'])) if frequency else 0.,
                        imu_clip_pct=100*sum(row[2] for row in envelope)/len(envelope))
        envelope.clear()
        if blocked_since_frame:
            statuses[vehicle_part] = "error"
        frames.append(f)
        blocked_since_frame = False

        trace["t_s"].append(t_round)
        trace["roll_deg"].append(round(roll_deg, 3))
        trace["pitch_deg"].append(round(pitch_deg, 3))
        trace["yaw_deg"].append(round(yaw_true, 3))
        trace["roll_ref_deg"].append(round(roll_ref_deg, 3))
        trace["pitch_ref_deg"].append(round(pitch_ref_deg, 3))
        trace["yaw_ref_deg"].append(round(_wrap_deg(yaw_ref_deg), 3))
        trace["max_actuator_pct"].append(round(min(100.0, max_act_pct), 2))
        trace["voltage_v"].append(round(v_term, 3))
        trace["soc_pct"].append(round(soc_pct, 2))
        trace["rw_momentum_pct"].append(round(min(100.0, rw_pct_now), 2))

        obs_xyz = p_est[:2] + [armed_height] if step == 0 else p_est
        lat_d, lon_d, alt_m = _geodetic(obs_xyz)
        records.append(dict(
            platform_id=rig["rig_id"],
            source="sitl_estimator",
            node_id="sitl",
            observed_at_us=int(round(t * 1e6)),
            lat_deg=lat_d,
            lon_deg=lon_d,
            alt_m=alt_m,
        ))

    att_rms = math.sqrt(sum(e * e for e in attitude_errors) / max(1, len(attitude_errors)))
    osc_hz = osc_detector.dominant_hz()
    extra_metrics = dict(
        attitude_rms_deg=round(att_rms, 3),
        attitude_oscillation_hz=osc_hz,
        min_voltage_v=round(min_voltage_v, 3),
        max_voltage_sag_pct=round(max_voltage_sag_pct, 2),
        min_soc_pct=round(min_soc_pct, 2),
        final_soc_pct=round(soc_pct, 2),
        max_rw_momentum_pct=round(min(100.0, max_rw_momentum_pct), 2),
    )
    orbital_meta = None
    if domain == "space":
        orbital_meta = dict(
            frame="LVLH",
            orbital_altitude_km=round(mission.altitude_km, 2),
            orbital_speed_mps=round(mission.orbital_speed_mps, 2),
            orbital_period_s=round(mission.orbital_period_s, 1),
            eclipse_fraction=round(mission.eclipse_fraction, 3),
            orbit_time_scale=round(orbit_time_scale, 3),
            solar_power_w=round(elec["solar_power_w"], 2),
        )

    return dict(
        mission=mission,
        couplings=c,
        frames=frames,
        events=events,
        records=records,
        stats=stats,
        errors=errors,
        est_errors=est_errors,
        attitude_errors=attitude_errors,
        vertical_errors=vertical_errors,
        peaks=peaks,
        max_heading=max_heading,
        cage=cage,
        notes=notes,
        faults=applicable,
        tolerance=0.4 * cage["max_divergence_m"],
        domain=domain,
        obstacles=world_obstacles,
        sensors=sensors,
        physics_fidelity=PHYSICS_FIDELITY_6DOF,
        model_assumptions=model_assumptions_for(domain, PHYSICS_FIDELITY_6DOF),
        inertia=inertia_info,
        control_allocation=alloc_info,
        control_gains=dict(gains=gains, source=gains_source),
        telemetry_trace=trace,
        extra_metrics=extra_metrics,
        orbital=orbital_meta,
    )
