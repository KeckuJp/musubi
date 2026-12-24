"""CAD mesh / URDF import and the headless four-domain SITL closed-loop harness.

Every test runs the real code on real geometry, kinematics, files and simulations: analytic meshes written as
binary / ASCII STL, OBJ, glTF and GLB bytes; URDF kinematic chains with known SE(3) compositions; mesh files and
symlinks on disk; and closed-loop missions whose outcome must move in the physically expected direction.
"""

import ast
import json
import math
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import sys
import tempfile
import unittest

from musubi_bench.asset_builder import check_asset
from musubi_bench.catalog_loader import PRIVATE, catalog, primitive_bounds, rotation_rows, validate_manifest
from musubi_bench.drc import run_drc
from musubi_bench.fc_params import export_rig_config
from musubi_bench.log_xray import inspect_log
from musubi_bench.mesh_import import analyze_mesh, mesh_to_part_asset
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.studio_store import StudioStore
from musubi_bench.sitl_harness import (EVENT_KINDS, FAULT_KINDS, SCHEMA, compare_sitl_revisions,
                                       run_sitl_verification)
from musubi_bench.urdf_import import classify, import_urdf, merged_catalog

ROOT = Path(__file__).resolve().parents[2]
OWNED = ("python/musubi_bench/mesh_import.py", "python/musubi_bench/urdf_import.py",
         "python/musubi_bench/sitl_harness.py", "docs/cad-and-sitl-loop.md",
         "tests/bench/test_phase11_cad_and_sitl.py")
MODULES = OWNED[:3]


# ------------------------------------------------------------------------------------------ geometry fixtures

def box_triangles(a, b, c, center=(0., 0., 0.)):
    """Outward-wound triangles of the box [-a, a] x [-b, b] x [-c, c] around center."""
    cx, cy, cz = center

    def v(x, y, z):
        return (cx + x * a, cy + y * b, cz + z * c)

    quads = [  # each quad counter-clockwise seen from outside
        (v(1, -1, -1), v(1, 1, -1), v(1, 1, 1), v(1, -1, 1)),
        (v(-1, -1, -1), v(-1, -1, 1), v(-1, 1, 1), v(-1, 1, -1)),
        (v(-1, 1, -1), v(-1, 1, 1), v(1, 1, 1), v(1, 1, -1)),
        (v(-1, -1, -1), v(1, -1, -1), v(1, -1, 1), v(-1, -1, 1)),
        (v(-1, -1, 1), v(1, -1, 1), v(1, 1, 1), v(-1, 1, 1)),
        (v(-1, -1, -1), v(-1, 1, -1), v(1, 1, -1), v(1, -1, -1)),
    ]
    return [t for q in quads for t in ((q[0], q[1], q[2]), (q[0], q[2], q[3]))]


def cylinder_triangles(radius, height, n=48):
    tris = []
    for i in range(n):
        a0, a1 = 2 * math.pi * i / n, 2 * math.pi * (i + 1) / n
        p0 = (radius * math.cos(a0), radius * math.sin(a0))
        p1 = (radius * math.cos(a1), radius * math.sin(a1))
        top, bottom = height / 2, -height / 2
        tris.append(((0., 0., top), (p0[0], p0[1], top), (p1[0], p1[1], top)))
        tris.append(((0., 0., bottom), (p1[0], p1[1], bottom), (p0[0], p0[1], bottom)))
        tris.append(((p0[0], p0[1], bottom), (p1[0], p1[1], bottom), (p1[0], p1[1], top)))
        tris.append(((p0[0], p0[1], bottom), (p1[0], p1[1], top), (p0[0], p0[1], top)))
    return tris


def sphere_obj(radius, rings=18, segments=36):
    """A UV sphere as OBJ text with shared vertices (poles are single vertices)."""
    verts = [(0., 0., radius)]
    for i in range(1, rings):
        theta = math.pi * i / rings
        for j in range(segments):
            phi = 2 * math.pi * j / segments
            verts.append((radius * math.sin(theta) * math.cos(phi), radius * math.sin(theta) * math.sin(phi),
                          radius * math.cos(theta)))
    verts.append((0., 0., -radius))

    def ring(i, j):
        return 2 + (i - 1) * segments + j % segments

    faces = [(1, ring(1, j), ring(1, j + 1)) for j in range(segments)]
    for i in range(1, rings - 1):
        for j in range(segments):
            faces.append((ring(i, j), ring(i + 1, j), ring(i + 1, j + 1), ring(i, j + 1)))
    south = len(verts)
    faces += [(south, ring(rings - 1, j + 1), ring(rings - 1, j)) for j in range(segments)]
    return ("".join(f"v {x!r} {y!r} {z!r}\n" for x, y, z in verts)
            + "".join("f " + " ".join(map(str, f)) + "\n" for f in faces))


def binary_stl(tris, header=b"binary"):
    head = header.ljust(80, b"\0")[:80]
    body = b"".join(struct.pack("<12fH", 0, 0, 0, *t[0], *t[1], *t[2], 0) for t in tris)
    return head + struct.pack("<I", len(tris)) + body


def ascii_stl(tris):
    lines = ["solid probe"]
    for t in tris:
        lines += ["  facet normal 0 0 0", "    outer loop"]
        lines += [f"      vertex {x!r} {y!r} {z!r}" for x, y, z in t]
        lines += ["    endloop", "  endfacet"]
    return ("\n".join(lines + ["endsolid probe"]) + "\n").encode()


def f32(v):
    return struct.unpack("<f", struct.pack("<f", v))[0]


def indexed(tris):
    verts, index, order = [], {}, []
    for t in tris:
        for p in t:
            key = tuple(map(f32, p))
            if key not in index:
                index[key] = len(verts)
                verts.append(key)
            order.append(index[key])
    return verts, order


def gltf_parts(tris, node=None):
    verts, order = indexed(tris)
    positions = b"".join(struct.pack("<3f", *v) for v in verts)
    indices = b"".join(struct.pack("<H", i) for i in order)
    binary = positions + indices
    doc = dict(asset=dict(version="2.0"), scene=0, scenes=[dict(nodes=[0])],
               nodes=[dict(mesh=0, **(node or {}))],
               meshes=[dict(primitives=[dict(attributes=dict(POSITION=0), indices=1, mode=4)])],
               bufferViews=[dict(buffer=0, byteOffset=0, byteLength=len(positions)),
                            dict(buffer=0, byteOffset=len(positions), byteLength=len(indices))],
               accessors=[dict(bufferView=0, componentType=5126, count=len(verts), type="VEC3"),
                          dict(bufferView=1, componentType=5123, count=len(order), type="SCALAR")],
               buffers=[dict(byteLength=len(binary))])
    return doc, binary


def gltf_text(tris, node=None):
    import base64
    doc, binary = gltf_parts(tris, node)
    doc["buffers"][0]["uri"] = "data:application/octet-stream;base64," + base64.b64encode(binary).decode()
    return json.dumps(doc).encode()


def glb(tris, node=None):
    doc, binary = gltf_parts(tris, node)
    text = json.dumps(doc).encode()
    text += b" " * (-len(text) % 4)
    body = binary + b"\0" * (-len(binary) % 4)
    total = 12 + 8 + len(text) + 8 + len(body)
    return (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(text), 0x4E4F534A) + text
            + struct.pack("<II", len(body), 0x004E4942) + body)


# --------------------------------------------------------------------------------------------- URDF fixtures

def joint(name, parent, child, xyz="0 0 0", rpy="0 0 0", kind="fixed"):
    return (f'<joint name="{name}" type="{kind}"><parent link="{parent}"/><child link="{child}"/>'
            f'<origin xyz="{xyz}" rpy="{rpy}"/></joint>')


def robot(name, *body):
    return f'<?xml version="1.0"?>\n<robot name="{name}">\n' + "\n".join(body) + "\n</robot>\n"


def link(name, inner=""):
    return f'<link name="{name}">{inner}</link>'


CHAIN = robot(
    "survey_quad",
    link("base_link", '<inertial><mass value="1.1"/></inertial>'),
    link("fc_link", '<inertial><mass value="0.05"/></inertial>'),
    joint("fc_joint", "base_link", "fc_link", "0 0 0.02"),
    link("battery_link"), joint("battery_joint", "base_link", "battery_link", "0 0 -0.032"),
    link("gps_link"), joint("gps_joint", "base_link", "gps_link", "-0.04 0 0.12"),
    link("mast_link"), joint("mast_joint", "base_link", "mast_link", "0.1 0 0.05", "0 0 1.5707963267948966"),
    link("sensor_plate"), joint("plate_joint", "mast_link", "sensor_plate", "0.05 0 0.05", "0 0.5235987755982988 0"),
    link("lidar_link", '<inertial><mass value="0.265"/></inertial>'),
    joint("lidar_joint", "sensor_plate", "lidar_link", "0.02 0 0"),
    link("camera_optical_frame"), joint("optical_joint", "lidar_link", "camera_optical_frame", "0 0 0",
                                        "-1.5708 0 -1.5708"),
    *[link(f"rotor_{i}") for i in range(4)],
    *[joint(f"rotor_joint_{i}", "base_link", f"rotor_{i}", f"{x} {y} 0.04", kind="continuous")
      for i, (x, y) in enumerate(((.2, .2), (.2, -.2), (-.2, .2), (-.2, -.2)))],
)


def by_link(result):
    return {row["link"]: row for row in result["link_map"]}


def urdf_rotation(r, p, y):
    cr, sr, cp, sp, cy, sy = math.cos(r), math.sin(r), math.cos(p), math.sin(p), math.cos(y), math.sin(y)
    return [[cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
            [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
            [-sp, cp * sr, cp * cr]]


def matmul(a, b):
    return [[sum(a[i][k] * b[k][j] for k in range(3)) for j in range(3)] for i in range(3)]


def rotation_gap_deg(a, b):
    trace = sum(a[i][k] * b[i][k] for i in range(3) for k in range(3))
    return math.degrees(math.acos(max(-1., min(1., (trace - 1) / 2))))


# ---------------------------------------------------------------------------------------------- rig fixtures

def quad(gnss=(-.04, 0., .12), extra=(), battery="battery", battery_xyz=(0., 0., -.032)):
    return dict(name="Survey quad", chassis="quadrotor", safety_cage=dict(enabled=True), parts=[
        part("fc", "flight_controller", [0, 0, .02]),
        part("battery", battery, list(battery_xyz), connected_to="fc", binding="power://main"),
        part("gnss", "gnss", list(gnss), connected_to="fc", binding="serial://gps1"), *extra])


def ugv(chassis="ugv", extra=()):
    return dict(name="Corridor UGV", chassis=chassis, parts=[
        part("fc", "flight_controller", [0, 0, .2]),
        part("battery", "battery", [-.1, 0, .12], connected_to="fc", binding="power://main"),
        part("gnss", "gnss", [-.2, 0, .4], connected_to="fc", binding="serial://gps1"),
        part("lidar", "lidar_dome_360", [.25, 0, .36], connected_to="fc", binding="uart://telem2", fov_deg=360.),
        *extra])


def usv():
    return dict(name="Survey USV", chassis="usv", parts=[
        part("fc", "flight_controller", [0, 0, .3]),
        part("battery", "battery", [0, 0, .2], connected_to="fc", binding="power://main"),
        part("gnss", "gnss", [-.2, 0, .6], connected_to="fc", binding="serial://gps1")])


def rov(battery_z=-.09, extra=(), chassis="rov"):
    return dict(name="Inspection ROV", chassis=chassis, parts=[
        part("fc", "rov_navigator_controller", [.25, .15, -.05]),
        part("battery", "battery_subsea_4s_tube", [-.05, 0, battery_z], connected_to="fc", binding="power://main"),
        part("dvl", "dvl_compact_rov", [.15, -.15, -.1], connected_to="fc", binding="eth://dvl"),
        part("gnss", "gnss", [-.2, .2, .15], connected_to="fc", binding="serial://gps1"), *extra])


def codes(card):
    return set(card["drc"]["codes"])


def rows(*lines):
    return "\n".join(lines) + "\n"


QUAD_PARAMS = rows("FRAME_CLASS,1", "AHRS_ORIENTATION,0", "GPS1_TYPE,1", "GPS_POS1_X,-0.04", "GPS_POS1_Y,0",
                   "GPS_POS1_Z,-0.12", "SERIAL3_PROTOCOL,5", "FENCE_ENABLE,1", "FENCE_RADIUS,15", "FENCE_ALT_MAX,22")


class Scratch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="p11-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)


# ======================================================================================== mesh analysis

class MeshFormats(Scratch):
    def assert_box(self, report, a=.1, b=.02, c=.03):
        self.assertEqual(report["triangle_count"], 12)
        self.assertEqual(report["vertex_count"], 8)
        self.assertTrue(report["watertight"])
        self.assertEqual(report["boundary_edge_count"], 0)
        for got, want in zip(report["bounds_m"][1], (a, b, c)):
            self.assertAlmostEqual(got, want, places=6)
        self.assertAlmostEqual(report["volume_m3"], 8 * a * b * c, places=9)
        for got in report["centroid_xyz_m"]:
            self.assertAlmostEqual(got, 0., places=7)
        self.assertAlmostEqual(report["mass_g"], 8 * a * b * c * 1e6 * report["density_g_cm3"], places=1)
        self.assertEqual(report["mass_basis"], "closed_volume")

    def test_binary_stl_box_exact_statistics(self):
        report = analyze_mesh(binary_stl(box_triangles(.1, .02, .03)))
        self.assertEqual(report["format"], "stl")
        self.assert_box(report)
        for got, want in zip(report["half_extents_m"], (.1, .02, .03)):
            self.assertAlmostEqual(got, want, places=6)
        self.assertEqual(report["center_xyz_m"], [0., 0., 0.])
        self.assertAlmostEqual(report["surface_area_m2"], 8 * (.1 * .02 + .1 * .03 + .02 * .03), places=8)

    def test_binary_stl_whose_header_starts_with_solid_is_still_binary(self):
        data = binary_stl(box_triangles(.1, .02, .03), header=b"solid exported-by-cad binary")
        self.assertTrue(data.startswith(b"solid"))
        self.assertEqual(84 + 12 * 50, len(data))
        self.assert_box(analyze_mesh(data))

    def test_ascii_stl_matches_binary_and_rejects_short_facets(self):
        tris = box_triangles(.1, .02, .03)
        ascii_report = analyze_mesh(ascii_stl(tris))
        binary_report = analyze_mesh(binary_stl(tris))
        self.assert_box(ascii_report)
        self.assertAlmostEqual(ascii_report["volume_m3"], binary_report["volume_m3"], places=9)
        # Drop the first vertex line of the first facet: that loop now has only two vertices.
        broken = re.sub(rb"(outer loop\n)(\s+vertex[^\n]*\n)", rb"\1", ascii_stl(tris), count=1)
        self.assertEqual(broken.count(b"vertex"), 35)
        with self.assertRaisesRegex(ValueError, "exactly 3 vertices"):
            analyze_mesh(broken)

    def test_obj_quads_negative_indices_and_slash_forms(self):
        text = "\n".join([
            "# cube with quads", "o probe", "mtllib ignored.mtl",
            *[f"v {x} {y} {z}" for x in (-.05, .05) for y in (-.05, .05) for z in (-.05, .05)],
            "vt 0 0", "vn 0 0 1",
            # Relative (negative) indices count back from the 8th vertex: -8 is vertex 1.
            "f -4/1/1 -2/1/1 -1/1/1 -3/1/1",  # +x
            "f 1//1 2//1 4//1 3//1",           # -x
            "f 3/1 4/1 8/1 7/1",               # +y
            "f 1 5 6 2",                       # -y
            "f 2 6 8 4",                       # +z
            "f 1 3 7 5", ""])                  # -z
        report = analyze_mesh(text)
        self.assertEqual(report["format"], "obj")
        self.assertEqual(report["triangle_count"], 12)
        self.assertTrue(report["watertight"])
        self.assertAlmostEqual(report["volume_m3"], .1 ** 3, places=9)
        with self.assertRaisesRegex(ValueError, "out of range"):
            analyze_mesh("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 9\n")

    def test_obj_ngon_fan_triangulation_of_a_hexagonal_prism(self):
        n, r, h = 6, .04, .1
        ring = [(r * math.cos(2 * math.pi * k / n), r * math.sin(2 * math.pi * k / n)) for k in range(n)]
        lines = [f"v {x!r} {y!r} {-h / 2}" for x, y in ring] + [f"v {x!r} {y!r} {h / 2}" for x, y in ring]
        lines.append("f " + " ".join(str(k) for k in range(n, 0, -1)))       # bottom, seen from below
        lines.append("f " + " ".join(str(n + k) for k in range(1, n + 1)))   # top
        for k in range(1, n + 1):
            nxt = k % n + 1
            lines.append(f"f {k} {nxt} {n + nxt} {n + k}")
        report = analyze_mesh("\n".join(lines) + "\n")
        self.assertEqual(report["triangle_count"], 2 * (n - 2) + 2 * n)
        self.assertTrue(report["watertight"])
        area = 3 * math.sqrt(3) / 2 * r * r
        self.assertAlmostEqual(report["volume_m3"], area * h, places=10)

    def test_gltf_data_uri_with_node_translation_converts_y_up_to_flu(self):
        # glTF extents: 2a along +X(left), 2b along +Y(up), 2c along +Z(forward), translated by (1, 2, 3).
        a, b, c = .03, .02, .05
        report = analyze_mesh(gltf_text(box_triangles(a, b, c), node=dict(translation=[1, 2, 3])))
        self.assertEqual(report["format"], "gltf")
        self.assertEqual(report["triangle_count"], 12)
        self.assertTrue(report["watertight"])
        for got, want in zip(report["size_m"], (2 * c, 2 * a, 2 * b)):
            self.assertAlmostEqual(got, want, places=6)
        for got, want in zip(report["center_xyz_m"], (3, 1, 2)):
            self.assertAlmostEqual(got, want, places=6)
        self.assertGreater(report["signed_volume_m3"], 0)
        raw = analyze_mesh(gltf_text(box_triangles(a, b, c)), y_up_to_z_up=False)
        self.assertAlmostEqual(raw["size_m"][0], 2 * a, places=6)

    def test_single_line_gltf_string_and_mirrored_node_transform(self):
        compact_str = gltf_text(box_triangles(.03, .02, .05)).decode("utf-8")
        self.assertNotIn("\n", compact_str)
        report = analyze_mesh(compact_str)
        self.assertEqual(report["format"], "gltf")
        self.assertTrue(report["watertight"])
        mirrored = analyze_mesh(gltf_text(box_triangles(.03, .02, .05), node=dict(scale=[-1, 1, 1])))
        self.assertTrue(mirrored["watertight"])
        self.assertFalse(mirrored["inverted_winding"])
        self.assertGreater(mirrored["signed_volume_m3"], 0)
        cr_only_stl = ascii_stl(box_triangles(.01, .01, .01)).decode("utf-8").replace("\n", "\r")
        self.assertNotIn("\n", cr_only_stl)
        self.assertTrue(analyze_mesh(cr_only_stl)["watertight"])

    def test_glb_binary_container_with_u16_indices(self):
        data = glb(box_triangles(.1, .02, .03))
        self.assertEqual(struct.unpack_from("<I", data)[0], 0x46546C67)
        report = analyze_mesh(data)
        self.assertEqual(report["format"], "glb")
        self.assertEqual(report["triangle_count"], 12)
        self.assertEqual(report["vertex_count"], 8)
        self.assertAlmostEqual(report["volume_m3"], 8 * .1 * .02 * .03, places=9)
        self.assertTrue(report["watertight"])

    def test_gltf_refuses_external_buffers_and_out_of_bounds_accessors(self):
        outside = self.tmp / "payload.bin"
        outside.write_bytes(b"\0" * 64)
        doc, _ = gltf_parts(box_triangles(.1, .1, .1))
        doc["buffers"][0]["uri"] = outside.name
        with self.assertRaisesRegex(ValueError, "external glTF buffer"):
            analyze_mesh(json.dumps(doc).encode(), fmt="gltf")
        doc["buffers"][0]["uri"] = "https://example.invalid/payload.bin"
        with self.assertRaisesRegex(ValueError, "egress=0"):
            analyze_mesh(json.dumps(doc).encode(), fmt="gltf")
        data = bytearray(glb(box_triangles(.1, .1, .1)))
        text = json.loads(data[20:20 + struct.unpack_from("<I", data, 12)[0]])
        text["accessors"][0]["count"] = 4000
        patched = json.dumps(text).encode()
        patched += b" " * (-len(patched) % 4)
        _, binary = gltf_parts(box_triangles(.1, .1, .1))
        binary += b"\0" * (-len(binary) % 4)
        total = 28 + len(patched) + len(binary)
        rebuilt = (struct.pack("<III", 0x46546C67, 2, total) + struct.pack("<II", len(patched), 0x4E4F534A) + patched
                   + struct.pack("<II", len(binary), 0x004E4942) + binary)
        with self.assertRaisesRegex(ValueError, "outside its bufferView"):
            analyze_mesh(rebuilt)

    def test_open_and_misoriented_meshes_are_not_watertight(self):
        tris = box_triangles(.1, .1, .1)
        report = analyze_mesh(binary_stl(tris[:-1]))
        self.assertFalse(report["watertight"])
        self.assertEqual(report["boundary_edge_count"], 3)
        self.assertEqual(report["mass_basis"], "open_surface_shell_2mm")
        flipped = tris[:-1] + [(tris[-1][0], tris[-1][2], tris[-1][1])]
        report = analyze_mesh(binary_stl(flipped))
        self.assertFalse(report["watertight"])
        self.assertEqual(report["boundary_edge_count"], 0)

    def test_inward_winding_reports_positive_volume_with_a_note(self):
        inverted = [(a, c, b) for a, b, c in box_triangles(.1, .1, .1)]
        report = analyze_mesh(binary_stl(inverted))
        self.assertTrue(report["watertight"])
        self.assertTrue(report["inverted_winding"])
        self.assertLess(report["signed_volume_m3"], 0)
        self.assertAlmostEqual(report["volume_m3"], .008, places=9)
        self.assertTrue(any("inward" in n for n in report["notes"]))

    def test_unit_and_anisotropic_scale(self):
        millimeters = binary_stl(box_triangles(50., 10., 20.))
        report = analyze_mesh(millimeters, scale=.001)
        self.assertAlmostEqual(report["volume_m3"], .1 * .02 * .04, places=9)
        report = analyze_mesh(millimeters, scale=(.001, .002, .0005))
        self.assertAlmostEqual(report["volume_m3"], (.1 * .02 * .04) * 2 * .5, places=9)
        mirrored = analyze_mesh(millimeters, scale=(-.001, .001, .001))
        self.assertTrue(mirrored["watertight"])
        self.assertGreater(mirrored["signed_volume_m3"], 0)

    def test_mesh_file_path_and_format_errors(self):
        path = self.tmp / "probe.STL"
        path.write_bytes(binary_stl(box_triangles(.01, .02, .03)))
        report = analyze_mesh(path)
        self.assertEqual(report["source_name"], "probe.STL")
        self.assertEqual(report["triangle_count"], 12)
        self.assertEqual(analyze_mesh(str(path))["volume_m3"], report["volume_m3"])
        manifest = mesh_to_part_asset(str(path), slug="probe_from_path", label="Probe")
        self.assertEqual(check_asset(json.dumps(manifest), Path("catalog/parts/probe_from_path.json"))["findings"], [])
        with self.assertRaisesRegex(ValueError, "not found"):
            analyze_mesh(self.tmp / "missing.stl")
        with self.assertRaisesRegex(ValueError, "unrecognized mesh format"):
            analyze_mesh(b"\x00\x01 not a mesh at all \x02" * 3)


class MeshProxy(unittest.TestCase):
    def test_cylinder_proxy_is_round_slices(self):
        report = analyze_mesh(binary_stl(cylinder_triangles(.05, .3)))
        ops = {p["op"] for p in report["primitives"]}
        self.assertEqual(ops, {"cyl"})
        self.assertEqual(report["principal_axis"], "z")
        self.assertTrue(3 <= len(report["primitives"]) <= 12)
        for p in report["primitives"]:
            self.assertAlmostEqual(p["radius_m"], .05, places=3)
        exact = .5 * 48 * .05 ** 2 * math.sin(2 * math.pi / 48) * .3
        self.assertAlmostEqual(report["volume_m3"], exact, places=8)

    def test_sphere_proxy_uses_sphere_primitives_and_volume_converges(self):
        report = analyze_mesh(sphere_obj(.1))
        self.assertTrue(report["watertight"])
        self.assertEqual(report["proxy_shape"], "spherical")
        self.assertIn("sphere", {p["op"] for p in report["primitives"]})
        self.assertAlmostEqual(report["volume_m3"], 4 / 3 * math.pi * .1 ** 3, delta=.03 * 4 / 3 * math.pi * .1 ** 3)
        for got in report["centroid_xyz_m"]:
            self.assertAlmostEqual(got, 0., places=6)

    def test_long_box_slices_are_contiguous_along_the_principal_axis(self):
        report = analyze_mesh(binary_stl(box_triangles(.3, .02, .03)))
        prims = report["primitives"]
        self.assertEqual(report["principal_axis"], "x")
        self.assertEqual(len(prims), 12)
        self.assertEqual({p["op"] for p in prims}, {"box"})
        xs = sorted(p["pos_m"][0] for p in prims)
        width = prims[0]["size_m"][0]
        for a, b in zip(xs, xs[1:]):
            self.assertAlmostEqual(b - a, width, places=5)
        self.assertAlmostEqual(xs[-1] - xs[0] + width, .6, places=5)
        for p in prims:
            self.assertAlmostEqual(p["size_m"][1], .04, places=5)
            self.assertAlmostEqual(p["size_m"][2], .06, places=5)

    def test_proxy_of_a_dumbbell_skips_the_empty_gap(self):
        tris = box_triangles(.02, .02, .02, (-.1, 0, 0)) + box_triangles(.02, .02, .02, (.1, 0, 0))
        report = analyze_mesh(binary_stl(tris))
        self.assertTrue(report["watertight"])
        xs = [p["pos_m"][0] for p in report["primitives"]]
        self.assertTrue(all(abs(abs(x) - .1) <= .02 + 1e-6 for x in xs), xs)
        self.assertGreaterEqual(len(xs), 3)
        # Even thinner pods (occupying only 2 of the 12 uniform slabs) subdivide cleanly into >= 3 valid slices.
        sparse = box_triangles(.004, .01, .01, (-.1, 0, 0)) + box_triangles(.004, .01, .01, (.1, 0, 0))
        manifest = mesh_to_part_asset(binary_stl(sparse), slug="dual_pod_bracket", label="Dual pod bracket")
        self.assertTrue(3 <= len(manifest["primitives"]) <= 12)
        self.assertEqual(check_asset(json.dumps(manifest), Path("catalog/parts/dual_pod_bracket.json"))["findings"], [])


class MeshPartAsset(Scratch):
    def test_part_assets_from_every_format_pass_the_asset_checker(self):
        tris = box_triangles(.04, .03, .02, center=(.5, -.2, .1))
        sources = dict(stl=binary_stl(tris), ascii=ascii_stl(tris), gltf=gltf_text(tris), glb=glb(tris),
                       obj="".join(f"v {x!r} {y!r} {z!r}\n" for t in tris for x, y, z in t)
                       + "".join(f"f {3 * i + 1} {3 * i + 2} {3 * i + 3}\n" for i in range(len(tris))))
        for name, data in sources.items():
            with self.subTest(name):
                slug = f"cad_probe_{name}"
                manifest = mesh_to_part_asset(data, slug=slug, label=f"CAD probe {name}")
                self.assertEqual(manifest["schema"], "musubi.uxv.part/1")
                result = check_asset(json.dumps(manifest), Path("catalog/parts") / f"{slug}.json")
                self.assertEqual(result, dict(passed=True, findings=[]))
                self.assertIsNone(PRIVATE.search(json.dumps(manifest)))
                # Primitives are recentred on the mesh bounds: their union is symmetric and fills the part box.
                bounds = [primitive_bounds(p) for p in manifest["primitives"]]
                for k in range(3):
                    lo, hi = min(b[0][k] for b in bounds), max(b[1][k] for b in bounds)
                    self.assertAlmostEqual(lo, -hi, delta=1e-5)
                    self.assertLessEqual(hi, manifest["half_extents_m"][k])
                    self.assertGreater(hi, manifest["half_extents_m"][k] - 1e-5)

    def test_round_part_asset_validates_rotated_cylinder_bounds(self):
        lying = [tuple((p[2], p[1], p[0]) for p in t) for t in cylinder_triangles(.02, .2)]
        manifest = mesh_to_part_asset(binary_stl(lying), slug="tube_probe", label="Tube probe", bus_kind=None,
                                      category="power", power_w=0., density_g_cm3=2.7)
        self.assertEqual({p["op"] for p in manifest["primitives"]}, {"cyl"})
        self.assertTrue(all(p["rpy_deg"] == [0, -90, 0] for p in manifest["primitives"]))
        self.assertFalse(manifest["requires_wiring"])
        self.assertIs(validate_manifest(manifest, "part", "tube_probe"), manifest)
        self.assertGreater(manifest["mass_g"], 0)

    def test_part_asset_options_are_checked(self):
        data = binary_stl(box_triangles(.01, .01, .01))
        with self.assertRaises(TypeError):
            mesh_to_part_asset(data, slug="probe_a", label="Probe", colour="red")
        with self.assertRaisesRegex(ValueError, "slug"):
            mesh_to_part_asset(data, slug="Bad Slug", label="Probe")
        manifest = mesh_to_part_asset(data, slug="probe_b", label="Probe", mass_g=12.5,
                                      sensor_volume=dict(kind="frustum", default_fov_deg=60, default_range_m=3))
        self.assertEqual(manifest["mass_g"], 12.5)
        self.assertEqual(manifest["sensor_volume"]["kind"], "frustum")


# ============================================================================================ URDF import

class UrdfSecurity(Scratch):
    def test_dtd_and_entity_declarations_are_refused_before_parsing(self):
        bombs = [
            '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
            '<robot name="x"><link name="&lol2;"/></robot>',
            '<?xml version="1.0"?><!DOCTYPE robot [<!ENTITY ext SYSTEM "file:///etc/hostname">]>'
            '<robot name="x"><link name="base_link"/></robot>',
            '<!doctype robot><robot name="x"><link name="base_link"/></robot>',
            '<robot name="x"><!ENTITY sneaky "y"><link name="base_link"/></robot>',
        ]
        for text in bombs:
            with self.subTest(text[:40]), self.assertRaises(ValueError) as caught:
                import_urdf(text)
            self.assertEqual(str(caught.exception), "DTD/entity declarations are forbidden")
        path = self.tmp / "bomb.urdf"
        path.write_text(bombs[0])
        for source in (path, str(path), bombs[0].encode(), "\ufeff\n  " + bombs[2], ("\ufeff" + bombs[2]).encode()):
            with self.subTest(type(source).__name__), self.assertRaisesRegex(
                    ValueError, "^DTD/entity declarations are forbidden$"):
                import_urdf(source)
        # Other encodings cannot smuggle a declaration past the check: they are refused before parsing.
        utf16 = bombs[0].replace('version="1.0"', 'version="1.0" encoding="UTF-16"').encode("utf-16")
        with self.assertRaisesRegex(ValueError, "not UTF-8"):
            import_urdf(utf16)
        (self.tmp / "utf16.urdf").write_bytes(utf16)
        with self.assertRaisesRegex(ValueError, "not UTF-8"):
            import_urdf(self.tmp / "utf16.urdf")
        utf7 = (b'<?xml version="1.0" encoding="UTF-7"?>+ADw-!DOCTYPE r +AFs-+ADw-!ENTITY a +ACI-b+ACI-+AD4-+AF0-+AD4-'
                b'<robot name="x"><link name="base_link"/></robot>')
        with self.assertRaisesRegex(ValueError, "malformed URDF XML"):
            import_urdf(utf7)
        clean = "\ufeff\n" + robot("bom_quad", link("base_link"), link("fc_link"), joint("j", "base_link", "fc_link"))
        self.assertEqual(import_urdf(clean)["robot_name"], "bom_quad")

    def test_structure_errors_fail_closed(self):
        cases = {
            "malformed URDF XML": "<robot name='x'><link name='a'></robot>",
            "single tree": robot("x", link("a"), link("b")),
            "more than one parent": robot("x", link("a"), link("b"), link("c"), joint("j1", "a", "c"),
                                          joint("j2", "b", "c")),
            "undefined link": robot("x", link("a"), joint("j", "a", "ghost")),
            "xacro": '<robot name="x" xmlns:xacro="http://www.ros.org/wiki/xacro"><xacro:property name="w" '
                     'value="1"/><link name="a"/></robot>',
            "origin xyz needs 3 numbers": robot("x", link("base_link"), link("gps_link"),
                                               joint("j", "base_link", "gps_link", "0 0")),
            "no link that maps": robot("x", link("base_link"), link("strut"), joint("j", "base_link", "strut")),
        }
        for message, text in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message):
                import_urdf(text)

    def mesh_robot(self, filename):
        return robot("probe_bot", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .02"),
                     link("camera_link", f'<visual><geometry><mesh filename="{filename}"/></geometry></visual>'),
                     joint("cam", "base_link", "camera_link", "0.12 0 0"))

    def test_mesh_paths_must_stay_inside_mesh_root(self):
        root = self.tmp / "ws"
        (root / "probe_pkg" / "meshes").mkdir(parents=True)
        outside = self.tmp / "outside.stl"
        outside.write_bytes(binary_stl(box_triangles(.01, .01, .01)))
        (root / "probe_pkg" / "meshes" / "escape.stl").symlink_to(outside)
        refused = {
            "../outside.stl": "traversal",
            "package://probe_pkg/../../outside.stl": "traversal",
            "meshes/../../outside.stl": "traversal",
            str(outside): "outside mesh_root",
            "file://" + str(outside): "outside mesh_root",
            "package://probe_pkg/meshes/escape.stl": "escapes mesh_root",
            "http://example.invalid/m.stl": "refused",
            "https://example.invalid/m.stl": "refused",
            "ftp://example.invalid/m.stl": "refused",
        }
        for filename, message in refused.items():
            with self.subTest(filename), self.assertRaisesRegex(ValueError, message):
                import_urdf(self.mesh_robot(filename), mesh_root=root)
        # Without a mesh root nothing is read, but remote URIs, absolute paths and traversal are still refused.
        for filename in ("http://example.invalid/m.stl", "../outside.stl", "package://probe_pkg/../../x.stl",
                         "package://probe_pkg//etc/passwd", str(outside), "file://" + str(outside)):
            with self.subTest(no_root=filename), self.assertRaises(ValueError):
                import_urdf(self.mesh_robot(filename))

    def test_package_uri_mesh_inside_root_is_analyzed(self):
        root = self.tmp / "ws"
        meshes = root / "probe_pkg" / "meshes"
        meshes.mkdir(parents=True)
        # A camera body modeled in millimeters, offset 20 mm forward of its own origin.
        (meshes / "camera_body.stl").write_bytes(binary_stl(box_triangles(30., 25., 20., center=(20., 0., 0.))))
        text = robot("probe_bot", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .02"),
                     link("camera_link", '<visual><origin xyz="0 0 0.01"/><geometry><mesh '
                          'filename="package://probe_pkg/meshes/camera_body.stl" scale="0.001 0.001 0.001"/>'
                          '</geometry></visual>'),
                     joint("cam", "base_link", "camera_link", "0.12 0 0"))
        urdf_path = self.tmp / "probe_bot.urdf"
        urdf_path.write_text(text)
        from_path = import_urdf(str(urdf_path), mesh_root=str(root))
        self.assertEqual(from_path["source_name"], "probe_bot.urdf")
        result = import_urdf(text, mesh_root=root)
        self.assertEqual(result["link_map"], from_path["link_map"])
        row = by_link(result)["camera_link"]
        self.assertEqual(row["source"], "custom_mesh")
        self.assertEqual(row["catalog_kind"], "camera")
        self.assertEqual(row["mesh"]["file"], "probe_pkg/meshes/camera_body.stl")
        self.assertEqual(row["mesh"]["triangle_count"], 12)
        self.assertAlmostEqual(row["mesh"]["volume_m3"], .06 * .05 * .04, places=9)
        manifest = result["custom_catalog"]["parts"][row["kind"]]
        # The visual origin and the 20 mm body offset both reach the part's symmetric half extents.
        self.assertAlmostEqual(manifest["half_extents_m"][0], .05, delta=2e-6)
        self.assertAlmostEqual(manifest["half_extents_m"][2], .03, delta=2e-6)
        self.assertEqual(check_asset(json.dumps(manifest), Path("catalog/parts") / f"{row['kind']}.json")["findings"], [])
        self.assertNotIn(str(self.tmp), json.dumps(result))
        without_root = import_urdf(text)
        self.assertEqual(by_link(without_root)["camera_link"]["source"], "catalog")
        self.assertTrue(any("no mesh_root" in n for n in without_root["notes"]))


class UrdfKinematics(unittest.TestCase):
    def test_multi_link_chain_composes_se3_into_root_flu_mounts(self):
        result = import_urdf(CHAIN)
        rows = by_link(result)
        lidar = rows["lidar_link"]
        self.assertEqual(lidar["chain"], ["base_link", "mast_link", "sensor_plate", "lidar_link"])
        # mast (0.1, 0, 0.05) yaw 90; plate (0.05, 0, 0.05) in mast -> (0.1, 0.05, 0.1); lidar (0.02, 0, 0)
        # in the plate frame after a 30-degree URDF pitch (nose down): (0.02 cos30, 0, -0.02 sin30) rotated by yaw 90.
        expected = (.1, .05 + .02 * math.cos(math.radians(30)), .1 - .02 * math.sin(math.radians(30)))
        for got, want in zip(lidar["mount_xyz_m"], expected):
            self.assertAlmostEqual(got, want, places=9)
        self.assertEqual(lidar["mount_rpy_deg"], [0., -30., 90.])
        studio = rotation_rows(lidar["mount_rpy_deg"])
        composed = matmul(urdf_rotation(0, 0, math.pi / 2), urdf_rotation(0, math.radians(30), 0))
        self.assertLess(rotation_gap_deg(studio, composed), 1e-9)
        self.assertEqual(lidar["kind"], "lidar_3d_16ch")
        self.assertEqual(rows["gps_link"]["mount_xyz_m"], [-.04, 0., .12])
        self.assertEqual({r["link"] for r in result["structural_links"]}, {"mast_link", "sensor_plate"})
        self.assertEqual(result["sensor_frames"], [dict(link="camera_optical_frame", attached_to="lidar_link")])
        self.assertEqual(sorted(result["actuator_links"]), [f"rotor_{i}" for i in range(4)])

    def test_inertial_masses_are_preserved_and_budgeted(self):
        result = import_urdf(CHAIN)
        rows = by_link(result)
        self.assertEqual(rows["fc_link"]["mass_g"], 50.)
        self.assertEqual(rows["lidar_link"]["mass_g"], 265.)
        parts = {p["part_id"]: p for p in result["rig"]["parts"]}
        self.assertEqual(parts["lidar_link"]["mass_g"], 265.)
        defs = catalog()
        expected = (defs["chassis_defs"]["quadrotor"]["empty_mass_g"] + 50. + 265.
                    + defs["part_defs"]["battery"]["mass_g"] + defs["part_defs"]["gnss"]["mass_g"])
        self.assertAlmostEqual(result["rig"]["budget"]["total_mass_g"], expected, places=6)
        self.assertEqual(result["inertial"]["base_link_mass_g"], 1100.)
        self.assertAlmostEqual(result["inertial"]["urdf_total_mass_g"], 1100. + 50. + 265., places=6)
        self.assertEqual(result["inertial"]["preserved_part_masses"], 2)

    def test_round_trip_through_the_ros2_urdf_exporter(self):
        result = import_urdf(CHAIN)
        check = result["round_trip"]
        self.assertTrue(check["passed"], check)
        self.assertEqual(check["links_checked"], len(result["rig"]["parts"]))
        self.assertLessEqual(check["max_position_error_m"], 1e-6)
        self.assertLessEqual(check["max_rotation_error_deg"], 1e-4)
        self.assertAlmostEqual(check["exported_mass_g"], result["rig"]["budget"]["total_mass_g"], places=6)
        again = import_urdf(result["exported_urdf"], chassis_override="quadrotor")
        mounts = {r["part_id"]: (r["mount_xyz_m"], r["mount_rpy_deg"]) for r in again["link_map"]}
        for p in result["rig"]["parts"]:
            if p["part_id"] in mounts:
                self.assertEqual(mounts[p["part_id"]], (p["mount_xyz_m"], p["mount_rpy_deg"]))

    def test_exported_rig_reimports_with_the_same_mounts_and_pitch_sign(self):
        rig = normalize_rig(dict(name="sign probe", chassis="hexacopter", safety_cage=dict(enabled=False), parts=[
            part("fc", "flight_controller", [0, 0, .02], [0, 0, 90]),
            part("camera_nose", "camera", [.25, 0, -.04], [0, -30, 0], connected_to="fc", binding="csi://cam"),
            part("gps_mast", "gnss", [-.1, .05, .15], [0, 0, -45], connected_to="fc", binding="serial://gps1"),
            part("imu_aux", "imu", [.05, -.05, .03], [180, 0, 270], connected_to="fc", binding="spi://imu"),
        ]))
        text = export_rig_config(rig, "ros2_urdf")["content"]
        result = import_urdf(text, chassis_override="hexacopter")
        got = {r["part_id"]: r for r in result["link_map"]}
        for p in rig["parts"]:
            row = got[p["part_id"]]
            for a, b in zip(row["mount_xyz_m"], p["mount_xyz_m"]):
                self.assertAlmostEqual(a, b, places=9)
            self.assertLess(rotation_gap_deg(rotation_rows(row["mount_rpy_deg"]), rotation_rows(p["mount_rpy_deg"])),
                            1e-6)
        self.assertEqual(got["camera_nose"]["mount_rpy_deg"], [0., -30., 0.])
        self.assertEqual(got["camera_nose"]["kind"], "camera")
        self.assertEqual(got["imu_aux"]["kind"], "imu")
        self.assertTrue(result["chassis_inference"]["overridden"])

    def test_gimbal_lock_and_snapped_rotations(self):
        text = robot("gimbal_probe", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .02"),
                     link("sonar_down"), joint("down", "base_link", "sonar_down", "0.1 0 -0.05", "0.3 1.5707963267948966 0.2"),
                     link("imu_link"), joint("imu", "base_link", "imu_link", "0 0 0.03", "0 0 1.5708"))
        result = import_urdf(text, chassis_override="rov")
        rows = by_link(result)
        studio = rotation_rows(rows["sonar_down"]["mount_rpy_deg"])
        self.assertLess(rotation_gap_deg(studio, urdf_rotation(.3, math.pi / 2, .2)), 1e-4)
        self.assertEqual(rows["sonar_down"]["mount_rpy_deg"][1], -90.)
        # 1.5708 rad is 90.0002 degrees; the IMU board rotation must land on the exact controller code.
        self.assertEqual(rows["imu_link"]["mount_rpy_deg"], [0., 0., 90.])
        self.assertNotIn("DRC_BOARD_ROTATION", {v["code"] for v in result["drc_report"]["violations"]})
        self.assertTrue(any("snapped" in n for n in result["notes"]))

    def test_base_link_frame_is_used_when_the_root_is_a_footprint(self):
        text = robot("footprint_rover", link("base_footprint"), link("base_link"),
                     joint("foot", "base_footprint", "base_link", "0 0 0.15"),
                     link("gps_link"), joint("gps", "base_link", "gps_link", "-0.2 0 0.3"),
                     *[link(f"wheel_{i}") for i in range(4)],
                     *[joint(f"w{i}", "base_link", f"wheel_{i}", f"{x} {y} -0.1", kind="continuous")
                       for i, (x, y) in enumerate(((.2, .2), (.2, -.2), (-.2, .2), (-.2, -.2)))])
        result = import_urdf(text)
        self.assertEqual(result["root_link"], "base_footprint")
        self.assertEqual(result["frame_link"], "base_link")
        self.assertEqual(by_link(result)["gps_link"]["mount_xyz_m"], [-.2, 0., .3])
        self.assertEqual(result["chassis"], "ugv")


class UrdfInference(unittest.TestCase):
    def actuated(self, name, words, count, extra=(), kind="continuous"):
        body = [link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 0.02")]
        for i in range(count):
            angle = 2 * math.pi * i / max(count, 1)
            body += [link(f"{words}_{i}"), joint(f"{words}_joint_{i}", "base_link", f"{words}_{i}",
                                                 f"{.3 * math.cos(angle):.4f} {.3 * math.sin(angle):.4f} 0", kind=kind)]
        return robot(name, *body, *extra)

    def test_chassis_inference_for_the_ten_built_in_chassis(self):
        cases = {
            "quadrotor": self.actuated("survey_platform", "rotor", 4),
            "hexacopter": self.actuated("lift_platform", "propeller", 6),
            "vtol": self.actuated("mapping_platform", "rotor", 4, [link("left_wing"), link("right_wing"),
                                                                  joint("lw", "base_link", "left_wing"),
                                                                  joint("rw", "base_link", "right_wing")]),
            "ugv": self.actuated("yard_platform", "wheel", 4),
            "ugv_ackermann": self.actuated("yard_platform", "wheel", 4, [
                link("steer_left"), link("steer_right"),
                joint("front_left_steering_joint", "base_link", "steer_left", kind="revolute"),
                joint("front_right_steering_joint", "base_link", "steer_right", kind="revolute")]),
            "ugv_tracked": self.actuated("yard_platform", "track", 2),
            "ugv_quadruped": robot("walker", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link"),
                                   *[link(f"{leg}_{seg}") for leg in ("fl", "fr", "rl", "rr")
                                     for seg in ("hip", "thigh", "calf")],
                                   *[joint(f"{leg}_{seg}_joint", "base_link", f"{leg}_{seg}", kind="revolute")
                                     for leg in ("fl", "fr", "rl", "rr") for seg in ("hip", "thigh", "calf")]),
            "usv": robot("survey_boat", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link")),
            "rov": self.actuated("inspection_vehicle", "thruster", 6),
            "auv_torpedo": self.actuated("long_range_torpedo", "thruster", 1, [link("fin_top"),
                                                                              joint("ft", "base_link", "fin_top")]),
        }
        for chassis, text in cases.items():
            with self.subTest(chassis):
                result = import_urdf(text)
                self.assertEqual(result["chassis"], chassis, result["chassis_inference"])
                self.assertEqual(result["domain"], catalog()["chassis_defs"][chassis]["domain"])
                self.assertTrue(result["chassis_inference"]["evidence"])
        with self.assertRaisesRegex(ValueError, "chassis_override"):
            import_urdf(cases["usv"], chassis_override="hovercraft")

    def test_link_names_map_to_built_in_catalog_kinds(self):
        defs = catalog()
        cases = [
            ("velodyne_vlp16", "air", "lidar_3d_16ch"), ("lidar_360_dome", "ground", "lidar_dome_360"),
            ("front_laser", "ground", "lidar_2d_safety_ugv"), ("camera_link", "air", "camera"),
            ("camera_link", "subsurface", "subsea_camera_hd_tilt"), ("gps_link", "air", "gnss"),
            ("rtk_heading_antenna", "surface", "gnss_rtk_dualband"), ("imu_link", "ground", "imu"),
            ("dvl_link", "subsurface", "dvl_janus_4beam"), ("doppler_log", "subsurface", "dvl_janus_4beam"),
            ("multibeam_head", "surface", "echosounder_multibeam_bathymetry"),
            ("battery_pack", "subsurface", "battery_subsea_4s_tube"), ("flight_controller", "air", "flight_controller"),
            ("companion_computer", "ground", "compute_box"), ("usbl_transponder", "subsurface", "usbl_transponder"),
            ("depth_sensor", "subsurface", "depth_pressure_30bar"), ("compass_mast", "air", "compass_external_rm3100"),
            ("thermal_gimbal", "air", "thermal_gimbal"), ("optical_flow", "air", "optical_flow"),
            ("downward_rangefinder", "air", "rangefinder_laser"), ("strut", "air", None),
        ]
        from musubi_bench.urdf_import import tokens
        for name, domain, kind in cases:
            with self.subTest(name=name, domain=domain):
                got = classify(tokens(name), domain, "auv_torpedo" if domain == "subsurface" else "quadrotor")
                self.assertEqual(got, kind)
                if got is not None:
                    self.assertIn(got, defs["part_defs"])
        # The same DVL link on an ROV frame maps to the compact ROV unit.
        self.assertEqual(classify(tokens("dvl_link"), "subsurface", "rov"), "dvl_compact_rov")

    def test_all_95_builtin_catalog_slugs_and_part_prefix_round_trip(self):
        from musubi_bench.urdf_import import tokens
        defs = catalog()
        self.assertGreaterEqual(len(defs["part_defs"]), 95)
        for slug in sorted(defs["part_defs"]):
            with self.subTest(slug=slug):
                got = classify(tokens(slug), "air", "quadrotor")
                self.assertIn(got, defs["part_defs"])
        rig = normalize_rig(dict(name="prefix round trip", chassis="quadrotor", safety_cage=dict(enabled=False), parts=[
            part("fc-core", "flight_controller", [0, 0, .02]),
            part("rng-belly", "rangefinder_laser", [.11, 0, -.022], connected_to="fc-core", binding="i2c://0x62"),
            part("part_camera", "camera", [.18, 0, .03], [0, -15, 0], connected_to="fc-core", binding="csi://cam0"),
            part("pwm_servo_rail", "pwm_servo_rail", [-.05, 0, -.01]),
        ]))
        exported = export_rig_config(rig, "ros2_urdf")["content"]
        reimported = import_urdf(exported, chassis_override="quadrotor")
        got = {p["part_id"]: p for p in reimported["rig"]["parts"]}
        self.assertEqual(set(got), {"fc-core", "rng-belly", "part_camera", "pwm_servo_rail"})
        self.assertEqual(got["part_camera"]["mount_rpy_deg"], [0., -15., 0.])
        self.assertEqual(got["rng-belly"]["kind"], "rangefinder_laser")

    def test_custom_slugs_keep_the_family_the_rule_checks_recognize(self):
        from musubi_bench.drc import is_360_scanner, is_external_compass, is_fc_or_imu, is_gnss_or_sky_sensor
        from musubi_bench.urdf_import import custom_slug
        import musubi_bench.urdf_import as urdf_module
        source = Path(urdf_module.__file__).read_text(encoding="utf-8")
        kinds = set(re.findall(r'"([a-z][a-z0-9_]+)"', source)) & set(catalog()["part_defs"])
        self.assertGreater(len(kinds), 30)
        predicates = (is_360_scanner, is_external_compass, is_fc_or_imu, is_gnss_or_sky_sensor)
        taken = set(catalog()["part_defs"])
        for kind in sorted(kinds):
            for name in ("x", "an_unusually_long_link_name_for_the_sensor_mount_bracket"):
                slug = custom_slug(name, kind, taken)
                with self.subTest(kind=kind, slug=slug):
                    self.assertRegex(slug, r"^[a-z][a-z0-9_-]{1,40}$")
                    self.assertIn("_urdf_", slug)
                    for test in predicates:
                        self.assertEqual(test(dict(kind=slug)), test(dict(kind=kind)), test.__name__)
        self.assertNotEqual(custom_slug("x", "gnss", taken), custom_slug("x", "gnss", taken))

    def test_oversized_primitive_geometry_becomes_a_custom_catalog_part(self):
        text = robot("big_lidar_rover", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .2"),
                     link("lidar_link", '<inertial><mass value="1.9"/></inertial><visual><origin xyz="0 0 0.05"/>'
                                        '<geometry><cylinder radius="0.09" length="0.12"/></geometry></visual>'),
                     joint("lidar", "base_link", "lidar_link", "0.2 0 0.45"),
                     *[link(f"wheel_{i}") for i in range(4)],
                     *[joint(f"w{i}", "base_link", f"wheel_{i}", kind="continuous") for i in range(4)])
        result = import_urdf(text)
        row = by_link(result)["lidar_link"]
        self.assertEqual(row["source"], "custom_geometry")
        self.assertEqual(row["catalog_kind"], "lidar_3d_16ch")
        manifest = result["custom_catalog"]["parts"][row["kind"]]
        self.assertEqual(manifest["mass_g"], 1900.)
        self.assertEqual(manifest["primitives"][0]["op"], "cyl")
        self.assertAlmostEqual(manifest["half_extents_m"][2], .11, delta=2e-6)
        self.assertEqual(check_asset(json.dumps(manifest), Path("catalog/parts") / f"{row['kind']}.json")["findings"], [])
        defs = merged_catalog(result["custom_catalog"])
        again = normalize_rig(result["rig"], asset_catalog=defs)
        self.assertEqual({p["kind"] for p in again["parts"]} - set(catalog()["part_defs"]), {row["kind"]})
        self.assertEqual(result["round_trip"]["passed"], True)

    def test_imported_rig_runs_the_drc(self):
        text = robot("tight_quad", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .02"),
                     link("battery_link"), joint("b", "base_link", "battery_link", "0 0 -0.032"),
                     link("gps_link"), joint("g", "base_link", "gps_link", "-0.04 0 0.05"),
                     *[link(f"rotor_{i}") for i in range(4)],
                     *[joint(f"r{i}", "base_link", f"rotor_{i}", kind="continuous") for i in range(4)])
        result = import_urdf(text)
        found = {(v["code"], v["part_id"]) for v in result["drc_report"]["violations"]}
        self.assertIn(("DRC_MAG_KEEPOUT", "gps_link"), found)
        parts = {p["part_id"]: p for p in result["rig"]["parts"]}
        self.assertEqual(parts["gps_link"]["binding"], "serial://gps1")
        self.assertEqual(parts["battery_link"]["connected_to"], "fc_link")


# ============================================================================================ SITL harness

class SitlDomains(unittest.TestCase):
    def test_clean_rigs_fly_every_domain_mission_and_pass(self):
        cases = dict(air=quad(), ground=ugv(), surface=usv(), subsurface=rov())
        for domain, rig in cases.items():
            with self.subTest(domain):
                card = run_sitl_verification(rig)
                self.assertEqual(card["schema"], SCHEMA)
                self.assertEqual(card["domain"], domain)
                self.assertTrue(card["passed"], (card["metrics"], card["drc"]))
                self.assertGreaterEqual(card["score_0_100"], 75)
                m = card["metrics"]
                self.assertEqual(m["safety_cage_breaches"], 0)
                self.assertLessEqual(m["rms_position_error_m"], card["mission"]["tolerance_m"])
                self.assertEqual(card["couplings"], [])
                self.assertEqual(len(card["run"]["frames"]), 601)
                # An underwater hull's GNSS is dark by design while submerged; that is not a degraded signal.
                self.assertEqual(card["run"]["verdict"], "NOMINAL")
                self.assertEqual({f["signal_state"] for f in card["run"]["frames"]}, {"ok"})

    def test_every_built_in_chassis_variant_closes_the_loop(self):
        variants = [("hexacopter", quad()), ("vtol", quad()), ("ugv_tracked", ugv()), ("ugv_ackermann", ugv()),
                    ("ugv_quadruped", ugv()), ("auv_torpedo", rov())]
        for chassis, rig in variants:
            with self.subTest(chassis):
                card = run_sitl_verification(dict(rig, chassis=chassis), physics_mode="point_mass_legacy", duration_s=40.)
                self.assertTrue(card["closed_loop_passed"], card["metrics"])
                self.assertEqual(card["chassis"], chassis)

    def test_missions_stay_inside_each_cage_and_follow_the_domain_profile(self):
        for rig in (quad(), ugv(), usv(), rov()):
            card = run_sitl_verification(rig)
            cage = normalize_rig(rig)["safety_cage"]["bounds_m"]
            ghosts = [f["ghost_xyz_m"] for f in card["run"]["frames"]]
            for axis, (lo, hi) in zip("xyz", (cage["x"], cage["y"], cage["z"])):
                values = [g["xyz".index(axis)] for g in ghosts]
                self.assertGreaterEqual(min(values), lo - 1e-6)
                self.assertLessEqual(max(values), hi + 1e-6)
            z = [g[2] for g in ghosts]
            if card["domain"] == "air":
                self.assertAlmostEqual(max(z), 10., places=3)
            elif card["domain"] == "subsurface":
                self.assertAlmostEqual(min(z), -5., places=3)
            elif card["domain"] == "ground":
                self.assertGreater(max(z), .5)
            else:
                self.assertEqual(set(z), {0.})


class SitlCouplings(unittest.TestCase):
    def test_compass_keepout_drives_a_throttle_proportional_heading_spiral(self):
        results = [run_sitl_verification(quad(gnss=(-.04, 0., z))) for z in (.12, .07, .05)]
        clean, near, nearer = results
        self.assertNotIn("DRC_MAG_KEEPOUT", codes(clean))
        for card in (near, nearer):
            self.assertIn("DRC_MAG_KEEPOUT", codes(card))
            coupling = next(c for c in card["couplings"] if c["code"] == "DRC_MAG_KEEPOUT")
            self.assertTrue(15. <= coupling["max_heading_bias_deg"] <= 45.)
            self.assertEqual((coupling["part_id"], coupling["source_part_id"]), ("gnss", "battery"))
            event = next(e for e in card["diagnosed_events"] if e["kind"] == "COMPASS_INTERFERENCE")
            self.assertEqual(event["part_id"], "gnss")
        rms = [c["metrics"]["rms_position_error_m"] for c in results]
        heading = [c["metrics"]["max_heading_error_deg"] for c in results]
        innovation = [c["metrics"]["innovation_peaks"]["mag"] for c in results]
        self.assertTrue(rms[0] < rms[1] < rms[2], rms)
        self.assertTrue(heading[0] < 2 < 10 < heading[1] < heading[2], heading)
        self.assertGreater(innovation[2], 2 * innovation[0])
        self.assertFalse(nearer["passed"])

    def test_keepout_coupling_holds_across_seeds(self):
        for seed in (1, 7, 2024):
            with self.subTest(seed=seed):
                clean = run_sitl_verification(quad(), seed=seed)
                broken = run_sitl_verification(quad(gnss=(-.04, 0., .05)), seed=seed)
                self.assertTrue(clean["passed"])
                self.assertFalse(broken["passed"])
                self.assertGreater(broken["metrics"]["rms_position_error_m"],
                                   1.8 * clean["metrics"]["rms_position_error_m"])

    def test_gnss_sky_cone_occlusion_inflates_hdop(self):
        clean = run_sitl_verification(quad())
        light = run_sitl_verification(quad(extra=[part("radio", "radio", [-.04, 0., .17], connected_to="fc",
                                                       binding="uart://telem1")]))
        shaded = run_sitl_verification(quad(extra=[part("companion", "compute_box", [-.04, 0., .2], connected_to="fc",
                                                        binding="uart://telem1")]))
        hdop = {}
        for name, card in (("light", light), ("shaded", shaded)):
            coupling = next(c for c in card["couplings"] if c["code"] == "DRC_SENSOR_OCCLUSION")
            self.assertEqual((coupling["part_id"], coupling["cone"]), ("gnss", "sky_cone"))
            hdop[name] = coupling["hdop"]
        # HDOP = 0.8 / (open sky share)^2 grows with the occluded share of the sky cone.
        self.assertTrue(.8 < hdop["light"] < 2. < hdop["shaded"], hdop)
        errors = [c["metrics"]["rms_estimation_error_m"] for c in (clean, light, shaded)]
        self.assertTrue(errors[0] < errors[1] < errors[2], errors)
        self.assertGreater(errors[2], 5 * errors[0])
        self.assertEqual(clean["event_counts"]["GNSS_GLITCH"], 0)
        glitches = [e for e in shaded["diagnosed_events"] if e["kind"] == "GNSS_GLITCH"]
        self.assertTrue(glitches)
        self.assertEqual({e["part_id"] for e in glitches}, {"gnss"})
        self.assertFalse(shaded["passed"])
        self.assertGreater(shaded["metrics"]["rms_estimation_error_m"], 2 * clean["metrics"]["rms_estimation_error_m"])
        self.assertGreater(shaded["event_counts"]["GNSS_GLITCH"], 0)
        self.assertEqual(next(e for e in shaded["diagnosed_events"] if e["kind"] == "GNSS_GLITCH")["part_id"], "gnss")

    def test_lidar_horizon_ring_occlusion_opens_a_blind_sector(self):
        clean = run_sitl_verification(ugv())
        blocker = part("mast_camera", "camera", [.25, .07, .38], connected_to="fc", binding="serial://cam")
        blocked = run_sitl_verification(ugv(extra=[blocker]))
        coupling = next(c for c in blocked["couplings"] if c["code"] == "DRC_SENSOR_OCCLUSION")
        self.assertEqual((coupling["part_id"], coupling["source_part_id"]), ("lidar", "mast_camera"))
        self.assertGreater(coupling["blind_width_deg"], 0)
        self.assertAlmostEqual(coupling["blind_center_deg"], 90., delta=1.)
        self.assertEqual(clean["metrics"]["blind_obstacle_encounters"], 0)
        self.assertGreater(blocked["metrics"]["blind_obstacle_encounters"], 0)
        blind = [e for e in blocked["diagnosed_events"] if e["kind"] == "SENSOR_BLIND_ZONE"]
        self.assertTrue(blind and all(e["part_id"] == "lidar" for e in blind))
        self.assertLess(blocked["score_0_100"], clean["score_0_100"])

    def test_lever_arm_unit_typo_diverges_the_estimator_during_turns(self):
        typo = QUAD_PARAMS.replace("GPS_POS1_X,-0.04", "GPS_POS1_X,-40")
        good, bad = run_sitl_verification(QUAD_PARAMS), run_sitl_verification(typo)
        self.assertEqual(bad["input_kind"], "params")
        self.assertIn("DRC_UNIT_TYPO", codes(bad))
        coupling = next(c for c in bad["couplings"] if c["code"] == "DRC_UNIT_TYPO")
        self.assertEqual(coupling["parameter"], "GPS_POS1_X")
        self.assertAlmostEqual(coupling["lever_error_m"], 39.6, places=3)
        self.assertGreater(bad["metrics"]["gnss_rejections"], 0)
        self.assertGreater(bad["metrics"]["ekf_innovation_peak"], 10 * good["metrics"]["ekf_innovation_peak"])
        self.assertGreater(bad["metrics"]["max_position_error_m"], 2.5)
        self.assertGreater(bad["metrics"]["safety_cage_breaches"], 0)
        self.assertTrue(good["passed"])
        self.assertFalse(bad["passed"])

    def test_saved_parameter_lever_mismatch_couples_through_the_audit(self):
        matched = rows("FRAME_CLASS,1", "AHRS_ORIENTATION,0", "GPS1_TYPE,1", "GPS_POS1_X,-0.04", "GPS_POS1_Y,0",
                       "GPS_POS1_Z,-0.12")
        drifted = matched.replace("GPS_POS1_X,-0.04", "GPS_POS1_X,0.40").replace("GPS_POS1_Y,0", "GPS_POS1_Y,0.3")
        ok = run_sitl_verification(quad(), baseline_params=matched)
        off = run_sitl_verification(quad(), baseline_params=drifted)
        self.assertNotIn("DRC_PARAM_MISMATCH", codes(ok))
        self.assertIn("DRC_PARAM_MISMATCH", codes(off))
        arms = {c["parameter"]: c["lever_error_m"] for c in off["couplings"] if c["code"] == "DRC_PARAM_MISMATCH"}
        self.assertEqual(arms, {"GPS_POS1_X": .44, "GPS_POS1_Y": .3})
        self.assertGreater(off["metrics"]["rms_position_error_m"], ok["metrics"]["rms_position_error_m"])
        self.assertFalse(off["passed"])

    def test_low_thrust_to_weight_saturates_motors_and_sags_altitude(self):
        payload = part("payload", "thermal_gimbal", [.12, 0, -.06], connected_to="fc", binding="uart://telem2",
                       mass_g=900)
        heavy = quad(battery="battery_6s_16000mah_heavy", battery_xyz=(0, 0, -.06), extra=[payload])
        clean, card = run_sitl_verification(quad()), run_sitl_verification(heavy)
        margin = next(v for v in run_drc(normalize_rig(heavy))["violations"] if v["code"] == "DRC_THRUST_MARGIN")
        self.assertEqual(margin["severity"], "error")
        self.assertIn("DRC_THRUST_MARGIN", {c["code"] for c in card["couplings"]})
        self.assertGreater(card["metrics"]["motor_saturation_pct"], 5.)
        self.assertEqual(clean["metrics"]["motor_saturation_pct"], 0.)
        self.assertGreater(card["metrics"]["max_vertical_error_m"], 2 * clean["metrics"]["max_vertical_error_m"])
        self.assertGreater(card["metrics"]["max_attitude_error_deg"], 10 * clean["metrics"]["max_attitude_error_deg"])
        self.assertFalse(card["passed"])

    def test_cog_offset_costs_attitude_headroom(self):
        side = part("side_payload", "thermal_gimbal", [0, .2, -.04], connected_to="fc", binding="uart://telem2",
                    mass_g=600)
        clean, card = run_sitl_verification(quad(), physics_mode="point_mass_legacy"), run_sitl_verification(quad(extra=[side]), physics_mode="point_mass_legacy")
        self.assertIn("DRC_COG_OFFSET", {c["code"] for c in card["couplings"]})
        self.assertGreater(card["metrics"]["max_attitude_error_deg"], 4 * clean["metrics"]["max_attitude_error_deg"])
        self.assertFalse(card["passed"])

    def test_underwater_buoyancy_inversion_and_deficit(self):
        clean = run_sitl_verification(rov(), physics_mode="point_mass_legacy")
        inverted = run_sitl_verification(rov(battery_z=.14), physics_mode="point_mass_legacy")
        coupling = next(c for c in inverted["couplings"] if c["code"] == "SITL_BUOYANCY_INVERSION")
        self.assertLess(coupling["metacentric_height_m"], 0)
        self.assertGreater(inverted["metrics"]["max_attitude_error_deg"], 35.)
        self.assertGreater(inverted["metrics"]["safety_cage_breaches"], 0)
        bottle = part("bottle", "compute_subsea_bottle", [0, 0, -.02])
        heavy = run_sitl_verification(rov(extra=[bottle]), physics_mode="point_mass_legacy")
        self.assertIn("SITL_BUOYANCY_DEFICIT", {c["code"] for c in heavy["couplings"]})
        self.assertGreater(heavy["metrics"]["max_vertical_error_m"], 5.)
        self.assertGreater(heavy["metrics"]["motor_saturation_pct"], 50.)
        self.assertLess(clean["metrics"]["max_attitude_error_deg"], 2.)
        self.assertFalse(inverted["passed"] or heavy["passed"])


class SitlFaults(unittest.TestCase):
    LIDAR_QUAD = quad(extra=[part("lidar", "lidar_dome_360", [.16, 0, .18], connected_to="fc", binding="uart://telem2",
                                  fov_deg=360.)])

    def window(self, card, kind, start, end):
        found = [e for e in card["diagnosed_events"] if e["kind"] == kind]
        self.assertTrue(found, card["event_counts"])
        self.assertTrue(all(start - 1e-9 <= e["t_s"] <= end for e in found), [e["t_s"] for e in found])
        return found

    def test_each_injected_fault_is_diagnosed_inside_its_window(self):
        base_quad, base_rov = run_sitl_verification(quad()), run_sitl_verification(rov())
        base_lidar = run_sitl_verification(self.LIDAR_QUAD)
        for base in (base_quad, base_rov, base_lidar):
            self.assertEqual(base["diagnosed_events"], [])
        cases = [
            (quad(), base_quad, dict(kind="compass_emi_spike", start_s=20, end_s=30, severity=.8),
             "COMPASS_INTERFERENCE", "gnss"),
            (quad(), base_quad, dict(kind="gnss_dropout", start_s=20, end_s=35), "GNSS_GLITCH", "gnss"),
            (quad(), base_quad, dict(kind="imu_vibration_clipping", start_s=20, end_s=30, severity=.6),
             "VIBRATION_CLIPPING", "fc"),
            # A blind sector does not move the vehicle; it hides the obstacles beside the route.
            (self.LIDAR_QUAD, base_lidar, dict(kind="lidar_sector_occlusion", start_s=10, end_s=50, severity=.6),
             "SENSOR_BLIND_ZONE", "lidar"),
            (rov(), base_rov, dict(kind="dvl_bottom_lock_loss", start_s=20, end_s=40), "SENSOR_BLIND_ZONE", "dvl"),
            (quad(), base_quad, dict(kind="actuator_degradation", start_s=20, end_s=40, severity=1.),
             "SAFETY_CAGE_BLOCK", "fc"),
        ]
        for rig, base, fault, kind, pid in cases:
            with self.subTest(fault["kind"]):
                card = run_sitl_verification(rig, faults=[fault])
                found = self.window(card, kind, fault["start_s"], fault["end_s"])
                self.assertEqual({e["part_id"] for e in found}, {pid})
                self.assertEqual(card["faults"][0]["target"], pid)
                self.assertTrue(card["faults"][0]["applicable"])
                self.assertLess(card["score_0_100"], base["score_0_100"] - 5)
                metric = ("blind_obstacle_encounters" if fault["kind"] == "lidar_sector_occlusion"
                          else "rms_position_error_m")
                self.assertGreater(card["metrics"][metric], base["metrics"][metric])

    def test_fault_physics_moves_the_metrics(self):
        base = run_sitl_verification(quad(), physics_mode="point_mass_legacy")["metrics"]
        spike = run_sitl_verification(quad(), physics_mode="point_mass_legacy", faults=[dict(kind="compass_emi_spike", start_s=20, end_s=30,
                                                           severity=.8)])["metrics"]
        self.assertGreater(spike["max_heading_error_deg"], 25.)
        self.assertGreater(spike["rms_position_error_m"], 2 * base["rms_position_error_m"])
        dropout = run_sitl_verification(quad(), physics_mode="point_mass_legacy", faults=[dict(kind="gnss_dropout", start_s=20, end_s=35)])["metrics"]
        self.assertGreater(dropout["rms_estimation_error_m"], 1.5 * base["rms_estimation_error_m"])
        vibe = run_sitl_verification(quad(), physics_mode="point_mass_legacy", faults=[dict(kind="imu_vibration_clipping", start_s=20, end_s=30,
                                                          severity=.6)])["metrics"]
        self.assertGreater(vibe["max_vertical_error_m"], 3 * base["max_vertical_error_m"])
        # Severity s removes 70 % x s of the thrust. This quad (thrust-to-weight 3.04) keeps 1.12 at s = 0.9 and
        # flies the figure-8 inside that margin; at s = 0.95 (1.02) and 1.0 (0.91) it saturates and sags.
        degraded = {}
        for severity in (.9, .95, 1.):
            card = run_sitl_verification(quad(), physics_mode="point_mass_legacy", faults=[dict(kind="actuator_degradation", start_s=20, end_s=40,
                                                              severity=severity)])
            degraded[severity] = card
            self.assertAlmostEqual(card["faults"][0]["remaining_authority_share"], 1 - .7 * severity, places=4)
            self.assertTrue(any(n.startswith("actuator_degradation:") for n in card["notes"]))
        self.assertAlmostEqual(degraded[.9]["faults"][0]["remaining_thrust_to_weight"], 1.123, places=2)
        self.assertEqual(degraded[.9]["metrics"]["motor_saturation_pct"], 0.)
        self.assertTrue(degraded[.9]["passed"])
        for severity in (.95, 1.):
            weak = degraded[severity]["metrics"]
            self.assertGreater(weak["motor_saturation_pct"], 10.)
            self.assertGreater(weak["max_vertical_error_m"], 1.5)
            self.assertFalse(degraded[severity]["passed"])
        self.assertLess(degraded[1.]["faults"][0]["remaining_thrust_to_weight"], 1.)
        # Staying outside the cage costs as much as leaving it twice.
        self.assertGreater(degraded[1.]["metrics"]["safety_cage_breach_s"],
                           degraded[.95]["metrics"]["safety_cage_breach_s"])
        self.assertEqual(degraded[1.]["penalties"]["cage_breaches"], 25.)
        self.assertGreater(degraded[1.]["metrics"]["rms_position_error_m"],
                           degraded[.95]["metrics"]["rms_position_error_m"])
        # Ground and marine drives lose authority in proportion and show it at the default severity.
        for rig in (ugv(), usv(), rov()):
            base = run_sitl_verification(rig, physics_mode="point_mass_legacy")["metrics"]
            card = run_sitl_verification(rig, physics_mode="point_mass_legacy", faults=[dict(kind="actuator_degradation", start_s=20, end_s=40)])
            self.assertNotIn("remaining_thrust_to_weight", card["faults"][0])
            self.assertGreater(card["metrics"]["motor_saturation_pct"], base["motor_saturation_pct"] + 5.)
        rov_base = run_sitl_verification(rov(), physics_mode="point_mass_legacy")["metrics"]
        lost = run_sitl_verification(rov(), physics_mode="point_mass_legacy", faults=[dict(kind="dvl_bottom_lock_loss", start_s=20,
                                                         end_s=40)])["metrics"]
        self.assertGreater(lost["rms_position_error_m"], 2 * rov_base["rms_position_error_m"])
        self.assertEqual(base["motor_saturation_pct"], 0.)

    def test_partial_severity_scales_the_effect(self):
        errors = [run_sitl_verification(quad(), faults=[dict(kind="compass_emi_spike", start_s=20, end_s=40,
                                                             severity=s)])["metrics"]["max_heading_error_deg"]
                  for s in (.2, .5, .9)]
        self.assertTrue(errors[0] < errors[1] < errors[2], errors)

    def test_faults_without_a_target_part_are_reported_not_applied(self):
        base = run_sitl_verification(quad())
        card = run_sitl_verification(quad(), faults=[dict(kind="dvl_bottom_lock_loss", start_s=5, end_s=30),
                                                     dict(kind="lidar_sector_occlusion", start_s=5, end_s=30)])
        self.assertEqual([f["applicable"] for f in card["faults"]], [False, False])
        self.assertEqual(card["metrics"], base["metrics"])
        self.assertEqual(len([n for n in card["notes"] if "no matching part" in n]), 2)

    def test_fault_specs_are_validated(self):
        bad = [dict(kind="solar_flare", start_s=1, end_s=2), dict(kind="gnss_dropout", start_s=5, end_s=5),
               dict(kind="gnss_dropout", start_s=1, end_s=2, severity=1.5),
               dict(kind="gnss_dropout", start_s=1, end_s=2, colour="red"),
               dict(kind="gnss_dropout", start_s=-1, end_s=2)]
        for fault in bad:
            with self.subTest(fault), self.assertRaises(ValueError):
                run_sitl_verification(quad(), faults=[fault], duration_s=5.)
        for kind in FAULT_KINDS:
            card = run_sitl_verification(quad(), duration_s=5., faults=[dict(kind=kind, start_s=1, end_s=3)])
            self.assertEqual(card["faults"][0]["kind"], kind)


class SitlRevisions(unittest.TestCase):
    def test_rev_n_to_rev_n_plus_1_fix_is_improved(self):
        broken = dict(quad(gnss=(-.04, 0., .05)), revision_num=1)
        fixed = dict(quad(), revision_num=2)
        report = compare_sitl_revisions(broken, fixed)
        self.assertEqual(report["verdict"], "IMPROVED")
        self.assertIn("DRC_MAG_KEEPOUT", report["resolved_drc_codes"])
        self.assertEqual(report["introduced_drc_codes"], [])
        self.assertGreater(report["score_delta"], 20)
        self.assertGreater(report["rms_error_reduction_pct"], 40)
        self.assertLess(report["event_count_delta"]["COMPASS_INTERFERENCE"], 0)
        self.assertEqual((report["before"]["revision_num"], report["after"]["revision_num"]), (1, 2))
        reverse = compare_sitl_revisions(fixed, broken)
        self.assertEqual(reverse["verdict"], "REGRESSED")
        self.assertEqual(reverse["introduced_drc_codes"], report["resolved_drc_codes"])
        same = compare_sitl_revisions(fixed, fixed)
        self.assertEqual((same["verdict"], same["score_delta"], same["rms_error_reduction_pct"]), ("UNCHANGED", 0., 0.))

    def test_compare_between_two_failing_revisions_needs_score_and_error_to_agree(self):
        nearer, near = quad(gnss=(-.04, 0., .05)), quad(gnss=(-.04, 0., .07))
        worse = compare_sitl_revisions(near, nearer)
        self.assertFalse(worse["before"]["passed"] or worse["after"]["passed"])
        self.assertEqual(worse["verdict"], "REGRESSED")
        self.assertLess(worse["score_delta"], -2)
        self.assertLess(worse["rms_error_reduction_pct"], 0)
        better = compare_sitl_revisions(nearer, near)
        self.assertEqual(better["verdict"], "IMPROVED")
        self.assertGreater(better["rms_error_reduction_pct"], 0)
        self.assertTrue(better["verdict_basis"])

    def test_compare_runs_the_identical_fault_profile_on_parameter_revisions(self):
        typo = QUAD_PARAMS.replace("GPS_POS1_X,-0.04", "GPS_POS1_X,-40")
        faults = [dict(kind="gnss_dropout", start_s=30, end_s=33)]
        report = compare_sitl_revisions(typo, QUAD_PARAMS, faults=faults)
        self.assertEqual(report["verdict"], "IMPROVED")
        self.assertIn("DRC_UNIT_TYPO", report["resolved_drc_codes"])
        self.assertGreater(report["rms_error_reduction_pct"], 90)
        self.assertEqual(report["identical_profile"]["faults"], faults)


class SitlEvidence(Scratch):
    def test_runs_are_deterministic_and_seeded(self):
        faults = [dict(kind="gnss_dropout", start_s=10, end_s=20, severity=.5)]
        a = run_sitl_verification(ugv(), faults=faults, seed=11)
        b = run_sitl_verification(ugv(), faults=faults, seed=11)
        c = run_sitl_verification(ugv(), faults=faults, seed=12)
        self.assertEqual(json.dumps(a, sort_keys=True), json.dumps(b, sort_keys=True))
        self.assertNotEqual(a["metrics"], c["metrics"])
        self.assertNotEqual(a["run_id"], c["run_id"])
        self.assertEqual(a["run"]["created_at_ms"], 0)

    def test_jsonl_observations_read_back_through_log_xray_and_replay(self):
        card = run_sitl_verification(quad())
        lines = card["observations_jsonl"].splitlines()
        self.assertEqual(len(lines), 601)
        first = json.loads(lines[0])
        self.assertEqual(set(first), {"platform_id", "source", "node_id", "observed_at_us", "lat_deg", "lon_deg",
                                      "alt_m"})
        report = inspect_log(card["observations_jsonl"].encode(), "sitl.jsonl", paired=False)
        self.assertEqual(report["detected_format"], "jsonl")
        self.assertEqual(len(report["positions"]), 601)
        self.assertAlmostEqual(report["summary"]["duration_s"], 60., places=6)
        check = card["observation_check"]
        self.assertLess(check["max_reprojection_error_m"], 1e-3)
        self.assertGreaterEqual(check["studio_replay"]["frames"], 601)
        self.assertEqual(check["studio_replay"]["verdict"], "NOMINAL")
        self.assertEqual(check["egress_bytes"], 0)

    def test_clean_runs_replay_nominal_relative_to_their_first_fix(self):
        # The replay places a log relative to its first fix and checks it against the home-relative cage, so every
        # mission must start at home and the t = 0 record must carry the height set at arming.
        for rig in (quad(), dict(quad(), chassis="vtol"), ugv(), dict(ugv(), chassis="ugv_quadruped"), usv(), rov(),
                    dict(rov(), chassis="auv_torpedo")):
            for seed in (0, 2, 18, 21):
                with self.subTest(chassis=rig["chassis"], seed=seed):
                    card = run_sitl_verification(rig, physics_mode="point_mass_legacy", seed=seed, duration_s=30.)
                    self.assertTrue(card["passed"], card["metrics"])
                    self.assertEqual(card["observation_check"]["studio_replay"]["verdict"], "NOMINAL")
                    first = json.loads(card["observations_jsonl"].splitlines()[0])
                    self.assertEqual(first["alt_m"], 0.)
                    self.assertEqual(card["run"]["frames"][0]["ghost_xyz_m"][:2], [0., 0.])

    def test_run_is_a_studio_compatible_replay(self):
        card = run_sitl_verification(quad(gnss=(-.04, 0., .05)))
        run = card["run"]
        self.assertEqual(run["source"], "agent_sim")
        self.assertEqual(run["comparison"]["mode"], "command_vs_estimate")
        self.assertEqual(run["comparison"]["reference_short"], "SITL Physics Truth")
        self.assertEqual(run["verdict"], "ISSUES_FOUND")
        kinds = {e["kind"] for e in run["events"]}
        self.assertLessEqual(kinds, set(EVENT_KINDS))
        self.assertIn("COMPASS_INTERFERENCE", kinds)
        ids = {p["part_id"] for p in run["rig"]["parts"]}
        for f in run["frames"]:
            self.assertLessEqual(set(f["part_statuses"]), ids)
        store = StudioStore(self.tmp / "studio")
        store.save(run)
        index = json.loads((self.tmp / "studio" / "index.json").read_text())
        self.assertEqual(index["active_run_id"], card["run_id"])
        self.assertTrue(store.path(card["run_id"]).exists())
        stored = store.get(card["run_id"])
        self.assertEqual(len(stored["frames"]), len(run["frames"]))
        self.assertEqual(stored["frames"][-1]["real_xyz_m"], run["frames"][-1]["real_xyz_m"])

    def test_no_socket_is_opened_anywhere(self):
        calls = []

        class Refused(socket.socket):
            def __init__(self, *args, **kwargs):
                calls.append(args)
                raise AssertionError("socket opened")

        def refuse(*args, **kwargs):
            calls.append(args)
            raise AssertionError("network used")

        saved = socket.socket, socket.create_connection, socket.getaddrinfo
        socket.socket, socket.create_connection, socket.getaddrinfo = Refused, refuse, refuse
        try:
            analyze_mesh(glb(box_triangles(.1, .1, .1)))
            imported = import_urdf(CHAIN)
            card = run_sitl_verification(imported, faults=[dict(kind="gnss_dropout", start_s=5, end_s=10)])
            compare_sitl_revisions(quad(gnss=(-.04, 0., .05)), quad(), duration_s=20.)
        finally:
            socket.socket, socket.create_connection, socket.getaddrinfo = saved
        self.assertEqual(calls, [])
        self.assertEqual(card["egress_bytes"], 0)

    def test_urdf_import_result_feeds_the_harness_with_its_custom_catalog(self):
        text = robot("mapping_quad", link("base_link"), link("fc_link"), joint("fc", "base_link", "fc_link", "0 0 .02"),
                     link("battery_link"), joint("b", "base_link", "battery_link", "0 0 -0.032"),
                     link("gps_link", '<visual><geometry><cylinder radius="0.045" length="0.03"/></geometry></visual>'),
                     joint("g", "base_link", "gps_link", "-0.04 0 0.13"),
                     *[link(f"rotor_{i}") for i in range(4)],
                     *[joint(f"r{i}", "base_link", f"rotor_{i}", kind="continuous") for i in range(4)])
        imported = import_urdf(text)
        self.assertEqual(by_link(imported)["gps_link"]["source"], "custom_geometry")
        card = run_sitl_verification(imported)
        self.assertEqual(card["chassis"], "quadrotor")
        self.assertTrue(card["passed"], card["metrics"])
        self.assertNotIn("studio_replay", card["observation_check"])
        with self.assertRaises(ValueError):
            run_sitl_verification(imported["rig"])

    def test_inputs_are_validated(self):
        for kwargs in (dict(duration_s=0), dict(duration_s=4000), dict(dt_s=0), dict(dt_s=2.),
                       dict(duration_s=600, dt_s=.01), dict(seed=True), dict(seed=1.5)):
            with self.subTest(kwargs), self.assertRaises(ValueError):
                run_sitl_verification(quad(), **kwargs)
        with self.assertRaises(ValueError):
            run_sitl_verification(42)
        coarse = run_sitl_verification(quad(), duration_s=30., dt_s=.5)
        self.assertEqual(len(coarse["run"]["frames"]), 61)
        self.assertTrue(coarse["closed_loop_passed"])


# ============================================================================================ hygiene

class Hygiene(unittest.TestCase):
    def test_owned_files_pass_the_public_surface_guard(self):
        for rel in OWNED:
            text = (ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(rel):
                self.assertIsNone(PRIVATE.search(text))
                self.assertIsNone(re.search(r"/(?:Users|home)/[A-Za-z]", text))
                self.assertIsNone(re.search(r"\b(?:EC|UN|CAP|ADR|SFA|DR|WP|AUD2|MUS-UX)-\d", text))
                self.assertIsNone(re.search(r"https?://[^\s\"')]*(?:cdn|unpkg|jsdelivr)", text, re.IGNORECASE))

    def test_modules_import_only_the_standard_library_and_musubi_bench(self):
        stdlib = getattr(sys, "stdlib_module_names", None)
        for rel in MODULES:
            tree = ast.parse((ROOT / rel).read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    if node.level:
                        continue
                    names = [node.module.split(".")[0]]
                else:
                    continue
                for name in names:
                    with self.subTest(rel=rel, module=name):
                        self.assertNotIn(name, ("numpy", "trimesh", "lxml", "requests", "urllib3", "scipy"))
                        if stdlib is not None:
                            self.assertIn(name, stdlib | {"__future__"})

    def test_these_tests_use_no_mock_objects(self):
        tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                imported |= {f"{node.module}.{a.name}" for a in node.names}
                imported.add(node.module or "")
        self.assertFalse({name for name in imported if "mock" in name.lower()})
        tests = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]
        self.assertGreaterEqual(len(tests), 35)


if __name__ == "__main__":
    unittest.main()
