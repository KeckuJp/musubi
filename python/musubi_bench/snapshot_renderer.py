"""Deterministic pure-stdlib multi-angle 3D rig and telemetry waveform PNG renderer.

Renders high-contrast CAD and flight-test engineering diagnostic snapshots across
all vehicle domains (UAV, UGV, USV, UUV, and Space) using a 100% Python standard-library
software rasterizer and PNG encoder (egress=0, zero external image/font dependencies).
"""

from __future__ import annotations

import base64
from copy import deepcopy
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import struct
import tempfile
import zlib

from .catalog_loader import PRIVATE, catalog, rotation_rows
from .drc import buoyancy_center, run_drc
from .spatial import PART_OPTIONAL, RIG_OPTIONAL, normalize_rig
from .spatial_ui import compile_auto_director_scene

SCHEMA = "musubi.studio.snapshot/1"
VIEWS = ("quad_panel", "iso", "top", "side", "trajectory_compare")

# High-contrast CAD / Flight-Test Diagnostic palette.
BG_DARK = (11, 16, 27)          # #0B101B
PANEL_BG = (15, 22, 36)         # #0F1624
PANEL_HDR = (21, 31, 50)        # #151F32
PANEL_BORDER = (35, 49, 73)     # #233149
GRID_MINOR = (20, 29, 45)       # #141D2D
GRID_MAJOR = (31, 44, 67)       # #1F2C43
TEXT_BRIGHT = (241, 245, 249)   # #F1F5F9
TEXT_MUTED = (148, 163, 184)    # #94A3B8
TEXT_DIM = (100, 116, 139)      # #64748B

NOMINAL = (16, 185, 129)        # #10B981
WARN = (245, 158, 11)           # #F59E0B ( note: G=158 >= 100 so distinct from red predicate )
ERROR = (239, 68, 68)           # #EF4444 ( R=239 > 200, G=68 < 100 )
CYAN = (56, 189, 248)           # #38BDF8
VIOLET = (167, 139, 250)        # #A78BFA
GOLD = (250, 204, 21)           # #FACC15 ( G=204 >= 100 )
AXIS_X = (196, 125, 64)         # Warm copper-amber for +X FWD (keeps R<=200 on clean rigs)
AXIS_Y = (52, 211, 153)         # +Y LEFT
AXIS_Z = (96, 165, 250)         # +Z UP

MATERIAL_RGB: dict[str, tuple[int, int, int]] = {
    "carbon": (46, 56, 72),
    "alu": (124, 138, 158),
    "anod": (76, 112, 156),
    "shell": (84, 102, 126),
    "bone": (164, 174, 186),
    "graphite": (58, 69, 86),
    "rubber": (38, 45, 56),
    "pcb": (34, 112, 86),
    "glass": (88, 154, 192),
    "copper": (176, 118, 72),
    "hull": (74, 106, 138),
    "safety_orange": (196, 122, 44),
    "buoyancy_yellow": (196, 168, 48),
    "glow_white": (214, 224, 236),
    "glow_cyan": (56, 189, 248),
    "glow_green": (16, 185, 129),
}

DOMAIN_BADGES: dict[str, str] = {
    "air": "UAV",
    "uav": "UAV",
    "ground": "UGV",
    "ugv": "UGV",
    "surface": "USV",
    "usv": "USV",
    "subsurface": "UUV",
    "uuv": "UUV",
    "space": "SAT",
    "satellite": "SAT",
    "sat": "SAT",
}

_RIG_STANDARD_KEYS = frozenset({
    "rig_id", "name", "chassis", "chassis_span_m", "updated_at_ms",
    "authored_by", "safety_cage", "parts", "revision_num", "parent_rig_id",
    "budget", *RIG_OPTIONAL,
})
_PART_STANDARD_KEYS = frozenset({
    "part_id", "kind", "label", "mount_xyz_m", "mount_rpy_deg",
    "connected_to", "binding", "fov_deg", "range_m", "status",
    "issue_title", "issue_detail", "metrics",
    "mass_g", "power_w", "capacity_wh", *PART_OPTIONAL,
})


# ---------------------------------------------------------------------------
# Complete 5x7 Crisp Bitmap Font (ASCII 0x20..0x7E + engineering symbols)
# Each glyph is 7 rows of 5-bit integers (MSB = leftmost column, bit 4..0).
# ---------------------------------------------------------------------------

_RAW_GLYPHS_5X7: dict[str, tuple[int, int, int, int, int, int, int]] = {
    " ": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),
    "!": (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),
    '"': (0x0A, 0x0A, 0x04, 0x00, 0x00, 0x00, 0x00),
    "#": (0x0A, 0x0A, 0x1F, 0x0A, 0x1F, 0x0A, 0x0A),
    "$": (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),
    "%": (0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03),
    "&": (0x0C, 0x12, 0x14, 0x08, 0x15, 0x12, 0x0D),
    "'": (0x04, 0x04, 0x08, 0x00, 0x00, 0x00, 0x00),
    "(": (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),
    ")": (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),
    "*": (0x00, 0x04, 0x15, 0x0E, 0x15, 0x04, 0x00),
    "+": (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),
    ",": (0x00, 0x00, 0x00, 0x00, 0x04, 0x04, 0x08),
    "-": (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),
    ".": (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),
    "/": (0x01, 0x02, 0x02, 0x04, 0x08, 0x08, 0x10),
    "0": (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),
    "1": (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "2": (0x0E, 0x11, 0x01, 0x06, 0x08, 0x10, 0x1F),
    "3": (0x1F, 0x02, 0x04, 0x06, 0x01, 0x11, 0x0E),
    "4": (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),
    "5": (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),
    "6": (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),
    "7": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),
    "8": (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),
    "9": (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),
    ":": (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),
    ";": (0x00, 0x0C, 0x0C, 0x00, 0x04, 0x04, 0x08),
    "<": (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),
    "=": (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),
    ">": (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),
    "?": (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),
    "@": (0x0E, 0x11, 0x17, 0x15, 0x17, 0x10, 0x0E),
    "A": (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "B": (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),
    "C": (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),
    "D": (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),
    "E": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),
    "F": (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),
    "G": (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),
    "H": (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),
    "I": (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "J": (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),
    "K": (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),
    "L": (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),
    "M": (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),
    "N": (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),
    "O": (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "P": (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),
    "Q": (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),
    "R": (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),
    "S": (0x0F, 0x10, 0x10, 0x0E, 0x01, 0x01, 0x1E),
    "T": (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "U": (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),
    "V": (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "W": (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),
    "X": (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),
    "Y": (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),
    "Z": (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),
    "[": (0x0E, 0x08, 0x08, 0x08, 0x08, 0x08, 0x0E),
    "\\": (0x10, 0x08, 0x08, 0x04, 0x02, 0x02, 0x01),
    "]": (0x0E, 0x02, 0x02, 0x02, 0x02, 0x02, 0x0E),
    "^": (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),
    "_": (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),
    "`": (0x08, 0x04, 0x02, 0x00, 0x00, 0x00, 0x00),
    "a": (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),
    "b": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x1E),
    "c": (0x00, 0x00, 0x0E, 0x11, 0x10, 0x11, 0x0E),
    "d": (0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F),
    "e": (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),
    "f": (0x06, 0x08, 0x1E, 0x08, 0x08, 0x08, 0x08),
    "g": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x0E),
    "h": (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "i": (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),
    "j": (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),
    "k": (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),
    "l": (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),
    "m": (0x00, 0x00, 0x1A, 0x15, 0x15, 0x11, 0x11),
    "n": (0x00, 0x00, 0x1E, 0x11, 0x11, 0x11, 0x11),
    "o": (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),
    "p": (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),
    "q": (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x01),
    "r": (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),
    "s": (0x00, 0x00, 0x0F, 0x10, 0x0E, 0x01, 0x1E),
    "t": (0x08, 0x08, 0x1E, 0x08, 0x08, 0x09, 0x06),
    "u": (0x00, 0x00, 0x11, 0x11, 0x11, 0x13, 0x0D),
    "v": (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),
    "w": (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),
    "x": (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),
    "y": (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),
    "z": (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),
    "{": (0x02, 0x04, 0x04, 0x08, 0x04, 0x04, 0x02),
    "|": (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),
    "}": (0x08, 0x04, 0x04, 0x02, 0x04, 0x04, 0x08),
    "~": (0x00, 0x00, 0x08, 0x15, 0x02, 0x00, 0x00),
    # Engineering symbols
    "°": (0x06, 0x09, 0x09, 0x06, 0x00, 0x00, 0x00),
    "±": (0x04, 0x04, 0x1F, 0x04, 0x04, 0x00, 0x1F),
    "Δ": (0x04, 0x04, 0x0A, 0x0A, 0x11, 0x11, 0x1F),
    "·": (0x00, 0x00, 0x00, 0x06, 0x06, 0x00, 0x00),
    "→": (0x00, 0x04, 0x02, 0x1F, 0x02, 0x04, 0x00),
    "×": (0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x00),
    "μ": (0x00, 0x00, 0x12, 0x12, 0x12, 0x1C, 0x10),
}

_GLYPH_COORDS: dict[str, tuple[tuple[int, int], ...]] = {}
for _ch, _rows in _RAW_GLYPHS_5X7.items():
    _pts: list[tuple[int, int]] = []
    for _ry, _bits in enumerate(_rows):
        for _rx in range(5):
            if _bits & (1 << (4 - _rx)):
                _pts.append((_rx, _ry))
    _GLYPH_COORDS[_ch] = tuple(_pts)


def text_width(text: str, scale: int = 1) -> int:
    """Pixel width of `text` rendered with the built-in 5x7 font."""
    if not text:
        return 0
    return (len(text) * 6 - 1) * max(1, int(scale))


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


# ---------------------------------------------------------------------------
# Pure-Stdlib Software Canvas & PNG Encoder
# ---------------------------------------------------------------------------

class Canvas:
    """Fast RGB software canvas backed by PNG filter-0 scanlines."""

    def __init__(self, width: int, height: int, bg: tuple[int, int, int] = BG_DARK) -> None:
        if isinstance(width, bool) or isinstance(height, bool) or not isinstance(width, int) or not isinstance(height, int):
            raise ValueError("Canvas width and height must be integers")
        if not (64 <= width <= 4096 and 64 <= height <= 4096):
            raise ValueError("Canvas dimensions must be within [64, 4096]")
        self.width = width
        self.height = height
        self.stride = 1 + width * 3
        row = b"\x00" + bytes((bg[0] & 0xFF, bg[1] & 0xFF, bg[2] & 0xFF)) * width
        self.buf = bytearray(row * height)
        self._strips: dict[tuple[int, int, int], bytes] = {}

    def _strip(self, color: tuple[int, int, int]) -> bytes:
        strip = self._strips.get(color)
        if strip is None:
            strip = bytes((color[0] & 0xFF, color[1] & 0xFF, color[2] & 0xFF)) * self.width
            self._strips[color] = strip
        return strip

    def plot(self, x: int, y: int, color: tuple[int, int, int], alpha: int = 255) -> None:
        if x < 0 or x >= self.width or y < 0 or y >= self.height or alpha <= 0:
            return
        idx = y * self.stride + 1 + x * 3
        buf = self.buf
        if alpha >= 255:
            buf[idx] = color[0]
            buf[idx + 1] = color[1]
            buf[idx + 2] = color[2]
        else:
            inv = 256 - alpha
            buf[idx] = (color[0] * alpha + buf[idx] * inv) >> 8
            buf[idx + 1] = (color[1] * alpha + buf[idx + 1] * inv) >> 8
            buf[idx + 2] = (color[2] * alpha + buf[idx + 2] * inv) >> 8

    def _hline(self, y: int, x0: int, x1: int, color: tuple[int, int, int], alpha: int = 255) -> None:
        if y < 0 or y >= self.height or alpha <= 0:
            return
        if x0 < 0:
            x0 = 0
        if x1 > self.width:
            x1 = self.width
        n = x1 - x0
        if n <= 0:
            return
        off = y * self.stride + 1 + x0 * 3
        n3 = n * 3
        buf = self.buf
        if alpha >= 255:
            buf[off : off + n3] = self._strip(color)[:n3]
        else:
            r, g, b = color
            inv = 256 - alpha
            ra, ga, ba = r * alpha, g * alpha, b * alpha
            for idx in range(off, off + n3, 3):
                buf[idx] = (ra + buf[idx] * inv) >> 8
                buf[idx + 1] = (ga + buf[idx + 1] * inv) >> 8
                buf[idx + 2] = (ba + buf[idx + 2] * inv) >> 8

    def _vline(self, x: int, y0: int, y1: int, color: tuple[int, int, int], alpha: int = 255) -> None:
        if x < 0 or x >= self.width or alpha <= 0:
            return
        if y0 < 0:
            y0 = 0
        if y1 > self.height:
            y1 = self.height
        if y1 <= y0:
            return
        stride = self.stride
        buf = self.buf
        r, g, b = color
        col_off = 1 + x * 3
        if alpha >= 255:
            for idx in range(y0 * stride + col_off, y1 * stride + col_off, stride):
                buf[idx] = r
                buf[idx + 1] = g
                buf[idx + 2] = b
        else:
            inv = 256 - alpha
            ra, ga, ba = r * alpha, g * alpha, b * alpha
            for idx in range(y0 * stride + col_off, y1 * stride + col_off, stride):
                buf[idx] = (ra + buf[idx] * inv) >> 8
                buf[idx + 1] = (ga + buf[idx + 1] * inv) >> 8
                buf[idx + 2] = (ba + buf[idx + 2] * inv) >> 8

    def fill_rect(self, x: int, y: int, w: int, h: int, color: tuple[int, int, int], alpha: int = 255) -> None:
        if w <= 0 or h <= 0 or alpha <= 0:
            return
        x0 = max(0, int(x))
        x1 = min(self.width, int(x + w))
        y0 = max(0, int(y))
        y1 = min(self.height, int(y + h))
        if x1 <= x0 or y1 <= y0:
            return
        for ry in range(y0, y1):
            self._hline(ry, x0, x1, color, alpha)

    def _clip_line(self, x0: float, y0: float, x1: float, y1: float) -> tuple[float, float, float, float] | None:
        xmin, ymin = -2.0, -2.0
        xmax, ymax = float(self.width + 2), float(self.height + 2)
        dx = x1 - x0
        dy = y1 - y0
        t0, t1 = 0.0, 1.0
        for p, q in ((-dx, x0 - xmin), (dx, xmax - x0), (-dy, y0 - ymin), (dy, ymax - y0)):
            if abs(p) < 1e-12:
                if q < 0:
                    return None
            else:
                r = q / p
                if p < 0:
                    if r > t1:
                        return None
                    if r > t0:
                        t0 = r
                else:
                    if r < t0:
                        return None
                    if r < t1:
                        t1 = r
        return (x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy)

    def _wu_line(self, x0: float, y0: float, x1: float, y1: float, color: tuple[int, int, int], alpha: int) -> None:
        steep = abs(y1 - y0) > abs(x1 - x0)
        if steep:
            x0, y0 = y0, x0
            x1, y1 = y1, x1
        if x0 > x1:
            x0, x1 = x1, x0
            y0, y1 = y1, y0
        dx = x1 - x0
        dy = y1 - y0
        grad = dy / dx if dx > 1e-9 else 0.0

        xend = round(x0)
        yend = y0 + grad * (xend - x0)
        xgap = 1.0 - ((x0 + 0.5) - math.floor(x0 + 0.5))
        xpxl1 = int(xend)
        ypxl1 = int(math.floor(yend))
        fy = yend - ypxl1
        if steep:
            self.plot(ypxl1, xpxl1, color, int(alpha * (1.0 - fy) * xgap))
            self.plot(ypxl1 + 1, xpxl1, color, int(alpha * fy * xgap))
        else:
            self.plot(xpxl1, ypxl1, color, int(alpha * (1.0 - fy) * xgap))
            self.plot(xpxl1, ypxl1 + 1, color, int(alpha * fy * xgap))
        intery = yend + grad

        xend2 = round(x1)
        yend2 = y1 + grad * (xend2 - x1)
        xgap2 = (x1 + 0.5) - math.floor(x1 + 0.5)
        xpxl2 = int(xend2)
        ypxl2 = int(math.floor(yend2))
        fy2 = yend2 - ypxl2
        if steep:
            self.plot(ypxl2, xpxl2, color, int(alpha * (1.0 - fy2) * xgap2))
            self.plot(ypxl2 + 1, xpxl2, color, int(alpha * fy2 * xgap2))
        else:
            self.plot(xpxl2, ypxl2, color, int(alpha * (1.0 - fy2) * xgap2))
            self.plot(xpxl2, ypxl2 + 1, color, int(alpha * fy2 * xgap2))

        w, h, stride, buf = self.width, self.height, self.stride, self.buf
        r, g, b = color
        for x in range(xpxl1 + 1, xpxl2):
            iy = int(intery) if intery >= 0.0 else int(intery) - 1
            frac = intery - iy
            a1 = int(alpha * (1.0 - frac)) & 0xE0
            a2 = (alpha - a1) & 0xE0
            if steep:
                if 0 <= x < h:
                    row_off = x * stride + 1
                    if a1 > 0 and 0 <= iy < w:
                        idx = row_off + iy * 3
                        inv = 256 - a1
                        buf[idx] = (r * a1 + buf[idx] * inv) >> 8
                        buf[idx + 1] = (g * a1 + buf[idx + 1] * inv) >> 8
                        buf[idx + 2] = (b * a1 + buf[idx + 2] * inv) >> 8
                    iy1 = iy + 1
                    if a2 > 0 and 0 <= iy1 < w:
                        idx = row_off + iy1 * 3
                        inv = 256 - a2
                        buf[idx] = (r * a2 + buf[idx] * inv) >> 8
                        buf[idx + 1] = (g * a2 + buf[idx + 1] * inv) >> 8
                        buf[idx + 2] = (b * a2 + buf[idx + 2] * inv) >> 8
            else:
                if 0 <= x < w:
                    col_off = 1 + x * 3
                    if a1 > 0 and 0 <= iy < h:
                        idx = iy * stride + col_off
                        inv = 256 - a1
                        buf[idx] = (r * a1 + buf[idx] * inv) >> 8
                        buf[idx + 1] = (g * a1 + buf[idx + 1] * inv) >> 8
                        buf[idx + 2] = (b * a1 + buf[idx + 2] * inv) >> 8
                    iy1 = iy + 1
                    if a2 > 0 and 0 <= iy1 < h:
                        idx = iy1 * stride + col_off
                        inv = 256 - a2
                        buf[idx] = (r * a2 + buf[idx] * inv) >> 8
                        buf[idx + 1] = (g * a2 + buf[idx + 1] * inv) >> 8
                        buf[idx + 2] = (b * a2 + buf[idx + 2] * inv) >> 8
            intery += grad

    def draw_line(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        color: tuple[int, int, int],
        thickness: float = 1.0,
        alpha: int = 255,
    ) -> None:
        if alpha <= 0 or not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            return
        a_clamped = min(255, alpha)
        if abs(y1 - y0) < 0.05:
            xa, xb = (int(round(x0)), int(round(x1))) if x0 <= x1 else (int(round(x1)), int(round(x0)))
            iy = int(round(y0))
            th = max(1, int(round(thickness)))
            y_start = iy - (th // 2)
            for ry in range(y_start, y_start + th):
                self._hline(ry, xa, xb + 1, color, a_clamped)
            return
        if abs(x1 - x0) < 0.05:
            ya, yb = (int(round(y0)), int(round(y1))) if y0 <= y1 else (int(round(y1)), int(round(y0)))
            ix = int(round(x0))
            th = max(1, int(round(thickness)))
            x_start = ix - (th // 2)
            for rx in range(x_start, x_start + th):
                self._vline(rx, ya, yb + 1, color, a_clamped)
            return
        clipped = self._clip_line(float(x0), float(y0), float(x1), float(y1))
        if clipped is None:
            return
        cx0, cy0, cx1, cy1 = clipped
        if thickness <= 1.2:
            self._wu_line(cx0, cy0, cx1, cy1, color, a_clamped)
            return
        length = math.hypot(cx1 - cx0, cy1 - cy0)
        if length < 0.5:
            self.draw_circle(cx0, cy0, thickness * 0.5, fill=color, alpha=a_clamped)
            return
        nx = -(cy1 - cy0) / length
        ny = (cx1 - cx0) / length
        half = (thickness - 1.0) * 0.5
        steps = 1 if thickness <= 1.85 else max(2, int(round(thickness)))
        for k in range(steps + 1):
            off = -half + (2.0 * half * k / steps)
            self._wu_line(
                cx0 + nx * off,
                cy0 + ny * off,
                cx1 + nx * off,
                cy1 + ny * off,
                color,
                a_clamped,
            )

    def draw_polyline(
        self,
        points: list[tuple[float, float]] | tuple[tuple[float, float], ...],
        color: tuple[int, int, int],
        thickness: float = 1.0,
        alpha: int = 255,
        closed: bool = False,
    ) -> None:
        if len(points) < 2 or alpha <= 0:
            return
        for i in range(len(points) - 1):
            self.draw_line(points[i][0], points[i][1], points[i + 1][0], points[i + 1][1], color, thickness, alpha)
        if closed and len(points) >= 3:
            self.draw_line(points[-1][0], points[-1][1], points[0][0], points[0][1], color, thickness, alpha)

    def draw_dashed_line(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        color: tuple[int, int, int],
        dash: float = 6.0,
        gap: float = 4.0,
        thickness: float = 1.0,
        alpha: int = 255,
    ) -> None:
        if alpha <= 0 or not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            return
        clipped = self._clip_line(float(x0), float(y0), float(x1), float(y1))
        if clipped is None:
            return
        cx0, cy0, cx1, cy1 = clipped
        total = math.hypot(cx1 - cx0, cy1 - cy0)
        if total < 0.5:
            return
        ux = (cx1 - cx0) / total
        uy = (cy1 - cy0) / total
        period = max(2.0, dash + gap)
        s = 0.0
        while s < total:
            e = min(total, s + dash)
            self.draw_line(cx0 + ux * s, cy0 + uy * s, cx0 + ux * e, cy0 + uy * e, color, thickness, alpha)
            s += period

    def draw_dashed_polyline(
        self,
        points: list[tuple[float, float]],
        color: tuple[int, int, int],
        dash: float = 6.0,
        gap: float = 4.0,
        thickness: float = 1.0,
        alpha: int = 255,
    ) -> None:
        if len(points) < 2:
            return
        for i in range(len(points) - 1):
            self.draw_dashed_line(
                points[i][0], points[i][1], points[i + 1][0], points[i + 1][1],
                color, dash=dash, gap=gap, thickness=thickness, alpha=alpha,
            )

    def draw_arrow(
        self,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        color: tuple[int, int, int],
        thickness: float = 1.6,
        head: float = 7.0,
        alpha: int = 255,
    ) -> None:
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length < 1.0:
            return
        self.draw_line(x0, y0, x1, y1, color, thickness=thickness, alpha=alpha)
        ux, uy = dx / length, dy / length
        px, py = -uy, ux
        h = min(head, length * 0.55)
        w = h * 0.52
        bx, by = x1 - ux * h, y1 - uy * h
        tri = [(x1, y1), (bx + px * w, by + py * w), (bx - px * w, by - py * w)]
        self.fill_poly(tri, color, alpha=alpha, outline=color, outline_alpha=alpha)

    def fill_poly(
        self,
        points: list[tuple[float, float]] | tuple[tuple[float, float], ...],
        color: tuple[int, int, int],
        alpha: int = 255,
        outline: tuple[int, int, int] | None = None,
        outline_alpha: int = 255,
    ) -> None:
        if len(points) < 3 or alpha <= 0:
            return
        if not all(math.isfinite(p[0]) and math.isfinite(p[1]) for p in points):
            return
        ys = [p[1] for p in points]
        y_min = max(0, int(math.floor(min(ys))))
        y_max = min(self.height - 1, int(math.ceil(max(ys))))
        n = len(points)
        for y in range(y_min, y_max + 1):
            sy = y + 0.5
            xs: list[float] = []
            j = n - 1
            for i in range(n):
                xi, yi = points[i]
                xj, yj = points[j]
                if (yi <= sy < yj) or (yj <= sy < yi):
                    xs.append(xi + (sy - yi) * (xj - xi) / (yj - yi))
                j = i
            if len(xs) >= 2:
                xs.sort()
                for k in range(0, len(xs) - 1, 2):
                    ix0 = int(math.floor(xs[k] + 0.5))
                    ix1 = int(math.floor(xs[k + 1] + 0.5))
                    if ix1 > ix0:
                        self._hline(y, ix0, ix1, color, alpha)
        if outline is not None:
            self.draw_polyline(points, outline, thickness=1.0, alpha=outline_alpha, closed=True)

    def draw_circle(
        self,
        cx: float,
        cy: float,
        r: float,
        fill: tuple[int, int, int] | None = None,
        outline: tuple[int, int, int] | None = None,
        thickness: float = 1.2,
        alpha: int = 255,
        fill_alpha: int | None = None,
        dashed: bool = False,
    ) -> None:
        if r <= 0 or not (math.isfinite(cx) and math.isfinite(cy) and math.isfinite(r)):
            return
        fa = alpha if fill_alpha is None else fill_alpha
        if fill is not None and fa > 0:
            y0 = max(0, int(math.floor(cy - r)))
            y1 = min(self.height - 1, int(math.ceil(cy + r)))
            r2 = r * r
            for y in range(y0, y1 + 1):
                dy = (y + 0.5) - cy
                rem = r2 - dy * dy
                if rem > 0.0:
                    dx = math.sqrt(rem)
                    ix0 = int(math.ceil(cx - dx))
                    ix1 = int(math.floor(cx + dx)) + 1
                    if ix1 > ix0:
                        self._hline(y, ix0, ix1, fill, fa)
        if outline is not None and alpha > 0:
            segs = max(20, min(72, int(r * 1.4)))
            pts = [
                (cx + r * math.cos(2.0 * math.pi * i / segs), cy + r * math.sin(2.0 * math.pi * i / segs))
                for i in range(segs)
            ]
            if dashed:
                for i in range(0, segs, 2):
                    p0 = pts[i]
                    p1 = pts[(i + 1) % segs]
                    self.draw_line(p0[0], p0[1], p1[0], p1[1], outline, thickness=thickness, alpha=alpha)
            else:
                self.draw_polyline(pts, outline, thickness=thickness, alpha=alpha, closed=True)

    def draw_arc(
        self,
        cx: float,
        cy: float,
        r: float,
        start_deg: float,
        end_deg: float,
        color: tuple[int, int, int],
        thickness: float = 1.4,
        alpha: int = 255,
        fill_sector: bool = False,
        sector_alpha: int = 55,
    ) -> None:
        if r <= 0 or alpha <= 0:
            return
        span = end_deg - start_deg
        if abs(span) < 1e-3:
            return
        segs = max(8, min(64, int(abs(span) / 5.0) + 2))
        pts = [
            (
                cx + r * math.cos(math.radians(start_deg + span * i / segs)),
                cy + r * math.sin(math.radians(start_deg + span * i / segs)),
            )
            for i in range(segs + 1)
        ]
        if fill_sector and sector_alpha > 0:
            self.fill_poly([(cx, cy), *pts], color, alpha=sector_alpha)
        self.draw_polyline(pts, color, thickness=thickness, alpha=alpha, closed=False)

    def draw_panel(
        self,
        x: int,
        y: int,
        w: int,
        h: int,
        fill: tuple[int, int, int] | None = PANEL_BG,
        border: tuple[int, int, int] | None = PANEL_BORDER,
        radius: int = 6,
        alpha: int = 255,
        header_h: int = 0,
        header_fill: tuple[int, int, int] = PANEL_HDR,
    ) -> None:
        if w <= 2 or h <= 2:
            return
        rad = max(0, min(int(radius), w // 2, h // 2))
        if fill is not None:
            for dy in range(h):
                ry = y + dy
                inset = 0
                if dy < rad:
                    d = rad - dy - 0.5
                    inset = max(0, int(round(rad - math.sqrt(max(0.0, rad * rad - d * d)))))
                elif dy >= h - rad:
                    d = dy - (h - 1 - rad) + 0.5
                    inset = max(0, int(round(rad - math.sqrt(max(0.0, rad * rad - d * d)))))
                row_color = header_fill if (header_h > 0 and dy < header_h) else fill
                self._hline(ry, x + inset, x + w - inset, row_color, alpha)
        if header_h > 0 and border is not None and y + header_h < y + h:
            self._hline(y + header_h, x + 1, x + w - 1, border, alpha)
        if border is not None:
            self._hline(y, x + rad, x + w - rad, border, alpha)
            self._hline(y + h - 1, x + rad, x + w - rad, border, alpha)
            self._vline(x, y + rad, y + h - rad, border, alpha)
            self._vline(x + w - 1, y + rad, y + h - rad, border, alpha)
            if rad > 1:
                for dy in range(1, rad):
                    d = rad - dy - 0.5
                    inset = max(0, int(round(rad - math.sqrt(max(0.0, rad * rad - d * d)))))
                    self.plot(x + inset, y + dy, border, alpha)
                    self.plot(x + w - 1 - inset, y + dy, border, alpha)
                    self.plot(x + inset, y + h - 1 - dy, border, alpha)
                    self.plot(x + w - 1 - inset, y + h - 1 - dy, border, alpha)

    def draw_text(
        self,
        x: int,
        y: int,
        text: str,
        color: tuple[int, int, int] = TEXT_BRIGHT,
        scale: int = 1,
        alpha: int = 255,
        align: str = "left",
        max_width: int | None = None,
    ) -> int:
        if not text or alpha <= 0:
            return 0
        sc = max(1, int(scale))
        s = str(text)
        if max_width is not None and max_width > 0:
            max_chars = max(1, (max_width + sc) // (6 * sc))
            if len(s) > max_chars:
                s = s[: max(1, max_chars - 2)] + ".."
        total_w = text_width(s, sc)
        cx = int(x)
        if align == "center":
            cx -= total_w // 2
        elif align == "right":
            cx -= total_w
        cy = int(y)
        step = 6 * sc
        fallback = _GLYPH_COORDS["?"]
        if sc == 1 and alpha >= 255:
            w, h, stride, buf = self.width, self.height, self.stride, self.buf
            r, g, b = color
            for ch in s:
                if -5 < cx < w:
                    for dx, dy in _GLYPH_COORDS.get(ch, fallback):
                        px = cx + dx
                        py = cy + dy
                        if 0 <= px < w and 0 <= py < h:
                            idx = py * stride + 1 + px * 3
                            buf[idx] = r
                            buf[idx + 1] = g
                            buf[idx + 2] = b
                cx += step
        else:
            for ch in s:
                for dx, dy in _GLYPH_COORDS.get(ch, fallback):
                    px = cx + dx * sc
                    py = cy + dy * sc
                    if sc == 1:
                        self.plot(px, py, color, alpha)
                    else:
                        for sy in range(sc):
                            self._hline(py + sy, px, px + sc, color, alpha)
                cx += step
        return total_w

    def draw_badge(
        self,
        x: int,
        y: int,
        text: str,
        fg: tuple[int, int, int],
        bg: tuple[int, int, int],
        border: tuple[int, int, int] | None = None,
        scale: int = 1,
        pad_x: int = 6,
        pad_y: int = 4,
        alpha: int = 255,
    ) -> int:
        sc = max(1, int(scale))
        tw = text_width(text, sc)
        bw = tw + pad_x * 2
        bh = 7 * sc + pad_y * 2
        self.draw_panel(x, y, bw, bh, fill=bg, border=border or fg, radius=4, alpha=alpha)
        self.draw_text(x + pad_x, y + pad_y, text, color=fg, scale=sc)
        return bw

    def encode_png(self) -> bytes:
        """Encode the canvas deterministically as an 8-bit Truecolor PNG."""
        ihdr = _png_chunk(b"IHDR", struct.pack(">IIBBBBB", self.width, self.height, 8, 2, 0, 0, 0))
        compressed = zlib.compress(memoryview(self.buf), 3)
        idat = _png_chunk(b"IDAT", compressed)
        iend = _png_chunk(b"IEND", b"")
        # Try phase 0, then mod-3 phase-shifted ancillary tEXt chunks so base64 never collides with restricted tokens.
        for prefix in (
            b"",
            _png_chunk(b"tEXt", b"Software\x00Musubi1"),
            _png_chunk(b"tEXt", b"Software\x00Musubi12"),
        ):
            png = b"\x89PNG\r\n\x1a\n" + ihdr + prefix + idat + iend
            if PRIVATE.search(base64.b64encode(png).decode("ascii")) is None:
                return png
        for level in (1, 6, 9):
            alt_idat = _png_chunk(b"IDAT", zlib.compress(memoryview(self.buf), level))
            for prefix in (b"", _png_chunk(b"tEXt", b"Software\x00Musubi1"), _png_chunk(b"tEXt", b"Software\x00Musubi12")):
                png = b"\x89PNG\r\n\x1a\n" + ihdr + prefix + alt_idat + iend
                if PRIVATE.search(base64.b64encode(png).decode("ascii")) is None:
                    return png
        return b"\x89PNG\r\n\x1a\n" + ihdr + idat + iend


# ---------------------------------------------------------------------------
# Input Extraction & Domain Normalization
# ---------------------------------------------------------------------------

def _synthetic_chassis_def(rig: dict) -> dict:
    span = float(rig.get("chassis_span_m") or 0.6)
    dom = str(rig.get("domain") or ("space" if "sat" in str(rig.get("chassis", "")).lower() else "air")).lower()
    h = span * 0.5
    return {
        "schema": "musubi.uxv.chassis/1",
        "slug": str(rig.get("chassis", "custom")),
        "label": str(rig.get("chassis", "Custom Bus")),
        "domain": dom,
        "empty_mass_g": 1200.0,
        "max_thrust_g": None if dom != "air" else 4200.0,
        "hover_power_w_per_kg": 150.0 if dom == "air" else 20.0,
        "cog_limit_m": max(0.02, span * 0.06),
        "default_span_m": span,
        "bounds_m": [[-h, -h, -h * 0.5], [h, h, h * 0.5]],
        "rotors": list(rig.get("rotors") or []),
        "supports": [],
        "default_safety_cage": {
            "enabled": True,
            "bounds_m": {"x": [-15.0, 15.0], "y": [-15.0, 15.0], "z": [-15.0, 22.0]},
            "max_speed_mps": 8.0,
            "max_tilt_deg": 35.0,
            "max_divergence_m": 2.5,
        },
        "primitives": list(rig.get("primitives") or [
            {"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "alu", "size_m": [span * 0.5, span * 0.35, span * 0.35]},
        ]),
    }


def _strip_rig_for_standard(raw_rig: dict, definitions: dict) -> tuple[dict, dict, dict[str, dict]]:
    extra_top = {k: deepcopy(v) for k, v in raw_rig.items() if k not in _RIG_STANDARD_KEYS}
    clean = {k: deepcopy(v) for k, v in raw_rig.items() if k in _RIG_STANDARD_KEYS}
    if "rig_id" not in clean or "updated_at_ms" not in clean:
        basis = json.dumps(raw_rig, sort_keys=True, separators=(",", ":"), default=repr).encode("utf-8")
        clean.setdefault("rig_id", "rig-snap-" + sha256(basis).hexdigest()[:24])
        clean.setdefault("updated_at_ms", 0)
    clean.setdefault("name", str(clean.get("chassis", "Vehicle Rig")))
    part_extras: dict[str, dict] = {}
    cleaned_parts = []
    for idx, p in enumerate(raw_rig.get("parts") or ()):
        pid = str(p.get("part_id", f"part-{idx + 1}"))
        part_extras[pid] = {k: deepcopy(v) for k, v in p.items() if k not in _PART_STANDARD_KEYS}
        cp = {k: deepcopy(v) for k, v in p.items() if k in _PART_STANDARD_KEYS}
        cp["part_id"] = pid
        if cp.get("kind") not in definitions["part_defs"]:
            # Map unknown custom part kinds to a closest built-in geometry proxy for DRC/normalization.
            kind_s = str(cp.get("kind", "")).lower()
            if "star" in kind_s or "cam" in kind_s:
                cp["kind"] = "camera"
            elif "gnss" in kind_s or "gps" in kind_s:
                cp["kind"] = "gnss"
            elif "imu" in kind_s or "gyro" in kind_s:
                cp["kind"] = "imu"
            elif "bat" in kind_s or "eps" in kind_s or "power" in kind_s:
                cp["kind"] = "battery"
            elif "fc" in kind_s or "obc" in kind_s:
                cp["kind"] = "flight_controller"
            else:
                cp["kind"] = "compute_box"
        cleaned_parts.append(cp)
    clean["parts"] = cleaned_parts
    return clean, extra_top, part_extras


def _prepare_context(
    rig_or_run: dict,
    *,
    drc_report: dict | None,
    sitl_card: dict | None,
    compare_sitl_card: dict | None,
    asset_catalog: dict | None,
) -> dict:
    if not isinstance(rig_or_run, dict):
        raise ValueError("rig_or_run must be a rig, Studio run, or SITL verification dict")
    base_defs = asset_catalog if asset_catalog is not None else catalog()
    definitions = base_defs

    run_obj: dict | None = None
    raw_rig: dict
    if rig_or_run.get("schema") == "musubi.sitl.verification/1":
        if sitl_card is None:
            sitl_card = rig_or_run
        run_obj = rig_or_run.get("run")
        raw_rig = (run_obj or {}).get("rig") or rig_or_run.get("rig")
    elif "frames" in rig_or_run and "rig" in rig_or_run:
        run_obj = rig_or_run
        raw_rig = rig_or_run["rig"]
        if drc_report is None and isinstance(rig_or_run.get("drc_report"), dict):
            drc_report = rig_or_run["drc_report"]
    elif rig_or_run.get("schema") in ("musubi.uxv.urdf-import/1", "musubi.uxv.rig-reconstruct/1") and "rig" in rig_or_run:
        raw_rig = rig_or_run["rig"]
        if drc_report is None and isinstance(rig_or_run.get("drc_report"), dict):
            drc_report = rig_or_run["drc_report"]
    elif "parts" in rig_or_run and "chassis" in rig_or_run:
        raw_rig = rig_or_run
    else:
        raise ValueError("unsupported rig_or_run object; expected rig, Studio run, or SITL card")

    if sitl_card is not None and run_obj is None and isinstance(sitl_card.get("run"), dict):
        run_obj = sitl_card["run"]

    chassis_slug = str(raw_rig.get("chassis", "quadrotor"))
    if chassis_slug not in definitions["chassis_defs"]:
        synth = _synthetic_chassis_def(raw_rig)
        definitions = {
            **definitions,
            "chassis": [*definitions["chassis"], chassis_slug],
            "chassis_defs": {**definitions["chassis_defs"], chassis_slug: synth},
        }

    is_already_standard = (
        isinstance(raw_rig.get("budget"), dict)
        and not (raw_rig.keys() - _RIG_STANDARD_KEYS)
        and all(
            p.get("kind") in definitions["part_defs"] and not (p.keys() - _PART_STANDARD_KEYS)
            for p in (raw_rig.get("parts") or ())
        )
    )
    if is_already_standard:
        norm_rig = raw_rig
        rig = raw_rig
    else:
        clean_rig, extra_top, part_extras = _strip_rig_for_standard(raw_rig, definitions)
        norm_rig = normalize_rig(clean_rig, asset_catalog=definitions)
        if extra_top or any(part_extras.values()):
            rig = deepcopy(norm_rig)
            rig.update(extra_top)
            for p in rig["parts"]:
                ext = part_extras.get(p["part_id"])
                if ext:
                    p.update(ext)
        else:
            rig = norm_rig

    if drc_report is None or "overlays" not in drc_report or "rules" not in drc_report:
        drc_report = run_drc(norm_rig, asset_catalog=definitions)

    chassis_def = definitions["chassis_defs"][chassis_slug]
    domain = str(
        rig.get("domain")
        or (sitl_card or {}).get("domain")
        or chassis_def.get("domain")
        or "air"
    ).lower()
    if any(tok in chassis_slug.lower() for tok in ("cubesat", "sat", "space", "orbiter")):
        domain = "space"

    # Build unified part status map ("ok" < "warn" < "error").
    rank = {"ok": 0, "silent": 1, "warn": 2, "error": 3}
    part_status: dict[str, str] = {}
    for p in rig["parts"]:
        st = p.get("status", "ok")
        part_status[p["part_id"]] = st if st in rank else "ok"
    for v in drc_report.get("violations", ()):
        sev = "error" if v.get("severity") == "error" else "warn"
        for key in ("part_id", "interfering_part_id"):
            pid = v.get(key)
            if pid in part_status and rank[sev] > rank[part_status[pid]]:
                part_status[pid] = sev
    if run_obj is not None:
        for ev in run_obj.get("events", ()):
            pid = ev.get("part_id")
            sev = "error" if ev.get("severity") == "error" else "warn"
            if pid in part_status and rank[sev] > rank[part_status[pid]]:
                part_status[pid] = sev

    frames = list((run_obj or {}).get("frames") or ())
    events = list((run_obj or {}).get("events") or (sitl_card or {}).get("diagnosed_events") or ())

    compare_frames: list[dict] = []
    if isinstance(compare_sitl_card, dict):
        if isinstance(compare_sitl_card.get("run"), dict):
            compare_frames = list(compare_sitl_card["run"].get("frames") or ())
        elif "frames" in compare_sitl_card:
            compare_frames = list(compare_sitl_card.get("frames") or ())

    return {
        "rig": rig,
        "norm_rig": norm_rig,
        "chassis_def": chassis_def,
        "definitions": definitions,
        "domain": domain,
        "domain_badge": DOMAIN_BADGES.get(domain, domain[:4].upper() or "UXV"),
        "drc": drc_report,
        "sitl": sitl_card,
        "run": run_obj,
        "frames": frames,
        "events": events,
        "compare_frames": compare_frames,
        "part_status": part_status,
    }


# ---------------------------------------------------------------------------
# 3D Math, Primitives & Isometric / Orthographic Projectors
# ---------------------------------------------------------------------------

def _rot_apply(rows: tuple[tuple[float, float, float], ...], v: tuple[float, float, float] | list[float]) -> tuple[float, float, float]:
    return (
        rows[0][0] * v[0] + rows[0][1] * v[1] + rows[0][2] * v[2],
        rows[1][0] * v[0] + rows[1][1] * v[1] + rows[1][2] * v[2],
        rows[2][0] * v[0] + rows[2][1] * v[1] + rows[2][2] * v[2],
    )


def _vec_norm(v: tuple[float, float, float] | list[float]) -> tuple[float, float, float]:
    n = math.sqrt(v[0] * v[0] + v[1] * v[1] + v[2] * v[2]) or 1.0
    return (v[0] / n, v[1] / n, v[2] / n)


def _vec_cross(a: tuple[float, float, float], b: tuple[float, float, float]) -> tuple[float, float, float]:
    return (
        a[1] * b[2] - a[2] * b[1],
        a[2] * b[0] - a[0] * b[2],
        a[0] * b[1] - a[1] * b[0],
    )


def _vec_dot(a: tuple[float, float, float], b: tuple[float, float, float]) -> float:
    return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]


def _shade_color(rgb: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    return (
        max(0, min(255, int(rgb[0] * factor))),
        max(0, min(255, int(rgb[1] * factor))),
        max(0, min(255, int(rgb[2] * factor))),
    )


class _IsoProjector:
    """Isometric camera looking from front-starboard-above (az=-38 deg, el=30 deg)."""

    def __init__(self, rect: tuple[int, int, int, int], center_3d: tuple[float, float, float], span_m: float) -> None:
        rx, ry, rw, rh = rect
        az = math.radians(-38.0)
        el = math.radians(30.0)
        ce, se = math.cos(el), math.sin(el)
        self.eye = (ce * math.cos(az), ce * math.sin(az), se)
        look = (-self.eye[0], -self.eye[1], -self.eye[2])
        self.right = _vec_norm(_vec_cross(look, (0.0, 0.0, 1.0)))
        self.up = _vec_norm(_vec_cross(self.right, look))
        self.light = _vec_norm((0.45, -0.35, 0.82))
        self.center = center_3d
        usable = min(rw, rh) * 0.72
        self.px_per_m = usable / max(0.08, span_m)
        self.cx = rx + rw * 0.50
        self.cy = ry + rh * 0.54

    def project(self, pt: tuple[float, float, float] | list[float]) -> tuple[float, float, float]:
        dx = pt[0] - self.center[0]
        dy = pt[1] - self.center[1]
        dz = pt[2] - self.center[2]
        u = dx * self.right[0] + dy * self.right[1] + dz * self.right[2]
        v = dx * self.up[0] + dy * self.up[1] + dz * self.up[2]
        depth = dx * self.eye[0] + dy * self.eye[1] + dz * self.eye[2]
        return (self.cx + u * self.px_per_m, self.cy - v * self.px_per_m, depth)


def _box_faces_3d(
    size_m: list[float] | tuple[float, float, float],
    local_pos: tuple[float, float, float],
    local_rpy: list[float] | tuple[float, float, float],
    parent_pos: tuple[float, float, float],
    parent_rows: tuple[tuple[float, float, float], ...],
    scale: float,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    hx, hy, hz = size_m[0] * 0.5 * scale, size_m[1] * 0.5 * scale, size_m[2] * 0.5 * scale
    lrows = rotation_rows(local_rpy)
    corners_local = [
        (-hx, -hy, -hz), (hx, -hy, -hz), (hx, hy, -hz), (-hx, hy, -hz),
        (-hx, -hy, hz), (hx, -hy, hz), (hx, hy, hz), (-hx, hy, hz),
    ]
    world_pts: list[tuple[float, float, float]] = []
    for c in corners_local:
        rc = _rot_apply(lrows, c)
        p_in_parent = (rc[0] + local_pos[0] * scale, rc[1] + local_pos[1] * scale, rc[2] + local_pos[2] * scale)
        wp = _rot_apply(parent_rows, p_in_parent)
        world_pts.append((wp[0] + parent_pos[0], wp[1] + parent_pos[1], wp[2] + parent_pos[2]))

    face_defs = (
        ((0, 3, 2, 1), (0.0, 0.0, -1.0)),
        ((4, 5, 6, 7), (0.0, 0.0, 1.0)),
        ((1, 2, 6, 5), (1.0, 0.0, 0.0)),
        ((3, 0, 4, 7), (-1.0, 0.0, 0.0)),
        ((2, 3, 7, 6), (0.0, 1.0, 0.0)),
        ((0, 1, 5, 4), (0.0, -1.0, 0.0)),
    )
    out = []
    for idxs, n_loc in face_defs:
        wn = _rot_apply(parent_rows, _rot_apply(lrows, n_loc))
        out.append(([world_pts[i] for i in idxs], _vec_norm(wn)))
    return out


def _frustum_faces_3d(
    r0: float,
    r1: float,
    height: float,
    local_pos: tuple[float, float, float],
    local_rpy: list[float] | tuple[float, float, float],
    parent_pos: tuple[float, float, float],
    parent_rows: tuple[tuple[float, float, float], ...],
    scale: float,
    sides: int = 10,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    r0s, r1s, hs = r0 * scale, r1 * scale, height * 0.5 * scale
    lrows = rotation_rows(local_rpy)

    def to_world(pt: tuple[float, float, float]) -> tuple[float, float, float]:
        rc = _rot_apply(lrows, pt)
        pp = (rc[0] + local_pos[0] * scale, rc[1] + local_pos[1] * scale, rc[2] + local_pos[2] * scale)
        wp = _rot_apply(parent_rows, pp)
        return (wp[0] + parent_pos[0], wp[1] + parent_pos[1], wp[2] + parent_pos[2])

    def norm_world(nv: tuple[float, float, float]) -> tuple[float, float, float]:
        return _vec_norm(_rot_apply(parent_rows, _rot_apply(lrows, nv)))

    bot = [to_world((r0s * math.cos(2.0 * math.pi * i / sides), r0s * math.sin(2.0 * math.pi * i / sides), -hs)) for i in range(sides)]
    top = [to_world((r1s * math.cos(2.0 * math.pi * i / sides), r1s * math.sin(2.0 * math.pi * i / sides), hs)) for i in range(sides)]
    out: list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]] = []
    if r0s > 1e-5:
        out.append((list(reversed(bot)), norm_world((0.0, 0.0, -1.0))))
    if r1s > 1e-5:
        out.append((top, norm_world((0.0, 0.0, 1.0))))
    for i in range(sides):
        j = (i + 1) % sides
        ang = 2.0 * math.pi * (i + 0.5) / sides
        out.append(([bot[i], bot[j], top[j], top[i]], norm_world((math.cos(ang), math.sin(ang), 0.2))))
    return out


def _rod_faces_3d(
    a_m: list[float],
    b_m: list[float],
    radius_m: float,
    parent_pos: tuple[float, float, float],
    parent_rows: tuple[tuple[float, float, float], ...],
    scale: float,
    sides: int = 6,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    a = _rot_apply(parent_rows, (a_m[0] * scale, a_m[1] * scale, a_m[2] * scale))
    b = _rot_apply(parent_rows, (b_m[0] * scale, b_m[1] * scale, b_m[2] * scale))
    pa = (a[0] + parent_pos[0], a[1] + parent_pos[1], a[2] + parent_pos[2])
    pb = (b[0] + parent_pos[0], b[1] + parent_pos[1], b[2] + parent_pos[2])
    axis = _vec_norm((pb[0] - pa[0], pb[1] - pa[1], pb[2] - pa[2]))
    helper = (1.0, 0.0, 0.0) if abs(axis[0]) < 0.85 else (0.0, 1.0, 0.0)
    u = _vec_norm(_vec_cross(axis, helper))
    v = _vec_norm(_vec_cross(axis, u))
    rs = max(0.002, radius_m * scale)
    ring_a = []
    ring_b = []
    norms = []
    for i in range(sides):
        ang = 2.0 * math.pi * i / sides
        ca, sa = math.cos(ang), math.sin(ang)
        n = (u[0] * ca + v[0] * sa, u[1] * ca + v[1] * sa, u[2] * ca + v[2] * sa)
        norms.append(n)
        ring_a.append((pa[0] + n[0] * rs, pa[1] + n[1] * rs, pa[2] + n[2] * rs))
        ring_b.append((pb[0] + n[0] * rs, pb[1] + n[1] * rs, pb[2] + n[2] * rs))
    out = []
    for i in range(sides):
        j = (i + 1) % sides
        nm = _vec_norm(((norms[i][0] + norms[j][0]) * 0.5, (norms[i][1] + norms[j][1]) * 0.5, (norms[i][2] + norms[j][2]) * 0.5))
        out.append(([ring_a[i], ring_a[j], ring_b[j], ring_b[i]], nm))
    return out


def _wing_faces_3d(
    prim: dict,
    parent_pos: tuple[float, float, float],
    parent_rows: tuple[tuple[float, float, float], ...],
    scale: float,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    x, y, z = prim["pos_m"]
    root = prim["root_m"]
    tip = prim["tip_m"]
    tx = x - prim["sweep_m"]
    ty = y + prim["side"] * prim["span_m"]
    tz = z + prim["dihedral_m"]
    hr = max(0.004, 0.06 * root)
    ht = max(0.003, 0.06 * tip)

    def wp(pt: tuple[float, float, float]) -> tuple[float, float, float]:
        r = _rot_apply(parent_rows, (pt[0] * scale, pt[1] * scale, pt[2] * scale))
        return (r[0] + parent_pos[0], r[1] + parent_pos[1], r[2] + parent_pos[2])

    top_pts = [
        wp((x + 0.25 * root, y, z + hr)),
        wp((tx + 0.25 * tip, ty, tz + ht)),
        wp((tx - 0.75 * tip, ty, tz + ht)),
        wp((x - 0.75 * root, y, z + hr)),
    ]
    bot_pts = [
        wp((x - 0.75 * root, y, z - hr)),
        wp((tx - 0.75 * tip, ty, tz - ht)),
        wp((tx + 0.25 * tip, ty, tz - ht)),
        wp((x + 0.25 * root, y, z - hr)),
    ]
    n_up = _vec_norm(_rot_apply(parent_rows, (0.0, 0.0, 1.0)))
    n_dn = (-n_up[0], -n_up[1], -n_up[2])
    return [(top_pts, n_up), (bot_pts, n_dn)]


def _collect_primitive_faces(
    prim: dict,
    parent_pos: tuple[float, float, float],
    parent_rows: tuple[tuple[float, float, float], ...],
    scale: float,
) -> list[tuple[list[tuple[float, float, float]], tuple[float, float, float]]]:
    op = prim.get("op")
    rpy = prim.get("rpy_deg", [0.0, 0.0, 0.0])
    if op == "box":
        return _box_faces_3d(prim["size_m"], tuple(prim["pos_m"]), rpy, parent_pos, parent_rows, scale)
    if op == "cyl":
        s_n = 8 if prim["radius_m"] * scale < 0.05 else 10
        return _frustum_faces_3d(prim["radius_m"], prim["radius_m"], prim["height_m"], tuple(prim["pos_m"]), rpy, parent_pos, parent_rows, scale, sides=s_n)
    if op == "cone":
        s_n = 8 if max(prim["r0_m"], prim["r1_m"]) * scale < 0.05 else 10
        return _frustum_faces_3d(prim["r0_m"], prim["r1_m"], prim["height_m"], tuple(prim["pos_m"]), rpy, parent_pos, parent_rows, scale, sides=s_n)
    if op == "sphere":
        r = prim["radius_m"] * 2.0
        return _box_faces_3d([r, r, r], tuple(prim["pos_m"]), (0.0, 0.0, 0.0), parent_pos, parent_rows, scale)
    if op == "rod":
        return _rod_faces_3d(prim["from_m"], prim["to_m"], prim["radius_m"], parent_pos, parent_rows, scale, sides=6)
    if op == "wing":
        return _wing_faces_3d(prim, parent_pos, parent_rows, scale)
    return []


def _choose_scale_bar(span_m: float, px_per_m: float) -> tuple[float, str]:
    candidates = (
        (0.02, "20 mm"), (0.05, "50 mm"), (0.10, "100 mm"), (0.20, "200 mm"),
        (0.25, "250 mm"), (0.50, "0.5 m"), (1.0, "1.0 m"), (2.0, "2.0 m"), (5.0, "5.0 m"),
    )
    best = candidates[2]
    best_diff = 1e9
    for val_m, label in candidates:
        px = val_m * px_per_m
        if 38.0 <= px <= 130.0:
            diff = abs(px - 76.0)
            if diff < best_diff:
                best = (val_m, label)
                best_diff = diff
    if best_diff == 1e9:
        val_m = max(0.05, round(span_m * 0.25, 2))
        label = f"{val_m * 1000:.0f} mm" if val_m < 0.5 else f"{val_m:.2f} m"
        return val_m, label
    return best


def _rig_display_bounds(ctx: dict) -> tuple[tuple[float, float, float], float]:
    rig = ctx["rig"]
    cdef = ctx["chassis_def"]
    cscale = rig["chassis_span_m"] / max(1e-6, cdef["default_span_m"])
    lo = [v * cscale for v in cdef["bounds_m"][0]]
    hi = [v * cscale for v in cdef["bounds_m"][1]]
    clamp = max(rig["chassis_span_m"] * 1.8, 0.45)
    for p in rig["parts"]:
        xyz = p["mount_xyz_m"]
        if math.sqrt(xyz[0] * xyz[0] + xyz[1] * xyz[1] + xyz[2] * xyz[2]) <= clamp:
            for i in range(3):
                lo[i] = min(lo[i], xyz[i] - 0.05)
                hi[i] = max(hi[i], xyz[i] + 0.05)
    # Expand slightly for FOV cones / keepout rings so overlays sit inside viewport.
    pad = max(0.08, rig["chassis_span_m"] * 0.22)
    center = ((lo[0] + hi[0]) * 0.5, (lo[1] + hi[1]) * 0.5, (lo[2] + hi[2]) * 0.5)
    span = max(hi[0] - lo[0], hi[1] - lo[1], (hi[2] - lo[2]) * 1.15) + 2.0 * pad
    return center, max(0.25, span)


def _status_color(status: str) -> tuple[int, int, int]:
    if status in ("error", "fail"):
        return ERROR
    if status in ("warn", "degraded", "silent"):
        return WARN
    return NOMINAL


def _place_callout(
    canvas: Canvas,
    occupied: list[tuple[int, int, int, int]],
    anchor_x: float,
    anchor_y: float,
    label: str,
    color: tuple[int, int, int],
    rect: tuple[int, int, int, int],
    prefer_right: bool = True,
) -> None:
    rx, ry, rw, rh = rect
    tw = text_width(label, 1) + 8
    th = 13
    lx = int(anchor_x + (14 if prefer_right else -14 - tw))
    lx = max(rx + 6, min(rx + rw - tw - 6, lx))
    ly = int(anchor_y - th // 2)
    for step in (0, -15, 15, -30, 30, -45, 45):
        cand_y = max(ry + 24, min(ry + rh - th - 18, ly + step))
        overlap = any(
            not (lx + tw + 2 < ox or lx > ox + ow + 2 or cand_y + th + 2 < oy or cand_y > oy + oh + 2)
            for ox, oy, ow, oh in occupied
        )
        if not overlap:
            ly = cand_y
            break
    occupied.append((lx, ly, tw, th))
    tx = lx if lx > anchor_x else lx + tw
    canvas.draw_line(anchor_x, anchor_y, tx, ly + th * 0.5, color, thickness=1.0, alpha=210)
    canvas.draw_panel(lx, ly, tw, th, fill=(14, 20, 34), border=color, radius=3, alpha=235)
    canvas.draw_text(lx + 4, ly + 3, label, color=color, scale=1)


def _sun_vector(ctx: dict) -> tuple[float, float, float] | None:
    for src in (ctx["rig"], ctx["sitl"] or {}, ctx["drc"] or {}):
        sv = src.get("sun_vector_body_xyz")
        if isinstance(sv, (list, tuple)) and len(sv) == 3 and all(isinstance(v, (int, float)) for v in sv):
            return _vec_norm((float(sv[0]), float(sv[1]), float(sv[2])))
    if ctx["domain"] == "space":
        return _vec_norm((0.68, 0.36, 0.63))
    return None


# ---------------------------------------------------------------------------
# View 1: 3D Isometric Engineering View ("iso")
# ---------------------------------------------------------------------------

def _spatial_geometry(ctx, canvas, proj, scale):
    pose = ctx['snapshot_pose']
    if not pose:
        return
    span = ctx['rig']['chassis_span_m']
    origin = pose['real_xyz_m']
    inverse = tuple(zip(*rotation_rows(pose.get('real_rpy_deg', [0]*3))))
    channels = pose.get('channels', {})

    def offset(point, direction, amount=1):
        return [base+amount*delta for base, delta in zip(point, direction)]

    def stroke(points, color=CYAN, closed=False):
        canvas.draw_polyline([proj.project(point)[:2] for point in points], color, 1.6, 225, closed)

    def rim(center, axis, radius):
        side = _vec_norm(_vec_cross(axis, (1,0,0) if abs(axis[2]) > .9 else (0,0,1)))
        up = _vec_cross(axis, side)
        return [offset(offset(center, side, radius*math.cos(angle)), up, radius*math.sin(angle))
                for angle in (math.tau*step/24 for step in range(24))]

    for node in ctx['snapshot_scene']['nodes']:
        props = node['props']
        if node['type'] == 'CylinderGauge' and props.get('kind') == 'thrust':
            values = props.get('values', [])
            for index, rotor in enumerate(ctx['chassis_def'].get('rotors') or []):
                if not values or props.get('anchor') not in (None, 'body', 'rotor:*', f'rotor:{index}'):
                    continue
                load = min(1, abs(values[index] if index < len(values) else values[0])/max(.001, props.get('ceiling', 1)))
                if load < props.get('wake', 0):
                    continue
                hub = [value*scale for value in rotor['pos_m']]
                axis = (0,0,1) if rotor['axis'] == 'z' else (1,0,0)
                radius = rotor['radius_m']*scale*.49
                cap = rim(offset(hub, axis, span*.45*load), axis, radius)
                stroke(rim(offset(hub, axis, span*.45), axis, radius), ERROR, True)
                stroke(cap, ERROR if load >= 1 else CYAN, True)
                for base, top in zip(rim(hub, axis, radius)[::4], cap[::4]):
                    stroke([base, top])
        elif props.get('style') == 'belief' and 'pose' in props:
            center = _rot_apply(inverse, offset(props['pose'], origin, -1))
            attitude = rotation_rows(pose.get('ekf', {}).get('belief_rpy_deg', [0]*3))
            stroke([offset(center, _rot_apply(inverse, _rot_apply(attitude, point)), span)
                    for point in ((.45,0,0),(-.3,.25,0),(-.15,0,.08),(-.3,-.25,0))], CYAN, True)
            if 'cov' in props:
                axes = [max(.008, 5*math.sqrt(max(0, value))) for value in props['cov']]
                for normal in ((1,0,0),(0,1,0),(0,0,1)):
                    stroke([offset(center, _rot_apply(inverse, [value*size for value, size in zip(point, axes)]))
                            for point in rim((0,0,0), normal, 1)], CYAN, True)
        elif props.get('kind') == 'polygon' and channels.get('support_polygon_xy_m'):
            floor = channels.get('floor_m', 0)
            stroke([(*point, floor) for point in channels['support_polygon_xy_m']], CYAN, True)
            if 'zmp_xy_m' in channels:
                stroke(rim((*channels['zmp_xy_m'], floor), (0,0,1), span*.035), ERROR, True)
    cone = pose.get('stopping')
    if cone and cone['ratio'] >= .7:
        axis = _rot_apply(inverse, cone['axis'])
        length = min(span*.55, cone['stopping_cone_length_m'])
        cap = rim(offset((0,0,0), axis, length), axis, length*cone['stopping_cone_radius_m']/cone['stopping_cone_length_m'])
        color = ERROR if cone['contact_xyz_m'] else CYAN
        stroke(cap, color, True)
        for point in cap[::4]:
            stroke([(0,0,0), point], color)


def _render_iso_viewport(canvas: Canvas, rect: tuple[int, int, int, int], ctx: dict, panel_title: str = "3D ISOMETRIC RIG & DRC OVERLAYS") -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=22)
    canvas.draw_text(rx + 10, ry + 7, panel_title, color=TEXT_BRIGHT, scale=1)

    rig = ctx["rig"]
    cdef = ctx["chassis_def"]
    defs = ctx["definitions"]
    drc = ctx["drc"]
    domain = ctx["domain"]
    pstatus = ctx["part_status"]
    cscale = rig["chassis_span_m"] / max(1e-6, cdef["default_span_m"])

    center, span = _rig_display_bounds(ctx)
    proj = _IsoProjector((rx, ry + 22, rw, rh - 22), center, span)

    # Isometric ground/reference grid at bottom of chassis bounds.
    grid_z = cdef["bounds_m"][0][2] * cscale
    g_step = 0.12 if span <= 1.2 else (0.25 if span <= 3.0 else 0.50)
    g_half = 3
    cx0 = round(center[0] / g_step) * g_step
    cy0 = round(center[1] / g_step) * g_step
    for gi in range(-g_half, g_half + 1):
        col = GRID_MAJOR if gi == 0 else GRID_MINOR
        a0 = proj.project((cx0 + gi * g_step, cy0 - g_half * g_step, grid_z))
        a1 = proj.project((cx0 + gi * g_step, cy0 + g_half * g_step, grid_z))
        canvas.draw_line(a0[0], a0[1], a1[0], a1[1], col, thickness=1.0, alpha=180)
        b0 = proj.project((cx0 - g_half * g_step, cy0 + gi * g_step, grid_z))
        b1 = proj.project((cx0 + g_half * g_step, cy0 + gi * g_step, grid_z))
        canvas.draw_line(b0[0], b0[1], b1[0], b1[1], col, thickness=1.0, alpha=180)

    # Depth-sorted painter's list: (depth, kind, payload)
    draw_items: list[tuple[float, str, tuple]] = []
    ident_rows = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))

    # 1. Chassis primitives
    for prim in cdef.get("primitives") or ():
        base_rgb = MATERIAL_RGB.get(prim.get("material", "alu"), (95, 110, 130))
        for verts3d, normal in _collect_primitive_faces(prim, (0.0, 0.0, 0.0), ident_rows, cscale):
            facing = _vec_dot(normal, proj.eye)
            if prim.get("op") in ("box", "cyl", "cone") and facing < -0.15:
                continue
            pts2d_d = [proj.project(v) for v in verts3d]
            depth = sum(p[2] for p in pts2d_d) / len(pts2d_d) - 0.02
            shade = 0.58 + 0.46 * max(0.0, _vec_dot(normal, proj.light))
            fill_c = _shade_color(base_rgb, shade)
            edge_c = _shade_color(base_rgb, min(1.35, shade + 0.25))
            draw_items.append((depth, "poly", ([(p[0], p[1]) for p in pts2d_d], fill_c, 255, edge_c, 255)))

    # 2. Rotor discs / thrusters
    strike_parts = {v.get("part_id") for v in drc.get("violations", ()) if v.get("code") == "DRC_ROTOR_STRIKE"}
    for r in cdef.get("rotors") or ():
        hub = tuple(v * cscale for v in r["pos_m"])
        rad = r["radius_m"] * cscale
        segs = 20
        ring3d = []
        for i in range(segs):
            ang = 2.0 * math.pi * i / segs
            if r["axis"] == "z":
                ring3d.append((hub[0] + rad * math.cos(ang), hub[1] + rad * math.sin(ang), hub[2]))
            else:
                ring3d.append((hub[0], hub[1] + rad * math.cos(ang), hub[2] + rad * math.sin(ang)))
        pts2d_d = [proj.project(v) for v in ring3d]
        depth = sum(p[2] for p in pts2d_d) / segs
        r_col = ERROR if strike_parts else CYAN
        draw_items.append((depth, "poly", ([(p[0], p[1]) for p in pts2d_d], r_col, 52, r_col, 190)))

    # 3. Mounted parts (color-coded by DRC / run health!)
    clamp_r = max(rig["chassis_span_m"] * 1.8, 0.45)
    part_screen_anchors: list[tuple[dict, float, float, str]] = []
    by_id = {p["part_id"]: p for p in rig["parts"]}
    for p in rig["parts"]:
        pid = p["part_id"]
        st = pstatus.get(pid, "ok")
        scol = _status_color(st)
        raw_xyz = p["mount_xyz_m"]
        reach = math.sqrt(raw_xyz[0] ** 2 + raw_xyz[1] ** 2 + raw_xyz[2] ** 2)
        clamped = reach > clamp_r
        disp_xyz = tuple(v * (clamp_r / reach) for v in raw_xyz) if clamped else (raw_xyz[0], raw_xyz[1], raw_xyz[2])
        prows = rotation_rows(p["mount_rpy_deg"])
        pdef = defs["part_defs"].get(p["kind"], {})
        prims = pdef.get("primitives") or [
            {"op": "box", "pos_m": [0.0, 0.0, 0.0], "material": "alu", "size_m": [2.0 * v for v in pdef.get("half_extents_m", [0.03, 0.03, 0.015])]}
        ]
        for prim in prims:
            for verts3d, normal in _collect_primitive_faces(prim, disp_xyz, prows, 1.0):
                if _vec_dot(normal, proj.eye) < -0.2:
                    continue
                pts2d_d = [proj.project(v) for v in verts3d]
                depth = sum(pt[2] for pt in pts2d_d) / len(pts2d_d) + 0.01
                shade = 0.62 + 0.44 * max(0.0, _vec_dot(normal, proj.light))
                fill_c = _shade_color(scol, shade)
                edge_c = TEXT_BRIGHT if st == "error" else _shade_color(scol, 1.25)
                draw_items.append((depth, "poly", ([(pt[0], pt[1]) for pt in pts2d_d], fill_c, 255, edge_c, 255)))
        sx, sy, _ = proj.project(disp_xyz)
        tag = f"[!] {pid} (OUT)" if clamped else (f"[!] {pid}" if st == "error" else (f"[~] {pid}" if st == "warn" else pid))
        part_screen_anchors.append((p, sx, sy, tag))

    # 4. Sensor FOV cones & 360-deg LiDAR horizon rings
    for cone in (drc.get("overlays") or {}).get("fov_cones", ()):
        c_st = cone.get("status", "pass")
        c_col = ERROR if c_st == "fail" else (WARN if c_st == "warn" else CYAN)
        orig = tuple(cone["origin_xyz_m"])
        axis = _vec_norm(tuple(cone["axis_xyz"]))
        vis_range = min(float(cone.get("range_m", 0.3)), span * 0.34)
        helper = (1.0, 0.0, 0.0) if abs(axis[0]) < 0.85 else (0.0, 1.0, 0.0)
        u = _vec_norm(_vec_cross(axis, helper))
        v = _vec_norm(_vec_cross(axis, u))
        if cone.get("kind") == "horizon_ring":
            segs = 24
            ring3d = [
                (
                    orig[0] + vis_range * (u[0] * math.cos(2.0 * math.pi * i / segs) + v[0] * math.sin(2.0 * math.pi * i / segs)),
                    orig[1] + vis_range * (u[1] * math.cos(2.0 * math.pi * i / segs) + v[1] * math.sin(2.0 * math.pi * i / segs)),
                    orig[2] + vis_range * (u[2] * math.cos(2.0 * math.pi * i / segs) + v[2] * math.sin(2.0 * math.pi * i / segs)),
                )
                for i in range(segs)
            ]
            o2 = proj.project(orig)
            r2 = [proj.project(pt) for pt in ring3d]
            occ_angles: list[float] = []
            for opid in cone.get("occluding_parts") or ():
                if opid in by_id:
                    bxyz = by_id[opid]["mount_xyz_m"]
                    dx, dy, dz = bxyz[0] - orig[0], bxyz[1] - orig[1], bxyz[2] - orig[2]
                    occ_angles.append(math.atan2(dx * v[0] + dy * v[1] + dz * v[2], dx * u[0] + dy * u[1] + dz * u[2]))
            for i in range(segs):
                j = (i + 1) % segs
                ang_mid = 2.0 * math.pi * (i + 0.5) / segs
                in_occ = any(abs(((ang_mid - oa + math.pi) % (2.0 * math.pi)) - math.pi) < 0.55 for oa in occ_angles)
                w_col = ERROR if (in_occ or (c_st == "fail" and not occ_angles)) else CYAN
                w_alpha = 95 if w_col == ERROR else 38
                tri = [(o2[0], o2[1]), (r2[i][0], r2[i][1]), (r2[j][0], r2[j][1])]
                depth = (o2[2] + r2[i][2] + r2[j][2]) / 3.0 + 0.04
                draw_items.append((depth, "poly", (tri, w_col, w_alpha, w_col, 145)))
        else:
            half_rad = math.radians(min(70.0, max(10.0, float(cone.get("half_angle_deg", 35.0)))))
            ca, sa = math.cos(half_rad), math.sin(half_rad)
            segs = 12
            rim3d = [
                (
                    orig[0] + vis_range * (axis[0] * ca + sa * (u[0] * math.cos(2.0 * math.pi * i / segs) + v[0] * math.sin(2.0 * math.pi * i / segs))),
                    orig[1] + vis_range * (axis[1] * ca + sa * (u[1] * math.cos(2.0 * math.pi * i / segs) + v[1] * math.sin(2.0 * math.pi * i / segs))),
                    orig[2] + vis_range * (axis[2] * ca + sa * (u[2] * math.cos(2.0 * math.pi * i / segs) + v[2] * math.sin(2.0 * math.pi * i / segs))),
                )
                for i in range(segs)
            ]
            o2 = proj.project(orig)
            r2 = [proj.project(pt) for pt in rim3d]
            f_alpha = 92 if c_st == "fail" else (70 if c_st == "warn" else 38)
            for i in range(segs):
                j = (i + 1) % segs
                tri = [(o2[0], o2[1]), (r2[i][0], r2[i][1]), (r2[j][0], r2[j][1])]
                depth = (o2[2] + r2[i][2] + r2[j][2]) / 3.0 + 0.04
                draw_items.append((depth, "poly", (tri, c_col, f_alpha, None, 0)))
            rim_depth = sum(p[2] for p in r2) / segs + 0.05
            draw_items.append((rim_depth, "loop", ([(p[0], p[1]) for p in r2], c_col, 1.3, 215)))
            for i in range(0, segs, 3):
                draw_items.append((rim_depth, "line", (o2[0], o2[1], r2[i][0], r2[i][1], c_col, 1.1, 185)))

    # Sort and paint 3D primitives & cones back-to-front.
    draw_items.sort(key=lambda item: item[0])
    for _, kind, payload in draw_items:
        if kind == "poly":
            pts, fc, fa, ec, ea = payload
            canvas.fill_poly(pts, fc, alpha=fa, outline=ec, outline_alpha=ea)
        elif kind == "loop":
            pts, lc, lt, la = payload
            canvas.draw_polyline(pts, lc, thickness=lt, alpha=la, closed=True)
        elif kind == "line":
            x0, y0, x1, y1, lc, lt, la = payload
            canvas.draw_line(x0, y0, x1, y1, lc, thickness=lt, alpha=la)

    # 5. Compass Magnetic Keep-out Spheres & Interference Distance Vector
    for zone in (drc.get("overlays") or {}).get("magnetic_keepouts", ()):
        z_st = zone.get("status", "pass")
        if z_st == "pass" and zone.get("compass_role") == "internal_fc_mag_backup":
            continue
        z_col = ERROR if z_st == "fail" else (WARN if z_st == "warn" else NOMINAL)
        center_pt = proj.project(tuple(zone["center_xyz_m"]))
        rad_px = float(zone.get("keepout_radius_m", 0.10)) * proj.px_per_m
        if z_st != "pass":
            canvas.draw_circle(center_pt[0], center_pt[1], rad_px, fill=z_col, fill_alpha=38, outline=z_col, thickness=1.6, alpha=235, dashed=True)
            src_id = zone.get("nearest_source_id")
            if src_id and src_id in by_id:
                src_pt = proj.project(tuple(by_id[src_id]["mount_xyz_m"]))
                canvas.draw_dashed_line(center_pt[0], center_pt[1], src_pt[0], src_pt[1], z_col, dash=4.0, gap=3.0, thickness=1.8, alpha=245)
                mx, my = (center_pt[0] + src_pt[0]) * 0.5, (center_pt[1] + src_pt[1]) * 0.5
                mm_val = zone.get("measured_distance_mm")
                if mm_val is not None:
                    canvas.draw_badge(int(mx - 22), int(my - 8), f"EMI {mm_val:g}mm", TEXT_BRIGHT, ERROR if z_st == "fail" else WARN, scale=1, pad_x=4, pad_y=2)
        else:
            canvas.draw_circle(center_pt[0], center_pt[1], rad_px, fill=None, outline=NOMINAL, thickness=1.0, alpha=110, dashed=True)

    # 6. CoG Marker vs Thrust / Buoyancy / Geometric Center Vector
    budget = rig["budget"]
    cog = tuple(budget["cog_xyz_m"])
    cog2 = proj.project(cog)
    cog_bad = any(v.get("code") == "DRC_COG_OFFSET" and v.get("severity") == "error" for v in drc.get("violations", ()))
    cog_warn = any(v.get("code") == "DRC_COG_OFFSET" for v in drc.get("violations", ()))
    cog_col = ERROR if cog_bad else (WARN if cog_warn else GOLD)

    if domain in ("surface", "subsurface"):
        cb_xyz, _ = buoyancy_center(ctx["norm_rig"], cdef, defs)
        ref_center = (cb_xyz[0], cb_xyz[1], cb_xyz[2])
        ref_2 = proj.project(ref_center)
        vec_top = proj.project((cb_xyz[0], cb_xyz[1], cb_xyz[2] + span * 0.16))
        inv_bad = cb_xyz[2] < cog[2]
        canvas.draw_arrow(ref_2[0], ref_2[1], vec_top[0], vec_top[1], ERROR if inv_bad else CYAN, thickness=1.8, head=7.0)
        canvas.draw_text(int(vec_top[0] + 4), int(vec_top[1] - 4), "CB", color=ERROR if inv_bad else CYAN, scale=1)
    else:
        lift = [r for r in (cdef.get("rotors") or ()) if r.get("axis") == "z"]
        if lift:
            tc = (
                sum(r["pos_m"][0] for r in lift) / len(lift) * cscale,
                sum(r["pos_m"][1] for r in lift) / len(lift) * cscale,
                sum(r["pos_m"][2] for r in lift) / len(lift) * cscale,
            )
        else:
            tc = (0.0, 0.0, cog[2])
        ref_2 = proj.project(tc)
        vec_top = proj.project((tc[0], tc[1], tc[2] + span * 0.17))
        canvas.draw_arrow(ref_2[0], ref_2[1], vec_top[0], vec_top[1], CYAN, thickness=1.6, head=6.5)
        canvas.draw_text(int(vec_top[0] + 4), int(vec_top[1] - 4), "TC" if lift else "CTR", color=CYAN, scale=1)
        if budget["cog_offset_xy_m"] > budget["cog_limit_m"] * 0.5 or cog_warn:
            canvas.draw_line(ref_2[0], ref_2[1], cog2[0], cog2[1], cog_col, thickness=2.0, alpha=240)

    # CoG target symbol
    canvas.draw_circle(cog2[0], cog2[1], 6.0, fill=BG_DARK, outline=cog_col, thickness=1.6, alpha=250)
    canvas.draw_line(cog2[0] - 8, cog2[1], cog2[0] + 8, cog2[1], cog_col, thickness=1.3)
    canvas.draw_line(cog2[0], cog2[1] - 8, cog2[0], cog2[1] + 8, cog_col, thickness=1.3)
    canvas.draw_text(int(cog2[0] + 8), int(cog2[1] + 4), "CoG", color=cog_col, scale=1)

    # 7. Space Domain: Sun Vector Arrow & Star Tracker Baffle Cone
    sun_v = _sun_vector(ctx)
    if sun_v is not None:
        s_start = (center[0] + sun_v[0] * span * 0.36, center[1] + sun_v[1] * span * 0.36, center[2] + sun_v[2] * span * 0.36)
        s_tip = (center[0] + sun_v[0] * span * 0.18, center[1] + sun_v[1] * span * 0.18, center[2] + sun_v[2] * span * 0.18)
        ps0 = proj.project(s_start)
        ps1 = proj.project(s_tip)
        canvas.draw_arrow(ps0[0], ps0[1], ps1[0], ps1[1], GOLD, thickness=2.2, head=8.0)
        canvas.draw_circle(ps0[0], ps0[1], 5.0, fill=GOLD, outline=TEXT_BRIGHT, thickness=1.0)
        canvas.draw_text(int(ps0[0] + 7), int(ps0[1] - 4), "SUN VEC", color=GOLD, scale=1)

        st_part = next(
            (p for p in rig["parts"] if "star" in p["part_id"].lower() or "star" in str(p.get("label", "")).lower() or p["kind"] == "camera"),
            None,
        )
        if st_part is not None and domain == "space":
            st_pos = tuple(st_part["mount_xyz_m"])
            st_rows = rotation_rows(st_part["mount_rpy_deg"])
            b_axis = _vec_norm(_rot_apply(st_rows, (0.0, 0.0, 1.0)))
            sun_ang_deg = math.degrees(math.acos(max(-1.0, min(1.0, _vec_dot(b_axis, sun_v)))))
            b_col = ERROR if sun_ang_deg < 35.0 else VIOLET
            p_st0 = proj.project(st_pos)
            p_st1 = proj.project((st_pos[0] + b_axis[0] * span * 0.25, st_pos[1] + b_axis[1] * span * 0.25, st_pos[2] + b_axis[2] * span * 0.25))
            canvas.draw_dashed_line(p_st0[0], p_st0[1], p_st1[0], p_st1[1], b_col, dash=4.0, gap=3.0, thickness=1.6)
            canvas.draw_circle(p_st1[0], p_st1[1], span * 0.08 * proj.px_per_m, fill=b_col, fill_alpha=45, outline=b_col, thickness=1.3)
            canvas.draw_text(int(p_st1[0] + 6), int(p_st1[1] - 4), f"ST BAFFLE ({sun_ang_deg:.0f}°)", color=b_col, scale=1)

    # 8. Part Callout Tags (always show errors/warnings + up to 4 nominal key parts)
    occupied: list[tuple[int, int, int, int]] = []
    ordered_anchors = sorted(
        part_screen_anchors,
        key=lambda item: (0 if pstatus.get(item[0]["part_id"]) == "error" else (1 if pstatus.get(item[0]["part_id"]) == "warn" else 2)),
    )
    nominal_shown = 0
    for p, sx, sy, tag in ordered_anchors:
        st = pstatus.get(p["part_id"], "ok")
        if st == "ok":
            if nominal_shown >= 4:
                continue
            nominal_shown += 1
        col = _status_color(st)
        _place_callout(canvas, occupied, sx, sy, tag, col, rect, prefer_right=(sx >= proj.cx))

    # 9. FLU 3D Axis Triad (bottom-right of viewport) & Metric Scale Bar (bottom-left)
    tx, ty = rx + rw - 54, ry + rh - 38
    tri_len = 22.0
    for axis_vec, acol, albl in (((1.0, 0.0, 0.0), AXIS_X, "+X"), ((0.0, 1.0, 0.0), AXIS_Y, "+Y"), ((0.0, 0.0, 1.0), AXIS_Z, "+Z")):
        du = _vec_dot(axis_vec, proj.right) * tri_len
        dv = _vec_dot(axis_vec, proj.up) * tri_len
        canvas.draw_arrow(tx, ty, tx + du, ty - dv, acol, thickness=1.5, head=5.5)
        canvas.draw_text(int(tx + du * 1.25 - 5), int(ty - dv * 1.25 - 3), albl, color=acol, scale=1)

    _spatial_geometry(ctx, canvas, proj, cscale)
    bar_m, bar_lbl = _choose_scale_bar(span, proj.px_per_m)
    bar_px = int(round(bar_m * proj.px_per_m))
    bx, by = rx + 12, ry + rh - 14
    canvas.draw_line(bx, by, bx + bar_px, by, TEXT_MUTED, thickness=1.6)
    canvas.draw_line(bx, by - 4, bx, by + 4, TEXT_MUTED, thickness=1.4)
    canvas.draw_line(bx + bar_px, by - 4, bx + bar_px, by + 4, TEXT_MUTED, thickness=1.4)
    canvas.draw_text(bx, by - 13, bar_lbl, color=TEXT_MUTED, scale=1)


# ---------------------------------------------------------------------------
# View 2: XY Top-Down Orthographic Layout ("top")
# (+X Forward UP on screen, +Y Left LEFT on screen)
# ---------------------------------------------------------------------------

def _render_top_viewport(canvas: Canvas, rect: tuple[int, int, int, int], ctx: dict, panel_title: str = "XY TOP-DOWN FLU LAYOUT (+X FWD UP)") -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=22)
    canvas.draw_text(rx + 10, ry + 7, panel_title, color=TEXT_BRIGHT, scale=1)

    rig = ctx["rig"]
    cdef = ctx["chassis_def"]
    defs = ctx["definitions"]
    drc = ctx["drc"]
    pstatus = ctx["part_status"]
    cscale = rig["chassis_span_m"] / max(1e-6, cdef["default_span_m"])
    center, span = _rig_display_bounds(ctx)

    px_per_m = min(rw, rh - 24) * 0.72 / max(0.10, span)
    cx = rx + rw * 0.50
    cy = ry + 22 + (rh - 22) * 0.52

    def to_xy(x_m: float, y_m: float) -> tuple[float, float]:
        return (cx - (y_m - center[1]) * px_per_m, cy - (x_m - center[0]) * px_per_m)

    # Coordinate dimension grid
    g_step = 0.10 if span <= 1.2 else (0.25 if span <= 3.0 else 0.50)
    n_lines = max(2, min(8, int(math.ceil(span * 0.55 / g_step))))
    for gi in range(-n_lines, n_lines + 1):
        col = GRID_MAJOR if gi == 0 else GRID_MINOR
        gx0, gy0 = to_xy(center[0] + gi * g_step, center[1] - n_lines * g_step)
        gx1, gy1 = to_xy(center[0] + gi * g_step, center[1] + n_lines * g_step)
        canvas.draw_line(gx0, gy0, gx1, gy1, col, thickness=1.0)
        hx0, hy0 = to_xy(center[0] - n_lines * g_step, center[1] + gi * g_step)
        hx1, hy1 = to_xy(center[0] + n_lines * g_step, center[1] + gi * g_step)
        canvas.draw_line(hx0, hy0, hx1, hy1, col, thickness=1.0)

    # Chassis primitives projected onto XY
    ident_rows = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    for prim in cdef.get("primitives") or ():
        base_rgb = MATERIAL_RGB.get(prim.get("material", "alu"), (95, 110, 130))
        op = prim.get("op")
        if op == "rod":
            p0 = to_xy(prim["from_m"][0] * cscale, prim["from_m"][1] * cscale)
            p1 = to_xy(prim["to_m"][0] * cscale, prim["to_m"][1] * cscale)
            canvas.draw_line(p0[0], p0[1], p1[0], p1[1], base_rgb, thickness=max(2.0, prim["radius_m"] * 2.0 * cscale * px_per_m))
        else:
            for verts3d, normal in _collect_primitive_faces(prim, (0.0, 0.0, 0.0), ident_rows, cscale):
                if normal[2] < -0.1:
                    continue
                pts = [to_xy(v[0], v[1]) for v in verts3d]
                canvas.fill_poly(pts, base_rgb, alpha=255, outline=_shade_color(base_rgb, 1.3), outline_alpha=255)

    # Rotor clearances / keep-out circles
    has_strike = any(v.get("code") == "DRC_ROTOR_STRIKE" for v in drc.get("violations", ()))
    for r in cdef.get("rotors") or ():
        rcx, rcy = to_xy(r["pos_m"][0] * cscale, r["pos_m"][1] * cscale)
        rr = r["radius_m"] * cscale * px_per_m
        rcol = ERROR if has_strike else CYAN
        if r["axis"] == "z":
            canvas.draw_circle(rcx, rcy, rr, fill=rcol, fill_alpha=36, outline=rcol, thickness=1.4, alpha=210)
            canvas.draw_circle(rcx, rcy, rr * 1.06, fill=None, outline=rcol, thickness=1.0, alpha=125, dashed=True)
        else:
            canvas.draw_line(rcx - rr, rcy, rcx + rr, rcy, rcol, thickness=2.4, alpha=220)

    # FOV cones & 360 rings in XY
    by_id = {p["part_id"]: p for p in rig["parts"]}
    for cone in (drc.get("overlays") or {}).get("fov_cones", ()):
        c_st = cone.get("status", "pass")
        c_col = ERROR if c_st == "fail" else (WARN if c_st == "warn" else CYAN)
        ox, oy = to_xy(cone["origin_xyz_m"][0], cone["origin_xyz_m"][1])
        vr = min(float(cone.get("range_m", 0.3)), span * 0.32) * px_per_m
        ax, ay, az = cone["axis_xyz"]
        horiz = math.hypot(ax, ay)
        if cone.get("kind") == "horizon_ring":
            canvas.draw_circle(ox, oy, vr, fill=c_col, fill_alpha=32, outline=c_col, thickness=1.2, alpha=185, dashed=(c_st != "pass"))
            for opid in cone.get("occluding_parts") or ():
                if opid in by_id:
                    bx, by = to_xy(by_id[opid]["mount_xyz_m"][0], by_id[opid]["mount_xyz_m"][1])
                    ang = math.degrees(math.atan2(by - oy, bx - ox))
                    canvas.draw_arc(ox, oy, vr, ang - 22.0, ang + 22.0, ERROR, thickness=1.8, fill_sector=True, sector_alpha=95)
        elif horiz > 0.25:
            # Screen angle: +X is screen UP (-90 deg), +Y is screen LEFT (180 deg) -> dx = -ay, dy = -ax
            scr_ang = math.degrees(math.atan2(-ax, -ay))
            ha = min(65.0, float(cone.get("half_angle_deg", 30.0)))
            canvas.draw_arc(ox, oy, vr, scr_ang - ha, scr_ang + ha, c_col, thickness=1.4, fill_sector=True, sector_alpha=75 if c_st != "pass" else 38)
        else:
            # Sky or downward vertical cone projected as concentric circle
            cr = vr * math.sin(math.radians(min(70.0, float(cone.get("half_angle_deg", 45.0)))))
            canvas.draw_circle(ox, oy, cr, fill=c_col, fill_alpha=55 if c_st != "pass" else 24, outline=c_col, thickness=1.2, alpha=190, dashed=True)

    # Compass keep-out circles
    for zone in (drc.get("overlays") or {}).get("magnetic_keepouts", ()):
        z_st = zone.get("status", "pass")
        if z_st == "pass" and zone.get("compass_role") == "internal_fc_mag_backup":
            continue
        z_col = ERROR if z_st == "fail" else (WARN if z_st == "warn" else NOMINAL)
        zx, zy = to_xy(zone["center_xyz_m"][0], zone["center_xyz_m"][1])
        zr = float(zone.get("keepout_radius_m", 0.10)) * px_per_m
        canvas.draw_circle(zx, zy, zr, fill=z_col if z_st != "pass" else None, fill_alpha=36, outline=z_col, thickness=1.5 if z_st != "pass" else 1.0, alpha=225 if z_st != "pass" else 110, dashed=True)
        src_id = zone.get("nearest_source_id")
        if z_st != "pass" and src_id in by_id:
            sx, sy = to_xy(by_id[src_id]["mount_xyz_m"][0], by_id[src_id]["mount_xyz_m"][1])
            canvas.draw_dashed_line(zx, zy, sx, sy, z_col, dash=4.0, gap=3.0, thickness=1.8)

    # Mounted parts
    occupied: list[tuple[int, int, int, int]] = []
    clamp_r = max(rig["chassis_span_m"] * 1.8, 0.45)
    for p in rig["parts"]:
        pid = p["part_id"]
        st = pstatus.get(pid, "ok")
        scol = _status_color(st)
        pdef = defs["part_defs"].get(p["kind"], {})
        he = pdef.get("half_extents_m", [0.025, 0.025, 0.012])
        xyz = p["mount_xyz_m"]
        reach = math.hypot(xyz[0], xyz[1])
        dx_m, dy_m = (xyz[0] * clamp_r / reach, xyz[1] * clamp_r / reach) if reach > clamp_r else (xyz[0], xyz[1])
        yaw_rad = math.radians(p["mount_rpy_deg"][2])
        cy_r, sy_r = math.cos(yaw_rad), math.sin(yaw_rad)
        corners = []
        for lx, ly in ((-he[0], -he[1]), (he[0], -he[1]), (he[0], he[1]), (-he[0], he[1])):
            wx = dx_m + lx * cy_r - ly * sy_r
            wy = dy_m + lx * sy_r + ly * cy_r
            corners.append(to_xy(wx, wy))
        canvas.fill_poly(corners, _shade_color(scol, 0.85), alpha=255, outline=TEXT_BRIGHT if st == "error" else scol, outline_alpha=255)
        ax, ay = to_xy(dx_m, dy_m)
        if rw >= 260 and (st != "ok" or len(occupied) < 6):
            lbl = f"[!] {pid}" if st == "error" else pid
            _place_callout(canvas, occupied, ax, ay, lbl, scol, rect, prefer_right=(ax >= cx))

    # CoG XY limit circle & offset callout
    budget = rig["budget"]
    o_xy = to_xy(0.0, 0.0)
    lim_px = max(4.0, budget["cog_limit_m"] * px_per_m)
    cog_xy = to_xy(budget["cog_xyz_m"][0], budget["cog_xyz_m"][1])
    cog_err = budget["cog_offset_xy_m"] > budget["cog_limit_m"]
    cog_col = ERROR if cog_err else GOLD
    canvas.draw_circle(o_xy[0], o_xy[1], lim_px, fill=None, outline=cog_col, thickness=1.1, alpha=170, dashed=True)
    canvas.draw_circle(cog_xy[0], cog_xy[1], 5.0, fill=BG_DARK, outline=cog_col, thickness=1.6)
    canvas.draw_line(cog_xy[0] - 7, cog_xy[1], cog_xy[0] + 7, cog_xy[1], cog_col, thickness=1.3)
    canvas.draw_line(cog_xy[0], cog_xy[1] - 7, cog_xy[0], cog_xy[1] + 7, cog_col, thickness=1.3)
    if rw >= 240:
        cog_txt = f"CoG dXY {budget['cog_offset_xy_m'] * 1000:.1f}/{budget['cog_limit_m'] * 1000:.0f} mm"
        canvas.draw_text(rx + 10, ry + 28, cog_txt, color=cog_col, scale=1)

    # Explicit FLU Triad (+X FWD up, +Y LEFT left)
    tx, ty = rx + rw - 32, ry + rh - 24
    canvas.draw_arrow(tx, ty, tx, ty - 22, AXIS_X, thickness=1.6, head=5.5)
    canvas.draw_text(tx - 10, ty - 32, "+X FWD", color=AXIS_X, scale=1)
    canvas.draw_arrow(tx, ty, tx - 22, ty, AXIS_Y, thickness=1.6, head=5.5)
    canvas.draw_text(tx - 44, ty + 4, "+Y L", color=AXIS_Y, scale=1)


# ---------------------------------------------------------------------------
# View 3: XZ Side Elevation Profile ("side")
# (+X Forward RIGHT on screen, +Z Up UP on screen)
# ---------------------------------------------------------------------------

def _render_side_viewport(
    canvas: Canvas,
    rect: tuple[int, int, int, int],
    ctx: dict,
    panel_title: str = "XZ SIDE ELEVATION & CLEARANCE PROFILE",
    with_top_inset: bool = False,
) -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=22)
    canvas.draw_text(rx + 10, ry + 7, panel_title, color=TEXT_BRIGHT, scale=1)

    rig = ctx["rig"]
    cdef = ctx["chassis_def"]
    defs = ctx["definitions"]
    drc = ctx["drc"]
    domain = ctx["domain"]
    pstatus = ctx["part_status"]
    cscale = rig["chassis_span_m"] / max(1e-6, cdef["default_span_m"])
    center, span = _rig_display_bounds(ctx)

    main_w = int(rw * 0.68) if (with_top_inset and rw >= 420) else rw
    px_per_m = min(main_w * 0.74, (rh - 26) * 0.72) / max(0.10, span)
    cx = rx + main_w * 0.48
    cy = ry + 22 + (rh - 22) * 0.56

    def to_xz(x_m: float, z_m: float) -> tuple[float, float]:
        return (cx + (x_m - center[0]) * px_per_m, cy - (z_m - center[2]) * px_per_m)

    # Elevation grid
    g_step = 0.10 if span <= 1.2 else (0.25 if span <= 3.0 else 0.50)
    nx = max(2, min(8, int(math.ceil(span * 0.55 / g_step))))
    for gi in range(-nx, nx + 1):
        col = GRID_MAJOR if gi == 0 else GRID_MINOR
        p0 = to_xz(center[0] + gi * g_step, center[2] - nx * g_step)
        p1 = to_xz(center[0] + gi * g_step, center[2] + nx * g_step)
        if rx + 2 <= p0[0] <= rx + main_w - 2:
            canvas.draw_line(p0[0], max(ry + 23, p0[1]), p1[0], min(ry + rh - 3, p1[1]), col, thickness=1.0)
        q0 = to_xz(center[0] - nx * g_step, center[2] + gi * g_step)
        q1 = to_xz(center[0] + nx * g_step, center[2] + gi * g_step)
        if ry + 23 <= q0[1] <= ry + rh - 3:
            canvas.draw_line(max(rx + 2, q0[0]), q0[1], min(rx + main_w - 2, q1[0]), q1[1], col, thickness=1.0)

    # Domain physical datum planes
    if domain == "ground":
        gz = cdef["bounds_m"][0][2] * cscale
        _, gy = to_xz(0.0, gz)
        if ry + 24 < gy < ry + rh - 4:
            canvas.draw_line(rx + 8, gy, rx + main_w - 8, gy, WARN, thickness=1.6, alpha=210)
            for hx in range(rx + 14, rx + main_w - 14, 14):
                canvas.draw_line(hx, gy, hx - 6, min(ry + rh - 3, gy + 7), TEXT_DIM, thickness=1.0)
            canvas.draw_text(rx + 12, int(gy - 11), f"GROUND CONTACT Z={gz * 1000:.0f}mm", color=WARN, scale=1)
    elif domain in ("surface", "subsurface"):
        wz = 0.0 if domain == "surface" else cdef["bounds_m"][1][2] * cscale + 0.04
        _, wy = to_xz(0.0, wz)
        if ry + 24 < wy < ry + rh - 4:
            canvas.draw_dashed_line(rx + 8, wy, rx + main_w - 8, wy, CYAN, dash=8.0, gap=4.0, thickness=1.6)
            lbl = "WATERLINE Z=0.0m" if domain == "surface" else "SUBMERGED HYDROSTATIC FRAME"
            canvas.draw_text(rx + 12, int(wy - 11), lbl, color=CYAN, scale=1)
    elif domain == "space":
        canvas.draw_text(rx + 12, ry + 28, "ORBITAL BUS STACK & ANTENNA/BAFFLE HEMISPHERE", color=VIOLET, scale=1)

    # Chassis primitives in XZ
    ident_rows = ((1.0, 0.0, 0.0), (0.0, 1.0, 0.0), (0.0, 0.0, 1.0))
    for prim in cdef.get("primitives") or ():
        base_rgb = MATERIAL_RGB.get(prim.get("material", "alu"), (95, 110, 130))
        if prim.get("op") == "rod":
            p0 = to_xz(prim["from_m"][0] * cscale, prim["from_m"][2] * cscale)
            p1 = to_xz(prim["to_m"][0] * cscale, prim["to_m"][2] * cscale)
            canvas.draw_line(p0[0], p0[1], p1[0], p1[1], base_rgb, thickness=max(2.0, prim["radius_m"] * 2.0 * cscale * px_per_m))
        else:
            for verts3d, normal in _collect_primitive_faces(prim, (0.0, 0.0, 0.0), ident_rows, cscale):
                if normal[1] > 0.2:
                    continue
                pts = [to_xz(v[0], v[2]) for v in verts3d]
                canvas.fill_poly(pts, base_rgb, alpha=255, outline=_shade_color(base_rgb, 1.3), outline_alpha=255)

    # Rotor planes & keep-out Z bands
    has_strike = any(v.get("code") == "DRC_ROTOR_STRIKE" for v in drc.get("violations", ()))
    for r in cdef.get("rotors") or ():
        rx_m, rz_m = r["pos_m"][0] * cscale, r["pos_m"][2] * cscale
        rr_m = r["radius_m"] * cscale
        klo, khi = r["keepout_z_m"][0] * cscale, r["keepout_z_m"][1] * cscale
        rcol = ERROR if has_strike else CYAN
        if r["axis"] == "z":
            p_lo = to_xz(rx_m - rr_m, rz_m + khi)
            p_hi = to_xz(rx_m + rr_m, rz_m + klo)
            canvas.fill_rect(int(p_lo[0]), int(p_lo[1]), max(2, int(p_hi[0] - p_lo[0])), max(2, int(p_hi[1] - p_lo[1])), rcol, alpha=32)
            c0, c1 = to_xz(rx_m - rr_m, rz_m), to_xz(rx_m + rr_m, rz_m)
            canvas.draw_line(c0[0], c0[1], c1[0], c1[1], rcol, thickness=2.2)

    # FOV / GNSS sky cones & Star Tracker hemisphere in XZ
    for cone in (drc.get("overlays") or {}).get("fov_cones", ()):
        c_st = cone.get("status", "pass")
        c_col = ERROR if c_st == "fail" else (WARN if c_st == "warn" else CYAN)
        ox, oz = cone["origin_xyz_m"][0], cone["origin_xyz_m"][2]
        ax, _, az = cone["axis_xyz"]
        if math.hypot(ax, az) < 0.2:
            continue
        ang_scr = math.degrees(math.atan2(-az, ax))
        ha = min(72.0, float(cone.get("half_angle_deg", 45.0)))
        vr = min(float(cone.get("range_m", 0.35)), span * 0.36) * px_per_m
        op = to_xz(ox, oz)
        canvas.draw_arc(op[0], op[1], vr, ang_scr - ha, ang_scr + ha, c_col, thickness=1.5, fill_sector=True, sector_alpha=82 if c_st != "pass" else 40)

    # Compass keep-out circles in XZ
    by_id = {p["part_id"]: p for p in rig["parts"]}
    for zone in (drc.get("overlays") or {}).get("magnetic_keepouts", ()):
        z_st = zone.get("status", "pass")
        if z_st == "pass" and zone.get("compass_role") == "internal_fc_mag_backup":
            continue
        z_col = ERROR if z_st == "fail" else (WARN if z_st == "warn" else NOMINAL)
        zp = to_xz(zone["center_xyz_m"][0], zone["center_xyz_m"][2])
        zr = float(zone.get("keepout_radius_m", 0.10)) * px_per_m
        canvas.draw_circle(zp[0], zp[1], zr, fill=z_col if z_st != "pass" else None, fill_alpha=36, outline=z_col, thickness=1.5 if z_st != "pass" else 1.0, alpha=225 if z_st != "pass" else 110, dashed=True)
        src_id = zone.get("nearest_source_id")
        if z_st != "pass" and src_id in by_id:
            sp = to_xz(by_id[src_id]["mount_xyz_m"][0], by_id[src_id]["mount_xyz_m"][2])
            canvas.draw_dashed_line(zp[0], zp[1], sp[0], sp[1], z_col, dash=4.0, gap=3.0, thickness=1.8)

    # Mounted parts in XZ
    occupied: list[tuple[int, int, int, int]] = []
    clamp_r = max(rig["chassis_span_m"] * 1.8, 0.45)
    for p in rig["parts"]:
        pid = p["part_id"]
        st = pstatus.get(pid, "ok")
        scol = _status_color(st)
        pdef = defs["part_defs"].get(p["kind"], {})
        he = pdef.get("half_extents_m", [0.025, 0.025, 0.012])
        xyz = p["mount_xyz_m"]
        reach = math.hypot(xyz[0], xyz[2])
        dx_m, dz_m = (xyz[0] * clamp_r / reach, xyz[2] * clamp_r / reach) if reach > clamp_r else (xyz[0], xyz[2])
        pitch_rad = math.radians(-p["mount_rpy_deg"][1])
        cp_r, sp_r = math.cos(pitch_rad), math.sin(pitch_rad)
        corners = []
        for lx, lz in ((-he[0], -he[2]), (he[0], -he[2]), (he[0], he[2]), (-he[0], he[2])):
            wx = dx_m + lx * cp_r + lz * sp_r
            wz = dz_m - lx * sp_r + lz * cp_r
            corners.append(to_xz(wx, wz))
        canvas.fill_poly(corners, _shade_color(scol, 0.85), alpha=255, outline=TEXT_BRIGHT if st == "error" else scol, outline_alpha=255)
        ax, az_s = to_xz(dx_m, dz_m)
        if st != "ok" or len(occupied) < 5:
            lbl = f"[!] {pid}" if st == "error" else pid
            _place_callout(canvas, occupied, ax, az_s, lbl, scol, (rx, ry, main_w, rh), prefer_right=(ax >= cx))

    # CoG and (for USV/UUV) CB-vs-CG Metacentric Vector
    budget = rig["budget"]
    cog = budget["cog_xyz_m"]
    cog_p = to_xz(cog[0], cog[2])
    if domain in ("surface", "subsurface"):
        cb_xyz, _ = buoyancy_center(ctx["norm_rig"], cdef, defs)
        cb_p = to_xz(cb_xyz[0], cb_xyz[2])
        dz_mm = (cb_xyz[2] - cog[2]) * 1000.0
        m_col = ERROR if dz_mm < 0 else (WARN if dz_mm < 10.0 else CYAN)
        canvas.draw_arrow(cb_p[0], cb_p[1], cb_p[0], cb_p[1] - 24, m_col, thickness=1.8, head=6.5)
        canvas.draw_arrow(cog_p[0], cog_p[1], cog_p[0], cog_p[1] + 22, GOLD, thickness=1.8, head=6.5)
        canvas.draw_text(rx + 12, ry + 42, f"CB-CG dZ = {dz_mm:+.1f} mm ({'INVERTED' if dz_mm < 0 else 'STABLE'})", color=m_col, scale=1)
    elif domain == "space":
        sun_v = _sun_vector(ctx)
        if sun_v is not None:
            sp0 = to_xz(center[0] + sun_v[0] * span * 0.34, center[2] + sun_v[2] * span * 0.34)
            sp1 = to_xz(center[0] + sun_v[0] * span * 0.16, center[2] + sun_v[2] * span * 0.16)
            canvas.draw_arrow(sp0[0], sp0[1], sp1[0], sp1[1], GOLD, thickness=2.0, head=7.0)
            canvas.draw_text(int(sp0[0] + 5), int(sp0[1] - 5), "SUN", color=GOLD, scale=1)

    canvas.draw_circle(cog_p[0], cog_p[1], 5.5, fill=BG_DARK, outline=GOLD, thickness=1.6)
    canvas.draw_line(cog_p[0] - 7, cog_p[1], cog_p[0] + 7, cog_p[1], GOLD, thickness=1.3)
    canvas.draw_line(cog_p[0], cog_p[1] - 7, cog_p[0], cog_p[1] + 7, GOLD, thickness=1.3)

    # XZ Triad (+X FWD right, +Z UP up)
    tx, ty = rx + main_w - 52, ry + rh - 18
    canvas.draw_arrow(tx, ty, tx + 24, ty, AXIS_X, thickness=1.6, head=5.5)
    canvas.draw_text(tx + 27, ty - 3, "+X", color=AXIS_X, scale=1)
    canvas.draw_arrow(tx, ty, tx, ty - 24, AXIS_Z, thickness=1.6, head=5.5)
    canvas.draw_text(tx - 6, ty - 34, "+Z", color=AXIS_Z, scale=1)

    # Optional Mini XY Top Inset on the right
    if with_top_inset and main_w < rw:
        inset_rect = (rx + main_w + 6, ry + 28, rw - main_w - 12, rh - 34)
        _render_top_viewport(canvas, inset_rect, ctx, panel_title="XY TOP INSET")


# ---------------------------------------------------------------------------
# Telemetry Extraction & Waveform / Trajectory Plotters
# ---------------------------------------------------------------------------

def _wrap_deg(deg: float) -> float:
    return (deg + 180.0) % 360.0 - 180.0


def _extract_telemetry_series(ctx: dict) -> dict:
    """Extract unified time-series traces from `sitl_card['telemetry_trace']` or `run['frames']`."""
    sitl = ctx["sitl"] or {}
    frames = ctx["frames"]
    trace = sitl.get("telemetry_trace")

    t_s: list[float] = []
    roll_deg: list[float] = []
    pitch_deg: list[float] = []
    yaw_err_deg: list[float] = []
    pos_err_m: list[float] = []
    uncert_m: list[float] = []
    energy_label = ""
    energy_vals: list[float] = []
    sat_vals: list[float] = []

    if isinstance(trace, dict) and isinstance(trace.get("t_s"), list) and len(trace["t_s"]) >= 2:
        t_s = [float(v) for v in trace["t_s"]]
        n = len(t_s)
        roll_deg = [float(v) for v in (trace.get("roll_deg") or [0.0] * n)][:n]
        pitch_deg = [float(v) for v in (trace.get("pitch_deg") or [0.0] * n)][:n]
        if isinstance(trace.get("yaw_err_deg"), list):
            yaw_err_deg = [float(v) for v in trace["yaw_err_deg"]][:n]
        elif isinstance(trace.get("heading_error_deg"), list):
            yaw_err_deg = [float(v) for v in trace["heading_error_deg"]][:n]
        elif isinstance(trace.get("yaw_deg"), list) and isinstance(trace.get("yaw_ref_deg"), list):
            yaw_err_deg = [
                _wrap_deg(float(y) - float(yr))
                for y, yr in zip(trace["yaw_deg"], trace["yaw_ref_deg"])
            ][:n]
        elif isinstance(trace.get("yaw_deg"), list):
            y0 = float(trace["yaw_deg"][0]) if trace["yaw_deg"] else 0.0
            yaw_err_deg = [_wrap_deg(float(v) - y0) for v in trace["yaw_deg"]][:n]
        else:
            yaw_err_deg = [0.0] * n
        if isinstance(trace.get("pos_err_m"), list):
            pos_err_m = [float(v) for v in trace["pos_err_m"]][:n]
        elif isinstance(trace.get("tracking_error_m"), list):
            pos_err_m = [float(v) for v in trace["tracking_error_m"]][:n]
        for key, lbl in (
            ("rw_momentum_pct", "RW Mom %"),
            ("wheel_momentum_pct", "RW Mom %"),
            ("soc_pct", "SOC %"),
            ("battery_soc_pct", "SOC %"),
            ("voltage_v", "Vbat V"),
            ("vbat_v", "Vbat V"),
        ):
            if isinstance(trace.get(key), list) and len(trace[key]) >= 2:
                energy_label = lbl
                energy_vals = [float(v) for v in trace[key]][:n]
                break
        for key in ("motor_saturation_pct", "actuator_saturation_pct", "saturation_pct", "motor_max_pct", "throttle_pct"):
            if isinstance(trace.get(key), list) and len(trace[key]) >= 2:
                sat_vals = [float(v) for v in trace[key]][:n]
                break
    elif isinstance(trace, list) and len(trace) >= 2 and isinstance(trace[0], dict):
        for row in trace:
            t_s.append(float(row.get("t_s", len(t_s) * 0.1)))
            rpy = row.get("rpy_deg") or row.get("real_rpy_deg") or [row.get("roll_deg", 0.0), row.get("pitch_deg", 0.0), row.get("yaw_deg", 0.0)]
            roll_deg.append(float(row.get("roll_deg", rpy[0])))
            pitch_deg.append(float(row.get("pitch_deg", rpy[1])))
            yaw_err_deg.append(float(row.get("yaw_err_deg", row.get("heading_error_deg", 0.0))))
            if "pos_err_m" in row or "tracking_error_m" in row:
                pos_err_m.append(float(row.get("pos_err_m", row.get("tracking_error_m", 0.0))))
            if "rw_momentum_pct" in row:
                energy_label = "RW Mom %"
                energy_vals.append(float(row["rw_momentum_pct"]))
            elif "soc_pct" in row:
                energy_label = "SOC %"
                energy_vals.append(float(row["soc_pct"]))
            elif "voltage_v" in row or "vbat_v" in row:
                energy_label = "Vbat V"
                energy_vals.append(float(row.get("voltage_v", row.get("vbat_v", 0.0))))
            for sk in ("motor_saturation_pct", "actuator_saturation_pct", "saturation_pct", "throttle_pct"):
                if sk in row:
                    sat_vals.append(float(row[sk]))
                    break

    # Fall back or backfill missing channels directly from Studio `run['frames']`.
    if len(t_s) < 2 and len(frames) >= 2:
        has_sec = bool(((ctx["run"] or {}).get("comparison") or {}).get("has_secondary", True))
        for f in frames:
            t_s.append(float(f["t_s"]))
            rr = f.get("real_rpy_deg") or [0.0, 0.0, 0.0]
            gr = f.get("ghost_rpy_deg") or rr
            roll_deg.append(float(rr[0]))
            pitch_deg.append(float(rr[1]))
            yaw_err_deg.append(_wrap_deg(float(rr[2]) - float(gr[2])) if has_sec else float(rr[2]) * 0.25)
            rx_m = f.get("real_xyz_m") or [0.0, 0.0, 0.0]
            gx_m = f.get("ghost_xyz_m") or rx_m
            pos_err_m.append(math.dist(rx_m, gx_m) if has_sec else abs(float(rx_m[2])))
            uncert_m.append(float(f.get("uncertainty_m", 0.0)))
    elif len(pos_err_m) < len(t_s) and len(frames) >= 2:
        pos_err_m = [math.dist(f["real_xyz_m"], f.get("ghost_xyz_m") or f["real_xyz_m"]) for f in frames]

    blocked_spans: list[tuple[float, float]] = []
    if len(frames) >= 2:
        in_blk = False
        b_start = 0.0
        for f in frames:
            blk = bool(f.get("guard_blocked")) or f.get("signal_state") in ("silent", "degraded")
            if blk and not in_blk:
                in_blk = True
                b_start = float(f["t_s"])
            elif not blk and in_blk:
                in_blk = False
                blocked_spans.append((b_start, float(f["t_s"])))
        if in_blk:
            blocked_spans.append((b_start, float(frames[-1]["t_s"])))

    return {
        "t_s": t_s,
        "roll_deg": roll_deg,
        "pitch_deg": pitch_deg,
        "yaw_err_deg": yaw_err_deg,
        "pos_err_m": pos_err_m,
        "uncert_m": uncert_m,
        "energy_label": energy_label,
        "energy_vals": energy_vals,
        "sat_vals": sat_vals,
        "blocked_spans": blocked_spans,
    }


def _downsample_xy(ts: list[float], ys: list[float], max_pts: int = 220) -> list[tuple[float, float]]:
    n = min(len(ts), len(ys))
    if n <= 0:
        return []
    if n <= max_pts:
        return [(ts[i], ys[i]) for i in range(n)]
    step = (n - 1) / (max_pts - 1)
    out = []
    for k in range(max_pts):
        idx = min(n - 1, int(round(k * step)))
        out.append((ts[idx], ys[idx]))
    return out


def _render_trajectory_panel(canvas: Canvas, rect: tuple[int, int, int, int], ctx: dict, panel_title: str = "TRAJECTORY vs MISSION REFERENCE & SAFETY CAGE") -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=22)
    canvas.draw_text(rx + 10, ry + 7, panel_title, color=TEXT_BRIGHT, scale=1)

    frames = ctx["frames"]
    cage = ctx["rig"]["safety_cage"]
    cbounds = cage["bounds_m"]
    x_lo, x_hi = float(cbounds["x"][0]), float(cbounds["x"][1])
    y_lo, y_hi = float(cbounds["y"][0]), float(cbounds["y"][1])

    all_x = [x_lo, x_hi]
    all_y = [y_lo, y_hi]
    for f in frames:
        for k in ("real_xyz_m", "ghost_xyz_m"):
            pt = f.get(k)
            if pt:
                all_x.append(float(pt[0]))
                all_y.append(float(pt[1]))
    for cf in ctx["compare_frames"]:
        pt = cf.get("real_xyz_m")
        if pt:
            all_x.append(float(pt[0]))
            all_y.append(float(pt[1]))

    min_x, max_x = min(all_x), max(all_x)
    min_y, max_y = min(all_y), max(all_y)
    pad_x = max(1.0, (max_x - min_x) * 0.12)
    pad_y = max(1.0, (max_y - min_y) * 0.12)
    min_x -= pad_x
    max_x += pad_x
    min_y -= pad_y
    max_y += pad_y

    plot_x = rx + 36
    plot_y = ry + 30
    plot_w = max(40, rw - 52)
    plot_h = max(40, rh - 62)
    scale = min(plot_w / max(1e-3, max_x - min_x), plot_h / max(1e-3, max_y - min_y))
    mid_x = (min_x + max_x) * 0.5
    mid_y = (min_y + max_y) * 0.5
    pcx = plot_x + plot_w * 0.5
    pcy = plot_y + plot_h * 0.5

    def to_px(xm: float, ym: float) -> tuple[float, float]:
        return (pcx + (xm - mid_x) * scale, pcy - (ym - mid_y) * scale)

    # Subtle plot grid
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gx = int(plot_x + plot_w * frac)
        gy = int(plot_y + plot_h * frac)
        canvas.draw_line(gx, plot_y, gx, plot_y + plot_h, GRID_MINOR, thickness=1.0)
        canvas.draw_line(plot_x, gy, plot_x + plot_w, gy, GRID_MINOR, thickness=1.0)

    # Safety Cage dashed boundary box
    c0 = to_px(x_lo, y_hi)
    c1 = to_px(x_hi, y_lo)
    cage_pts = [(c0[0], c0[1]), (c1[0], c0[1]), (c1[0], c1[1]), (c0[0], c1[1]), (c0[0], c0[1])]
    has_breach = any(f.get("guard_blocked") for f in frames) or any(e.get("kind") == "SAFETY_CAGE_BLOCK" for e in ctx["events"])
    cage_col = ERROR if has_breach else WARN
    canvas.draw_dashed_polyline(cage_pts, cage_col, dash=6.0, gap=4.0, thickness=1.4, alpha=210)
    canvas.draw_text(int(c0[0] + 4), int(c0[1] + 4), "SAFETY CAGE", color=cage_col, scale=1)

    if len(frames) < 2:
        o_px = to_px(0.0, 0.0)
        canvas.draw_circle(o_px[0], o_px[1], 6.0, fill=CYAN, outline=TEXT_BRIGHT, thickness=1.5)
        canvas.draw_text(int(pcx), int(pcy + 16), "STATIC RIG (NO FLIGHT FRAMES)", color=TEXT_MUTED, scale=1, align="center")
        return

    # Optional baseline compare ghost track
    if len(ctx["compare_frames"]) >= 2:
        step_c = max(1, len(ctx["compare_frames"]) // 160)
        c_pts = [to_px(f["real_xyz_m"][0], f["real_xyz_m"][1]) for f in ctx["compare_frames"][::step_c]]
        canvas.draw_dashed_polyline(c_pts, TEXT_DIM, dash=4.0, gap=4.0, thickness=1.4, alpha=190)

    # Mission Reference track (dashed cyan)
    has_sec = bool(((ctx["run"] or {}).get("comparison") or {}).get("has_secondary", True))
    step_f = max(1, len(frames) // 110)
    sampled = frames[::step_f]
    if sampled[-1] is not frames[-1]:
        sampled.append(frames[-1])
    if has_sec:
        ref_pts = [to_px(f["ghost_xyz_m"][0], f["ghost_xyz_m"][1]) for f in sampled]
        canvas.draw_dashed_polyline(ref_pts, CYAN, dash=5.0, gap=3.5, thickness=1.5, alpha=225)

    # Actual / SITL Truth track color-coded by tracking health & cage blocks
    tol = float(cage.get("max_divergence_m", 2.5)) * 0.5
    for i in range(len(sampled) - 1):
        fa, fb = sampled[i], sampled[i + 1]
        pa = to_px(fa["real_xyz_m"][0], fa["real_xyz_m"][1])
        pb = to_px(fb["real_xyz_m"][0], fb["real_xyz_m"][1])
        err = math.dist(fb["real_xyz_m"], fb.get("ghost_xyz_m") or fb["real_xyz_m"]) if has_sec else 0.0
        if fb.get("guard_blocked") or err > tol * 2.0:
            seg_col = ERROR
        elif fb.get("signal_state") != "ok" or err > tol:
            seg_col = WARN
        else:
            seg_col = NOMINAL
        canvas.draw_line(pa[0], pa[1], pb[0], pb[1], seg_col, thickness=2.2, alpha=245)

    # Start & End markers
    p_start = to_px(frames[0]["real_xyz_m"][0], frames[0]["real_xyz_m"][1])
    p_end = to_px(frames[-1]["real_xyz_m"][0], frames[-1]["real_xyz_m"][1])
    canvas.draw_circle(p_start[0], p_start[1], 4.5, fill=CYAN, outline=TEXT_BRIGHT, thickness=1.2)
    canvas.draw_circle(p_end[0], p_end[1], 4.5, fill=ERROR if has_breach else NOMINAL, outline=TEXT_BRIGHT, thickness=1.2)

    # Event markers on trajectory
    shown_ev = 0
    for ev in ctx["events"]:
        xyz = ev.get("xyz_m")
        if not xyz or shown_ev >= 6:
            continue
        ep = to_px(float(xyz[0]), float(xyz[1]))
        ecol = ERROR if ev.get("severity") == "error" else WARN
        canvas.draw_circle(ep[0], ep[1], 5.5, fill=ecol, outline=TEXT_BRIGHT, thickness=1.2)
        short = str(ev.get("kind", "EV")).replace("COMPASS_INTERFERENCE", "MAG").replace("SAFETY_CAGE_BLOCK", "CAGE").replace("GNSS_GLITCH", "GNSS").replace("VIBRATION_CLIPPING", "VIBE").replace("SENSOR_BLIND_ZONE", "BLIND")[:6]
        canvas.draw_text(int(ep[0] + 7), int(ep[1] - 4), short, color=ecol, scale=1)
        shown_ev += 1

    # Legend footer
    ly = ry + rh - 16
    lx = rx + 12
    canvas.draw_dashed_line(lx, ly + 3, lx + 16, ly + 3, CYAN, dash=4, gap=2, thickness=1.5)
    canvas.draw_text(lx + 20, ly, "REF", color=CYAN, scale=1)
    lx += 52
    canvas.draw_line(lx, ly + 3, lx + 16, ly + 3, NOMINAL, thickness=2.2)
    canvas.draw_text(lx + 20, ly, "NOMINAL", color=NOMINAL, scale=1)
    lx += 76
    canvas.draw_line(lx, ly + 3, lx + 16, ly + 3, ERROR, thickness=2.2)
    canvas.draw_text(lx + 20, ly, "DIVERGED/BREACH", color=ERROR, scale=1)
    if ctx["compare_frames"]:
        lx += 120
        canvas.draw_dashed_line(lx, ly + 3, lx + 14, ly + 3, TEXT_DIM, dash=3, gap=3, thickness=1.4)
        canvas.draw_text(lx + 18, ly, "BASELINE", color=TEXT_DIM, scale=1)


def _render_waveform_box(
    canvas: Canvas,
    rect: tuple[int, int, int, int],
    title: str,
    ts: list[float],
    series: list[tuple[str, list[float], tuple[int, int, int]]],
    *,
    limit_abs: float | None = None,
    blocked_spans: list[tuple[float, float]] | None = None,
    y_unit: str = "",
    zero_centered: bool = False,
) -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=20)
    canvas.draw_text(rx + 10, ry + 6, title, color=TEXT_BRIGHT, scale=1)

    if len(ts) < 2 or not any(len(vals) >= 2 for _, vals, _ in series):
        canvas.draw_text(rx + rw // 2, ry + rh // 2, "NO TIME-SERIES SAMPLES", color=TEXT_MUTED, scale=1, align="center")
        return

    # Legend in header right
    leg_x = rx + rw - 10
    for name, _, col in reversed(series):
        tw = text_width(name, 1)
        leg_x -= tw
        canvas.draw_text(leg_x, ry + 6, name, color=col, scale=1)
        canvas.draw_line(leg_x - 14, ry + 9, leg_x - 4, ry + 9, col, thickness=2.0)
        leg_x -= 22

    px0 = rx + 44
    py0 = ry + 26
    pw = max(40, rw - 56)
    ph = max(30, rh - 44)
    t_min, t_max = ts[0], max(ts[-1], ts[0] + 1e-3)

    vals_all = [v for _, vals, _ in series for v in vals if math.isfinite(v)]
    if not vals_all:
        vals_all = [0.0, 1.0]
    vmin, vmax = min(vals_all), max(vals_all)
    if zero_centered:
        peak = max(abs(vmin), abs(vmax), 5.0)
        if limit_abs is not None and peak > limit_abs * 0.65:
            peak = max(peak, limit_abs * 1.12)
        vmin, vmax = -peak, peak
    else:
        vmin = min(0.0, vmin)
        vmax = max(vmin + 0.5, vmax * 1.12)

    def map_pt(t_val: float, y_val: float) -> tuple[float, float]:
        u = (t_val - t_min) / (t_max - t_min)
        v = (y_val - vmin) / max(1e-6, vmax - vmin)
        return (px0 + max(0.0, min(1.0, u)) * pw, py0 + (1.0 - max(0.0, min(1.0, v))) * ph)

    # Blocked / degraded timeline shading
    for bs, be in blocked_spans or ():
        sx0, _ = map_pt(bs, 0.0)
        sx1, _ = map_pt(be, 0.0)
        canvas.fill_rect(int(sx0), py0, max(2, int(sx1 - sx0)), ph, ERROR, alpha=34)

    # Grid lines & Y axis labels
    for frac in (0.0, 0.5, 1.0):
        gy = int(py0 + ph * (1.0 - frac))
        canvas.draw_line(px0, gy, px0 + pw, gy, GRID_MAJOR if frac == 0.5 and zero_centered else GRID_MINOR, thickness=1.0)
        y_val = vmin + (vmax - vmin) * frac
        canvas.draw_text(px0 - 4, gy - 3, f"{y_val:.1f}{y_unit}", color=TEXT_DIM, scale=1, align="right")
    for frac in (0.0, 0.25, 0.5, 0.75, 1.0):
        gx = int(px0 + pw * frac)
        canvas.draw_line(gx, py0, gx, py0 + ph, GRID_MINOR, thickness=1.0)
    canvas.draw_text(px0, py0 + ph + 5, f"{t_min:.0f}s", color=TEXT_DIM, scale=1)
    canvas.draw_text(px0 + pw, py0 + ph + 5, f"{t_max:.1f}s", color=TEXT_DIM, scale=1, align="right")

    # Optional tilt/safety limit lines
    if limit_abs is not None:
        for lv in (limit_abs, -limit_abs) if zero_centered else (limit_abs,):
            if vmin <= lv <= vmax:
                _, ly = map_pt(t_min, lv)
                canvas.draw_dashed_line(px0, ly, px0 + pw, ly, ERROR, dash=4.0, gap=3.0, thickness=1.2, alpha=210)

    # Plot traces
    for _, vals, col in series:
        pts_tv = _downsample_xy(ts, vals, max_pts=min(140, max(50, pw // 3)))
        pts_px = [map_pt(tv[0], tv[1]) for tv in pts_tv]
        canvas.draw_polyline(pts_px, col, thickness=1.6, alpha=245)


def _render_static_drc_bars(canvas: Canvas, rect: tuple[int, int, int, int], ctx: dict) -> None:
    """When rig is static (no multi-frame trajectory), Q3 renders the 6-Rule DRC & Physical Margin Bar Chart."""
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=22)
    canvas.draw_text(rx + 10, ry + 7, "6-RULE DRC & PHYSICAL REGIME SCORECARD", color=TEXT_BRIGHT, scale=1)

    rules = ctx["drc"].get("rules") or ()
    y_cur = ry + 32
    row_h = max(24, min(46, (rh - 42) // max(1, len(rules))))
    bar_x = rx + 188
    bar_w = max(60, rw - 266)
    for r in rules:
        st = r.get("status", "pass")
        col = ERROR if st == "fail" else (WARN if st == "warn" else NOMINAL)
        frac = 0.22 if st == "fail" else (0.62 if st == "warn" else 1.0)
        lbl = str(r.get("label", r.get("rule_id", "Rule")))
        canvas.draw_text(rx + 12, y_cur + 4, lbl, color=TEXT_BRIGHT, scale=1, max_width=170)
        canvas.draw_panel(bar_x, y_cur + 1, bar_w, 13, fill=BG_DARK, border=PANEL_BORDER, radius=3)
        canvas.fill_rect(bar_x + 1, y_cur + 2, max(4, int((bar_w - 2) * frac)), 11, col, alpha=220)
        canvas.draw_badge(bar_x + bar_w + 8, y_cur, st.upper(), TEXT_BRIGHT, col, scale=1, pad_x=5, pad_y=3)
        y_cur += row_h


def _render_metrics_and_violations_card(canvas: Canvas, rect: tuple[int, int, int, int], ctx: dict) -> None:
    rx, ry, rw, rh = rect
    canvas.draw_panel(rx, ry, rw, rh, fill=PANEL_BG, border=PANEL_BORDER, radius=6, header_h=20)
    canvas.draw_text(rx + 10, ry + 6, "DIAGNOSTIC READOUT & TOP VIOLATIONS", color=TEXT_BRIGHT, scale=1)

    rig = ctx["rig"]
    budget = rig["budget"]
    drc = ctx["drc"]
    sitl = ctx["sitl"] or {}
    metrics = sitl.get("metrics") or {}
    run_sum = (ctx["run"] or {}).get("summary") or {}

    twr = budget.get("thrust_to_weight")
    twr_s = f"{twr:.2f}x" if isinstance(twr, (int, float)) else "N/A"
    rms_s = f"{metrics['rms_position_error_m']:.2f} m" if "rms_position_error_m" in metrics else (
        f"{run_sum['mean_divergence_m']:.2f} m" if "mean_divergence_m" in run_sum else "static"
    )
    att_s = f"{metrics['max_attitude_error_deg']:.1f}°" if "max_attitude_error_deg" in metrics else "-"
    sat_s = f"{metrics['motor_saturation_pct']:.1f}%" if "motor_saturation_pct" in metrics else (
        f"{budget.get('estimated_ endurance_min', budget.get('estimated_endurance_min', 0.0) or 0.0):.1f}m"
    )

    kv = [
        ("MASS", f"{budget['total_mass_g']:.0f} g"),
        ("TWR", twr_s),
        ("CoG dXY", f"{budget['cog_offset_xy_m'] * 1000:.1f}/{budget['cog_limit_m'] * 1000:.0f}mm"),
        ("RMS ERR", rms_s),
        ("MAX ATT", att_s),
        ("SAT/END", sat_s),
    ]
    cols = 3
    cw = max(70, (rw - 20) // cols)
    for idx, (k, v) in enumerate(kv):
        cx = rx + 10 + (idx % cols) * cw
        cy = ry + 26 + (idx // cols) * 18
        canvas.draw_text(cx, cy, f"{k}:", color=TEXT_DIM, scale=1)
        canvas.draw_text(cx + text_width(k, 1) + 8, cy, v, color=TEXT_BRIGHT, scale=1)

    vy = ry + 64
    viols = list(drc.get("violations") or ())
    if not viols:
        canvas.draw_badge(rx + 10, vy + 2, "0 DRC VIOLATIONS - GEOMETRY & WIRING NOMINAL", TEXT_BRIGHT, NOMINAL, scale=1, pad_x=6, pad_y=4)
    else:
        max_rows = max(1, (ry + rh - vy - 6) // 15)
        for v in viols[:max_rows]:
            vcol = ERROR if v.get("severity") == "error" else WARN
            pid = v.get("part_id") or "rig"
            line = f"[{v.get('code', 'DRC')}] {pid}: {v.get('title', '')}"
            canvas.fill_rect(rx + 10, vy + 1, 4, 10, vcol)
            canvas.draw_text(rx + 18, vy + 2, line, color=vcol, scale=1, max_width=rw - 28)
            vy += 15


# ---------------------------------------------------------------------------
# View 4 & 5: Trajectory Compare & 4-Quadrant Diagnostic Display
# ---------------------------------------------------------------------------

def _render_header_bar(canvas: Canvas, ctx: dict, title: str | None) -> None:
    w = canvas.width
    rig = ctx["rig"]
    drc = ctx["drc"]
    sitl = ctx["sitl"]
    run = ctx["run"]
    canvas.draw_panel(8, 6, w - 16, 44, fill=PANEL_HDR, border=PANEL_BORDER, radius=6)

    disp_title = title or (run["title"] if run else rig["name"])
    if PRIVATE.search(disp_title):
        disp_title = f"{rig['chassis']} diagnostic snapshot"
    canvas.draw_text(18, 13, disp_title, color=TEXT_BRIGHT, scale=2, max_width=max(140, w - 580))

    rev = rig.get("revision_num", 1)
    sub = f"RIG {rig['rig_id'][:18]} · CHASSIS {rig['chassis'].upper()} · SPAN {rig['chassis_span_m']:.2f}m"
    canvas.draw_text(18, 34, sub, color=TEXT_MUTED, scale=1, max_width=max(140, w - 580))

    # Right-side diagnostic pills
    bx = w - 18
    if sitl is not None:
        fidelity = str(sitl.get("physics_fidelity") or "SITL-COUPLED")[:18].upper()
        score_val = float(sitl.get("score_0_100", 0.0))
        sitl_ok = bool(sitl.get("passed"))
        sc_col = NOMINAL if sitl_ok else (WARN if score_val >= 60.0 else ERROR)
        sc_txt = f"SCORE {score_val:.1f}/100"
        bw = text_width(sc_txt, 1) + 14
        bx -= bw
        canvas.draw_badge(bx, 15, sc_txt, TEXT_BRIGHT, sc_col, scale=1, pad_x=7, pad_y=4)
        bx -= 6
        st_txt = "SITL PASS" if sitl_ok else "SITL FAIL"
        bw = text_width(st_txt, 1) + 14
        bx -= bw
        canvas.draw_badge(bx, 15, st_txt, TEXT_BRIGHT, NOMINAL if sitl_ok else ERROR, scale=1, pad_x=7, pad_y=4)
        bx -= 6
    elif run is not None and len(ctx["frames"]) > 1:
        fidelity = "LOG-REPLAY"
        verdict = str(run.get("verdict") or "REPLAY")
        vcol = NOMINAL if verdict == "NOMINAL" else (WARN if verdict == "WARN" else ERROR)
        bw = text_width(verdict, 1) + 14
        bx -= bw
        canvas.draw_badge(bx, 15, verdict, TEXT_BRIGHT, vcol, scale=1, pad_x=7, pad_y=4)
        bx -= 6
    else:
        fidelity = "STATIC-DRC"

    drc_ok = bool(drc.get("passed"))
    err_n = drc["summary"]["error_count"]
    warn_n = drc["summary"]["warn_count"]
    drc_txt = f"DRC PASS ({warn_n}W)" if drc_ok else f"DRC FAIL ({err_n}E/{warn_n}W)"
    bw = text_width(drc_txt, 1) + 14
    bx -= bw
    canvas.draw_badge(bx, 15, drc_txt, TEXT_BRIGHT, NOMINAL if drc_ok else ERROR, scale=1, pad_x=7, pad_y=4)
    bx -= 6

    fid_bw = text_width(fidelity, 1) + 12
    bx -= fid_bw
    canvas.draw_badge(bx, 15, fidelity, CYAN, BG_DARK, border=CYAN, scale=1, pad_x=6, pad_y=4)
    bx -= 6

    rev_txt = f"{ctx['domain_badge']} · REV {rev}"
    rev_bw = text_width(rev_txt, 1) + 12
    bx -= rev_bw
    canvas.draw_badge(bx, 15, rev_txt, GOLD, BG_DARK, border=GOLD, scale=1, pad_x=6, pad_y=4)


def _render_trajectory_compare_view(canvas: Canvas, ctx: dict, title: str | None) -> None:
    _render_header_bar(canvas, ctx, title)
    w, h = canvas.width, canvas.height
    top_y = 56
    avail_h = h - top_y - 8
    left_w = (w - 24) // 2
    right_w = w - 24 - left_w

    _render_trajectory_panel(canvas, (8, top_y, left_w, avail_h), ctx)

    ts_data = _extract_telemetry_series(ctx)
    rx = 16 + left_w
    h_a = (avail_h - 8) // 2
    h_b = avail_h - 8 - h_a
    tilt_lim = float(ctx["rig"]["safety_cage"].get("max_tilt_deg", 35.0))
    _render_waveform_box(
        canvas,
        (rx, top_y, right_w, h_a),
        "ATTITUDE TRACKING & OSCILLATION (DEG)",
        ts_data["t_s"],
        [
            ("Roll", ts_data["roll_deg"], CYAN),
            ("Pitch", ts_data["pitch_deg"], VIOLET),
            ("YawErr", ts_data["yaw_err_deg"], WARN),
        ],
        limit_abs=tilt_lim,
        blocked_spans=ts_data["blocked_spans"],
        y_unit="°",
        zero_centered=True,
    )

    plot_b_series: list[tuple[str, list[float], tuple[int, int, int]]] = []
    if ts_data["pos_err_m"]:
        has_breach_err = max(ts_data["pos_err_m"], default=0.0) > float(ctx["rig"]["safety_cage"].get("max_divergence_m", 2.5))
        plot_b_series.append(("PosErr(m)", ts_data["pos_err_m"], ERROR if has_breach_err else NOMINAL))
    if ts_data["uncert_m"] and max(ts_data["uncert_m"], default=0.0) > 0.01:
        plot_b_series.append(("Sigma(m)", ts_data["uncert_m"], CYAN))
    if ts_data["sat_vals"]:
        plot_b_series.append(("Sat(%)", ts_data["sat_vals"], WARN))
    if ts_data["energy_vals"]:
        plot_b_series.append((ts_data["energy_label"], ts_data["energy_vals"], GOLD))

    _render_waveform_box(
        canvas,
        (rx, top_y + h_a + 8, right_w, h_b),
        "TRACKING ERROR / SATURATION / ENERGY TRACE",
        ts_data["t_s"],
        plot_b_series,
        limit_abs=float(ctx["rig"]["safety_cage"].get("max_divergence_m", 2.5)) if not ts_data["energy_vals"] else None,
        blocked_spans=ts_data["blocked_spans"],
        zero_centered=False,
    )


def _render_quad_panel_view(canvas: Canvas, ctx: dict, title: str | None) -> None:
    _render_header_bar(canvas, ctx, title)
    w, h = canvas.width, canvas.height
    top_y = 56
    avail_h = h - top_y - 8
    q_w1 = (w - 24) // 2
    q_w2 = w - 24 - q_w1
    q_h1 = (avail_h - 8) // 2
    q_h2 = avail_h - 8 - q_h1
    rx2 = 16 + q_w1
    ry2 = top_y + q_h1 + 8

    # Quadrant 1 (Top-Left): 3D Isometric Rig & DRC Overlays
    _render_iso_viewport(canvas, (8, top_y, q_w1, q_h1), ctx)

    has_flight = len(ctx["frames"]) > 1
    # Quadrant 2 (Top-Right): Trajectory & Safety Cage when flight frames exist, else XZ Side + XY Top Inset
    if has_flight:
        _render_trajectory_panel(canvas, (rx2, top_y, q_w2, q_h1), ctx)
    else:
        _render_side_viewport(canvas, (rx2, top_y, q_w2, q_h1), ctx, with_top_inset=True)

    # Quadrant 3 (Bottom-Left): Attitude & Oscillation Waveform when flight frames exist, else 6-Rule DRC bar chart
    ts_data = _extract_telemetry_series(ctx)
    if has_flight and len(ts_data["t_s"]) >= 2:
        tilt_lim = float(ctx["rig"]["safety_cage"].get("max_tilt_deg", 35.0))
        _render_waveform_box(
            canvas,
            (8, ry2, q_w1, q_h2),
            "ATTITUDE (ROLL / PITCH / YAW ERR) & OSCILLATION",
            ts_data["t_s"],
            [
                ("Roll", ts_data["roll_deg"], CYAN),
                ("Pitch", ts_data["pitch_deg"], VIOLET),
                ("YawErr", ts_data["yaw_err_deg"], WARN),
            ],
            limit_abs=tilt_lim,
            blocked_spans=ts_data["blocked_spans"],
            y_unit="°",
            zero_centered=True,
        )
    else:
        _render_static_drc_bars(canvas, (8, ry2, q_w1, q_h2), ctx)

    # Quadrant 4 (Bottom-Right): Tracking/Saturation/Energy Trace + Top Violation & Metric Readout Card
    if has_flight and len(ts_data["t_s"]) >= 2 and q_h2 >= 210:
        wave_h = int(q_h2 * 0.54)
        card_h = q_h2 - wave_h - 6
        plot_b_series: list[tuple[str, list[float], tuple[int, int, int]]] = []
        if ts_data["pos_err_m"]:
            breach = max(ts_data["pos_err_m"], default=0.0) > float(ctx["rig"]["safety_cage"].get("max_divergence_m", 2.5))
            plot_b_series.append(("PosErr(m)", ts_data["pos_err_m"], ERROR if breach else NOMINAL))
        if ts_data["uncert_m"] and max(ts_data["uncert_m"], default=0.0) > 0.01:
            plot_b_series.append(("Sigma(m)", ts_data["uncert_m"], CYAN))
        if ts_data["sat_vals"]:
            plot_b_series.append(("Sat(%)", ts_data["sat_vals"], WARN))
        if ts_data["energy_vals"]:
            plot_b_series.append((ts_data["energy_label"], ts_data["energy_vals"], GOLD))
        _render_waveform_box(
            canvas,
            (rx2, ry2, q_w2, wave_h),
            "TRACKING ERROR / SATURATION / ENERGY",
            ts_data["t_s"],
            plot_b_series,
            blocked_spans=ts_data["blocked_spans"],
            zero_centered=False,
        )
        _render_metrics_and_violations_card(canvas, (rx2, ry2 + wave_h + 6, q_w2, card_h), ctx)
    else:
        _render_metrics_and_violations_card(canvas, (rx2, ry2, q_w2, q_h2), ctx)


# ---------------------------------------------------------------------------
# Safe Local File Writer & Public Entrypoint
# ---------------------------------------------------------------------------

def _write_png_safe(target: Path, data: bytes) -> None:
    raw_path = Path(target)
    if raw_path.is_symlink() or raw_path.parent.is_symlink():
        raise ValueError("refusing to write snapshot through a symbolic link")
    parent = raw_path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise ValueError("refusing symbolic link output directory")
    resolved_dir = parent.resolve()
    dest = resolved_dir / raw_path.name
    if dest.is_symlink():
        raise ValueError("refusing to overwrite symbolic link")
    fd, tmp_name = tempfile.mkstemp(prefix=".snap-", suffix=".tmp", dir=str(resolved_dir))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
        if dest.exists() and dest.is_symlink():
            raise ValueError("refusing to overwrite symbolic link")
        os.replace(tmp_path, dest)
    finally:
        tmp_path.unlink(missing_ok=True)


def render_snapshot(
    rig_or_run: dict,
    *,
    view: str = "quad_panel",
    frame_index: int = 0,
    width: int = 1280,
    height: int = 800,
    drc_report: dict | None = None,
    sitl_card: dict | None = None,
    compare_sitl_card: dict | None = None,
    asset_catalog: dict | None = None,
    title: str | None = None,
    out_path: str | Path | None = None,
) -> dict:
    """Render a deterministic diagnostic PNG snapshot for a rig, Studio run, or SITL card."""
    if view not in VIEWS:
        raise ValueError(f"view must be one of {', '.join(VIEWS)}")
    canvas = Canvas(width, height, bg=BG_DARK)
    ctx = _prepare_context(
        rig_or_run,
        drc_report=drc_report,
        sitl_card=sitl_card,
        compare_sitl_card=compare_sitl_card,
        asset_catalog=asset_catalog,
    )

    poses = ctx['frames'] or [{}]
    if type(frame_index) is not int or not 0 <= frame_index < len(poses):
        raise ValueError('snapshot frame outside replay')
    ctx['snapshot_pose'] = poses[frame_index]
    ctx['snapshot_scene'] = compile_auto_director_scene(dict(ctx['run'] or {}, rig=ctx['rig'], drc_report=ctx['drc']),
                                                       poses[frame_index], ctx['definitions'])
    if view == "quad_panel":
        _render_quad_panel_view(canvas, ctx, title)
    elif view == "trajectory_compare":
        _render_trajectory_compare_view(canvas, ctx, title)
    elif view == "iso":
        _render_header_bar(canvas, ctx, title)
        _render_iso_viewport(canvas, (8, 56, width - 16, height - 64), ctx)
    elif view == "top":
        _render_header_bar(canvas, ctx, title)
        _render_top_viewport(canvas, (8, 56, width - 16, height - 64), ctx)
    elif view == "side":
        _render_header_bar(canvas, ctx, title)
        _render_side_viewport(canvas, (8, 56, width - 16, height - 64), ctx, with_top_inset=False)

    png_bytes = canvas.encode_png()
    digest = sha256(png_bytes).hexdigest()
    b64 = base64.b64encode(png_bytes).decode("ascii")

    out_str: str | None = None
    if out_path is not None:
        p = Path(out_path)
        _write_png_safe(p, png_bytes)
        raw_s = str(out_path)
        out_str = p.name if PRIVATE.search(raw_s) else raw_s

    rig = ctx["rig"]
    drc = ctx["drc"]
    err_c = drc["summary"]["error_count"]
    warn_c = drc["summary"]["warn_count"]
    sitl = ctx["sitl"]
    score_part = f", SITL score {sitl['score_0_100']:.1f}/100" if sitl and "score_0_100" in sitl else ""
    caption = (
        f"{ctx['domain_badge']} {rig['chassis']} Rev {rig.get('revision_num', 1)} [{view}] · "
        f"DRC {'PASS' if drc['passed'] else 'FAIL'} ({err_c} error(s), {warn_c} warning(s)){score_part}"
    )
    if PRIVATE.search(caption):
        caption = f"{ctx['domain_badge']} Rev {rig.get('revision_num', 1)} [{view}] diagnostic snapshot"

    return {
        "schema": SCHEMA,
        "view": view,
        "width": width,
        "height": height,
        "byte_length": len(png_bytes),
        "sha256": digest,
        "png_base64": b64,
        "spatial_scene": ctx['snapshot_scene'],
        "out_path": out_str,
        "caption": caption,
        "egress_bytes": 0,
    }
