"""Compare immutable rig snapshots and the outcomes of two saved replays."""


def rig_changes(before, after):
    changes = []
    for key in ("chassis", "chassis_span_m", "safety_cage"):
        if before[key] != after[key]:
            changes.append(f"{key} changed from {before[key]} to {after[key]}")
    old = {p["part_id"]: p for p in before["parts"]}
    new = {p["part_id"]: p for p in after["parts"]}
    for pid in sorted(old.keys() | new.keys()):
        if pid not in old:
            changes.append(f"{pid} added ({new[pid]['kind']})")
            continue
        if pid not in new:
            changes.append(f"{pid} removed ({old[pid]['kind']})")
            continue
        for key in ("kind", "mount_xyz_m", "connected_to", "binding", "mass_g", "power_w", "capacity_wh",
                    "fov_deg", "range_m"):
            a, b = old[pid].get(key), new[pid].get(key)
            if a != b:
                label = "moved" if key == "mount_xyz_m" else key
                unit = " m" if key == "mount_xyz_m" else ""
                changes.append(f"{pid} {label} {a} -> {b}{unit}")
        for axis, a, b in zip(("roll", "pitch", "yaw"), old[pid]["mount_rpy_deg"], new[pid]["mount_rpy_deg"]):
            if a != b:
                changes.append(f"{pid} rotated {axis} {a:+.1f}° -> {b:.1f}°")
    a, b = (r["budget"]["cog_offset_xy_m"] for r in (before, after))
    if a != b:
        changes.append(f"CoG offset {a:.4f} m -> {b:.4f} m")
    return changes


def iteration_diff(before, after):
    outcomes = {}
    for prefix, run in (("from", before), ("to", after)):
        outcomes[prefix + "_verdict"] = run["verdict"]
        outcomes[prefix + "_max_divergence_m"] = run["summary"]["max_divergence_m"]
        outcomes[prefix + "_safety_blocks"] = run["summary"]["safety_blocks_count"]
    return dict(from_run_id=before["run_id"], to_run_id=after["run_id"],
                from_revision=before["rig"]["revision_num"], to_revision=after["rig"]["revision_num"],
                rig_changes=rig_changes(before["rig"], after["rig"]), outcome_changes=outcomes)
