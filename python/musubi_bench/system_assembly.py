"""Offline, immutable-by-operation assembly snapshots and synthetic reference trees."""

import json
import math
from copy import deepcopy
from hashlib import sha256
from itertools import product

from .mechanism_graph import Z, _body, _eye, _hinge, _joint, _system, _tree


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _id(value):
    if not isinstance(value, str) or not value.strip() or "::" in value:
        raise ValueError("invalid local identifier")
    return value


def _digest(a):
    data = {k: v for k, v in a.items() if k != "assembly_digest"}
    return sha256(_canonical(data).encode()).hexdigest()


def _component(a, start):
    reached = {start}
    while True:
        before = len(reached)
        for edge in a["attachments"]:
            ends = {edge["parent_member"], edge["child_member"]}
            if reached & ends:
                reached.update(ends)
        if len(reached) == before:
            return sorted(reached)


def _validate(a):
    try:
        members = a["members"]
        gen = a["assembly_generation"]
        if (
            a["schema"] != "musubi.assembly/1"
            or not isinstance(members, dict)
            or a["root_member"] not in members
            or type(gen) is not int
            or gen < 1
            or not isinstance(a["attachments"], list)
        ):
            raise ValueError("invalid assembly header")
        if (
            a["revoked_generations"] != ([] if gen == 1 else [gen - 1])
            or not isinstance(a["invalidated_calibrations"], list)
            or set(a["configuration_order"]) != set(members)
        ):
            raise ValueError("invalid generation receipt or pose order")
        trees = {}
        for key, s in members.items():
            trees[_id(key)] = _tree(s)
            links = trees[key][1]
            for group, field in (
                ("links", "link_id"),
                ("links", "instance_id"),
                ("joints", "joint_id"),
                ("sensors", "sensor_id"),
                ("harness_routes", "route_id"),
            ):
                rows = s.get(group, [])
                if len({_id(row[field]) for row in rows}) != len(rows):
                    raise ValueError("duplicate local identity")
            if any(r["link_id"] not in links for r in s.get("sensors", [])) or any(
                link not in links
                for r in s["harness_routes"]
                for link, _ in r["waypoints"]
            ):
                raise ValueError("unknown sensor or harness link")
            keys = {j["joint_id"] for j in s["joints"] if j["type"] != "fixed"}
            order = a["configuration_order"][key]
            if (
                not isinstance(order, list)
                or len(order) != len(s["configurations"])
                or set(order) != set(s["configurations"])
                or not all(isinstance(name, str) and name for name in order)
            ):
                raise ValueError("invalid pose order")
            if (
                not s["configurations"]
                or s.get("internal_dof", len(keys)) != len(keys)
                or s.get("braking_velocities", {}).keys() - keys
                or any(
                    set(q) != keys
                    or any(type(v) not in (int, float) for v in q.values())
                    for q in s["configurations"].values()
                )
            ):
                raise ValueError("invalid member states")
        parents = {}
        ids = set()
        for edge in a["attachments"]:
            p, c = edge["parent_member"], edge["child_member"]
            name = _id(edge["attachment_id"])
            if (
                name in ids
                or c in parents
                or edge["parent_link"] not in trees[p][1]
                or edge["child_link"] != trees[c][0]
                or edge["latch_mode"]
                not in ("rigid_dock", "tool_coupler", "capture_grapple")
            ):
                raise ValueError("invalid attachment or duplicate parent")
            for field in ("origin_xyz_m", "origin_rpy_deg"):
                v = edge[field]
                if (
                    not isinstance(v, (tuple, list))
                    or len(v) != 3
                    or any(
                        type(x) not in (int, float) or not math.isfinite(x) for x in v
                    )
                ):
                    raise ValueError("invalid attachment transform")
            ids.add(name)
            parents[c] = p
            while p in parents:
                if p == c:
                    raise ValueError("attachment cycle")
                p = parents[p]
        if a["assembly_digest"] != _digest(a):
            raise ValueError("stale assembly digest")
    except (KeyError, TypeError, AttributeError, IndexError, OverflowError) as exc:
        raise ValueError("invalid assembly document") from exc


def create_assembly(members, attachments=(), *, root_member=None):
    """Keep detached members available. The anchor selects the component to analyse."""
    if not isinstance(members, dict) or not members:
        raise ValueError("members required")
    if any(
        not isinstance(s, dict) or not isinstance(s.get("configurations"), dict)
        for s in members.values()
    ):
        raise ValueError("member system with configurations required")
    a = {
        "configuration_order": {
            k: list(s["configurations"]) for k, s in members.items()
        },
        "schema": "musubi.assembly/1",
        "members": deepcopy(members),
        "root_member": next(iter(members)) if root_member is None else root_member,
        "attachments": deepcopy(list(attachments)),
        "assembly_generation": 1,
        "revoked_generations": [],
        "invalidated_calibrations": [],
    }
    return _seal(a)


def _seal(a):
    try:
        a["attachments"].sort(key=lambda e: e["attachment_id"])
        a["assembly_digest"] = _digest(a)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("invalid assembly data") from exc
    _validate(a)
    return a


def _advance(a, affected):
    a["revoked_generations"] = [a["assembly_generation"]]
    a["assembly_generation"] += 1
    a["invalidated_calibrations"] = sorted(
        key + "::" + _id(sensor.get("calibration_id", sensor["sensor_id"]))
        for key in affected
        for sensor in a["members"][key].get("sensors", [])
    )
    return _seal(a)


def dock_members(
    assembly,
    attachment_id,
    parent_member,
    parent_link,
    child_member,
    child_link,
    origin_xyz_m=Z,
    origin_rpy_deg=Z,
    latch_mode="rigid_dock",
):
    _validate(assembly)
    a = deepcopy(assembly)
    if _id(parent_member) not in a["members"] or _id(child_member) not in a["members"]:
        raise ValueError("unknown member")
    a["attachments"].append(
        {
            "attachment_id": attachment_id,
            "parent_member": parent_member,
            "parent_link": parent_link,
            "child_member": child_member,
            "child_link": child_link,
            "latch_mode": latch_mode,
            "origin_xyz_m": deepcopy(origin_xyz_m),
            "origin_rpy_deg": deepcopy(origin_rpy_deg),
        }
    )
    return _advance(a, _component(a, parent_member))


def separate_members(assembly, attachment_id):
    _validate(assembly)
    a = deepcopy(assembly)
    for edge in a["attachments"]:
        if edge["attachment_id"] == attachment_id:
            affected = _component(a, edge["parent_member"])
            a["attachments"].remove(edge)
            return _advance(a, affected)
    raise ValueError("unknown attachment")


def compile_assembly_to_system(assembly):
    """Compile only the anchor component. Preserve original metadata for audit."""
    _validate(assembly)
    active = _component(assembly, assembly["root_member"])
    sources = {k: deepcopy(assembly["members"][k]) for k in active}
    out = _system([], [], {})
    out.update(
        member_systems=sources,
        assembly_digest=assembly["assembly_digest"],
        assembly_generation=assembly["assembly_generation"],
        braking_velocities={},
        detached_members=sorted(assembly["members"].keys() - sources.keys()),
        model_assumptions=[
            "Rigid latches, shared world fields, Cartesian pose sampling"
        ],
    )
    poses = []
    for key, s in sources.items():
        prefix = key + "::"
        for group, fields in (
            ("links", ("link_id", "instance_id")),
            ("joints", ("joint_id", "parent", "child")),
            ("transducers", ("link_id", "joint_id", "transducer_id")),
            ("sensors", ("sensor_id", "link_id", "calibration_id")),
            ("harness_routes", ("route_id",)),
        ):
            for item in deepcopy(s.get(group, [])):
                for field in fields:
                    if field in item:
                        item[field] = prefix + item[field]
                if group == "harness_routes":
                    item["waypoints"] = [
                        (prefix + link, pos) for link, pos in item["waypoints"]
                    ]
                out[group].append(item)
        out["braking_velocities"].update(
            {prefix + k: v for k, v in s.get("braking_velocities", {}).items()}
        )
        out["model_assumptions"].extend(s.get("model_assumptions", []))
        out["model_assumptions"].extend(s.get("import_report", {}).get("losses", []))
        for field in ("dc_bus", "environment_fields"):
            value = s.get(field)
            if value:
                if out.get(field) and _canonical(out[field]) != _canonical(value):
                    raise ValueError("incompatible shared " + field)
                if field == "dc_bus" and out.get(field):
                    raise ValueError("independent buses require separate screening")
                out[field] = value
        if "support_margin_m" in s:
            out["support_margin_m"] = max(
                out.get("support_margin_m", 0), s["support_margin_m"]
            )
        poses.append(
            [
                (prefix + n, {prefix + j: v for j, v in q.items()})
                for n in assembly["configuration_order"][key]
                for q in (s["configurations"][n],)
            ]
        )
    for e in assembly["attachments"]:
        if e["parent_member"] in sources:
            j = _joint(
                e["attachment_id"],
                e["parent_member"] + "::" + e["parent_link"],
                e["child_member"] + "::" + e["child_link"],
                e["origin_xyz_m"],
            )
            j.update(origin_rpy_deg=e["origin_rpy_deg"], latch_mode=e["latch_mode"])
            out["joints"].append(deepcopy(j))
    out["internal_dof"] = sum(j["type"] != "fixed" for j in out["joints"])
    if math.prod(map(len, poses)) * len(out["links"]) > 50000:
        raise ValueError("assembly pose budget exceeded")
    for combo in product(*poses):
        name = _canonical([n for n, _ in combo])
        out["configurations"][name] = {k: v for _, q in combo for k, v in q.items()}
    _tree(out)
    return out


def _platform(root, mass, gravity):
    s = _system(
        [_body(root, mass, (0.5, 0.45, 0.3))], [], {"home": {}, "working": {}}, gravity
    )
    s.update(
        temporal_contract={"sample_period_s": 0.02, "max_age_s": 0.1},
        model_assumptions=[
            "Synthetic dimensions and limits, idealized box links",
            "Only gravity enters the rigid body load calculation",
        ],
    )
    return s


def _add(s, name, parent, pos, mass, size, *, axis=None, travel=0.0, center=Z):
    s["links"].append(_body(name, mass, size, center))
    if axis is None:
        joint = _joint(name, parent, name, pos)
    else:
        joint = _hinge(name, parent, pos, axis)
        joint.update(max_effort_nm=100.0, continuous_effort_nm=60.0)
        s["internal_dof"] += 1
        s["configurations"]["home"][name] = 0.0
        s["configurations"]["working"][name] = travel
        s["transducers"].append(
            {"type": "joint_effort", "link_id": name, "joint_id": name}
        )
    s["joints"].append(joint)


def _wheel(s, parent, key, pos):
    _add(s, key, parent, pos, 450, (0.15, 0.06, 0.15), axis=(0, 1, 0))
    s["transducers"].append(
        {"type": "rolling_contact", "link_id": key, "xyz_m": (0, 0, -0.075)}
    )


def _arms(s, parent):
    for side, sign in (("left", 1), ("right", -1)):
        prev = parent
        for i, (segment, axis, angle) in enumerate(
            (
                ("shoulder", (0, 1, 0), -0.25),
                ("elbow", (0, 1, 0), 0.45),
                ("wrist", (0, 0, 1), sign * 0.15),
                ("roll", (1, 0, 0), 0.25),
            )
        ):
            key = side + "_" + segment
            pos = (0.1, sign * 0.32, 0.2) if i == 0 else (0.18, 0, 0)
            _add(
                s,
                key,
                prev,
                pos,
                420,
                (0.16, 0.055, 0.055),
                axis=axis,
                travel=angle,
                center=(0.08, 0, 0),
            )
            prev = key
        tip = side + "_gripper"
        _add(s, tip, prev, (0.22, 0, 0), 250, (0.09, 0.08, 0.08))
        s["harness_routes"].append(
            {
                "route_id": side,
                "waypoints": [(parent, Z), (tip, Z)],
                "available_length_m": 1.5,
                "min_bend_radius_m": 0.02,
                "resistance_ohm_per_m": 0.02,
                "current_a": 2.0,
                "max_drop_v": 0.2,
            }
        )


def _vision(s, parent, name, stereo=False):
    _add(
        s,
        name,
        parent,
        (0, 0, 0.24),
        150,
        (0.08, 0.16, 0.07),
        axis=(0, 1, 0),
        travel=-0.15,
    )
    for i, y in enumerate((-0.05, 0.05) if stereo else (0,)):
        s["sensors"].append(
            dict(_eye(name, (1, 0, 0)), sensor_id=name + str(i), xyz_m=(0, y, 0))
        )


def _inventory(s):
    parents = {j["child"]: j["parent"] for j in s["joints"]}
    s["hbom"] = {
        "components": [
            {
                "instance_id": b["instance_id"],
                "parent_instance": parents.get(b["link_id"]),
                "mass_g": b["mass_g"],
            }
            for b in s["links"]
        ]
    }
    return s


def client_target_cubesat():
    return _inventory(
        _system([_body("cube", 4000, (0.2, 0.2, 0.3))], [], {"free": {}}, Z)
    )


def cross_morphology_archetypes():
    """Four independent examples built from the same joint, contact and field vocabulary."""
    gravity = (0, 0, -9.80665)
    cart = _platform("base", 24000, gravity)
    human = _platform("pelvis", 17000, gravity)
    rov = _platform("hull", 32000, gravity)
    sat = _platform("bus", 44000, Z)
    _add(
        human, "torso", "pelvis", (0, 0, 0.36), 5500, (0.32, 0.38, 0.36), axis=(0, 0, 1)
    )
    for s, parent in ((cart, "base"), (human, "torso"), (rov, "hull"), (sat, "bus")):
        _arms(s, parent)
    _add(
        cart,
        "pan",
        "base",
        (0, 0, 0.25),
        200,
        (0.08, 0.08, 0.16),
        axis=(0, 0, 1),
        travel=0.25,
    )
    _vision(cart, "pan", "tilt", True)
    _vision(human, "torso", "head_mount")
    _vision(rov, "hull", "hd_tilt")
    for side, sign in (("left", 1), ("right", -1)):
        hip, knee = side + "_hip", side + "_knee"
        _add(
            human,
            hip,
            "pelvis",
            (0, sign * 0.15, -0.18),
            1800,
            (0.08, 0.08, 0.26),
            axis=(0, 1, 0),
            center=(0, 0, -0.13),
            travel=0.1,
        )
        _add(
            human,
            knee,
            hip,
            (0, 0, -0.3),
            1400,
            (0.08, 0.08, 0.26),
            axis=(0, 1, 0),
            center=(0, 0, -0.13),
            travel=-0.2,
        )
        foot = side + "_ankle"
        _add(
            human,
            foot,
            knee,
            (0, 0, -0.32),
            550,
            (0.32, 0.06, 0.06),
            axis=(0, 1, 0),
            travel=0.1,
        )
        for end, x in (("front", 0.2), ("rear", -0.2)):
            wheel = side + "_" + end + "_wheel"
            _wheel(cart, "base", wheel, (x, sign * 0.29, -0.15))
            _wheel(human, foot, wheel, (x, 0, 0))
        _add(
            sat,
            side + "_wing",
            "bus",
            (-0.18, sign * 0.26, 0),
            900,
            (0.1, 0.65, 0.015),
            center=(0, sign * 0.33, 0),
            axis=(1, 0, 0),
            travel=sign * 1.3,
        )
    rov["environment_fields"].append(
        {
            "fluid_density_kg_m3": 1025,
            "displaced_volume_m3": 0.035,
            "buoyancy_center_xyz_m": (0, 0, 0.04),
        }
    )
    rov["model_assumptions"].append(
        "Buoyancy, drag and tether tension require supplied external loads"
    )
    rov["harness_routes"].append(
        {
            "route_id": "tether",
            "waypoints": [("hull", (-0.25, 0, 0)), ("hd_tilt", Z)],
            "available_length_m": 0.6,
            "min_bend_radius_m": 0.03,
            "resistance_ohm_per_m": 0.02,
            "current_a": 3.0,
            "max_drop_v": 0.2,
        }
    )
    # Reversible pairs span translation and differential roll, pitch and yaw.
    for i, axis in enumerate(((1, 0, 0), (0, 1, 0), (0, 0, 1))):
        for sign in (-1, 1):
            pos = [0.0, 0.0, 0.0]
            pos[(i + 1) % 3] = sign * 0.21
            rov["transducers"].append(
                {
                    "type": "fluid_reaction",
                    "link_id": "hull",
                    "xyz_m": pos,
                    "direction_xyz": axis,
                    "reversible": True,
                }
            )
    _add(sat, "star_tracker", "bus", (0, 0.32, 0.4), 150, (0.05, 0.05, 0.05))
    sat["sensors"].append(_eye("star_tracker", (1, 0, 0)))
    _add(sat, "hall_thruster", "bus", (-0.32, 0, 0), 600, (0.1, 0.1, 0.1))
    sat["transducers"].append(
        {
            "type": "mass_expulsion",
            "link_id": "hall_thruster",
            "xyz_m": Z,
            "direction_xyz": (1, 0, 0),
        }
    )
    return {
        "dual_arm_wheeled_manipulator": _inventory(cart),
        "legged_wheeled_humanoid": _inventory(human),
        "dual_arm_subsea_rov": _inventory(rov),
        "orbital_servicing_osam_sat": _inventory(sat),
    }


def separation_trace(assembly, attachment_id, impulse_ns):
    """One latch, at rest, impulse on child in world axes, no external forces."""
    import re
    from .catalog_loader import rotation_rows
    from .mechanism_graph import evaluate_configuration_space_drc, mv, point, sub

    if (not isinstance(impulse_ns, (tuple, list)) or len(impulse_ns) != 3
            or any(type(v) not in (int, float) or not -1e15 <= v <= 1e15 for v in impulse_ns)):
        raise ValueError("expected 3 coordinates")
    impulse = [float(v) for v in impulse_ns]
    released = separate_members(assembly, attachment_id)
    edge = next(item for item in assembly['attachments'] if item['attachment_id'] == attachment_id)
    child = edge['child_member']
    if not isinstance(child, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}", child):
        raise ValueError("expected a simple identifier")
    active = _component(released, released['root_member'])
    if child in active or edge['parent_member'] not in active:
        raise ValueError('expected release from the parent component')

    def initial(snapshot):
        system = compile_assembly_to_system(snapshot)
        return evaluate_configuration_space_drc(system, transitions=[])['samples'][0]

    before, after = initial(assembly), initial(released)
    parent_mass = after['mass_g']/1000
    child_mass = (before['mass_g']-after['mass_g'])/1000
    if min(parent_mass, child_mass) <= 0:
        raise ValueError('positive component masses required')
    start, axes = before['poses'][child+'::'+edge['child_link']]
    inverse = list(zip(*axes))
    corners = []
    for member in sorted(_component(released, child)):
        for link in assembly['members'][member]['links']:
            pose = before['poses'][member+'::'+link['link_id']]
            for box in link.get('primitives', []):
                local = box['center_xyz_m'], rotation_rows(box.get('rpy_deg', Z))
                for mask in range(8):
                    offset = [size*(.5 if mask & (1 << axis) else -.5) for axis, size in enumerate(box['size_xyz_m'])]
                    corners.extend(mv(inverse, sub(point(pose, point(local, offset)), start)))
                if len(corners) > 1024:
                    raise ValueError('detached geometry exceeds preview budget')
    angles = [math.degrees(angle) for angle in (math.atan2(axes[2][1], axes[2][2]),
              math.asin(max(-1, min(1, axes[2][0]))), math.atan2(axes[1][0], axes[0][0]))]
    frames = []
    for index in range(61):
        elapsed = max(0, (index-1)/60)
        channels = {'com_xyz_m': (after if index else before)['com_xyz_m'],
                    'child_scale': (child_mass/parent_mass)**(1/3)}
        if index == 1:
            channels['recoil_impulse_ns'] = [-value for value in impulse]
        if index:
            if corners:
                channels['child_corners_m'] = corners.copy()
            channels['cog_jump_m'] = [(old-new)*math.exp(-5*elapsed)*math.cos(24*elapsed)
                                      for old, new in zip(before['com_xyz_m'], after['com_xyz_m'])]
        frames.append(dict(t_s=index/60, real_xyz_m=[-elapsed*value/parent_mass for value in impulse],
                           real_rpy_deg=list(Z), impulse=index == 1, channels=channels,
                           detached_poses={child: dict(xyz_m=[pos+elapsed*value/child_mass for pos, value in zip(start, impulse)],
                                                      rpy_deg=angles)} if index else {}))
    return {'schema': 'musubi.sim_trace/1', 'frames': frames}


def evaluate_system_assembly(assembly, events=(), state=None, evidence=None):
    """Replay ordered events, then screen the final snapshot without granting authority."""
    from .maturity_ladder import evaluate_evidence_maturity
    from .mechanism_graph import evaluate_configuration_space_drc
    from .multibody_dynamics import compute_rnea_inverse_dynamics

    if not isinstance(events, (list, tuple)) or len(events) > 100:
        raise ValueError("expected at most 100 events")
    history, previews = [], []
    for event in events:
        if not isinstance(event, dict):
            raise TypeError("expected event object")
        args = dict(event)
        operation = args.pop("operation", None)
        if operation == "dock":
            assembly = dock_members(assembly, **args)
        elif operation == "separate":
            if 'impulse_ns' in args:
                previews.append(separation_trace(assembly, args['attachment_id'], args.pop('impulse_ns')))
            assembly = separate_members(assembly, **args)
        else:
            raise ValueError("unknown assembly operation")
        history.append(
            {
                k: assembly[k]
                for k in (
                    "assembly_generation",
                    "assembly_digest",
                    "revoked_generations",
                    "invalidated_calibrations",
                )
            }
        )
    system = compile_assembly_to_system(assembly)
    drc = evaluate_configuration_space_drc(system)
    rnea = compute_rnea_inverse_dynamics(system, **({} if state is None else state))
    if evidence is not None and not isinstance(evidence, dict):
        raise ValueError("expected evidence object")
    bundle = {} if evidence is None else dict(evidence)
    if bundle and bundle.get("assembly_digest") != assembly["assembly_digest"]:
        raise ValueError("evidence must identify the final assembly")
    bundle.update(
        schema_valid=True,
        config_space_passed=not drc["findings"],
        rnea_f2_passed=not rnea["findings"]
        and all(
            not compute_rnea_inverse_dynamics(system, q=row["q"])["findings"]
            for row in drc["samples"]
        ),
    )
    return {
        "assembly": assembly,
        "events": history,
        "separation_traces": previews,
        "system": system,
        "drc": drc,
        "rnea": rnea,
        "maturity": evaluate_evidence_maturity(bundle),
        "human_review_required": True,
    }
