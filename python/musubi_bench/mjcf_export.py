"""In-memory fixed-base rigid-tree export in SI units."""

import math
import xml.etree.ElementTree as ET

from .mechanism_graph import _tree, unit
from .system_assembly import compile_assembly_to_system


def _number(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("expected finite scalar")
    return str(value)


def _vector(values, length=3):
    if not isinstance(values, (list, tuple)) or len(values) != length:
        raise ValueError("invalid vector")
    return " ".join(map(_number, values))


def _body(parent, link, **pose):
    body = ET.SubElement(parent, "body", name=link["link_id"], **pose)
    tensor = link["inertia_kg_m2"]
    entries = [tensor[row][col] for row, col in (
        (0, 0), (1, 1), (2, 2), (0, 1), (0, 2), (1, 2)
    )]
    inertia = ({"fullinertia": _vector(entries, 6)} if any(entries[3:])
               else {"diaginertia": _vector(entries[:3])})
    ET.SubElement(body, "inertial", mass=_number(link["mass_g"] / 1000),
                  pos=_vector(link["com_xyz_m"]), **inertia)
    return body


def system_to_mjcf(system, *, model_name="musubi_system", damping=0.0,
                   frictionloss=0.0, enable_ground_contact=False, ground_z_m=0.0,
                   timestep_s=0.002) -> dict:
    """Preserve link frames; no inferred geom masses or implicit world gravity."""
    root, links, joints, _ = _tree(system)
    for value in (damping, frictionloss, timestep_s, ground_z_m):
        _number(value)
    if (damping < 0 or frictionloss < 0 or timestep_s <= 0
            or type(enable_ground_contact) is not bool
            or not isinstance(model_name, str) or not model_name.strip()):
        raise ValueError("invalid export options")
    fields = [field["gravity_m_s2"] for field in system["environment_fields"]
              if "gravity_m_s2" in field]
    if not fields or not any(link["mass_g"] for link in links.values()):
        raise ValueError("explicit gravity and positive system mass required")
    for field in fields:
        _vector(field)
    gravity = [sum(axis) for axis in zip(*fields)]
    doc = ET.Element("mujoco", model=model_name)
    ET.SubElement(doc, "compiler", angle="radian", eulerseq="XYZ")
    ET.SubElement(doc, "option", timestep=_number(timestep_s), gravity=_vector(gravity))
    world = ET.SubElement(doc, "worldbody")
    bodies = {root: _body(world, links[root])}
    passive = {key: _number(value) for key, value in
               (("damping", damping), ("frictionloss", frictionloss)) if value}
    terms = list(passive)
    losses = ["Geometry, sensors, wiring, actuator ratings and configurations omitted",
              "Only gravity is mapped from environment fields"]
    for joint in joints:
        child = joint["child"]
        pose = {"pos": _vector(joint["origin_xyz_m"])}
        angles = joint["origin_rpy_deg"]
        _vector(angles)
        if any(angles):
            roll, pitch, yaw = angles
            pose["euler"] = _vector(list(map(math.radians, (roll, -pitch, yaw))))
        body = bodies[child] = _body(bodies[joint["parent"]], links[child], **pose)
        kind = joint["type"]
        if kind == "fixed":
            continue
        lower, upper = joint.get("lower"), joint.get("upper")
        attrs = {"limited": "false"}
        if kind != "continuous" and lower is not None and upper is not None:
            attrs.update(limited="true", range=_vector([lower, upper], 2))
            if lower >= upper:
                raise ValueError("invalid joint range")
        elif lower is not None or upper is not None:
            losses.append(joint["joint_id"] + ": bounds omitted")
        _vector(joint["axis_xyz"])
        ET.SubElement(body, "joint", name=joint["joint_id"],
                      type="slide" if kind == "prismatic" else "hinge",
                      axis=_vector(unit(joint["axis_xyz"])), **attrs, **passive)
    if enable_ground_contact:
        terms.append("ground_contact")
        ET.SubElement(world, "geom", name="__ground__", type="plane",
                      pos=_vector([0, 0, ground_z_m]), size="10 10 0.1")
    for item in system["transducers"]:
        if (enable_ground_contact and item.get("active", True)
                and item["type"] in ("rolling_contact", "intermittent_contact")):
            ET.SubElement(bodies[item["link_id"]], "geom", type="sphere",
                          size="0.03", pos=_vector(item["xyz_m"]))
        else:
            losses.append(item["link_id"] + ": omitted " + item["type"])
    return dict(schema="musubi.dynamics.mjcf_export/1",
                mjcf_xml=ET.tostring(doc, encoding="unicode"),
                movable_joints=[node.attrib["name"] for node in world.iter("joint")],
                root_link=root, gravity_m_s2=gravity,
                export_report=dict(schema="MjcfExportReport", losses=losses,
                                   non_ideal_f3_terms=terms, human_review_required=True))


def assembly_to_mjcf(assembly, **kwargs) -> dict:
    return system_to_mjcf(compile_assembly_to_system(assembly), **kwargs)
