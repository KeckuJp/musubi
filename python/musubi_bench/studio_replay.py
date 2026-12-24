"""Bind decoded observations to mounted parts and evaluate their local replay."""

from copy import deepcopy
from math import atan2, degrees, floor

from .byop_trace import actuator_state, angles as checked_angles, build_physics_spec
from .catalog_loader import catalog
from .log_xray import Timeline, inspect_log, project
from .provenance import comparison, observation_comparison
from .rig_reconstruct import can_reconstruct_from_params, reconstruct_rig
from .shadow_twin import attach_stopping_cones, shadow_twin
from .spatial import cage_reasons, event, frame, make_run, normalize_rig, part

# Catalog models that play the same role as the generic flight controller and receivers.
ROLE_KINDS = dict(flight_controller=("flight_controller", "fc_h7_redundant"),
                  gnss=("gnss", "rtk_antenna", "gnss_rtk_dualband"))


def observation_rig(name, source, chassis="quadrotor", studio_dir=None):
    return normalize_rig(dict(name=name, chassis=chassis, authored_by=source, safety_cage=dict(enabled=False),
                              parts=[part("capture", "mcu_node", [0, 0, .02], label="Observation input",
                                          binding="local://observations")]), studio_dir)


def target_part(parts, role):
    # External magnetometers ride on the GNSS mast; without one the controller's internal compass is active.
    if role == "compass":
        role = "gnss"
    if role in ("gnss", "gnss_secondary"):
        receivers = [p for p in parts if p["kind"] in ROLE_KINDS["gnss"]]
        if receivers:
            return receivers[min(int(role == "gnss_secondary"), len(receivers)-1)]
    for name in (role, "flight_controller", "compute_box"):
        for kind in ROLE_KINDS.get(name, (name,)):
            for p in parts:
                if p["kind"] == kind:
                    return p
    return parts[0]


def local_track(points, coordinates, primary_frame, origin):
    if coordinates == "geodetic":
        return Timeline([(t, *project(origin, xyz)) for t, *xyz in points])
    offset = origin if primary_frame == "local_enu" else (0., 0., 0.)
    return Timeline([(t, *(a-b for a, b in zip(xyz, offset))) for t, *xyz in points])


def sampled_angles(track, tick):
    left, right = track.bracket(tick)
    roll, pitch, yaw = track.fixes[right if right-tick <= tick-left else left]
    return [round(angle, 3) for angle in (roll, pitch, (270-yaw) % 360 - 180)]


def log_run(data, filename, rig=None, *, studio_dir=None):
    # Older callers supplied the catalog directory as the third argument.
    if rig is not None and not isinstance(rig, dict):
        studio_dir, rig = rig, None
    report = inspect_log(data, filename, paired=rig is not None)
    fmt, points = report["detected_format"], report["positions"]
    bound = bool(rig and points and (fmt != "netcdf3" or rig["chassis"] in ("usv", "rov")))
    definitions = catalog(studio_dir)
    reconstruction = None
    params = report.get("extracted_params") or {}
    rebuild_error = None
    if not bound and fmt != "netcdf3" and can_reconstruct_from_params(params):
        # No composed rig to bind: rebuild one from the parameters the controller logged.
        try:
            rebuilt = reconstruct_rig(params, source_name=filename, asset_catalog=definitions)
        except ValueError as exc:
            rebuilt, rebuild_error = None, str(exc)
        if rebuilt:
            reconstruction = {k: rebuilt[k] for k in ("schema", "detected_stack", "chassis", "parameter_count",
                                                      "recognized_keys", "notes")}
            if points and rig is None:
                # Pair the receivers again now that a rig will carry both tracks.
                report = inspect_log(data, filename, paired=True)
                points = report["positions"]
            rig, bound = rebuilt["rig"], bool(points)
    if bound:
        rig = normalize_rig(deepcopy(rig), asset_catalog=definitions)
        for p in rig["parts"]:
            p.update(status="ok", issue_title=None, issue_detail=None)
    else:
        rig = observation_rig("Capture inspection", "log", "usv" if fmt == "netcdf3" else "quadrotor", studio_dir)
    parts = rig["parts"]
    sensor = target_part(parts, "gnss" if report["coordinate_frame"] == "geodetic" else "flight_controller")
    issues = report["anomalies"]
    if bound and fmt in ("mavlink_tlog", "mavlink_raw"):
        system = report["position_source"][0][0]
        issues = [item for item in issues if item.get("system_id") in (None, system)]
    systems = report["subsystem_events"] if bound else []
    # Field pathologies need a mounted part to point at, like subsystem events.
    pathologies = report.get("field_events", []) if bound else []
    events = []
    measurement = observation_comparison("log_drop", placeholder=not points)
    if not points:
        pose = frame(0., [0., 0., .5], part_statuses={"capture": "warn"})
        handoff = report["adapter_handoff"]
        preview = "\n".join(handoff["preview_lines"]) or "(empty capture)"
        event(events, pose, "ADAPTER_NEEDED", "capture", "No decoded 3D position",
              f"{fmt} · raw bytes\n{preview}", handoff["init_command"])
        sensor.update(status="warn", issue_title="Position adapter needed", issue_detail=events[0]["detail"])
        frames = [pose]
        headline = "Stationary bench pose. No trajectory could be decoded."
    else:
        origin = points[0][1:]
        coords = report["coordinate_frame"]
        ref = local_track(points, coords, coords, origin)
        aux = climb = None
        if bound and len(report["secondary_positions"]) >= 2:
            candidate = local_track(report["secondary_positions"], report["secondary_frame"], coords, origin)
            if len(candidate.times) >= 2 and max(candidate.times[0], ref.times[0]) <= min(candidate.times[-1], ref.times[-1]):
                aux = candidate
                measurement = comparison(**report["comparison_hint"])
                if report["climb_reference"]:
                    climb = Timeline(report["climb_reference"])
        duration = max(ref.times[-1], report["summary"]["duration_s"])
        step = max(.2, duration / 2048)
        ticks = set(ref.times) | {duration, 0.}
        if aux:
            ticks.update(t for t in aux.times if ref.times[0] <= t <= ref.times[-1])
        ticks.update(round(i * step, 6) for i in range(floor(duration / step) + 1))
        ticks.update(max(0., e["time_s"]) for e in systems)
        ticks.update(max(0., e["time_s"]) for e in pathologies)
        silent_edges = {}
        for issue in issues:
            end = max(0., issue["time_s"])
            ticks.add(end)
            if issue["start_s"] is not None and issue["channel"] in (None, report["position_source"]):
                start = max(0., issue["start_s"])
                if start < end:
                    ticks.add(start)
                    silent_edges[start] = silent_edges.get(start, 0) + 1
                    silent_edges[end] = silent_edges.get(end, 0) - 1
        frames = []
        silent = 0
        attitude = Timeline(report['attitudes'])
        desired = Timeline(report['desired_attitudes'])
        ordered = sorted(ticks)
        if any(ref.times[0] <= tick <= ref.times[-1] for tick in attitude.times):
            ticks = set(ref.times) | {tick for tick in attitude.times if 0 <= tick <= duration}
            ordered = sorted(ticks)
            if len(ordered) > 2048:
                ordered = [ordered[index * (len(ordered)-1) // 2047] for index in range(2048)]
        else:
            attitude = None
        samples = dict(report.get('twin_samples', [])) if bound else {}
        spec = build_physics_spec(rig, definitions) if bound and (samples or len(ordered) >= 3) else None
        measured = set()
        edges = iter(sorted(silent_edges.items()))
        edge = next(edges, None)
        for t in ordered:
            start, end = ref.bracket(t)
            a, b = ref.fixes[start], ref.fixes[end]
            yaw = degrees(atan2(b[1] - a[1], b[0] - a[0])) if a != b else (frames[-1]["real_rpy_deg"][2] if frames else 0.)
            while edge and edge[0] <= t:
                silent += edge[1]
                edge = next(edges, None)
            angles = sampled_angles(attitude, t) if attitude else [0, 0, yaw]
            paired = aux and max(ref.times[0], aux.times[0]) <= t <= min(ref.times[-1], aux.times[-1])
            f = frame(t, climb.at(t) if climb and paired else ref.at(t), aux.at(t) if paired else None, real_rpy_deg=angles,
                      ghost_rpy_deg=sampled_angles(desired, t) if attitude and desired.times else list(angles), signal_state="silent" if silent else "ok",
                      part_statuses={sensor["part_id"]: "silent" if silent else "ok"})
            if aux:
                f["comparison_valid"] = bool(paired)
            if climb:
                f["vertical_source"] = "CTUN.Alt" if paired else "position"
            if bound:
                sample = samples.get(t, {})
                if 'real_rpy_deg' in sample:
                    f['real_rpy_deg'] = checked_angles(sample['real_rpy_deg'])
                    measured.add(t)
                loads = {key: sample[key] for key in ('u_norm', 'thrust_n') if key in sample}
                if loads:
                    f['act'], exceeded = actuator_state(loads, spec['actuators'])
                    if exceeded:
                        raise ValueError('log actuator outside bound rig envelope')
                prev = frames[-1] if frames else None
                reasons, contact = cage_reasons(f, prev, rig["safety_cage"], observed=True)
                f["guard_blocked"] = bool(reasons)
                if reasons and not (prev and prev["guard_blocked"]):
                    event(events, f, "SAFETY_CAGE_BLOCK", None, "Observed cage breach", ", ".join(reasons),
                          "Inspect the reported tracks at this time.", "error", contact)
            frames.append(f)
        headline = f"{fmt} positions relative to the first fix. Intermediate poses and headings are for display."
        if bound and report["summary"]["subsystem_events_omitted"]:
            headline += f" {report['summary']['subsystem_events_omitted']} earlier subsystem messages omitted."
        if fmt == "netcdf3" or report["summary"]["clock_basis"] == "unknown":
            headline += " Playback uses sample order where timestamps are absent."
        if reconstruction and bound:
            headline += (f" 3D {reconstruction['chassis']} rig reconstructed from {reconstruction['parameter_count']} "
                         f"embedded {reconstruction['detected_stack']} parameters.")
    if rebuild_error:
        headline += f" Embedded parameters could not rebuild a rig ({rebuild_error})."
    diagnostics = report["summary"].get("diagnostics", [])
    truncated = next((d for d in diagnostics if d["code"] == "LOG_TRUNCATED"), None)
    if truncated:
        headline += (f" Log truncated: {truncated['recovered_records']} complete records recovered before "
                     f"{truncated['trailing_bytes']} trailing bytes.")
    unplaced = report.get("field_events", []) if not bound else []
    if unplaced:
        kinds = ", ".join(dict.fromkeys(e["kind"] for e in unplaced))
        headline += f" {len(unplaced)} field pathology finding(s) ({kinds}) need a bound rig to place in 3D."
    timing = dict(report.get('exposures', []))
    for pose in frames:
        if pose['t_s'] in timing:
            pose['channels'] = timing[pose['t_s']]
    by_time = {f["t_s"]: f for f in frames}
    for issue in issues:
        f = by_time.get(max(0., issue["time_s"])) or min(frames, key=lambda pose: abs(pose['t_s']-issue['time_s']))
        owner = target_part(parts, issue["target_role"]) if issue.get("target_role") else sensor
        event(events, f, issue["kind"], owner["part_id"], issue["kind"].replace("_", " ").title(),
              f"Byte {issue['offset_bytes']}: {issue['detail']}",
              "Inspect this record and its neighbors in the original capture.", issue["severity"])
        if points and issue["channel"] in (None, report["position_source"]) and f["signal_state"] == "ok":
            f["signal_state"] = "degraded"
    for issue in systems + pathologies:
        f = by_time.get(max(0., issue["time_s"])) or min(frames, key=lambda pose: abs(pose['t_s']-issue['time_s']))
        owner = target_part(parts, issue["target_role"])
        event(events, f, issue["kind"], owner["part_id"], issue["title"], issue["detail"], issue["fix_hint"], issue["severity"])
    if points:
        by_id = {p["part_id"]: p for p in parts}
        for item in events:
            owner = by_id.get(item["part_id"])
            if owner:
                f = by_time[item["t_s"]]
                if f["part_statuses"].get(item["part_id"]) not in ("error", "silent"):
                    f["part_statuses"][item["part_id"]] = item["severity"]
                if owner["status"] != "error":
                    owner.update(status=item["severity"], issue_title=item["title"], issue_detail=item["detail"])
    run = make_run(report["filename"], rig, frames, events, source="log_drop", headline=headline,
                   asset_catalog=definitions, comparison=measurement, verdict=None if points else "ADAPTER_NEEDED")
    if bound and len(frames) >= 3:
        twin = shadow_twin(run, rig, definitions, physics_spec=spec)
        by_tick = {item['t_s']: item for item in twin.pop('residuals')}
        for index, pose in enumerate(frames):
            if pose['t_s'] in by_tick:
                pose['shadow'] = by_tick[pose['t_s']]
                if not attitude and not all(item['t_s'] in measured for item in frames[index-2:index+1]):
                    pose['shadow'].update(rpy_deg=None, inferred_cog_shift_xyz_m=None, shifted_cog_m=None)
        run['shadow_twin'] = twin
        attach_stopping_cones(frames, rig, spec)
    if reconstruction and bound:
        run["reconstruction"] = reconstruction
    summary = report["summary"]
    run["field_diagnostics"] = dict(
        schema="musubi.bench.field-diagnostics/1", placed_in_3d=bool(pathologies),
        events=report.get("field_events", []), notes=diagnostics,
        nonfinite_values_dropped=summary.get("nonfinite_values_dropped", 0),
        clock_resets=summary.get("clock_resets", 0), field_events_omitted=summary.get("field_events_omitted", 0),
        vehicle_systems=summary.get("vehicle_systems"), primary_system_id=summary.get("primary_system_id"))
    return run
