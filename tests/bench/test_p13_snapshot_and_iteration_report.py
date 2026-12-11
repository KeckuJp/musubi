"""Track 3 unit tests for pure-stdlib 3D/waveform PNG snapshots and before/after iteration reports."""

from __future__ import annotations

import ast
import base64
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
import socket
import struct
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch
import zlib

import musubi_bench.iteration_report as iteration_report_mod
from musubi_bench.catalog_loader import PRIVATE
from musubi_bench.drc import run_drc
from musubi_bench.iteration_report import (
    CLAIM_CEILING,
    SCHEMA as REPORT_SCHEMA,
    generate_iteration_report,
)
from musubi_bench.log_samples import bin_sample, tlog_sample, ulg_sample
from musubi_bench.sitl_harness import run_sitl_verification
from musubi_bench.snapshot_renderer import (
    Canvas,
    SCHEMA as SNAPSHOT_SCHEMA,
    VIEWS,
    render_snapshot,
)
from musubi_bench.spatial import normalize_rig, part
from musubi_bench.studio_replay import log_run
from musubi_bench.studio_samples import sample


_HTML_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})

_FALLBACK_STDLIB = frozenset({
    "__future__", "ast", "base64", "collections", "contextlib", "copy",
    "dataclasses", "functools", "hashlib", "html", "inspect", "io", "itertools",
    "json", "math", "os", "pathlib", "random", "re", "shlex", "socket", "stat",
    "struct", "sys", "tempfile", "time", "types", "typing", "unicodedata",
    "unittest", "uuid", "xml", "zlib",
})


class _StrictHTMLBalanceValidator(HTMLParser):
    """Verify balanced open/close tags, CSP meta header, and embedded data-URI images."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.metas: list[dict[str, str | None]] = []
        self.imgs: list[dict[str, str | None]] = []
        self.scripts: int = 0
        self.checkboxes: list[dict[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = dict(attrs)
        if t == "meta":
            self.metas.append(attr_map)
        elif t == "img":
            self.imgs.append(attr_map)
        elif t == "script":
            self.scripts += 1
        elif t == "input" and attr_map.get("type") == "checkbox":
            self.checkboxes.append(attr_map)
        if t not in _HTML_VOID_TAGS:
            self.stack.append(t)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = dict(attrs)
        if t == "meta":
            self.metas.append(attr_map)
        elif t == "img":
            self.imgs.append(attr_map)
        elif t == "input" and attr_map.get("type") == "checkbox":
            self.checkboxes.append(attr_map)

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _HTML_VOID_TAGS:
            return
        if not self.stack or self.stack[-1] != t:
            self.errors.append(f"Mismatched closing </{t}>; open stack={self.stack}")
            return
        self.stack.pop()


def _decode_png_rgb(data: bytes) -> tuple[int, int, bytes]:
    """Strictly validate PNG signature, chunk CRCs, IHDR, IDAT zlib stream, and IEND."""
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("Invalid PNG 8-byte signature")
    pos = 8
    width = height = 0
    saw_ihdr = saw_iend = False
    idat_parts: list[bytes] = []
    while pos < len(data):
        if pos + 8 > len(data):
            raise AssertionError("Truncated PNG chunk header")
        length, tag = struct.unpack(">I4s", data[pos : pos + 8])
        pos += 8
        if pos + length + 4 > len(data):
            raise AssertionError(f"Truncated PNG chunk {tag!r}")
        payload = data[pos : pos + length]
        (crc_expected,) = struct.unpack(">I", data[pos + length : pos + length + 4])
        pos += length + 4
        crc_actual = zlib.crc32(tag + payload) & 0xFFFFFFFF
        if crc_actual != crc_expected:
            raise AssertionError(f"CRC mismatch on chunk {tag!r}")
        if tag == b"IHDR":
            saw_ihdr = True
            width, height, bit_depth, color_type, comp, filt, interlace = struct.unpack(">IIBBBBB", payload)
            if (bit_depth, color_type, comp, filt, interlace) != (8, 2, 0, 0, 0):
                raise AssertionError("Expected 8-bit Truecolor non-interlaced IHDR")
        elif tag == b"IDAT":
            idat_parts.append(payload)
        elif tag == b"IEND":
            saw_iend = True
            if pos != len(data):
                raise AssertionError("Trailing bytes after IEND")
            break
    if not (saw_ihdr and saw_iend and idat_parts):
        raise AssertionError("Missing required IHDR / IDAT / IEND chunks")
    raw = zlib.decompress(b"".join(idat_parts))
    stride = 1 + width * 3
    if len(raw) != height * stride:
        raise AssertionError(f"Unexpected raw decompressed length {len(raw)} vs {height * stride}")
    for y in range(height):
        if raw[y * stride] != 0:
            raise AssertionError(f"Unexpected row filter byte at scanline {y}")
    return width, height, raw


def _count_red_violation_pixels(raw: bytes, width: int, height: int) -> int:
    """Count rendered violation pixels satisfying R > 200 and G < 100."""
    stride = 1 + width * 3
    red_count = 0
    for y in range(height):
        row_start = y * stride + 1
        row_end = row_start + width * 3
        for idx in range(row_start, row_end, 3):
            if raw[idx] > 200 and raw[idx + 1] < 100:
                red_count += 1
    return red_count


def _quadrant_color_stats(raw: bytes, width: int, height: int) -> list[tuple[int, int]]:
    """Return (distinct_rgb_count, non_bg_pixel_count) for each of the 4 quadrants."""
    stride = 1 + width * 3
    mid_x, mid_y = width // 2, height // 2
    bg = (11, 16, 27)
    boxes = [
        (0, 56, mid_x, mid_y),
        (mid_x, 56, width, mid_y),
        (0, mid_y, mid_x, height),
        (mid_x, mid_y, width, height),
    ]
    stats: list[tuple[int, int]] = []
    for x0, y0, x1, y1 in boxes:
        colors: set[tuple[int, int, int]] = set()
        non_bg = 0
        for y in range(y0, y1, 2):
            base = y * stride + 1
            for x in range(x0, x1, 2):
                off = base + x * 3
                rgb = (raw[off], raw[off + 1], raw[off + 2])
                colors.add(rgb)
                if rgb != bg:
                    non_bg += 1
        stats.append((len(colors), non_bg))
    return stats


def _make_broken_and_fixed_quadrotors() -> tuple[dict, dict]:
    """Rev 1 has DRC_MAG_KEEPOUT + DRC_SENSOR_OCCLUSION; Rev 2 resolves both cleanly."""
    rev1 = normalize_rig({
        "rig_id": "quad-iter-rev1",
        "revision_num": 1,
        "name": "Survey Quad Rev 1 (Broken Placement)",
        "chassis": "quadrotor",
        "chassis_span_m": 0.65,
        "updated_at_ms": 0,
        "authored_by": "test",
        "parts": [
            part("fc-1", "flight_controller", [0.0, 0.0, 0.02], connected_to=None, binding="serial:///dev/ttyAMA0"),
            # Battery placed right below GNSS within <55 mm -> DRC_MAG_KEEPOUT error!
            part("bat-1", "battery", [-0.02, 0.0, 0.01], connected_to="fc-1", binding="power://main"),
            # GNSS tucked directly underneath compute_box & beside battery -> DRC_MAG_KEEPOUT + DRC_SENSOR_OCCLUSION!
            part("gnss-1", "gnss", [-0.02, 0.0, 0.055], connected_to="fc-1", binding="uart://gps1?baud=115200"),
            part("comp-1", "compute_box", [-0.02, 0.0, 0.098], connected_to="fc-1", binding="local://companion"),
            part("cam-1", "camera", [0.15, 0.0, -0.02], [0.0, -25.0, 0.0], connected_to="comp-1", binding="csi://cam0", fov_deg=70.0),
        ],
    })
    rev2 = normalize_rig({
        "rig_id": "quad-iter-rev2",
        "revision_num": 2,
        "parent_rig_id": "quad-iter-rev1",
        "name": "Survey Quad Rev 2 (Mast Raised & Isolated)",
        "chassis": "quadrotor",
        "chassis_span_m": 0.65,
        "updated_at_ms": 0,
        "authored_by": "test",
        "parts": [
            part("fc-1", "flight_controller", [0.0, 0.0, 0.02], connected_to=None, binding="serial:///dev/ttyAMA0"),
            part("bat-1", "battery", [0.0, 0.0, -0.045], connected_to="fc-1", binding="power://main"),
            # GNSS raised onto mast >180 mm from battery and well above companion box!
            part("gnss-1", "gnss", [-0.055, 0.0, 0.148], connected_to="fc-1", binding="uart://gps1?baud=115200"),
            part("comp-1", "compute_box", [0.015, 0.0, 0.072], connected_to="fc-1", binding="local://companion"),
            part("cam-1", "camera", [0.15, 0.0, -0.02], [0.0, -25.0, 0.0], connected_to="comp-1", binding="csi://cam0", fov_deg=70.0),
        ],
    })
    return rev1, rev2


class TestP13SnapshotAndIterationReport(unittest.TestCase):
    def test_png_validity_quadrants_and_all_five_views(self) -> None:
        _, clean_rig = _make_broken_and_fixed_quadrotors()
        card = run_sitl_verification(clean_rig, duration_s=24.0)
        drc = run_drc(clean_rig)
        # Warm up internal caches once before measuring per-snapshot render latency.
        render_snapshot(clean_rig, view="iso", width=320, height=200, drc_report=drc)

        for view in VIEWS:
            timings: list[float] = []
            snap = {}
            for _ in range(2):
                t0 = time.perf_counter()
                snap = render_snapshot(card, view=view, width=1280, height=800, drc_report=drc)
                timings.append((time.perf_counter() - t0) * 1000.0)
            elapsed_ms = min(timings)
            self.assertEqual(snap["schema"], SNAPSHOT_SCHEMA)
            self.assertEqual(snap["view"], view)
            self.assertEqual(snap["width"], 1280)
            self.assertEqual(snap["height"], 800)
            self.assertEqual(snap["egress_bytes"], 0)
            self.assertIsNone(PRIVATE.search(snap["caption"]))
            self.assertIsNone(PRIVATE.search(snap["png_base64"]))

            png_bytes = base64.b64decode(snap["png_base64"])
            self.assertEqual(len(png_bytes), snap["byte_length"])
            self.assertEqual(sha256(png_bytes).hexdigest(), snap["sha256"])

            w, h, raw = _decode_png_rgb(png_bytes)
            self.assertEqual((w, h), (1280, 800))
            self.assertLess(elapsed_ms, 2000.0, f"Snapshot view {view} exceeded 2000 ms ({elapsed_ms:.1f} ms)")

            if view == "quad_panel":
                qstats = _quadrant_color_stats(raw, w, h)
                for q_idx, (distinct_colors, non_bg) in enumerate(qstats, 1):
                    self.assertGreaterEqual(distinct_colors, 8, f"Quadrant {q_idx} lacks multi-color rendering")
                    self.assertGreater(non_bg, 1500, f"Quadrant {q_idx} appears sparse/empty")

    def test_visual_sensitivity_and_sha256_determinism(self) -> None:
        rev1_broken, rev2_clean = _make_broken_and_fixed_quadrotors()
        drc1 = run_drc(rev1_broken)
        drc2 = run_drc(rev2_clean)
        codes1 = {v["code"] for v in drc1["violations"]}
        self.assertIn("DRC_MAG_KEEPOUT", codes1)
        self.assertIn("DRC_SENSOR_OCCLUSION", codes1)
        self.assertTrue(drc2["passed"])
        self.assertEqual(drc2["violations"], [])

        # Static rig visual sensitivity + determinism
        snap_broken_a = render_snapshot(rev1_broken, view="quad_panel", width=1280, height=800)
        snap_broken_b = render_snapshot(rev1_broken, view="quad_panel", width=1280, height=800)
        self.assertEqual(snap_broken_a["sha256"], snap_broken_b["sha256"])
        self.assertEqual(snap_broken_a["png_base64"], snap_broken_b["png_base64"])

        snap_clean = render_snapshot(rev2_clean, view="quad_panel", width=1280, height=800)
        _, _, raw_broken = _decode_png_rgb(base64.b64decode(snap_broken_a["png_base64"]))
        _, _, raw_clean = _decode_png_rgb(base64.b64decode(snap_clean["png_base64"]))

        red_broken = _count_red_violation_pixels(raw_broken, 1280, 800)
        red_clean = _count_red_violation_pixels(raw_clean, 1280, 800)
        self.assertGreater(
            red_broken,
            red_clean + 1000,
            f"Broken rig must render measurably more red violation pixels ({red_broken} vs {red_clean})",
        )

        # Closed-loop SITL snapshot sensitivity
        card_broken = run_sitl_verification(rev1_broken, duration_s=30.0)
        card_clean = run_sitl_verification(rev2_clean, duration_s=30.0)
        sitl_snap_broken = render_snapshot(card_broken, view="quad_panel")
        sitl_snap_clean = render_snapshot(card_clean, view="quad_panel")
        _, _, s_raw_b = _decode_png_rgb(base64.b64decode(sitl_snap_broken["png_base64"]))
        _, _, s_raw_c = _decode_png_rgb(base64.b64decode(sitl_snap_clean["png_base64"]))
        self.assertGreater(
            _count_red_violation_pixels(s_raw_b, 1280, 800),
            _count_red_violation_pixels(s_raw_c, 1280, 800) + 1000,
        )

    def test_all_domains_and_telemetry_trace_seam(self) -> None:
        # UGV, USV, UUV (ROV), plus custom Space/CubeSat rig with Sun vector & 6-DoF telemetry_trace
        rov_rig = normalize_rig({
            "rig_id": "rov-subsea-1",
            "name": "Subsea ROV",
            "chassis": "rov",
            "updated_at_ms": 0,
            "buoyancy_center_xyz_m": [0.0, 0.0, -0.05],
            "parts": [
                part("fc-rov", "flight_controller", [0.0, 0.0, 0.02]),
                part("bat-rov", "battery", [0.0, 0.0, 0.09], connected_to="fc-rov", binding="power://main"),
            ],
        })
        snap_rov = render_snapshot(rov_rig, view="side", width=800, height=500)
        w, h, _ = _decode_png_rgb(base64.b64decode(snap_rov["png_base64"]))
        self.assertEqual((w, h), (800, 500))

        # Space domain rig + telemetry_trace seam
        space_rig = {
            "rig_id": "cubesat-6u-rev1",
            "name": "6U LEO CubeSat Bus",
            "chassis": "cubesat_6u",
            "domain": "space",
            "chassis_span_m": 0.60,
            "sun_vector_body_xyz": [0.65, 0.25, 0.72],
            "updated_at_ms": 0,
            "parts": [
                {"part_id": "obc-1", "kind": "flight_controller", "mount_xyz_m": [0.0, 0.0, 0.0], "mount_rpy_deg": [0.0, 0.0, 0.0]},
                {"part_id": "star-tracker-1", "kind": "camera", "mount_xyz_m": [0.12, 0.0, 0.14], "mount_rpy_deg": [0.0, 15.0, 0.0], "connected_to": "obc-1", "binding": "csi://cam0"},
                {"part_id": "eps-bat-1", "kind": "battery", "mount_xyz_m": [-0.10, 0.0, -0.08], "mount_rpy_deg": [0.0, 0.0, 0.0], "connected_to": "obc-1", "binding": "power://bus"},
            ],
        }
        fake_space_card = {
            "schema": "musubi.sitl.verification/1",
            "passed": True,
            "score_0_100": 93.5,
            "domain": "space",
            "physics_fidelity": "6dof_orbital_reaction_wheel",
            "model_assumptions": ["Keplerian two-body LEO propagation with reaction wheel momentum budget."],
            "metrics": {
                "rms_position_error_m": 0.04,
                "max_position_error_m": 0.11,
                "max_attitude_error_deg": 0.42,
                "safety_cage_breaches": 0,
                "motor_saturation_pct": 12.5,
            },
            "telemetry_trace": {
                "t_s": [i * 1.0 for i in range(30)],
                "roll_deg": [0.2 * ((i % 5) - 2) for i in range(30)],
                "pitch_deg": [0.15 * ((i % 4) - 1.5) for i in range(30)],
                "yaw_err_deg": [0.3 * ((i % 6) - 2.5) for i in range(30)],
                "pos_err_m": [0.02 + 0.002 * i for i in range(30)],
                "rw_momentum_pct": [18.0 + 1.4 * i for i in range(30)],
                "motor_saturation_pct": [5.0 + 0.3 * i for i in range(30)],
            },
            "run": {
                "title": "6U Orbital Pointing Pass",
                "verdict": "NOMINAL",
                "rig": space_rig,
                "comparison": {"has_secondary": True},
                "frames": [
                    {
                        "t_s": float(i),
                        "real_xyz_m": [i * 0.4, 0.2 * i, 0.0],
                        "ghost_xyz_m": [i * 0.4, 0.19 * i, 0.0],
                        "real_rpy_deg": [0.2, -0.1, 5.0],
                        "ghost_rpy_deg": [0.0, 0.0, 5.0],
                        "uncertainty_m": 0.05,
                        "signal_state": "ok",
                        "guard_blocked": False,
                        "part_statuses": {},
                    }
                    for i in range(30)
                ],
                "events": [],
                "summary": {"mean_divergence_m": 0.04, "max_divergence_m": 0.11},
            },
        }
        for view in ("quad_panel", "iso", "trajectory_compare"):
            snap = render_snapshot(fake_space_card, view=view, width=960, height=600)
            self.assertIn("SAT", snap["caption"])
            w, h, _ = _decode_png_rgb(base64.b64decode(snap["png_base64"]))
            self.assertEqual((w, h), (960, 600))

    def test_iteration_report_rev1_to_rev2_end_to_end(self) -> None:
        rev1, rev2 = _make_broken_and_fixed_quadrotors()

        def _forbid_socket(*_args: object, **_kwargs: object) -> None:
            raise AssertionError("Network socket access is strictly forbidden (egress=0)")

        with tempfile.TemporaryDirectory(prefix="musubi-t3-report-") as tmp:
            out_dir = Path(tmp) / "bundle"
            with patch.object(socket, "socket", side_effect=_forbid_socket), patch.object(
                socket, "create_connection", side_effect=_forbid_socket
            ):
                report = generate_iteration_report(
                    rev1,
                    rev2,
                    duration_s=25.0,
                    seed=42,
                    output_dir=out_dir,
                )

            self.assertEqual(report["schema"], REPORT_SCHEMA)
            self.assertEqual(report["verdict"], "IMPROVED")
            self.assertGreater(report["score_after"], report["score_before"])
            self.assertGreater(report["score_delta"], 0.0)
            self.assertIn("DRC_MAG_KEEPOUT", report["resolved_codes"])
            self.assertIn("DRC_SENSOR_OCCLUSION", report["resolved_codes"])
            self.assertEqual(report["remaining_codes"], [])
            self.assertEqual(report["egress_bytes"], 0)
            self.assertEqual(report["claim_ceiling"], CLAIM_CEILING)
            self.assertTrue(report["physics_fidelity"])
            self.assertGreaterEqual(len(report["model_assumptions"]), 2)

            # Explicit N/A rows present in coupled scorecard
            na_rows = [r for r in report["scorecard_rows"] if r["after_status"] == "N/A"]
            self.assertGreaterEqual(len(na_rows), 1)

            # Locked HUMAN_REVIEW_REQUIRED sign-off checks
            signoff = report["human_signoff"]
            self.assertEqual(signoff["status"], "HUMAN_REVIEW_REQUIRED")
            self.assertIs(signoff["agent_auto_pass_allowed"], False)
            self.assertIsNone(signoff["reviewer"])
            self.assertIsNone(signoff["acceptance_owner"])
            self.assertIsNone(signoff["ux_observer"])
            for sec in signoff["sections"]:
                for item in sec["items"]:
                    self.assertIs(item["checked"], False)

            # Strict HTML validation: balanced tags, CSP, 4 data-URI PNGs, zero scripts/external links
            html_str = report["html"]
            md_str = report["markdown"]
            self.assertIsNone(PRIVATE.search(html_str))
            self.assertIsNone(PRIVATE.search(md_str))
            self.assertIsNone(PRIVATE.search(json.dumps(report, ensure_ascii=False)))

            parser = _StrictHTMLBalanceValidator()
            parser.feed(html_str)
            self.assertEqual(parser.errors, [])
            self.assertEqual(parser.stack, [])
            self.assertEqual(parser.scripts, 0)
            self.assertIsNone(re.search(r"https?://", html_str, re.IGNORECASE))

            csp_metas = [
                m for m in parser.metas
                if (m.get("http-equiv") or "").lower() == "content-security-policy"
            ]
            self.assertEqual(len(csp_metas), 1)
            self.assertEqual(
                csp_metas[0]["content"],
                "default-src 'none'; img-src data:; style-src 'unsafe-inline'",
            )

            self.assertEqual(len(parser.imgs), 4)
            for img in parser.imgs:
                src = img.get("src") or ""
                self.assertTrue(src.startswith("data:image/png;base64,"))
                raw_png = base64.b64decode(src.removeprefix("data:image/png;base64,"))
                _decode_png_rgb(raw_png)

            self.assertGreaterEqual(len(parser.checkboxes), 5)
            for cb in parser.checkboxes:
                self.assertIn("disabled", cb)
                self.assertNotIn("checked", cb)

            self.assertIn("HUMAN_REVIEW_REQUIRED", html_str)
            self.assertIn("未定", html_str)
            self.assertIn(CLAIM_CEILING, html_str)
            self.assertIn("HUMAN_REVIEW_REQUIRED", md_str)
            self.assertIn("未定", md_str)
            self.assertIn("before_quad.png", md_str)
            self.assertIn("after_quad.png", md_str)

            # Verify all 6 artifacts written to output_dir
            expected_names = {
                "iteration_report.html",
                "iteration_report.md",
                "before_quad.png",
                "after_quad.png",
                "before_side.png",
                "after_side.png",
            }
            self.assertEqual({Path(p).name for p in report["written_files"]}, expected_names)
            for fname in expected_names:
                fpath = out_dir / fname
                self.assertTrue(fpath.is_file(), f"Missing written artifact {fname}")
                if fname.endswith(".png"):
                    _decode_png_rgb(fpath.read_bytes())

    def test_iteration_report_on_studio_run_replays_and_explicit_eight_axis(self) -> None:
        # Compare Studio run #2 (faulty datum shift + cage block) -> Studio run #1 (clean baseline)
        faulty_run = sample(2)
        clean_run = sample(1)
        eight_before = {
            "axes": [
                {"axis_id": "nav_observability", "label": "Navigation Observability", "status": "fail", "detail": "HAE/MSL datum jump +36.7 m"},
                {"axis_id": "orbital_thermal", "label": "Orbital Vacuum Thermal", "status": "N/A", "detail": "N/A for atmospheric quadrotor"},
            ]
        }
        eight_after = {
            "axes": [
                {"axis_id": "nav_observability", "label": "Navigation Observability", "status": "pass", "detail": "Consistent MSL geoid height"},
                {"axis_id": "orbital_thermal", "label": "Orbital Vacuum Thermal", "status": "N/A", "detail": "N/A for atmospheric quadrotor"},
            ]
        }
        report = generate_iteration_report(
            faulty_run,
            clean_run,
            before_eight_axis=eight_before,
            after_eight_axis=eight_after,
        )
        self.assertEqual(report["workflow"], "studio_replay")
        self.assertEqual(report["verdict"], "IMPROVED")
        self.assertGreater(report["score_after"], report["score_before"])
        self.assertIn("SAFETY_CAGE_BLOCK", report["resolved_codes"])
        self.assertEqual(len(report["scorecard_rows"]), 2)
        self.assertEqual(report["scorecard_rows"][1]["after_status"], "N/A")
        self.assertIsNone(PRIVATE.search(report["html"]))
        self.assertIsNone(PRIVATE.search(report["markdown"]))

        # Identical inputs yield deterministic report HTML/Markdown
        report_again = generate_iteration_report(
            faulty_run,
            clean_run,
            before_eight_axis=eight_before,
            after_eight_axis=eight_after,
        )
        self.assertEqual(report["snapshots"], report_again["snapshots"])
        self.assertEqual(report["html"], report_again["html"])
        self.assertEqual(report["markdown"], report_again["markdown"])

    def test_real_flight_log_import_snapshot_and_iteration_report(self) -> None:
        _, clean_rig = _make_broken_and_fixed_quadrotors()
        run_ulg = log_run(ulg_sample(), "ekf_drift.ulg", clean_rig)
        run_bin = log_run(bin_sample(), "bench_cut.bin", clean_rig)
        run_tlog = log_run(tlog_sample(), "flight_swap.tlog", clean_rig)

        for replay in (run_ulg, run_bin, run_tlog):
            snap = render_snapshot(replay, view="trajectory_compare", width=960, height=600)
            w, h, _ = _decode_png_rgb(base64.b64decode(snap["png_base64"]))
            self.assertEqual((w, h), (960, 600))
            self.assertIsNone(PRIVATE.search(snap["caption"]))

        rep = generate_iteration_report(run_tlog, run_ulg)
        self.assertEqual(rep["workflow"], "studio_replay")
        self.assertIsNone(PRIVATE.search(rep["html"]))
        self.assertIsNone(PRIVATE.search(rep["markdown"]))

    def test_track1_8axis_and_track2_physics_mode_dynamic_seams(self) -> None:
        rev1, rev2 = _make_broken_and_fixed_quadrotors()
        received_modes: list[str] = []

        def _fake_upgraded_sitl(
            rig_or_params: dict,
            *,
            duration_s: float = 60.0,
            faults: list[dict] | None = None,
            seed: int = 42,
            physics_mode: str = "auto",
            asset_catalog: dict | None = None,
        ) -> dict:
            received_modes.append(physics_mode)
            card = run_sitl_verification(
                rig_or_params,
                duration_s=duration_s,
                faults=faults,
                seed=seed,
                asset_catalog=asset_catalog,
            )
            card["physics_fidelity"] = f"6dof_rigid_body_{physics_mode}"
            card["model_assumptions"] = [
                "6-DoF Newton-Euler rigid-body integration with quadratic rotor drag.",
                "Battery internal-resistance sag model (excludes CFD rotor-wake interference).",
            ]
            return card

        fake_regime_mod = types.ModuleType("musubi_bench.domain_regime")

        def _evaluate_8axis_regime(rig: dict, *, drc_report: dict | None = None, sitl_card: dict | None = None) -> dict:
            drc_ok = bool((drc_report or {}).get("passed", True))
            return {
                "axes": [
                    {"axis_id": "rigid_body_control", "label": "Rigid-Body & Control Allocation", "status": "pass", "detail": "Controllable"},
                    {"axis_id": "nav_observability", "label": "Navigation Observability", "status": "pass" if drc_ok else "fail", "detail": "Checked"},
                    {"axis_id": "orbital_baffle", "label": "Orbital Sun Baffle", "status": "N/A", "detail": "N/A in air regime"},
                ]
            }

        fake_regime_mod.evaluate_8axis_regime = _evaluate_8axis_regime  # type: ignore[attr-defined]

        with patch.dict(sys.modules, {"musubi_bench.domain_regime": fake_regime_mod}), patch.object(
            iteration_report_mod, "run_sitl_verification", new=_fake_upgraded_sitl
        ):
            rep = generate_iteration_report(rev1, rev2, duration_s=15.0, physics_mode="6dof")

        self.assertEqual(received_modes, ["6dof", "6dof"])
        self.assertEqual(rep["physics_fidelity"], "6dof_rigid_body_6dof")
        self.assertIn("6-DoF Newton-Euler rigid-body integration with quadratic rotor drag.", rep["model_assumptions"])
        self.assertEqual([r["id"] for r in rep["scorecard_rows"]], ["rigid_body_control", "nav_observability", "orbital_baffle"])
        self.assertEqual(rep["scorecard_rows"][1]["before_status"], "FAIL")
        self.assertEqual(rep["scorecard_rows"][1]["after_status"], "PASS")
        self.assertEqual(rep["scorecard_rows"][2]["after_status"], "N/A")
        self.assertIsNone(PRIVATE.search(rep["html"]))
        self.assertIsNone(PRIVATE.search(rep["markdown"]))

    def test_stdlib_only_ast_font_coverage_and_symlink_guards(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        stdlib_names = set(getattr(sys, "stdlib_module_names", _FALLBACK_STDLIB)) | set(_FALLBACK_STDLIB)
        targets = (
            repo_root / "python" / "musubi_bench" / "snapshot_renderer.py",
            repo_root / "python" / "musubi_bench" / "iteration_report.py",
            Path(__file__).resolve(),
        )
        for path in targets:
            src = path.read_text(encoding="utf-8")
            self.assertIsNone(PRIVATE.search(src), f"PRIVATE guard failed on source file {path.name}")
            tree = ast.parse(src, filename=path.name)
            is_pkg_module = path.parent.name == "musubi_bench"
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        allowed = stdlib_names if is_pkg_module else (stdlib_names | {"musubi_bench"})
                        self.assertIn(top, allowed, f"Forbidden third-party import {alias.name} in {path.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level and node.level > 0:
                        self.assertEqual(node.level, 1)
                    else:
                        top = (node.module or "").split(".")[0]
                        if is_pkg_module:
                            self.assertNotEqual(top, "musubi_bench", f"Use relative imports inside {path.name}")
                            self.assertIn(top, stdlib_names, f"Forbidden import {node.module} in {path.name}")
                        else:
                            self.assertIn(top, stdlib_names | {"musubi_bench"})

        # Complete printable ASCII + engineering symbol bitmap font test at scale=1 and scale=2
        ascii_all = "".join(chr(c) for c in range(0x20, 0x7F)) + " °±Δ·→×μ"
        c = Canvas(640, 120)
        c.draw_text(8, 12, ascii_all[:52], scale=1)
        c.draw_text(8, 30, ascii_all[52:], scale=1)
        c.draw_text(8, 56, "REV 1 -> REV 2 ±5.0° ΔZ=+18mm", scale=2)
        w, h, _ = _decode_png_rgb(c.encode_png())
        self.assertEqual((w, h), (640, 120))

        # Symlink refusal checks
        _, clean_rig = _make_broken_and_fixed_quadrotors()
        with tempfile.TemporaryDirectory(prefix="musubi-t3-sym-") as tmp:
            troot = Path(tmp)
            real_file = troot / "real.png"
            real_file.write_bytes(b"placeholder")
            sym_file = troot / "link.png"
            sym_file.symlink_to(real_file)
            with self.assertRaises(ValueError):
                render_snapshot(clean_rig, out_path=sym_file)

            real_dir = troot / "real_dir"
            real_dir.mkdir()
            sym_dir = troot / "sym_dir"
            sym_dir.symlink_to(real_dir)
            with self.assertRaises(ValueError):
                generate_iteration_report(clean_rig, clean_rig, duration_s=5.0, output_dir=sym_dir)


if __name__ == "__main__":
    unittest.main()
