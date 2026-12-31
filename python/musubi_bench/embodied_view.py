"""Bounded Spatial UI projection. Radii in metres and FOV in degrees."""
import json

from musubi_py import summarize_embodied_observations
from .spatial_ui import ANCHOR


def build_embodied_spatial_ui(summary_or_items, *, anchor="body"):
    if not isinstance(anchor, str) or not ANCHOR.fullmatch(anchor):
        raise ValueError("invalid spatial anchor")
    report = summary_or_items
    if not isinstance(report, dict) or "coverage" not in report:
        report = summarize_embodied_observations(report["items"] if isinstance(report, dict) else report)
    at = json.dumps(anchor)
    lines = ['links=RibbonTrack(bands=["link_state","divergence"])']
    codes = {"ORDER_UNKNOWN": report["order_unknown_count"],
             "RESPONDER_PRESENCE_OVERLAP": len(report["responder_presence_overlap"])}
    groups = [[], [], [], [], []]
    coverage, diffs, frames, findings, alerts = groups
    holds = len(report.get("active_retention_holds", []))
    paused = report.get("media_stream_anchors", {}).get("preempted_stream_count", 0)
    if holds:
        codes["ACTIVE_RETENTION_HOLDS"] = holds
        alerts.append(f'hold=EnvelopeShape(anchor={at},kind="torus",wake=0)')
    if paused:
        codes["MEDIA_PREEMPTED"] = paused
        alerts.append(f'paused=CometMarker(anchor={at},wake=0)')
    for i, audit in enumerate(report.get("operating_envelope_audits", [])):
        verdict = audit["verdict"]
        codes[verdict] = codes.get(verdict, 0) + 1
        if verdict in ("breached", "approaching_boundary"):
            shape = "torus" if verdict == "breached" else "ellipsoid"
            alerts.append(f'boundary{i}=EnvelopeShape(anchor={at},kind="{shape}",wake=0)')
    for i, fault in enumerate(report.get("active_subsystem_faults", [])):
        code = fault["subsystem_kind"]
        codes[code] = codes.get(code, 0) + 1
        alerts.append(f'fault{i}=CometMarker(anchor={at},wake=0)')
    for i, row in enumerate(report["coverage"]):
        remediation = row["remediation_class"]
        code = row["verdict"] if remediation == "unspecified" else remediation
        codes[code] = codes.get(code, 0) + 1
        shape = {"reposition_same_modality": "torus", "cross_modality_or_surface_required": "ellipsoid"}.get(
            remediation, "sphere")
        radius = row["characteristic_extent_mm"] / 2000
        ratio = 1 if row["verdict"] == "abstain" else 0.5
        coverage.append(f'band{i}=EnvelopeShape(anchor={at},kind="{shape}",radius={radius},ratio={ratio},wake=0)')
    for i, row in enumerate(report["spatial_diffs"]):
        fraction = row["observed_coverage_permille"] / 1000
        codes[row["global_disposition"]] = codes.get(row["global_disposition"], 0) + 1
        diffs.append(f'region{i}=EnvelopeShape(anchor={at},kind="torus",ratio={fraction},wake=0)')
        if row["local_candidates"]:
            diffs.append(f'finding{i}=CometMarker(anchor={at},wake=0)')
    blocked = set(report["cross_modality_or_surface_required"]) | set(report["reposition_same_modality"])
    for i, k in enumerate(report["keyframes"]):
        codes[k["status"]] = codes.get(k["status"], 0) + 1
        error = min(10**9, k.get("clock_max_error_ms") or 0)
        occluded = int(k["subject_id"] in blocked)
        angles = [k.get("mount_"+axis+"_deg") for axis in ("roll", "pitch", "yaw")]
        if None in angles:
            codes["mount-angles-unspecified"] = codes.get("mount-angles-unspecified", 0) + 1
            frames.append(f'mount{i}=CometMarker(anchor={at},wake=0)')
        # A legacy FOV-only view has no orientation. Withhold unmeasured capture frusta.
        if None not in angles or ("mark" not in k and "mount_angles_status" not in k):
            mount = "" if None in angles else f',mount_rpy_deg={json.dumps(angles, allow_nan=False)}'
            frames.append(f'view{i}=FrustumField(anchor={at},occluded={occluded},clock_skew_ms={error},'
                          f'hfov_deg={k["hfov_deg"]},vfov_deg={k["vfov_deg"]}{mount},wake=0)')
        if k.get("pos_sigma_m") is not None:
            radius = min(10**9, k["pos_sigma_m"])
            frames.append(f'uncertainty{i}=EnvelopeShape(anchor={at},kind="sphere",radius={radius},ratio=.5,wake=0)')
        if i < 4:
            codes[f"FOV_DEG_{i}"] = [k["hfov_deg"], k["vfov_deg"]]
    for i, r in enumerate(report["field_resolutions"]):
        codes[r["outcome"]] = codes.get(r["outcome"], 0) + 1
        findings.append(f'resolution{i}=CometMarker(anchor={at},wake=0)')
        if r.get("on_scene_radius_m") is not None:
            radius = min(10**9, r["on_scene_radius_m"])
            findings.append(f'scene{i}=EnvelopeShape(anchor={at},kind="sphere",radius={radius},ratio=.5,wake=0)')
    # Interleave categories so a large coverage map cannot hide evidence loss.
    for i in range(23):
        for group in groups:
            if i < len(group) and len(lines) < 24:
                lines.append(group[i])
    codes["OMITTED_PRIMITIVES"] = sum(map(len, groups)) + 1 - len(lines)
    entries = sorted(codes.items())
    for i in range(0, len(entries), 5):
        body = json.dumps(dict(entries[i:i+5]), separators=(",", ":"), allow_nan=False)
        lines.append(f'audit{i}=DrawerSection(kind="note",body={json.dumps(body)})')
    return "\n".join(lines) + "\n"
