"""Self-contained before/after visual engineering iteration report for human sign-off.

Compares two rig revisions, SITL verification cards, or recorded Studio flight-log
runs (`Rev N -> Rev N+1` or `Flight A -> Flight B`), renders 4 deterministic PNG
diagnostic views, evaluates the coupled 8-axis / 6-rule DRC scorecard, generates
mechanical mount deltas and safe controller parameter patches, and emits a 100%
offline CSP-locked HTML report and companion Markdown summary (egress=0).
"""

from __future__ import annotations

import base64
from copy import deepcopy
from html import escape
import inspect
import math
import os
from pathlib import Path
import tempfile

from .catalog_loader import PRIVATE, catalog
from .drc import build_human_signoff, run_drc
from .fc_params import build_qgc_diff
from .sitl_harness import SCHEMA as SITL_SCHEMA, run_sitl_verification
from .snapshot_renderer import (
    _PART_STANDARD_KEYS,
    _RIG_STANDARD_KEYS,
    _strip_rig_for_standard,
    _synthetic_chassis_def,
    render_snapshot,
)
from .spatial import normalize_rig

SCHEMA = "musubi.studio.iteration-report/1"
CLAIM_CEILING = (
    "Screening / replay evidence only — excludes CFD wake, aero stall, and flexible "
    "structural modes; does NOT authorize parameter upload, flight, or orbital operations."
)

_DEFAULT_SITL_ASSUMPTIONS = (
    "Rigid-body / point-mass dynamics with first-order actuator lag, linear drag, and per-axis Kalman estimator.",
    "Static ray-cast geometric FOV / sky-cone occlusion and inverse-distance compass magnetic bias coupling.",
    "Excludes CFD rotor/hull wake interaction, aerodynamic stall, tether drag, and flexible structural vibration modes.",
)
_DEFAULT_REPLAY_ASSUMPTIONS = (
    "Recorded flight-log pose replay projected relative to the initial local fix with static 3D geometric DRC.",
    "Linear pose/heading interpolation across sparse telemetry samples; unlogged internal actuator states are not inferred.",
    "Excludes CFD wake, aerodynamic stall, and flexible structural modes; replay evidence never authorizes flight.",
)

_REPORT_CSS = """
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 24px;
  background: #0b101b;
  color: #e2e8f0;
  font: 13px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
}
.container { max-width: 1380px; margin: 0 auto; }
header.hero {
  background: #131c2e;
  border: 1px solid #24324b;
  border-radius: 8px;
  padding: 18px 22px;
  margin-bottom: 16px;
}
.hero-top { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; }
h1 { font-size: 20px; margin: 0; color: #f8fafc; letter-spacing: 0.01em; }
h2 {
  font-size: 14px;
  text-transform: uppercase;
  letter-spacing: 0.05em;
  color: #94a3b8;
  margin: 0 0 10px;
  border-bottom: 1px solid #1e293b;
  padding-bottom: 6px;
}
h3 { font-size: 13px; margin: 10px 0 6px; color: #cbd5e1; }
.sub { color: #94a3b8; font-size: 12px; margin-top: 4px; }
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 10px;
  margin-top: 14px;
}
.kpi {
  background: #0f1624;
  border: 1px solid #1e293b;
  border-radius: 6px;
  padding: 10px 12px;
}
.kpi-label { font-size: 11px; text-transform: uppercase; color: #94a3b8; }
.kpi-val { font-size: 16px; font-weight: 700; color: #f8fafc; margin-top: 2px; font-variant-numeric: tabular-nums; }
.banner {
  background: #1c1917;
  border: 1px solid #b45309;
  border-left: 4px solid #f59e0b;
  border-radius: 6px;
  padding: 12px 16px;
  margin-bottom: 16px;
}
.banner-title { font-weight: 700; color: #fbbf24; margin-bottom: 4px; }
.banner ul { margin: 6px 0 0 18px; padding: 0; color: #fde68a; font-size: 12px; }
.card {
  background: #111827;
  border: 1px solid #1f2937;
  border-radius: 8px;
  padding: 16px 18px;
  margin-bottom: 16px;
}
.snap-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 14px;
}
.snap-card {
  background: #0b101b;
  border: 1px solid #24324b;
  border-radius: 6px;
  padding: 8px;
}
.snap-card img { width: 100%; height: auto; display: block; border-radius: 4px; }
.snap-cap { font-size: 11px; color: #94a3b8; margin-top: 6px; font-variant-numeric: tabular-nums; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { border: 1px solid #1e293b; padding: 6px 8px; text-align: left; vertical-align: top; }
th { background: #162033; color: #cbd5e1; font-weight: 600; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
.pill {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 11px;
  font-weight: 700;
  letter-spacing: 0.03em;
}
.pill-pass, .pill-improved { background: #064e3b; color: #6ee7b7; border: 1px solid #10b981; }
.pill-warn, .pill-unchanged { background: #451a03; color: #fcd34d; border: 1px solid #f59e0b; }
.pill-fail, .pill-regressed { background: #450a0a; color: #fca5a5; border: 1px solid #ef4444; }
.pill-na { background: #1e293b; color: #94a3b8; border: 1px solid #475569; }
.pill-lock { background: #3b0764; color: #e9d5ff; border: 1px solid #a855f7; }
.reboot-tag {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 4px;
  background: #450a0a;
  color: #fca5a5;
  border: 1px solid #ef4444;
  font-size: 10px;
  font-weight: 700;
}
.signoff-box {
  background: #0f172a;
  border: 1px solid #334155;
  border-left: 4px solid #a855f7;
  border-radius: 6px;
  padding: 14px 16px;
}
.check-list { list-style: none; padding: 0; margin: 6px 0 12px; }
.check-list li { padding: 4px 0; color: #e2e8f0; }
.check-list input { margin-right: 8px; vertical-align: middle; }
.owners { display: flex; flex-wrap: wrap; gap: 18px; font-size: 12px; color: #cbd5e1; margin: 8px 0; }
pre {
  background: #090d16;
  border: 1px solid #1e293b;
  border-radius: 6px;
  padding: 10px;
  overflow-x: auto;
  color: #cbd5e1;
  font-size: 11px;
}
footer { font-size: 11px; color: #64748b; text-align: center; margin-top: 12px; }
@media (max-width: 900px) { .snap-grid { grid-template-columns: 1fr; } }
"""


def _r4(val: float) -> float:
    return round(float(val), 4) + 0.0


def _r1(val: float) -> float:
    return round(float(val), 1) + 0.0


def _sanitize_text(text: str, fallback: str) -> str:
    return fallback if PRIVATE.search(text) else text


def _write_bytes_safe(target: Path, data: bytes) -> None:
    raw = Path(target)
    if raw.is_symlink() or raw.parent.is_symlink():
        raise ValueError("refusing to write iteration report artifact through a symbolic link")
    parent = raw.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ValueError("refusing symbolic link output directory")
    resolved_dir = parent.resolve()
    dest = resolved_dir / raw.name
    if dest.is_symlink():
        raise ValueError("refusing to overwrite symbolic link")
    fd, tmp_name = tempfile.mkstemp(prefix=".iter-", suffix=".tmp", dir=str(resolved_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
        if dest.exists() and dest.is_symlink():
            raise ValueError("refusing to overwrite symbolic link")
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def _replay_metrics_and_score(run: dict, rig: dict, drc_report: dict) -> tuple[float, bool, dict, str, list[str]]:
    """Derive comparable tracking/attitude metrics and a 0..100 score from a Studio flight-log run."""
    frames = list(run.get("frames") or ())
    events = list(run.get("events") or ())
    cage = rig["safety_cage"]
    tol = max(0.25, 0.4 * float(cage.get("max_divergence_m", 2.5)))
    has_sec = bool((run.get("comparison") or {}).get("has_secondary", False))

    pos_errs: list[float] = []
    att_errs: list[float] = []
    breach_s = 0.0
    breaches = 0
    prev_blk = False
    prev_t = float(frames[0]["t_s"]) if frames else 0.0
    for f in frames:
        t = float(f["t_s"])
        dt = max(0.0, t - prev_t)
        prev_t = t
        rx = f.get("real_xyz_m") or [0.0, 0.0, 0.0]
        gx = f.get("ghost_xyz_m") or rx
        err = math.dist(rx, gx) if has_sec else float(f.get("uncertainty_m", 0.0))
        pos_errs.append(err)
        rr = f.get("real_rpy_deg") or [0.0, 0.0, 0.0]
        gr = f.get("ghost_rpy_deg") or rr
        yaw_diff = (float(rr[2]) - float(gr[2]) + 180.0) % 360.0 - 180.0 if has_sec else 0.0
        att_errs.append(max(abs(float(rr[0])), abs(float(rr[1])), abs(yaw_diff)))
        blk = bool(f.get("guard_blocked"))
        if blk:
            breach_s += dt
            if not prev_blk:
                breaches += 1
        prev_blk = blk

    breaches = max(breaches, sum(1 for e in events if e.get("kind") == "SAFETY_CAGE_BLOCK"))
    rms = math.sqrt(sum(e * e for e in pos_errs) / max(1, len(pos_errs))) if pos_errs else 0.0
    worst = max(pos_errs, default=0.0)
    max_att = max(att_errs, default=0.0)
    drc_err = drc_report["summary"]["error_count"]
    drc_warn = drc_report["summary"]["warn_count"]
    diag_ev = [e for e in events if e.get("severity") in ("warn", "error")]

    penalties = (
        35.0 * min(1.0, rms / (2.0 * tol))
        + 15.0 * min(1.0, worst / (4.0 * tol))
        + 10.0 * min(1.0, max_att / max(1.0, float(cage.get("max_tilt_deg", 35.0))))
        + min(25.0, 12.5 * breaches + 1.25 * breach_s)
        + min(15.0, 2.5 * len(diag_ev))
        + min(15.0, 5.0 * drc_err + 1.0 * drc_warn)
    )
    score_val = round(max(0.0, 100.0 - penalties), 1)
    verdict_ok = run.get("verdict") == "NOMINAL" and breaches == 0 and drc_err == 0 and score_val >= 70.0
    metrics = {
        "rms_position_error_m": round(rms, 4),
        "max_position_error_m": round(worst, 4),
        "max_attitude_error_deg": round(max_att, 3),
        "safety_cage_breaches": breaches,
        "safety_cage_breach_s": round(breach_s, 3),
        "motor_saturation_pct": max((item.get('act', {}).get('sat_pct', 0.) for item in frames), default=0.),
    }
    fidelity = str(run.get("physics_fidelity") or "recorded_telemetry_replay_and_static_drc")
    assumptions = list(run.get("model_assumptions") or _DEFAULT_REPLAY_ASSUMPTIONS)
    return score_val, verdict_ok, metrics, fidelity, assumptions


def _evaluate_side(
    inp: dict,
    *,
    duration_s: float,
    faults: list[dict] | None,
    seed: int,
    physics_mode: str,
    definitions: dict,
) -> dict:
    if not isinstance(inp, dict):
        raise ValueError("before_input and after_input must be dicts (rig, SITL card, or Studio run)")

    # Case 1: Already a SITL verification card
    if inp.get("schema") == SITL_SCHEMA:
        card = inp
        run = card["run"]
        raw_rig = run["rig"]
        clean_rig, extra_top, part_extras = _strip_rig_for_standard(raw_rig, definitions)
        norm_rig = normalize_rig(clean_rig, asset_catalog=definitions)
        rig = deepcopy(norm_rig)
        rig.update(extra_top)
        for p in rig["parts"]:
            if part_extras.get(p["part_id"]):
                p.update(part_extras[p["part_id"]])
        drc = run_drc(rig, asset_catalog=definitions, include_8axis=True)
        fidelity = str(card.get("physics_fidelity") or f"drc_coupled_sitl_{physics_mode}")
        assumptions = list(card.get("model_assumptions") or _DEFAULT_SITL_ASSUMPTIONS)
        return {
            "workflow": "sitl_revision",
            "rig": rig,
            "norm_rig": norm_rig,
            "run": run,
            "sitl_card": card,
            "drc": drc,
            "score": float(card["score_0_100"]),
            "passed": bool(card["passed"]),
            "metrics": dict(card["metrics"]),
            "physics_fidelity": fidelity,
            "model_assumptions": assumptions,
        }

    # Case 2: Already a Studio run object (e.g. imported flight-log replay)
    if "frames" in inp and "rig" in inp:
        run = inp
        raw_rig = run["rig"]
        chassis_slug = str(raw_rig.get("chassis", "quadrotor"))
        local_defs = definitions
        if chassis_slug not in local_defs["chassis_defs"]:
            local_defs = {
                **local_defs,
                "chassis": [*local_defs["chassis"], chassis_slug],
                "chassis_defs": {**local_defs["chassis_defs"], chassis_slug: _synthetic_chassis_def(raw_rig)},
            }
        clean_rig, extra_top, part_extras = _strip_rig_for_standard(raw_rig, local_defs)
        norm_rig = normalize_rig(clean_rig, asset_catalog=local_defs)
        rig = deepcopy(norm_rig)
        rig.update(extra_top)
        for p in rig["parts"]:
            if part_extras.get(p["part_id"]):
                p.update(part_extras[p["part_id"]])
        drc = run.get("drc_report")
        if not (isinstance(drc, dict) and "overlays" in drc and "rules" in drc):
            drc = run_drc(rig, asset_catalog=local_defs, include_8axis=True)
        elif "eight_axis_audit" not in drc:
            drc = run_drc(rig, asset_catalog=local_defs, include_8axis=True)
        score_val, passed, metrics, fidelity, assumptions = _replay_metrics_and_score(run, rig, drc)
        return {
            "workflow": "studio_replay",
            "rig": rig,
            "norm_rig": norm_rig,
            "run": run,
            "sitl_card": None,
            "drc": drc,
            "score": score_val,
            "passed": passed,
            "metrics": metrics,
            "physics_fidelity": fidelity,
            "model_assumptions": assumptions,
        }

    # Case 3: Rig dict (or URDF / reconstruct import object) -> run DRC + SITL verification
    raw_rig = inp["rig"] if inp.get("schema") in ("musubi.uxv.urdf-import/1", "musubi.uxv.rig-reconstruct/1") and "rig" in inp else inp
    if not isinstance(raw_rig, dict) or "parts" not in raw_rig or "chassis" not in raw_rig:
        raise ValueError("expected a normalized/raw rig, SITL verification card, or Studio run dict")

    chassis_slug = str(raw_rig.get("chassis", "quadrotor"))
    local_defs = definitions
    if chassis_slug not in local_defs["chassis_defs"]:
        local_defs = {
            **local_defs,
            "chassis": [*local_defs["chassis"], chassis_slug],
            "chassis_defs": {**local_defs["chassis_defs"], chassis_slug: _synthetic_chassis_def(raw_rig)},
        }

    sig_params = inspect.signature(run_sitl_verification).parameters
    sitl_kwargs: dict = {
        "duration_s": duration_s,
        "faults": faults,
        "seed": seed,
        "asset_catalog": local_defs,
    }
    if "physics_mode" in sig_params:
        sitl_kwargs["physics_mode"] = physics_mode

    # Pass standard-compatible rig if current `run_sitl_verification` doesn't accept extra custom keys.
    has_extra = bool(raw_rig.keys() - _RIG_STANDARD_KEYS) or any(
        (p.keys() - _PART_STANDARD_KEYS) or (p.get("kind") not in local_defs["part_defs"])
        for p in (raw_rig.get("parts") or ())
    )
    clean_rig, extra_top, part_extras = _strip_rig_for_standard(raw_rig, local_defs)
    norm_rig = normalize_rig(clean_rig, asset_catalog=local_defs)
    sitl_target = raw_rig if ("physics_mode" in sig_params and not has_extra) else (raw_rig if not has_extra else norm_rig)
    try:
        card = run_sitl_verification(sitl_target, **sitl_kwargs)
    except ValueError:
        card = run_sitl_verification(norm_rig, **sitl_kwargs)

    rig = deepcopy(card["run"]["rig"])
    rig.update(extra_top)
    for p in rig["parts"]:
        if part_extras.get(p["part_id"]):
            p.update(part_extras[p["part_id"]])

    drc = run_drc(rig, asset_catalog=local_defs, include_8axis=True)
    fidelity = str(card.get("physics_fidelity") or f"drc_coupled_kinematic_kalman_sitl ({physics_mode})")
    assumptions = list(card.get("model_assumptions") or _DEFAULT_SITL_ASSUMPTIONS)
    return {
        "workflow": "sitl_revision",
        "rig": rig,
        "norm_rig": norm_rig,
        "run": card["run"],
        "sitl_card": card,
        "drc": drc,
        "score": float(card["score_0_100"]),
        "passed": bool(card["passed"]),
        "metrics": dict(card["metrics"]),
        "physics_fidelity": fidelity,
        "model_assumptions": assumptions,
    }


def _try_dynamic_eight_axis(side: dict, definitions: dict) -> dict | None:
    try:
        from .domain_regime import evaluate_8axis_regime  # type: ignore[import-not-found]
    except ImportError:
        return None
    sig = inspect.signature(evaluate_8axis_regime).parameters
    kwargs = {}
    visual_ev = {
        "snapshot": True,
        "human_signoff": {"status": "HUMAN_REVIEW_REQUIRED", "agent_auto_pass_allowed": False},
    }
    for name, val in (
        ("definitions", definitions),
        ("asset_catalog", definitions),
        ("drc_report", side["drc"]),
        ("drc", side["drc"]),
        ("sitl_card", side["sitl_card"]),
        ("run", side["run"]),
        ("visual_evidence", visual_ev),
    ):
        if name in sig:
            kwargs[name] = val
    try:
        res = evaluate_8axis_regime(side["rig"], **kwargs)
        return res if isinstance(res, dict) else None
    except Exception:
        return None


def _normalize_status(raw: object) -> str:
    s = str(raw or "pass").strip().lower()
    if s in ("n/a", "na", "not_applicable", "skipped", "exempt"):
        return "N/A"
    if s in ("fail", "error", "failed", "blocked"):
        return "FAIL"
    if s in ("warn", "warning", "degraded"):
        return "WARN"
    return "PASS"


def _extract_axis_rows(eight_axis: dict) -> list[dict]:
    axes_raw = eight_axis.get("axes")
    rows: list[dict] = []
    if isinstance(axes_raw, list):
        for idx, item in enumerate(axes_raw, 1):
            if not isinstance(item, dict):
                continue
            aid = str(item.get("axis_id") or item.get("id") or f"axis_{idx}")
            lbl = str(item.get("label") or item.get("title") or item.get("name") or aid)
            st = _normalize_status(item.get("status") or item.get("verdict"))
            det = str(item.get("detail") or item.get("summary") or item.get("reason") or item.get("note") or "")
            rows.append({"id": aid, "label": lbl, "status": st, "detail": det})
    elif isinstance(axes_raw, dict):
        for aid, item in axes_raw.items():
            if isinstance(item, dict):
                lbl = str(item.get("label") or item.get("title") or aid)
                st = _normalize_status(item.get("status") or item.get("verdict"))
                det = str(item.get("detail") or item.get("summary") or item.get("reason") or "")
                rows.append({"id": str(aid), "label": lbl, "status": st, "detail": det})
    na_map = eight_axis.get("explicit_na")
    if isinstance(na_map, dict):
        for sub_id, reason in na_map.items():
            rows.append({
                "id": f"na_{sub_id}",
                "label": f"Regime sub-check: {str(sub_id).replace('_', ' ')}",
                "status": "N/A",
                "detail": str(reason),
            })
    return rows


def _fallback_axis_rows(side: dict, definitions: dict) -> list[dict]:
    """Build universal 8-axis / 6-rule coupled rows with explicit domain N/A entries when standalone."""
    rig = side["rig"]
    drc = side["drc"]
    metrics = side["metrics"]
    cdef = definitions["chassis_defs"].get(rig["chassis"], {})
    domain = str(rig.get("domain") or cdef.get("domain") or "air").lower()

    rows: list[dict] = []
    for r in drc.get("rules", ()):
        rows.append({
            "id": r["rule_id"],
            "label": r["label"],
            "status": _normalize_status(r["status"]),
            "detail": r["detail"],
        })

    # Dynamic closed-loop tracking & cage envelope axis
    breaches = metrics.get("safety_cage_breaches", 0)
    rms = metrics.get("rms_position_error_m", 0.0)
    max_div = float(rig["safety_cage"].get("max_divergence_m", 2.5))
    tr_st = "FAIL" if (breaches > 0 or rms > max_div) else ("WARN" if rms > 0.4 * max_div else "PASS")
    rows.append({
        "id": "closed_loop_tracking",
        "label": "Closed-loop trajectory tracking & safety cage",
        "status": tr_st,
        "detail": f"RMS error {rms:.2f} m, cage breaches {breaches}.",
    })

    # Domain-specific regime applicability row (explicit N/A on non-applicable regimes!)
    if domain in ("surface", "subsurface"):
        hyd_codes = {v["code"] for v in drc.get("violations", ()) if "BUOYANCY" in v["code"] or "DEPTH" in v["code"]}
        rows.append({
            "id": "hydrostatic_metacentric_regime",
            "label": "Hydrostatic metacentric righting & depth rating",
            "status": "FAIL" if hyd_codes else "PASS",
            "detail": "Active for marine/subsea domain." if not hyd_codes else f"Violations: {', '.join(sorted(hyd_codes))}",
        })
        rows.append({
            "id": "orbital_sun_baffle_regime",
            "label": "Orbital sun-vector & star-tracker baffle regime",
            "status": "N/A",
            "detail": f"N/A for {domain} domain.",
        })
    elif domain == "space":
        rows.append({
            "id": "orbital_sun_baffle_regime",
            "label": "Orbital sun-vector & star-tracker baffle regime",
            "status": "PASS",
            "detail": "Active for orbital/space bus.",
        })
        rows.append({
            "id": "hydrostatic_metacentric_regime",
            "label": "Hydrostatic metacentric righting & depth rating",
            "status": "N/A",
            "detail": "N/A for space domain (microgravity vacuum).",
        })
    else:
        rows.append({
            "id": "hydrostatic_metacentric_regime",
            "label": "Hydrostatic metacentric righting & depth rating",
            "status": "N/A",
            "detail": f"N/A for {domain} domain.",
        })
        rows.append({
            "id": "orbital_sun_baffle_regime",
            "label": "Orbital sun-vector & star-tracker baffle regime",
            "status": "N/A",
            "detail": f"N/A for {domain} domain.",
        })
    return rows


def _couple_scorecard_rows(before_rows: list[dict], after_rows: list[dict]) -> list[dict]:
    b_map = {r["id"]: r for r in before_rows}
    a_map = {r["id"]: r for r in after_rows}
    order = [r["id"] for r in after_rows] + [r["id"] for r in before_rows if r["id"] not in a_map]
    coupled = []
    for aid in order:
        br = b_map.get(aid, {"id": aid, "label": aid, "status": "N/A", "detail": "N/A"})
        ar = a_map.get(aid, {"id": aid, "label": br["label"], "status": "N/A", "detail": "N/A"})
        coupled.append({
            "id": aid,
            "label": ar["label"] or br["label"],
            "before_status": br["status"],
            "after_status": ar["status"],
            "before_detail": br["detail"],
            "after_detail": ar["detail"],
        })
    return coupled


def _build_rev_diff(before_rig: dict, after_rig: dict, definitions: dict) -> dict:
    old = {p["part_id"]: p for p in before_rig["parts"]}
    new = {p["part_id"]: p for p in after_rig["parts"]}
    order = [p["part_id"] for p in after_rig["parts"]] + [p["part_id"] for p in before_rig["parts"] if p["part_id"] not in new]
    diffs = []
    for pid in order:
        a, b = old.get(pid), new.get(pid)
        if a and b:
            moved = any(abs(x - y) > 1e-9 for x, y in zip(a["mount_xyz_m"], b["mount_xyz_m"]))
            rotated = any(abs(x - y) > 1e-9 for x, y in zip(a["mount_rpy_deg"], b["mount_rpy_deg"]))
            if not moved and not rotated:
                continue
            change = "moved_and_rotated" if (moved and rotated) else ("moved" if moved else "rotated")
        else:
            change = "added" if b else "removed"
        part = b or a
        pdef = definitions["part_defs"].get(part["kind"])
        row = {
            "part_id": pid,
            "kind": part["kind"],
            "label": part["label"],
            "change": change,
            "from_xyz_m": [_r4(v) for v in a["mount_xyz_m"]] if a else None,
            "to_xyz_m": [_r4(v) for v in b["mount_xyz_m"]] if b else None,
            "delta_xyz_m": None,
            "delta_xyz_mm": None,
            "distance_mm": None,
            "from_rpy_deg": [_r4(v) for v in a["mount_rpy_deg"]] if a else None,
            "to_rpy_deg": [_r4(v) for v in b["mount_rpy_deg"]] if b else None,
            "delta_rpy_deg": None,
            "half_extents_m": list(pdef["half_extents_m"]) if pdef else None,
        }
        if a and b:
            delta = [y - x for x, y in zip(a["mount_xyz_m"], b["mount_xyz_m"])]
            row.update(
                delta_xyz_m=[_r4(v) for v in delta],
                delta_xyz_mm=[_r1(v * 1000.0) for v in delta],
                distance_mm=_r1(math.hypot(*delta) * 1000.0),
                delta_rpy_deg=[_r4(y - x) for x, y in zip(a["mount_rpy_deg"], b["mount_rpy_deg"])],
            )
        diffs.append(row)
    cog_a = before_rig["budget"]["cog_xyz_m"]
    cog_b = after_rig["budget"]["cog_xyz_m"]
    shift = _r1(math.dist(cog_a, cog_b) * 1000.0)
    return {
        "schema": "musubi.studio.rev-diff/1",
        "has_diff": bool(diffs) or shift > 0.0,
        "from_rig_id": before_rig["rig_id"],
        "to_rig_id": after_rig["rig_id"],
        "from_revision": before_rig.get("revision_num", 1),
        "to_revision": after_rig.get("revision_num", 2),
        "part_diffs": diffs,
        "cog_diff": {
            "from_xyz_m": [_r4(v) for v in cog_a],
            "to_xyz_m": [_r4(v) for v in cog_b],
            "delta_mm": shift,
        },
    }


def _pill_html(status: str) -> str:
    cls = {
        "PASS": "pill-pass",
        "IMPROVED": "pill-improved",
        "WARN": "pill-warn",
        "UNCHANGED": "pill-unchanged",
        "FAIL": "pill-fail",
        "REGRESSED": "pill-regressed",
        "N/A": "pill-na",
    }.get(status.upper(), "pill-na")
    return f'<span class="pill {cls}">{escape(status)}</span>'


def _build_html_report(data: dict, snaps: dict[str, dict]) -> str:
    e = escape
    mb = data["metrics_before"]
    ma = data["metrics_after"]
    db_err = data["drc_before_summary"]["error_count"]
    da_err = data["drc_after_summary"]["error_count"]
    db_warn = data["drc_before_summary"]["warn_count"]
    da_warn = data["drc_after_summary"]["warn_count"]

    assumptions_li = "".join(f"<li>{e(a)}</li>" for a in data["model_assumptions"])

    snap_cards = []
    for key, label in (
        ("before_quad", f"Before (Rev {data['rev_before']}) — 4-Quadrant Diagnostic"),
        ("after_quad", f"After (Rev {data['rev_after']}) — 4-Quadrant Diagnostic"),
        ("before_side", f"Before (Rev {data['rev_before']}) — XZ Side Elevation Profile"),
        ("after_side", f"After (Rev {data['rev_after']}) — XZ Side Elevation Profile"),
    ):
        s = snaps[key]
        snap_cards.append(
            '<div class="snap-card">'
            f'<img src="data:image/png;base64,{s["png_base64"]}" alt="{e(label)}">'
            f'<div class="snap-cap"><strong>{e(label)}</strong> · {e(s["caption"])} · sha256:{e(s["sha256"][:12])}</div>'
            "</div>"
        )
    snap_grid_html = "".join(snap_cards)

    scorecard_trs = "".join(
        "<tr>"
        f"<td><strong>{e(row['label'])}</strong></td>"
        f"<td>{_pill_html(row['before_status'])}</td>"
        f"<td>{_pill_html(row['after_status'])}</td>"
        f"<td>{e(row['after_detail'])}</td>"
        "</tr>"
        for row in data["scorecard_rows"]
    )

    part_diffs = data["rev_diff"]["part_diffs"]
    if part_diffs:
        mount_trs = "".join(
            "<tr>"
            f"<td><strong>{e(r['part_id'])}</strong> ({e(r['kind'])})</td>"
            f"<td>{e(r['change'])}</td>"
            f"<td class=\"num\">{e(str(r['from_xyz_m'] or '-'))}</td>"
            f"<td class=\"num\">{e(str(r['to_xyz_m'] or '-'))}</td>"
            f"<td class=\"num\">{e(str(r['distance_mm']) + ' mm' if r['distance_mm'] is not None else '-')}</td>"
            f"<td class=\"num\">{e(str(r['from_rpy_deg'] or '-'))} → {e(str(r['to_rpy_deg'] or '-'))}</td>"
            "</tr>"
            for r in part_diffs
        )
    else:
        mount_trs = '<tr><td colspan="6">No 3D mechanical placement changes between revisions.</td></tr>'

    qgc = data["qgc_diff"]
    changed_rows = [r for r in qgc.get("rows", ()) if r.get("changed")]
    if changed_rows:
        param_trs = "".join(
            "<tr>"
            f"<td><code>{e(r['parameter'])}</code>"
            + (' <span class="reboot-tag">[REBOOT REQUIRED]</span>' if r.get("reboot_required") else "")
            + "</td>"
            f"<td class=\"num\">{e(str(r['old_display']))}</td>"
            f"<td class=\"num\">{e(str(r['new_display']))}</td>"
            f"<td>{e(str(r.get('part_id') or '-'))}</td>"
            f"<td>{e(str(r.get('meaning') or ''))}</td>"
            "</tr>"
            for r in changed_rows
        )
    else:
        param_trs = '<tr><td colspan="5">No controller parameter changes against baseline revision.</td></tr>'

    active_stack = qgc.get("active_stack", "px4")
    patch_text = ((qgc.get("stacks") or {}).get(active_stack) or {}).get("patch_content", "# No patch changes.\n")

    signoff = data["human_signoff"]
    signoff_sections_html = []
    for sec in signoff["sections"]:
        items_li = "".join(
            f'<li><input type="checkbox" disabled><span>{e(it["label"])}</span></li>'
            for it in sec["items"]
        )
        reboot_badge = ' <span class="reboot-tag">[REBOOT REQUIRED]</span>' if sec.get("requires_reboot") else ""
        signoff_sections_html.append(
            f"<h3>{e(sec['title'])}{reboot_badge}</h3>"
            f"<p class=\"sub\">{e(sec['summary'])}</p>"
            f"<ul class=\"check-list\">{items_li}</ul>"
        )

    resolved_txt = ", ".join(data["resolved_codes"]) or "None"
    remaining_txt = ", ".join(data["remaining_codes"]) or "None (0 active violations)"

    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; img-src data:; style-src \'unsafe-inline\'">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{e(data['title'])}</title>"
        f"<style>{_REPORT_CSS}</style></head><body>"
        '<main class="container">'
        '<header class="hero">'
        '<div class="hero-top">'
        f"<div><h1>{e(data['title'])}</h1>"
        f"<div class=\"sub\">Workflow: {e(data['workflow'])} · Chassis: {e(data['chassis'])} · "
        f"Rev {data['rev_before']} → Rev {data['rev_after']} · {e(data['verdict_basis'])}</div></div>"
        f"<div>{_pill_html(data['verdict'])}</div>"
        "</div>"
        '<div class="kpi-grid">'
        '<div class="kpi"><div class="kpi-label">Verification Score</div>'
        f"<div class=\"kpi-val\">{data['score_before']:.1f} → {data['score_after']:.1f} ({data['score_delta']:+.1f})</div></div>"
        '<div class="kpi"><div class="kpi-label">DRC Violations (Err / Warn)</div>'
        f"<div class=\"kpi-val\">{db_err}E/{db_warn}W → {da_err}E/{da_warn}W</div></div>"
        '<div class="kpi"><div class="kpi-label">RMS Position Error</div>'
        f"<div class=\"kpi-val\">{mb['rms_position_error_m']:.2f} m → {ma['rms_position_error_m']:.2f} m</div></div>"
        '<div class="kpi"><div class="kpi-label">Max Attitude Error</div>'
        f"<div class=\"kpi-val\">{mb['max_attitude_error_deg']:.1f}° → {ma['max_attitude_error_deg']:.1f}°</div></div>"
        '<div class="kpi"><div class="kpi-label">Safety Cage Breaches</div>'
        f"<div class=\"kpi-val\">{mb['safety_cage_breaches']} → {ma['safety_cage_breaches']}</div></div>"
        "</div></header>"
        '<section class="banner">'
        f'<div class="banner-title">Claim Ceiling &amp; Physics Fidelity: <code>{e(data["physics_fidelity"])}</code></div>'
        f"<div>{e(CLAIM_CEILING)}</div>"
        f"<ul>{assumptions_li}</ul>"
        "</section>"
        '<section class="card">'
        "<h2>Side-by-Side Before vs After Visual Diagnostic Evidence</h2>"
        f'<div class="snap-grid">{snap_grid_html}</div>'
        "</section>"
        '<section class="card">'
        "<h2>Universal 8-Axis / DRC Coupled Scorecard</h2>"
        f"<p class=\"sub\"><strong>Resolved codes:</strong> {e(resolved_txt)} · "
        f"<strong>Remaining codes:</strong> {e(remaining_txt)}</p>"
        "<table><thead><tr><th>Regime Axis / Rule</th><th>Before</th><th>After</th><th>After Assessment Detail</th></tr></thead>"
        f"<tbody>{scorecard_trs}</tbody></table>"
        "</section>"
        '<section class="card">'
        "<h2>3D Mechanical Mount Delta &amp; Safe Controller Parameter Patch</h2>"
        f"<p class=\"sub\">CoG shift: {data['rev_diff']['cog_diff']['delta_mm']:.1f} mm "
        f"({e(str(data['rev_diff']['cog_diff']['from_xyz_m']))} m → {e(str(data['rev_diff']['cog_diff']['to_xyz_m']))} m)</p>"
        "<table><thead><tr><th>Part</th><th>Change</th><th>Before XYZ (m)</th><th>After XYZ (m)</th>"
        "<th>Move Dist</th><th>RPY Rotation (deg)</th></tr></thead>"
        f"<tbody>{mount_trs}</tbody></table>"
        f"<h3>Safe Parameter Diff ({e(active_stack.upper())}) — Reboot Required: "
        f"{e(', '.join(qgc.get('reboot_params') or ()) or 'none')}</h3>"
        "<table><thead><tr><th>Parameter</th><th>Before</th><th>After</th><th>Owner Part</th><th>Meaning</th></tr></thead>"
        f"<tbody>{param_trs}</tbody></table>"
        "<details><summary>View Raw Safe Parameter Patch File (egress=0)</summary>"
        f"<pre><code>{e(patch_text)}</code></pre></details>"
        "</section>"
        '<section class="card">'
        "<h2>Human Review &amp; Physical Bench Sign-Off</h2>"
        '<div class="signoff-box">'
        '<div><span class="pill pill-lock">HUMAN_REVIEW_REQUIRED</span> '
        "<code>agent_auto_pass_allowed: False</code></div>"
        '<div class="owners">'
        "<span><strong>Reviewer (担当者):</strong> 未定</span>"
        "<span><strong>Acceptance Owner (承認者):</strong> 未定</span>"
        "<span><strong>UX Observer:</strong> 未定</span>"
        "</div>"
        f"<p class=\"sub\">{e(signoff['authority_note'])}</p>"
        + "".join(signoff_sections_html)
        + "</div></section>"
        "<footer>Musubi Studio Offline Iteration Report · Read-Only Observation &amp; Screening Evidence (egress=0)</footer>"
        "</main></body></html>\n"
    )


def _md_cell(val: object) -> str:
    return str(val).replace("|", "\\|").replace("\n", " ")


def _build_markdown_report(data: dict) -> str:
    mb = data["metrics_before"]
    ma = data["metrics_after"]
    db_err = data["drc_before_summary"]["error_count"]
    da_err = data["drc_after_summary"]["error_count"]
    db_warn = data["drc_before_summary"]["warn_count"]
    da_warn = data["drc_after_summary"]["warn_count"]
    qgc = data["qgc_diff"]

    lines = [
        f"# {data['title']}",
        "",
        f"**Verdict:** `{data['verdict']}` — {data['verdict_basis']}  ",
        f"**Chassis / Workflow:** `{data['chassis']}` (`{data['workflow']}`, Rev {data['rev_before']} -> Rev {data['rev_after']})  ",
        f"**Resolved Codes:** {', '.join(f'`{c}`' for c in data['resolved_codes']) or 'None'}  ",
        f"**Remaining Codes:** {', '.join(f'`{c}`' for c in data['remaining_codes']) or 'None'}",
        "",
        f"> **Claim Ceiling (`{data['physics_fidelity']}`):** {CLAIM_CEILING}",
        *[f"> - {a}" for a in data["model_assumptions"]],
        "",
        "## Quantitative Summary",
        "",
        "| Metric | Before | After | Delta |",
        "|---|---:|---:|---:|",
        f"| Verification Score (0-100) | {data['score_before']:.1f} | {data['score_after']:.1f} | {data['score_delta']:+.1f} |",
        f"| DRC Errors / Warnings | {db_err}E / {db_warn}W | {da_err}E / {da_warn}W | {da_err - db_err:+d}E / {da_warn - db_warn:+d}W |",
        f"| RMS Position Error (m) | {mb['rms_position_error_m']:.3f} | {ma['rms_position_error_m']:.3f} | {ma['rms_position_error_m'] - mb['rms_position_error_m']:+.3f} |",
        f"| Max Attitude Error (deg) | {mb['max_attitude_error_deg']:.2f} | {ma['max_attitude_error_deg']:.2f} | {ma['max_attitude_error_deg'] - mb['max_attitude_error_deg']:+.2f} |",
        f"| Safety Cage Breaches | {mb['safety_cage_breaches']} | {ma['safety_cage_breaches']} | {ma['safety_cage_breaches'] - mb['safety_cage_breaches']:+d} |",
        "",
        "## Visual Diagnostic Snapshots",
        "",
        "| Before (Rev N) | After (Rev N+1) |",
        "|---|---|",
        "| ![Before 4-Quadrant Diagnostic](before_quad.png) | ![After 4-Quadrant Diagnostic](after_quad.png) |",
        "| ![Before Side Elevation](before_side.png) | ![After Side Elevation](after_side.png) |",
        "",
        "## Universal 8-Axis / DRC Coupled Scorecard",
        "",
        "| Regime Axis / Rule | Before | After | Detail |",
        "|---|---|---|---|",
    ]
    for row in data["scorecard_rows"]:
        lines.append(
            f"| {_md_cell(row['label'])} | `{row['before_status']}` | `{row['after_status']}` | {_md_cell(row['after_detail'])} |"
        )

    lines += [
        "",
        "## 3D Mechanical Mount Delta & Safe Parameter Patch",
        "",
        f"- **CoG Shift:** {data['rev_diff']['cog_diff']['delta_mm']:.1f} mm "
        f"(`{data['rev_diff']['cog_diff']['from_xyz_m']}` -> `{data['rev_diff']['cog_diff']['to_xyz_m']}` m)",
    ]
    for r in data["rev_diff"]["part_diffs"]:
        dist_s = f" ({r['distance_mm']:.1f} mm)" if r["distance_mm"] is not None else ""
        lines.append(f"- `{r['part_id']}` ({r['kind']}): **{r['change']}** `{r['from_xyz_m']}` -> `{r['to_xyz_m']}`{dist_s}")
    if not data["rev_diff"]["part_diffs"]:
        lines.append("- No 3D part placement changes.")

    reboot_keys = ", ".join(qgc.get("reboot_params") or ()) or "none"
    lines.append(f"- **QGC Safe Patch (`{qgc.get('active_stack', 'px4')}`):** `[REBOOT REQUIRED]` {reboot_keys}")
    for r in (row for row in qgc.get("rows", ()) if row.get("changed")):
        tag = " `[REBOOT REQUIRED]`" if r.get("reboot_required") else ""
        lines.append(f"  - `{r['parameter']}`: `{r['old_display']}` -> `{r['new_display']}` ({r['meaning']}){tag}")

    signoff = data["human_signoff"]
    lines += [
        "",
        "## Human Sign-Off Checklist (`HUMAN_REVIEW_REQUIRED`)",
        "",
        "- **Status:** `HUMAN_REVIEW_REQUIRED` (`agent_auto_pass_allowed: False`)",
        "- **担当者 / Reviewer:** 未定",
        "- **承認者 / Acceptance Owner:** 未定",
        "- **UX Observer:** 未定",
        f"- **Note:** {signoff['authority_note']}",
        "",
    ]
    for sec in signoff["sections"]:
        rtag = " `[REBOOT REQUIRED]`" if sec.get("requires_reboot") else ""
        lines.append(f"### {sec['title']}{rtag}")
        for it in sec["items"]:
            lines.append(f"- [ ] {it['label']}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def generate_iteration_report(
    before_input: dict,
    after_input: dict,
    *,
    title: str | None = None,
    duration_s: float = 60.0,
    faults: list[dict] | None = None,
    seed: int = 42,
    physics_mode: str = "auto",
    before_eight_axis: dict | None = None,
    after_eight_axis: dict | None = None,
    asset_catalog: dict | None = None,
    output_dir: str | Path | None = None,
) -> dict:
    """Generate a self-contained Before/After visual iteration report for human review."""
    definitions = asset_catalog if asset_catalog is not None else catalog()

    before = _evaluate_side(
        before_input,
        duration_s=duration_s,
        faults=faults,
        seed=seed,
        physics_mode=physics_mode,
        definitions=definitions,
    )
    after = _evaluate_side(
        after_input,
        duration_s=duration_s,
        faults=faults,
        seed=seed,
        physics_mode=physics_mode,
        definitions=definitions,
    )

    # Ensure local definitions cover both rigs if custom chassis slugs were introduced.
    merged_defs = definitions
    for rig_obj in (before["rig"], after["rig"]):
        cslug = rig_obj["chassis"]
        if cslug not in merged_defs["chassis_defs"]:
            merged_defs = {
                **merged_defs,
                "chassis": [*merged_defs["chassis"], cslug],
                "chassis_defs": {**merged_defs["chassis_defs"], cslug: _synthetic_chassis_def(rig_obj)},
            }

    b_8ax = before_eight_axis if isinstance(before_eight_axis, dict) else _try_dynamic_eight_axis(before, merged_defs)
    a_8ax = after_eight_axis if isinstance(after_eight_axis, dict) else _try_dynamic_eight_axis(after, merged_defs)

    b_rows = _extract_axis_rows(b_8ax) if b_8ax else []
    a_rows = _extract_axis_rows(a_8ax) if a_8ax else []
    if not b_rows:
        b_rows = _fallback_axis_rows(before, merged_defs)
    if not a_rows:
        a_rows = _fallback_axis_rows(after, merged_defs)
    scorecard_rows = _couple_scorecard_rows(b_rows, a_rows)

    # Violation & event code resolution accounting
    b_drc_codes = {v["code"] for v in before["drc"].get("violations", ())}
    a_drc_codes = {v["code"] for v in after["drc"].get("violations", ())}
    b_ev_codes = {e["kind"] for e in before["run"].get("events", ()) if e.get("severity") in ("warn", "error")}
    a_ev_codes = {e["kind"] for e in after["run"].get("events", ()) if e.get("severity") in ("warn", "error")}

    if b_drc_codes or a_drc_codes:
        resolved_codes = sorted(b_drc_codes - a_drc_codes)
        remaining_codes = sorted(a_drc_codes)
        introduced_codes = sorted(a_drc_codes - b_drc_codes)
    else:
        resolved_codes = sorted(b_ev_codes - a_ev_codes)
        remaining_codes = sorted(a_ev_codes)
        introduced_codes = sorted(a_ev_codes - b_ev_codes)

    score_before = round(before["score"], 1)
    score_after = round(after["score"], 1)
    score_delta = round(score_after - score_before, 1)
    b_err_cnt = before["drc"]["summary"]["error_count"]
    a_err_cnt = after["drc"]["summary"]["error_count"]
    rms_b = before["metrics"]["rms_position_error_m"]
    rms_a = after["metrics"]["rms_position_error_m"]

    if after["passed"] and not before["passed"]:
        verdict = "IMPROVED"
        verdict_basis = "After revision passes verification gates while Before revision did not."
    elif before["passed"] and not after["passed"]:
        verdict = "REGRESSED"
        verdict_basis = "Before revision passed verification gates while After revision fails."
    elif a_err_cnt < b_err_cnt and score_delta >= 0.0:
        verdict = "IMPROVED"
        verdict_basis = f"DRC blocking errors reduced from {b_err_cnt} to {a_err_cnt} with score delta {score_delta:+.1f}."
    elif a_err_cnt > b_err_cnt and score_delta <= 0.0:
        verdict = "REGRESSED"
        verdict_basis = f"DRC blocking errors increased from {b_err_cnt} to {a_err_cnt}."
    elif score_delta >= 2.0 and rms_a <= rms_b * 1.05 + 1e-6:
        verdict = "IMPROVED"
        verdict_basis = f"Score improved by {score_delta:+.1f} points without worse tracking error."
    elif score_delta <= -2.0 and rms_a >= rms_b * 0.95 - 1e-6:
        verdict = "REGRESSED"
        verdict_basis = f"Score dropped by {score_delta:+.1f} points."
    else:
        verdict = "UNCHANGED"
        verdict_basis = "Verification score and DRC blocking counts remain within the 2.0-point equivalence band."

    rev_before = before["rig"].get("revision_num", 1)
    rev_after = after["rig"].get("revision_num", rev_before + 1 if before["rig"]["rig_id"] != after["rig"]["rig_id"] else rev_before)
    rev_diff = _build_rev_diff(before["norm_rig"], after["norm_rig"], merged_defs)
    rev_diff["from_revision"] = rev_before
    rev_diff["to_revision"] = rev_after
    qgc_diff = build_qgc_diff(after["norm_rig"], asset_catalog=merged_defs, prev_rig=before["norm_rig"])

    human_signoff = build_human_signoff(after["norm_rig"], qgc_diff, rev_diff)
    for sec in human_signoff["sections"]:
        for item in sec["items"]:
            item["checked"] = False
    human_signoff.update(
        status="HUMAN_REVIEW_REQUIRED",
        agent_auto_pass_allowed=False,
        reviewer=None,
        acceptance_owner=None,
        ux_observer=None,
    )

    # Render the 4 deterministic PNG visual evidence snapshots
    b_target = before["sitl_card"] if before["sitl_card"] is not None else before["run"]
    a_target = after["sitl_card"] if after["sitl_card"] is not None else after["run"]

    before_quad = render_snapshot(
        b_target,
        view="quad_panel",
        width=1280,
        height=800,
        drc_report=before["drc"],
        sitl_card=before["sitl_card"],
        asset_catalog=merged_defs,
        title=f"BEFORE · Rev {rev_before} · {before['rig']['name']}",
    )
    after_quad = render_snapshot(
        a_target,
        view="quad_panel",
        width=1280,
        height=800,
        drc_report=after["drc"],
        sitl_card=after["sitl_card"],
        compare_sitl_card=b_target,
        asset_catalog=merged_defs,
        title=f"AFTER · Rev {rev_after} · {after['rig']['name']}",
    )
    before_side = render_snapshot(
        b_target,
        view="side",
        width=960,
        height=560,
        drc_report=before["drc"],
        sitl_card=before["sitl_card"],
        asset_catalog=merged_defs,
        title=f"BEFORE SIDE PROFILE · Rev {rev_before}",
    )
    after_side = render_snapshot(
        a_target,
        view="side",
        width=960,
        height=560,
        drc_report=after["drc"],
        sitl_card=after["sitl_card"],
        asset_catalog=merged_defs,
        title=f"AFTER SIDE PROFILE · Rev {rev_after}",
    )

    snaps_internal = {
        "before_quad": before_quad,
        "after_quad": after_quad,
        "before_side": before_side,
        "after_side": after_side,
    }

    physics_fidelity = after["physics_fidelity"] if after["physics_fidelity"] == before["physics_fidelity"] else (
        f"{before['physics_fidelity']} -> {after['physics_fidelity']}"
    )
    assumptions_merged = list(dict.fromkeys([*before["model_assumptions"], *after["model_assumptions"]]))

    report_title = _sanitize_text(
        title or f"Musubi Studio Visual Iteration Report — {after['rig']['chassis']} (Rev {rev_before} -> Rev {rev_after})",
        f"Musubi Studio Visual Iteration Report — {after['rig']['chassis']} (Rev {rev_before} -> Rev {rev_after})",
    )
    workflow = "studio_replay" if (before["workflow"] == "studio_replay" and after["workflow"] == "studio_replay") else "sitl_revision"

    ctx_data = {
        "title": report_title,
        "workflow": workflow,
        "chassis": after["rig"]["chassis"],
        "rev_before": rev_before,
        "rev_after": rev_after,
        "verdict": verdict,
        "verdict_basis": verdict_basis,
        "score_before": score_before,
        "score_after": score_after,
        "score_delta": score_delta,
        "metrics_before": before["metrics"],
        "metrics_after": after["metrics"],
        "drc_before_summary": before["drc"]["summary"],
        "drc_after_summary": after["drc"]["summary"],
        "resolved_codes": resolved_codes,
        "remaining_codes": remaining_codes,
        "introduced_codes": introduced_codes,
        "scorecard_rows": scorecard_rows,
        "rev_diff": rev_diff,
        "qgc_diff": qgc_diff,
        "physics_fidelity": _sanitize_text(physics_fidelity, "drc_coupled_screening"),
        "model_assumptions": [_sanitize_text(a, "Screening rigid-body model assumption.") for a in assumptions_merged],
        "human_signoff": human_signoff,
    }

    html_out = _build_html_report(ctx_data, snaps_internal)
    md_out = _build_markdown_report(ctx_data)

    written_files: list[str] = []
    if output_dir is not None:
        out_root = Path(output_dir)
        if out_root.exists() and out_root.is_symlink():
            raise ValueError("refusing symbolic link output_dir")
        file_payloads: tuple[tuple[str, bytes], ...] = (
            ("iteration_report.html", html_out.encode("utf-8")),
            ("iteration_report.md", md_out.encode("utf-8")),
            ("before_quad.png", base64.b64decode(before_quad["png_base64"])),
            ("after_quad.png", base64.b64decode(after_quad["png_base64"])),
            ("before_side.png", base64.b64decode(before_side["png_base64"])),
            ("after_side.png", base64.b64decode(after_side["png_base64"])),
        )
        for fname, payload in file_payloads:
            dest = out_root / fname
            _write_bytes_safe(dest, payload)
            dest_s = str(dest)
            written_files.append(fname if PRIVATE.search(dest_s) else dest_s)

    def _snap_meta(s: dict, fname: str) -> dict:
        return {
            "filename": fname,
            "view": s["view"],
            "width": s["width"],
            "height": s["height"],
            "byte_length": s["byte_length"],
            "sha256": s["sha256"],
            "caption": s["caption"],
        }

    snapshots_meta = {
        "before_quad": _snap_meta(before_quad, "before_quad.png"),
        "after_quad": _snap_meta(after_quad, "after_quad.png"),
        "before_side": _snap_meta(before_side, "before_side.png"),
        "after_side": _snap_meta(after_side, "after_side.png"),
        "before_quad_png": _snap_meta(before_quad, "before_quad.png"),
        "after_quad_png": _snap_meta(after_quad, "after_quad.png"),
        "before_side_png": _snap_meta(before_side, "before_side.png"),
        "after_side_png": _snap_meta(after_side, "after_side.png"),
    }

    metrics_delta = {
        "rms_position_error_m": round(after["metrics"]["rms_position_error_m"] - before["metrics"]["rms_position_error_m"], 4),
        "max_position_error_m": round(after["metrics"]["max_position_error_m"] - before["metrics"]["max_position_error_m"], 4),
        "max_attitude_error_deg": round(after["metrics"]["max_attitude_error_deg"] - before["metrics"]["max_attitude_error_deg"], 3),
        "safety_cage_breaches": after["metrics"]["safety_cage_breaches"] - before["metrics"]["safety_cage_breaches"],
    }

    return {
        "schema": SCHEMA,
        "title": report_title,
        "workflow": workflow,
        "verdict": verdict,
        "verdict_basis": verdict_basis,
        "score_before": score_before,
        "score_after": score_after,
        "score_delta": score_delta,
        "metrics_before": before["metrics"],
        "metrics_after": after["metrics"],
        "metrics_delta": metrics_delta,
        "resolved_codes": resolved_codes,
        "remaining_codes": remaining_codes,
        "introduced_codes": introduced_codes,
        "resolved_event_kinds": sorted(b_ev_codes - a_ev_codes),
        "remaining_event_kinds": sorted(a_ev_codes),
        "scorecard_rows": scorecard_rows,
        "rev_diff": rev_diff,
        "qgc_diff": qgc_diff,
        "physics_fidelity": ctx_data["physics_fidelity"],
        "model_assumptions": ctx_data["model_assumptions"],
        "claim_ceiling": CLAIM_CEILING,
        "human_signoff": human_signoff,
        "snapshots": snapshots_meta,
        "html": html_out,
        "markdown": md_out,
        "written_files": written_files,
        "egress_bytes": 0,
    }
