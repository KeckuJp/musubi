"""Offline body-frame configuration export and comparison with saved parameters."""

from copy import deepcopy
import math
import re
from xml.etree import ElementTree as ET

from .catalog_loader import BUSES, catalog, rotation_rows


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


# Parameters the safe patch never writes: sensor calibration, RC mapping and tuned gains.
PROTECTED_PREFIXES = ("CAL_", "COMPASS_OFS", "INS_ACCOFFS", "INS_GYROFFS", "RC", "MC_", "ATC_", "MOT_")
# The controller applies these only after a reboot following a parameter upload.
REBOOT_PARAMS = frozenset({"SENS_BOARD_ROT", "AHRS_ORIENTATION", "SYS_AUTOSTART", "GPS_1_CONFIG", "GPS_2_CONFIG",
                           "FRAME_CLASS", "Q_ENABLE", "EKF2_GPS_CTRL", "CAN_P1_DRIVER", "CAN_P2_DRIVER",
                           *(f"SERIAL{i}_PROTOCOL" for i in range(10))})
# Airframe identity is audited but only patched when a baseline shows it differs.
AIRFRAME_KEYS = ("SYS_AUTOSTART", "FRAME_CLASS", "Q_ENABLE")
# PX4 SYS_AUTOSTART ranges per chassis.
AIRFRAME_RANGES = dict(quadrotor=(4000, 4999), hexacopter=(6000, 6999), fixed_wing=(2100, 2999),
                       vtol=(13000, 13999), ugv=(50000, 50999), usv=(51000, 51999), rov=(60000, 60999))
# Flight controller UART slots: label, PX4 GNSS port code, PX4 baud key, ArduPilot SERIAL index.
# Only the GPS ports carry PX4 settings, and TELEM3/TELEM4 numbering is board-specific, so those
# slots are allocated and conflict-checked but produce no parameters.
FC_UARTS = (("TELEM1", None, None, 1), ("TELEM2", None, None, 2),
            ("GPS1", 201, "SER_GPS1_BAUD", 3), ("GPS2", 202, "SER_GPS2_BAUD", 4),
            ("TELEM3", None, None, None), ("TELEM4", None, None, None))
GNSS_SLOTS = ("GPS1", "GPS2")
SLOT_ORDER = dict(gnss=("GPS1", "GPS2", "TELEM3", "TELEM4", "TELEM2", "TELEM1"),
                  rangefinder=("TELEM2", "TELEM3", "TELEM4", "TELEM1", "GPS2", "GPS1"),
                  proximity=("TELEM2", "TELEM3", "TELEM4", "TELEM1", "GPS2", "GPS1"),
                  other=("TELEM1", "TELEM2", "TELEM3", "TELEM4", "GPS2", "GPS1"))
AP_BAUD = {1200: 1, 2400: 2, 4800: 4, 9600: 9, 19200: 19, 38400: 38, 57600: 57, 111100: 111, 115200: 115,
           230400: 230, 256000: 256, 460800: 460, 500000: 500, 921600: 921, 1500000: 1500}
DEFAULT_BAUD = 115200
# ArduPilot GNSS driver types for moving-baseline / dual-antenna heading receivers.
AP_HEADING_TYPES = frozenset({17, 18, 22, 23, 25, 26})
# ArduPilot SERIALn_PROTOCOL per flight controller serial role (11 = proximity / 360-degree obstacle LiDAR).
SERIAL_PROTOCOLS = dict(rangefinder=9, proximity=11)


def protected(key):
    return key.startswith(PROTECTED_PREFIXES)


def reboot_required(key):
    return key in REBOOT_PARAMS


def parse_binding(binding):
    """Split scheme://endpoint?key=value into a lower-case scheme, endpoint and query fields."""
    scheme, sep, rest = (binding or "").partition("://")
    if not sep:
        return None, binding or "", {}
    endpoint, _, query = rest.partition("?")
    fields = {}
    for pair in query.split("&"):
        key, _, value = pair.partition("=")
        if key:
            fields[key.lower()] = value
    return scheme.lower(), endpoint, fields


def part_bus(part, definitions):
    """The physical host bus a wired part occupies, resolved as in the port budget."""
    if not part["connected_to"]:
        return None
    scheme = (part["binding"] or "").partition("://")[0].lower()
    if scheme in ("local", "unix"):
        return None
    bus = {"serial": "uart", "smbus": "power"}.get(scheme, scheme)
    if bus not in BUSES:
        bus = definitions["part_defs"][part["kind"]]["bus_kind"]
    return bus


FC_KINDS = ("flight_controller", "fc_h7_redundant")
GNSS_KINDS = ("gnss", "rtk_antenna", "gnss_rtk_dualband")


def is_fc_kind(kind):
    return kind in FC_KINDS or kind.startswith(("fc_", "rov_navigator"))


def is_gnss_kind(kind):
    return kind in GNSS_KINDS or kind.startswith(("gnss_", "rtk_"))


def heading_receiver(kind):
    """A dual-band RTK receiver that can run a moving-baseline (GNSS yaw) driver type."""
    return kind.startswith(("gnss_rtk", "rtk_"))


def keeps_heading_type(rig, key, owner_id, value):
    """True when a saved GPSn_TYPE is a moving-baseline driver type that enables the mounted heading receiver."""
    owner = next((p for p in rig["parts"] if p["part_id"] == owner_id), None)
    return (bool(re.fullmatch(r"GPS[12]_TYPE", key)) and owner is not None and heading_receiver(owner["kind"])
            and value in AP_HEADING_TYPES)


def serial_role(part, definitions):
    if is_gnss_kind(part["kind"]):
        return "gnss"
    # A 360-degree obstacle scanner on a flight controller UART is an ArduPilot proximity sensor.
    if part["kind"].startswith("proximity") or part["kind"].endswith("_360"):
        return "proximity"
    volume = definitions["part_defs"][part["kind"]]["sensor_volume"] or {}
    if part["kind"] in ("lidar", "lidar_dome", "optical_flow", "rangefinder_laser") or volume.get("kind") == "downward_beam":
        return "rangefinder"
    return "other"


def explicit_slot(endpoint):
    """A UART named in the binding, such as gps1, telem2 or serial4 (ArduPilot numbering)."""
    match = re.fullmatch(r"(gps|telem|serial|uart)([0-9])", endpoint.strip("/").lower())
    if not match:
        return None
    name, index = match[1], int(match[2])
    if name in ("gps", "telem"):
        label = f"{name.upper()}{index}"
        return label if any(row[0] == label for row in FC_UARTS) else None
    return next((row[0] for row in FC_UARTS if row[3] == index), None)


def i2c_address(endpoint):
    try:
        return int(endpoint.strip("/"), 0)
    except ValueError:
        return None


def baud_rate(fields):
    raw = fields.get("baud", "")
    return int(raw) if raw.isdecimal() and 0 < int(raw) <= 12_000_000 else DEFAULT_BAUD


def slot_params(role, label, baud, gps_index):
    """PX4 and ArduPilot settings for one peripheral on a flight controller UART."""
    _, code, baud_key, serial = next(row for row in FC_UARTS if row[0] == label)
    ap_baud = AP_BAUD.get(baud, baud // 1000)
    px4, ap = {}, {}
    if role == "gnss" and gps_index in (1, 2):
        if code is not None:
            px4 = {f"GPS_{gps_index}_CONFIG": code, baud_key: baud}
        if serial is not None:
            ap = {f"SERIAL{serial}_PROTOCOL": 5, f"SERIAL{serial}_BAUD": ap_baud, f"GPS{gps_index}_TYPE": 1}
    elif role in SERIAL_PROTOCOLS and serial is not None:
        # PX4 selects a rangefinder or proximity sensor by driver-specific keys, so only ArduPilot's is derived.
        ap = {f"SERIAL{serial}_PROTOCOL": SERIAL_PROTOCOLS[role], f"SERIAL{serial}_BAUD": ap_baud}
    return px4, ap


def uart_allocations(rig, definitions):
    """Map wired peripherals to host ports and report port, address and URI collisions."""
    parts = rig["parts"]
    by_id = {p["part_id"]: p for p in parts}
    rows, conflicts = [], []
    wired = [(p, part_bus(p, definitions)) for p in parts]
    wired = [(p, bus) for p, bus in wired if bus]

    def conflict(kind, host, bus, members, detail):
        conflicts.append(dict(kind=kind, host_id=host, bus=bus, part_ids=[p["part_id"] for p in members],
                              detail=detail))
        for p in members:
            row = next(r for r in rows if r["part_id"] == p["part_id"])
            row["conflict"] = True
            row["conflict_detail"] = " ".join(filter(None, (row["conflict_detail"], detail)))

    slots = {}
    receivers = {}
    reserved = {}
    # Ports named in a binding are reserved before automatic assignment.
    for p, bus in wired:
        if is_fc_kind(by_id[p["connected_to"]]["kind"]) and bus == "uart":
            label = explicit_slot(parse_binding(p["binding"])[1])
            if label is not None:
                reserved.setdefault(p["connected_to"], set()).add(label)
    for p, bus in wired:
        host = by_id[p["connected_to"]]
        _, endpoint, fields = parse_binding(p["binding"])
        on_fc = is_fc_kind(host["kind"]) and bus == "uart"
        label, baud, px4, ap = endpoint or None, None, {}, {}
        if bus == "uart":
            baud = baud_rate(fields)
        if bus == "i2c" and i2c_address(endpoint) is not None:
            label = f"0x{i2c_address(endpoint):02X}"
        if on_fc:
            role = serial_role(p, definitions)
            taken = slots.setdefault(host["part_id"], {})
            label = explicit_slot(endpoint)
            if label is None:
                blocked = reserved.get(host["part_id"], set())
                label = next((s for s in SLOT_ORDER[role] if s not in taken and s not in blocked), None)
            if label is not None:
                taken.setdefault(label, []).append(p)
                if role != "gnss":
                    px4, ap = slot_params(role, label, baud, None)
        rows.append(dict(part_id=p["part_id"], part_label=p["label"], host_id=host["part_id"], bus=bus,
                         port_label=label, binding=p["binding"], baud=baud, px4_params=px4,
                         ardupilot_params=ap, conflict=False, conflict_detail=None))
        if on_fc and role == "gnss" and label in GNSS_SLOTS:
            receivers.setdefault(host["part_id"], []).append(rows[-1])
    # GNSS instances follow GPS port order, so GPS_n_CONFIG, GPSn_TYPE and the n-th lever arm name the same
    # receiver. Receivers on other ports get no parameters because their instance number is board-specific.
    for group in receivers.values():
        for index, row in enumerate(sorted(group, key=lambda r: GNSS_SLOTS.index(r["port_label"])), 1):
            row["px4_params"], row["ardupilot_params"] = slot_params("gnss", row["port_label"], row["baud"], index)

    hosts = {}
    for p, bus in wired:
        hosts.setdefault(p["connected_to"], []).append((p, bus))
    for host_id, members in hosts.items():
        host = by_id[host_id]
        uris, addresses = {}, {}
        for p, bus in members:
            scheme, endpoint, _ = parse_binding(p["binding"])
            if bus == "i2c" and scheme == "i2c" and i2c_address(endpoint) is not None:
                addresses.setdefault(i2c_address(endpoint), []).append(p)
            elif p["binding"] and bus != "can":
                # CAN devices share one bus by design and are told apart by node ID.
                uris.setdefault(p["binding"], []).append(p)
        for uri, group in uris.items():
            if len(group) > 1:
                conflict("duplicate_endpoint", host_id, None, group,
                         f"{', '.join(p['part_id'] for p in group)} share {uri} on {host_id}.")
        for address, group in addresses.items():
            if len(group) > 1:
                conflict("i2c_address", host_id, "i2c", group,
                         f"{', '.join(p['part_id'] for p in group)} share I2C address 0x{address:02X} on {host_id}.")
        for label, group in slots.get(host_id, {}).items():
            if len(group) > 1:
                conflict("serial_port", host_id, "uart", group,
                         f"{', '.join(p['part_id'] for p in group)} share serial port {label} on {host_id}.")
        provided = definitions["part_defs"][host["kind"]]["ports_provided"]
        for bus in dict.fromkeys(b for _, b in members):
            group = [p for p, b in members if b == bus]
            limit = provided.get(bus, 0)
            if len(group) > limit:
                conflict("port_exhausted", host_id, bus, group[limit:],
                         f"{host_id} uses {len(group)} of {limit} {bus} ports.")
    return dict(allocations=rows, port_conflicts=conflicts)


def allocation_params(rig, stack, definitions):
    """Serial settings derived from conflict-free flight controller allocations."""
    params, owners = {}, {}
    for row in uart_allocations(rig, definitions)["allocations"]:
        if row["conflict"]:
            continue
        for key, value in row["px4_params" if stack == "px4" else "ardupilot_params"].items():
            params[key] = value
            owners[key] = row["part_id"]
    return params, owners


def gnss_instances(rig, definitions):
    """GNSS instance number per receiver on a flight controller GPS port."""
    out = {}
    for row in uart_allocations(rig, definitions)["allocations"]:
        for key in row["px4_params"]:
            match = re.fullmatch(r"GPS_([12])_CONFIG", key)
            if match:
                out[row["part_id"]] = int(match.group(1))
    return out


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
    controller = next((p for p in parts if is_fc_kind(p["kind"])), None)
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
    instances = gnss_instances(rig, definitions)
    receivers = sorted((p for p in parts if is_gnss_kind(p["kind"])),
                       key=lambda p: instances.get(p["part_id"], len(GNSS_SLOTS) + 1))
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


PX4_INT_KEYS = frozenset({"SENS_BOARD_ROT", "GF_ACTION", "SYS_AUTOSTART", "EKF2_GPS_CTRL"})


def px4_type(key):
    """MAVLink parameter type column: 6 for integer enum or config keys, 9 for float keys."""
    return 6 if key in PX4_INT_KEYS or key.endswith(("_CONFIG", "_BAUD", "_DRIVER")) else 9


def display(value):
    if value is None:
        return None
    if isinstance(value, int) or float(value).is_integer():
        return str(int(value))
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def export_rig_config(rig, target="ardupilot", *, asset_catalog=None, baseline_param_text=None, prev_rig=None):
    stem = f"{rig['chassis']}-rev{rig.get('revision_num', 1)}"
    params = {}
    limitations = []
    definitions = asset_catalog if asset_catalog is not None else catalog()
    if target in ("px4_patch", "ardupilot_patch"):
        return export_qgc_patch(rig, target.removesuffix("_patch"), baseline_param_text=baseline_param_text,
                                prev_rig=prev_rig, asset_catalog=definitions)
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


def target_parameters(rig, stack, definitions):
    """Rig-derived values a safe patch may write, with the part that owns each value."""
    params, owners = fc_parameters(rig, stack, definitions)
    for key in unsupported_limits(rig, params):
        del params[key]
    # GNSS driver types come only from receivers wired to the flight controller.
    for key in [k for k in params if re.fullmatch(r"GPS[12]_TYPE", k)]:
        del params[key]
    serial, serial_owners = allocation_params(rig, stack, definitions)
    for key, value in serial.items():
        params.setdefault(key, value)
        owners.setdefault(key, serial_owners[key])
    return {k: v for k, v in params.items() if not protected(k)}, owners


def meaning(key):
    axis = dict(X="X forward", Y="Y right", Z="Z down").get(key[-1])
    if key in ("SENS_BOARD_ROT", "AHRS_ORIENTATION"):
        return "Board orientation in FRD body frame"
    if "_POS" in key and axis and key[-2] == "_":
        sensor = dict(EKF2_IMU="IMU", INS="IMU", EKF2_GPS="GNSS", GPS="GNSS", EKF2_OF="Optical flow",
                      FLOW="Optical flow", RNGFND1="Rangefinder", VISO="Visual odometry", PRX1="Proximity LiDAR",
                      MNT1="Gimbal mount")
        prefix = key.split("_POS")[0]
        return f"{sensor.get(prefix, prefix)} lever arm {axis} (FRD, m)"
    table = dict(GF_ACTION="Geofence breach action", FENCE_ENABLE="Geofence enable",
                 GF_MAX_VER_DIST="Geofence ceiling (m)", FENCE_ALT_MAX="Geofence ceiling (m)",
                 GF_MAX_HOR_DIST="Geofence horizontal radius (m)", FENCE_RADIUS="Geofence horizontal radius (m)",
                 FRAME_CLASS="Frame class", Q_ENABLE="QuadPlane VTOL enable", SYS_AUTOSTART="Airframe selection",
                 EKF2_GPS_CTRL="GNSS fusion control")
    if key in table:
        return table[key]
    if re.fullmatch(r"GPS_[12]_CONFIG", key):
        return f"GNSS {key[4]} serial port"
    if re.fullmatch(r"GPS[12]_TYPE", key):
        return f"GNSS {key[3]} driver type"
    if re.fullmatch(r"SERIAL[0-9]_PROTOCOL", key):
        return f"SERIAL{key[6]} protocol (5 = GNSS, 9 = rangefinder, 11 = proximity)"
    if re.fullmatch(r"SERIAL[0-9]_BAUD", key):
        return f"SERIAL{key[6]} baud rate (kbps code)"
    if key.startswith("SER_") and key.endswith("_BAUD"):
        return "Serial port baud rate (bps)"
    return "Rig-derived parameter"


def same_value(key, old, new):
    if old is None:
        return False
    # PX4 GNSS baud 0 means auto-detect, which already accepts the rig's rate.
    if old == 0 and key.startswith("SER_GPS") and key.endswith("_BAUD"):
        return True
    return math.isclose(float(old), float(new), rel_tol=0, abs_tol=1e-5)


def patch_rows(rig, stack, definitions, baseline=None, baseline_kind=None):
    """Diff rows for one stack. A missing baseline yields the geometric, bus and fence subset."""
    target, owners = target_parameters(rig, stack, definitions)
    rows = []
    for key, new in target.items():
        old = None if baseline is None else baseline.get(key)
        if key in AIRFRAME_KEYS and old is None:
            continue
        if old is not None and keeps_heading_type(rig, key, owners.get(key), old):
            # Keep the backup's moving-baseline driver instead of resetting the heading receiver to auto (1).
            new = old
        if baseline is None:
            old_display = "stock / rev-base"
        elif old is None:
            old_display = "not in backup" if baseline_kind == "backup" else "not set"
        else:
            old_display = display(old)
        rows.append(dict(stack=stack, parameter=key, old_value=old, old_display=old_display, new_value=new,
                         new_display=display(new), changed=not same_value(key, old, new), part_id=owners.get(key),
                         meaning=meaning(key), reboot_required=reboot_required(key)))
    return rows


def patch_content(rig, stack, rows, baseline_note, limitations=()):
    changed = [r for r in rows if r["changed"]]
    reboot = [r["parameter"] for r in changed if r["reboot_required"]]
    if stack == "px4":
        title = "# Musubi Studio Safe QGC Parameter Patch (PX4)"
        load = "# Load in QGroundControl: Vehicle Setup -> Parameters -> Tools -> Load from file."
    else:
        title = "# Musubi Studio Safe Parameter Patch (ArduPilot)"
        load = "# Load in Mission Planner (Config -> Full Parameter List -> Load from file) or QGroundControl."
    lines = [title, f"# Rig {rig['rig_id']} rev {rig.get('revision_num', 1)} ({rig['chassis']})",
             "# FRD body frame (+X forward, +Y right, +Z down)", f"# Baseline: {baseline_note}",
             "# Preserved, never written: calibration (CAL_*, COMPASS_OFS*, INS_ACCOFFS*, INS_GYROFFS*), "
             "RC*, PID (MC_*, ATC_*, MOT_*)", load,
             "# Review every line. Musubi writes this file only; it sends nothing to the vehicle (egress=0).",
             *(f"# {item}" for item in limitations)]
    lines.extend(f"# [DIFF] {r['parameter']}: {r['old_display']} -> {r['new_display']}" for r in changed)
    lines.extend(f"# [REBOOT REQUIRED] {key}" for key in reboot)
    if not changed:
        lines.append("# No parameter changes against the baseline.")
    if stack == "px4":
        lines.append("# Vehicle-Id Component-Id Name Value Type")
        for r in changed:
            kind = px4_type(r["parameter"])
            value = str(int(r["new_value"])) if kind == 6 else display(r["new_value"])
            lines.append(f"1\t1\t{r['parameter']}\t{value}\t{kind}")
    else:
        lines.extend(f"{r['parameter']},{r['new_display']}" for r in changed)
    return "\n".join(lines) + "\n"


def stack_patch(rig, stack, definitions, *, baseline_values=None, prev_rig=None):
    if baseline_values is not None:
        baseline, kind, note = baseline_values, "backup", "saved parameter backup"
    elif prev_rig is not None:
        baseline = dict(fc_parameters(prev_rig, stack, definitions)[0])
        baseline.update(allocation_params(prev_rig, stack, definitions)[0])
        kind, note = "rig", f"Rev {prev_rig.get('revision_num', 1)} rig {prev_rig['rig_id']}"
    else:
        baseline, kind, note = None, None, "stock / rev-base (rig-derived geometry, bus and fence subset)"
    rows = patch_rows(rig, stack, definitions, baseline, kind)
    limits = unsupported_limits(rig, fc_parameters(rig, stack, definitions)[0])
    limitations = [f"{key} cannot express this cage with a positive home distance." for key in limits]
    changed = [r for r in rows if r["changed"]]
    reboot = [r["parameter"] for r in changed if r["reboot_required"]]
    return dict(rows=rows, content=patch_content(rig, stack, rows, note, limitations), limitations=limitations,
                parameters={r["parameter"]: r["new_value"] for r in changed}, reboot_params=reboot)


def export_qgc_patch(rig, stack="px4", *, baseline_param_text=None, prev_rig=None, asset_catalog=None):
    """A diff-only parameter file that preserves calibration, RC and tuned gains."""
    if stack not in ("px4", "ardupilot"):
        raise ValueError("unsupported patch stack")
    definitions = asset_catalog if asset_catalog is not None else catalog()
    values = None
    if baseline_param_text is not None:
        values, detected, _ = read_params(baseline_param_text)
        if detected != stack:
            raise ValueError(f"baseline parameters come from {detected}, expected {stack}")
    patch = stack_patch(rig, stack, definitions, baseline_values=values, prev_rig=prev_rig)
    stem = f"{rig['chassis']}-rev{rig.get('revision_num', 1)}"
    filename = stem + ("-qgc-diff.params" if stack == "px4" else "-mp-diff.param")
    return dict(schema="musubi.studio.rig-export/1", target=stack + "_patch", rig_id=rig["rig_id"],
                revision_num=rig.get("revision_num", 1), filename=filename,
                frame_convention="FRD (+X forward, +Y right, +Z down)", parameters=patch["parameters"],
                content=patch["content"], limitations=patch["limitations"], rows=patch["rows"],
                reboot_params=patch["reboot_params"])


FORWARDING_GUIDE = dict(
    mode="read_only_co_observation", egress_bytes=0,
    qgc_primary_links=["USB CDC", "SiK Radio", "UDP 14550"], qgc_forwarding_target="127.0.0.1:14445",
    bridge_command="PYTHONPATH=python python3 -m musubi_bridges.cli mavlink-udp --qgc-forwarding "
                   "--node-unix /tmp/musubi-node.sock",
    studio_command="PYTHONPATH=python python3 -m musubi_bench.cli --node /tmp/musubi-node.sock",
    steps=["Keep QGroundControl connected as primary GCS (USB, SiK telemetry, or UDP 14550).",
           "Enable QGC Application Settings -> MAVLink -> MAVLink Forwarding to 127.0.0.1:14445.",
           "Start musubi-bridge with --qgc-forwarding for strictly read-only co-observation (egress=0)."])
PROPS_OFF_ATTITUDE = dict(
    frame_note="Bench attitude & heading check with propellers removed.",
    checks=[dict(id="pitch_sign", pose="Nose UP (+15 deg)", expected_frd="Pitch + (positive)",
                 expected_flu="Pitch + (nose up)"),
            dict(id="roll_sign", pose="Right wing DOWN (+15 deg)", expected_frd="Roll + (positive)",
                 expected_flu="Roll + (right bank)"),
            dict(id="heading_align", pose="Rotate nose North -> East (90 deg CW)",
                 expected_frd="NED yaw 0 deg -> +90 deg", expected_flu="ENU yaw +90 deg -> 0 deg")])


def build_qgc_diff(rig, *, asset_catalog=None, prev_rig=None, baseline_param_text=None, active_stack="px4"):
    """Both stacks' safe patches, UART allocation and the read-only QGC co-observation guide."""
    definitions = asset_catalog if asset_catalog is not None else catalog()
    backup, backup_stack = None, None
    if baseline_param_text is not None:
        backup, backup_stack, _ = read_params(baseline_param_text)
    allocation = uart_allocations(rig, definitions)
    stem = f"{rig['chassis']}-rev{rig.get('revision_num', 1)}"
    stacks = {}
    for stack, suffix in (("px4", "-qgc-diff.params"), ("ardupilot", "-mp-diff.param")):
        try:
            patch = stack_patch(rig, stack, definitions, baseline_values=backup if stack == backup_stack else None,
                                prev_rig=prev_rig)
            content, rows, error = patch["content"], patch["rows"], None
        except ValueError as exc:
            error = str(exc)
            content, rows = f"# Safe parameter patch unavailable: {error}\n", []
        changed = [r for r in rows if r["changed"]]
        reboot = [r["parameter"] for r in changed if r["reboot_required"]]
        stacks[stack] = dict(filename=stem + suffix, patch_content=content, rows=rows, reboot_required=bool(reboot),
                             reboot_count=len(reboot), changed_count=len(changed), error=error)
    active = active_stack if active_stack in stacks else "px4"
    reboot = [r["parameter"] for r in stacks[active]["rows"] if r["changed"] and r["reboot_required"]]
    return dict(schema="musubi.studio.qgc-diff/1", rig_id=rig["rig_id"], revision_num=rig.get("revision_num", 1),
                active_stack=active, reboot_required=bool(reboot), reboot_params=reboot,
                uart_allocations=allocation["allocations"], port_conflicts=allocation["port_conflicts"],
                rows=stacks[active]["rows"], stacks=stacks, forwarding_guide=deepcopy(FORWARDING_GUIDE),
                props_off_attitude_spec=deepcopy(PROPS_OFF_ATTITUDE))


def read_params(param_text):
    """Parse one stack's saved parameters: QGC tabular dumps or NAME,VALUE / NAME VALUE rows."""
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
        try:
            value = float(raw)
        except ValueError:
            raise ValueError(f"Invalid parameter at row {i}") from None
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", key) or not math.isfinite(value):
            raise ValueError(f"Invalid parameter at row {i}")
        key = re.sub(r"^GPS([12])_POS_([XYZ])$", r"GPS_POS\1_\2", key)
        if key in values and values[key] != value:
            raise ValueError(f"Conflicting values for {key}")
        values[key] = value
    px4 = any(k.startswith(("SENS_BOARD_", "EKF2_", "GF_", "SYS_AUTOSTART", "GPS_1_CONFIG", "GPS_2_CONFIG", "SER_GPS"))
              for k in values)
    ap = any(k.startswith(("AHRS_", "INS_POS", "GPS_POS", "FENCE_", "FRAME_CLASS", "Q_ENABLE")) for k in values)
    if px4 and ap:
        raise ValueError("expected parameters from one stack")
    return values, "px4" if px4 or (tabular and not ap) else "ardupilot", tabular


def drift_checks(rig, stack, definitions, values, expected):
    """Full-backup checks beyond the exported keys: airframe, GNSS ports and GNSS fusion."""
    parts = rig["parts"]
    controller = next((p for p in parts if is_fc_kind(p["kind"])), None)
    owner = controller["part_id"] if controller else None
    receivers = [p for p in parts if is_gnss_kind(p["kind"])]
    checks = []
    if stack == "px4" and "SYS_AUTOSTART" in values and rig["chassis"] in AIRFRAME_RANGES:
        lo, hi = AIRFRAME_RANGES[rig["chassis"]]
        value = values["SYS_AUTOSTART"]
        checks.append(("SYS_AUTOSTART", None, owner, "PARAM_AIRFRAME_MISMATCH", not lo <= value <= hi,
                       f"SYS_AUTOSTART is {value:g}, expected a {rig['chassis']} airframe in {lo}..{hi}.",
                       dict(expected_range=[lo, hi])))
    serial, owners = allocation_params(rig, stack, definitions)
    for key, wanted in serial.items():
        if key in expected or key not in values or key.endswith("_BAUD"):
            continue
        value = values[key]
        checks.append((key, wanted, owners[key], "PARAM_PORT_MISMATCH", value != wanted,
                       f"{key} is {value:g}, expected {wanted:g} for {owners[key]}.", {}))
    if stack == "px4" and "EKF2_GPS_CTRL" in values and receivers:
        value = values["EKF2_GPS_CTRL"]
        checks.append(("EKF2_GPS_CTRL", None, receivers[0]["part_id"], "PARAM_GPS_FUSION_MISMATCH", value == 0,
                       f"EKF2_GPS_CTRL is 0 (GNSS fusion disabled) while {len(receivers)} GNSS receiver(s) are mounted.",
                       {}))
    return checks


def audit_fc_params(rig, param_text, *, asset_catalog=None):
    values, stack, _ = read_params(param_text)
    definitions = asset_catalog if asset_catalog is not None else catalog()
    expected, owners = fc_parameters(rig, stack, definitions)
    checked = 0
    findings = []

    def finding(kind, key, wanted, value, detail, extra=None):
        findings.append(dict(kind=kind, part_id=owners.get(key), parameter=key, expected=wanted, actual=value,
                             severity="error", title=key + " mismatch", detail=detail,
                             fix_hint="Compare the saved configuration with the rig export.",
                             reboot_required=reboot_required(key), **(extra or {})))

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
            # A moving-baseline driver type is how a mounted dual-band heading receiver is enabled.
            if keeps_heading_type(rig, key, owners.get(key), value):
                continue
            kind = "PARAM_CONFIG_MISMATCH"
        elif key in ("FENCE_ENABLE", "GF_ACTION") and value != wanted:
            kind = "PARAM_FENCE_MISMATCH"
        elif (rig["safety_cage"]["enabled"] and key in
              ("FENCE_ALT_MAX", "FENCE_RADIUS", "GF_MAX_HOR_DIST", "GF_MAX_VER_DIST") and
              (value <= 0 or value > wanted + .5)):
            kind = "PARAM_FENCE_MISMATCH"
        else:
            continue
        finding(kind, key, wanted, value, detail)
    extended = drift_checks(rig, stack, definitions, values, expected)
    for key, wanted, owner, kind, failed, detail, extra in extended:
        owners.setdefault(key, owner)
        if failed:
            finding(kind, key, wanted, values[key], detail, extra)
    if not checked + len(extended):
        raise ValueError("No comparable rig parameters in input")
    return dict(passed=not findings, detected_stack=stack, checked_count=checked + len(extended),
                extended_checked_count=len(extended),
                complete=checked == len(expected) and not unsupported_limits(rig, expected), findings=findings)
