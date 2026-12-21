"""Offline ROS 2 URDF import: a kinematic tree of links and joints to a Studio rig.

Pure standard library and read-only (egress=0). The XML is refused before parsing when it carries a DTD or an
entity declaration, so entity-expansion and external-entity payloads never reach the parser. A
`<mesh filename=...>` is read only from inside `mesh_root`: `..` components, other URI schemes, absolute paths
outside the root and symlinks that resolve outside it are refused, and with no `mesh_root` no file is opened.

Every link is placed by composing the homogeneous SE(3) transforms (`origin xyz` and the URDF fixed-axis
roll-pitch-yaw) from the tree root, expressed in `base_link` when it exists. URDF bodies are FLU (+X forward,
+Y left, +Z up) like Studio; URDF positive pitch lowers +X while Studio positive pitch raises it, so a URDF
(roll, pitch, yaw) becomes Studio (roll, -pitch, yaw). The imported rig is an inferred starting point for a
person to check: it is normalized, run through the six-rule DRC, and its re-export through
`fc_params.export_rig_config(rig, "ros2_urdf")` is parsed back and compared joint by joint.
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import math
import os
from pathlib import Path, PurePosixPath
import re
from xml.etree import ElementTree as ET

from .catalog_loader import catalog, primitive_bounds, require, validate_manifest
from .drc import run_drc
from .fc_params import export_rig_config, is_fc_kind
from .mesh_import import MIN_HALF_M, PAD_M, analyze_triangles, load_mesh_triangles
from .spatial import normalize_rig, part

SCHEMA = "musubi.uxv.urdf-import/1"
MAX_URDF_BYTES = 8 * 1024 * 1024
MAX_PARTS = 128
FORBIDDEN = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)", re.IGNORECASE)
XACRO = re.compile(r"xacro", re.IGNORECASE)
JOINT_TYPES = ("fixed", "revolute", "continuous", "prismatic", "floating", "planar")
PART_ID = re.compile(r"[^a-zA-Z0-9_-]+")
# Rotations within this many degrees of a whole degree are snapped to it (URDF files often round pi/2 to 1.5708).
SNAP_DEG = .01
# Geometry that differs from the catalog part by more than this fraction on any axis gets a custom definition.
SIZE_TOLERANCE = .25
ROUND_TRIP_M, ROUND_TRIP_DEG = 1e-6, 1e-4
CHASSIS_CHOICES = ("quadrotor", "hexacopter", "vtol", "ugv", "ugv_tracked", "ugv_ackermann", "ugv_quadruped", "usv",
                   "rov", "auv_torpedo", "cubesat_6u_leo")
I2C_ADDRESSES = (0x1E, 0x0C, 0x29, 0x42, 0x62, 0x76, 0x50, 0x68, 0x40, 0x48)


# ------------------------------------------------------------------------------------------- XML reading

def read_urdf(source):
    """(URDF text, source name) from text, bytes or a file path; refuses DTD / entity declarations."""
    name = None
    if isinstance(source, (bytes, bytearray)):
        require(len(source) <= MAX_URDF_BYTES, "URDF exceeds 8 MiB")
        try:
            text = bytes(source).decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("URDF is not UTF-8 text") from None
    elif isinstance(source, str) and source.lstrip("\ufeff \t\r\n").startswith("<"):
        text = source
    else:
        require(isinstance(source, (str, Path)), "expected URDF text or a file path")
        path = Path(source)
        require(path.is_file(), "URDF file not found")
        require(path.stat().st_size <= MAX_URDF_BYTES, "URDF exceeds 8 MiB")
        try:
            text = path.read_bytes().decode("utf-8-sig")
        except UnicodeDecodeError:
            raise ValueError("URDF is not UTF-8 text") from None
        name = path.name
    require(len(text.encode("utf-8")) <= MAX_URDF_BYTES, "URDF exceeds 8 MiB")
    if FORBIDDEN.search(text):
        raise ValueError("DTD/entity declarations are forbidden")
    # A byte-order mark or blank lines before the XML declaration are not part of the document.
    return text.lstrip("\ufeff \t\r\n"), name


def parse_xml(text):
    if FORBIDDEN.search(text):
        raise ValueError("DTD/entity declarations are forbidden")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"malformed URDF XML ({exc})") from None
    require(root.tag == "robot", "expected a <robot> root element")
    for element in root.iter():
        require(not XACRO.search(element.tag) and not any(XACRO.search(k) for k in element.attrib),
                "xacro macros must be expanded to plain URDF before import")
    return root


def floats(text, count, what):
    values = (text or "").split()
    require(len(values) == count, f"{what} needs {count} numbers")
    try:
        out = [float(v) for v in values]
    except ValueError:
        raise ValueError(f"{what} needs {count} numbers") from None
    require(all(math.isfinite(v) for v in out), f"{what} must be finite")
    return out


def origin_of(element):
    node = element.find("origin") if element is not None else None
    if node is None:
        return [0., 0., 0.], [0., 0., 0.]
    xyz = floats(node.get("xyz", "0 0 0"), 3, "origin xyz")
    rpy = floats(node.get("rpy", "0 0 0"), 3, "origin rpy")
    return xyz, rpy


def geometry_of(element):
    """One geometry dict from a <visual> or <collision> element, or None."""
    geo = element.find("geometry")
    if geo is None:
        return None
    xyz, rpy = origin_of(element)
    for child in geo:
        if child.tag == "box":
            return dict(kind="box", size=floats(child.get("size"), 3, "box size"), xyz=xyz, rpy=rpy)
        if child.tag == "cylinder":
            radius = floats(child.get("radius"), 1, "cylinder radius")[0]
            length = floats(child.get("length"), 1, "cylinder length")[0]
            return dict(kind="cylinder", radius=radius, length=length, xyz=xyz, rpy=rpy)
        if child.tag == "sphere":
            return dict(kind="sphere", radius=floats(child.get("radius"), 1, "sphere radius")[0], xyz=xyz, rpy=rpy)
        if child.tag == "mesh":
            filename = child.get("filename")
            require(isinstance(filename, str) and filename.strip(), "mesh needs a filename")
            scale = floats(child.get("scale", "1 1 1"), 3, "mesh scale")
            return dict(kind="mesh", filename=filename.strip(), scale=scale, xyz=xyz, rpy=rpy)
    return None


def parse_tree(root):
    links, joints, children = {}, {}, {}
    for node in root.findall("link"):
        name = node.get("name")
        require(isinstance(name, str) and name.strip(), "every link needs a name")
        require(name not in links, f"duplicate link {name}")
        visuals = [g for g in (geometry_of(v) for v in node.findall("visual")) if g]
        collisions = [g for g in (geometry_of(c) for c in node.findall("collision")) if g]
        inertial = node.find("inertial")
        mass = None
        if inertial is not None and inertial.find("mass") is not None:
            mass = floats(inertial.find("mass").get("value"), 1, "inertial mass")[0]
            require(mass >= 0, "inertial mass must not be negative")
        tensor = node.find("inertial/inertia")
        inertia = None
        if tensor is not None:
            xx, xy, xz, yy, yz, zz = (
                floats(tensor.get(key), 1, f"{name} {key}")[0]
                for key in ("ixx", "ixy", "ixz", "iyy", "iyz", "izz")
            )
            inertia = [[xx, xy, xz], [xy, yy, yz], [xz, yz, zz]]
        links[name] = dict(name=name, visuals=visuals, collisions=collisions, mass_kg=mass,
                           inertia=inertia, inertial_origin=origin_of(inertial) if inertial is not None else None)
    require(links, "URDF has no links")
    for node in root.findall("joint"):
        name = node.get("name")
        require(isinstance(name, str) and name.strip(), "every joint needs a name")
        require(name not in joints, f"duplicate joint {name}")
        kind = node.get("type")
        require(kind in JOINT_TYPES, f"joint {name} has an unknown type")
        parent, child = node.find("parent"), node.find("child")
        require(parent is not None and child is not None, f"joint {name} needs a parent and a child")
        parent, child = parent.get("link"), child.get("link")
        require(parent in links and child in links, f"joint {name} names an undefined link")
        require(parent != child, f"joint {name} connects a link to itself")
        require(child not in children, f"link {child} has more than one parent joint")
        xyz, rpy = origin_of(node)
        axis_node, limit_node = node.find("axis"), node.find("limit")
        axis = floats(axis_node.get("xyz"), 3, f"{name} axis") if axis_node is not None else None
        limit = {key: floats(limit_node.get(key), 1, f"{name} {key}")[0]
                 for key in ("lower", "upper", "effort", "velocity")
                 if limit_node is not None and key in limit_node.attrib}
        joints[name] = dict(name=name, type=kind, parent=parent, child=child, xyz=xyz, rpy=rpy,
                            axis=axis, limit=limit)
        children[child] = name
    roots = [n for n in links if n not in children]
    require(len(roots) == 1, "URDF links must form a single tree (found roots: " + ", ".join(sorted(roots)[:6]) + ")")
    return links, joints, children, roots[0]


# ------------------------------------------------------------------------------------------ SE(3) algebra

def rotation(rpy):
    """URDF fixed-axis roll-pitch-yaw: R = Rz(yaw) Ry(pitch) Rx(roll)."""
    r, p, y = rpy
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return [[cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
            [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
            [-sp, cp * sr, cp * cr]]


def transform(xyz, rpy):
    rot = rotation(rpy)
    return [rot[0] + [xyz[0]], rot[1] + [xyz[1]], rot[2] + [xyz[2]], [0., 0., 0., 1.]]


def compose(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


def invert(t):
    rot = [[t[j][i] for j in range(3)] for i in range(3)]
    pos = [-sum(rot[i][k] * t[k][3] for k in range(3)) for i in range(3)]
    return [rot[0] + [pos[0]], rot[1] + [pos[1]], rot[2] + [pos[2]], [0., 0., 0., 1.]]


def apply(t, p):
    return tuple(t[i][0] * p[0] + t[i][1] * p[1] + t[i][2] * p[2] + t[i][3] for i in range(3))


def urdf_rpy(rot):
    """URDF (roll, pitch, yaw) radians of a rotation matrix, with the gimbal-lock branch."""
    sp = max(-1., min(1., -rot[2][0]))
    pitch = math.asin(sp)
    if abs(sp) > 1 - 1e-12:
        # Roll and yaw share one axis at +-90 degrees of pitch; keep yaw and fold everything into it.
        return 0., pitch, math.atan2(-rot[0][1], rot[1][1])
    return math.atan2(rot[2][1], rot[2][2]), pitch, math.atan2(rot[1][0], rot[0][0])


def snap(deg):
    nearest = round(deg)
    value = float(nearest) if abs(deg - nearest) <= SNAP_DEG else round(deg, 6)
    value = 180. if value == -180. else value
    return value + 0.


def studio_pose(t):
    """Studio mount (xyz meters, rpy degrees) of a homogeneous transform."""
    roll, pitch, yaw = (math.degrees(a) for a in urdf_rpy(t))
    raw = [roll, -pitch, yaw]
    return [round(t[i][3], 9) + 0. for i in range(3)], [snap(a) for a in raw], raw


def angle_between(a, b):
    trace = sum(a[i][k] * b[i][k] for i in range(3) for k in range(3))
    return math.degrees(math.acos(max(-1., min(1., (trace - 1) / 2))))


def studio_rotation(rpy_deg):
    roll, pitch, yaw = rpy_deg
    return rotation([math.radians(roll), -math.radians(pitch), math.radians(yaw)])


def link_transforms(joints, children, root):
    """Root-frame transform of every link (joint positions at zero, as URDF defines the joint frame)."""
    by_parent = {}
    for joint in joints.values():
        by_parent.setdefault(joint["parent"], []).append(joint)
    world = {root: transform([0, 0, 0], [0, 0, 0])}
    chains = {root: [root]}
    stack = [root]
    while stack:
        name = stack.pop()
        for joint in sorted(by_parent.get(name, []), key=lambda j: j["name"]):
            child = joint["child"]
            world[child] = compose(world[name], transform(joint["xyz"], joint["rpy"]))
            chains[child] = chains[name] + [child]
            stack.append(child)
    return world, chains


# ------------------------------------------------------------------------------------- classification

def tokens(*names):
    found = []
    for name in names:
        if name:
            text = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", str(name)).lower()
            found.extend(re.findall(r"[a-z]+|[0-9]+", text))
    return found


ROTOR, WHEEL, TRACK, LEG = {"rotor", "prop", "propeller", "props"}, {"wheel", "caster", "tire", "tyre"}, \
    {"track", "tracks", "tread", "crawler", "flipper", "sprocket"}, {"leg", "hip", "knee", "thigh", "calf", "shank",
                                                                     "foot", "paw", "shin"}
THRUSTER, WING, STEER = {"thruster", "thrusters"}, {"wing", "aileron", "elevator", "pusher", "elevon"}, \
    {"steer", "steering", "knuckle"}
ACTUATOR = ROTOR | WHEEL | TRACK | LEG | THRUSTER | {"motor", "rudder", "flap", "fin", "fins", "servo", "arm"}
# Catalog equipment whose names mention a moving member or propulsion device.
ACTUATOR_PARTS = ("hall_thruster_xenon_compact", "ugv_wheel_encoder_pair", "esc_4in1_60a", "pwm_servo_rail", "ugv_motor_driver_can",
                  "reaction_wheel_3axis")
NAME_HINTS = (
    ("quadrotor", {"quad", "quadrotor", "quadcopter", "x4", "iris", "multirotor", "drone"}),
    ("hexacopter", {"hex", "hexa", "hexacopter", "hexarotor", "octo", "octocopter", "x6", "x8"}),
    ("vtol", {"vtol", "quadplane", "tailsitter", "tiltrotor"}),
    ("ugv_ackermann", {"ackermann", "car", "carlike"}),
    ("ugv_tracked", {"tracked", "tank", "crawler"}),
    ("ugv_quadruped", {"quadruped", "dog"}),
    ("ugv", {"rover", "ugv", "amr", "husky", "diffdrive", "skid"}),
    ("usv", {"boat", "usv", "asv", "vessel", "ship", "hull", "kayak", "catamaran", "surface"}),
    ("rov", {"rov", "subsea", "underwater"}),
    ("auv_torpedo", {"auv", "torpedo", "glider"}),
)


def infer_chassis(robot, links, joints, world, definitions):
    """Best built-in chassis from names and geometry, with the evidence that decided it."""
    scores = {c: 0. for c in CHASSIS_CHOICES}
    evidence = []
    robot_tokens = set(tokens(robot))
    every = [set(tokens(n)) for n in links] + [set(tokens(n)) for n in joints]
    for chassis, words in NAME_HINTS:
        hit = sorted(robot_tokens & words)
        if hit:
            scores[chassis] += 4
            evidence.append(f"robot name mentions {', '.join(hit)} -> {chassis}")
        named = sum(bool(t & words) for t in every)
        if named:
            scores[chassis] += min(named, 3)

    def count(words):
        return sum(bool(set(tokens(n)) & words) for n in links)

    space_terms = ("cubesat", "satellite", "spacecraft", "reaction_wheel", "magnetorquer",
                   "mtq", "star_tracker", "solar_panel", "sband")
    names = ["_" + "_".join(tokens(n)) + "_" for n in (robot, *links, *joints)]
    hits = [term for term in space_terms if any("_" + term + "_" in n for n in names)]
    if hits:
        scores["cubesat_6u_leo"] += 6 + len(hits)
        evidence.append(f"Space components: {', '.join(hits)} -> cubesat_6u_leo")

    # Count each chain at its first leg segment, even through unnamed intermediate frames.
    parents = {j["child"]: j["parent"] for j in joints.values()}
    segments = {n for n in links if set(tokens(n)) & LEG}
    roots = set()
    for segment in segments:
        ancestor = parents.get(segment)
        while ancestor is not None and ancestor not in segments:
            ancestor = parents.get(ancestor)
        if ancestor is None:
            # Flat exports may attach both left_hip and left_knee to the base.
            prefix = tuple(w for w in tokens(segment) if w not in LEG and w != "link")
            roots.add(prefix or (segment,))
    legs = len(roots)
    rotors, tracks = count(ROTOR), count(TRACK)
    wheels = sum(bool(set(tokens(n)) & WHEEL) and "reaction" not in tokens(n) for n in links)
    thrusters, wings, steer = count(THRUSTER), count(WING), sum(bool(set(tokens(n)) & STEER) for n in joints)
    if rotors:
        evidence.append(f"{rotors} rotor/propeller link(s)")
        scores["hexacopter" if rotors >= 6 else "quadrotor"] += 5
        if wings:
            scores["vtol"] += 7
            evidence.append(f"{wings} wing/control-surface link(s) with rotors -> vtol")
    if wheels:
        evidence.append(f"{wheels} wheel link(s)")
        scores["ugv_ackermann" if steer else "ugv"] += 5
        if steer:
            evidence.append(f"{steer} steering joint(s) -> ugv_ackermann")
    if tracks:
        scores["ugv_tracked"] += 6
        evidence.append(f"{tracks} track link(s) -> ugv_tracked")
    if 0 < legs < 4:
        scores["ugv"] += 2
        evidence.append(f"{legs} independent leg chain(s); generic ground approximation")
    if legs >= 4:
        scores["ugv_quadruped"] += 6
        evidence.append(f"{legs} independent leg chain(s) -> ugv_quadruped")
    if thrusters:
        evidence.append(f"{thrusters} thruster link(s)")
        positions = [world[n][i][3] for n in links if set(tokens(n)) & THRUSTER for i in (0, 1)]
        spread = max(positions) - min(positions) if positions else 0.
        scores["rov" if thrusters >= 3 else "auv_torpedo"] += 5
        if thrusters < 3 or (wings and thrusters <= 2):
            evidence.append("one or two thrusters -> torpedo AUV")
        elif spread:
            evidence.append(f"thrusters spread {spread:.2f} m -> ROV")
    best = max(CHASSIS_CHOICES, key=lambda c: (scores[c], -CHASSIS_CHOICES.index(c)))
    if scores[best] <= 0:
        best = "quadrotor"
        evidence.append("no domain evidence in names or geometry; defaulted to quadrotor")
    return dict(chassis=best, domain=definitions["chassis_defs"][best]["domain"], evidence=evidence,
                scores={k: v for k, v in scores.items() if v}, actuator_counts=dict(
                    rotors=rotors, wheels=wheels, tracks=tracks, legs=legs, thrusters=thrusters, wings=wings))


@lru_cache(maxsize=1)
def _catalog_names():
    """Resolve only unambiguous token sequences before applying family heuristics."""
    names = {}
    for slug in catalog()["part_defs"]:
        key = tuple(tokens(slug))
        names[key] = None if key in names else slug
    return names


def classify(words, domain, chassis):
    """The built-in part kind a link name describes, or None."""
    exact = _catalog_names().get(tuple(words))
    if exact:
        return exact
    w = set(words)
    water = domain in ("surface", "subsurface")
    if w & {"lidar", "velodyne", "ouster", "vlp", "hesai", "pointcloud"}:
        if w & {"360", "dome", "proximity", "prox"}:
            return "lidar_dome_360"
        if w & {"128", "64"}:
            return "lidar_3d_128ch"
        if w & {"2d", "safety"}:
            return "lidar_2d_safety_ugv"
        return "lidar_3d_16ch"
    if w & {"laser", "scan", "scanner", "hokuyo", "rplidar"} and not w & {"range", "rangefinder", "rng"}:
        return "lidar_2d_safety_ugv" if domain == "ground" else "lidar_dome_360"
    if w & {"proximity"}:
        return "lidar_dome_360"
    if w & {"dvl"} or (w & {"doppler"} and water):
        return "dvl_compact_rov" if chassis == "rov" else "dvl_janus_4beam"
    if w & {"usbl"}:
        return "usbl_transceiver_head" if domain == "surface" else "usbl_transponder"
    if w & {"multibeam", "mbes"}:
        return "echosounder_multibeam_bathymetry" if domain == "surface" else "sonar_imaging_multibeam"
    if w & {"sidescan", "sss"}:
        return "sonar_sidescan_transducer"
    if w & {"echosounder"} or (w & {"altimeter"} and water):
        return "echosounder_singlebeam"
    if w & {"sonar"}:
        return "sonar"
    if w & {"thermal", "flir", "gimbal"}:
        return "thermal_gimbal"
    if w & {"stereo", "vio", "zed"}:
        return "camera_stereo_vio"
    if w & {"camera", "cam", "rgb", "rgbd", "realsense", "webcam", "kinect"}:
        if domain == "subsurface":
            return "subsea_camera_hd_tilt"
        if w & {"nadir", "survey", "mapping"}:
            return "camera_rgb_nadir"
        return "camera_fpv_lowlat" if w & {"fpv"} else "camera"
    if w & {"depth", "pressure", "bar30", "bar100"}:
        return "depth_pressure_100bar" if w & {"100", "bar100"} else "depth_pressure_30bar"
    if w & {"gps", "gnss", "navsat", "rtk"}:
        if w & {"heading", "dual", "moving", "baseline"}:
            return "gnss_rtk_dualband"
        return "rtk_antenna" if w & {"rtk"} else "gnss"
    if w & {"mag", "compass", "magnetometer"}:
        return "compass_external_rm3100"
    if w & {"imu", "ahrs", "ins"}:
        return "ahrs_subsea_titanium" if domain == "subsurface" and w & {"ahrs"} else "imu"
    if {"rov", "navigator"} <= w or (w & {"navigator"} and domain == "subsurface"):
        return "rov_navigator_controller"
    if w & {"autopilot", "fmu", "pixhawk", "fc"} or {"flight", "controller"} <= w:
        return "rov_navigator_controller" if domain == "subsurface" else "flight_controller"
    if w & {"battery", "batt", "bat"}:
        if domain == "subsurface":
            return "battery_subsea_4s_tube"
        return "battery_ugv_48v_lifepo4" if domain == "ground" and chassis != "ugv" else "battery"
    if w & {"computer", "compute", "nuc", "jetson", "sbc", "companion", "orin", "pc"}:
        return "compute_subsea_bottle" if domain == "subsurface" else "compute_box"
    if w & {"flow", "px4flow"}:
        return "optical_flow"
    if w & {"rangefinder", "range", "rng", "tof", "altimeter"}:
        return "rangefinder_laser"
    if w & {"radar"}:
        return "ugv_ground_doppler_radar" if w & {"doppler"} else "radar_mmwave_77ghz_ugv"
    if w & {"modem"}:
        return "acoustic_modem_subsea" if domain == "subsurface" else "modem_lte_5g_dual"
    if w & {"lte", "cellular"}:
        return "modem_lte_5g_dual"
    if w & {"radio", "telemetry", "telem", "datalink"}:
        return "radio"
    if w & {"uwb"}:
        return "uwb_anchor_tag"
    if w & {"ais"}:
        return "ais_vhf_transceiver"
    if w & {"anemometer", "weather"}:
        return "weather_ultrasonic_anemometer"
    if w & {"ctd"}:
        return "ctd_conductivity_temp_depth"
    if w & {"encoder", "encoders"}:
        return "ugv_wheel_encoder_pair"
    if w & {"lumen", "led", "lamp", "light", "lights"}:
        return "subsea_led_lumen_pair"
    if w & {"esc"}:
        return "esc_4in1_60a"
    if w & {"gripper", "grabber", "claw"}:
        return "subsea_grabber_2jaw"
    if w & {"tether"}:
        return "tether_interface_rov"
    if w & {"airspeed", "pitot"}:
        return "airspeed_pitot_probe"
    if w & {"ultrasonic", "bumper"}:
        return "ultrasonic_bumper_ugv"
    if w & {"satcom", "iridium", "sbd"}:
        return "satcom_iridium_sbd"
    if w & {"elrs"} or ("rc" in w and w & {"rx", "receiver", "diversity"}):
        return "rc_elrs_diversity_rx"
    if "pdb" in w:
        return "can_pdb_hub"
    if "hall" in w:
        return "power_hall_sensor_200a"
    if {"servo", "rail"} <= w or "bec" in w:
        return "pwm_servo_rail"
    if {"motor", "driver"} <= w:
        return "ugv_motor_driver_can"
    if "ptp" in w or ("eth" in w and "switch" in w):
        return "eth_ptp_rugged_switch"
    if "fpga" in w:
        return "fpga_vision_bridge"
    if w & {"nvme", "recorder"}:
        return "nvme_mission_recorder"
    if "blackbox" in w or ("sd" in w and "logger" in w):
        return "blackbox_sd_logger"
    if "stm32" in w or {"sensor", "hub"} <= w:
        return "sensor_hub_stm32_can"
    if "mcu" in w:
        return "mcu_node"
    if "svp" in w or {"sound", "velocity"} <= w:
        return "svp_sound_velocity_probe"
    if w & {"turbidity", "fluorometer"}:
        return "turbidity_fluorometer_probe"
    if "optode" in w or {"dissolved", "oxygen"} <= w:
        return "do_dissolved_oxygen_optode"
    if {"reaction", "wheel"} <= w:
        return "reaction_wheel_3axis"
    if "magnetorquer" in w or "mtq" in w:
        return "magnetorquer_3axis"
    if {"star", "tracker"} <= w:
        return "star_tracker_baffled"
    if {"solar", "panel"} <= w:
        return "solar_panel_deployable_6u"
    if "sband" in w:
        return "sband_patch_transceiver"
    return None


# ------------------------------------------------------------------------------------------ mesh files

def resolve_mesh(filename, mesh_root):
    """A mesh path strictly inside mesh_root, or ValueError for traversal, schemes or escapes."""
    raw = filename.replace("\\", "/")
    scheme = re.match(r"^([a-zA-Z][a-zA-Z0-9+.-]*):", raw)
    if raw.startswith("package://"):
        rest = raw[len("package://"):]
        package, _, inner = rest.partition("/")
        require(package and inner and package not in (".", "..") and not inner.startswith("/"),
                "package:// mesh URI needs a package and a relative path")
        candidates = [PurePosixPath(package) / inner, PurePosixPath(inner)]
    elif raw.startswith("file://"):
        candidates = [PurePosixPath(raw[len("file://"):])]
    elif scheme and len(scheme.group(1)) > 1:
        raise ValueError(f"mesh URI scheme {scheme.group(1)}:// is refused (egress=0)")
    else:
        candidates = [PurePosixPath(raw)]
    for candidate in candidates:
        require(".." not in candidate.parts, "mesh path traversal ('..') is refused")
    if mesh_root is None:
        require(not any(c.is_absolute() for c in candidates), "absolute mesh path without mesh_root is refused")
        return None
    root = Path(mesh_root).resolve(strict=True)
    require(root.is_dir(), "mesh_root must be a directory")
    for candidate in candidates:
        if candidate.is_absolute():
            target = Path(os.path.normpath(str(candidate)))
            require(target.resolve().is_relative_to(root), "absolute mesh path outside mesh_root is refused")
        else:
            target = root.joinpath(*candidate.parts)
        resolved = target.resolve()
        require(resolved.is_relative_to(root), "mesh path escapes mesh_root (symlink or absolute path)")
        if resolved.is_file():
            return resolved
    return False


def relative_name(path, mesh_root):
    return path.relative_to(Path(mesh_root).resolve()).as_posix()


# --------------------------------------------------------------------------------- geometry to Studio

def geometry_primitives(geo, material="shell"):
    """Studio primitives (link frame) for one URDF geometry."""
    pos = [round(v, 7) + 0. for v in geo["xyz"]]
    _, rpy, _ = studio_pose(transform(geo["xyz"], geo["rpy"]))
    if geo["kind"] == "box":
        row = dict(op="box", pos_m=pos, size_m=[abs(v) for v in geo["size"]], material=material)
        if any(rpy):
            row["rpy_deg"] = rpy
        return [row]
    if geo["kind"] == "cylinder":
        row = dict(op="cyl", pos_m=pos, radius_m=abs(geo["radius"]), height_m=abs(geo["length"]), material=material)
        if any(rpy):
            row["rpy_deg"] = rpy
        return [row]
    if geo["kind"] == "sphere":
        return [dict(op="sphere", pos_m=pos, radius_m=abs(geo["radius"]), material=material)]
    return []


def mesh_analysis(geo, path, mesh_root):
    """Analysis of a mesh after its URDF scale and visual origin, with primitives in the link frame."""
    tris, fmt, _, notes = load_mesh_triangles(path, scale=tuple(geo["scale"]))
    t = transform(geo["xyz"], geo["rpy"])
    tris = [tuple(apply(t, p) for p in tri) for tri in tris]
    report = analyze_triangles(tris, fmt=fmt, source_name=relative_name(path, mesh_root), notes=notes)
    center = report["center_xyz_m"]
    prims = []
    for p in report["primitives"]:
        row = dict(p)
        row["pos_m"] = [round(a + b, 7) + 0. for a, b in zip(p["pos_m"], center)]
        prims.append(row)
    return report, prims


def symmetric_half(prims):
    lo = [min(primitive_bounds(p)[0][k] for p in prims) for k in range(3)]
    hi = [max(primitive_bounds(p)[1][k] for p in prims) for k in range(3)]
    return [max(math.ceil(max(abs(a), abs(b)) * 1e6) / 1e6 + PAD_M, MIN_HALF_M) for a, b in zip(lo, hi)]


def custom_slug(name, kind, taken):
    """`<family>_urdf_<link>[_360]`: the base kind's family prefix (and a 360-degree suffix) survive, so the DRC and
    the parameter tools still recognize a custom GNSS mast, flight controller, IMU, battery or 360 scanner."""
    family = "fc" if kind == "flight_controller" else kind[:20].rstrip("_")
    suffix = "_360" if kind.endswith("_360") else ""
    room = 41 - len(family) - len("_urdf_") - len(suffix) - 3
    tag = re.sub(r"[^a-z0-9]+", "_", name.lower()).strip("_")[:room].strip("_") or "link"
    base = f"{family}_urdf_{tag}"
    slug, n = base + suffix, 2
    while slug in taken:
        slug = f"{base}_{n}{suffix}"
        n += 1
    taken.add(slug)
    return slug


def custom_definition(slug, link_name, kind, definitions, prims, mass_g, mesh_report):
    base = definitions["part_defs"][kind]
    what = f"{mesh_report['format_label']} mesh" if mesh_report else "URDF primitive geometry"
    manifest = dict(schema="musubi.uxv.part/1", slug=slug, label=f"URDF {link_name}"[:200],
                    description=f"Imported from URDF link {link_name} ({what}), based on the {kind} catalog part.",
                    category=base["category"], mass_g=round(mass_g, 3), power_w=base["power_w"],
                    capacity_wh=base["capacity_wh"], bus_kind=base["bus_kind"],
                    ports_provided=deepcopy(base["ports_provided"]), half_extents_m=symmetric_half(prims),
                    requires_wiring=base["requires_wiring"], sensor_volume=deepcopy(base["sensor_volume"]),
                    datum_hint=base["datum_hint"], primitives=prims)
    return validate_manifest(manifest, "part", slug)


def merged_catalog(custom_catalog=None, base=None):
    """The built-in (or given) catalog plus the custom part definitions of an import."""
    definitions = deepcopy(base if base is not None else catalog())
    for slug, manifest in ((custom_catalog or {}).get("parts") or {}).items():
        definitions["part_defs"][slug] = deepcopy(manifest)
        if slug not in definitions["parts"]:
            definitions["parts"].append(slug)
    return definitions


# ------------------------------------------------------------------------------------------------ wiring

def wire(parts, definitions, notes):
    """Connect sensors to a flight controller or companion computer that provides their bus."""
    hosts = [p for p in parts if is_fc_kind(p["kind"]) or p["kind"].startswith("compute")]
    used = {h["part_id"]: {} for h in hosts}
    gnss_slots, i2c = iter(("gps1", "gps2")), iter(I2C_ADDRESSES)
    for p in parts:
        spec = definitions["part_defs"][p["kind"]]
        if p in hosts or not spec["requires_wiring"]:
            if p["kind"].startswith("battery") and hosts:
                p.update(connected_to=hosts[0]["part_id"], binding="power://main")
            continue
        bus = spec["bus_kind"] or "uart"
        ordered = sorted(hosts, key=lambda h: (not is_fc_kind(h["kind"])) if bus in ("uart", "i2c", "spi", "can")
                         else is_fc_kind(h["kind"]))
        host = next((h for h in ordered if used[h["part_id"]].get(bus, 0)
                     < definitions["part_defs"][h["kind"]]["ports_provided"].get(bus, 0)), None)
        if host is None:
            notes.append(f"{p['part_id']}: no mounted host provides a free {bus} port; left unwired.")
            continue
        used[host["part_id"]][bus] = used[host["part_id"]].get(bus, 0) + 1
        if bus == "uart":
            slot = next(gnss_slots, None) if p["kind"].startswith(("gnss", "rtk")) else None
            binding = f"serial://{slot or p['part_id']}"
        elif bus == "i2c":
            binding = f"i2c://0x{next(i2c, 0x70):02x}"
        else:
            binding = f"{bus}://{p['part_id']}"
        p.update(connected_to=host["part_id"], binding=binding)


# ------------------------------------------------------------------------------------------ round trip

def round_trip(rig, definitions):
    """Export the rig as URDF, parse it back with the same reader and compare every mount transform."""
    export = export_rig_config(rig, "ros2_urdf", asset_catalog=definitions)
    links, joints, children, root = parse_tree(parse_xml(export["content"]))
    world, _ = link_transforms(joints, children, root)
    worst_m = worst_deg = 0.
    checked, missing = 0, []
    for p in rig["parts"]:
        name = p["part_id"]
        name = "part_" + name if name == "base_link" or name.startswith("part_") else name
        if name not in world:
            missing.append(p["part_id"])
            continue
        t = world[name]
        worst_m = max(worst_m, math.dist([t[i][3] for i in range(3)], p["mount_xyz_m"]))
        worst_deg = max(worst_deg, angle_between([row[:3] for row in t[:3]], studio_rotation(p["mount_rpy_deg"])))
        checked += 1
    root_link = ET.fromstring(export["content"]).find("link")
    mass = float(root_link.find("inertial").find("mass").get("value")) * 1000
    mass_ok = math.isclose(mass, rig["budget"]["total_mass_g"], rel_tol=1e-9, abs_tol=1e-6)
    passed = not missing and worst_m <= ROUND_TRIP_M and worst_deg <= ROUND_TRIP_DEG and mass_ok and root == "base_link"
    return dict(passed=passed, target="ros2_urdf", links_checked=checked, missing_links=missing,
                max_position_error_m=worst_m, max_rotation_error_deg=worst_deg,
                exported_mass_g=round(mass, 6), budget_mass_g=round(rig["budget"]["total_mass_g"], 6),
                exported_filename=export["filename"]), export["content"]


# ---------------------------------------------------------------------------------------------- import

def import_urdf(urdf_text_or_path, *, mesh_root: Path | None = None, chassis_override: str | None = None) -> dict:
    """Import a URDF into a normalized Studio rig, DRC report, custom catalog and round-trip check."""
    text, source_name = read_urdf(urdf_text_or_path)
    root_el = parse_xml(text)
    robot = root_el.get("name") or "urdf_robot"
    links, joints, children, root = parse_tree(root_el)
    world, chains = link_transforms(joints, children, root)
    frame_link = "base_link" if "base_link" in links else root
    to_frame = invert(world[frame_link])
    rel = {name: compose(to_frame, t) for name, t in world.items()}
    definitions = catalog()
    if chassis_override is not None:
        require(chassis_override in definitions["chassis_defs"], "unknown chassis_override")
        inference = dict(chassis=chassis_override, domain=definitions["chassis_defs"][chassis_override]["domain"],
                         evidence=["chassis_override"], scores={}, actuator_counts={})
    else:
        inference = infer_chassis(robot, links, joints, world, definitions)
    chassis, domain = inference["chassis"], inference["domain"]
    inference["overridden"] = chassis_override is not None
    notes, link_map, structural, actuators, frames = [], [], [], [], []
    custom, slugs, ids = {}, set(definitions["part_defs"]), set()
    parts, max_snap = [], 0.
    mapped_kind = {}
    order = sorted(links, key=lambda n: (len(chains[n]), chains[n]))
    for name in order:
        link = links[name]
        if name == frame_link or name in [c for c in chains[frame_link]]:
            continue
        parent = joints[children[name]]["parent"] if name in children else None
        joint_name = children.get(name)
        words = tokens(name)
        geometry = link["visuals"] or link["collisions"]
        mesh_words = [w for g in geometry if g["kind"] == "mesh"
                      for w in tokens(PurePosixPath(g["filename"].replace("\\", "/")).stem)]
        kind = classify(words, domain, chassis) or classify(words + mesh_words, domain, chassis)
        ancestor = next((mapped_kind[c] for c in reversed(chains[name][:-1]) if c in mapped_kind), None)
        bare = not geometry and link["mass_kg"] is None
        moving = set(words) & (ROTOR | WHEEL | TRACK | LEG | THRUSTER)
        if (kind is None and set(words) & ACTUATOR) or (moving and kind not in ACTUATOR_PARTS):
            actuators.append(name)
            continue
        if bare and (kind is None or kind == ancestor or set(words) & {"optical", "frame"}):
            if ancestor is not None:
                frames.append(dict(link=name, attached_to=next(c for c in reversed(chains[name][:-1])
                                                                if c in mapped_kind)))
            else:
                structural.append(dict(link=name, mass_g=None))
            continue
        if kind is None:
            mass = None if link["mass_kg"] is None else round(link["mass_kg"] * 1000, 3)
            structural.append(dict(link=name, mass_g=mass))
            if mass:
                notes.append(f"Structural link {name} ({mass:g} g) is not a catalog part and is not in the budget.")
            continue
        require(kind in definitions["part_defs"], f"catalog part {kind} is missing")
        xyz, rpy, raw = studio_pose(rel[name])
        max_snap = max(max_snap, max(abs(a - b) for a, b in zip(rpy, raw)))
        raw_pid = (name[len("part_"):] if joint_name == "mount_" + name
                   and (name == "part_base_link" or name.startswith("part_part_")) else name)
        pid = PART_ID.sub("_", raw_pid).strip("_-")[:90] or "link"
        if not re.match(r"[a-zA-Z0-9]", pid):
            pid = "l" + pid
        base_id, n = pid, 2
        while pid in ids:
            pid = f"{base_id}_{n}"
            n += 1
        ids.add(pid)
        mass_g = None if link["mass_kg"] is None else link["mass_kg"] * 1000
        source, mesh_info, slug = "catalog", None, None
        prims, mesh_report = [], None
        for geo in geometry:
            if geo["kind"] != "mesh":
                prims.extend(geometry_primitives(geo))
                continue
            path = resolve_mesh(geo["filename"], mesh_root)
            if path is None:
                notes.append(f"{name}: mesh {PurePosixPath(geo['filename']).name} not read (no mesh_root given); "
                             "catalog geometry used.")
                continue
            if path is False:
                notes.append(f"{name}: mesh {PurePosixPath(geo['filename']).name} not found under mesh_root; "
                             "catalog geometry used.")
                continue
            mesh_report, mesh_prims = mesh_analysis(geo, path, mesh_root)
            prims.extend(mesh_prims)
            mesh_info = dict(file=mesh_report["source_name"], format=mesh_report["format"],
                             triangle_count=mesh_report["triangle_count"], watertight=mesh_report["watertight"],
                             volume_m3=mesh_report["volume_m3"], mass_estimate_g=mesh_report["mass_g"])
        if prims:
            prims = prims[:96]
            half = symmetric_half(prims)
            spec_half = definitions["part_defs"][kind]["half_extents_m"]
            differs = any(abs(a - b) > SIZE_TOLERANCE * b for a, b in zip(half, spec_half))
            if mesh_report is not None or differs:
                slug = custom_slug(name, kind, slugs)
                weight = mass_g if mass_g is not None else (
                    mesh_report["mass_g"] if mesh_report is not None else definitions["part_defs"][kind]["mass_g"])
                custom[slug] = custom_definition(slug, name, kind, definitions, prims, weight, mesh_report)
                definitions["part_defs"][slug] = custom[slug]
                definitions["parts"].append(slug)
                source = "custom_mesh" if mesh_report is not None else "custom_geometry"
        overrides = {} if mass_g is None else dict(mass_g=round(mass_g, 3))
        parts.append(part(pid, slug or kind, xyz, rpy, label=name[:200], **overrides))
        mapped_kind[name] = kind
        link_map.append(dict(link=name, parent=parent, joint=joint_name, chain=chains[name], part_id=pid,
                             kind=slug or kind, catalog_kind=kind, source=source, mount_xyz_m=xyz, mount_rpy_deg=rpy,
                             mass_g=overrides.get("mass_g"), mesh=mesh_info))
    require(parts, "URDF has no link that maps to a sensor, avionics or power part")
    require(len(parts) <= MAX_PARTS, f"URDF maps to more than {MAX_PARTS} parts")
    wire(parts, definitions, notes)
    digest = sha256(text.encode("utf-8")).hexdigest()[:20]
    rig = normalize_rig(dict(rig_id=f"rig-urdf-{digest}", name=f"URDF · {robot}"[:200], chassis=chassis,
                             authored_by="urdf_import", updated_at_ms=0, safety_cage={}, parts=parts),
                        asset_catalog=definitions)
    drc = run_drc(rig, asset_catalog=definitions)
    check, exported = round_trip(rig, definitions)
    base_mass = links[frame_link]["mass_kg"]
    total_kg = sum(l["mass_kg"] or 0. for l in links.values())
    inertial = dict(base_link_mass_g=None if base_mass is None else round(base_mass * 1000, 3),
                    urdf_total_mass_g=round(total_kg * 1000, 3),
                    preserved_part_masses=sum(1 for row in link_map if row["mass_g"] is not None),
                    chassis_empty_mass_g=definitions["chassis_defs"][chassis]["empty_mass_g"],
                    rig_total_mass_g=round(rig["budget"]["total_mass_g"], 3))
    if max_snap > 1e-9:
        notes.append(f"Mount rotations within {SNAP_DEG}° of a whole degree were snapped (largest {max_snap:.6f}°).")
    empty = inertial["chassis_empty_mass_g"]
    if base_mass is not None and empty and abs(base_mass * 1000 - empty) > .25 * empty:
        notes.append(f"base_link inertial mass {base_mass * 1000:g} g differs from the {chassis} empty mass {empty:g} g "
                     "used by the budget; check the chassis choice.")
    if frame_link != root:
        notes.append(f"Mounts are expressed in base_link; the tree root is {root}.")
    movable = [j for j in joints.values() if j["type"] != "fixed"]
    loss = dict(
        preserved_features=dict(
            link_masses_kg={n: link["mass_kg"] for n, link in links.items() if link["mass_kg"] is not None},
            budgeted_links=[row["link"] for row in link_map if row["mass_g"] is not None],
            fixed_mounts=[j for j in joints.values() if j["type"] == "fixed"],
        ),
        approximated_features=dict(
            flattened_joints=movable, joint_configuration="q=0",
            link_inertias=[dict(link=n, inertia_kg_m2=link["inertia"], origin_xyz_rpy=link["inertial_origin"],
                                approximation="box" if n in mapped_kind or n == frame_link else "excluded_from_budget")
                           for n, link in links.items() if link["inertia"] is not None],
        ),
        dropped_DoF_count=sum({"floating": 6, "planar": 3}.get(j["type"], 1) for j in movable),
    )
    return dict(import_loss_report=loss, schema=SCHEMA, source_name=source_name, robot_name=robot, root_link=root, frame_link=frame_link,
                frame_convention="FLU (+X forward, +Y left, +Z up)", link_count=len(links), joint_count=len(joints),
                chassis=chassis, domain=domain, chassis_inference=inference, rig=rig, link_map=link_map,
                structural_links=structural, actuator_links=actuators, sensor_frames=frames,
                custom_catalog=dict(parts=custom), inertial=inertial, drc_report=drc, round_trip=check,
                exported_urdf=exported, notes=notes)
