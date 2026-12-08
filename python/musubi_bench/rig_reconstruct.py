"""Reverse-import: rebuild a 3D rig from saved controller parameters or a log's embedded parameters.

Input is a QGC `.params` / Mission Planner `.param` text, or the `extracted_params` mapping that
`log_xray.inspect_log` decodes from a PX4 `.ulg`, ArduPilot `.bin` or MAVLink `.tlog`. Everything
here is offline and read-only (egress=0): it never talks to a vehicle.

The rig is an inferred starting point for a person to check. Parameters carry FRD body-frame lever
arms (+X forward, +Y right, +Z down); Studio mounts parts in FLU (+X forward, +Y left, +Z up), so
a lever arm (x, y, z) mounts at (x, -y, -z), the exact inverse of `fc_params.fc_parameters`. Every
mount that came from a default instead of a parameter is listed in `provenance` and `notes`.
"""

from hashlib import sha256
import math
from pathlib import PurePosixPath
import re

from .catalog_loader import catalog
from .drc import run_drc
from .fc_params import AIRFRAME_RANGES, AP_BAUD, AP_HEADING_TYPES, BOARD_ROTATIONS, audit_fc_params, read_params
from .spatial import normalize_rig, part

SCHEMA = "musubi.uxv.rig-reconstruct/1"
NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
ROTATION_ANGLES = {code: angles for angles, code in BOARD_ROTATIONS.items()}
# PX4 serial port codes used by *_CONFIG / *_CFG parameters, with their endpoint and baud key.
PX4_PORTS = {101: ("telem1", "SER_TEL1_BAUD"), 102: ("telem2", "SER_TEL2_BAUD"), 103: ("telem3", "SER_TEL3_BAUD"),
             104: ("telem4", "SER_TEL4_BAUD"), 201: ("gps1", "SER_GPS1_BAUD"), 202: ("gps2", "SER_GPS2_BAUD"),
             203: ("gps3", "SER_GPS3_BAUD"), 6: ("uart6", None), 300: ("rc_port", None), 301: ("wifi", None)}
PX4_RANGE_CFG = ("SENS_TFMINI_CFG", "SENS_SF0X_CFG", "SENS_LEDDAR1_CFG", "SENS_ULAND_CFG", "SENS_CM8JL65_CFG",
                 "SENS_TFLOW_CFG")
PX4_RANGE_EN = ("SENS_EN_LL40LS", "SENS_EN_SF1XX", "SENS_EN_TRANGER", "SENS_EN_MB12XX", "SENS_EN_PGA460",
                "SENS_EN_SR05", "SENS_EN_VL53L1X", "SENS_EN_TF02PRO")
AP_BAUD_RATE = {code: rate for rate, code in AP_BAUD.items()}
AP_TYPE_KEYS = (("GPS_TYPE", "GPS1_TYPE"), ("GPS_TYPE2", "GPS2_TYPE"))
# Keys that by themselves identify an airframe, a board rotation, a GNSS, a serial port, a fence, or a Rover / Sub /
# gimbal / proximity / visual-odometry payload.
RECOGNIZED = re.compile(
    r"SYS_AUTOSTART|CA_AIRFRAME|VT_TYPE|SENS_BOARD_ROT|EKF2_GPS_POS_[XYZ]|EKF2_IMU_POS_[XYZ]|GPS_[12]_CONFIG"
    r"|GF_(?:ACTION|MAX_HOR_DIST|MAX_VER_DIST)|FRAME_CLASS|Q_ENABLE|AHRS_ORIENTATION|GPS_POS[12]_[XYZ]"
    r"|GPS[12]_POS_[XYZ]|GPS_TYPE2?|GPS[12]_TYPE|SERIAL[0-9]_PROTOCOL|FENCE_(?:ENABLE|RADIUS|ALT_MAX)|INS_POS1_[XYZ]"
    r"|MOT_SKID_STEER|WENC_TYPE|VISO_TYPE|VISO_POS_[XYZ]|PRX1?_TYPE|PRX1_POS_[XYZ]|MNT1_TYPE|MNT1_POS_[XYZ]"
    r"|SURFACE_DEPTH|FRAME_CONFIG")
FC_MOUNT = [0., 0., .02]
BATTERY_MOUNT = [0., 0., -.032]
GNSS_MAST = [-.04, 0., .12]
DUAL_MAST_Y = .055
FLOW_MOUNT = [.08, 0., -.025]
RANGE_MOUNT = [.11, 0., -.022]
# Default payload mounts before the hull deck offset: 360-degree LiDAR, VIO camera, ROV camera, DVL, gimbal.
LIDAR_MOUNT = [.12, 0., .08]
VIO_MOUNT = [.24, 0., .04]
ROV_CAMERA_MOUNT = [.21, 0., .02]
DVL_MOUNT = [-.06, 0., -.09]
GIMBAL_MOUNT = [.10, 0., -.055]
# Nose-down pitch (positive pitch raises the nose) turns a sonar's forward beam to point at the seabed.
DOWNWARD_RPY = (0, -90, 0)
# ArduPilot SERIALn_PROTOCOL values for a proximity LiDAR and a gimbal.
AP_PROXIMITY, AP_GIMBAL = 11, 8
# Default mounts sit on the deck of ground and surface hulls instead of an air frame's center plate.
DECK_Z = dict(air=0., ground=.18, surface=.25, subsurface=0.)
# Offsets and limits beyond these are corrupt values, not body lever arms or geofence distances.
LEVER_LIMIT_M = 100.
FENCE_LIMIT_M = 1e6
# A lever arm farther than max(span x 3, 2.5 m) is not on the airframe (drc.mount_limit uses the same rule).
SPAN_FACTOR, MIN_MOUNT_LIMIT_M = 3., 2.5
# Rows of a field-saved parameter file: separators, comments and quotes that strict parsing rejects.
ROW_SPLIT = re.compile(r"[\s,=]+")
ROW_COMMENT = re.compile(r"[#;]")


class Params:
    """Parameter lookups that remember which keys informed the reconstruction."""

    def __init__(self, values):
        self.values = values
        self.used = set()

    def get(self, key, default=None):
        if key in self.values:
            self.used.add(key)
            return self.values[key]
        return default

    def num(self, key, default=0.):
        value = self.get(key, default)
        return default if value is None else value

    def has(self, key):
        return key in self.values

    def first(self, *keys):
        """The value of the first present spelling (ArduPilot renamed several keys in 4.5)."""
        return next((self.get(k) for k in keys if k in self.values), None)


def clean_values(mapping):
    """Finite numeric parameters with controller-style names, as a plain dict."""
    out = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not NAME.fullmatch(key):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            continue
        out[key] = value
    return out


def params_text(values):
    return "".join(f"{key},{value!r}\n" for key, value in values.items())


def listed(items, limit=8):
    items = list(items)
    return ", ".join(map(str, items[:limit])) + (f" and {len(items) - limit} more" if len(items) > limit else "")


def tolerant_params(text):
    """Canonical parameter text and notes for a field-saved file that strict parsing rejects.

    Accepts a UTF-8 byte-order mark, CRLF, `NAME,VALUE` / `NAME=VALUE` / `NAME VALUE` / QGC tab rows, scientific
    notation, inline `#` or `;` comments and quoted fields. A later duplicate row wins. Unreadable rows,
    non-finite values and rows from other systems are skipped and reported instead of failing the file.
    """
    notes = []
    if "\ufeff" in text:
        notes.append("removed a UTF-8 byte-order mark")
        text = text.replace("\ufeff", "")
    values, skipped, nonfinite, duplicates, others = {}, [], [], [], []
    tabular, system = False, None
    for i, line in enumerate(text.splitlines(), 1):
        line = ROW_COMMENT.split(line, maxsplit=1)[0].strip()
        if not line:
            continue
        fields = [f.strip("\"'") for f in ROW_SPLIT.split(line)]
        fields = [f for f in fields if f]
        if len(fields) >= 5 and all(f.isdecimal() for f in (fields[0], fields[1], fields[4])):
            vehicle, component, key, raw = fields[:4]
            if component != "1":
                continue
            system = vehicle if system is None else system
            if vehicle != system:
                if vehicle not in others:
                    others.append(vehicle)
                continue
            tabular = True
        elif len(fields) >= 2:
            key, raw = fields[:2]
        else:
            skipped.append(i)
            continue
        try:
            value = float(raw)
        except ValueError:
            skipped.append(i)
            continue
        if not NAME.fullmatch(key):
            skipped.append(i)
            continue
        if not math.isfinite(value):
            nonfinite.append(key)
            continue
        key = re.sub(r"^GPS([12])_POS_([XYZ])$", r"GPS_POS\1_\2", key)
        if key in values and values[key] != value and key not in duplicates:
            duplicates.append(key)
        values[key] = value
    if not values:
        raise ValueError("no readable parameter rows")
    if duplicates:
        notes.append(f"kept the last of conflicting duplicate rows for {listed(duplicates)}")
    if skipped:
        notes.append(f"skipped unreadable row(s) {listed(skipped)}")
    if nonfinite:
        notes.append(f"ignored non-finite values for {listed(nonfinite)}")
    if others:
        notes.append(f"ignored rows from other system(s) {listed(others)}")
    if tabular:
        canonical = "".join(f"{system}\t1\t{k}\t{v!r}\t9\n" for k, v in values.items())
    else:
        canonical = params_text(values)
    return canonical, notes


def load(params_or_text):
    """Values, detected stack, the text the audit reads (or None) and any loading note."""
    if isinstance(params_or_text, str):
        try:
            values, stack, _ = read_params(params_or_text)
            return values, stack, params_or_text, None
        except ValueError as exc:
            if len(params_or_text.encode()) > 1024 * 1024:
                raise
            reason = exc
        # Field-saved files: normalize once, then parse the canonical text with the same strict reader.
        text, notes = tolerant_params(params_or_text)
        values, stack, _ = read_params(text)
        note = f"Parameter text needed tolerant parsing ({reason})"
        return values, stack, text, note + (": " + "; ".join(notes) + "." if notes else ".")
    if not isinstance(params_or_text, dict):
        raise ValueError("expected parameter text or a parameter mapping")
    values = clean_values(params_or_text)
    text = params_text(values)
    try:
        canonical, stack, _ = read_params(text)
        return canonical, stack, text, None
    except ValueError as exc:
        px4 = any(k.startswith(("SENS_BOARD_", "EKF2_", "GF_", "SYS_AUTOSTART", "CA_AIRFRAME")) for k in values)
        return values, "px4" if px4 else "ardupilot", None, f"Parameter audit skipped: {exc}."


def integer(value):
    return int(value) if isinstance(value, (int, float)) and float(value).is_integer() else None


def wrap(angle):
    angle %= 360
    return angle - 360 if angle > 180 else angle


def board_rpy(code):
    """FLU mount angles whose `fc_params.rotation_code` is `code` (FRD yaw is left-negative)."""
    roll, pitch, frd_yaw = ROTATION_ANGLES[code]
    return [wrap(roll), wrap(pitch), wrap(-frd_yaw)]


def flu(frd):
    x, y, z = (float(v) for v in frd)
    return [x + 0., -y + 0., -z + 0.]


def unit_scale(value):
    """(divisor, unit) for a lever arm typed in millimeters or centimeters instead of meters."""
    return (1000, "mm") if abs(value) >= 50 else (100, "cm")


def lever(p, *names, notes, limit=LEVER_LIMIT_M, typos=None):
    """FLU mount and source keys from the first FRD lever-arm family present, or (None, None).

    A component beyond `limit` that fits the airframe once read as millimeters or centimeters is a unit typo
    (`120` typed for 0.120 m): the mount uses the scaled value so the 3D view stays bounded, and the raw entry
    is appended to `typos` for the DRC. Anything still too far after scaling falls back to a default mount.
    """
    for keys in names:
        if any(p.has(k) for k in keys):
            frd = [float(p.num(k)) for k in keys]
            label = "/".join(keys)
            if all(abs(v) <= limit for v in frd):
                return flu(frd), label
            scaled, found = list(frd), []
            for i, (key, value) in enumerate(zip(keys, frd)):
                if abs(value) <= limit:
                    continue
                divisor, unit = unit_scale(value)
                if abs(value) / divisor > limit:
                    notes.append(f"{label} is {max(abs(v) for v in frd):g} m from the origin, which is not a body "
                                 "lever arm even as millimeters; a default mount is used instead.")
                    return None, None
                scaled[i] = value / divisor
                found.append(dict(parameter=key, entered_m=value, suggested_m=round(value / divisor, 6), unit=unit))
            xyz = flu(scaled)
            for item in found:
                notes.append(f"{item['parameter']} = {item['entered_m']:g} m is beyond the {limit:g} m airframe "
                             f"limit and reads as {item['entered_m']:g} {item['unit']} entered as meters; the 3D "
                             f"mount uses {item['suggested_m']:.3f} m until the parameter is corrected.")
            if typos is not None:
                typos.append(dict(keys=label, raw_xyz_m=flu(frd), mount_xyz_m=xyz, limit_m=limit, entries=found))
            return xyz, label
    return None, None


def axes(prefix, suffixes=("_X", "_Y", "_Z")):
    return tuple(prefix + s for s in suffixes)


def detect_chassis(p, stack, notes):
    if stack == "px4":
        autostart = integer(p.get("SYS_AUTOSTART"))
        if autostart:
            for chassis, (lo, hi) in AIRFRAME_RANGES.items():
                if lo <= autostart <= hi:
                    if chassis != "vtol" and p.has("VT_TYPE"):
                        notes.append(f"VT_TYPE is set but SYS_AUTOSTART {autostart} names a {chassis} airframe.")
                    return chassis
            # Airframe families outside the audited ranges map to the closest catalog chassis.
            for lo, hi, chassis in ((5000, 5999, "quadrotor"), (7000, 12999, "hexacopter"),
                                    (3000, 3999, "fixed_wing"), (14000, 14999, "quadrotor")):
                if lo <= autostart <= hi:
                    notes.append(f"SYS_AUTOSTART {autostart} has no exact catalog chassis; using {chassis}. "
                                 "The parameter audit compares it with the audited airframe range.")
                    return chassis
        airframe = integer(p.get("CA_AIRFRAME"))
        if p.has("VT_TYPE") or airframe in (2, 3, 4):
            return "vtol"
        if airframe == 1:
            return "fixed_wing"
        if airframe in (5, 6, 12):
            return "ugv"
        if airframe == 0:
            return "hexacopter" if p.num("CA_ROTOR_COUNT") >= 6 else "quadrotor"
    else:
        if integer(p.get("Q_ENABLE")) == 1:
            return "vtol"
        if any(p.has(k) for k in ("SURFACE_DEPTH", "FRAME_CONFIG", "JS_GAIN_DEFAULT")):
            p.get("SURFACE_DEPTH")
            return "rov"
        if any(p.has(k) for k in ("Q_ENABLE", "ROLL_LIMIT_DEG", "LIM_ROLL_CD", "PTCH2SRV_TCONST", "NAVL1_PERIOD",
                                  "TRIM_ARSPD_CM", "AIRSPEED_CRUISE")):
            for key in ("Q_ENABLE", "ROLL_LIMIT_DEG", "PTCH2SRV_TCONST", "NAVL1_PERIOD"):
                p.get(key)
            return "fixed_wing"
        if any(p.has(k) for k in ("CRUISE_SPEED", "CRUISE_THROTTLE", "PILOT_STEER_TYPE", "MOT_STR_THR_MIX",
                                  "ATC_STR_RAT_P", "TURN_RADIUS")):
            for key in ("CRUISE_SPEED", "PILOT_STEER_TYPE"):
                p.get(key)
            # In Rover, FRAME_CLASS 2 is a boat.
            return "usv" if integer(p.get("FRAME_CLASS")) == 2 else "ugv"
        frame = integer(p.get("FRAME_CLASS"))
        if frame is not None and frame > 0:
            chassis = "hexacopter" if frame in (2, 3, 4, 5, 12, 14) else "quadrotor"
            if frame not in (1, 2):
                notes.append(f"FRAME_CLASS {frame} has no exact catalog chassis; using {chassis}. "
                             "The parameter audit compares the rig's frame class with it.")
            return chassis
    notes.append("No airframe parameter identifies the chassis; assuming a quadrotor.")
    return "quadrotor"


def uart_peripherals(p, stack):
    """Distinct flight controller serial ports that a parameter assigns to a peripheral."""
    if stack == "px4":
        ports = set()
        for key, value in p.values.items():
            if re.fullmatch(r"\w+_(?:CONFIG|CFG)", key) and integer(value) in PX4_PORTS:
                p.get(key)
                ports.add(integer(value))
        return len(ports)
    used = 0
    for n in range(1, 10):
        if (p.num(f"SERIAL{n}_PROTOCOL", -1) or 0) > 0:
            used += 1
    return used


def ap_serial(p, protocol):
    """ArduPilot SERIALn ports (n >= 1) set to a protocol, lowest first, as serial bindings."""
    out = []
    for n in range(1, 10):
        if integer(p.values.get(f"SERIAL{n}_PROTOCOL")) == protocol:
            p.get(f"SERIAL{n}_PROTOCOL")
            code = integer(p.get(f"SERIAL{n}_BAUD"))
            rate = AP_BAUD_RATE.get(code, code * 1000 if code and code > 0 else None)
            out.append(f"serial://serial{n}" + (f"?baud={rate}" if rate else ""))
    return out


def px4_binding(p, key):
    code = integer(p.get(key))
    if code not in PX4_PORTS:
        return None
    endpoint, baud_key = PX4_PORTS[code]
    baud = integer(p.get(baud_key)) if baud_key else None
    # PX4 baud 0 is auto-detect; leave the rate to the receiver.
    return f"serial://{endpoint}" + (f"?baud={baud}" if baud else "")


def bits(p, key):
    return integer(p.num(key)) or 0


def heading_gnss(p, stack):
    """Dual-antenna heading or moving-baseline RTK evidence (EKF2_GPS_CTRL bit 3 is GNSS yaw)."""
    if stack == "px4":
        return bool(bits(p, "EKF2_GPS_CTRL") & 8) or (p.num("GPS_UBX_MODE") or 0) > 0
    types = {integer(p.first(*keys)) for keys in AP_TYPE_KEYS}
    return bool(types & AP_HEADING_TYPES) or integer(p.num("EK3_SRC1_YAW")) in (2, 3)


def gnss_plan(p, stack):
    """(present, dual, primary binding, secondary binding)."""
    if stack == "px4":
        first, second = (integer(p.num(k)) or 0 for k in ("GPS_1_CONFIG", "GPS_2_CONFIG"))
        offsets = axes("SENS_GPS1_OFF", ("X", "Y", "Z"))
        dual = second > 0 or bool(bits(p, "EKF2_GPS_CTRL") & 8) or any(p.num(k) for k in offsets)
        present = first > 0 or dual or any(p.has(k) for k in axes("EKF2_GPS_POS")) or p.num("EKF2_GPS_CTRL") > 0
        return (present, dual, px4_binding(p, "GPS_1_CONFIG") or "serial://gps1",
                px4_binding(p, "GPS_2_CONFIG") or "serial://gps2")
    ports = ap_serial(p, 5)
    types = [integer(p.first(*keys)) or 0 for keys in AP_TYPE_KEYS]
    # Full backups list GPS_POS2_* at zero even without a second receiver, so only an offset counts.
    second_arm = any(p.num(k) for k in axes("GPS_POS2"))
    # Stock firmware sets SERIAL3 and SERIAL4 to GPS, so an explicit second receiver type (0 = none) decides.
    explicit = any(p.has(k) for k in AP_TYPE_KEYS[1])
    dual = types[1] > 0 if explicit else len(ports) >= 2 or second_arm
    present = types[0] > 0 or dual or bool(ports) or any(p.has(k) for k in axes("GPS_POS1"))
    return (present, dual, ports[0] if ports else "serial://gps1", ports[1] if len(ports) > 1 else "serial://gps2")


def flow_plan(p, stack):
    keys = axes("EKF2_OF_POS") if stack == "px4" else axes("FLOW_POS")
    if stack == "px4":
        enabled = (p.num("EKF2_OF_CTRL") or 0) > 0 or bool(bits(p, "EKF2_AID_MASK") & 2)
    else:
        enabled = (p.num("FLOW_TYPE") or 0) > 0
    return enabled or any(p.num(k) for k in keys if p.has(k)), keys


def range_plan(p, stack):
    """(present, binding, lever-arm keys)."""
    if stack == "px4":
        keys = axes("EKF2_RNG_POS")
        binding = None
        for key in PX4_RANGE_CFG:
            if p.has(key) and (p.num(key) or 0) > 0:
                binding = px4_binding(p, key)
                break
        # EKF2_RNG_CTRL defaults to conditional use (1) on every vehicle, so only "always use" (2) counts.
        enabled = (binding is not None or any((p.num(k) or 0) > 0 for k in PX4_RANGE_EN if p.has(k))
                   or integer(p.num("EKF2_RNG_CTRL")) == 2 or integer(p.num("EKF2_HGT_REF")) == 2)
        return enabled or any(p.num(k) for k in keys if p.has(k)), binding, keys
    keys = axes("RNGFND1_POS")
    ports = ap_serial(p, 9)
    enabled = (p.num("RNGFND1_TYPE") or 0) > 0 or bool(ports)
    return enabled, ports[0] if ports else None, keys


def host_binding(definitions, host_kind, preferred, fallback):
    """`preferred` when the host board provides its bus, else a UART `fallback` the board can carry."""
    bus = preferred.partition("://")[0]
    return preferred if definitions["part_defs"][host_kind]["ports_provided"].get(bus, 0) > 0 else fallback


def payload_plan(p, domain):
    """(proximity LiDAR, VIO camera, subsea camera, DVL, gimbal) evidence, in mount order."""
    proximity = ((p.num("PRX1_TYPE") or 0) > 0 or (p.num("PRX_TYPE") or 0) > 0
                 or any(p.has(k) for k in axes("PRX1_POS")))
    viso = (p.num("VISO_TYPE") or 0) > 0 or any(p.has(k) for k in axes("VISO_POS"))
    vio = viso and domain in ("air", "ground")
    subsea = domain == "subsurface"
    return proximity, vio, subsea and not vio, subsea and viso, domain == "air" and (p.num("MNT1_TYPE") or 0) > 0


def cage_plan(p, stack, chassis_def, notes):
    cage = dict(chassis_def["default_safety_cage"])
    bounds = {axis: list(pair) for axis, pair in cage["bounds_m"].items()}
    if stack == "px4":
        radius, ceiling = p.num("GF_MAX_HOR_DIST"), p.num("GF_MAX_VER_DIST")
        action = p.get("GF_ACTION")
        armed = action is None or action > 0
    else:
        radius, ceiling = p.num("FENCE_RADIUS"), p.num("FENCE_ALT_MAX")
        enable = p.get("FENCE_ENABLE")
        armed = enable is None or enable > 0
    if max(radius, ceiling) > FENCE_LIMIT_M:
        notes.append(f"A geofence distance above {FENCE_LIMIT_M:g} m is not a usable cage bound, so it is ignored.")
        radius, ceiling = (v if v <= FENCE_LIMIT_M else 0. for v in (radius, ceiling))
    if stack == "px4" and action is not None and action > 0 and not (radius > 0 or ceiling > 0):
        notes.append(f"GF_ACTION {action:g} is armed without a positive GF_MAX_HOR_DIST or GF_MAX_VER_DIST, so no "
                     "distance geofence applies (the PX4 default; uploaded polygon fences are not parameters). The "
                     "rig cage stays disabled and the GF_ACTION difference is listed in param_audit.waived_findings.")
    elif stack == "px4" and action not in (None, 0, 2) and (radius > 0 or ceiling > 0):
        notes.append(f"GF_ACTION {action:g}: an enabled rig cage exports GF_ACTION 2, so the audit reports it.")
    if radius > 0:
        bounds["x"] = bounds["y"] = [-float(radius), float(radius)]
    if ceiling > 0:
        low = bounds["z"][0] if bounds["z"][0] < ceiling else ceiling - 1.
        bounds["z"] = [low, float(ceiling)]
    configured = radius > 0 or ceiling > 0
    if configured and armed and not (radius > 0 and ceiling > 0):
        notes.append("Only one geofence limit is positive; the other cage bound keeps the chassis default.")
    cage.update(bounds_m=bounds, enabled=bool(configured and armed))
    return cage


def safe_name(source_name):
    name = PurePosixPath(str(source_name).replace("\\", "/")).name
    name = "".join(c for c in name if c.isprintable())[:120]
    return name or "fc-params"


def reconstruct_rig(params_or_text, *, source_name="fc-params", asset_catalog=None):
    """Rebuild a rig, then run the six-rule DRC and the parameter audit against the source values."""
    definitions = asset_catalog if asset_catalog is not None else catalog()
    values, stack, text, load_note = load(params_or_text)
    p = Params(values)
    notes = [load_note] if load_note else []
    provenance = {}
    chassis = detect_chassis(p, stack, notes)
    chassis_def = definitions["chassis_defs"][chassis]
    deck = DECK_Z.get(chassis_def["domain"], 0.)
    limit = max(chassis_def["default_span_m"] * SPAN_FACTOR, MIN_MOUNT_LIMIT_M)
    typos, flags = [], []

    def arm(*names):
        return lever(p, *names, notes=notes, limit=limit, typos=typos)

    def default(xyz):
        return [xyz[0], xyz[1], xyz[2] + deck]

    parts = []

    def mount(pid, kind, label, xyz, source, rpy=(0, 0, 0), **kw):
        parts.append(part(pid, kind, xyz, rpy, label=label, **kw))
        provenance[pid] = dict(kind=kind, mount_xyz_m=source)
        for typo in typos:
            if typo["keys"] == source and "part_id" not in typo:
                # The raw entry stays visible while the 3D mount uses the camera-safe corrected value.
                typo["part_id"] = pid
                provenance[pid]["unit_typo_raw_xyz_m"] = typo["raw_xyz_m"]
                flags.extend(dict(kind="unit_typo", part_id=pid, limit_m=limit, **entry) for entry in typo["entries"])

    # Flight controller: model from serial port usage, mount from the IMU lever arm and board rotation.
    uarts = uart_peripherals(p, stack)
    fc_kind = "fc_h7_redundant" if uarts > 4 else "flight_controller"
    imu, imu_keys = arm(axes("EKF2_IMU_POS") if stack == "px4" else axes("INS_POS1"))
    rot_key = "SENS_BOARD_ROT" if stack == "px4" else "AHRS_ORIENTATION"
    code = integer(p.get(rot_key, 0))
    if code not in ROTATION_ANGLES:
        raw = p.get(rot_key)
        notes.append(f"{rot_key} {raw:g} is not a standard board rotation; the board is mounted level.")
        # The raw code goes to the DRC so frame_param_completeness flags it instead of passing silently.
        flags.append(dict(kind="board_rotation", part_id="fc-core", parameter=rot_key, raw_value=raw))
        code = 0
    mount("fc-core", fc_kind, definitions["part_defs"][fc_kind]["label"],
          imu if imu is not None else default(FC_MOUNT), imu_keys or "default_assumed", board_rpy(code))
    provenance["fc-core"].update(mount_rpy_deg=rot_key if p.has(rot_key) else "default_assumed",
                                 uart_peripherals=uarts)
    mount("battery", "battery", "Battery", default(BATTERY_MOUNT), "default_assumed",
          connected_to="fc-core", binding="power://main")

    # GNSS: lever arms, dual-receiver evidence and the exact serial port each receiver uses.
    present, dual, first_binding, second_binding = gnss_plan(p, stack)
    gnss_kind = "gnss_rtk_dualband" if heading_gnss(p, stack) else "gnss"
    if present:
        if stack == "px4":
            arms = [arm(axes("EKF2_GPS_POS"), axes("SENS_GPS0_OFF", ("X", "Y", "Z"))),
                    arm(axes("SENS_GPS1_OFF", ("X", "Y", "Z")))]
        else:
            arms = [arm(axes("GPS_POS1")), arm(axes("GPS_POS2"))]
        receivers = [("gnss-primary", "Primary GNSS", first_binding)]
        if dual:
            receivers.append(("gnss-secondary", "Secondary GNSS", second_binding))
        placed = []
        for i, (pid, label, binding) in enumerate(receivers):
            xyz, keys = arms[i]
            if xyz is None:
                if dual and i == 0 and arms[1][0] is None:
                    xyz = default([GNSS_MAST[0], DUAL_MAST_Y, GNSS_MAST[2]])
                elif dual and i == 1:
                    # Keep the default mast clear of the primary antenna, on the opposite side.
                    first_y = placed[0][1] if placed else DUAL_MAST_Y
                    y = first_y - 2 * DUAL_MAST_Y if first_y >= 0 else first_y + 2 * DUAL_MAST_Y
                    xyz = default([GNSS_MAST[0], y, GNSS_MAST[2]])
                else:
                    xyz = default(GNSS_MAST)
                notes.append(f"{pid}: no lever-arm parameter; mounted on a default mast (default_assumed).")
                keys = "default_assumed"
            elif not any(xyz):
                notes.append(f"{pid}: lever arm {keys} is [0, 0, 0], so the antenna sits on the IMU origin. "
                             "Measure the antenna offset and set it before flight.")
            placed.append(xyz)
            mount(pid, gnss_kind, label, xyz, keys, connected_to="fc-core", binding=binding)
            provenance[pid]["binding"] = binding
    else:
        notes.append("No GNSS parameter found; no receiver mounted.")

    enabled, keys = flow_plan(p, stack)
    if enabled:
        xyz, used = arm(keys)
        mount("flow-belly", "optical_flow", "Optical Flow", default(FLOW_MOUNT) if xyz is None else xyz,
              used or "default_assumed", connected_to="fc-core", binding="i2c://0x42")
    enabled, binding, keys = range_plan(p, stack)
    if enabled:
        xyz, used = arm(keys)
        if xyz is None:
            # Sit clear of any mounted optical-flow sensor's bounding box rather than overlapping it.
            flow_part = next((q for q in parts if q["kind"] == "optical_flow"), None)
            rx = max(RANGE_MOUNT[0], flow_part["mount_xyz_m"][0] + .055) if flow_part else RANGE_MOUNT[0]
            xyz = default([rx, RANGE_MOUNT[1], RANGE_MOUNT[2]])
        mount("rng-belly", "rangefinder_laser", "Downward Laser Altimeter", xyz, used or "default_assumed",
              connected_to="fc-core", binding=binding or "i2c://0x62")

    # Domain payloads: 360-degree proximity LiDAR, VIO camera, subsea camera and DVL, UAV gimbal.
    lidar, vio, rov_cam, dvl, gimbal = payload_plan(p, chassis_def["domain"])
    if lidar:
        xyz, used = arm(axes("PRX1_POS"))
        ports = ap_serial(p, AP_PROXIMITY)
        binding = ports[0] if ports else host_binding(definitions, fc_kind, "eth://lidar", "serial://lidar")
        mount("lidar-360", "lidar_dome_360", "360° Obstacle LiDAR", default(LIDAR_MOUNT) if xyz is None else xyz,
              used or "default_assumed", connected_to="fc-core", binding=binding, fov_deg=360.)
    if vio:
        xyz, used = arm(axes("VISO_POS"))
        mount("cam-vio", "camera", "Visual Odometry Camera", default(VIO_MOUNT) if xyz is None else xyz,
              used or "default_assumed", connected_to="fc-core",
              binding=host_binding(definitions, fc_kind, "csi://cam0", "serial://vio"))
    if rov_cam:
        mount("cam-rov", "camera", "Subsea Forward Camera", default(ROV_CAMERA_MOUNT), "default_assumed",
              connected_to="fc-core", binding=host_binding(definitions, fc_kind, "eth://rov-cam", "serial://rov-cam"))
    if dvl:
        xyz, used = arm(axes("VISO_POS"))
        mount("dvl-belly", "sonar", "Downward Acoustic DVL / Sonar", default(DVL_MOUNT) if xyz is None else xyz,
              used or "default_assumed", DOWNWARD_RPY, connected_to="fc-core", binding="serial://dvl")
    if gimbal:
        xyz, used = arm(axes("MNT1_POS"))
        ports = ap_serial(p, AP_GIMBAL)
        mount("gimbal-payload", "thermal_gimbal", "Stabilized EO/IR Gimbal",
              default(GIMBAL_MOUNT) if xyz is None else xyz, used or "default_assumed", connected_to="fc-core",
              binding=ports[0] if ports else "uart://gimbal")
    if chassis_def["domain"] == "ground" and (p.num("WENC_TYPE") or 0) > 0:
        notes.append("Wheel encoders enabled (WENC_TYPE); odometry comes from the wheels, not a mounted part.")

    cage = cage_plan(p, stack, chassis_def, notes)
    name = safe_name(source_name)
    digest = sha256(repr(sorted(values.items())).encode()).hexdigest()[:20]
    rig = normalize_rig(dict(rig_id=f"rig-recon-{digest}", name=f"Reconstructed · {name}"[:200], chassis=chassis,
                             authored_by="reconstruct", updated_at_ms=0, safety_cage=cage, parts=parts),
                        asset_catalog=definitions)
    audit = None
    if text is not None:
        try:
            audit = audit_fc_params(rig, text, asset_catalog=definitions)
        except ValueError as exc:
            notes.append(f"Parameter audit skipped: {exc}.")
    if audit is not None and stack == "px4" and (values.get("GF_ACTION") or 0) > 0 and not cage["enabled"]:
        # An armed GF_ACTION without distances enforces no distance fence, while the disabled rig cage exports
        # GF_ACTION 0. That difference comes from the cage model, not from drift, so it is listed, not failed.
        waived = [f for f in audit["findings"] if f["parameter"] == "GF_ACTION" and f["kind"] == "PARAM_FENCE_MISMATCH"]
        if waived:
            kept = [f for f in audit["findings"] if f not in waived]
            audit = dict(audit, findings=kept, passed=not kept, waived_findings=waived)
    drc = run_drc(rig, asset_catalog=definitions, param_audit=audit, source_flags=flags)
    recognized = sorted(p.used | {k for k in values if RECOGNIZED.fullmatch(k)})
    unit_typos = [dict(part_id=typo["part_id"], parameters=typo["keys"], unit_typo_raw_xyz_m=typo["raw_xyz_m"],
                       mount_xyz_m=typo["mount_xyz_m"], limit_m=limit, entries=typo["entries"])
                  for typo in typos if "part_id" in typo]
    return dict(schema=SCHEMA, source_name=name, detected_stack=stack, chassis=chassis, parameter_count=len(values),
                recognized_keys=recognized, notes=notes, provenance=provenance, rig=rig, drc_report=drc,
                param_audit=audit, unit_typos=unit_typos)


def can_reconstruct_from_params(params):
    """True when a mapping holds at least one airframe, board rotation, GNSS, serial or fence key."""
    if not isinstance(params, dict):
        return False
    keys = {k for k in clean_values(params)}
    keys |= {re.sub(r"^GPS([12])_POS_([XYZ])$", r"GPS_POS\1_\2", k) for k in keys}
    return any(RECOGNIZED.fullmatch(k) for k in keys)
