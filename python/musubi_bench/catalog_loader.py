"""Read the declarative vehicle and sensor catalog used by Studio and its builders."""

from contextlib import ExitStack
from copy import deepcopy
from functools import lru_cache
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
import stat
import unicodedata

from .asset_files import MAX_BYTES, directory, read_regular

SLUG = r"[a-z][a-z0-9_-]{1,40}"
DOMAINS = ("air", "ground", "surface", "subsurface", "space")
FOLDERS = {"chassis": "chassis", "part": "parts"}
BUILTIN = Path(__file__).with_name("catalog")
DISPLAY_ORDER = {
    "chassis": ("quadrotor", "hexacopter", "vtol", "fixed_wing", "ugv", "usv", "rov"),
    "part": ("compute_box", "flight_controller", "fc_h7_redundant", "gnss", "rtk_antenna", "gnss_rtk_dualband",
             "mcu_node", "camera", "thermal_gimbal", "lidar", "lidar_dome", "lidar_dome_360", "optical_flow",
             "rangefinder_laser", "sonar", "imu", "radio", "battery"),
}
MATERIALS = ("carbon", "alu", "anod", "shell", "bone", "graphite", "rubber", "pcb", "glass",
             "copper", "hull", "safety_orange", "buoyancy_yellow", "glow_white", "glow_cyan", "glow_green")
VOLUMES = ("frustum", "disc", "cone", "dome", "downward_beam", "axes")


class _RestrictedSurfaceGuard:
    """Checks public-surface inputs using one-way SHA-256 token digests and structural patterns."""

    _STRUCTURAL = re.compile(
        r"(?:EC-[0-9]{3}|UN-[0-9]{3}|CAP-[0-9]+|AUD2-[0-9]+|ADR-[0-9]+|SFA-[0-9]+|DR-[0-9]+|WP-[0-9A-Za-z]+|MUS-UX-[0-9]+)"
        r"|/(?:Users|home)/[A-Za-z0-9._-]+"
        r"|(?:(?:https?:)?//)(?:cdn|unpkg[.]|[^/\s]*[.]cdn[.]|(?:[^/\s]+[.])?jsdelivr[.]net)",
        re.IGNORECASE,
    )
    _SEEDS = frozenset({
        "073fda42901502379f0da7a0c065c0b2bcf51e9c32c60ee516986a90b9b75c85",
        "0ee603ebb966f667168341a7e4a43344ec77bfb2f98e406b774545a63c41f374",
        "12285f4a817fb42ceb4c3dfa6a0d4e3c1a7f3ba95e2dffc6c15e4eb42700fc68",
        "12bf27ab32f5645ab25fd69d3ae0945f41b1f5709edefbba82550a22a41b816b",
        "167a79b5d437ac9ac3dfcf4473bd2225e1caa82ad14e1171544b7ffef1322d07",
        "1a35b0d18d5277fa4478492d5c0c957cc866c8a6551ebb9b6627aa029b1ce1bf",
        "2de89d694c02929f8df30e8996e8fb9fbedee02c2a1384eb81a1431649e7acdf",
        "33ce7e9620130c47f65de4f96293208c46e566243fea3d2a5aaa6e39da390850",
        "43cd1b2de00174c2d32218a4deda8ff673f0f1b059ba1f001bf7d6e43bd57690",
        "495b93a386a436dc7ba0be4c6efe2c04139ec00d8612a51fe9494c0eaec13e78",
        "4b498dd7ed19ec8d323b3f90f735cbc7fecc91a2fafec7d5ea3da11229dc7bce",
        "4f5757942fb3e21605a28d348efe2b6dfacec0462102659a8f3a99223ff38f58",
        "4fb76e86260ddd089d972ea79c3a3739105877c9909ba9fc6f195873176406cb",
        "50e29c18e749f73dbe381cb0c9804420946ea7d5ed4f945e2496171a4b399540",
        "547415d6ee696b49b501ba8c79c1fc87ac4611bd73f281cd1d641d5b37047db3",
        "54a82c8dd0c37252a378cbe815b73d4f7037d015eabed5ff9ca4b089dbf01745",
        "59807cd9c1561be04fa3a4a6fb1d2db93dfb9ef0de08f55e785743a355917b49",
        "5c86f5a8ea4a73682e5779453c84840dfd51cd6f52b4f0b904a3c20deacaa96c",
        "6029ddf8a29cfed1f0bddc6c580d5217964dc654391b700f775496d9f65cf574",
        "620380dbf70857c10410a5aa1a6ac0c343ad530e43080b2a1a83f96d0241b458",
        "72c587b333c6200ca232f258bcc704f5fb66ed6cfc1c057d5abdb068713ce03b",
        "860f82fef7798956a8088ab1ff10714036976ceb07ee54e861dc4d304accc0fd",
        "87536995a3a613f00fbff1f32088a7c7dccd707752c1489d8f587d05e768cfbc",
        "8e3c3b3a84004a4539de68b8272d37b1920ee824ed8e2de2f58b3e67ed97f4d2",
        "975127ff8367d74344bdd03687ba6502235b0ffb8301977f0440ffc53606a6f3",
        "9c0abe51c6e6655d81de2d044d4fb194931f058c0426c67c7285d8f5657ed64a",
        "abd7cc9099b7d164777a47e21f31c7858aee5ca171cc50a1af25b1689b77cad3",
        "b19bbc3677e386edae8adc69a095a7045557566247cd85db38bc8c7db23fa0b7",
        "b4f2a332e8220cf9785dc550116d0b622ffc7f8cb8050ba16ace1db4d15f3497",
        "b7012b3778fb9e6d5d0104d6dd37b653b04faf208545ea6b77cb0861e1c9db2b",
        "bc2cd6a1b02b7aecaf96b82472b7cd1e226c6d8f71519663b98359512e03bea4",
        "c293ed2e8e15de5640375a877ad33327df6bcb895727ae87a8632c6e96051b5f",
        "c68fef1abac63a8353831df2718519fee1c4c16d63ff13bc473a65be02fb60bf",
        "ca13bb89e55b1f84294854f672eb14449e36628d68c0d620ca853e0e40186cda",
        "cb24956f20af11aa0511bc917f72d8ffee5ae1fed95c7f3ecb405604b7abd675",
        "cb58f57166350099bb20a0e0c1c60662564f63bb96cc7ccae86910d7088645a6",
        "d51019a0adca9549f33ad54e5cd1ec2f72a9d33d08b0f0280b7f7adecd98285a",
        "d6591debcc68be345f2edb3c124210859e4db2f7f69064167a351bf2f50f4f75",
        "dc9c5456c0bdded9c95206dc7712f4ca7c8c89ab27115084a76c6636470e7786",
        "deef137ebd877b9adeb0cc2df939dce7f05e8cc50aea2254321852be2d7c5c9c",
        "e8d9f8f6e653261f29e76960afba39d519bbd9b5f28a52a1f504ebac653a88f5",
        "e9024fbad2cf84db3aa7288df2d460ad24e6baac688f560385514b0980e08345",
        "ea38a742f090661fe69afe41a03646c9fada4566cd0444215d7665a12105153c",
        "f10fa1247c372e42ac51ab00f67a8da47d3ad846596dcd7d86cb17c074a879fa",
        "f42d007e1ffcbbfea614bd1d4163178bbca0f6574bbb0c09d960f7d0f940becc",
        "f88b4c55c427dedc69aaa61b715232641a6b4e8686c002c6eb7ba2e295fa60b8",
        "f9569d418119beba982c34c5dbe78e08a0340466819f1fc937279fff91f2e8d8",
    })

    @staticmethod
    @lru_cache(maxsize=65536)
    def _matches(token):
        return sha256(token.encode()).hexdigest() in _RestrictedSurfaceGuard._SEEDS

    def search(self, text):
        if self._STRUCTURAL.search(text):
            return True
        norm = unicodedata.normalize("NFKC", text)
        norm = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", norm).casefold()
        for line in norm.splitlines():
            words = re.findall(r"[a-z0-9]+", line)
            for width in (1, 2, 3):
                if any(self._matches(" ".join(g)) for g in zip(*(words[i:] for i in range(width)))):
                    return True
            for run in re.findall(r"[\u3400-\u9fff]+", line):
                for width in (2, 3, 4):
                    if any(self._matches(run[i : i + width]) for i in range(len(run) - width + 1)):
                        return True
        return None


PRIVATE = _RestrictedSurfaceGuard()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def keys(obj, required, optional=()):
    require(isinstance(obj, dict), "expected a JSON object")
    require(set(required) <= obj.keys(), "missing fields: " + ", ".join(sorted(set(required) - obj.keys())))
    require(not obj.keys() - set(required) - set(optional), "unsupported manifest field")


def num(value, field, *, positive=False):
    require(type(value) in (float, int) and -1e15 <= value <= 1e15, f"{field} must be a finite number in range")
    if positive:
        require(value > 0, f"{field} must be positive")
    return value


def vec(value, field, count=3, **kw):
    require(isinstance(value, list) and len(value) == count, f"{field} needs {count} coordinates")
    return [num(v, field, **kw) for v in value]


def text_field(value, field):
    require(isinstance(value, str) and value.strip() and len(value) <= 2048, f"invalid {field}")


def interval(pair, field):
    lo, hi = vec(pair, field, 2)
    require(lo < hi, f"{field} must be an increasing interval")
    return lo, hi


def endpoints(pair, field):
    require(isinstance(pair, list) and len(pair) == 2, f"{field} needs two points")
    return [vec(point, field) for point in pair]


def bounds(pair, field):
    lo, hi = endpoints(pair, field)
    require(all(a < b for a, b in zip(lo, hi)), f"invalid {field} bounds")
    return lo, hi


def inside(point, limits, field):
    for x, a, b in zip(point, *limits):
        require((x >= a or math.isclose(x, a, rel_tol=0, abs_tol=1e-12)) and
                (x <= b or math.isclose(x, b, rel_tol=0, abs_tol=1e-12)), f"{field} outside declared bounds")


SHAPES = {
    "box": ("size_m",), "cyl": ("radius_m", "height_m"), "cone": ("r0_m", "r1_m", "height_m"),
    "sphere": ("radius_m",), "rod": ("from_m", "to_m", "radius_m"),
    "wing": ("root_m", "tip_m", "span_m", "sweep_m", "dihedral_m", "side"),
}


def rotation_rows(rpy):
    roll, pitch, yaw = map(math.radians, rpy)
    # Body pitch raises +X. The Studio transform is Rz(yaw) Ry(-pitch) Rx(roll).
    cr, cp, cy = map(math.cos, (roll, -pitch, yaw))
    sr, sp, sy = map(math.sin, (roll, -pitch, yaw))
    return ((cy*cp, cy*sp*sr - sy*cr, cy*sp*cr + sy*sr),
            (sy*cp, sy*sp*sr + cy*cr, sy*sp*cr - cy*sr),
            (-sp, cp*sr, cp*cr))


def primitive_bounds(p):
    """Project the solid onto each body axis, including roll, pitch and yaw."""
    op = p["op"]
    if op == "rod":
        a, b = p["from_m"], p["to_m"]
        span = math.dist(a, b)
        # A circular end face is perpendicular to the rod's direction.
        unit = [(y - x) / span for x, y in zip(a, b)]
        dx, dy, dz = unit
        margin = [p["radius_m"] * n for n in (math.hypot(dy, dz), math.hypot(dx, dz), math.hypot(dx, dy))]
        return ([min(x, y) - r for x, y, r in zip(a, b, margin)],
                [max(x, y) + r for x, y, r in zip(a, b, margin)])

    pos = p["pos_m"]
    if op == "wing":
        # Quarter-chord anchors and the 12-percent airfoil used by the renderer.
        x, y, z = pos
        tip_x = x - p["sweep_m"]
        tip_y = y + p["side"] * p["span_m"]
        tip_z = z + p["dihedral_m"]
        root, tip = p["root_m"], p["tip_m"]
        return ([min(x - .75*root, tip_x - .75*tip), min(y, tip_y), min(z - .061*root, tip_z - .061*tip)],
                [max(x + .25*root, tip_x + .25*tip), max(y, tip_y), max(z + .061*root, tip_z + .061*tip)])

    lo, hi = [], []
    for center, row in zip(pos, rotation_rows(p.get("rpy_deg", [0, 0, 0]))):
        if op == "sphere":
            extent = p["radius_m"]
        elif op == "box":
            extent = sum(abs(v)*size/2 for v, size in zip(row, p["size_m"]))
        else:
            # Take the union of the two projected circular end faces.
            bottom = top = p.get("radius_m")
            if op == "cone":
                bottom, top = p["r0_m"], p["r1_m"]
            axial = row[2] * p["height_m"] / 2
            radial = math.hypot(row[0], row[1])
            lo.append(center + min(-axial - bottom*radial, axial - top*radial))
            hi.append(center + max(-axial + bottom*radial, axial + top*radial))
            continue
        lo.append(center - extent)
        hi.append(center + extent)
    return lo, hi


def primitive(p, limits):
    require(isinstance(p, dict) and isinstance(p.get("op"), str) and p["op"] in SHAPES, "unknown primitive op")
    op = p["op"]
    fields = SHAPES[op]
    position = () if op == "rod" else ("pos_m",)
    keys(p, ("op", "material", *position, *fields), ("rpy_deg",) if op in ("box", "cyl", "cone") else ())
    require(p["material"] in MATERIALS, "unknown primitive material")
    if "rpy_deg" in p:
        vec(p["rpy_deg"], "rpy_deg")
    for field in position + fields:
        value = p[field]
        if field in ("pos_m", "from_m", "to_m"):
            inside(vec(value, field), limits, field)
        elif field == "size_m":
            vec(value, field, positive=True)
        elif field == "side":
            require(type(value) is int and value in (-1, 1), "wing side must be 1 or -1")
        elif field in ("r0_m", "r1_m"):
            require(num(value, field) >= 0, "negative cone radius")
        else:
            num(value, field, positive=field not in ("sweep_m", "dihedral_m"))
    if op == "rod":
        require(p["from_m"] != p["to_m"], "rod endpoints coincide")
    if op == "cone":
        require(max(p["r0_m"], p["r1_m"]) > 0, "empty cone")
    lo, hi = primitive_bounds(p)
    inside(lo, limits, "primitive")
    inside(hi, limits, "primitive")


def cage_settings(cage):
    keys(cage, ("bounds_m", "enabled", "max_speed_mps", "max_tilt_deg", "max_divergence_m"))
    require(type(cage["enabled"]) is bool, "expected boolean cage.enabled")
    keys(cage["bounds_m"], "xyz")
    for axis, pair in cage["bounds_m"].items():
        interval(pair, axis)
    for key in ("max_speed_mps", "max_tilt_deg", "max_divergence_m"):
        require(num(cage[key], key) >= 0, f"negative {key}")


def chassis_fields(obj):
    require(obj["domain"] in DOMAINS, "invalid chassis domain")
    require(num(obj["default_span_m"], "default_span_m") >= .001, "chassis span below rig minimum")
    limits = bounds(obj["bounds_m"], "bounds_m")
    cage_settings(obj["default_safety_cage"])
    require(isinstance(obj["rotors"], list) and isinstance(obj["supports"], list), "expected rotor and support lists")
    for r in obj["rotors"]:
        keys(r, ("pos_m", "radius_m", "axis", "dir", "keepout_z_m"))
        inside(vec(r["pos_m"], "rotor position"), limits, "rotor")
        num(r["radius_m"], "rotor radius", positive=True)
        require(r["axis"] in ("x", "z") and type(r["dir"]) is int and r["dir"] in (-1, 1), "invalid rotor axis or direction")
        lo, hi = interval(r["keepout_z_m"], "rotor keep-out")
        require(lo <= 0 <= hi, "keep-out must include the rotor plane")
        axis = 2 if r["axis"] == "z" else 0
        hub = r["pos_m"]
        inside([x - r["radius_m"] if i != axis else x for i, x in enumerate(hub)], limits, "rotor disc")
        inside([x + r["radius_m"] if i != axis else x for i, x in enumerate(hub)], limits, "rotor disc")
    for s in obj["supports"]:
        if isinstance(s, dict) and "box_m" in s:
            keys(s, ("box_m",))
            points = bounds(s["box_m"], "support box")
        else:
            keys(s, ("seg_m", "radius_m"))
            points = endpoints(s["seg_m"], "support segment")
            require(points[0] != points[1], "support endpoints coincide")
            num(s["radius_m"], "support radius", positive=True)
        for point in points:
            inside(point, limits, "support")
    return limits


def part_fields(obj):
    half = vec(obj["half_extents_m"], "half_extents_m", positive=True)
    text_field(obj["category"], "category")
    require(type(obj["requires_wiring"]) is bool, "expected boolean requires_wiring")
    if obj["datum_hint"] is not None:
        text_field(obj["datum_hint"], "datum_hint")
    volume = obj["sensor_volume"]
    if volume is not None:
        keys(volume, ("kind",), ("default_fov_deg", "default_range_m", "elevation_deg"))
        require(volume["kind"] in (None, *VOLUMES), "invalid sensor volume")
        if volume["kind"] is not None:
            require("default_fov_deg" in volume and "default_range_m" in volume, "incomplete sensor volume")
        if "default_fov_deg" in volume:
            require(0 < num(volume["default_fov_deg"], "field of view") <= 360, "invalid field of view")
        if "default_range_m" in volume:
            num(volume["default_range_m"], "sensor range", positive=True)
        if "elevation_deg" in volume:
            lo, hi = interval(volume["elevation_deg"], "elevation")
            require(-90 <= lo < hi <= 90, "invalid elevation")
    return [-v for v in half], half


COMMON = ("schema", "slug", "label", "description", "primitives")
FIELDS = {
    "chassis": ("domain", "default_span_m", "bounds_m", "rotors", "supports", "default_safety_cage"),
    "part": ("category", "half_extents_m", "requires_wiring", "sensor_volume", "datum_hint"),
}


PHYSICAL = {
    "chassis": ("empty_mass_g", "max_thrust_g", "hover_power_w_per_kg", "cog_limit_m"),
    "part": ("mass_g", "power_w", "capacity_wh", "bus_kind", "ports_provided"),
}
PHYSICAL_OPTIONAL = {
    "chassis": (),
    "part": ("solar_power_w", "max_momentum_nms", "max_torque_nm", "downlink_kbps",
             "sun_exclusion_deg", "launch_grms_rating", "nominal_voltage_v"),
}
BUSES = ("uart", "can", "spi", "i2c", "csi", "eth", "usb", "power")
DOMAIN_MODEL = dict(air="quadrotor", ground="ugv", surface="usv", subsurface="rov", space="cubesat_6u_leo")
CATEGORY_MODEL = dict(compute="compute_box", avionics="flight_controller", navigation="gnss",
                      perception="camera", communications="radio", power="battery")


def physical_fields(obj, category):
    for key in PHYSICAL[category] + PHYSICAL_OPTIONAL[category]:
        if key not in obj:
            continue
        value = obj[key]
        if key == "ports_provided":
            require(isinstance(value, dict) and all(k in BUSES and type(n) is int and n >= 0
                    for k, n in value.items()), "invalid port counts")
        elif key == "bus_kind":
            require(value in (None, *BUSES), "invalid bus kind")
        elif key in PHYSICAL_OPTIONAL["part"]:
            if value is not None:
                require(num(value, key) >= 0, f"negative {key}")
                if key == "sun_exclusion_deg":
                    require(value <= 180, "sun_exclusion_deg must not exceed 180")
        elif key != "max_thrust_g" or value is not None:
            require(num(value, key, positive=category == "chassis") >= 0, f"negative {key}")


def validate_manifest(obj, category=None, slug=None):
    require(isinstance(obj, dict), "expected a manifest object")
    if category is None:
        category = next((k for k in FIELDS if obj.get("schema") == f"musubi.uxv.{k}/1"), None)
    require(category in FIELDS and obj.get("schema") == f"musubi.uxv.{category}/1", "unexpected manifest schema")
    keys(obj, COMMON + FIELDS[category], PHYSICAL[category] + PHYSICAL_OPTIONAL[category])
    physical_fields(obj, category)
    require(isinstance(obj["slug"], str) and re.fullmatch(SLUG, obj["slug"]), "invalid asset slug")
    require(slug is None or slug == obj["slug"], "asset slug must match its filename")
    require(not PRIVATE.search(json.dumps(obj, ensure_ascii=False)), "restricted public-surface text")
    for key in ("label", "description"):
        text_field(obj[key], key)
    limits = chassis_fields(obj) if category == "chassis" else part_fields(obj)
    shapes = obj["primitives"]
    require(isinstance(shapes, list) and 1 <= len(shapes) <= 96, "expected 1 to 96 primitives")
    for p in shapes:
        primitive(p, limits)
    return obj


def parse_asset(source):
    require(len(source.encode("utf-8")) <= MAX_BYTES, "asset exceeds 1 MiB")
    require(not PRIVATE.search(source), "restricted public-surface text")

    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs), "duplicate JSON field")
        return result

    try:
        return json.loads(source, object_pairs_hook=unique)
    except RecursionError as exc:
        raise ValueError("asset nested too deeply") from exc


def read_asset(path):
    require(not path.is_symlink() and path.is_file(), "expected a regular asset file")
    with path.open("rb") as stream:
        data = stream.read(MAX_BYTES + 1)
    require(len(data) <= MAX_BYTES, "asset exceeds 1 MiB")
    return data.decode("utf-8")


@lru_cache(maxsize=512)
def builtin_manifest(source, category, slug):
    # Cache by content so a new or edited checkout manifest is immediately visible.
    return validate_manifest(parse_asset(source), category, slug)


def overlay_rows(studio_dir, category):
    """Open the whole catalog path beneath the selected session without following links."""
    if not hasattr(os, "O_NOFOLLOW"):
        base = studio_dir / "catalog"
        folder = base / FOLDERS[category]
        for path in (studio_dir, base, folder):
            require(not path.is_symlink(), "catalog symlink refused")
            if not path.exists():
                return {}
            require(path.is_dir(), "expected catalog directory")
        rows = {}
        for path in sorted(folder.iterdir()):
            require(not path.is_symlink(), "asset symlink refused")
            if path.suffix == ".json":
                rows[path.stem] = validate_manifest(parse_asset(read_asset(path)), category, path.stem)
        return rows

    with ExitStack() as stack:
        try:
            root = stack.enter_context(directory(None, studio_dir))
            base = stack.enter_context(directory(root, "catalog"))
            folder = stack.enter_context(directory(base, FOLDERS[category]))
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise ValueError("expected catalog directories without symlinks") from exc
        rows = {}
        for name in sorted(os.listdir(folder)):
            info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            require(not stat.S_ISLNK(info.st_mode), "asset symlink refused")
            path = Path(name)
            if path.suffix == ".json":
                try:
                    source = read_regular(folder, name)
                except OSError as exc:
                    raise ValueError("unreadable catalog manifest") from exc
                rows[path.stem] = validate_manifest(parse_asset(source), category, path.stem)
        return rows


@lru_cache(maxsize=64)
def shipped_rows(category, signature):
    folder = BUILTIN / FOLDERS[category]
    return {stem: builtin_manifest(read_asset(folder / (stem + ".json")), category, stem)
            for stem, _, _ in signature}


def catalog(studio_dir=None):
    result = {}
    for category, plural in FOLDERS.items():
        folder = BUILTIN / plural
        require(not folder.is_symlink() and not BUILTIN.is_symlink(), "catalog symlink refused")
        sig = tuple((p.stem, p.stat().st_mtime_ns, p.stat().st_size)
                    for p in sorted(folder.iterdir()) if p.suffix == ".json")
        rows = deepcopy(shipped_rows(category, sig))
        require(set(DISPLAY_ORDER[category]) <= rows.keys(), "missing built-in catalog asset")
        shipped = rows.copy()
        if studio_dir is not None:
            directory = Path(studio_dir)
            require(not directory.is_symlink(), "studio directory symlink refused")
            rows.update(overlay_rows(directory, category))
        for slug, row in rows.items():
            if any(key not in row for key in PHYSICAL[category]):
                model = DOMAIN_MODEL[row["domain"]] if category == "chassis" else CATEGORY_MODEL.get(row["category"], "mcu_node")
                base = slug if slug in DISPLAY_ORDER[category] else model
                rows[slug] = {key: deepcopy(shipped[base][key]) for key in PHYSICAL[category] if key in shipped[base]} | row
        result[plural] = list(dict.fromkeys((*DISPLAY_ORDER[category], *rows)))
        result[category + "_defs"] = rows
    return result
