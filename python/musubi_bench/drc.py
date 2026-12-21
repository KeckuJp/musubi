"""Headless UxV ERC/DRC: deterministic design-rule checks over one assembled rig.

The report is advisory evidence for a human. It reads the rig only and never approves a
parameter write, a reboot or a physical bench check on anyone's behalf.
"""

from copy import deepcopy
import math
import re

from .catalog_loader import catalog, rotation_rows
from .domain_regime import evaluate_8axis_regime
from .fc_params import BOARD_ROTATIONS, rotation_code, uart_allocations
from .spatial import inspect_mounts

SCHEMA = "musubi.uxv.drc/1"
CLI_COMMAND = "PYTHONPATH=python python3 -m musubi_bench.cli --drc --json"
RULES = (
    ("rotor_mount_clearance", "clearance", "Rotor & mount clearance"),
    ("mass_cog_thrust", "balance", "Mass, CoG & hover thrust margin"),
    ("bus_port_conflict", "ports", "UART / I2C / CAN port & address allocation"),
    ("frame_param_completeness", "fc_sync", "FLU <-> FRD transform & parameter completeness"),
    ("sensor_fov_occlusion", "occlusion", "GNSS sky cone & sensor FOV occlusion"),
    ("compass_magnetic_keepout", "emi_keepout", "Compass x high-current magnetic keep-out"),
)
OVERLAP_M = 1e-4
OVERLAP_ERROR_M = .003
SKY_HALF_ANGLE_DEG, SKY_RANGE_M = 65., .35
DOWN_RANGE_M, FORWARD_RANGE_M, FORWARD_MAX_HALF_DEG = .30, .35, 45.
OCCLUSION_FAIL_PCT = 15.
RAYS = 256
# 360-degree LiDAR horizon ring: RING_AZIMUTHS x RING_ELEVATIONS = RAYS rays across the scan band.
RING_RANGE_M, RING_ELEVATION_DEG = .45, (-10., 25.)
RING_AZIMUTHS, RING_ELEVATIONS = 32, 8
RING_MIN_FOV_DEG = 180.
KEEPOUT_MM, KEEPOUT_WARN_MM = 100., 125.
HIGH_CURRENT_W = 25.
# A mount or lever arm farther than max(span x 3, 2.5 m) from the body origin is not on the airframe.
SPAN_FACTOR, MIN_MOUNT_LIMIT_M = 3., 2.5
LEVER_KEY = re.compile(r"EKF2_(?:GPS|IMU|OF|RNG|EV)_POS_[XYZ]|SENS_GPS[01]_OFF[XYZ]|GPS_POS[12]_[XYZ]"
                       r"|GPS[12]_POS_[XYZ]|INS_POS[123]_[XYZ]|FLOW_POS_[XYZ]|RNGFND[1-9]_POS_[XYZ]|VISO_POS_[XYZ]")
ROTATION_KEYS = ("SENS_BOARD_ROT", "AHRS_ORIENTATION")
MODELED_ROTATIONS = frozenset(BOARD_ROTATIONS.values())
# Rotation enum values the controllers document (0..42 plus the custom slots); Studio models a subset.
DOCUMENTED_ROTATIONS = frozenset(range(43)) | {100, 101, 102}
UNIT_HINT = ("Re-enter the lever arm in meters (mm / 1000, cm / 100) and re-run the parameter audit before "
             "flight.")
# Hydrostatics (surface / subsurface): buoyant primitives displace 3x their volume weight, everything else 1x.
BUOYANT_MATERIALS = ("buoyancy_yellow", "hull", "shell")
BUOYANT_WEIGHT, DENSE_WEIGHT = 3., 1.
METACENTRIC_WARN_MM = 10.
SEAWATER_KG_M3, GRAVITY_MPS2 = 1025., 9.80665
TRIM_WARN_N, TRIM_ERROR_N = (-25., 40.), (-50., 60.)
# Open-air sensors that cannot be submerged unless fitted in a pressure housing.
OPEN_AIR_KINDS = ("optical_flow", "lidar_2d_safety_ugv", "gas_methane_laser_sensor")
OPEN_AIR_PREFIXES = ("airspeed_pitot",)
DEPTH_SLUG = re.compile(r"depth_pressure_([0-9]+)bar")
# Ground vehicles: static rollover threshold and wheel / track contact plane.
TIPOVER_ERROR_DEG, TIPOVER_WARN_DEG = 20., 26.
GROUND_TOLERANCE_M = 1e-4
# Electrical: 5 V logic rails, flight-controller BEC budget and CAN termination.
LOGIC_KINDS = ("flight_controller", "optical_flow", "rangefinder_laser")
LOGIC_PREFIXES = ("fc_", "gnss", "rtk_", "compass_", "imu", "uwb_", "rc_elrs")
LOGIC_RANGE_V, WIDE_RANGE_V = (4.5, 5.5), (4.5, 60.)
RAIL_VOLTS = re.compile(r"(?<![a-z0-9.])([0-9]+(?:\.[0-9]+)?)v([0-9])?(?![a-z0-9])")
VOLT_NUMBER = re.compile(r"[0-9]+(?:\.[0-9]+)?")
PACK_VOLTS = re.compile(r"([0-9]+(?:\.[0-9]+)?) V\b")
DATA_SCHEMES = ("uart", "serial", "i2c", "spi", "can", "usb")
BEC_BUSES = ("uart", "i2c", "can", "spi", "usb")
BEC_VOLTS, BEC_LIMIT_A, BEC_WARN_A = 5., 3., 2.2
BEC_HINT = "Insert a 5 V BEC / step-down regulator between the HV rail and the 5 V logic device."


# Catalog kinds are classified by family prefix so added catalog parts join the rules without code changes.
GNSS_KINDS = ("gnss", "rtk_antenna", "gnss_rtk_dualband")


def is_gnss_or_sky_sensor(part, definitions=None):
    """A GNSS antenna (or a surfaced USBL transponder) that needs an open upper sky cone."""
    kind = part["kind"]
    return kind in GNSS_KINDS or kind.startswith(("gnss_", "rtk_", "usbl_transponder"))


def is_external_compass(part, definitions=None):
    """A GNSS mast or stand-alone compass carrying the active external magnetometer."""
    kind = part["kind"]
    return kind in GNSS_KINDS or kind.startswith(("gnss_", "rtk_", "compass_"))


def is_fc_or_imu(part, definitions=None):
    """A flight controller, IMU, INS or AHRS board whose rotation and magnetometer the rules check."""
    kind = part["kind"]
    return kind in ("flight_controller", "fc_h7_redundant", "imu") or kind.startswith(
        ("fc_", "imu_", "ins_", "ahrs_", "rov_navigator"))


def is_360_scanner(part, definitions=None):
    """A 360-degree obstacle / proximity scanner (`proximity*` or `*_360` catalog families)."""
    kind = part["kind"]
    return kind.startswith("proximity") or kind.endswith("_360")


def r4(value):
    return round(value, 4) + 0.


def r1(value):
    return round(value, 1) + 0.


def spec(part, definitions):
    return definitions["part_defs"][part["kind"]]


def half_extents(part, definitions):
    """Axis-aligned half sizes of the mounted part after its roll, pitch and yaw."""
    half = spec(part, definitions)["half_extents_m"]
    rows = rotation_rows(part["mount_rpy_deg"])
    return [sum(abs(rows[i][j]) * half[j] for j in range(3)) for i in range(3)]


def aabb(part, definitions):
    ext = half_extents(part, definitions)
    return ([c - e for c, e in zip(part["mount_xyz_m"], ext)], [c + e for c, e in zip(part["mount_xyz_m"], ext)])


def rotate(rpy, vector):
    rows = rotation_rows(rpy)
    return [sum(rows[i][j] * vector[j] for j in range(3)) for i in range(3)]


def unit(vector):
    norm = math.sqrt(sum(v * v for v in vector)) or 1.
    return [v / norm for v in vector]


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def point_box_distance(point, box):
    lo, hi = box
    return math.dist(point, [min(h, max(l, p)) for p, l, h in zip(point, lo, hi)])


def ray_box(origin, direction, box, reach):
    """Entry distance of a ray into a box within reach, or None (slab method)."""
    near, far = 0., reach
    for o, d, lo, hi in zip(origin, direction, *box):
        if abs(d) < 1e-12:
            if o < lo or o > hi:
                return None
            continue
        a, b = (lo - o) / d, (hi - o) / d
        if a > b:
            a, b = b, a
        near, far = max(near, a), min(far, b)
        if near > far:
            return None
    return near if far > 1e-9 else None


def cone_rays(axis, half_angle_deg):
    """A fixed golden-angle bundle of equal solid-angle rays covering the cone, axis included."""
    axis = unit(axis)
    helper = [1., 0., 0.] if abs(axis[0]) < .9 else [0., 1., 0.]
    u = unit(cross(axis, helper))
    v = cross(axis, u)
    low = math.cos(math.radians(half_angle_deg))
    golden = math.pi * (3. - math.sqrt(5.))
    rays = []
    for k in range(RAYS):
        cos_t = 1. - (k + .5) / RAYS * (1. - low)
        sin_t = math.sqrt(max(0., 1. - cos_t * cos_t))
        c, s = math.cos(k * golden) * sin_t, math.sin(k * golden) * sin_t
        rays.append([cos_t * a + c * x + s * y for a, x, y in zip(axis, u, v)])
    return rays


def ring_rays(axis):
    """A fixed azimuth x elevation grid of rays around `axis` covering the 360-degree LiDAR scan band."""
    axis = unit(axis)
    helper = [1., 0., 0.] if abs(axis[0]) < .9 else [0., 1., 0.]
    u = unit(cross(axis, helper))
    v = cross(axis, u)
    low, high = RING_ELEVATION_DEG
    rays = []
    for j in range(RING_ELEVATIONS):
        elevation = math.radians(low + (high - low) * (j + .5) / RING_ELEVATIONS)
        up, out = math.sin(elevation), math.cos(elevation)
        for i in range(RING_AZIMUTHS):
            azimuth = 2. * math.pi * i / RING_AZIMUTHS
            c, s = math.cos(azimuth) * out, math.sin(azimuth) * out
            rays.append([up * a + c * x + s * y for a, x, y in zip(axis, u, v)])
    return rays


def violation(rule_id, code, severity, part_id, other, title, detail, hint, **metrics):
    return dict(rule_id=rule_id, code=code, severity=severity, part_id=part_id, interfering_part_id=other,
                title=title, detail=detail, fix_hint=hint, metrics=metrics)


def clearance_rule(rig, definitions, events):
    found = []
    parts = rig["parts"]
    for e in events:
        if e["kind"] == "ROTOR_INTERFERENCE":
            found.append(violation("rotor_mount_clearance", "DRC_ROTOR_STRIKE", "error", e["part_id"], None,
                                   "Rotor keep-out strike", f"{e['part_id']}: {e['detail']}", e["fix_hint"]))
    boxes = [(p, aabb(p, definitions)) for p in parts]
    for i, (a, box_a) in enumerate(boxes):
        for b, box_b in boxes[i + 1:]:
            depth = min(min(ha, hb) - max(la, lb) for la, ha, lb, hb in zip(box_a[0], box_a[1], box_b[0], box_b[1]))
            same = a["mount_xyz_m"] == b["mount_xyz_m"]
            if depth <= OVERLAP_M and not same:
                continue
            severity = "error" if same or depth >= OVERLAP_ERROR_M else "warn"
            mm = r1(max(depth, 0.) * 1000)
            found.append(violation("rotor_mount_clearance", "DRC_PART_OVERLAP", severity, a["part_id"], b["part_id"],
                                   f"Mounted parts overlap ({mm} mm)",
                                   f"{a['part_id']} and {b['part_id']} bounding boxes intersect by {mm} mm.",
                                   "Separate the two mounts or add a spacer so the bodies clear each other.",
                                   overlap_mm=mm))
    detail = "All mounted parts and support masts clear rotor keep-out zones."
    return found, detail, dict(rotor_strikes=sum(v["code"] == "DRC_ROTOR_STRIKE" for v in found),
                               overlap_count=sum(v["code"] == "DRC_PART_OVERLAP" for v in found))


def primitive_volume(prim):
    """(volume m^3, centre) of one catalog primitive; None for shapes that displace no modeled volume."""
    op = prim["op"]
    if op in ("box", "cyl", "sphere", "cone"):
        center = prim["pos_m"]
    if op == "box":
        size = prim["size_m"]
        volume = size[0] * size[1] * size[2]
    elif op == "cyl":
        volume = math.pi * prim["radius_m"] * prim["radius_m"] * prim["height_m"]
    elif op == "sphere":
        r = prim["radius_m"]
        volume = 4. / 3. * math.pi * r * r * r
    elif op == "cone":
        a, b = prim["r0_m"], prim["r1_m"]
        volume = math.pi * prim["height_m"] * (a * a + a * b + b * b) / 3.
    elif op == "rod":
        start, end = prim["from_m"], prim["to_m"]
        d = [end[i] - start[i] for i in range(3)]
        length = math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2])
        volume = math.pi * prim["radius_m"] * prim["radius_m"] * length
        center = [(start[i] + end[i]) / 2. for i in range(3)]
    else:
        return None
    return volume, center


def buoyancy_center(rig, chassis_def, definitions):
    """Center of buoyancy (FLU, m) and its source: explicit rig / chassis value, else the weighted centroid."""
    for source in (rig, chassis_def):
        explicit = source.get("buoyancy_center_xyz_m")
        if explicit is not None:
            return [float(v) for v in explicit], "explicit"
    scale = rig["chassis_span_m"] / chassis_def["default_span_m"]
    total, moment = 0., [0., 0., 0.]
    placed = [(prim, None) for prim in chassis_def.get("primitives") or ()]
    for p in rig["parts"]:
        placed.extend((prim, p) for prim in spec(p, definitions).get("primitives") or ())
    for prim, p in placed:
        shape = primitive_volume(prim)
        if shape is None:
            continue
        volume, center = shape
        weight = volume * (BUOYANT_WEIGHT if prim.get("material") in BUOYANT_MATERIALS else DENSE_WEIGHT)
        if p is None:
            weight = weight * scale * scale * scale
            point = [c * scale for c in center]
        else:
            rows = rotation_rows(p["mount_rpy_deg"])
            point = [rows[i][0] * center[0] + rows[i][1] * center[1] + rows[i][2] * center[2] + p["mount_xyz_m"][i]
                     for i in range(3)]
        total += weight
        for i in range(3):
            moment[i] += weight * point[i]
    if total <= 0.:
        return [0., 0., 0.], "derived"
    return [m / total for m in moment], "derived"


def target_depth(rig):
    """Mission depth (m, positive down) from the rig or the cage floor, else None."""
    explicit = rig.get("target_depth_m")
    if explicit is not None:
        return float(explicit)
    floor = rig["safety_cage"]["bounds_m"]["z"][0]
    return abs(float(floor)) + 0. if floor < 0 else None


def open_air_part(part):
    kind = part["kind"]
    return (kind in OPEN_AIR_KINDS or kind.startswith(OPEN_AIR_PREFIXES)) and part.get("enclosure") != "pressure_housing"


def part_max_depth(part, definitions):
    """Rated depth (m) of a mounted part: explicit, from a `depth_pressure_<N>bar` slug, 0 for open-air, or None."""
    for source in (part, spec(part, definitions)):
        rated = source.get("max_depth_m")
        if rated is not None:
            return float(rated)
    match = DEPTH_SLUG.search(part["kind"])
    if match:
        return int(match.group(1)) * 10.
    return 0. if open_air_part(part) else None


def hydrostatic_checks(rig, definitions, budget, chassis_def, metrics):
    found = []
    cb, source = buoyancy_center(rig, chassis_def, definitions)
    metrics.update(cb_xyz_m=[r4(v) for v in cb], cb_source=source)
    if chassis_def["domain"] != "subsurface":
        return found
    dz = r1((cb[2] - budget["cog_xyz_m"][2]) * 1000)
    metrics["metacentric_dz_mm"] = dz
    if dz < 0:
        found.append(violation("mass_cog_thrust", "DRC_BUOYANCY_INVERTED", "error", None, None,
                               "Center of buoyancy below center of gravity",
                               f"Center of buoyancy sits {-dz:g} mm below the center of gravity; the vehicle "
                               "rolls inverted when submerged.",
                               "Move dense parts (batteries, housings) lower or add buoyancy foam above the CoG.",
                               metacentric_dz_mm=dz))
    elif dz < METACENTRIC_WARN_MM and source == "explicit":
        # A derived centroid cannot see internal ballast, so only a stated CB is held to the righting margin.
        found.append(violation("mass_cog_thrust", "DRC_BUOYANCY_MARGIN_LOW", "warn", None, None,
                               "Low righting margin (CB - CG)",
                               f"Center of buoyancy is only {dz:g} mm above the center of gravity "
                               f"(margin {METACENTRIC_WARN_MM:g} mm).",
                               "Lower heavy parts or raise buoyancy to widen the CB - CG separation.",
                               metacentric_dz_mm=dz))
    net = rig.get("net_buoyancy_n")
    if net is None and rig.get("displaced_volume_l") is not None:
        net = (float(rig["displaced_volume_l"]) / 1000. * SEAWATER_KG_M3 * GRAVITY_MPS2
               - budget["total_mass_g"] / 1000. * GRAVITY_MPS2)
    if net is not None:
        net = r1(net)
        metrics["net_buoyancy_n"] = net
        low, high = TRIM_WARN_N
        if net < low or net > high:
            hard_low, hard_high = TRIM_ERROR_N
            severity = "error" if net < hard_low or net > hard_high else "warn"
            state = "sinks" if net < 0 else "floats"
            found.append(violation("mass_cog_thrust", "DRC_BUOYANCY_TRIM", severity, None, None,
                                   "Submerged buoyancy out of trim",
                                   f"Net buoyancy {net:g} N: the vehicle {state} outside the {low:g} to {high:g} N "
                                   "trim band the thrusters and ballast can hold.",
                                   "Add or remove trim weight / foam until net buoyancy is slightly positive.",
                                   net_buoyancy_n=net))
    depth = target_depth(rig)
    metrics["target_depth_m"] = depth
    for p in rig["parts"]:
        rated = part_max_depth(p, definitions)
        if rated is None:
            continue
        if rated == 0. and open_air_part(p):
            found.append(violation("mass_cog_thrust", "DRC_DEPTH_RATING_EXCEEDED", "error", p["part_id"], None,
                                   "Open-air sensor on a submerged hull",
                                   f"{p['part_id']} ({p['kind']}) is an unsealed open-air sensor mounted on the "
                                   f"submerged {rig['chassis']} hull.",
                                   "Remove the open-air sensor or fit a pressure-rated subsea equivalent.",
                                   target_depth_m=depth, rated_depth_m=rated))
        elif depth is not None and rated < depth:
            found.append(violation("mass_cog_thrust", "DRC_DEPTH_RATING_EXCEEDED", "error", p["part_id"], None,
                                   "Part depth rating exceeded",
                                   f"{p['part_id']} is rated to {rated:g} m but the mission reaches {depth:g} m.",
                                   "Fit a part rated below the mission depth or raise the cage floor.",
                                   target_depth_m=depth, rated_depth_m=rated))
    return found


def ground_checks(rig, definitions, budget, chassis_def, metrics):
    found = []
    bounds = chassis_def["bounds_m"]
    scale = rig["chassis_span_m"] / chassis_def["default_span_m"]
    ground_z = bounds[0][2]
    half_track = (bounds[1][1] - bounds[0][1]) / 2. * scale
    height = max(budget["cog_xyz_m"][2] - ground_z, .01)
    track_center_y = .5 * (bounds[0][1] + bounds[1][1]) * scale
    lateral_support_margin_m = half_track - abs(budget["cog_xyz_m"][1] - track_center_y)
    effective_ssf = lateral_support_margin_m / height
    ssf = round(effective_ssf, 3) + 0.
    tipover = r1(math.atan(effective_ssf) * (180. / math.pi))
    metrics.update(ssf=ssf, tipover_angle_deg=tipover, lateral_support_margin_m=lateral_support_margin_m)
    if tipover < TIPOVER_WARN_DEG:
        found.append(violation("mass_cog_thrust", "DRC_UGV_ROLLOVER_RISK",
                               "error" if tipover < TIPOVER_ERROR_DEG else "warn", None, None,
                               "Static rollover risk",
                               f"Static stability factor {ssf:g} gives a {tipover:g} deg tip-over angle "
                               f"(margin {TIPOVER_WARN_DEG:g} deg).",
                               "Lower heavy parts or widen the track to raise the tip-over angle.",
                               ssf=ssf, tipover_angle_deg=tipover))
    for p in rig["parts"]:
        bottom = aabb(p, definitions)[0][2]
        if bottom < ground_z - GROUND_TOLERANCE_M:
            mm = r1((ground_z - bottom) * 1000)
            found.append(violation("mass_cog_thrust", "DRC_GROUND_CLEARANCE", "error", p["part_id"], None,
                                   "Part below the ground contact plane",
                                   f"{p['part_id']} protrudes {mm:g} mm below the wheel / track ground contact plane.",
                                   "Raise the mount above the ground plane or move it inside the chassis.",
                                   protrusion_mm=mm))
    return found


def balance_rule(rig, definitions, budget, events):
    found = []
    for e in events:
        if e["kind"] == "THRUST_SHORTFALL":
            found.append(violation("mass_cog_thrust", "DRC_THRUST_MARGIN", e["severity"], None, None,
                                   "Low hover thrust margin", e["detail"], e["fix_hint"]))
        elif e["kind"] == "COG_IMBALANCE":
            found.append(violation("mass_cog_thrust", "DRC_COG_OFFSET", e["severity"], None, None,
                                   "Off-center CoG", e["detail"], e["fix_hint"]))
    ratio = budget["thrust_to_weight"]
    metrics = dict(total_mass_g=r1(budget["total_mass_g"]),
                   thrust_to_weight=None if ratio is None else round(ratio, 2),
                   cog_offset_mm=r1(budget["cog_offset_xy_m"] * 1000), cog_limit_mm=r1(budget["cog_limit_m"] * 1000))
    margin = "no vertical lift" if ratio is None else f"thrust/weight {ratio:.2f}"
    detail = (f"Total {metrics['total_mass_g']:g} g, {margin}, CoG XY offset {metrics['cog_offset_mm']:g} mm "
              f"within {metrics['cog_limit_mm']:g} mm.")
    chassis_def = definitions["chassis_defs"][rig["chassis"]]
    domain = chassis_def.get("domain")
    if domain in ("surface", "subsurface"):
        found.extend(hydrostatic_checks(rig, definitions, budget, chassis_def, metrics))
    elif domain == "ground":
        found.extend(ground_checks(rig, definitions, budget, chassis_def, metrics))
    return found, detail, metrics


def binding_parts(binding):
    """(scheme, endpoint, query fields) of a wiring URI, lower-cased."""
    scheme, sep, rest = (binding or "").lower().partition("://")
    if not sep:
        return None, scheme, {}
    endpoint, _, query = rest.partition("?")
    fields = {}
    for pair in query.split("&"):
        key, _, value = pair.partition("=")
        if key:
            fields[key] = value
    return scheme, endpoint, fields


def binding_voltage(binding):
    """Rail voltage named by a binding (`power://24v`, `power://3v3`, `?v=24`, `?voltage=48`), or None."""
    scheme, endpoint, fields = binding_parts(binding)
    for key in ("v", "voltage"):
        value = fields.get(key)
        if value is not None and VOLT_NUMBER.fullmatch(value):
            return float(value)
    if scheme in ("power", "smbus"):
        match = RAIL_VOLTS.search(endpoint)
        if match:
            return float(match.group(1)) + (int(match.group(2)) / 10. if match.group(2) else 0.)
    return None


def is_battery(part, definitions=None):
    return part["kind"].startswith("battery")


def pack_voltage(part, definitions):
    """Nominal pack voltage: explicit `nominal_voltage_v`, else the leading `<N> V` of the catalog description."""
    row = spec(part, definitions)
    for source in (part, row):
        volts = source.get("nominal_voltage_v")
        if volts is not None:
            return float(volts)
    match = PACK_VOLTS.match(row.get("description") or "")
    return float(match.group(1)) if match else None


def is_logic_level(part):
    kind = part["kind"]
    return kind in LOGIC_KINDS or kind.startswith(LOGIC_PREFIXES)


def voltage_range(part, definitions):
    for source in (part, spec(part, definitions)):
        rated = source.get("voltage_range_v")
        if rated is not None:
            return float(rated[0]), float(rated[1])
    return LOGIC_RANGE_V if is_logic_level(part) else WIDE_RANGE_V


def voltage_violation(consumer, supplier, supply, rated, part_id, other):
    low, high = rated
    hint = (BEC_HINT if supply > high and high <= LOGIC_RANGE_V[1] else
            f"Feed {consumer} from a rail inside its rated {low:g}-{high:g} V input.")
    return violation("bus_port_conflict", "DRC_VOLTAGE_MISMATCH", "error", part_id, other,
                     "Supply voltage outside the rated input",
                     f"{supplier} feeds {supply:g} V into {consumer}, rated {low:g}-{high:g} V.", hint,
                     supply_v=supply, max_rated_v=high)


def voltage_checks(rig, definitions):
    found = []
    by_id = {p["part_id"]: p for p in rig["parts"]}
    for p in rig["parts"]:
        host = by_id.get(p["connected_to"])
        if is_battery(p, definitions):
            if host is None:
                continue
            scheme = binding_parts(p["binding"])[0]
            supply = binding_voltage(p["binding"])
            if supply is None and scheme in DATA_SCHEMES:
                supply = pack_voltage(p, definitions)
            if supply is None:
                continue
            rated = voltage_range(host, definitions)
            if supply < rated[0] or supply > rated[1]:
                found.append(voltage_violation(host["part_id"], p["part_id"], supply, rated, p["part_id"],
                                               host["part_id"]))
            continue
        supply = p.get("supply_voltage_v")
        supply = binding_voltage(p["binding"]) if supply is None else float(supply)
        if supply is None:
            continue
        rated = voltage_range(p, definitions)
        if supply < rated[0] or supply > rated[1]:
            source = p["connected_to"] or "The supply rail"
            found.append(voltage_violation(p["part_id"], source, supply, rated, p["part_id"], p["connected_to"]))
    return found


def self_powered(part, definitions):
    """Batteries, ESCs, PDBs, power-bus loads and port-providing hosts bring their own supply."""
    row = spec(part, definitions)
    kind = part["kind"]
    return (is_battery(part, definitions) or "esc" in kind or "pdb" in kind or row["bus_kind"] == "power"
            or bool(row["ports_provided"]))


def peripheral_bus(part, definitions):
    scheme = binding_parts(part["binding"])[0] or ""
    bus = {"serial": "uart", "smbus": "power"}.get(scheme, scheme)
    if bus not in ("uart", "can", "spi", "i2c", "csi", "eth", "usb", "power"):
        bus = spec(part, definitions)["bus_kind"]
    return bus


def bec_checks(rig, definitions):
    found, worst = [], 0.
    for host in rig["parts"]:
        if not (is_fc_or_imu(host, definitions) and spec(host, definitions)["ports_provided"]):
            continue
        load, count = 0., 0
        for p in rig["parts"]:
            if p["connected_to"] != host["part_id"] or self_powered(p, definitions):
                continue
            if peripheral_bus(p, definitions) not in BEC_BUSES:
                continue
            load += p.get("power_w", spec(p, definitions)["power_w"])
            count += 1
        current = round(load / BEC_VOLTS, 2) + 0.
        worst = max(worst, current)
        limit = host.get("bec_limit_a")
        if limit is None:
            limit = spec(host, definitions).get("bec_limit_a")
        limit = BEC_LIMIT_A if limit is None else float(limit)
        if current > limit or current > BEC_WARN_A:
            watts = round(load, 2) + 0.
            found.append(violation("bus_port_conflict", "DRC_BEC_OVERCURRENT",
                                   "error" if current > limit else "warn", host["part_id"], None,
                                   "Flight-controller 5 V BEC overloaded" if current > limit else
                                   "Flight-controller 5 V BEC near its limit",
                                   f"{host['part_id']} powers {count} peripheral(s) at {watts:g} W from its 5 V "
                                   f"BEC: {current:g} A against a {limit:g} A limit (margin {BEC_WARN_A:g} A).",
                                   "Power heavy peripherals from a separate 5 V BEC or the PDB instead of the "
                                   "flight-controller rail.", bec_current_a=current, bec_limit_a=limit))
    return found, worst


def can_checks(rig, definitions):
    found = []
    on_can = [p for p in rig["parts"] if binding_parts(p["binding"])[0] == "can"]
    if len(on_can) < 2:
        return found
    hint = "Multi-drop CAN bus has termination disabled; fit 120-ohm terminators at both bus ends."
    if rig.get("can_terminated") is False:
        found.append(violation("bus_port_conflict", "DRC_CAN_TERMINATION", "warn", None, None,
                               "CAN bus termination disabled",
                               f"{len(on_can)} CAN nodes share a bus with termination disabled.", hint,
                               can_node_count=len(on_can)))
        return found
    hosts = {p["connected_to"] for p in on_can}
    for p in rig["parts"]:
        if p["part_id"] in hosts and p.get("can_terminated") is False:
            found.append(violation("bus_port_conflict", "DRC_CAN_TERMINATION", "warn", p["part_id"], None,
                                   "CAN bus termination disabled",
                                   f"{p['part_id']} hosts a {len(on_can)}-node CAN bus with termination disabled.",
                                   hint, can_node_count=len(on_can)))
    return found


def ports_rule(rig, definitions, events):
    found = []
    for e in events:
        if e["kind"] == "MOUNT_WARNING" and "wiring destination" in e["detail"]:
            found.append(violation("bus_port_conflict", "DRC_UNWIRED_SENSOR", "warn", e["part_id"], None,
                                   "Sensor has no wiring destination", f"{e['part_id']} has no connected_to host.",
                                   "Set connected_to and binding for the sensor."))
    conflicts = uart_allocations(rig, definitions)["port_conflicts"]
    for c in conflicts:
        code = "DRC_PORT_EXHAUSTED" if c["kind"] == "port_exhausted" else "DRC_PORT_CONFLICT"
        ids = c["part_ids"]
        found.append(violation("bus_port_conflict", code, "error", ids[0], c["host_id"] if len(ids) == 1 else ids[1],
                               "Host bus capacity exceeded" if code == "DRC_PORT_EXHAUSTED" else "Port or address collision",
                               c["detail"], "Move one device to a free port, address or bus.",
                               conflict_kind=c["kind"]))
    found.extend(voltage_checks(rig, definitions))
    bec, max_bec = bec_checks(rig, definitions)
    found.extend(bec)
    found.extend(can_checks(rig, definitions))
    detail = "Wiring fits host ports with no UART, I2C or URI collision."
    return found, detail, dict(conflict_count=len(conflicts),
                               unwired_count=sum(v["code"] == "DRC_UNWIRED_SENSOR" for v in found),
                               max_bec_current_a=max_bec)


def mount_limit(rig):
    """Farthest plausible mount or lever arm for this airframe, in meters."""
    return max(rig["chassis_span_m"] * SPAN_FACTOR, MIN_MOUNT_LIMIT_M)


def unit_typo_text(value):
    """The likely millimeter or centimeter reading of a lever arm typed as meters."""
    divisor, unit = (1000, "mm") if abs(value) >= 50 else (100, "cm")
    return f"{value:.1f} m entered — did you mean {value / divisor:.3f} m ({value:g} {unit})?"


def rotation_value(value):
    """The integer rotation code a parameter value names, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return int(value) if float(value).is_integer() else None


def rotation_violation(parameter, raw, part_id, source):
    code = rotation_value(raw)
    shown = f"{raw:g}" if isinstance(raw, (int, float)) else str(raw)
    if code in DOCUMENTED_ROTATIONS:
        severity, why = "warn", "is a controller rotation Studio cannot draw, so the 3D board is shown level"
    else:
        severity, why = "error", "is not a documented board rotation code; the 3D board is shown level"
    return violation("frame_param_completeness", "DRC_BOARD_ROTATION_CODE", severity, part_id, None,
                     f"Unknown {parameter} code {shown}", f"{parameter} {shown} {why} ({source}).",
                     f"Set {parameter} to the rotation the board is actually mounted at (a 45 or 90 degree step), "
                     "then compare the parameters again.", parameter=parameter, raw_value=raw)


def unit_typo_violation(parameter, entered, part_id, limit, source):
    return violation("frame_param_completeness", "DRC_UNIT_TYPO", "error", part_id, None,
                     f"{parameter} looks like a mm/cm unit typo",
                     f"{parameter}: {unit_typo_text(entered)} It is beyond the {limit:g} m airframe limit "
                     f"({source}).", UNIT_HINT, parameter=parameter, entered_m=entered, limit_m=limit)


def frame_rule(rig, definitions, events, param_audit, source_flags=None):
    found = []
    for p in rig["parts"]:
        if is_fc_or_imu(p, definitions):
            try:
                rotation_code(p)
            except ValueError as exc:
                found.append(violation("frame_param_completeness", "DRC_BOARD_ROTATION", "error", p["part_id"], None,
                                       "No standard FRD board rotation", str(exc),
                                       "Mount the board at a 45 or 90 degree step the controller can express."))
    for e in events:
        if e["kind"] == "MOUNT_WARNING" and "sideways" in e["detail"]:
            found.append(violation("frame_param_completeness", "DRC_IMU_SIDEWAYS", "warn", e["part_id"], None,
                                   "IMU forward axis points sideways", e["detail"], e["fix_hint"]))
    cage = rig["safety_cage"]
    bounds = cage["bounds_m"]
    radius = min(v for axis in "xy" for v in (-bounds[axis][0], bounds[axis][1]))
    if cage["enabled"] and (radius <= 0 or bounds["z"][1] <= 0):
        found.append(violation("frame_param_completeness", "DRC_CAGE_LIMIT", "warn", None, None,
                               "Cage not expressible as a home-centered geofence",
                               "The enabled cage needs a positive radius and ceiling around home.",
                               "Include the takeoff point inside the cage bounds."))
    limit = mount_limit(rig)
    for p in rig["parts"]:
        xyz = p["mount_xyz_m"]
        reach = math.sqrt(sum(v * v for v in xyz))
        if reach > limit:
            # Usually a lever arm typed in mm or cm; the WebGL scene and cage math assume body-sized offsets.
            axis = max(range(3), key=lambda i: abs(xyz[i]))
            found.append(violation("frame_param_completeness", "DRC_MOUNT_OUT_OF_RANGE", "error", p["part_id"], None,
                                   "Mount offset beyond the airframe",
                                   f"{p['part_id']} sits {reach:.1f} m from the body origin (limit {limit:g} m): "
                                   f"{'XYZ'[axis]} {unit_typo_text(xyz[axis])}", UNIT_HINT,
                                   offset_m=r4(reach), limit_m=limit))
    # Flags from rebuilding the rig name the raw parameter even when the audit could not run.
    covered = set()
    for flag in source_flags or ():
        if flag.get("parameter") in covered:
            continue
        if flag.get("kind") == "unit_typo":
            found.append(unit_typo_violation(flag["parameter"], flag["entered_m"], flag.get("part_id"), limit,
                                             f"drawn at the corrected {flag['suggested_m']:.3f} m"))
        elif flag.get("kind") == "board_rotation":
            found.append(rotation_violation(flag["parameter"], flag["raw_value"], flag.get("part_id"),
                                            "from the saved parameters"))
        else:
            continue
        covered.add(flag["parameter"])
    metrics = dict(param_audit=param_audit is not None)
    if param_audit is not None:
        metrics.update(detected_stack=param_audit["detected_stack"], checked_count=param_audit["checked_count"],
                       complete=param_audit["complete"])
        for f in param_audit["findings"]:
            key, actual = f["parameter"], f.get("actual")
            if key in covered:
                continue
            number = isinstance(actual, (int, float)) and not isinstance(actual, bool) and math.isfinite(actual)
            if number and LEVER_KEY.fullmatch(key) and abs(actual) > limit:
                covered.add(key)
                found.append(unit_typo_violation(key, actual, f["part_id"], limit, "saved parameter audit"))
                continue
            if number and key in ROTATION_KEYS and rotation_value(actual) not in MODELED_ROTATIONS:
                covered.add(key)
                found.append(rotation_violation(key, actual, f["part_id"], "saved parameter audit"))
                continue
            found.append(violation("frame_param_completeness", "DRC_PARAM_MISMATCH", f["severity"], f["part_id"], None,
                                   f["title"], f["detail"], f["fix_hint"], parameter=f["parameter"],
                                   reboot_required=bool(f.get("reboot_required"))))
        if param_audit["passed"] and not param_audit["complete"]:
            found.append(violation("frame_param_completeness", "DRC_PARAM_INCOMPLETE", "warn", None, None,
                                   "Saved parameters cover only part of the rig",
                                   "The saved parameters do not include every rig-derived key.",
                                   "Compare a full parameter backup with the rig."))
    detail = "FC/IMU rotations map to standard FRD board codes and the cage is expressible."
    if param_audit is None:
        detail += " No saved parameters audited yet."
    return found, detail, metrics


def cone_specs(part, definitions):
    """Sensor cones for one part: (kind, origin offset, base axis, half angle, range)."""
    row = spec(part, definitions)
    half = row["half_extents_m"]
    volume = row["sensor_volume"] or {}
    fov = part["fov_deg"] if part["fov_deg"] is not None else volume.get("default_fov_deg")
    if is_gnss_or_sky_sensor(part, definitions):
        return ("sky_cone", [0., 0., half[2]], [0., 0., 1.], SKY_HALF_ANGLE_DEG, SKY_RANGE_M)
    if part["kind"] == "optical_flow" or volume.get("kind") == "downward_beam":
        return ("downward_cone", [0., 0., -half[2]], [0., 0., -1.], fov / 2 if fov else 21., DOWN_RANGE_M)
    if (is_360_scanner(part, definitions)
            or (row["category"] == "perception"
                and (volume.get("kind") in ("dome", "disc") or (fov or 0) >= RING_MIN_FOV_DEG))):
        # A 360-degree scanner sees a horizon band, not a forward frustum; the half angle spans axis to lowest ray.
        return ("horizon_ring", [0., 0., half[2] * .5], [0., 0., 1.], 90. - RING_ELEVATION_DEG[0], RING_RANGE_M)
    if volume.get("kind") in ("frustum", "cone"):
        angle = min(fov / 2, FORWARD_MAX_HALF_DEG) if fov else FORWARD_MAX_HALF_DEG
        return ("frustum", [half[0], 0., 0.], [1., 0., 0.], angle, FORWARD_RANGE_M)
    return None


def occlusion_rule(rig, definitions):
    found, cones = [], []
    parts = rig["parts"]
    boxes = {p["part_id"]: aabb(p, definitions) for p in parts}
    for p in parts:
        cone = cone_specs(p, definitions)
        if cone is None:
            continue
        kind, offset, base, angle, reach = cone
        rpy = p["mount_rpy_deg"]
        # The origin sits on the unrotated face; only the axis follows the mount rotation.
        origin = [c + o for c, o in zip(p["mount_xyz_m"], offset)]
        axis = unit(rotate(rpy, base))
        near = [(pid, box) for pid, box in boxes.items()
                if pid != p["part_id"] and point_box_distance(origin, box) <= reach]
        hits = {}
        rays = ring_rays(axis) if kind == "horizon_ring" else cone_rays(axis, angle)
        for ray in rays:
            best = None
            for pid, box in near:
                t = ray_box(origin, ray, box, reach)
                if t is not None and (best is None or t < best[0]):
                    best = (t, pid)
            if best:
                hits[best[1]] = hits.get(best[1], 0) + 1
        pct = r1(100. * sum(hits.values()) / len(rays))
        status = "fail" if pct > OCCLUSION_FAIL_PCT else "warn" if pct > 0 else "pass"
        ranked = sorted(hits, key=lambda pid: (-hits[pid], pid))
        cones.append(dict(part_id=p["part_id"], kind=kind, origin_xyz_m=[r4(v) for v in origin],
                          axis_xyz=[r4(v) for v in axis], half_angle_deg=r1(angle), range_m=reach, status=status,
                          occlusion_pct=pct, occluding_parts=ranked))
        if ranked:
            label = dict(sky_cone="GNSS sky cone", downward_cone="Downward sensor cone", frustum="Sensor FOV",
                         horizon_ring="360° LiDAR horizon ring")[kind]
            where = dict(sky_cone="upper sky cone", downward_cone="downward beam", frustum="field of view",
                         horizon_ring="360° scan ring")[kind]
            hint = dict(sky_cone="Raise GNSS mast or relocate occluding payload outside upper sky cone.",
                        downward_cone="Move the occluding part out of the downward beam or relocate the sensor.",
                        frustum="Move the occluding part out of the sensor field of view.",
                        horizon_ring="Raise the LiDAR above, or move the occluding part out of, its 360° scan "
                                     "ring.")[kind]
            found.append(violation("sensor_fov_occlusion", "DRC_SENSOR_OCCLUSION",
                                   "error" if status == "fail" else "warn", p["part_id"], ranked[0],
                                   f"{label} occluded ({pct}%)",
                                   f"{', '.join(ranked)} intersects {p['part_id']} {where} ({pct}% occluded).",
                                   hint, occlusion_pct=pct))
    worst = max((c["occlusion_pct"] for c in cones), default=0.)
    detail = f"{len(cones)} sensor cone(s) clear of mounted parts (max occlusion {worst}%)."
    if not cones:
        detail = "No GNSS sky cone or sensor field of view to test."
    return found, detail, dict(max_occlusion_pct=worst, cone_count=len(cones)), cones


def high_current(part, definitions):
    row = spec(part, definitions)
    binding = (part["binding"] or "").lower()
    return (part["kind"] == "battery" or row["bus_kind"] == "power" or binding.startswith(("power://", "smbus://"))
            or part.get("power_w", row["power_w"]) >= HIGH_CURRENT_W)


def keepout_rule(rig, definitions):
    found, zones = [], []
    parts = rig["parts"]
    sources = [p for p in parts if high_current(p, definitions)]
    external = [p for p in parts if is_external_compass(p, definitions)]
    internal = [p for p in parts if is_fc_or_imu(p, definitions) and p not in external]
    measured = []
    for p in external + internal:
        role = ("external_gnss_mag" if p in external else
                "internal_fc_mag_backup" if external else "internal_fc_mag")
        center = p["mount_xyz_m"]
        nearest = min(((point_box_distance(center, aabb(s, definitions)), s["part_id"]) for s in sources
                       if s["part_id"] != p["part_id"]), default=None)
        distance, source = nearest if nearest else (None, None)
        mm = None if distance is None else r1(distance * 1000)
        status = "pass"
        if role != "internal_fc_mag_backup" and mm is not None:
            measured.append(mm)
            status = "fail" if mm < KEEPOUT_MM else "warn" if mm < KEEPOUT_WARN_MM else "pass"
        zones.append(dict(compass_part_id=p["part_id"], compass_role=role, center_xyz_m=[r4(v) for v in center],
                          keepout_radius_m=KEEPOUT_MM / 1000, keepout_radius_mm=KEEPOUT_MM, nearest_source_id=source,
                          measured_distance_m=None if distance is None else r4(distance),
                          measured_distance_mm=mm, status=status))
        if status != "pass":
            found.append(violation("compass_magnetic_keepout", "DRC_MAG_KEEPOUT",
                                   "error" if status == "fail" else "warn", p["part_id"], source,
                                   f"Compass keep-out violated ({mm} mm < {KEEPOUT_WARN_MM:g} mm)",
                                   f"{source} is {mm} mm from the {p['part_id']} magnetometer "
                                   f"(keep-out {KEEPOUT_MM:g} mm, margin {KEEPOUT_WARN_MM:g} mm).",
                                   "Move the compass or GNSS mast, or route battery and ESC leads at least "
                                   f"{KEEPOUT_WARN_MM:g} mm away.", measured_distance_mm=mm))
    least = min(measured, default=None)
    if not zones:
        detail = "No magnetometer modeled."
    elif least is None:
        detail = "No high-current source near an active magnetometer."
    else:
        detail = f"Active magnetometers clear high-current sources (min {least} mm, keep-out {KEEPOUT_MM:g} mm)."
    return found, detail, dict(keepout_radius_mm=KEEPOUT_MM, min_measured_mm=least), zones


def run_drc(rig, *, asset_catalog=None, param_audit=None, source_flags=None, include_8axis=False):
    """Evaluate the six agent DRC rules in fixed order. Same rig, same bytes.

    `source_flags` are raw-parameter findings from rebuilding the rig (unit typos, unknown board rotation
    codes) that the rig geometry alone no longer shows. When `include_8axis=True`, attaches the universal
    8-axis `DomainRegime` screening audit and merges any regime-level violations.
    """
    definitions = asset_catalog if asset_catalog is not None else catalog()
    copy = deepcopy(rig)
    _, events = inspect_mounts(copy, definitions)
    results = [clearance_rule(copy, definitions, events), balance_rule(copy, definitions, copy["budget"], events),
               ports_rule(copy, definitions, events), frame_rule(copy, definitions, events, param_audit, source_flags)]
    found, detail, metrics, cones = occlusion_rule(copy, definitions)
    results.append((found, detail, metrics))
    found, detail, metrics, zones = keepout_rule(copy, definitions)
    results.append((found, detail, metrics))
    order = [p["part_id"] for p in copy["parts"]]
    rules, violations = [], []
    for (rule_id, category, label), (found, detail, metrics) in zip(RULES, results):
        severity = "error" if any(v["severity"] == "error" for v in found) else "warn" if found else "ok"
        status = dict(error="fail", warn="warn", ok="pass")[severity]
        if found:
            detail = " ".join(dict.fromkeys(v["detail"] for v in found))
        affected = {v[k] for v in found for k in ("part_id", "interfering_part_id")} & set(order)
        rules.append(dict(rule_id=rule_id, category=category, label=label, status=status, severity=severity,
                          detail=detail, affected_parts=[pid for pid in order if pid in affected], metrics=metrics))
        violations.extend(found)
    errors = sum(v["severity"] == "error" for v in violations)
    passed = not errors
    report = dict(schema=SCHEMA, rig_id=rig["rig_id"], revision_num=rig.get("revision_num", 1), chassis=rig["chassis"],
                  passed=passed, exit_code=0 if passed else 1,
                  summary=dict(error_count=errors, warn_count=sum(v["severity"] == "warn" for v in violations),
                               pass_count=sum(r["status"] == "pass" for r in rules), total_rules=len(rules)),
                  cli_command=CLI_COMMAND, rules=rules, violations=violations,
                  overlays=dict(fov_cones=cones, magnetic_keepouts=zones))
    if include_8axis:
        audit_8 = evaluate_8axis_regime(copy, definitions, drc_report=report)
        existing = {(v["code"], v.get("part_id"), v.get("interfering_part_id")) for v in violations}
        for v in audit_8["violations"]:
            key = (v["code"], v.get("part_id"), v.get("interfering_part_id"))
            if key not in existing:
                existing.add(key)
                violations.append(v)
        errors = sum(v["severity"] == "error" for v in violations)
        warns = sum(v["severity"] == "warn" for v in violations)
        passed = not errors
        report["passed"] = passed
        report["exit_code"] = 0 if passed else 1
        report["summary"]["error_count"] = errors
        report["summary"]["warn_count"] = warns
        report["eight_axis_audit"] = audit_8
    return report


def build_human_signoff(rig, qgc_diff, rev_diff):
    """The checklist only a person may complete. Agents never pre-check or approve it."""
    moves = len(rev_diff["part_diffs"]) if rev_diff and rev_diff.get("has_diff") else 0
    geometry = (f"Inspect 3D ghost wireframe and movement delta vectors ({moves} part change(s) from "
                f"Rev {rev_diff['from_revision']} to Rev {rev_diff['to_revision']})." if moves else
                "Inspect 3D ghost wireframe and movement delta vectors.")
    reboot = bool(qgc_diff and qgc_diff.get("reboot_required"))
    params = ", ".join(qgc_diff["reboot_params"]) if reboot else "none"
    return dict(
        schema="musubi.studio.human-signoff/1", status="HUMAN_REVIEW_REQUIRED", agent_auto_pass_allowed=False,
        authority_note=("Exclusive human sign-off. Agents resolve Agent ERC/DRC items above and must never "
                        "auto-approve QGC parameter writes, reboots, or physical bench checks."),
        sections=[
            dict(id="rev_geometry_intent", title="Rev N -> Rev N+1 3D Placement Intent", requires_reboot=False,
                 summary=geometry,
                 items=[dict(id="confirm_3d_moves",
                             label="3D placement & rotation deltas match mechanical design intent", checked=False)]),
            dict(id="qgc_param_reboot", title="QGC Safe Patch & Reboot Approval", requires_reboot=reboot,
                 summary=("Verify parameter diff table, UART mapping, and [REBOOT REQUIRED] flags "
                          f"(reboot: {params})."),
                 items=[dict(id="confirm_qgc_diff",
                             label="Approve QGC diff patch (existing calibration/RC/PID preserved)", checked=False),
                        dict(id="confirm_fc_reboot",
                             label="Acknowledge [REBOOT REQUIRED] parameters and FC reboot in QGC", checked=False)]),
            dict(id="physical_bench_props_off", title="Physical Bench & Props-Off Check", requires_reboot=False,
                 summary="Verify caliper offsets, wiring slack, anti-vibration mount, and attitude signs.",
                 items=[dict(id="caliper_dims", label="Caliper X/Y/Z offsets match 1-Page Bench Sheet (+/- 5 mm)",
                             checked=False),
                        dict(id="wiring_antivib",
                             label="Wiring slack, connector locks & FC anti-vibration pad checked", checked=False),
                        dict(id="props_off_tilt_heading",
                             label="Props OFF: Nose up = Pitch +, Right bank = Roll +, NED/ENU heading aligned",
                             checked=False)]),
        ])
