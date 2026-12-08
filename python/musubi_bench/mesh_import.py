"""Offline CAD mesh analysis: STL (binary / ASCII), Wavefront OBJ and glTF 2.0 (.gltf / .glb).

Everything here is pure standard library and read-only (egress=0): a glTF buffer must be embedded (a
`data:` URI or the GLB binary chunk); an external buffer URI is refused instead of fetched or opened.

`analyze_mesh` returns exact triangle statistics (welded vertex count, bounds, signed-tetrahedron volume and
centroid, edge-manifold watertightness) plus a 3 to 12 slice `box` / `cyl` / `sphere` proxy along the longest
bounding-box axis, so the WebGL2 Studio can draw a recognizable silhouette without loading the mesh itself.
`mesh_to_part_asset` turns the analysis into a `musubi.uxv.part/1` manifest that passes the asset checker.
"""

from __future__ import annotations

import base64
import binascii
import json
import math
from pathlib import Path
import re
import struct

from .catalog_loader import MATERIALS, SLUG, require, validate_manifest

SCHEMA = "musubi.uxv.mesh-analysis/1"
FORMATS = ("stl", "obj", "gltf", "glb")
FORMAT_LABELS = dict(stl="STL", obj="Wavefront OBJ", gltf="glTF 2.0", glb="glTF 2.0 binary (GLB)")
MAX_MESH_BYTES = 64 * 1024 * 1024
MAX_TRIANGLES = 2_000_000
GLB_MAGIC = 0x46546C67
GLB_JSON, GLB_BIN = 0x4E4F534A, 0x004E4942
# glTF accessor component types (struct code, byte size) and element widths.
COMPONENTS = {5120: ("b", 1), 5121: ("B", 1), 5122: ("h", 2), 5123: ("H", 2), 5125: ("I", 4), 5126: ("f", 4)}
WIDTHS = dict(SCALAR=1, VEC2=2, VEC3=3, VEC4=4, MAT2=4, MAT3=9, MAT4=16)
INDEX_TYPES = (5121, 5123, 5125)
# Vertices closer than this (meters, after scaling) are welded into one vertex for the edge check.
WELD_M = 1e-9
# A plate thinner than this still gets a drawable half extent (meters).
MIN_HALF_M = 5e-4
# Rounding of the proxy: primitives inward to 0.1 um, the part box outward by 1 um.
PROXY_DECIMALS = 7
PAD_M = 1e-6
# Open shells are weighed as a wall of this thickness instead of a closed volume.
SHELL_WALL_M = .002
MIN_SLICES, MAX_SLICES = 3, 12
# A slice whose section corners stay inside |u| + |v| <= ROUND_L1 (normalized) is drawn as a cylinder.
ROUND_L1 = 1.6
SPHERE_EXTENT_TOL, SPHERE_RADIAL_CV = .1, .05
NODE_DEPTH = 64
ASCII_NUMBER = re.compile(r"^[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")


# ----------------------------------------------------------------------------------------------- loading

def read_source(data_or_path, fmt=None):
    """(bytes, format hint, source name) for raw bytes, mesh text or a file path."""
    if isinstance(data_or_path, (bytes, bytearray, memoryview)):
        data = bytes(data_or_path)
        require(len(data) <= MAX_MESH_BYTES, "mesh exceeds 64 MiB")
        return data, fmt, None
    if isinstance(data_or_path, str):
        stripped = data_or_path.lstrip("\ufeff \t\r\n")
        inline = ("\n" in data_or_path or "\r" in data_or_path or len(data_or_path) > 4096
                  or stripped.startswith("{") or bool(re.match(r"^solid\s", stripped, re.IGNORECASE)))
        if inline:
            data = data_or_path.encode("utf-8")
            require(len(data) <= MAX_MESH_BYTES, "mesh exceeds 64 MiB")
            return data, fmt, None
    require(isinstance(data_or_path, (str, Path)), "expected mesh bytes, mesh text or a file path")
    path = Path(data_or_path)
    try:
        exists = path.is_file()
    except OSError:
        exists = False
    require(exists, "mesh file not found")
    require(path.stat().st_size <= MAX_MESH_BYTES, "mesh exceeds 64 MiB")
    with path.open("rb") as stream:
        data = stream.read(MAX_MESH_BYTES + 1)
    require(len(data) <= MAX_MESH_BYTES, "mesh exceeds 64 MiB")
    suffix = path.suffix.lower().lstrip(".")
    return data, fmt or (suffix if suffix in FORMATS else None), path.name


def binary_stl_count(data):
    """Triangle count when the byte size is exactly a binary STL (84 + 50 * count), else None."""
    if len(data) < 84:
        return None
    count = struct.unpack_from("<I", data, 80)[0]
    return count if 84 + count * 50 == len(data) else None


def detect_format(data):
    if len(data) >= 12 and struct.unpack_from("<I", data)[0] == GLB_MAGIC:
        return "glb"
    # A binary STL header may itself begin with "solid", so the exact size test runs first.
    if binary_stl_count(data) is not None:
        return "stl"
    head = data[:4096].lstrip(b"\xef\xbb\xbf \t\r\n")
    if head[:5].lower() == b"solid":
        return "stl"
    if head[:1] == b"{":
        return "gltf"
    if re.search(rb"(?m)^[ \t]*v[ \t]+[-+.0-9]", data[:1 << 20]):
        return "obj"
    raise ValueError("unrecognized mesh format (expected STL, OBJ, glTF or GLB)")


def finite_float(token, what):
    try:
        value = float(token)
    except (TypeError, ValueError):
        raise ValueError(f"invalid {what} coordinate") from None
    require(math.isfinite(value), f"non-finite {what} coordinate")
    return value


def stl_triangles(data):
    count = binary_stl_count(data)
    if count is not None:
        require(count <= MAX_TRIANGLES, "mesh exceeds the triangle limit")
        tris = []
        for row in struct.iter_unpack("<12fH", memoryview(data)[84:]):
            values = row[3:12]
            require(all(map(math.isfinite, values)), "non-finite binary STL coordinate")
            tris.append((values[0:3], values[3:6], values[6:9]))
        return tris
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("binary STL size does not match its triangle count") from None
    tris, loop, in_loop, started = [], [], False, False
    for number, raw in enumerate(text.splitlines(), 1):
        words = raw.split()
        if not words:
            continue
        head = words[0].lower()
        if head == "solid":
            started = True
        elif head == "outer":
            require(started and not in_loop, f"ASCII STL line {number}: unexpected outer loop")
            in_loop, loop = True, []
        elif head == "vertex":
            require(in_loop and len(words) == 4, f"ASCII STL line {number}: malformed vertex")
            require(all(ASCII_NUMBER.match(w) for w in words[1:]), f"ASCII STL line {number}: malformed vertex")
            loop.append(tuple(finite_float(w, "ASCII STL") for w in words[1:]))
        elif head == "endloop":
            require(in_loop and len(loop) == 3, f"ASCII STL line {number}: a facet needs exactly 3 vertices")
            tris.append(tuple(loop))
            require(len(tris) <= MAX_TRIANGLES, "mesh exceeds the triangle limit")
            in_loop = False
        elif head not in ("facet", "endfacet", "endsolid"):
            raise ValueError(f"ASCII STL line {number}: unexpected keyword")
    require(started and not in_loop, "truncated ASCII STL")
    return tris


def obj_triangles(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise ValueError("OBJ text is not UTF-8") from None
    vertices, tris = [], []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        head, *rest = line.split()
        if head == "v":
            require(len(rest) >= 3, f"OBJ line {number}: a vertex needs x y z")
            vertices.append(tuple(finite_float(w, "OBJ") for w in rest[:3]))
        elif head == "f":
            require(len(rest) >= 3, f"OBJ line {number}: a face needs at least 3 vertices")
            corners = []
            for token in rest:
                try:
                    index = int(token.split("/", 1)[0])
                except ValueError:
                    raise ValueError(f"OBJ line {number}: malformed face index") from None
                # Positive indices are 1-based; negative indices count back from the latest vertex.
                position = index - 1 if index > 0 else len(vertices) + index
                require(index != 0 and 0 <= position < len(vertices), f"OBJ line {number}: face index out of range")
                corners.append(vertices[position])
            # Convex N-gons are split as a fan around their first corner.
            for k in range(1, len(corners) - 1):
                tris.append((corners[0], corners[k], corners[k + 1]))
            require(len(tris) <= MAX_TRIANGLES, "mesh exceeds the triangle limit")
    require(tris, "OBJ has no faces")
    return tris


def glb_document(data):
    require(len(data) >= 20, "truncated GLB")
    magic, version, length = struct.unpack_from("<III", data)
    require(magic == GLB_MAGIC and version == 2, "expected a glTF 2.0 GLB container")
    require(length == len(data), "GLB length field does not match the file size")
    offset, doc, binary = 12, None, None
    while offset < length:
        require(offset + 8 <= length, "truncated GLB chunk header")
        size, kind = struct.unpack_from("<II", data, offset)
        start, end = offset + 8, offset + 8 + size
        require(end <= length, "truncated GLB chunk")
        if kind == GLB_JSON and doc is None:
            doc = parse_gltf_json(data[start:end])
        elif kind == GLB_BIN and binary is None:
            require(doc is not None, "GLB binary chunk precedes the JSON chunk")
            binary = data[start:end]
        offset = end
    require(doc is not None, "GLB has no JSON chunk")
    return doc, binary


def parse_gltf_json(raw):
    try:
        doc = json.loads(raw.decode("utf-8-sig"), parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ValueError("malformed glTF JSON") from None
    require(isinstance(doc, dict), "malformed glTF JSON")
    version = (doc.get("asset") or {}).get("version") if isinstance(doc.get("asset"), dict) else None
    require(isinstance(version, str) and version.startswith("2."), "expected glTF asset version 2.x")
    return doc


def items(doc, key):
    rows = doc.get(key, [])
    require(isinstance(rows, list) and all(isinstance(r, dict) for r in rows), f"malformed glTF {key}")
    return rows


def index_into(rows, value, what):
    require(type(value) is int and 0 <= value < len(rows), f"glTF {what} index out of range")
    return rows[value]


def count_field(row, key, default=None):
    value = row.get(key, default)
    require(type(value) is int and value >= 0, f"invalid glTF {key}")
    return value


class Gltf:
    """Bounds-checked accessor reads over embedded glTF buffers."""

    def __init__(self, doc, binary):
        self.doc, self.binary = doc, binary
        self.buffers, self.views, self.accessors = items(doc, "buffers"), items(doc, "bufferViews"), items(doc, "accessors")
        self.loaded = {}

    def buffer(self, index):
        if index not in self.loaded:
            row = index_into(self.buffers, index, "buffer")
            length = count_field(row, "byteLength")
            uri = row.get("uri")
            if uri is None:
                require(index == 0 and self.binary is not None, "glTF buffer has no data")
                data = self.binary
            else:
                require(isinstance(uri, str) and uri.startswith("data:"),
                        "external glTF buffer URIs are refused; embed the buffer (egress=0)")
                header, sep, payload = uri.partition(",")
                require(sep and header.endswith(";base64"), "glTF data URI must be base64")
                try:
                    data = base64.b64decode(payload, validate=True)
                except (binascii.Error, ValueError):
                    raise ValueError("invalid base64 in glTF data URI") from None
            require(len(data) >= length, "glTF buffer shorter than byteLength")
            self.loaded[index] = data[:length]
        return self.loaded[index]

    def read(self, index, types, components):
        acc = index_into(self.accessors, index, "accessor")
        require("sparse" not in acc, "sparse glTF accessors are not supported")
        kind, ctype = acc.get("type"), acc.get("componentType")
        require(kind in types and ctype in components, "unsupported glTF accessor type")
        count = count_field(acc, "count")
        require(count <= 3 * MAX_TRIANGLES, "glTF accessor exceeds the vertex limit")
        view = index_into(self.views, acc.get("bufferView"), "bufferView")
        data = self.buffer(view.get("buffer"))
        code, size = COMPONENTS[ctype]
        width = WIDTHS[kind]
        element = size * width
        stride = count_field(view, "byteStride", 0) or element
        require(stride >= element, "glTF byteStride smaller than the element")
        view_start = count_field(view, "byteOffset", 0)
        view_end = view_start + count_field(view, "byteLength")
        require(view_end <= len(data), "glTF bufferView outside its buffer")
        start = view_start + count_field(acc, "byteOffset", 0)
        require(count == 0 or start + stride * (count - 1) + element <= view_end, "glTF accessor outside its bufferView")
        layout = struct.Struct("<" + code * width)
        rows = [layout.unpack_from(data, start + i * stride) for i in range(count)]
        if ctype == 5126:
            require(all(math.isfinite(v) for row in rows for v in row), "non-finite glTF value")
        return rows


def mat_mul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(4)) for j in range(4)] for i in range(4)]


IDENTITY = [[1. if i == j else 0. for j in range(4)] for i in range(4)]


def node_matrix(node):
    if "matrix" in node:
        m = node["matrix"]
        require(isinstance(m, list) and len(m) == 16 and all(type(v) in (int, float) for v in m), "invalid node matrix")
        # glTF matrices are column-major.
        return [[float(m[col * 4 + row]) for col in range(4)] for row in range(4)]
    t = node.get("translation", [0, 0, 0])
    q = node.get("rotation", [0, 0, 0, 1])
    s = node.get("scale", [1, 1, 1])
    for value, size in ((t, 3), (q, 4), (s, 3)):
        require(isinstance(value, list) and len(value) == size and all(type(v) in (int, float) for v in value),
                "invalid node transform")
    x, y, z, w = q
    norm = math.sqrt(x * x + y * y + z * z + w * w) or 1.
    x, y, z, w = x / norm, y / norm, z / norm, w / norm
    rot = [[1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
           [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
           [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)]]
    return [[rot[i][0] * s[0], rot[i][1] * s[1], rot[i][2] * s[2], float(t[i])] for i in range(3)] + [[0., 0., 0., 1.]]


def apply(m, p):
    return tuple(m[i][0] * p[0] + m[i][1] * p[1] + m[i][2] * p[2] + m[i][3] for i in range(3))


def det3(m):
    return (m[0][0] * (m[1][1] * m[2][2] - m[1][2] * m[2][1])
            - m[0][1] * (m[1][0] * m[2][2] - m[1][2] * m[2][0])
            + m[0][2] * (m[1][0] * m[2][1] - m[1][1] * m[2][0]))


def primitive_triangles(gltf, prim, notes):
    mode = prim.get("mode", 4)
    if mode not in (4, 5, 6):
        notes.append(f"skipped a glTF point/line primitive (mode {mode})")
        return []
    attributes = prim.get("attributes")
    require(isinstance(attributes, dict) and "POSITION" in attributes, "glTF primitive has no POSITION")
    positions = gltf.read(attributes["POSITION"], ("VEC3",), (5126,))
    if "indices" in prim:
        order = [row[0] for row in gltf.read(prim["indices"], ("SCALAR",), INDEX_TYPES)]
        require(all(i < len(positions) for i in order), "glTF index outside POSITION")
    else:
        order = list(range(len(positions)))
    if mode == 4:
        corners = [order[i:i + 3] for i in range(0, len(order) - len(order) % 3, 3)]
    elif mode == 5:
        # Triangle strips alternate winding so every triangle keeps the strip's orientation.
        corners = [(order[i], order[i + 1], order[i + 2]) if i % 2 == 0 else (order[i + 1], order[i], order[i + 2])
                   for i in range(len(order) - 2)]
    else:
        corners = [(order[0], order[i], order[i + 1]) for i in range(1, len(order) - 1)]
    return [tuple(positions[i] for i in tri) for tri in corners]


def gltf_triangles(data, fmt, *, y_up_to_z_up=True):
    notes = []
    doc, binary = glb_document(data) if fmt == "glb" else (parse_gltf_json(data), None)
    gltf = Gltf(doc, binary)
    meshes, nodes, scenes = items(doc, "meshes"), items(doc, "nodes"), items(doc, "scenes")
    placed = []
    if scenes:
        scene = index_into(scenes, doc.get("scene", 0), "scene")
        roots = scene.get("nodes", [])
        require(isinstance(roots, list), "malformed glTF scene")
        stack = [(index_into(nodes, n, "node"), IDENTITY, 0, (n,)) for n in roots]
        while stack:
            node, parent, depth, path = stack.pop()
            require(depth <= NODE_DEPTH, "glTF node hierarchy too deep")
            world = mat_mul(parent, node_matrix(node))
            if "mesh" in node:
                placed.append((index_into(meshes, node["mesh"], "mesh"), world))
            children = node.get("children", [])
            require(isinstance(children, list), "malformed glTF node children")
            for child in reversed(children):
                require(child not in path, "glTF node hierarchy has a cycle")
                stack.append((index_into(nodes, child, "node"), world, depth + 1, path + (child,)))
    else:
        placed = [(mesh, IDENTITY) for mesh in meshes]
    tris = []
    for mesh, world in placed:
        prims = mesh.get("primitives", [])
        require(isinstance(prims, list) and all(isinstance(p, dict) for p in prims), "malformed glTF mesh")
        mirrored = det3(world) < 0
        for prim in prims:
            for tri in primitive_triangles(gltf, prim, notes):
                pts = tuple(apply(world, p) for p in tri)
                tris.append((pts[0], pts[2], pts[1]) if mirrored else pts)
                require(len(tris) <= MAX_TRIANGLES, "mesh exceeds the triangle limit")
    require(tris, "glTF has no triangle geometry")
    if y_up_to_z_up:
        # glTF is +Y up, +Z front, -X right. Musubi bodies are FLU: +X forward, +Y left, +Z up.
        tris = [tuple((p[2], p[0], p[1]) for p in tri) for tri in tris]
        notes.append("converted glTF +Y-up axes to the FLU body frame (+X forward, +Y left, +Z up)")
    return tris, notes


def scale_vector(scale):
    if isinstance(scale, (int, float)) and not isinstance(scale, bool):
        values = (float(scale),) * 3
    else:
        require(isinstance(scale, (list, tuple)) and len(scale) == 3, "scale needs one or three factors")
        values = tuple(float(v) for v in scale)
    require(all(math.isfinite(v) and v != 0 for v in values), "scale factors must be finite and nonzero")
    return values


def load_mesh_triangles(data_or_path, *, fmt=None, scale=1.0, y_up_to_z_up=True):
    """(triangles in meters, format, source name, notes) after optional per-axis scaling."""
    data, hint, name = read_source(data_or_path, fmt)
    fmt = (hint or detect_format(data)).lower()
    require(fmt in FORMATS, "unsupported mesh format")
    notes = []
    if fmt == "stl":
        tris = stl_triangles(data)
    elif fmt == "obj":
        tris = obj_triangles(data)
    else:
        tris, notes = gltf_triangles(data, fmt, y_up_to_z_up=y_up_to_z_up)
    require(tris, "mesh has no triangles")
    sx, sy, sz = scale_vector(scale)
    if (sx, sy, sz) != (1., 1., 1.):
        tris = [tuple((p[0] * sx, p[1] * sy, p[2] * sz) for p in tri) for tri in tris]
        if sx * sy * sz < 0:
            # A mirroring scale flips every triangle's winding; restore outward orientation.
            tris = [(a, c, b) for a, b, c in tris]
    return [tuple(tuple(map(float, p)) for p in tri) for tri in tris], fmt, name, notes


# ---------------------------------------------------------------------------------------------- analysis

def sub(a, b):
    return (a[0] - b[0], a[1] - b[1], a[2] - b[2])


def cross(a, b):
    return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])


def dot(a, b):
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def clean(value, digits=9):
    return round(value, digits) + 0.


def weld(tris):
    """Indexed triangles over welded vertices (exact up to WELD_M)."""
    ids, indexed = {}, []
    for tri in tris:
        corners = []
        for p in tri:
            key = tuple(round(c / WELD_M) for c in p)
            corners.append(ids.setdefault(key, len(ids)))
        indexed.append(tuple(corners))
    return indexed, len(ids)


def edge_report(indexed):
    """Watertight when every undirected edge joins exactly two triangles with opposite orientation."""
    directed, degenerate = {}, 0
    for a, b, c in indexed:
        if a == b or b == c or a == c:
            degenerate += 1
            continue
        for edge in ((a, b), (b, c), (c, a)):
            directed[edge] = directed.get(edge, 0) + 1
    undirected = {}
    for (u, v), n in directed.items():
        key = (u, v) if u < v else (v, u)
        undirected[key] = undirected.get(key, 0) + n
    boundary = sum(n == 1 for n in undirected.values())
    nonmanifold = sum(n > 2 for n in undirected.values())
    oriented = all(n == 1 and directed.get((v, u)) == 1 for (u, v), n in directed.items())
    return dict(watertight=bool(directed) and oriented and not boundary and not nonmanifold,
                boundary_edge_count=boundary, non_manifold_edge_count=nonmanifold,
                consistently_oriented=oriented, degenerate_triangles=degenerate)


def clip(polygon, axis, limit, keep_above):
    """Sutherland-Hodgman clip of a polygon against one axis-aligned plane."""
    out = []
    n = len(polygon)
    for i in range(n):
        a, b = polygon[i], polygon[(i + 1) % n]
        da, db = a[axis] - limit, b[axis] - limit
        ina, inb = (da >= 0) if keep_above else (da <= 0), (db >= 0) if keep_above else (db <= 0)
        if ina:
            out.append(a)
        if ina != inb:
            t = da / (da - db)
            out.append(tuple(a[k] + (b[k] - a[k]) * t for k in range(3)))
    return out


def slice_sections(tris, axis, lo, span, count):
    """Per slab: the cross-section points (u, v) of every triangle clipped to that slab (empty if it has no depth)."""
    u, v = [k for k in range(3) if k != axis]
    width = span / count
    sections = [[] for _ in range(count)]
    for tri in tris:
        values = [p[axis] for p in tri]
        first = max(0, min(count - 1, int((min(values) - lo) / width)))
        last = max(0, min(count - 1, int((max(values) - lo) / width)))
        for k in range(first, last + 1):
            s0, s1 = lo + k * width, lo + (k + 1) * width
            if first == last:
                polygon = list(tri)
            else:
                polygon = clip(clip(list(tri), axis, s0, True), axis, s1, False)
            sections[k].extend((p[u], p[v], p[axis]) for p in polygon)
    # A slab that only touches material on one of its faces (a cap lying exactly on the slab boundary) holds no
    # volume: keep a section only when its clipped material has thickness along the slicing axis.
    return [[(a, b) for a, b, _ in pts] if pts and max(p[2] for p in pts) - min(p[2] for p in pts) > 1e-6 * width
            else [] for pts in sections]


def round_in(value):
    return math.floor(value * 10 ** PROXY_DECIMALS) / 10 ** PROXY_DECIMALS


def subdivide_shape(shape, axis):
    """Split one box or cylinder slice in half along `axis` when sparse geometry occupies fewer than 3 slabs."""
    op = shape["op"]
    span = shape["height_m"] if op == "cyl" else (2 * shape["radius_m"] if op == "sphere" else shape["size_m"][axis])
    quarter = span / 4
    halves = []
    for sign in (-1., 1.):
        part = dict(shape, pos_m=list(shape["pos_m"]))
        part["pos_m"][axis] += sign * quarter
        if op == "cyl":
            part["height_m"] = span / 2
        elif op == "box":
            part["size_m"] = list(shape["size_m"])
            part["size_m"][axis] = max(span / 2, 2 * MIN_HALF_M)
        else:
            part["radius_m"] = span / 4
        halves.append(part)
    return halves


def proxy(tris, lo, hi, center, *, material="shell", spherical=False):
    """3 to 12 slices along the longest axis, each a box, an axis-aligned cylinder or a sphere."""
    ext = [h - l for l, h in zip(lo, hi)]
    require(max(ext) > 0, "degenerate zero-extent mesh")
    axis = max(range(3), key=lambda k: (ext[k], -k))
    u, v = [k for k in range(3) if k != axis]
    half = [max(e / 2, MIN_HALF_M) for e in ext]
    aspect = ext[axis] / max(ext[u], ext[v], 1e-12)
    count = max(MIN_SLICES, min(MAX_SLICES, math.ceil(MIN_SLICES * aspect - 1e-9)))
    rpy = {0: [0, -90, 0], 1: [90, 0, 0], 2: None}[axis]
    while True:
        sections = slice_sections(tris, axis, lo[axis], ext[axis], count)
        shapes = []
        width = ext[axis] / count
        for k, pts in enumerate(sections):
            if not pts:
                continue
            us, vs = [p[0] for p in pts], [p[1] for p in pts]
            u0, u1, v0, v1 = min(us), max(us), min(vs), max(vs)
            hu, hv = (u1 - u0) / 2, (v1 - v0) / 2
            uc, vc = (u0 + u1) / 2 - center[u], (v0 + v1) / 2 - center[v]
            ac = lo[axis] + (k + .5) * width - center[axis]
            l1 = max((abs(a - (u0 + u1) / 2) / hu if hu > 0 else 0.) + (abs(b - (v0 + v1) / 2) / hv if hv > 0 else 0.)
                     for a, b in pts)
            round_section = hu > 0 and hv > 0 and .8 <= hu / hv <= 1.25 and l1 <= ROUND_L1
            pos = [0., 0., 0.]
            pos[axis], pos[u], pos[v] = ac, uc, vc
            room_u, room_v = half[u] - abs(uc), half[v] - abs(vc)
            if round_section and spherical:
                radius = min((hu + hv) / 2, room_u, room_v, half[axis] - abs(ac))
                shape = dict(op="sphere", pos_m=pos, radius_m=radius)
            elif round_section:
                radius = min((hu + hv) / 2, room_u, room_v)
                shape = dict(op="cyl", pos_m=pos, radius_m=radius, height_m=width)
                if rpy:
                    shape["rpy_deg"] = list(rpy)
            else:
                size = [0., 0., 0.]
                size[axis], size[u], size[v] = width, max(2 * hu, 2 * MIN_HALF_M), max(2 * hv, 2 * MIN_HALF_M)
                shape = dict(op="box", pos_m=pos, size_m=size)
            shapes.append(shape)
        if len(shapes) >= MIN_SLICES or count == MAX_SLICES:
            break
        count = min(MAX_SLICES, count * 2)
    require(shapes, "mesh is too sparse for a slice proxy")
    while len(shapes) < MIN_SLICES:
        idx = max(range(len(shapes)), key=lambda i: (
            shapes[i]["height_m"] if shapes[i]["op"] == "cyl"
            else 2 * shapes[i]["radius_m"] if shapes[i]["op"] == "sphere"
            else shapes[i]["size_m"][axis]))
        shapes[idx:idx + 1] = subdivide_shape(shapes[idx], axis)
    shapes.sort(key=lambda s: s["pos_m"][axis])
    out = []
    for shape in shapes:
        row = dict(op=shape["op"], pos_m=[round(c, PROXY_DECIMALS) + 0. for c in shape["pos_m"]], material=material)
        for key in ("radius_m", "height_m"):
            if key in shape:
                row[key] = max(round_in(shape[key]), 10 ** -PROXY_DECIMALS)
        if "size_m" in shape:
            row["size_m"] = [max(round_in(s), 10 ** -PROXY_DECIMALS) for s in shape["size_m"]]
        if "rpy_deg" in shape:
            row["rpy_deg"] = shape["rpy_deg"]
        out.append(row)
    return "xyz"[axis], out


def analyze_triangles(tris, *, density_g_cm3=1.25, fmt="stl", source_name=None, notes=(), material="shell"):
    require(isinstance(density_g_cm3, (int, float)) and not isinstance(density_g_cm3, bool)
            and math.isfinite(density_g_cm3) and density_g_cm3 > 0, "density must be a positive number")
    require(material in MATERIALS, "unknown primitive material")
    require(tris, "mesh has no triangles")
    notes = list(notes)
    lo = [min(p[k] for tri in tris for p in tri) for k in range(3)]
    hi = [max(p[k] for tri in tris for p in tri) for k in range(3)]
    center = [(a + b) / 2 for a, b in zip(lo, hi)]
    indexed, vertex_count = weld(tris)
    edges = edge_report(indexed)
    signed = area = 0.
    moment = [0., 0., 0.]
    surface = [0., 0., 0.]
    for tri in tris:
        a, b, c = (sub(p, center) for p in tri)
        normal = cross(sub(b, a), sub(c, a))
        tri_area = math.sqrt(dot(normal, normal)) / 2
        area += tri_area
        volume = dot(a, cross(b, c)) / 6
        signed += volume
        for k in range(3):
            moment[k] += volume * (a[k] + b[k] + c[k]) / 4
            surface[k] += tri_area * (a[k] + b[k] + c[k]) / 3
    inverted = signed < 0
    if inverted and edges["watertight"]:
        notes.append("triangle winding points inward; volume reported as its magnitude")
    closed = edges["watertight"] and abs(signed) > 0
    if closed:
        centroid = [center[k] + moment[k] / signed for k in range(3)]
        mass, basis = abs(signed) * 1e6 * density_g_cm3, "closed_volume"
    else:
        centroid = [center[k] + (surface[k] / area if area else 0.) for k in range(3)]
        mass, basis = area * SHELL_WALL_M * 1e6 * density_g_cm3, "open_surface_shell_2mm"
        notes.append("mesh is not watertight; mass estimated as a 2 mm shell over its surface area")
    ext = [h - l for l, h in zip(lo, hi)]
    radii = [math.dist(p, center) for tri in tris for p in tri]
    mean_r = sum(radii) / len(radii)
    cv = math.sqrt(sum((r - mean_r) ** 2 for r in radii) / len(radii)) / mean_r if mean_r else 1.
    spherical = (min(ext) > 0 and max(ext) / min(ext) <= 1 + SPHERE_EXTENT_TOL and cv <= SPHERE_RADIAL_CV)
    axis, primitives = proxy(tris, lo, hi, center, material=material, spherical=spherical)
    ops = {p["op"] for p in primitives}
    shape = "spherical" if spherical else "round" if ops == {"cyl"} else "prismatic" if ops == {"box"} else "mixed"
    return dict(schema=SCHEMA, format=fmt, format_label=FORMAT_LABELS[fmt], source_name=source_name,
                triangle_count=len(tris), vertex_count=vertex_count,
                degenerate_triangles=edges["degenerate_triangles"],
                bounds_m=[[clean(v) for v in lo], [clean(v) for v in hi]],
                center_xyz_m=[clean(v) for v in center],
                half_extents_m=[clean(max(e / 2, MIN_HALF_M)) for e in ext],
                size_m=[clean(e) for e in ext], surface_area_m2=clean(area, 12),
                volume_m3=clean(abs(signed), 12), signed_volume_m3=clean(signed, 12),
                centroid_xyz_m=[clean(v) for v in centroid], watertight=edges["watertight"],
                boundary_edge_count=edges["boundary_edge_count"],
                non_manifold_edge_count=edges["non_manifold_edge_count"], inverted_winding=inverted and closed,
                density_g_cm3=density_g_cm3, mass_g=round(mass, 3), mass_basis=basis,
                principal_axis=axis, proxy_shape=shape, primitive_frame="bounds center (part-local)",
                primitives=primitives, notes=notes)


def analyze_mesh(data_or_path, *, fmt: str | None = None, scale: float | tuple[float, float, float] = 1.0,
                 density_g_cm3: float = 1.25, y_up_to_z_up: bool = True, material: str = "shell") -> dict:
    """Exact statistics and a Studio slice proxy for one STL, OBJ, glTF or GLB mesh (meters after `scale`)."""
    tris, fmt, name, notes = load_mesh_triangles(data_or_path, fmt=fmt, scale=scale, y_up_to_z_up=y_up_to_z_up)
    report = analyze_triangles(tris, density_g_cm3=density_g_cm3, fmt=fmt, source_name=name, notes=notes,
                               material=material)
    report["scale"] = list(scale_vector(scale))
    return report


PART_OPTIONS = ("fmt", "scale", "density_g_cm3", "y_up_to_z_up", "material", "description", "mass_g", "capacity_wh",
                "ports_provided", "requires_wiring", "sensor_volume", "datum_hint")


def mesh_to_part_asset(data_or_path, *, slug: str, label: str, category: str = "perception",
                       bus_kind: str | None = "eth", power_w: float = 5.0, **kwargs) -> dict:
    """A complete `musubi.uxv.part/1` manifest whose primitives are the mesh slice proxy."""
    unknown = sorted(set(kwargs) - set(PART_OPTIONS))
    if unknown:
        raise TypeError("unexpected mesh_to_part_asset option(s): " + ", ".join(unknown))
    require(isinstance(slug, str) and re.fullmatch(SLUG, slug), "invalid asset slug")
    analysis = analyze_mesh(data_or_path, **{k: kwargs[k] for k in ("fmt", "scale", "density_g_cm3",
                                                                     "y_up_to_z_up", "material") if k in kwargs})
    # The primitives are centered on the bounds center, so the part box is the mesh's own half size.
    half = [math.ceil(h * 1e6) / 1e6 + PAD_M for h in analysis["half_extents_m"]]
    description = kwargs.get("description") or (
        f"Imported {analysis['format_label']} mesh proxy: {analysis['triangle_count']} triangles, "
        f"{'watertight' if analysis['watertight'] else 'open'} surface, {len(analysis['primitives'])} "
        f"{analysis['proxy_shape']} slices along {analysis['principal_axis'].upper()}.")
    manifest = dict(schema="musubi.uxv.part/1", slug=slug, label=label, description=description,
                    category=category, mass_g=round(kwargs.get("mass_g", analysis["mass_g"]), 3),
                    power_w=power_w, capacity_wh=kwargs.get("capacity_wh", 0), bus_kind=bus_kind,
                    ports_provided=kwargs.get("ports_provided", {}), half_extents_m=half,
                    requires_wiring=kwargs.get("requires_wiring", bus_kind is not None),
                    sensor_volume=kwargs.get("sensor_volume"), datum_hint=kwargs.get("datum_hint"),
                    primitives=analysis["primitives"])
    return validate_manifest(manifest, "part", slug)
