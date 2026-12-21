"""Studio coordinates, rig validation and offline run diagnostics."""

from copy import deepcopy
import math
import re
import time
import uuid

from .catalog_loader import catalog, cage_settings
from .physics_budget import PORT_ISSUE, budget_findings, compute_budget
from .pre_arm import pre_arm
from .provenance import observation_comparison, recording_comparison
from .rotor_clearance import interferes

STATUSES = ("ok", "warn", "error", "silent")
ROTOR_ISSUE = "Rotor keep-out interference"
MOUNT_ISSUE = "Check part mount or wiring"
METRICS = dict(rate_hz=None, latency_ms=None, clock_skew_ms=None, drop_pct=None)


def now_ms():
    return time.time_ns() // 1_000_000


def new_id(prefix):
    return f"{prefix}-{uuid.uuid4().hex}"


def ident(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", value):
        raise ValueError("expected a simple identifier")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 2048:
        raise ValueError("expected nonempty text up to 2048 characters")
    return value


def number(value, low=-1e15, high=1e15):
    if type(value) not in (float, int) or not low <= value <= high:
        raise ValueError("expected a finite number in range")
    return value


def vector(values, size=3):
    if not isinstance(values, (tuple, list)) or len(values) != size:
        raise ValueError(f"expected {size} coordinates")
    return [number(v) for v in values]


def member(value, choices):
    if value not in choices:
        raise ValueError(f"expected one of {', '.join(choices)}")
    return value


def fields(obj, allowed):
    if not isinstance(obj, dict) or obj.keys() - set(allowed):
        raise ValueError("expected an object with supported fields")
    return obj


def forward_vec(rpy_deg):
    _, pitch, yaw = map(math.radians, rpy_deg)
    return [math.cos(yaw) * math.cos(pitch), math.sin(yaw) * math.cos(pitch), math.sin(pitch)]


def part(part_id, kind, xyz, rpy=(0, 0, 0), **overrides):
    row = dict(part_id=part_id, kind=kind, label=part_id, mount_xyz_m=list(xyz), mount_rpy_deg=list(rpy),
               connected_to=None, binding=None, fov_deg=None, range_m=None, status="ok",
               issue_title=None, issue_detail=None, metrics=METRICS.copy())
    return row | overrides


RIG_OPTIONAL = (
    "buoyancy_center_xyz_m", "net_buoyancy_n", "displaced_volume_l", "target_depth_m", "can_terminated",
    "failsafe_mode", "gnss_denied", "orbit_altitude_km", "orbital_altitude_km", "eclipse_fraction",
    "initial_soc_pct", "solar_power_w", "telemetry_kbps", "pass_duration_min", "internal_resistance_mohm",
    "radiator_area_m2", "launch_grms_env", "sun_vector_body_xyz", "control_gains",
)
PART_OPTIONAL = (
    "max_depth_m", "enclosure", "supply_voltage_v", "nominal_voltage_v", "bec_limit_a",
    "voltage_range_v", "can_terminated", "solar_power_w", "max_momentum_nms", "max_torque_nm",
    "downlink_kbps", "sun_exclusion_deg", "launch_grms_rating", "internal_resistance_mohm",
    "thrust_n", "thrust_axis_xyz", "axes", "half_extents_m", "enabled",
)


def orbit_altitude_km(obj, default=None):
    """Resolve both spellings before either evaluator applies its defaults."""
    values = [number(obj[k], 1e-3, 1e9) for k in ("orbit_altitude_km", "orbital_altitude_km")
              if obj.get(k) is not None]
    if len(values) == 2 and values[0] != values[1]:
        raise ValueError("orbit_altitude_km and orbital_altitude_km disagree")
    return float(values[0]) if values else default


def normalize_rig(obj, studio_dir=None, *, asset_catalog=None):
    fields(obj, ("rig_id", "name", "chassis", "chassis_span_m", "updated_at_ms",
                 "authored_by", "safety_cage", "parts", "revision_num", "parent_rig_id", "budget", *RIG_OPTIONAL))
    definitions = catalog(studio_dir) if asset_catalog is None else asset_catalog
    chassis = member(obj.get("chassis"), definitions["chassis"])
    chassis_def = definitions["chassis_defs"][chassis]
    defaults = chassis_def["default_safety_cage"]
    cage = deepcopy(defaults | fields(obj.get("safety_cage", {}), defaults))
    cage_settings(cage)
    raw = obj.get("parts")
    if not isinstance(raw, list) or not 1 <= len(raw) <= 128:
        raise ValueError("expected 1 to 128 mounted parts")
    mounted = []
    ids = set()
    for p in raw:
        row = part("", "", (0, 0, 0))
        overrides = ("mass_g", "power_w", "capacity_wh")
        row.update(fields(p, (*row, *overrides, *PART_OPTIONAL)))
        for key in overrides:
            if key in p:
                number(p[key], 0)
        for key in ("max_depth_m", "supply_voltage_v", "nominal_voltage_v", "solar_power_w",
                    "max_momentum_nms", "max_torque_nm", "downlink_kbps",
                    "internal_resistance_mohm", "thrust_n"):
            if key in p and p[key] is not None:
                row[key] = number(p[key], 0)
        if "thrust_axis_xyz" in p and p["thrust_axis_xyz"] is not None:
            row["thrust_axis_xyz"] = vector(p["thrust_axis_xyz"], 3)
        if "half_extents_m" in p and p["half_extents_m"] is not None:
            row["half_extents_m"] = [number(v, 0) for v in vector(p["half_extents_m"], 3)]
        if "enabled" in p and p["enabled"] is not None:
            if type(p["enabled"]) is not bool:
                raise ValueError("enabled must be a boolean")
            row["enabled"] = p["enabled"]
        if "sun_exclusion_deg" in p and p["sun_exclusion_deg"] is not None:
            row["sun_exclusion_deg"] = number(p["sun_exclusion_deg"], 0, 180)
        if "launch_grms_rating" in p and p["launch_grms_rating"] is not None:
            row["launch_grms_rating"] = number(p["launch_grms_rating"], 0, 1000)
        if "bec_limit_a" in p and p["bec_limit_a"] is not None:
            row["bec_limit_a"] = number(p["bec_limit_a"], 1e-6)
        if "enclosure" in p and p["enclosure"] is not None:
            row["enclosure"] = label(p["enclosure"])
        if "voltage_range_v" in p and p["voltage_range_v"] is not None:
            low, high = vector(p["voltage_range_v"], 2)
            if low < 0 or low > high:
                raise ValueError("invalid voltage_range_v bounds")
            row["voltage_range_v"] = [low, high]
        if "can_terminated" in p and p["can_terminated"] is not None:
            if type(p["can_terminated"]) is not bool:
                raise ValueError("can_terminated must be a boolean")
        pid = ident(row["part_id"])
        if pid in ids:
            raise ValueError(f"duplicate part_id {pid}")
        ids.add(pid)
        row["label"] = label(p.get("label", pid))
        member(row["kind"], definitions["parts"])
        member(row["status"], STATUSES)
        row["mount_xyz_m"] = vector(p.get("mount_xyz_m"))
        row["mount_rpy_deg"] = vector(row["mount_rpy_deg"])
        for key in ("binding", "issue_title", "issue_detail"):
            if row[key] is not None:
                label(row[key])
        if row["connected_to"] is not None:
            ident(row["connected_to"])
        for key, upper in (("fov_deg", 360), ("range_m", 1e15)):
            if row[key] is not None:
                number(row[key], 0, upper)
        metrics = METRICS | fields(row["metrics"], METRICS)
        for v in metrics.values():
            if v is not None:
                number(v)
        row["metrics"] = metrics
        mounted.append(row)
    for p in mounted:
        if p["connected_to"] is not None and p["connected_to"] not in ids - {p["part_id"]}:
            raise ValueError(f"invalid wiring for {p['part_id']}")
    revision = obj.get("revision_num", 1)
    if type(revision) is not int or revision < 1:
        raise ValueError("invalid rig revision")
    parent = obj.get("parent_rig_id")
    rig = dict(revision_num=revision, parent_rig_id=None if parent is None else ident(parent),
                rig_id=ident(obj.get("rig_id", new_id("rig"))), name=label(obj.get("name")),
                chassis=chassis, chassis_span_m=number(obj.get("chassis_span_m", chassis_def["default_span_m"]), .001),
                authored_by=label(obj.get("authored_by", "mcp")), updated_at_ms=number(obj.get("updated_at_ms", now_ms()), 0),
                safety_cage=cage, parts=mounted)
    if "buoyancy_center_xyz_m" in obj and obj["buoyancy_center_xyz_m"] is not None:
        rig["buoyancy_center_xyz_m"] = vector(obj["buoyancy_center_xyz_m"])
    if "net_buoyancy_n" in obj and obj["net_buoyancy_n"] is not None:
        rig["net_buoyancy_n"] = number(obj["net_buoyancy_n"])
    for key in ("displaced_volume_l", "target_depth_m"):
        if key in obj and obj[key] is not None:
            rig[key] = number(obj[key], 0)
    if "can_terminated" in obj and obj["can_terminated"] is not None:
        if type(obj["can_terminated"]) is not bool:
            raise ValueError("can_terminated must be a boolean")
        rig["can_terminated"] = obj["can_terminated"]
    if "failsafe_mode" in obj and obj["failsafe_mode"] is not None:
        rig["failsafe_mode"] = ident(obj["failsafe_mode"])
    if "gnss_denied" in obj and obj["gnss_denied"] is not None:
        if type(obj["gnss_denied"]) is not bool:
            raise ValueError("gnss_denied must be a boolean")
        rig["gnss_denied"] = obj["gnss_denied"]
    altitude = orbit_altitude_km(obj)
    if altitude is not None:
        rig["orbit_altitude_km"] = altitude
    if "eclipse_fraction" in obj and obj["eclipse_fraction"] is not None:
        rig["eclipse_fraction"] = number(obj["eclipse_fraction"], 0, 1)
    if "initial_soc_pct" in obj and obj["initial_soc_pct"] is not None:
        rig["initial_soc_pct"] = number(obj["initial_soc_pct"], 0, 100)
    for key in ("telemetry_kbps", "pass_duration_min", "internal_resistance_mohm", "solar_power_w"):
        if key in obj and obj[key] is not None:
            rig[key] = number(obj[key], 0, 1e9)
    if "radiator_area_m2" in obj and obj["radiator_area_m2"] is not None:
        rig["radiator_area_m2"] = number(obj["radiator_area_m2"], 1e-6, 1e6)
    if "launch_grms_env" in obj and obj["launch_grms_env"] is not None:
        rig["launch_grms_env"] = number(obj["launch_grms_env"], 0, 1000)
    if "sun_vector_body_xyz" in obj and obj["sun_vector_body_xyz"] is not None:
        sv = vector(obj["sun_vector_body_xyz"])
        if math.hypot(*sv) <= 1e-9:
            raise ValueError("sun_vector_body_xyz must be non-zero")
        rig["sun_vector_body_xyz"] = sv
    if "control_gains" in obj and obj["control_gains"] is not None:
        gains = obj["control_gains"]
        if not isinstance(gains, dict) or not all(
            isinstance(k, str) and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", k) for k in gains
        ):
            raise ValueError("control_gains must map gain identifiers to finite numbers")
        rig["control_gains"] = {k: number(v, 0, 1e9) for k, v in gains.items()}
    rig["budget"] = compute_budget(rig, definitions)
    return rig


def frame(t, real, ghost=None, **overrides):
    return dict(t_s=t, real_xyz_m=list(real), ghost_xyz_m=list(real if ghost is None else ghost),
                real_rpy_deg=[0., 0., 0.], ghost_rpy_deg=[0., 0., 0.], uncertainty_m=0.,
                signal_state="ok", guard_blocked=False, part_statuses={}) | overrides


def event(events, f, kind, pid, title, detail, hint, severity="warn", xyz=None):
    events.append(dict(event_id=f"ev-{len(events) + 1}", t_s=f["t_s"], severity=severity,
                       kind=kind, part_id=pid, xyz_m=list(f["real_xyz_m"] if xyz is None else xyz),
                       title=title, detail=detail, fix_hint=hint))


def make_run(title, rig, frames, events, *, source="agent_sim", headline, baseline=None,
             run_id=None, created=None, verdict=None, comparison=None, asset_catalog=None, audit=None):
    if comparison is None:
        comparison = (observation_comparison(source) if source in ("rig_inspection", "node", "log_drop")
                      else recording_comparison())
    gaps = [math.dist(f["real_xyz_m"], f["ghost_xyz_m"]) for f in frames if f.get("comparison_valid", True)] if comparison["has_secondary"] else [0.]
    starts = sum(f["signal_state"] == "silent" and (not i or frames[i-1]["signal_state"] != "silent")
                 for i, f in enumerate(frames))
    statuses = {p["part_id"]: p["status"] for p in rig["parts"]}
    affected = {pid for pid, status in statuses.items() if status != "ok"}
    errors = "error" in statuses.values()
    for f in frames:
        affected.update(k for k, v in f["part_statuses"].items() if v != "ok")
        errors |= "error" in f["part_statuses"].values()
    blocks = sum(e["kind"] == "SAFETY_CAGE_BLOCK" for e in events)
    if verdict is None:
        if blocks or errors or any(e["severity"] == "error" for e in events):
            verdict = "ISSUES_FOUND"
        elif events or affected or any(f["signal_state"] != "ok" for f in frames):
            verdict = "WARN"
        else:
            verdict = "NOMINAL"
    duration = frames[-1]["t_s"]
    summary = dict(headline=headline, max_divergence_m=round(max(gaps), 4),
                   mean_divergence_m=round(sum(gaps) / len(gaps), 4), safety_blocks_count=blocks,
                   part_issues_count=len(affected), silence_windows_count=starts)
    static = events
    if source != "rig_inspection":
        definitions = asset_catalog if asset_catalog is not None else catalog()
        _, static = inspect_mounts(deepcopy(rig), definitions)
    gate = pre_arm(source, static, events, frames, audit)
    return dict(pre_arm=gate, field_notes=[], run_id=run_id or new_id("run"), title=label(title),
                subtitle=f"{rig['chassis']} · {duration:.1f} s · {len(affected)} part issues · {blocks} guard blocks",
                source=source, mode_badge="GUARDED LIVE" if source == "node" else "SIM / REPLAY",
                verdict=verdict, created_at_ms=now_ms() if created is None else created,
                comparison=comparison, duration_s=duration, baseline_run_id=baseline, rig=rig,
                summary=summary, frames=frames, events=events)


def inspect_mounts(rig, definitions):
    rig["budget"] = compute_budget(rig, definitions)
    chassis = definitions["chassis_defs"][rig["chassis"]]
    scale = rig["chassis_span_m"] / chassis["default_span_m"]
    events = []
    pose = frame(0., [0., 0., .5])
    occupied = {}
    for p in rig["parts"]:
        # A saved inspection rig may be presented again after a mount was moved.
        if (p["status"], p["issue_title"]) in (("error", ROTOR_ISSUE), ("error", PORT_ISSUE), ("warn", MOUNT_ISSUE)):
            p.update(status="ok", issue_title=None, issue_detail=None)
        notes = []
        xyz = tuple(p["mount_xyz_m"])
        if xyz in occupied:
            notes.append(f"Mount overlaps {occupied[xyz]}.")
        occupied[xyz] = p["part_id"]
        definition = definitions["part_defs"][p["kind"]]
        if definition["requires_wiring"] and not p["connected_to"]:
            notes.append("Sensor has no wiring destination.")
        if p["kind"] == "imu" and abs(math.sin(math.radians(p["mount_rpy_deg"][2]))) > .9:
            notes.append("IMU forward axis points sideways.")
        if notes:
            p.update(status="warn" if p["status"] == "ok" else p["status"],
                     issue_title=MOUNT_ISSUE, issue_detail=" ".join(notes))
            event(events, pose, "MOUNT_WARNING", p["part_id"], p["issue_title"], p["issue_detail"],
                  "Check the mount against the body axes and confirm its wiring.", xyz=xyz)
        if interferes(xyz, definition["half_extents_m"], chassis, scale):
            p.update(status="error", issue_title=ROTOR_ISSUE,
                     issue_detail="Part or mounting mast intersects a spinning rotor disc.")
            event(events, pose, "ROTOR_INTERFERENCE", p["part_id"], p["issue_title"], p["issue_detail"],
                  "Move the mount and its support post clear of the rotor.", "error", xyz)
        pose["part_statuses"][p["part_id"]] = p["status"]
    by_id = {p["part_id"]: p for p in rig["parts"]}
    for kind, pid, title, detail, hint, severity in budget_findings(rig, chassis):
        mounted = by_id.get(pid)
        xyz = mounted["mount_xyz_m"] if mounted else rig["budget"]["cog_xyz_m"]
        event(events, pose, kind, pid, title, detail, hint, severity, xyz)
        if mounted:
            if mounted["status"] != "error":
                mounted.update(status=severity, issue_title=title, issue_detail=detail)
            pose["part_statuses"][pid] = mounted["status"]
    return pose, events


def inspection(rig, studio_dir=None, *, asset_catalog=None, audit=None):
    definitions = catalog(studio_dir) if asset_catalog is None else asset_catalog
    pose, events = inspect_mounts(rig, definitions)
    if audit:
        for item in audit["findings"]:
            pid = item["part_id"]
            mounted = next((p for p in rig["parts"] if p["part_id"] == pid), None)
            event(events, pose, item["kind"], pid, item["title"], item["detail"], item["fix_hint"],
                  item["severity"], mounted["mount_xyz_m"] if mounted else None)
            if mounted:
                mounted.update(status="error", issue_title=item["title"], issue_detail=item["detail"])
                pose["part_statuses"][pid] = "error"
    return make_run(rig["name"], rig, [pose], events, source="rig_inspection", audit=audit,
                    headline=" ".join(e["detail"] for e in events) or "Rig assembled for inspection.")


def cage_reasons(f, prev, cage, *, observed=False):
    ghost = f["ghost_xyz_m"]
    contact = list(ghost)
    reasons = []
    if cage["enabled"]:
        for i, axis in enumerate("xyz"):
            lo, hi = cage["bounds_m"][axis]
            contact[i] = min(hi, max(lo, ghost[i]))
            actual = f["real_xyz_m"][i]
            if contact[i] == ghost[i] and not lo <= actual <= hi:
                contact[i] = min(hi, max(lo, actual))
            if contact[i] != ghost[i] or not lo <= actual <= hi:
                reasons.append(f"{axis} bounds")
        if math.dist(f["real_xyz_m"], ghost) > cage["max_divergence_m"]:
            reasons.append("divergence limit")
        if max(map(abs, f["ghost_rpy_deg"][:2])) > cage["max_tilt_deg"]:
            reasons.append("tilt limit")
        if prev:
            span = 0.
            if observed:
                dims = 3 if prev.get("vertical_source") == f.get("vertical_source") else 2
                span = math.dist(prev["real_xyz_m"][:dims], f["real_xyz_m"][:dims])
            if not observed or (prev.get("comparison_valid", False) and f.get("comparison_valid", False)):
                span = max(span, math.dist(prev["ghost_xyz_m"], ghost))
            if span > cage["max_speed_mps"] * (f["t_s"] - prev["t_s"]):
                reasons.append("speed limit")
    return reasons, contact


def recorded(title, rig, raw_frames, baseline=None, *, comparison_mode="command_vs_estimate",
             reference_label=None, secondary_label=None, basis_note=None, asset_catalog=None):
    comparison = recording_comparison(comparison_mode, reference_label, secondary_label, basis_note)
    if not isinstance(raw_frames, list) or not 1 <= len(raw_frames) <= 20000:
        raise ValueError("expected 1 to 20000 frames")
    ids = {p["part_id"] for p in rig["parts"]}
    frames, events = [], []
    for raw in raw_frames:
        f = frame(0, [0, 0, 0])
        f.update(fields(raw, f))
        t = number(raw.get("t_s"), 0)
        prev = frames[-1] if frames else None
        if prev and t <= prev["t_s"]:
            raise ValueError("frame times must increase")
        f["real_xyz_m"] = vector(raw.get("real_xyz_m"))
        f["real_rpy_deg"] = vector(f["real_rpy_deg"])
        if comparison["has_secondary"]:
            f["ghost_xyz_m"] = vector(raw.get("ghost_xyz_m"))
            f["ghost_rpy_deg"] = vector(f["ghost_rpy_deg"])
        else:
            # The duplicate fields keep older replay readers wire-compatible.
            for secondary, primary in (("ghost_xyz_m", "real_xyz_m"), ("ghost_rpy_deg", "real_rpy_deg")):
                if secondary in raw and vector(raw[secondary]) != f[primary]:
                    raise ValueError("a single observation cannot contain a distinct secondary pose")
                f[secondary] = f[primary].copy()
        number(f["uncertainty_m"], 0)
        member(f["signal_state"], ("ok", "degraded", "silent"))
        for status in fields(f["part_statuses"], ids).values():
            member(status, STATUSES)
        if type(f["guard_blocked"]) is not bool:
            raise ValueError("expected boolean guard_blocked")
        if prev and t - prev["t_s"] > 2 and prev["signal_state"] != "silent":
            missing = deepcopy(prev)
            missing.update(t_s=prev["t_s"] + .2, signal_state="silent", guard_blocked=False)
            frames.append(missing)
            event(events, missing, "SILENCE_WINDOW", None, "Gap between recorded poses",
                  f"No frames for {t - prev['t_s']:.3f} s.", "Inspect the source timestamps.")
        if f["signal_state"] == "silent" and (not frames or frames[-1]["signal_state"] != "silent"):
            event(events, f, "SILENCE_WINDOW", None, "Sensor signal silent",
                  "Frame reports a silent signal.", "Check receipt timestamps and the sensor link.")
        reasons, contact = cage_reasons(f, prev, rig["safety_cage"])
        f["guard_blocked"] |= bool(reasons)
        if f["guard_blocked"] and (not prev or not prev["guard_blocked"]):
            event(events, f, "SAFETY_CAGE_BLOCK", None, "Safety cage block",
                  ", ".join(reasons) or "Block reported in input.", "Check the bound and reported pose at this time.",
                  "error", contact)
        frames.append(f)
    return make_run(title, rig, frames, events, baseline=baseline, comparison=comparison, asset_catalog=asset_catalog,
                    headline=events[0]["title"] if events else "Evaluated the supplied poses and part states.")


def assets(studio_dir=None):
    definitions = catalog(studio_dir)
    coordinates = dict(world=["east", "north", "up"], body=["forward", "left", "up"], units="meters",
                       angles="roll, pitch, yaw in degrees",
                       forward_vec="[cos(yaw)*cos(pitch), sin(yaw)*cos(pitch), sin(pitch)]")
    return dict(**definitions, contribution_guide="docs/build-a-uxv-asset.md", coordinates=coordinates,
                categories=sorted({p["category"] for p in definitions["part_defs"].values()}),
                mount_examples=[dict(mount_rpy_deg=rpy, forward_vec=forward_vec(rpy))
                                for rpy in ([0, 0, 0], [0, -30, 0], [0, 0, 90])])
