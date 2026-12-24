"""Tree mechanisms in SI. Joint positions are radians or metres, RPY is in degrees."""

import json
import math as m
from copy import deepcopy
from itertools import combinations, pairwise, product
from xml.etree import ElementTree as ET

from .catalog_loader import rotation_rows
from .physics_budget import compute_budget
from .rigid_body_6dof import compute_inertia_tensor

Z = (0.0, 0.0, 0.0)
I = rotation_rows(Z)
D = range(3)
OPERATORS = {
    "joint_effort",
    "rolling_contact",
    "intermittent_contact",
    "fluid_reaction",
    "mass_expulsion",
    "internal_momentum",
}


def add(a, b):
    return [x + y for x, y in zip(a, b, strict=True)]


def sub(a, b):
    return [x - y for x, y in zip(a, b, strict=True)]


def scale(a, k):
    return [x * k for x in a]


def dot(a, b):
    return sum(x * y for x, y in zip(a, b, strict=True))


def cross(a, b):
    return [a[i - 2] * b[i - 1] - a[i - 1] * b[i - 2] for i in D]


def unit(a):
    if len(a) != 3 or not m.hypot(*a):
        raise ValueError("invalid axis")
    return scale(a, 1 / m.hypot(*a))


def mv(r, v):
    return [dot(row, v) for row in r]


def mm(a, b):
    return [mv(list(zip(*b)), row) for row in a]


def rotate(r, t):
    return mm(mm(r, t), list(zip(*r)))


def point(pose, v):
    return add(pose[0], mv(pose[1], v))


def axis_rotation(a, q):
    c, s = m.cos(q), m.sin(q)
    return [
        [c * (i == j) + (1 - c) * a[i] * a[j] + s * cross(a, I[j])[i] for j in D]
        for i in D
    ]


def _system(links, joints, configs, gravity=None):
    return {
        "schema": "musubi.system/1",
        "links": links,
        "joints": joints,
        "internal_dof": sum(j["type"] != "fixed" for j in joints),
        "configurations": configs,
        "environment_fields": [] if gravity is None else [{"gravity_m_s2": gravity}],
        "transducers": [],
        "harness_routes": [],
        "sensors": [],
    }


def legacy_rig_to_system(rig, definitions):
    budget = compute_budget(rig, definitions)
    t = compute_inertia_tensor(rig, definitions)
    link = {
        "link_id": "body",
        "instance_id": rig["rig_id"],
        "mass_g": budget["total_mass_g"],
        "com_xyz_m": t["cog_xyz_m"],
        "inertia_kg_m2": t["inertia_kg_m2"],
        "primitives": [],
    }
    return dict(
        _system([link], [], {"home": {}}),
        legacy_rig=deepcopy(rig),
        budget=budget,
        model_assumptions=["Budget uses chassis origin. Tensor uses bounds centroid."],
    )


def _joint(name, parent, child, xyz, kind="fixed", axis=(0, 1, 0)):
    return {
        "joint_id": name,
        "parent": parent,
        "child": child,
        "type": kind,
        "origin_xyz_m": xyz,
        "origin_rpy_deg": Z,
        "axis_xyz": axis,
        "lower": None,
        "upper": None,
        "max_effort_nm": None,
        "max_velocity_rad_s": None,
        "brake_mode": "unknown",
    }


def urdf_to_system(urdf_text):
    if len(urdf_text) > 4000000 or "<!" in urdf_text.replace("<!--", ""):
        raise ValueError("unsupported XML declarations")
    root = ET.fromstring(urdf_text)
    if root.tag != "robot":
        raise ValueError("expected robot")
    links = []
    joints = []
    loss = []

    def vec(e, key, default="0 0 0"):
        v = list(
            map(float, (e.get(key, default) if e is not None else default).split())
        )
        if len(v) != 3:
            raise ValueError("expected xyz")
        return v

    def origin(e):
        o = e.find("origin")
        return vec(o, "xyz"), list(map(m.degrees, vec(o, "rpy")))

    for l in root.findall("link"):
        name = l.attrib["name"]
        a = l.find("inertial")
        boxes = []
        xyz, rpy = Z, Z
        mass = 0
        t = [list(Z) for _ in D]
        if a is not None:
            xyz, rpy = origin(a)
            mass = 1000 * float(a.find("mass").attrib["value"])
            data = a.find("inertia").attrib
            t = [
                [float(data["i" + "".join(sorted((x, y)))]) for y in "xyz"]
                for x in "xyz"
            ]
        else:
            loss.append(name + ": absent inertial treated as massless")
        for b in l.findall("collision"):
            box = b.find("geometry/box")
            if box is None:
                loss.append(name + ": unsupported collision geometry")
                continue
            pos, rot = origin(b)
            boxes.append(
                {"center_xyz_m": pos, "rpy_deg": rot, "size_xyz_m": vec(box, "size")}
            )
        links.append(
            {
                "link_id": name,
                "instance_id": name,
                "mass_g": mass,
                "com_xyz_m": xyz,
                "inertia_kg_m2": rotate(rotation_rows(rpy), t),
                "inertial_rpy_deg": rpy,
                "primitives": boxes,
            }
        )
    for e in root.findall("joint"):
        xyz, rpy = origin(e)
        j = _joint(
            e.attrib["name"],
            e.find("parent").attrib["link"],
            e.find("child").attrib["link"],
            xyz,
            e.attrib["type"],
            vec(e.find("axis"), "xyz", "1 0 0"),
        )
        j["origin_rpy_deg"] = rpy
        lim = e.find("limit")
        if lim is not None:
            for src, dst in zip(
                ("lower", "upper", "effort", "velocity"),
                ("lower", "upper", "max_effort_nm", "max_velocity_rad_s"),
            ):
                if src in lim.attrib:
                    j[dst] = float(lim.attrib[src])
        if e.find("mimic") is not None:
            raise ValueError("coupled joint unsupported")
        joints.append(j)
    for e in root.iter():
        if e.tag in {
            "visual",
            "dynamics",
            "safety_controller",
            "transmission",
            "gazebo",
            "calibration",
        }:
            loss.append(e.tag + " not evaluated")
    result = _system(
        links,
        joints,
        {"home": {j["joint_id"]: 0 for j in joints if j["type"] != "fixed"}},
    )
    result["import_report"] = {
        "schema": "ImportReport",
        "losses": loss,
        "human_review_required": True,
    }
    _tree(result)
    return result


def _tree(s):
    json.dumps(s, allow_nan=False)
    links = {l["link_id"]: l for l in s["links"]}
    joints = s["joints"]
    if (
        s["schema"] != "musubi.system/1"
        or len(links) != len(s["links"])
        or len({l["instance_id"] for l in links.values()}) != len(links)
    ):
        raise ValueError("invalid system identities")
    if any(
        t["type"] not in OPERATORS or t["link_id"] not in links
        for t in s["transducers"]
    ):
        raise ValueError("unknown transducer")
    if len({j["joint_id"] for j in joints}) != len(joints) or len(
        {j["child"] for j in joints}
    ) != len(joints):
        raise ValueError("duplicate joint or parent")
    roots = links.keys() - {j["child"] for j in joints}
    if len(roots) != 1:
        raise ValueError("expected one root")
    root = roots.pop()
    paths = {root: ()}
    ordered = []
    while len(ordered) < len(joints):
        ready = [j for j in joints if j["parent"] in paths and j["child"] not in paths]
        if not ready:
            raise ValueError("cycle or disconnected tree")
        for j in ready:
            if (
                j["type"] not in {"fixed", "revolute", "continuous", "prismatic"}
                or j["child"] not in links
            ):
                raise ValueError("unsupported joint")
            paths[j["child"]] = paths[j["parent"]] + (j["joint_id"],)
            ordered.append(j)
    for l in links.values():
        t = l["inertia_kg_m2"]
        if (
            l["mass_g"] < 0
            or len(t) != 3
            or any(len(row) != 3 for row in t)
            or any(
                t[i][i] < 0 or not m.isclose(t[i][k], t[k][i], abs_tol=1e-10)
                for i in D
                for k in D
            )
        ):
            raise ValueError("invalid mass properties")
    return root, links, ordered, paths


def _bounds(pose, box):
    center = point(pose, box["center_xyz_m"])
    r = mm(pose[1], rotation_rows(box.get("rpy_deg", Z)))
    if min(box["size_xyz_m"]) <= 0:
        raise ValueError("invalid box")
    half = scale(mv([list(map(abs, row)) for row in r], box["size_xyz_m"]), 0.5)
    return sub(center, half), add(center, half)


def _hit(p, d, box):
    lo, hi = 0.0, m.inf
    for x, v, a, b in zip(p, d, *box, strict=True):
        if abs(v) < 1e-12:
            if not a <= x <= b:
                return False
        else:
            u, w = (a - x) / v, (b - x) / v
            lo = max(lo, min(u, w))
            hi = min(hi, max(u, w))
    return hi >= lo and hi > 0


def visibility_assessment(sensor, poses, boxes):
    key = sensor["link_id"]
    pose = poses[key]
    p = point(pose, sensor.get("xyz_m", Z))
    rays = sensor["rays"] if "rays" in sensor else [sensor["direction_xyz"]]
    if not rays:
        raise ValueError("empty sightline set")
    hits = []
    for ray in rays:
        d = mv(pose[1], unit(ray))
        hits.append(
            [
                name
                for name, bs in boxes.items()
                if name != key and any(_hit(p, d, b) for b in bs)
            ]
        )
    return {
        "sensor_id": sensor["sensor_id"],
        "position_m": p,
        "occlusion_fraction": sum(map(bool, hits)) / len(hits),
        "blockers": sorted(set().union(*hits)),
    }


def _support_hull(points):
    def turn(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    def chain(seq):
        out = []
        for x in seq:
            while len(out) > 1 and turn(out[-2], out[-1], x) <= 0:
                out.pop()
            out.append(x)
        return out[:-1]

    pts = sorted({tuple(x[:2]) for x in points})
    h = chain(pts) + chain(reversed(pts))
    if len(h) < 3:
        raise ValueError("degenerate support")
    return [list(vertex) for vertex in h]


def _margin(points, p):
    h = _support_hull(points)
    inside = True
    dist = m.inf
    for a, b in pairwise(h + h[:1]):
        v = sub(b, a)
        u = sub(p[:2], a)
        inside &= v[0]*u[1] >= v[1]*u[0]
        dist = min(dist, m.dist(u, scale(v, max(0, min(1, dot(u, v) / dot(v, v))))))
    return dist if inside else -dist


def _harness(route, poses):
    points = [point(poses[k], v) for k, v in route["waypoints"]]
    lengths = [m.dist(a, b) for a, b in pairwise(points)]
    if not lengths or min(lengths) <= 0:
        raise ValueError("degenerate harness")
    # Largest tangent fillet with half of each adjacent segment available.
    radii = []
    for a, b, c in zip(points, points[1:], points[2:]):
        angle = m.acos(max(-1, min(1, dot(unit(sub(b, a)), unit(sub(c, b))))))
        if angle > 1e-10:
            radii.append(min(m.dist(a, b), m.dist(b, c)) / (2 * m.tan(angle / 2)))
    drop = (
        route["available_length_m"]
        * route["resistance_ohm_per_m"]
        * abs(route["current_a"])
    )
    return {
        "length_m": sum(lengths),
        "bend_radius_m": min(radii, default=None),
        "bend_ratio": min(radii) / route["min_bend_radius_m"] if radii and route["min_bend_radius_m"] else None,
        "points_m": points,
        "voltage_drop_v": drop,
        "violation": sum(lengths) > route["available_length_m"]
        or min(radii, default=m.inf) < route["min_bend_radius_m"]
        or drop > route.get("max_drop_v", m.inf),
    }


def _kinematics(root, links, joints, q, issue=None):
    poses = {root: (Z, I)}
    axes = {}
    for j in joints:
        parent = poses[j["parent"]]
        k = j["joint_id"]
        v = q.get(k, 0)
        p = point(parent, j["origin_xyz_m"])
        r = mm(parent[1], rotation_rows(j["origin_rpy_deg"]))
        if j["type"] != "fixed":
            a = unit(j["axis_xyz"])
            axis = mv(r, a)
            axes[k] = (p, axis)
            if issue and (
                (j["lower"] is not None and v < j["lower"])
                or (j["upper"] is not None and v > j["upper"])
            ):
                issue("JOINT_LIMIT", k)
            if j["type"] == "prismatic":
                p = add(p, scale(axis, v))
            else:
                r = mm(r, axis_rotation(a, v))
        poses[j["child"]] = (p, r)
    bodies = {
        k: (
            l["mass_g"] / 1000,
            point(poses[k], l["com_xyz_m"]),
            rotate(poses[k][1], l["inertia_kg_m2"]),
        )
        for k, l in links.items()
    }
    return poses, axes, bodies


def evaluate_configuration_space_drc(system, transition_steps=4, transitions=None):
    root, links, joints, paths = _tree(system)
    configs = system["configurations"]
    if not configs or type(transition_steps) != int or not 0 <= transition_steps <= 100:
        raise ValueError("invalid sampling")
    keys = {j["joint_id"] for j in joints if j["type"] != "fixed"}
    if (
        system.get("internal_dof", len(keys)) != len(keys)
        or system.get("braking_velocities", {}).keys() - keys
    ):
        raise ValueError("inconsistent degrees of freedom")
    if any(
        set(q) != keys or any(type(v) not in (int, float) for v in q.values())
        for q in configs.values()
    ):
        raise ValueError("incomplete joint state")
    transitions = list(pairwise(configs) if transitions is None else transitions)
    count = len(configs) + len(transitions) * transition_steps
    if (
        count * len(links) > 50000
        or count * sum(len(l["primitives"]) for l in links.values()) ** 2 > 5000000
    ):
        raise ValueError("sampling budget exceeded")
    samples = []
    findings = []
    gravity = Z
    gravity_known = any(
        "gravity_m_s2" in field for field in system["environment_fields"]
    )
    for field in system["environment_fields"]:
        gravity = add(gravity, field.get("gravity_m_s2", Z))

    def sample(name, q, moving):
        def issue(code, subject):
            findings.append(
                {"code": "DRC_" + code, "configuration": name, "subject": subject}
            )

        poses, axes, bodies = _kinematics(root, links, joints, q, issue)
        mass = sum(w for w, _, _ in bodies.values())
        if mass <= 0:
            raise ValueError("missing mass")
        com = [sum(w * p[i] for w, p, _ in bodies.values()) / mass for i in D]
        tensor = [[0.0] * 3 for _ in D]
        for w, p, t in bodies.values():
            d = sub(p, com)
            for i, k in product(D, D):
                tensor[i][k] += t[i][k] + w * ((i == k) * dot(d, d) - d[i] * d[k])
        contacts = [
            point(poses[t["link_id"]], t["xyz_m"])
            for t in system["transducers"]
            if t["type"] in {"rolling_contact", "intermittent_contact"}
            and t.get("active", True)
        ]
        margin = _margin(contacts, com) if contacts else None
        if margin is not None and margin < system.get("support_margin_m", 0):
            issue("COM_OUTSIDE_SUPPORT", root)
        effort = {}
        energy = 0.0
        for j in joints:
            k = j["joint_id"]
            if k not in axes:
                continue
            p, a = axes[k]
            tau = ieff = 0.0
            for key, (w, x, t) in bodies.items():
                if k not in paths[key]:
                    continue
                linear = j["type"] == "prismatic"
                jac = a if linear else cross(a, sub(x, p))
                tau -= w * dot(jac, gravity)
                ieff += w * dot(jac, jac) + (0 if linear else dot(a, mv(t, a)))
            effort[k] = tau if gravity_known else None
            if any(
                limit is not None and abs(tau) > limit
                for limit in (j["max_effort_nm"], j.get("continuous_effort_nm"))
            ):
                issue("JOINT_EFFORT_MARGIN", k)
            speed = system.get("braking_velocities", {}).get(k, 0)
            energy += 0.5 * ieff * speed**2
        bus = system.get("dc_bus")
        headroom = None
        if bus:
            headroom = (
                0.5 * bus["capacitance_f"] * (bus["max_v"] ** 2 - bus["nominal_v"] ** 2)
                + bus.get("brake_j", 0)
                - energy
            )
            if headroom < 0:
                issue("REGEN_OVERVOLTAGE", root)
        boxes = {
            k: [_bounds(poses[k], b) for b in l["primitives"]] for k, l in links.items()
        }
        adjacent = {frozenset((j["parent"], j["child"])) for j in joints}
        for a, b in combinations(boxes, 2):
            if frozenset((a, b)) not in adjacent and any(
                all(x[i] < v[i] and u[i] < y[i] for i in D)
                for (x, y), (u, v) in product(boxes[a], boxes[b])
            ):
                issue("SWEPT_COLLISION" if moving else "SELF_COLLISION", [a, b])
        visibility = [
            visibility_assessment(s, poses, boxes) for s in system.get("sensors", [])
        ]
        for v in visibility:
            if v["occlusion_fraction"]:
                issue("DYNAMIC_SELF_OCCLUSION", v["sensor_id"])
        harness = {r["route_id"]: _harness(r, poses) for r in system["harness_routes"]}
        for k, h in harness.items():
            if h["violation"]:
                issue("HARNESS_FLEX_VIOLATION", k)
        samples.append(
            {
                "configuration": name,
                "q": q,
                "poses": poses,
                "mass_g": mass * 1000,
                "com_xyz_m": com,
                "inertia_kg_m2": tensor,
                "support_margin_m": margin,
                "joint_effort": effort,
                "regen_j": energy,
                "regen_margin_j": headroom,
                "regen_overvolt_pct": 100 * max(0, m.sqrt(bus["nominal_v"]**2 + 2 * max(0, energy-bus.get("brake_j", 0)) / bus["capacitance_f"]) / bus["max_v"] - 1) if bus and bus["capacitance_f"] and bus["max_v"] else None,
                "harness_bend_ratio": min((route["bend_ratio"] for route in harness.values() if route["bend_ratio"] is not None), default=None),
                "visibility": visibility,
                "harness": harness,
            }
        )

    for name, q in configs.items():
        sample(name, q, False)
    for a, b in transitions:
        for i in range(1, transition_steps + 1):
            f = i / (transition_steps + 1)
            sample(
                f"{a}->{b}:{i}",
                {k: (1 - f) * v + f * configs[b][k] for k, v in configs[a].items()},
                True,
            )
    result = {
        "samples": samples,
        "findings": findings,
        "coverage_verdict": "VIOLATIONS" if findings else "SAMPLED_CLEAR",
        "human_review_required": True,
        "model_assumptions": [
            *(
                []
                if gravity_known
                else ["Gravity unspecified, holding effort withheld"]
            ),
            *system.get("import_report", {}).get("losses", []),
            "Rigid tree, quasi-static gravity, AABB and discrete sightlines",
            "Independent axis braking at declared speeds, full energy return",
            "Only declared fields and contacts, no continuous clearance proof",
            *system.get("model_assumptions", []),
        ],
    }
    json.dumps(result, allow_nan=False)
    return result


def _body(key, mass, size, center=Z):
    tensor = [
        [
            mass / 12000 * sum(size[k] ** 2 for k in D if k != i) if i == j else 0
            for j in D
        ]
        for i in D
    ]
    return {
        "link_id": key,
        "instance_id": key,
        "mass_g": mass,
        "com_xyz_m": center,
        "inertia_kg_m2": tensor,
        "primitives": [{"size_xyz_m": size, "center_xyz_m": center}],
    }


def _hinge(key, parent, xyz, axis=(0, 1, 0)):
    j = _joint(key, parent, key, xyz, "revolute", axis)
    j.update(
        lower=-m.pi,
        upper=m.pi,
        max_effort_nm=5.0,
        continuous_effort_nm=3.0,
        max_velocity_rad_s=2.0,
        brake_mode="hold",
    )
    return j


def _eye(key, d):
    return {
        "sensor_id": key,
        "link_id": key,
        "rays": [add(d, (0, y, z)) for y, z in product((-0.03, 0, 0.03), repeat=2)],
    }


def reference_systems():
    links = [
        _body("cart", 2500, (0.44, 0.34, 0.15)),
        _body("shoulder", 500, (0.36, 0.06, 0.06), (0.18, 0, 0)),
        _body("elbow", 550, (0.32, 0.06, 0.06), (0.16, 0, 0)),
        _body("wrist", 150, (0.1, 0.06, 0.06), (0.05, 0, 0)),
        _body("payload", 1800, (0.12, 0.12, 0.14)),
        _body("pan", 100, (0.04, 0.04, 0.16)),
        _body("camera", 100, (0.05, 0.05, 0.05)),
    ]
    joints = [
        _hinge("shoulder", "cart", (0.1, 0, 0.28)),
        _hinge("elbow", "shoulder", (0.36, 0, 0)),
        _hinge("wrist", "elbow", (0.32, 0, 0)),
        _joint("tool", "wrist", "payload", (0.16, 0, 0)),
        _hinge("pan", "cart", (-0.16, 0, 0.16), (0, 0, 1)),
        _hinge("camera", "pan", (0, 0, 0.12)),
    ]
    home = {"shoulder": -1.57, "elbow": -1.5, "wrist": 0, "pan": 1.0, "camera": 0}
    ground = _system(
        links,
        joints,
        {
            "home": home,
            "working": dict(home, shoulder=-0.7, elbow=1.0, pan=0.4),
            "max_reach": dict.fromkeys(home, 0),
            "recovery": home.copy(),
        },
        (0, 0, -9.80665),
    )
    ground.update(
        sensors=[
            _eye("camera", (1, 0, 0)),
            dict(_eye("wrist", (1, 0, 0)), sensor_id="tool_eye", xyz_m=(0.08, 0, 0.04)),
            {
                "sensor_id": "lidar",
                "link_id": "cart",
                "xyz_m": (0, 0, 0.15),
                "rays": [
                    (m.cos(i * m.pi / 18), m.sin(i * m.pi / 18), 0) for i in range(36)
                ],
            },
        ],
        support_margin_m=0.02,
        dc_bus={"capacitance_f": 0.002, "nominal_v": 24, "max_v": 30, "brake_j": 0.1},
        braking_velocities={"shoulder": 1, "elbow": 1},
        harness_routes=[
            {
                "route_id": "tool-power",
                "waypoints": [
                    ("cart", Z),
                    ("shoulder", (0.25, 0.04, 0)),
                    ("wrist", (0.1, 0.04, 0)),
                ],
                "available_length_m": 0.8,
                "min_bend_radius_m": 0.04,
                "resistance_ohm_per_m": 0.08,
                "current_a": 4,
                "max_drop_v": 0.2,
            }
        ],
    )
    ground["transducers"] = [
        {"type": "rolling_contact", "link_id": "cart", "xyz_m": (x, y, -0.1)}
        for x, y in product((-0.2, 0.2), (-0.16, 0.16))
    ]
    sat = _system(
        [_body("bus", 5800, (0.2, 0.1, 0.3))],
        [],
        {
            "stowed": {"left": -m.pi / 2, "right": m.pi / 2},
            "deployed": {"left": 0, "right": 0},
        },
        Z,
    )
    for key, sign in (("left", -1), ("right", 1)):
        sat["links"].append(_body(key, 350, (0.28, 0.09, 0.008), (0.14 * sign, 0, 0)))
        sat["joints"].append(_hinge(key, "bus", (0.106 * sign, 0, 0.14)))
    for key, mass, pos in [
        ("tracker", 120, (0.12, 0, 0.07)),
        ("s_band", 65, (0, 0, 0.16)),
        ("rw", 260, (0, 0.01, -0.06)),
        ("mtq", 80, (0, -0.02, 0.04)),
        ("battery", 720, (0, 0, -0.11)),
    ]:
        sat["links"].append(_body(key, mass, (0.015, 0.015, 0.015)))
        sat["joints"].append(_joint(key, "bus", key, pos))
    sat["internal_dof"] = 2
    sat["links"][-1]["capacity_wh"] = 40
    sat["eclipse_load_wh"] = 12
    sat["sensors"] = [_eye("tracker", (1, 0, 0.5)), _eye("s_band", (0, 0, 1))]
    sat["sensors"][0]["depends_on"] = ["rw"]
    sat["harness_routes"] = [
        {
            "route_id": "panel-" + k,
            "waypoints": [("bus", (0.08 * sign, 0, 0.12)), (k, (sign * 0.08, 0, 0))],
            "available_length_m": 0.1,
            "min_bend_radius_m": 0.005,
            "resistance_ohm_per_m": 0.05,
            "current_a": 1,
        }
        for k, sign in (("left", -1), ("right", 1))
    ]
    sat["transducers"] = [{"link_id": "rw", "type": "internal_momentum"}]
    for s in (ground, sat):
        s["transducers"].extend(
            {"type": "joint_effort", "link_id": j["child"], "joint_id": j["joint_id"]}
            for j in s["joints"]
            if j["type"] != "fixed"
        )
        s["model_assumptions"] = ["Synthetic cuboids and ratings for screening"]
    return {"mobile_manipulator_arm_eye": ground, "cubesat_6u_deployable_wings": sat}
