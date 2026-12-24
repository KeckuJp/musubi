"""Offline rigid-tree dynamics. World axes, SI units, moments about link origins."""

import json
import math
from xml.etree import ElementTree as ET

from .mechanism_graph import (
    D,
    Z,
    _joint,
    _kinematics,
    _margin,
    _support_hull,
    _system,
    _tree,
    add,
    cross,
    dot,
    mv,
    point,
    rotate,
    rotation_rows,
    scale,
    sub,
)


def _number(x, low=-math.inf, high=math.inf):
    if type(x) not in (int, float) or not math.isfinite(x) or not low <= x <= high:
        raise ValueError("invalid physical quantity")
    return x


def _vector(v):
    if v is None:
        return Z
    if len(v) != 3:
        raise ValueError("expected three components")
    return [_number(x) for x in v]


def _transport(acc, omega, alpha, offset):
    return add(acc, add(cross(alpha, offset), cross(omega, cross(omega, offset))))


def _reaction(poses, bodies, joints, axes, dq, center):
    velocities = {}
    for joint in joints:
        parent, child, key = joint['parent'], joint['child'], joint['joint_id']
        linear, spin = velocities.get(parent, (Z, Z))
        linear = add(linear, cross(spin, sub(poses[child][0], poses[parent][0])))
        if key in axes:
            rate = scale(axes[key][1], dq.get(key, 0))
            if joint['type'] == 'prismatic':
                linear = add(linear, rate)
            else:
                spin = add(spin, rate)
        velocities[child] = linear, spin
    locked = [[0.] * 3 for _ in D]
    momentum = Z
    for key, (weight, pos, tensor) in bodies.items():
        linear, spin = velocities.get(key, (Z, Z))
        speed = add(linear, cross(spin, sub(pos, poses[key][0])))
        arm = sub(pos, center)
        momentum = add(momentum, add(mv(tensor, spin), cross(arm, scale(speed, weight))))
        for row in D:
            for col in D:
                locked[row][col] += tensor[row][col] + weight*((row == col)*dot(arm, arm)-arm[row]*arm[col])
    cofactors = [cross(locked[(axis+1)%3], locked[(axis+2)%3]) for axis in D]
    determinant = dot(locked[0], cofactors[0])
    return scale(mv(cofactors, momentum), -1/determinant) if determinant > 0 else None


def compute_rnea_inverse_dynamics(
    system,
    q=None,
    dq=None,
    ddq=None,
    *,
    base_linear_accel_m_s2=None,
    base_angular_vel_rad_s=None,
    base_angular_accel_rad_s2=None,
    tip_wrenches=None,
):
    """Compute the support wrench on the tree. Tip loads act ON links at their origins."""
    root, links, joints, _ = _tree(system)
    if q is None:
        q = next(iter(system.get("configurations", {}).values()), {})
    dq = {} if dq is None else dq
    ddq = {} if ddq is None else ddq
    keys = {j["joint_id"] for j in joints if j["type"] != "fixed"}
    for states in (q, dq, ddq):
        if not isinstance(states, dict) or states.keys() - keys:
            raise ValueError("invalid joint state")
        for value in states.values():
            _number(value)
    loads = {} if tip_wrenches is None else tip_wrenches
    if not isinstance(loads, dict) or loads.keys() - links.keys():
        raise ValueError("unknown load link")
    fields = [
        f["gravity_m_s2"] for f in system["environment_fields"] if "gravity_m_s2" in f
    ]
    if not fields or any(g is None for g in fields):
        raise ValueError("specify gravity explicitly, including zero for free fall")
    gravity = Z
    for field in fields:
        gravity = add(gravity, _vector(field))
    poses, axes, bodies = _kinematics(root, links, joints, q)
    motion = {
        root: (
            sub(_vector(base_linear_accel_m_s2), gravity),
            _vector(base_angular_vel_rad_s),
            _vector(base_angular_accel_rad_s2),
        )
    }
    for j in joints:
        parent, child, k = j["parent"], j["child"], j["joint_id"]
        acc, w, alpha = motion[parent]
        acc = _transport(acc, w, alpha, sub(poses[child][0], poses[parent][0]))
        if k in axes:
            axis = axes[k][1]
            rate = scale(axis, dq.get(k, 0))
            change = scale(axis, ddq.get(k, 0))
            if j["type"] == "prismatic":
                acc = add(acc, add(change, scale(cross(w, rate), 2)))
            else:
                alpha = add(alpha, add(change, cross(w, rate)))
                w = add(w, rate)
        motion[child] = acc, w, alpha

    wrench = {}
    mass = 0
    first = Z
    for key, (m, center, inertia) in bodies.items():
        mass += m
        first = add(first, scale(center, m))
        acc, w, alpha = motion[key]
        r = sub(center, poses[key][0])
        force = scale(_transport(acc, w, alpha, r), m)
        moment = add(cross(r, force), add(mv(inertia, alpha), cross(w, mv(inertia, w))))
        load = loads.get(key, {})
        if set(load) - {"force_xyz_n", "torque_xyz_nm"}:
            raise ValueError("invalid wrench")
        wrench[key] = (
            sub(force, _vector(load.get("force_xyz_n"))),
            sub(moment, _vector(load.get("torque_xyz_nm"))),
        )
    if mass <= 0:
        raise ValueError("missing mass")
    efforts, usage, findings = {}, {}, []
    for j in reversed(joints):
        parent, child, k = j["parent"], j["child"], j["joint_id"]
        force, moment = wrench[child]
        if k in axes:
            linear = j["type"] == "prismatic"
            effort = dot(axes[k][1], force if linear else moment)
            efforts[k] = effort
            limit = j.get(
                "max_effort_n" if linear else "max_effort_nm", j.get("max_effort_nm")
            )
            usage[k] = abs(effort) / limit if limit else None
            if limit is not None and abs(effort) > _number(limit, 0):
                findings.append(dict(code="DRC_DYNAMIC_TORQUE_EXCEEDED", subject=k))
        f, t = wrench[parent]
        offset = sub(poses[child][0], poses[parent][0])
        wrench[parent] = add(f, force), add(t, add(moment, cross(offset, force)))

    f, t = wrench[root]
    limit = system.get(
        "max_base_reaction_torque_nm", system.get("base_reaction_torque_limit_nm")
    )
    if limit is not None and math.hypot(*t) > _number(limit, 0):
        findings.append(dict(code="DRC_BASE_REACTION_TORQUE_EXCEEDED", subject=root))
    contacts = [
        point(poses[c["link_id"]], c["xyz_m"])
        for c in system["transducers"]
        if c["type"] in ("rolling_contact", "intermittent_contact")
        and c.get("active", True)
    ]
    margin = zmp = None
    polygon = _support_hull(contacts) if contacts and math.hypot(*gravity) else []
    tipping = list(Z)
    if contacts and math.hypot(*gravity):
        z = contacts[0][2]
        if any(abs(c[2] - z) > 1e-7 for c in contacts):
            raise ValueError("ZMP requires horizontal support")
        if f[2] > 1e-10:
            zmp = [(z*f[0]-t[1])/f[2], (z*f[1]+t[0])/f[2]]
            margin = _margin(contacts, zmp)
            for start, end in zip(polygon, polygon[1:]+polygon[:1]):
                edge = sub(end, start)
                outside = (zmp[0]-start[0])*edge[1]-(zmp[1]-start[1])*edge[0]
                if outside > 0:
                    tipping = add(tipping, scale([*edge, 0], f[2]*outside/dot(edge, edge)))
        if margin is None or margin < 0:
            findings.append(dict(code="DRC_DYNAMIC_ZMP_OUTSIDE_SUPPORT", subject=root))
    result = dict(
        schema="musubi.dynamics.rnea/1",
        physics_fidelity="F2_tree_rnea_rigid_body",
        human_review_required=True,
        joint_generalized_forces=efforts,
        joint_effort_utilization=usage,
        joint_torque_pct={key: 100*ratio for key, ratio in usage.items() if ratio is not None},
        support_polygon_xy_m=polygon, zmp_xy_m=zmp, tipping_torque_nm=tipping,
        base_delta_omega_rad_s=None if contacts else _reaction(poses, bodies, joints, axes, dq, scale(first, 1/mass)),
        com_xyz_m=scale(first, 1 / mass),
        base_reaction_wrench=dict(force_xyz_n=f, torque_xyz_nm=t),
        dynamic_zmp_margin_m=margin,
        findings=findings,
        model_assumptions=[
            "Instantaneous zero-momentum reaction about combined CoM without contacts; edge torques precede contact re-solve",
            "Rigid links, ideal joints without friction or backlash",
            "Prescribed base motion, world-frame loads at link origins",
            "Unspecified joint coordinates and rates in state maps are zero",
            *system.get("model_assumptions", []),
            *system.get("import_report", {}).get("losses", []),
        ],
    )
    json.dumps(result, allow_nan=False)
    return result


def evaluate_duty_coupled_mission_erc(system, duty_profile):
    """Uniform duty over one cycle. Recorder peak assumes observation before the pass."""
    p = duty_profile
    links = system["links"]

    def total(key):
        return sum(_number(link.get(key, 0), 0) for link in links)

    def value(key, default=0, upper=math.inf):
        return _number(p.get(key, default), 0, upper)

    period = value("orbit_period_s", p.get("cycle_s"))
    if not period:
        raise ValueError("positive cycle required")
    sun = value("sunlight_fraction", p.get("sunlit_fraction", 1), 1)
    duty = value("payload_duty", p.get("duty_fraction", 1), 1)
    generation = value("solar_power_w", total("solar_power_w")) * sun * period / 3600
    base = value("base_power_w", total("power_w"))
    payload = value("payload_power_w")
    power = base + payload * duty
    heat = value("base_heat_w", base) + value("payload_heat_w", payload) * duty
    rate = value("payload_data_mbps", p.get("data_rate_mbps", 0)) * duty
    for load in p.get("loads", []):
        fraction = _number(load["duty"], 0, 1)
        watts = _number(load["power_w"], 0)
        power += watts * fraction
        heat += _number(load.get("heat_w", watts), 0) * fraction
        rate += _number(load.get("data_mbps", 0), 0) * fraction
    consumed = power * period / 3600
    eclipse = consumed * (1 - sun)
    capacity = value("battery_wh", p.get("battery_capacity_wh", total("capacity_wh")))
    dod = eclipse / capacity if capacity else (None if eclipse else 0)
    generated = rate * period
    downlink = value("downlink_mbps", total("downlink_kbps") / 1000) * value(
        "pass_duration_s", p.get("ground_pass_s", 0), period
    )
    peak = generated + value("initial_recorder_mbit")
    recorder = p.get("recorder_capacity_mbit")
    if "recorder_capacity_gb" in p:
        recorder = value("recorder_capacity_gb") * 8000
    radiator = p.get("radiator_capacity_w", p.get("radiator_w"))
    findings = []

    def flag(condition, code):
        if condition:
            findings.append({"code": "ERC_" + code})

    flag(consumed > generation, "CYCLE_ENERGY_DEFICIT")
    flag(
        dod is None or dod > value("max_dod", p.get("max_eclipse_dod", 1), 1),
        "ORBIT_ECLIPSE_DOD_EXCEEDED",
    )
    flag(radiator is None and heat > 0, "THERMAL_CAPACITY_UNKNOWN")
    flag(radiator is not None and heat > _number(radiator, 0), "THERMAL_DUTY_EXCEEDED")
    flag(generated > downlink, "DOWNLINK_DEFICIT")
    flag(recorder is None and peak > 0, "RECORDER_CAPACITY_UNKNOWN")
    flag(recorder is not None and peak > _number(recorder, 0), "DATA_RECORDER_OVERFLOW")
    return dict(
        generated_wh=generation,
        consumed_wh=consumed,
        energy_balance_wh=generation - consumed,
        eclipse_wh=eclipse,
        eclipse_dod=dod,
        average_heat_w=heat,
        radiator_capacity_w=radiator,
        generated_mbit=generated,
        downlink_capacity_mbit=downlink,
        recorder_peak_mbit=peak,
        recorder_end_mbit=max(0, peak - downlink),
        findings=findings,
        human_review_required=True,
        model_assumptions=[
            "Uniform duty through eclipse, ideal conversion, heat defaults to input power",
            "All data buffered before one pass, decimal gigabytes",
        ],
    )


def _xml(text, tag):
    if len(text) > 4_000_000 or "<!" in text.replace("<!--", ""):
        raise ValueError("unsupported XML declarations")
    root = ET.fromstring(text)
    if root.tag != tag:
        raise ValueError("unexpected document")
    return root


def _numbers(text, n=3):
    values = [_number(float(x)) for x in text.split()]
    if len(values) != n:
        raise ValueError("wrong vector length")
    return values


def _link(name, mass, com, entries, angles=Z):
    xx, yy, zz, xy, xz, yz = entries
    tensor = [[xx, xy, xz], [xy, yy, yz], [xz, yz, zz]]
    return dict(
        link_id=name,
        instance_id=name,
        mass_g=mass * 1000,
        com_xyz_m=com,
        inertia_kg_m2=rotate(rotation_rows(angles), tensor),
        primitives=[],
    )


def _finish(links, joints, losses, gravity):
    home = {j["joint_id"]: 0 for j in joints if j["type"] != "fixed"}
    system = _system(links, joints, {"home": home}, gravity)
    system["import_report"] = dict(
        schema="ImportReport", losses=losses, human_review_required=True
    )
    _tree(system)
    return system


def _audit(root, supported):
    losses = []
    for element in root.iter():
        if element.tag not in supported:
            losses.append(element.tag + " not evaluated")
        else:
            for attr in sorted(
                element.attrib.keys() - set(supported[element.tag].split())
            ):
                losses.append(f"{element.tag}.{attr} not evaluated")
    return losses


def mjcf_to_system(xml_text):
    """Anchored bodies with one joint per body and explicit inertial properties."""
    doc = _xml(xml_text, "mujoco")
    losses = _audit(
        doc,
        {
            "mujoco": "model",
            "worldbody": "",
            "option": "gravity",
            "compiler": "angle",
            "body": "name pos",
            "joint": "name type axis range",
            "inertial": "mass pos diaginertia fullinertia",
        },
    )
    links, joints = [], []
    option, compiler = doc.find("option"), doc.find("compiler")
    degrees = compiler is None or compiler.get("angle", "degree") == "degree"
    gravity = _numbers(
        option.get("gravity", "0 0 -9.81") if option is not None else "0 0 -9.81"
    )
    bodies = doc.findall("worldbody/body")
    world = len(bodies) > 1 or any(
        b.find("joint") is not None or b.get("pos") for b in bodies
    )
    if world:
        links.append(_link("__world__", 0, Z, [0] * 6))

    def visit(body, parent):
        key = body.get("name", f"body_{len(links)}")
        inertial = body.find("inertial")
        if inertial is None:
            losses.append(
                f"{key}: inferred inertia unavailable, mass and inertia set to zero"
            )
            links.append(_link(key, 0, Z, [0] * 6))
        else:
            entries = (
                _numbers(inertial.get("fullinertia"), 6)
                if "fullinertia" in inertial.attrib
                else _numbers(inertial.get("diaginertia", "0 0 0")) + [0] * 3
            )
            if not {"fullinertia", "diaginertia"}.intersection(inertial.attrib):
                losses.append(key + ": missing inertia set to zero")
            links.append(
                _link(
                    key,
                    float(inertial.attrib["mass"]),
                    _numbers(inertial.get("pos", "0 0 0")),
                    entries,
                )
            )
        if parent is not None:
            joint = body.find("joint")
            if len(body.findall("joint")) > 1:
                losses.append(key + ": additional joints omitted")
            attrs = joint.attrib if joint is not None else {"type": "fixed"}
            kind = {"hinge": "revolute", "slide": "prismatic", "fixed": "fixed"}.get(
                attrs.get("type", "hinge")
            )
            if not kind:
                losses.append(key + ": unsupported " + attrs["type"] + " held fixed")
            j = _joint(
                attrs.get("name", key),
                parent,
                key,
                _numbers(body.get("pos", "0 0 0")),
                kind or "fixed",
                _numbers(attrs.get("axis", "0 0 1")),
            )
            if "range" in attrs:
                factor = math.pi / 180 if degrees and kind == "revolute" else 1
                j["lower"], j["upper"] = [
                    v * factor for v in _numbers(attrs["range"], 2)
                ]
            joints.append(j)
        for child in body.findall("body"):
            visit(child, key)

    for body in bodies:
        visit(body, "__world__" if world else None)
    return _finish(links, joints, losses, gravity)


def sdf_to_system(xml_text):
    """Single model. Express unrotated link origins in the root frame."""
    doc = _xml(xml_text, "sdf")
    models = doc.findall("model")
    if len(models) != 1:
        raise ValueError("expected one model")
    model = models[0]
    terms = "ixx iyy izz ixy ixz iyz".split()
    losses = _audit(
        doc,
        {
            "sdf": "version",
            "model": "name",
            "link": "name",
            "inertial": "",
            "inertia": "",
            "mass": "",
            "joint": "name type",
            "axis": "",
            "parent": "",
            "child": "",
            "xyz": "",
            "pose": "",
            "limit": "",
            "lower": "",
            "upper": "",
            "effort": "",
            **dict.fromkeys(terms, ""),
        },
    )
    losses.append(
        "World gravity not supplied by model, specify environment_fields before dynamics"
    )
    links, joints, positions = [], [], {}
    for link in model.findall("link"):
        key = link.attrib["name"]
        pose = _numbers(link.findtext("pose", "0 0 0 0 0 0"), 6)
        positions[key] = pose[:3]
        if any(pose[3:]):
            losses.append(key + ": link rotation omitted")
        inertia = _numbers(link.findtext("inertial/pose", "0 0 0 0 0 0"), 6)
        angles = list(map(math.degrees, inertia[3:]))
        angles[1] *= -1
        if link.find("inertial/mass") is None or link.find("inertial/inertia") is None:
            losses.append(key + ": missing mass or inertia set to zero")
        entries = [float(link.findtext("inertial/inertia/" + k, "0")) for k in terms]
        links.append(
            _link(
                key,
                float(link.findtext("inertial/mass", "0")),
                inertia[:3],
                entries,
                angles,
            )
        )
    for joint in model.findall("joint"):
        key, kind = joint.attrib["name"], joint.attrib["type"]
        parent, child = (joint.findtext(k).strip() for k in ("parent", "child"))
        if parent == "world" and parent not in positions:
            positions[parent] = Z
            links.append(_link(parent, 0, Z, [0] * 6))
        if kind not in ("fixed", "revolute", "prismatic", "continuous"):
            losses.append(f"{key}: {kind} held fixed")
            kind = "fixed"
        if joint.find("pose") is not None:
            losses.append(key + ": joint pose omitted, pivot at child origin")
        j = _joint(
            key,
            parent,
            child,
            sub(positions[child], positions[parent]),
            kind,
            _numbers(joint.findtext("axis/xyz", "0 0 1")),
        )
        for item in ("lower", "upper", "effort"):
            value = joint.findtext("axis/limit/" + item)
            if value is not None and (item != "effort" or float(value) >= 0):
                j["max_effort_nm" if item == "effort" else item] = float(value)
        joints.append(j)
    if model.find("pose") is not None:
        losses.append("model pose omitted")
    return _finish(links, joints, losses, None)


def compare_external_simulation_evidence(system, sim_samples):
    """Compare synchronized samples without interpolation or fitting."""
    if not isinstance(sim_samples, list) or not sim_samples:
        raise ValueError("empty simulation evidence")
    if len(system["links"]) * len(sim_samples) > 50000:
        raise ValueError("comparison budget exceeded")
    linear = {j["joint_id"] for j in system["joints"] if j["type"] == "prismatic"}
    last = -math.inf
    residuals = []
    for row in sim_samples:
        t = _number(row["t_s"])
        if t <= last:
            raise ValueError("expected increasing sample time")
        last = t
        result = compute_rnea_inverse_dynamics(system, row["q"], row["dq"], row["ddq"])
        efforts = result["joint_generalized_forces"]
        measured = row["sim_joint_torques"]
        if set(measured) != set(efforts) or any(
            set(row[k]) != set(efforts) for k in ("q", "dq", "ddq")
        ):
            raise ValueError("incomplete simulation evidence")
        if row["sim_com_xyz_m"] is None:
            raise ValueError("missing center of mass")
        delta = {k: v - _number(measured[k]) for k, v in efforts.items()}
        residuals.append(
            dict(
                t_s=t,
                joint_residuals=delta,
                com_residual_m=math.dist(
                    result["com_xyz_m"], _vector(row["sim_com_xyz_m"])
                ),
            )
        )

    def maximum(is_linear):
        return max(
            (
                abs(v)
                for r in residuals
                for k, v in r["joint_residuals"].items()
                if (k in linear) == is_linear
            ),
            default=0,
        )

    torque, force = maximum(False), maximum(True)
    distance = max(r["com_residual_m"] for r in residuals)
    return dict(
        physics_fidelity="F3_external_sim_comparison",
        human_review_required=True,
        max_torque_residual_nm=torque,
        max_force_residual_n=force,
        max_com_residual_m=distance,
        residuals=residuals,
        absolute_tolerance_si=1e-6,
        model_assumptions=result["model_assumptions"],
        fidelity_verdict="MATCH"
        if max(torque, force, distance) <= 1e-6
        else "MISMATCH",
    )
