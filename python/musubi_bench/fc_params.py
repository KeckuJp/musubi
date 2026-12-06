"""Offline body-frame configuration export and comparison with saved parameters."""

import math
import re
from xml.etree import ElementTree as ET

from .catalog_loader import catalog, rotation_rows


# Standard FRD board rotations shared by the two export profiles.
BOARD_ROTATIONS = {
    **{(0, 0, yaw): yaw // 45 for yaw in range(0, 360, 45)},
    **{(180, 0, yaw): 8 + yaw // 45 for yaw in range(0, 360, 45)},
    **{(90, 0, yaw): 16 + yaw // 45 for yaw in range(0, 180, 45)},
    **{(270, 0, yaw): 20 + yaw // 45 for yaw in range(0, 180, 45)},
    (0, 180, 0): 12, (0, 90, 0): 24, (0, 270, 0): 25,
    (0, 180, 90): 26, (0, 180, 270): 27, (90, 90, 0): 28,
    (180, 90, 0): 29, (270, 90, 0): 30, (90, 180, 0): 31,
    (270, 180, 0): 32, (90, 270, 0): 33, (180, 270, 0): 34,
    (270, 270, 0): 35, (90, 180, 90): 36, (90, 0, 270): 37,
    (0, 315, 0): 39, (90, 315, 0): 40,
}


def rotation_code(part):
    roll, pitch, yaw = part["mount_rpy_deg"]
    # Studio's positive pitch raises the nose. Left-positive yaw changes sign in FRD.
    angles = roll % 360, pitch % 360, -yaw % 360
    if angles in BOARD_ROTATIONS:
        return BOARD_ROTATIONS[angles]
    raise ValueError(f"No supported board rotation for {part['part_id']} at {part['mount_rpy_deg']} degrees")


def fc_parameters(rig, stack, definitions):
    params, owners = {}, {}
    parts = rig["parts"]

    def first(kind):
        return next((p for p in parts if p["kind"] == kind), None)

    def add(key, value, owner=None):
        params[key] = value
        owners[key] = owner["part_id"] if owner else None

    def position(prefix, part):
        x, y, z = part["mount_xyz_m"]
        for axis, value in zip("XYZ", (x, -y, -z)):
            add(prefix + "_" + axis, value or 0., part)

    ap = stack == "ardupilot"
    controller = first("flight_controller")
    imu = first("imu") or controller
    board = controller or imu
    cage = rig["safety_cage"]
    bounds = cage["bounds_m"]
    radius = min(v for axis in "xy" for v in (-bounds[axis][0], bounds[axis][1]))
    ceiling = bounds["z"][1]
    if ap:
        chassis = rig["chassis"]
        if chassis in ("quadrotor", "hexacopter"):
            add("FRAME_CLASS", 1 if chassis == "quadrotor" else 2)
        if chassis in ("vtol", "fixed_wing"):
            add("Q_ENABLE", int(chassis == "vtol"))
    if imu:
        add("AHRS_ORIENTATION" if ap else "SENS_BOARD_ROT", rotation_code(board), board)
        position("INS_POS1" if ap else "EKF2_IMU_POS", imu)
    receivers = [p for p in parts if p["kind"] in ("gnss", "rtk_antenna")]
    for i, receiver in enumerate(receivers[:2 if ap else 1], 1):
        if ap:
            add(f"GPS{i}_TYPE", 1, receiver)
        position(f"GPS_POS{i}" if ap else "EKF2_GPS_POS", receiver)
    flow = first("optical_flow")
    if flow:
        position("FLOW_POS" if ap else "EKF2_OF_POS", flow)
    ranger = next((p for p in parts if p["kind"] != "optical_flow" and
                   (definitions["part_defs"][p["kind"]]["sensor_volume"] or {}).get("kind") == "downward_beam"), flow)
    if ap and ranger:
        position("RNGFND1_POS", ranger)
    add("FENCE_ENABLE" if ap else "GF_ACTION", (1 if ap else 2) if cage["enabled"] else 0, controller)
    add("FENCE_ALT_MAX" if ap else "GF_MAX_VER_DIST", ceiling, controller)
    add("FENCE_RADIUS" if ap else "GF_MAX_HOR_DIST", max(0., radius), controller)
    return params, owners


def urdf(rig, definitions):
    root = ET.Element("robot", name=rig["rig_id"])
    base = ET.SubElement(root, "link", name="base_link")
    inertial = ET.SubElement(base, "inertial")
    budget = rig["budget"]
    cog = budget["cog_xyz_m"]

    def triple(values):
        return " ".join(format(v, ".12g") for v in values)

    ET.SubElement(inertial, "origin", xyz=triple(cog), rpy="0 0 0")
    ET.SubElement(inertial, "mass", value=str(budget["total_mass_g"] / 1000))
    chassis = definitions["chassis_defs"][rig["chassis"]]
    scale = rig["chassis_span_m"] / chassis["default_span_m"]
    dims = [(hi - lo) * scale for lo, hi in zip(*chassis["bounds_m"])]
    solids = [(budget["empty_mass_g"], [0, 0, 0], [0, 0, 0], dims)]
    for part in rig["parts"]:
        name = part["part_id"]
        # Reserve the root link even when a builder chose its name for a part.
        if name == "base_link" or name.startswith("part_"):
            name = "part_" + name
        ET.SubElement(root, "link", name=name)
        joint = ET.SubElement(root, "joint", name="mount_" + name, type="fixed")
        ET.SubElement(joint, "parent", link="base_link")
        ET.SubElement(joint, "child", link=name)
        xyz, rpy = part["mount_xyz_m"], part["mount_rpy_deg"]
        roll, pitch, yaw = map(math.radians, rpy)
        ET.SubElement(joint, "origin", xyz=triple(xyz), rpy=triple((roll, -pitch, yaw)))
        spec = definitions["part_defs"][part["kind"]]
        solids.append((part.get("mass_g", spec["mass_g"]), xyz, rpy, [2*v for v in spec["half_extents_m"]]))
    # Uniform boxes about each component center, rotated and translated to the assembly CoG.
    tensor = {}
    for i, axis in enumerate("xyz"):
        for j in range(i, 3):
            value = 0.
            for grams, xyz, rpy, dims in solids:
                mass = grams / 1000
                delta = [a-b for a, b in zip(xyz, cog)]
                rows = rotation_rows(rpy)
                for k in range(3):
                    moment = mass / 12 * (dims[(k+1) % 3]**2 + dims[(k+2) % 3]**2)
                    value += rows[i][k] * rows[j][k] * moment
                value += mass * ((sum(d*d for d in delta) if i == j else 0) - delta[i]*delta[j])
            tensor["i" + axis + "xyz"[j]] = format(value, ".12g")
    ET.SubElement(inertial, "inertia", tensor)
    ET.indent(root)
    return ET.tostring(root, encoding="unicode") + "\n"


def unsupported_limits(rig, params):
    limits = ("FENCE_ALT_MAX", "GF_MAX_VER_DIST", "FENCE_RADIUS", "GF_MAX_HOR_DIST")
    return [k for k in limits if rig["safety_cage"]["enabled"] and k in params and params[k] <= 0]


def export_rig_config(rig, target="ardupilot", *, asset_catalog=None):
    stem = f"{rig['chassis']}-rev{rig.get('revision_num', 1)}"
    params = {}
    limitations = []
    definitions = asset_catalog if asset_catalog is not None else catalog()
    if target == "ros2_urdf":
        suffix, frame = ".urdf", "FLU (+X forward, +Y left, +Z up)"
        content = urdf(rig, definitions)
    elif target in ("ardupilot", "px4"):
        frame = "FRD (+X forward, +Y right, +Z down)"
        params, _ = fc_parameters(rig, target, definitions)
        limits = unsupported_limits(rig, params)
        for key in limits:
            del params[key]
        limitations = [f"{key} cannot express this cage with a positive home distance." for key in limits]
        lines = ["# Generated by Musubi Studio", "# " + frame, *("# " + item for item in limitations)]
        if target == "ardupilot":
            suffix = ".param"
            lines.extend(f"{k},{v}" for k, v in params.items())
        else:
            suffix = ".params"
            lines.extend(f"1\t1\t{k}\t{v}\t{6 if isinstance(v, int) and k in ('GF_ACTION', 'SENS_BOARD_ROT') else 9}"
                         for k, v in params.items())
        content = "\n".join(lines) + "\n"
    else:
        raise ValueError("unsupported export target")
    return dict(schema="musubi.studio.rig-export/1", target=target, rig_id=rig["rig_id"],
                revision_num=rig.get("revision_num", 1), filename=stem + suffix, frame_convention=frame,
                parameters=params, content=content, limitations=limitations)


def audit_fc_params(rig, param_text, *, asset_catalog=None):
    if not isinstance(param_text, str) or len(param_text.encode()) > 1024 * 1024:
        raise ValueError("expected parameter text up to 1 MiB")
    values = {}
    tabular = False
    system = None
    for i, line in enumerate(param_text.splitlines(), 1):
        line = line.partition("#")[0].strip()
        if not line:
            continue
        fields = line.replace(",", " ").split()
        if len(fields) == 5 and all(f.isdecimal() for f in (fields[0], fields[1], fields[4])):
            vehicle, component, key, raw, _ = fields
            if component != "1":
                continue
            if system is not None and vehicle != system:
                raise ValueError("expected parameters from one system")
            system, tabular = vehicle, True
        elif len(fields) == 2:
            key, raw = fields
        else:
            raise ValueError(f"Invalid parameter row {i}")
        value = float(raw)
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) or not math.isfinite(value):
            raise ValueError(f"Invalid parameter at row {i}")
        key = re.sub(r"^GPS([12])_POS_([XYZ])$", r"GPS_POS\1_\2", key)
        if key in values and values[key] != value:
            raise ValueError(f"Conflicting values for {key}")
        values[key] = value
    px4 = any(k.startswith(("SENS_BOARD_", "EKF2_", "GF_")) for k in values)
    ap = any(k.startswith(("AHRS_", "INS_POS", "GPS_POS", "FENCE_", "FRAME_CLASS", "Q_ENABLE")) for k in values)
    if px4 and ap:
        raise ValueError("expected parameters from one stack")
    stack = "px4" if px4 or (tabular and not ap) else "ardupilot"
    expected, owners = fc_parameters(rig, stack, asset_catalog if asset_catalog is not None else catalog())
    checked = 0
    findings = []
    for key, value in values.items():
        if key not in expected:
            continue
        wanted = expected[key]
        checked += 1
        detail = f"{key} is {value:g}, expected {wanted:g}."
        if key in ("AHRS_ORIENTATION", "SENS_BOARD_ROT") and value != wanted:
            kind = "PARAM_ORIENTATION_MISMATCH"
        elif "_POS" in key and key[-2:] in ("_X", "_Y", "_Z") and abs(value - wanted) > .03 + 1e-12:
            kind = "PARAM_LEVER_ARM_MISMATCH"
            if key[-1] in "YZ" and math.isclose(value, -wanted, abs_tol=1e-6):
                detail += " FLU vs FRD sign flip on the body " + key[-1] + " axis."
        elif key in ("GPS1_TYPE", "GPS2_TYPE", "FRAME_CLASS", "Q_ENABLE") and value != wanted:
            kind = "PARAM_CONFIG_MISMATCH"
        elif key in ("FENCE_ENABLE", "GF_ACTION") and value != wanted:
            kind = "PARAM_FENCE_MISMATCH"
        elif (rig["safety_cage"]["enabled"] and key in
              ("FENCE_ALT_MAX", "FENCE_RADIUS", "GF_MAX_HOR_DIST", "GF_MAX_VER_DIST") and
              (value <= 0 or value > wanted + .5)):
            kind = "PARAM_FENCE_MISMATCH"
        else:
            continue
        findings.append(dict(kind=kind, part_id=owners[key], parameter=key, expected=wanted, actual=value,
                             severity="error", title=key + " mismatch", detail=detail,
                             fix_hint="Compare the saved configuration with the rig export."))
    if not checked:
        raise ValueError("No comparable rig parameters in input")
    return dict(passed=not findings, detected_stack=stack, checked_count=checked,
                complete=checked == len(expected) and not unsupported_limits(rig, expected), findings=findings)
