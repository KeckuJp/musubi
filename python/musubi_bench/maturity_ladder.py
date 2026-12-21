"""Consecutive evidence gates. A serialized document cannot supply trust policy."""

import math
import re
from datetime import datetime

STAGES = (
    "M1_SCHEMA_VALID",
    "M2_ANALYTICAL_BUDGET",
    "M3_CONFIG_SPACE_SCREENED",
    "M4_EXTERNAL_SIM_CORRELATED",
    "M5_HARDWARE_BENCH_EVIDENCE",
    "M6_FIELD_TRIAL_EVIDENCE",
    "M7_HUMAN_ACCEPTANCE_SIGNED",
    "M8_RELEASE_AUTHORIZED",
)
AUTOMATED_SCREENING_CEILING = STAGES[3]


def _digest(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64}", value))


def _time(value):
    if not isinstance(value, str) or "T" not in value:
        return False
    try:
        return (
            datetime.fromisoformat(
                value.removesuffix("Z") + ("+00:00" if value.endswith("Z") else "")
            ).tzinfo
            is not None
        )
    except ValueError:
        return False


def _correlated(report):
    tolerance = report.get("absolute_tolerance_si")
    values = [
        report.get(k)
        for k in (
            "max_torque_residual_nm",
            "max_force_residual_n",
            "max_com_residual_m",
        )
    ]
    rows = report.get("residuals")
    if (
        report.get("physics_fidelity") != "F3_external_sim_comparison"
        or report.get("fidelity_verdict") != "MATCH"
        or not isinstance(rows, list)
        or not rows
        or type(tolerance) not in (float, int)
        or not 0 <= tolerance <= 1e-6
        or not all(type(v) in (float, int) and 0 <= v <= tolerance for v in values)
    ):
        return False
    last = -math.inf
    for row in rows:
        if not isinstance(row, dict):
            return False
        t = row.get("t_s")
        com = row.get("com_residual_m")
        joints = row.get("joint_residuals")
        if (
            type(t) not in (int, float)
            or not last < t < math.inf
            or type(com) not in (int, float)
            or not 0 <= com <= values[2]
            or not isinstance(joints, dict)
            or any(
                type(v) not in (int, float) or not abs(v) <= max(values[:2])
                for v in joints.values()
            )
        ):
            return False
        last = t
    return True


def evaluate_evidence_maturity(evidence_bundle, *, verify_human=None):
    """Assess supplied evidence. Trusted hosts must verify signatures and role authority
    over the entire candidate and evidence chain. No verifier means no acceptance.
    """
    b = evidence_bundle
    if not isinstance(b, dict):
        raise TypeError("expected evidence object")

    def record(key):
        value = b.get(key)
        return value if isinstance(value, dict) else {}

    def signed(role):
        r = record(role)
        return (
            verify_human is not None
            and r.get("actor_type") == "human"
            and r.get("automated", False) is False
            and r.get("ai_generated", False) is False
            and all(
                isinstance(r.get(k), str) and r[k].strip()
                for k in ("signer_id", "signature")
            )
            and _time(r.get("timestamp"))
            and _digest(b.get("assembly_digest"))
            and r.get("assembly_digest") == b["assembly_digest"]
            and verify_human(role, r, b) is True
        )

    bench = record("hardware_bench")
    gates = (
        ("schema_valid", lambda: b.get("schema_valid") is True),
        (
            "reference mass, power and inertia budgets",
            lambda: all(
                record("analytical_budget").get(k) is True
                for k in ("mass", "power", "inertia")
            ),
        ),
        (
            "clear pose and F2 loads",
            lambda: (
                b.get("config_space_passed") is True and b.get("rnea_f2_passed") is True
            ),
        ),
        (
            "matched F3 residual report",
            lambda: _correlated(record("external_simulation")),
        ),
        (
            "dated hardware bench report",
            lambda: (
                _digest(bench.get("report_digest")) and _time(bench.get("timestamp"))
            ),
        ),
        (
            "sealed field trial log",
            lambda: _digest(record("field_trial").get("sealed_log_digest")),
        ),
        ("verified human acceptance", lambda: signed("acceptance")),
        (
            "human legal and export approvals, clean boundary scan and signed release GO",
            lambda: (
                b.get("public_boundary_scan_passed") is True
                and record("release_go").get("decision") == "GO"
                and all(signed(role) for role in ("legal", "export", "release_go"))
            ),
        ),
    )
    reached = 0
    blockers = []
    for requirement, check in gates:
        if not check():
            blockers.append(requirement)
            break
        reached += 1
    for key in ("claimed_stage", "achieved_stage"):
        if key in b and b[key] not in STAGES[:reached]:
            raise ValueError("unsupported evidence claim")
    if (b.get("is_product_accepted") and reached < 7) or (
        b.get("is_release_authorized") and reached < 8
    ):
        raise ValueError("unsupported approval claim")
    return {
        "achieved_stage": STAGES[reached - 1] if reached else None,
        "automated_ceiling": AUTOMATED_SCREENING_CEILING,
        "is_product_accepted": reached >= 7,
        "is_release_authorized": reached == 8,
        "blocking_requirements": blockers,
    }
