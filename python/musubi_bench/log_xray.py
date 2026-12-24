"""Offline inspectors. Offsets are zero-based from the beginning of the upload."""

from bisect import bisect_right
import csv
import hashlib
import io
import json
import math
import re
from collections import deque
import struct
import time
from pathlib import PurePosixPath

from musubi_ocean import envelope, read_argo_netcdf, read_oceangliders_netcdf

from .profiles import compact_profile, profile_view
from ._mavlink_table import MESSAGES
from .log_samples import ULOG_MAGIC, crc16

MAX_LOG = 32 * 1024 * 1024
MAX_PARAMS = 4096
PARAM_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
MAVLINK_MARKERS = (0xFD, 0xFE)
# A stamp this far behind the newest one, or this far ahead of it, is a clock reset or a glitch.
CLOCK_BACK_US = 2_000_000
CLOCK_FORWARD_US = 86_400_000_000
# Field pathology episodes kept per kind and vehicle, distinct controller warning texts kept per log, and
# distinct texts remembered for deduplication. Error texts are never dropped for space.
FIELD_CAP = 8
TEXT_CAP = 64
TEXT_MEMORY = 4096
# Magnetometer norm shift that marks interference, the lower bar while current is high, and the clear level.
MAG_SEED, MAG_SHIFT, MAG_SHIFT_LOADED, MAG_CLEAR = 8, .30, .15, .10
# Battery current or throttle that counts as a high-current draw.
HIGH_CURRENT_A, HIGH_CURRENT_RATIO, HIGH_THROTTLE = 8., 3., .6
VIBE_LIMIT_MPS2 = 30.
HDOP_LIMIT, HDOP_CLEAR = 5., 3.
FIELD_KINDS = {
    "COMPASS_INTERFERENCE": (
        "Compass magnetic interference",
        "Move the compass or GNSS mast out of the compass x high-current keep-out (at least 125 mm from battery, "
        "ESC and power leads), twist the power wires, then repeat the compass-motor calibration."),
    "VIBRATION_CLIPPING": (
        "IMU vibration clipping",
        "The accelerometers saturated. Soft-mount the flight controller, balance or replace the propellers and "
        "tighten loose frame parts before the next flight."),
    "GNSS_DROPOUT": ("GNSS fix dropout",
                     "Inspect the antenna cable, its sky view and interference sources near the receiver."),
    "GNSS_HDOP_GLITCH": ("GNSS HDOP glitch",
                         "Check the receiver's sky view and multipath sources such as metal structures or payloads."),
    "LOG_TRUNCATED": ("Log truncated",
                      "The recording stopped mid-record (power cut or crash). Records before the cut were recovered."),
    "CLOCK_RESET": ("Timestamp reset",
                    "Check for a controller reboot or a clock correction here. Later records continue on a "
                    "rebased timeline."),
    "NONFINITE_SAMPLES": ("Non-finite sensor values",
                          "NaN or infinite values were dropped. Check the sensor driver and the log writer."),
}


def finite(value):
    """A real number that JSON can carry, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def json_safe(value, dropped):
    """The same structure with every NaN or infinity replaced by None (counted in dropped[0])."""
    if isinstance(value, float):
        if math.isfinite(value):
            return value
        dropped[0] += 1
        return None
    if isinstance(value, dict):
        return {k: json_safe(v, dropped) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(json_safe(v, dropped) for v in value)
    return value


class Track:
    """Bound retained samples while keeping both ends of a recording."""

    def __init__(self, source, coordinates):
        self.source, self.coordinates = source, coordinates
        self.rows, self.count, self.stride, self.last = [], 0, 1, None

    def add(self, row):
        self.last = row
        if self.count % self.stride == 0:
            self.rows.append(row)
            if len(self.rows) >= 4096:
                self.rows = self.rows[::2]
                self.stride *= 2
        self.count += 1

    def points(self):
        return self.rows + ([self.last] if self.rows and self.last != self.rows[-1] else [])


def project(origin, point):
    lat, lon, alt = point
    east = math.radians((lon - origin[1] + 180) % 360 - 180) * 6378137 * math.cos(math.radians(origin[0]))
    north = math.radians(lat - origin[0]) * 6378137
    return [round(east, 5), round(north, 5), round(alt - origin[2], 5)]


class Timeline:
    def __init__(self, points):
        self.fixes = {max(0., t): xyz for t, *xyz in points}
        self.times = sorted(self.fixes)

    def bracket(self, t):
        i = max(0, bisect_right(self.times, t) - 1)
        return self.times[i], self.times[min(i + 1, len(self.times) - 1)]

    def at(self, t):
        start, end = self.bracket(t)
        u = max(0., min(1., (t-start) / (end-start))) if end > start else 0.
        return [round(a + (b-a)*u, 5) for a, b in zip(self.fixes[start], self.fixes[end])]


PAIRINGS = (
    ("local", "target", "command_vs_estimate", "Local Position (EKF)", "Setpoint Target"),
    ("fused", "gps2", "sensor_cross_check", "FC Fused (MSL)", "Secondary GNSS"),
    ("fused", "gps", "sensor_cross_check", "FC Fused (MSL)", "Raw GNSS"),
    ("gps", "gps2", "sensor_cross_check", "Primary GNSS", "Secondary GNSS"),
)


class Report:
    def __init__(self, data, filename):
        self.exposures = {}
        self.twin_samples = {}
        self.summary = dict(
            records_total=0,
            crc_verified=0,
            crc_corrupted=0,
            unqualified_msgids=0,
            absence_windows=0,
            clock_basis="unknown",
            duration_s=0.0,
            dialects_seen=[],
        )
        self.channels = {}
        self.buckets = {}
        self.width = 1
        self.anomalies = []
        self.total_issues = 0
        self.first_us = None
        self.format = "unknown_raw"
        self.data = data
        self.filename = filename
        self.primary = Track(None, None)
        self.attitudes = []
        self.desired_attitudes = []
        self.climb_reference = []
        self.tracks = {}
        self.group = None
        self.subsystems = {"warn": deque(maxlen=512), "error": deque(maxlen=512)}
        self.systems_lost = {}
        self.current_system = None
        self.first_voltage = {}
        self.extracted_params = {}
        self.default_params = set()
        # Clock state: offset added after a confirmed reset, newest accepted stamp, pending out-of-line stamp.
        # Flight-log readers enable the guard; observation rows keep their literal spacing.
        self.clock_guard = False
        self.clock_offset, self.clock_last, self.clock_pending, self.clock_t = 0, None, None, 0.
        self.clock_event = None
        self.clock_resets = 0
        # Field pathology detectors and their bounded, deduplicated output.
        self.field, self.field_counts, self.field_omitted = [], {}, {}
        self.diagnostics = []
        self.nonfinite, self.nonfinite_event = 0, None
        self.mags, self.loads = {}, {}
        self.clips, self.clip_events, self.vibe_peak = {}, {}, {}
        self.fixes, self.hdops = {}, {}
        self.texts, self.text_counts, self.text_omitted = {}, {}, 0
        self.position_systems = set()
        self.last_fix = {}
        self.vibe_high = set()

    def param(self, key, value, *, default=False):
        """Keep one decoded controller parameter. Saved defaults never replace a logged value."""
        if not isinstance(key, str) or not PARAM_NAME.fullmatch(key):
            return
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return
        params = self.extracted_params
        if default and key in params and key not in self.default_params:
            return
        if key not in params and len(params) >= MAX_PARAMS:
            return
        params[key] = value
        if default:
            self.default_params.add(key)
        else:
            self.default_params.discard(key)

    def position(self, t, lat, lon, alt, source, role=None, group=None):
        try:
            if any(isinstance(v, bool) for v in (lat, lon, alt)):
                return
            lat, lon, alt = float(lat), float(lon), float(alt)
        except (ValueError, OverflowError, TypeError):
            return
        if not all(map(math.isfinite, (lat, lon, alt))):
            self.nonfinite_sample(t)
            return
        if not (-90 <= lat <= 90 and -180 <= lon <= 180 and abs(alt) < 1e8):
            return
        last = self.last_fix.get(source)
        if lat == 0 and lon == 0 and last and abs(last[0]) + abs(last[1]) > .01:
            # Receivers write 0/0 while they have no fix; never jump a track that is elsewhere to null island.
            return
        if source in self.last_fix or len(self.last_fix) < 64:
            self.last_fix[source] = lat, lon
        self.retain(t, (lat, lon, alt), source, "geodetic", role, group)

    def local_ned(self, t, north, east, down, source, role=None, group=None):
        if any(isinstance(v, float) and not math.isfinite(v) for v in (north, east, down)):
            self.nonfinite_sample(t)
            return
        if all(type(v) in (float, int) and abs(v) < 1e8 for v in (north, east, down)):
            self.retain(t, (east, north, -down), source, "local_enu", role, group)

    def retain(self, t, point, source, coordinates, role=None, group=None):
        measured = role not in ("target", "climb")
        if measured and self.primary.source is None:
            self.primary = Track(source, coordinates)
            self.group = group
            if group is not None:
                self.tracks = {k: v for k, v in self.tracks.items() if k[0] == group}
                for level, items in self.subsystems.items():
                    self.subsystems[level] = deque((item for item in items if item[0] == group), maxlen=512)
        track = self.primary if measured and source == self.primary.source else None
        if role and (self.group is None or group == self.group):
            key = group, role
            if key not in self.tracks and len(self.tracks) < 32:
                self.tracks[key] = track or Track(source, coordinates)
            candidate = self.tracks.get(key)
            if candidate and candidate.source == source:
                track = candidate
        if track:
            track.add((t, *point))

    def time(self, us):
        """Seconds since the first stamp, never negative and never exploding.

        A zero stamp after a real one is unstamped. A stamp far behind or ahead of the newest one is held as a
        glitch until the next stamp continues from it, which confirms a reset (controller reboot, host clock
        correction, or a zero-stamped preamble); later records then continue after the newest accepted time.
        `clock_event` tells the caller which of these applied to this record.
        """
        self.clock_event = None
        if not self.clock_guard:
            # Observation rows (JSONL/CSV) keep their literal spacing, including multi-day gaps.
            if self.first_us is None:
                self.first_us = us
            t = round((us - self.first_us) / 1e6, 6)
            self.summary["duration_s"] = max(self.summary["duration_s"], t)
            return t
        if self.first_us is None:
            self.first_us = self.clock_last = adjusted = us
        elif us == 0 and self.first_us:
            self.clock_event = "unstamped"
            return self.clock_t
        else:
            adjusted = us + self.clock_offset
            if not self.clock_last - CLOCK_BACK_US <= adjusted <= self.clock_last + CLOCK_FORWARD_US:
                pending, self.clock_pending = self.clock_pending, us
                if pending is None or abs(us - pending) > CLOCK_BACK_US:
                    self.clock_event = "pending"
                    return self.clock_t
                jump = (pending + self.clock_offset - self.clock_last) / 1e6
                self.clock_offset = self.clock_last - pending
                adjusted = us + self.clock_offset
                self.clock_pending, self.clock_event = None, "reset"
                self.clock_resets += 1
                self.field_event(self.clock_t, "CLOCK_RESET",
                                 f"Timestamps jumped {jump:+.3f} s (controller reboot, clock correction or a "
                                 "zero-stamped preamble); later records continue on a rebased timeline.",
                                 metrics=dict(jump_s=round(jump, 6)))
            else:
                self.clock_pending = None
            self.clock_last = max(self.clock_last, adjusted)
        t = max(0., round((adjusted - self.first_us) / 1e6, 6))
        self.clock_t = max(self.clock_t, t)
        self.summary["duration_s"] = max(self.summary["duration_s"], t)
        return t

    def field_event(self, t, kind, detail, *, severity="warn", group=None, target_role="flight_controller",
                    metrics=None):
        """One field pathology event for the responsible part, capped per kind and vehicle."""
        key = group, kind
        count = self.field_counts.get(key, 0)
        if key in self.field_counts or len(self.field_counts) < 256:
            self.field_counts[key] = count + 1
        if count >= FIELD_CAP or len(self.field) >= 256:
            self.field_omitted[group] = self.field_omitted.get(group, 0) + 1
            return None
        title, hint = FIELD_KINDS[kind]
        item = dict(time_s=t, kind=kind, target_role=target_role, title=title, severity=severity, detail=detail,
                    fix_hint=hint, metrics={k: finite(v) if isinstance(v, float) else v
                                            for k, v in (metrics or {}).items()})
        self.field.append((group, item))
        return item

    def diagnostic(self, code, severity, detail, **extra):
        if len(self.diagnostics) < 32:
            self.diagnostics.append(dict(code=code, severity=severity, detail=detail, **extra))

    def nonfinite_sample(self, t, group=None):
        """Count a NaN or infinite decoded value; one capture-level event marks the first occurrence."""
        self.nonfinite += 1
        if self.nonfinite_event is None:
            self.nonfinite_event = self.field_event(t, "NONFINITE_SAMPLES", "") or {}

    def truncated(self, offset, t, remaining):
        """A diagnostic for trailing bytes that end mid-record after complete records."""
        recovered = self.summary["records_total"]
        if not recovered or remaining <= 0:
            return
        detail = (f"Recovered {recovered} complete records; the last {remaining} bytes end mid-record "
                  "(power cut or crash while logging).")
        self.diagnostic("LOG_TRUNCATED", "warn", detail, offset_bytes=offset, time_s=t, trailing_bytes=remaining,
                        recovered_records=recovered)
        self.field_event(t, "LOG_TRUNCATED", detail, metrics=dict(trailing_bytes=remaining,
                                                                  recovered_records=recovered))

    def load(self, t, group=None, *, amps=None, throttle=None):
        """Latest battery current (A) or throttle (0..1) for a vehicle, with its idle current reference."""
        if group not in self.loads and len(self.loads) >= 16:
            return
        state = self.loads.setdefault(group, dict(amps=None, idle=[], throttle=None))
        if amps is not None:
            if not math.isfinite(amps):
                self.nonfinite_sample(t, group)
            elif amps >= 0:
                state["amps"] = amps
                if len(state["idle"]) < MAG_SEED:
                    state["idle"].append(amps)
        if throttle is not None:
            if not math.isfinite(throttle):
                self.nonfinite_sample(t, group)
            else:
                state["throttle"] = throttle

    def high_load(self, group):
        state = self.loads.get(group)
        if not state:
            return False, None
        amps = state["amps"]
        if amps is not None and state["idle"]:
            idle = sorted(state["idle"])[len(state["idle"]) // 2]
            if amps >= max(HIGH_CURRENT_A, HIGH_CURRENT_RATIO * idle):
                return True, amps
        return (state["throttle"] or 0) >= HIGH_THROTTLE, amps

    def magnetometer(self, t, key, xyz, group=None):
        """Flag in-flight shifts of the magnetic field norm, the signature of current-induced interference."""
        if any(v is None or not math.isfinite(v) for v in xyz):
            self.nonfinite_sample(t, group)
            return
        norm = math.sqrt(sum(v * v for v in xyz))
        if norm <= 0:
            return
        key = group, key
        if key not in self.mags and len(self.mags) >= 16:
            return
        state = self.mags.setdefault(key, dict(seed=[], base=None, episode=None))
        if state["base"] is None:
            state["seed"].append(norm)
            if len(state["seed"]) >= MAG_SEED:
                state["base"] = sorted(state["seed"])[MAG_SEED // 2]
            return
        base = state["base"]
        shift = norm / base - 1
        loaded, amps = self.high_load(group)
        episode = state["episode"]
        if abs(shift) > MAG_SHIFT or (loaded and abs(shift) > MAG_SHIFT_LOADED):
            if episode is None:
                episode = state["episode"] = dict(start=t, peak=0., amps=None, loaded=False, norm=norm, event=None)
                episode["event"] = self.field_event(t, "COMPASS_INTERFERENCE", "", group=group,
                                                    target_role="compass")
            if abs(shift) >= abs(episode["peak"]):
                episode.update(peak=shift, norm=norm, amps=amps if amps is not None else episode["amps"])
            episode["loaded"] |= loaded
            episode["end"] = t
            item = episode["event"]
            if item is not None:
                load = (f" while the vehicle drew {episode['amps']:.1f} A" if episode["amps"] is not None else
                        " at high throttle" if episode["loaded"] else " without a high-current draw")
                item.update(severity="error" if episode["loaded"] else "warn",
                            detail=f"Magnetometer field norm shifted {episode['peak'] * 100:+.0f}% from its "
                                   f"{base:.4g} baseline to {episode['norm']:.4g}{load} for "
                                   f"{episode['end'] - episode['start']:.2f} s.",
                            metrics=dict(shift_pct=round(episode["peak"] * 100, 1), baseline_norm=round(base, 6),
                                         peak_norm=round(episode["norm"], 6),
                                         current_a=None if episode["amps"] is None else round(episode["amps"], 2),
                                         high_current=episode["loaded"]))
        elif episode is not None and abs(shift) < MAG_CLEAR:
            state["episode"] = None

    def clipping(self, t, key, counts, *, cumulative, vibration=(), group=None):
        """Aggregate accelerometer clipping (per axis) and peak vibration into one event per vehicle."""
        values = [finite(v) for v in counts]
        peaks = [finite(v) for v in vibration]
        if any(v is None for v in values + peaks):
            self.nonfinite_sample(t, group)
        peak = max((v for v in peaks if v is not None), default=None)
        if peak is not None:
            self.vibe_peak[group] = max(self.vibe_peak.get(group, 0.), peak)
        key = group, key
        if key not in self.clips and len(self.clips) >= 16:
            return
        state = self.clips.setdefault(key, dict(last=[0] * len(values), total=[0] * len(values)))
        added = 0
        for i, value in enumerate(values[:len(state["total"])]):
            if value is None or value < 0:
                continue
            value = int(value)
            last = state["last"][i]
            step = (value - last if value >= last else value) if cumulative else value
            state["total"][i] += step
            added += step
            if cumulative:
                state["last"][i] = value
        if not added:
            return
        item = self.clip_events.get(group)
        if item is None and group not in self.clip_events:
            item = self.clip_events[group] = self.field_event(t, "VIBRATION_CLIPPING", "", group=group)
        if item is None:
            return
        axes = [0, 0, 0]
        for (owner, _), row in self.clips.items():
            if owner == group:
                for i, value in enumerate(row["total"][:3]):
                    axes[i] += value
        total = sum(axes)
        vibe = self.vibe_peak.get(group)
        item.update(severity="error" if total >= 10 or (vibe or 0) > 2 * VIBE_LIMIT_MPS2 else "warn",
                    detail=f"Accelerometers clipped {total} time(s) (X {axes[0]}, Y {axes[1]}, Z {axes[2]})"
                           + (f"; peak vibration {vibe:.1f} m/s²." if vibe is not None else "."),
                    metrics=dict(clip_total=total, clip_xyz=axes,
                                 peak_vibration_mps2=None if vibe is None else round(vibe, 3)))

    def gnss_fix(self, t, fix, role="gnss", group=None):
        """GNSS fix losses after a 3D fix, one event per dropout with its duration once it recovers."""
        key = group, role
        if key not in self.fixes and len(self.fixes) >= 16:
            return
        state = self.fixes.setdefault(key, dict(good=False, lost=None, worst=None, event=None))
        if fix >= 3:
            if state["lost"] is not None and state["event"] is not None:
                lost = t - state["lost"]
                state["event"].update(
                    severity="error" if lost >= 3 else "warn",
                    detail=f"Fix type 3 -> {state['worst']} -> {fix}: 3D fix lost for {lost:.2f} s, then recovered.",
                    metrics=dict(lost_s=round(lost, 6), worst_fix_type=state["worst"], recovered=True))
            state.update(good=True, lost=None, event=None)
        elif state["good"] and state["lost"] is None:
            state.update(lost=t, worst=fix)
            state["event"] = self.field_event(
                t, "GNSS_DROPOUT", f"Fix type 3 -> {fix}: 3D fix lost and not recovered before the log ended.",
                severity="error", group=group, target_role=role,
                metrics=dict(lost_s=None, worst_fix_type=fix, recovered=False))
        elif state["lost"] is not None:
            state["worst"] = min(state["worst"], fix)

    def gnss_hdop(self, t, hdop, role="gnss", group=None):
        """Episodes of horizontal dilution above the glitch limit while the receiver reports a fix."""
        if hdop is None:
            return
        if not math.isfinite(hdop):
            self.nonfinite_sample(t, group)
            return
        if hdop <= 0 or hdop >= 99:
            return
        key = group, role
        if key not in self.hdops and len(self.hdops) >= 16:
            return
        state = self.hdops.setdefault(key, dict(base=hdop, episode=None))
        state["base"] = min(state["base"], hdop)
        episode = state["episode"]
        if hdop > HDOP_LIMIT:
            if episode is None:
                episode = state["episode"] = dict(start=t, peak=hdop, event=self.field_event(
                    t, "GNSS_HDOP_GLITCH", "", group=group, target_role=role))
            episode["peak"] = max(episode["peak"], hdop)
            if episode["event"] is not None:
                episode["event"].update(
                    detail=f"HDOP rose from {state['base']:.2f} to {episode['peak']:.2f} for "
                           f"{t - episode['start']:.2f} s (limit {HDOP_LIMIT:g}).",
                    metrics=dict(baseline_hdop=round(state["base"], 3), peak_hdop=round(episode["peak"], 3)))
        elif episode is not None and hdop <= HDOP_CLEAR:
            state["episode"] = None

    def log_text(self, offset, t, text, severity):
        """Controller log text as one anomaly per distinct message; repeats are counted, not re-listed."""
        text = text.replace("\0", "").strip()[:256] or "(empty message)"
        key = severity, text
        if key in self.texts:
            self.texts[key][1] += 1
            return
        if not self.text_budget(severity):
            return
        item = self.issue(offset, t, "LOG_MESSAGE", text, severity, target_role="flight_controller")
        if len(self.texts) < TEXT_MEMORY:
            self.texts[key] = [item, 0]

    def bucket(self, t):
        # Coarsen even for widely separated timestamps without allocating empty bins.
        while abs(t) / self.width >= 512:
            self.width *= 2
            old, self.buckets = self.buckets, {}
            for key, counts in old.items():
                target = self.buckets.setdefault(key // 2, [0, 0, 0])
                for i, val in enumerate(counts):
                    target[i] += val
        return self.buckets.setdefault(math.floor(t / self.width), [0, 0, 0])

    def record(self, name, t=0.0, dialect=None, verified=None):
        if name not in self.channels and len(self.channels) >= 4096:
            name = "Other channels"
        row = self.channels.setdefault(name, dict(name=name, dialect=dialect, count=0, crc_ok=None))
        row["count"] += 1
        if verified is False or row["crc_ok"] is None:
            row["crc_ok"] = verified
        self.summary["records_total"] += 1
        self.bucket(t)[0] += 1

    def issue(self, offset, t, kind, detail, severity="warn", start_s=None, channel=None, target_role=None):
        self.total_issues += 1
        item = None
        if len(self.anomalies) < 1024:
            item = dict(offset_bytes=offset, time_s=t, severity=severity, kind=kind, detail=detail, start_s=start_s,
                        channel=channel, target_role=target_role, system_id=self.current_system)
            self.anomalies.append(item)
        if kind in ("ABSENCE_WINDOW", "SILENCE_WINDOW", "DROPOUT"):
            self.summary["absence_windows"] += 1
            self.bucket(t)[2] += 1
        if severity == "error":
            self.bucket(t)[1] += 1
        return item

    def subsystem(self, t, kind, detail, group=None, severity="warn", *, target_role=None):
        if self.group is not None and group != self.group:
            return
        if kind == "FC_STATUSTEXT":
            # A repeated controller text is counted on its first event instead of flooding the timeline.
            key = group, severity, detail
            if key in self.texts:
                self.texts[key][1] += 1
                return
            if not self.text_budget(severity):
                return
        role, title, hint = {
            "GNSS_FIX_LOSS": ("gnss", "Receiver lacks a 3D fix", "Inspect the antenna and receiver fix status."),
            "HIGH_VIBRATION": ("imu", "High vibration", "Inspect the IMU mount and clipping counters."),
            "BATTERY_SAG": ("battery", "Battery warning", "Inspect pack voltage and remaining charge."),
            "FC_STATUSTEXT": ("flight_controller", "Controller status", "Review the original controller message."),
        }[kind]
        items = self.subsystems[severity]
        if len(items) == items.maxlen:
            lost = items[0][0]
            self.systems_lost[lost] = self.systems_lost.get(lost, 0) + 1
        item = dict(time_s=t, kind=kind, target_role=target_role or role, title=title, severity=severity,
                    detail=detail, fix_hint=hint)
        items.append((group, item))
        if kind == "FC_STATUSTEXT" and len(self.texts) < TEXT_MEMORY:
            self.texts[group, severity, detail] = [item, 0]

    def text_budget(self, severity):
        """Warnings share a small budget; errors always pass (their deque and anomaly lists stay bounded)."""
        if severity == "error":
            return True
        used = self.text_counts.get(severity, 0)
        if used >= TEXT_CAP:
            self.text_omitted += 1
            return False
        self.text_counts[severity] = used + 1
        return True

    def select_tracks(self):
        secondary, coordinates, hint = [], None, None
        tracks = {role: track for (group, role), track in self.tracks.items() if group == self.group}
        candidates = []
        for main, other, mode, label, compared in PAIRINGS:
            if main in tracks and other in tracks:
                ref, aux = tracks[main], tracks[other]
                times = {row[0] for row in aux.points()}
                ref_times = [row[0] for row in ref.points()]
                usable = (len(times) >= 2 and len(set(ref_times)) >= 2 and
                          max(min(times), min(ref_times)) < min(max(times), max(ref_times)))
                candidates.append((usable, ref, aux, mode, label, compared))
        if candidates:
            _, ref, aux, mode, label, compared = max(candidates, key=lambda entry: entry[0])
            self.primary = ref
            secondary, coordinates = aux.points(), aux.coordinates
        else:
            if "climb" not in tracks or not self.primary.count:
                return [], None, None
            positions = self.primary.points()
            origin = positions[0][1:]
            path = Timeline([(t, *project(origin, xyz)) for t, *xyz in positions])
            datum = None
            for t, actual, desired in sorted(tracks["climb"].points()):
                if path.times[0] <= t <= path.times[-1]:
                    east, north, up = path.at(t)
                    if datum is None:
                        datum = actual - up
                    self.climb_reference.append((t, east, north, actual - datum))
                    secondary.append((t, east, north, desired - datum))
            if not secondary:
                return [], None, None
            coordinates = "local_enu"
            mode, label, compared = "command_vs_estimate", "Actual Climb (CTUN.Alt)", "Desired Climb (CTUN.DAlt)"
        basis = ("Positions share the reference origin and are interpolated on the capture clock."
                 if compared != "Desired Climb (CTUN.DAlt)" else
                 "Both CTUN altitudes use the same vertical origin. XY is interpolated from the position track.")
        hint = dict(mode=mode, reference_short=label, secondary_short=compared, basis_note=basis,
                    delta_label="Setpoint error" if mode == "command_vs_estimate" else "Cross-Sensor Δ")
        return secondary, coordinates, hint

    def field_report(self):
        """Pathology events for the tracked vehicle, the capture-level diagnostics and their counters."""
        for item, repeats in self.texts.values():
            if item is not None and repeats:
                item["detail"] += f" (repeated {repeats} more time{'s' if repeats > 1 else ''})"
        self.texts = {}
        if self.nonfinite_event:
            self.nonfinite_event.update(
                detail=f"{self.nonfinite} decoded value(s) were NaN or infinite and were dropped from the "
                       "trajectory, metrics and events.",
                metrics=dict(nonfinite_values=self.nonfinite))
        keep = [item for group, item in self.field
                if group is None or self.group is None or group == self.group]
        omitted = sum(n for group, n in self.field_omitted.items()
                      if group is None or self.group is None or group == self.group)
        if len(self.position_systems) > 1:
            others = sorted(self.position_systems - {self.group})
            self.diagnostic("MULTI_VEHICLE", "warn",
                            f"Capture holds {len(self.position_systems)} vehicles (system IDs "
                            f"{', '.join(map(str, sorted(self.position_systems)))}); only system {self.group} is "
                            f"tracked and the positions and subsystem messages of system(s) "
                            f"{', '.join(map(str, others))} are ignored.",
                            primary_system_id=self.group, ignored_system_ids=others)
        if self.text_omitted:
            self.diagnostic("TEXT_MESSAGES_CAPPED", "warn",
                            f"{self.text_omitted} further distinct controller warnings were not listed; "
                            "error-level messages are always kept.")
        if self.clock_resets:
            self.diagnostic("CLOCK_RESET", "warn",
                            f"{self.clock_resets} timestamp reset(s) were rebased so the timeline stays monotonic.")
        self.summary.update(field_events_omitted=omitted, nonfinite_values_dropped=self.nonfinite,
                            clock_resets=self.clock_resets, diagnostics=self.diagnostics)
        if self.position_systems:
            self.summary.update(vehicle_systems=sorted(self.position_systems), primary_system_id=self.group)
        return sorted(keep, key=lambda e: e["time_s"])

    def finish(self, paired):
        secondary, coordinates, hint = self.select_tracks() if paired else ([], None, None)
        field_events = self.field_report()
        self.summary["subsystem_events_omitted"] = (sum(self.systems_lost.values()) if self.group is None
                                                    else self.systems_lost.get(self.group, 0))
        subsystem_events = sorted((event for items in self.subsystems.values() for group, event in items
                                   if self.group is None or group == self.group), key=lambda e: e["time_s"])
        duration = self.summary["duration_s"]
        for row in self.channels.values():
            row["rate_hz"] = round(row["count"] / duration, 3) if duration else None
        self.summary["anomalies_total"] = self.total_issues
        buckets = [
            dict(t_start_s=k * self.width, t_end_s=(k + 1) * self.width, count=c, errors=e, absences=a)
            for k, (c, e, a) in sorted(self.buckets.items())
        ]
        unknown = self.format == "unknown_raw"
        lines = []
        if unknown or not self.primary.count:
            for start in range(0, min(128, len(self.data)), 16):
                part = self.data[start : start + 16]
                safe = "".join(chr(c) if 32 <= c < 127 and c not in b"<>&" else "." for c in part)
                lines.append(f"{start:04x}  {part.hex(' ')}  {safe}")
        handoff = dict(
            needed=unknown,
            suggested_slug="custom-uart-sensor",
            preview_lines=lines,
            init_command="python3 scripts/musubi_adapter_init.py --name custom-uart-sensor --domain air --out crates/adapter-custom-uart-sensor",
        )
        report = dict(
            schema="musubi.bench.log-xray/1",
            filename=self.filename,
            byte_length=len(self.data),
            position_source=self.primary.source, coordinate_frame=self.primary.coordinates,
            positions=self.primary.points(), climb_reference=self.climb_reference,
            attitudes=sorted((row for group, row in self.attitudes if group in (None, self.group)), key=lambda row: row[0]),
            desired_attitudes=sorted(self.desired_attitudes, key=lambda row: row[0]),
            secondary_positions=secondary, secondary_frame=coordinates, comparison_hint=hint,
            subsystem_events=subsystem_events, field_events=field_events,
            sha256="sha256:" + hashlib.sha256(self.data).hexdigest(),
            detected_format=self.format,
            verdict="ADAPTER_NEEDED" if unknown else "ISSUES_FOUND" if self.total_issues else "CLEAN",
            summary=self.summary,
            channels=list(self.channels.values()),
            anomalies=self.anomalies,
            timeline_buckets=buckets,
            adapter_handoff=handoff,
            extracted_params=dict(self.extracted_params),
            extracted_param_count=len(self.extracted_params),
        )
        if self.exposures:
            report['exposures'] = [[tick, values] for (source, tick), values in self.exposures.items() if source == self.primary.source]
        if self.twin_samples:
            report['twin_samples'] = [[tick, values] for (source, tick), values in self.twin_samples.items()
                                      if source == self.primary.source]
        # Final guard: whatever a corrupt capture carried, the report stays strict-JSON (allow_nan=False).
        dropped = [0]
        report = json_safe(report, dropped)
        if dropped[0]:
            report["summary"]["nonfinite_values_dropped"] += dropped[0]
        return report


def float32_value(value):
    """The shortest decimal that names the same 32-bit float, so 0.1 stays 0.1."""
    if not math.isfinite(value):
        return value
    packed = struct.pack("<f", value)
    for digits in range(6, 10):
        text = f"{value:.{digits}g}"
        if struct.pack("<f", float(text)) == packed:
            return float(text)
    return value


# MAV_PARAM_TYPE codes: struct letter of the integer carried in the 4-byte value field.
MAV_INT_TYPES = {1: "B", 2: "b", 3: "H", 4: "h", 5: "I", 6: "i", 7: "I", 8: "i"}


def param_value(payload):
    """Decode PARAM_VALUE (#22): float param_value, uint16 count, uint16 index, char[16] id, uint8 type.

    Byte-wise encoders (PX4) put integer bits in the float field; C-cast encoders (ArduPilot) send
    the integer as a float. Integer bits read as NaN, infinity or a tiny subnormal, so those are
    unpacked again as the declared integer type.
    """
    raw, kind = payload[:4], payload[24]
    (value,) = struct.unpack("<f", raw)
    key = text_field(payload[8:24])
    if kind in MAV_INT_TYPES:
        if not math.isfinite(value) or 0 < abs(value) < 1e-30:
            letter = MAV_INT_TYPES[kind]
            value = struct.unpack_from("<" + letter, raw)[0]
        else:
            value = round(value)
    elif kind in (9, 10):
        value = float32_value(value)
    else:
        return key, None
    return key, value


def mavlink_frame_end(data, at):
    """End offset of the MAVLink frame whose marker byte is at `at`, or None for an incomplete header."""
    if at >= len(data) or data[at] not in MAVLINK_MARKERS:
        return None
    if data[at] == 0xFD:
        if at + 10 > len(data):
            return None
        return at + 12 + data[at + 1] + (13 if data[at + 2] & 1 else 0)
    if at + 6 > len(data):
        return None
    return at + 8 + data[at + 1]


def tlog_chain(data):
    """A timestamped first frame that ends at EOF or right before the next timestamped frame."""
    end = mavlink_frame_end(data, 8)
    return end is not None and (end == len(data) or (end + 8 < len(data) and data[end + 8] in MAVLINK_MARKERS))


def raw_mavlink(data):
    """Un-timestamped MAVLink: a checksum-valid first frame followed by EOF or another frame marker."""
    end = mavlink_frame_end(data, 0)
    if end is None or end > len(data) or (end < len(data) and data[end] not in MAVLINK_MARKERS):
        return False
    v2 = data[0] == 0xFD
    base = 10 if v2 else 6
    msgid = int.from_bytes(data[7:10], "little") if v2 else data[5]
    spec = MESSAGES.get(msgid)
    if spec is None:
        # Without a CRC extra, require a second well-formed frame instead.
        second = mavlink_frame_end(data, end) if end < len(data) else None
        return second is not None and second <= len(data)
    crc_pos = base + data[1]
    return struct.unpack_from("<H", data, crc_pos)[0] == crc16(data[1:crc_pos], spec[2])


# Messages whose first field is the sender's time since boot in milliseconds.
BOOT_MS = frozenset({30, 32, 33, 85})


def read_tlog(r, stamped=True):
    """QGC .tlog records (8-byte big-endian host time + frame) or a raw MAVLink v1/v2 stream."""
    data = r.data
    r.format = "mavlink_tlog" if stamped else "mavlink_raw"
    r.clock_guard = True
    r.summary["clock_basis"] = "host_received" if stamped else "unknown"
    lead = 8 if stamped else 0
    seqs, arrivals, dialects = {}, {}, set()
    pos, prev_us, t = 0, None, 0.0
    us = None
    intervals = deque(maxlen=32)
    clock_system = param_system = None
    while pos < len(data):
        r.current_system = None
        if pos + lead + 1 > len(data):
            break
        magic = data[pos + lead]
        v2 = magic == 0xFD
        if magic not in MAVLINK_MARKERS:
            if stamped:
                r.issue(pos + 8, t, "INVALID_FRAME", "Expected a MAVLink frame marker", "error")
                return
            # Serial captures can hold line noise between frames: resynchronize on the next marker.
            found = [i for i in (data.find(b"\xfd", pos), data.find(b"\xfe", pos)) if i >= 0]
            skip = (min(found) if found else len(data)) - pos
            r.issue(pos, t, "RESYNC", f"Skipped {skip} bytes without a MAVLink frame marker")
            pos += skip
            continue
        head = pos + lead + 1
        base = head + (9 if v2 else 5)
        if base > len(data):
            break
        size = data[head]
        flags = data[head + 1] if v2 else 0
        if flags & ~1:
            r.issue(head + 1, t, "UNSUPPORTED_FLAGS", "Unknown incompatibility flags", "error")
            return
        crc_pos = base + size
        end = crc_pos + 2 + (13 if flags & 1 else 0)
        if end > len(data):
            break
        clock_ok = True
        if stamped:
            us = struct.unpack_from(">Q", data, pos)[0]
            t = r.time(us)
            if prev_us is not None and us < prev_us and r.clock_event != "reset":
                r.issue(pos, t, "CLOCK_JUMP", "Host receipt timestamp moved backwards")
            if r.clock_event == "reset":
                # A new receipt epoch: spacing measured before the reset says nothing about the rebased clock.
                intervals.clear()
                arrivals.clear()
                prev_us = us
            # Glitched, unstamped and reset receipts carry no usable spacing.
            clock_ok = r.clock_event is None
            if clock_ok and prev_us is not None and us > prev_us:
                interval = (us - prev_us) / 1e6
                if intervals and interval >= 2 and interval > 3 * max(intervals):
                    r.issue(pos, t, "SILENCE_WINDOW", f"All recorded traffic paused for {interval:.3f}s", start_s=t - interval)
                else:
                    intervals.append(interval)
            if clock_ok:
                prev_us = us
        seqpos = head + (3 if v2 else 1)
        seq, system, component = data[seqpos : seqpos + 3]
        msgid = int.from_bytes(data[seqpos + 3 : base], "little")
        r.current_system = system
        sender = system, component
        spec = MESSAGES.get(msgid)
        ok = None
        if spec:
            dialect, label, extra, size_expected = spec
            name = f"{label} ({msgid})"
            if dialect not in dialects:
                dialects.add(dialect)
                r.summary["dialects_seen"] = sorted(dialects)
            expected = crc16(data[head:crc_pos], extra)
            actual = struct.unpack_from("<H", data, crc_pos)[0]
            ok = actual == expected
            role = {24: "gnss", 124: "gnss_secondary", 33: "flight_controller", 241: "imu", 1: "battery"}.get(
                msgid, "flight_controller")
            if not ok:
                r.issue(
                    crc_pos,
                    t,
                    "CRC_MISMATCH",
                    f"{name}, {dialect}: expected 0x{expected:04x}, got 0x{actual:04x}",
                    "error", target_role=role,
                )
            r.summary["crc_verified" if ok else "crc_corrupted"] += 1
            if not v2 and size != size_expected:
                r.issue(head, t, "SIZE_MISMATCH", f"{name} requires {size_expected} payload bytes", "error")
            valid_size = size > 0 if v2 else size == size_expected
            payload = data[base:crc_pos].ljust(size_expected, b"\0") if ok and valid_size else None
            if payload is not None and not stamped and msgid in BOOT_MS | {2}:
                boot_ms = struct.unpack_from("<I", payload, 8 if msgid == 2 else 0)[0]
                if clock_system is None:
                    clock_system = system
                if system == clock_system and (msgid != 2 or boot_ms):
                    t = r.time(boot_ms * 1000)
                    r.summary["clock_basis"] = "onboard_boot"
            if payload is not None and msgid == 30 and component == 1:
                angles = struct.unpack_from('<3f', payload, 4)
                if all(map(math.isfinite, angles)):
                    r.attitudes.append((system, (t, *map(math.degrees, angles))))
                else:
                    r.nonfinite_sample(t)
            if payload is not None and msgid == 22 and component == 1:
                # Autopilot parameters from the first system that reports any.
                param_system = system if param_system is None else param_system
                if system == param_system:
                    key, value = param_value(payload)
                    r.param(key, value)
            if payload is not None and msgid in MAV_MAG_OFFSETS:
                r.magnetometer(t, msgid, struct.unpack_from("<3h", payload, MAV_MAG_OFFSETS[msgid]), system)
            elif payload is not None and msgid == 74:
                r.load(t, system, throttle=struct.unpack_from("<H", payload, 18)[0] / 100)
            if payload is not None and msgid in (1, 24, 32, 33, 85, 124, 241, 253):
                if msgid == 1:
                    mv = struct.unpack_from("<H", payload, 14)[0]
                    centiamps = struct.unpack_from("<h", payload, 16)[0]
                    remaining = struct.unpack_from("<b", payload, 30)[0]
                    if centiamps >= 0:
                        r.load(t, system, amps=centiamps / 100)
                    if 0 < mv < 10200 or 0 <= remaining <= 12:
                        r.subsystem(t, "BATTERY_SAG", f"Pack reports {mv} mV and {remaining}% remaining.", system)
                elif msgid == 241:
                    vib = struct.unpack_from("<3f", payload, 8)
                    clips = struct.unpack_from("<3I", payload, 20)
                    r.clipping(t, (msgid, component), clips, cumulative=True, vibration=vib, group=system)
                    if any(math.isfinite(v) and v > VIBE_LIMIT_MPS2 for v in vib) or any(clips):
                        shown = tuple(round(v, 3) if math.isfinite(v) else None for v in vib)
                        r.subsystem(t, "HIGH_VIBRATION", f"Vibration axes {shown}, clipping counts {clips}.", system)
                elif msgid == 253:
                    if payload[0] <= 4:
                        r.subsystem(t, "FC_STATUSTEXT", text_field(payload[1:51]), system,
                                    "warn" if payload[0] == 4 else "error")
                elif msgid in (32, 85):
                    # Relative and body-frame setpoints need transforms absent from this message.
                    if msgid == 32 or (payload[50] == 1 and not struct.unpack_from("<H", payload, 48)[0] & 7):
                        if msgid == 32:
                            r.position_systems.add(system)
                        r.local_ned(t, *struct.unpack_from("<3f", payload, 4), (sender, msgid),
                                    "local" if msgid == 32 else "target", system)
                elif msgid == 24 and payload[28] < 3:
                    r.gnss_fix(t, payload[28], "gnss", system)
                    r.subsystem(t, "GNSS_FIX_LOSS", f"Raw GNSS fix type {payload[28]}.", system)
                elif msgid == 124 and payload[32] < 3:
                    r.gnss_fix(t, payload[32], "gnss_secondary", system)
                    r.subsystem(t, "GNSS_FIX_LOSS", f"Secondary GNSS fix type {payload[32]}.", system,
                                target_role="gnss_secondary")
                else:
                    if msgid in (24, 124):
                        role = "gnss" if msgid == 24 else "gnss_secondary"
                        r.gnss_fix(t, payload[28 if msgid == 24 else 32], role, system)
                        eph = struct.unpack_from("<H", payload, 20 if msgid == 24 else 24)[0]
                        r.gnss_hdop(t, eph / 100 if eph != 0xFFFF else None, role, system)
                    r.position_systems.add(system)
                    lat, lon, alt = struct.unpack_from("<iii", payload, 4 if msgid == 33 else 8)
                    r.position(t, lat / 1e7, lon / 1e7, alt / 1000, (sender, msgid),
                               {33: "fused", 24: "gps", 124: "gps2"}[msgid], system)
            if ok and msgid == 2 and size >= 8 and any(data[base : base + 8]):
                r.summary["clock_basis"] = ("host_received + system_time_anchor" if stamped else
                                            "onboard_boot + system_time_anchor")
        else:
            name, dialect = f"MSGID {msgid} (unqualified)", "UNQUALIFIED"
            r.summary["unqualified_msgids"] += 1
            r.issue(seqpos + 3, t, "UNQUALIFIED_MSGID", f"CRC extra unknown for message {msgid}")
        r.record(name, t, dialect, ok)
        if sender in seqs and seq != (seqs[sender] + 1) % 256:
            r.issue(
                seqpos,
                t,
                "SEQUENCE_DISCONTINUITY",
                f"Sender {system}/{component}: sequence {seqs[sender]} → {seq}",
            )
        seqs[sender] = seq
        key = system, component, msgid
        # Absence windows need the host receipt clock, which raw streams do not carry.
        if stamped and clock_ok:
            if key in arrivals:
                prev, cadence = arrivals[key]
                gap = (us - prev) / 1e6
                if gap >= 2 and (cadence is None or gap > 3 * cadence):
                    r.issue(pos, t, "ABSENCE_WINDOW", f"{name} from {system}/{component} silent for {gap:.3f}s", start_s=t - gap, channel=(sender, msgid),
                            target_role={24: "gnss", 124: "gnss_secondary", 241: "imu", 1: "battery"}.get(msgid, "flight_controller"))
                elif gap > 0:
                    cadence = gap if cadence is None else 0.8 * cadence + 0.2 * gap
            else:
                cadence = None
            if key in arrivals or len(arrivals) < 16384:
                arrivals[key] = us, cadence
        pos = end
    if pos < len(data):
        r.issue(pos, t, "TRUNCATED_TAIL", "Incomplete timestamp, frame, checksum or signature", "error")
        r.truncated(pos, t, len(data) - pos)


# Magnetometer x/y/z (int16) offsets: SCALED_IMU, RAW_IMU, SCALED_IMU2, SCALED_IMU3.
MAV_MAG_OFFSETS = {26: 16, 27: 20, 116: 16, 129: 16}


def text_field(raw):
    return raw.split(b"\0", 1)[0].decode("ascii", "replace")


def read_bin(r):
    r.format = "ardupilot_bin"
    r.clock_guard = True
    data, pos, t = r.data, 0, 0.0
    gps_fields = {}
    formats = {128: (89, "FMT", None)}
    sizes = dict(zip("bBhHiIfdeEcCLnNZqQMa", (1, 1, 2, 2, 4, 4, 4, 8, 4, 4, 2, 2, 4, 4, 16, 64, 8, 8, 1, 64)))
    while pos < len(data):
        if pos + 3 > len(data):
            break
        if data[pos : pos + 2] != b"\xa3\x95" or data[pos + 2] not in formats:
            tail = data[pos:]
            if r.summary["records_total"] and (not tail.strip(b"\0") or not tail.strip(b"\xff")):
                # Erased (0xFF) or zero-filled storage after the last record: the writer lost power.
                r.issue(pos, t, "TRUNCATED_TAIL", f"Blank storage after the last complete record "
                        f"({len(tail)} bytes)", "error")
                r.truncated(pos, t, len(tail))
                return
            r.issue(pos, t, "UNKNOWN_RECORD", "Missing sync or FMT definition", "error")
            return
        msgid = data[pos + 2]
        wire_size, name, clock = formats[msgid]
        if pos + wire_size > len(data):
            break
        if msgid == 128:
            key, size, ident, form, labels = struct.unpack_from("<BB4s16s64s", data, pos + 3)
            if size < 3 or (key == 128 and size != 89):
                r.issue(pos + 4, t, "INVALID_FMT", "Invalid declared record size", "error")
                return
            offset, stamp = 3, None
            layout = {}
            for char, label in zip(text_field(form), text_field(labels).split(",")):
                if char not in sizes:
                    break
                if (char, label) in (("Q", "TimeUS"), ("I", "TimeMS")) and offset + sizes[char] <= size:
                    stamp = offset, sizes[char], 1 if char == "Q" else 1000
                if offset + sizes[char] <= size:
                    layout[label] = (char, offset)
                offset += sizes[char]
            formats[key] = size, text_field(ident), stamp
            gps_fields[key] = layout
        elif name == "PARM":
            # Older firmware logs PARM without a time column; read it either way.
            if clock:
                at, width, scale = clock
                t = r.time(int.from_bytes(data[pos + at : pos + at + width], "little") * scale)
                r.summary["clock_basis"] = "onboard_boot"
            read_bin_param(r, data, pos, gps_fields[msgid])
        elif clock:
            at, width, scale = clock
            us = int.from_bytes(data[pos + at : pos + at + width], "little") * scale
            t = r.time(us)
            r.summary["clock_basis"] = "onboard_boot"
            layout = gps_fields[msgid]
            if name == 'ATT':
                for prefix in ('', 'Des'):
                    angles = [bin_value(r, t, data, pos, layout, prefix + axis) for axis in ('Roll', 'Pitch', 'Yaw')]
                    if None not in angles:
                        if prefix:
                            r.desired_attitudes.append((t, *angles))
                        else:
                            r.attitudes.append((None, (t, *angles)))
            if name in ("GPS", "GPS2", "POS"):
                read_bin_fix(r, t, msgid, name, data, pos, layout)
            elif name in ("CTUN", "BAT", "CURR", "VIBE", "MSG", "ERR", "MAG", "MAG2", "MAG3"):
                read_bin_system(r, t, name, data, pos, layout)
        r.record(name, t)
        pos += wire_size
    if pos < len(data):
        r.issue(
            pos, t, "TRUNCATED_TAIL", f"Partial DataFlash record ({len(data) - pos} bytes remain)", "error"
        )
        r.truncated(pos, t, len(data) - pos)


def read_bin_param(r, data, pos, layout):
    """PARM rows: char[16] Name and float Value (a trailing Default column is ignored)."""
    if layout.get("Name", (None,))[0] != "N" or layout.get("Value", (None,))[0] not in ("f", "d"):
        return
    at = pos + layout["Name"][1]
    char, offset = layout["Value"]
    (value,) = struct.unpack_from("<" + char, data, pos + offset)
    r.param(text_field(data[at : at + 16]), float32_value(value) if char == "f" else value)


def read_bin_fix(r, t, msgid, name, data, pos, layout):
    alt_type, alt_offset = layout.get("Alt", (None, 0))
    if any(layout.get(k, (None,))[0] != "L" for k in ("Lat", "Lng")) or alt_type not in ("f", "e"):
        return
    # ArduPilot 4.4+ logs both receivers in one GPS format with an instance column.
    column = next((k for k in ("I", "Instance") if layout.get(k, (None,))[0] == "B"), None)
    instance = data[pos + layout[column][1]] if column else None
    role = "fused" if name == "POS" else "gps2" if name == "GPS2" or instance == 1 else "gps"
    receiver = "gnss_secondary" if role == "gps2" else "gnss"
    if "Status" in layout:
        if layout["Status"][0] != "B":
            return
        status = data[pos + layout["Status"][1]]
        if instance in (0, 1, None):
            r.gnss_fix(t, status, receiver)
        if status < 3:
            r.subsystem(t, "GNSS_FIX_LOSS", f"{name} receiver fix status {status}.", target_role=receiver)
            return
        if instance in (0, 1, None):
            r.gnss_hdop(t, bin_value(r, t, data, pos, layout, "HDop"), receiver)
    lat, lon = [struct.unpack_from("<i", data, pos + layout[k][1])[0] / 1e7 for k in ("Lat", "Lng")]
    alt = (struct.unpack_from("<f", data, pos + alt_offset)[0] if alt_type == "f" else
           struct.unpack_from("<i", data, pos + alt_offset)[0] / 100)
    r.position(t, lat, lon, alt, (msgid, instance), role if instance in (0, 1, None) else None)


BIN_NUMBERS = {"f": "f", "d": "d", "B": "B", "b": "b", "h": "h", "H": "H", "i": "i", "I": "I",
               "c": "h", "C": "H", "e": "i", "E": "I"}
# ArduPilot ERR subsystem codes (LogErrorSubsystem).
AP_ERR_SUBSYSTEMS = {1: "MAIN", 2: "RADIO", 3: "COMPASS", 4: "OPTFLOW", 5: "FAILSAFE_RADIO", 6: "FAILSAFE_BATT",
                     7: "FAILSAFE_GPS", 8: "FAILSAFE_GCS", 9: "FAILSAFE_FENCE", 10: "FLIGHT_MODE", 11: "GPS",
                     12: "CRASH_CHECK", 13: "FLIP", 14: "AUTOTUNE", 15: "PARACHUTES", 16: "EKFCHECK",
                     17: "FAILSAFE_EKFINAV", 18: "BARO", 19: "CPU", 20: "FAILSAFE_ADSB", 21: "TERRAIN",
                     22: "NAVIGATION", 23: "FAILSAFE_TERRAIN", 24: "EKF_PRIMARY", 25: "THRUST_LOSS_CHECK",
                     26: "FAILSAFE_SENSORS", 27: "FAILSAFE_LEAK", 28: "PILOT_INPUT", 29: "FAILSAFE_VIBE",
                     30: "INTERNAL_ERROR", 31: "FAILSAFE_DEADRECKON"}
AP_TEXT = re.compile(r"failsafe|ekf|compass|bad|prearm|crash|thrust|error|fail|critical|emergency|lost|glitch"
                     r"|vibe|clip|brownout|reboot", re.I)
AP_TEXT_ERROR = re.compile(r"crash|failsafe|critical|emergency|error|fail|lost|brownout", re.I)


def bin_value(r, t, data, pos, layout, key):
    """A numeric DataFlash column in its logged unit, or None when absent or not finite."""
    char, at = layout.get(key, (None, 0))
    if char not in BIN_NUMBERS:
        return None
    value = struct.unpack_from("<" + BIN_NUMBERS[char], data, pos + at)[0]
    if not math.isfinite(value):
        r.nonfinite_sample(t)
        return None
    return value / 100 if char in "cCeE" else value


def read_bin_system(r, t, name, data, pos, layout):
    def number(key):
        return bin_value(r, t, data, pos, layout, key)

    if name == "CTUN":
        alt, desired = number("Alt"), number("DAlt")
        if alt is not None and desired is not None:
            r.retain(t, (alt, desired), name, "local_enu", "climb")
        throttle = number("ThO")
        if throttle is not None:
            r.load(t, throttle=throttle)
    elif name in ("BAT", "CURR"):
        amps = number("Curr")
        if amps is not None:
            r.load(t, amps=amps / 100 if layout["Curr"][0] in "hi" else amps)
        if name == "CURR":
            return
        key = "Volt" if number("Volt") is not None else "VoltR"
        volts = number(key)
        if volts is not None and volts > 0:
            initial = r.first_voltage.setdefault((number("Inst") or 0, key), volts)
            if volts < initial * .82:
                r.subsystem(t, "BATTERY_SAG", f"Pack fell from {initial:g} to {volts:g} V.")
    elif name == "VIBE":
        vibes = [number(k) for k in ("VibeX", "VibeY", "VibeZ")]
        per_axis = "Clip0" in layout
        clips = [number(k) for k in (("Clip0", "Clip1", "Clip2") if per_axis else ("Clip",))]
        r.clipping(t, ("VIBE", number("IMU") or 0), [0 if c is None else c for c in clips], cumulative=True,
                   vibration=[v for v in vibes if v is not None])
        if any((v or 0) > VIBE_LIMIT_MPS2 for v in vibes) or (number("Clip0") or 0) > 0:
            r.subsystem(t, "HIGH_VIBRATION", "Vibration or clipping exceeded the bench threshold.")
    elif name.startswith("MAG"):
        if all(k in layout for k in ("MagX", "MagY", "MagZ")):
            r.magnetometer(t, (name, number("I") or 0), [number(k) for k in ("MagX", "MagY", "MagZ")])
    elif name == "ERR":
        subsystem, code = number("Subsys"), number("ECode")
        if subsystem is not None and code:
            # ECode 0 reports that the condition cleared.
            label = AP_ERR_SUBSYSTEMS.get(int(subsystem), f"subsystem {int(subsystem)}")
            r.subsystem(t, "FC_STATUSTEXT", f"ERR {label}: error code {int(code)}.", severity="error")
    elif layout.get("Message", (None,))[0] == "Z":
        at = pos + layout["Message"][1]
        message = text_field(data[at:at+64])
        if AP_TEXT.search(message):
            r.subsystem(t, "FC_STATUSTEXT", message, severity="error" if AP_TEXT_ERROR.search(message) else "warn")


ULOG_TYPES = dict(int8_t="b", uint8_t="B", char="c", bool="?", int16_t="h", uint16_t="H",
                  int32_t="i", uint32_t="I", float="f", int64_t="q", uint64_t="Q", double="d")
ULOG_FIELD = re.compile(r"(\w+)(?:\[(\d{1,6})\])? (\w+)")


def ulog_layout(form, nested=None):
    """Scalar field offsets. Arrays, padding and nested message types are skipped by their size."""
    offset = 0
    layout = {}
    for field in form.split(";"):
        field = field.strip()
        if not field:
            continue
        match = ULOG_FIELD.fullmatch(field)
        if not match:
            break
        count = int(match[2] or 1)
        if match[1] in ULOG_TYPES:
            fmt = "<" + ULOG_TYPES[match[1]]
            size = struct.calcsize(fmt)
            if match[1] == "float" and match[2] == "3" and match[3] == "position":
                for i, axis in enumerate("xyz"):
                    layout["position_" + axis] = (fmt, offset + 4*i)
            if not match[2]:
                layout[match[3]] = (fmt, offset)
            elif match[1] != "char" and not match[3].startswith("_") and count <= 16:
                # Short numeric arrays (clip counters, field vectors, control groups) by element.
                for i in range(count):
                    layout[f"{match[3]}[{i}]"] = (fmt, offset + size * i)
        else:
            size = nested(match[1]) if nested else None
            if size is None:
                break
        offset += size * count
    return layout


def ulog_sizes(forms):
    """Byte size of a message type from its format, resolving nested types once."""
    sizes = {}

    def size(name, depth=0):
        if name in ULOG_TYPES:
            return struct.calcsize("<" + ULOG_TYPES[name])
        if name in sizes:
            return sizes[name]
        if name not in forms or depth > 8:
            return None
        total = 0
        for field in forms[name].split(";"):
            field = field.strip()
            if not field:
                continue
            match = ULOG_FIELD.fullmatch(field)
            inner = size(match[1], depth + 1) if match else None
            if inner is None:
                return None
            total += inner * int(match[2] or 1)
        sizes[name] = total
        return total

    return size


def ulog_position(r, topic, ident, t, layout, payload, instance=0):

    def value(key):
        fmt, at = layout[key]
        v = struct.unpack_from(fmt, payload, 2 + at)[0]
        if not isinstance(v, (int, float)):
            raise ValueError("expected numeric position field")
        return v

    if topic == 'vehicle_attitude' and instance == 0 and all(f'q[{index}]' in layout for index in range(4)):
        quat = [value(f'q[{index}]') for index in range(4)]
        norm = math.sqrt(sum(item * item for item in quat))
        if not math.isfinite(norm) or norm < 1e-9:
            r.nonfinite_sample(t)
            return
        qw, qx, qy, qz = [item / norm for item in quat]
        angles = (math.atan2(2*(qw*qx+qy*qz), 1-2*(qx*qx+qy*qy)),
                  math.asin(max(-1, min(1, 2*(qw*qy-qz*qx)))),
                  math.atan2(2*(qw*qz+qx*qy), 1-2*(qy*qy+qz*qz)))
        r.attitudes.append((None, (t, *map(math.degrees, angles))))
    if topic == "battery_status" and "warning" in layout:
        level = value("warning")
        if level >= 2:
            r.subsystem(t, "BATTERY_SAG", f"PX4 battery warning level {level}.")
        return
    if topic in ("vehicle_local_position_setpoint", "trajectory_setpoint"):
        keys = list("xyz") if topic == "vehicle_local_position_setpoint" else ["position_" + a for a in "xyz"]
        if all(k in layout for k in keys):
            r.local_ned(t, *(value(k) for k in keys), ident, "target")
        return
    if topic == "vehicle_local_position":
        if {"x", "y", "z"} <= layout.keys() and all(value(k) for k in ("xy_valid", "z_valid") if k in layout):
            r.local_ned(t, value("x"), value("y"), value("z"), ident, "local")
        return
    if topic not in ("vehicle_global_position", "vehicle_gps_position", "sensor_gps"):
        return
    # Multi-instance receivers: instance 0 is the primary GNSS and instance 1 the secondary.
    if topic == "vehicle_global_position":
        role = "fused" if instance == 0 else None
    else:
        role = {0: "gps", 1: "gps2"}.get(instance)
    if "fix_type" in layout and value("fix_type") < 3:
        r.subsystem(t, "GNSS_FIX_LOSS", f"{topic} fix type {value('fix_type')}.",
                    target_role="gnss_secondary" if role == "gps2" else None)
        return
    if {"latitude_deg", "longitude_deg", "altitude_msl_m"} <= layout.keys():
        r.position(t, value("latitude_deg"), value("longitude_deg"), value("altitude_msl_m"), ident, role)
    elif {"lat", "lon", "alt"} <= layout.keys():
        scale = 1e7 if layout["lat"][0] == "<i" else 1
        vertical = 1000 if layout["alt"][0] == "<i" else 1
        r.position(t, value("lat") / scale, value("lon") / scale, value("alt") / vertical, ident, role)


def ulog_field(r, topic, instance, t, layout, payload):
    """Field pathology inputs: magnetometers, battery current, throttle, IMU clipping and GNSS quality."""

    def value(key):
        fmt, at = layout[key]
        return struct.unpack_from(fmt, payload, 2 + at)[0]

    def present(*keys):
        return all(k in layout for k in keys)

    vector = [f"magnetometer_ga[{i}]" for i in range(3)]
    if topic == "sensor_mag" and present("x", "y", "z"):
        r.magnetometer(t, (topic, instance), [value(k) for k in "xyz"])
    elif topic == "vehicle_magnetometer" and present(*vector):
        r.magnetometer(t, (topic, instance), [value(k) for k in vector])
    elif topic == "battery_status" and "current_a" in layout and instance == 0:
        amps = value("current_a")
        # PX4 reports -1 when the current is not measured.
        if amps >= 0 or not math.isfinite(amps):
            r.load(t, amps=amps)
    elif topic in ("actuator_controls_0", "actuator_controls") and "control[3]" in layout and instance == 0:
        r.load(t, throttle=value("control[3]"))
    elif topic in ("vehicle_imu_status", "sensor_accel"):
        prefix = "accel_clipping" if topic == "vehicle_imu_status" else "clip_counter"
        counts = [f"{prefix}[{i}]" for i in range(3)]
        vibe = [value("accel_vibration_metric")] if "accel_vibration_metric" in layout else []
        if present(*counts):
            r.clipping(t, (topic, instance), [value(k) for k in counts], cumulative=topic == "vehicle_imu_status",
                       vibration=vibe)
        elif vibe:
            r.clipping(t, (topic, instance), [], cumulative=True, vibration=vibe)
        high = bool(vibe) and math.isfinite(vibe[0]) and vibe[0] > VIBE_LIMIT_MPS2
        key = topic, instance
        if high and key not in r.vibe_high:
            r.subsystem(t, "HIGH_VIBRATION", f"{topic} accel vibration metric {vibe[0]:.1f} m/s².")
        if high:
            r.vibe_high.add(key)
        else:
            r.vibe_high.discard(key)
    elif topic in ("vehicle_gps_position", "sensor_gps") and "fix_type" in layout and instance in (0, 1):
        role = "gnss_secondary" if instance == 1 else "gnss"
        fix = value("fix_type")
        r.gnss_fix(t, fix, role)
        if fix >= 3 and "hdop" in layout:
            r.gnss_hdop(t, value("hdop"), role)


def ulog_param(r, payload, default):
    """P (parameter) or Q (default parameter: one extra default_types byte) as "<type> NAME" + value."""
    skip = 1 if default else 0
    n = payload[skip]
    if not n or len(payload) < skip + 1 + n + 4:
        raise ValueError("short parameter record")
    kind, _, key = payload[skip + 1 : skip + 1 + n].decode("ascii").partition(" ")
    raw = payload[skip + 1 + n : skip + 5 + n]
    if kind == "float":
        value = float32_value(struct.unpack("<f", raw)[0])
    elif kind == "int32_t":
        (value,) = struct.unpack("<i", raw)
    else:
        raise ValueError("unsupported parameter type")
    r.param(key, value, default=default)


def read_ulog(r):
    r.format = "px4_ulog"
    r.clock_guard = True
    data = r.data
    if len(data) < 16:
        r.issue(0, 0, "TRUNCATED_TAIL", "Incomplete ULog header", "error")
        return
    start = struct.unpack_from("<Q", data, 8)[0]
    r.time(start)
    r.summary.update(clock_basis="onboard_boot", header_timestamp_us=start)
    forms, layouts, topics, stamps = {}, {}, {}, {}
    size_of = ulog_sizes(forms)
    pos, t, limit = 16, 0.0, len(data)
    while pos + 3 <= limit:
        size, tag = struct.unpack_from("<Hc", data, pos)
        end = pos + 3 + size
        if end > limit:
            break
        payload = data[pos + 3 : end]
        name = tag.decode("ascii", "replace")
        try:
            if tag == b"F":
                topic, form = payload.decode("ascii").split(":", 1)
                if len(forms) >= 65536 and topic not in forms:
                    raise ValueError
                forms[topic] = form
                # A new definition can change any nested size, so recompute layouts lazily.
                layouts.clear()
                size_of = ulog_sizes(forms)
            elif tag == b"A":
                instance, ident = struct.unpack_from("<BH", payload)
                topic = payload[3:].decode("ascii")
                topics[ident] = topic, instance
                stamps.pop(ident, None)
            elif tag == b"D":
                (ident,) = struct.unpack_from("<H", payload)
                topic, instance = topics[ident]
                name = f"{topic}[{instance}]" if instance else topic
                layout = layouts.get(topic)
                if layout is None:
                    layout = layouts[topic] = ulog_layout(forms[topic], size_of)
                fmt, offset = layout.get("timestamp", (None, None))
                if fmt == "<Q":
                    (us,) = struct.unpack_from("<Q", payload, 2 + offset)
                    t = r.time(us)
                    if ident in stamps and us < stamps[ident]:
                        r.issue(pos + 5 + offset, t, "CLOCK_JUMP", f"{name} timestamp moved backwards")
                    stamps[ident] = us
                    ulog_position(r, topic, ident, t, layout, payload, instance)
                    ulog_field(r, topic, instance, t, layout, payload)
            elif tag == b"B":
                # Flag bits: compat[8], incompat[8], appended_offsets[3]. Bit 0 of incompat[0] is DATA_APPENDED.
                if len(payload) < 40:
                    raise ValueError
                incompat = payload[8:16]
                if incompat[0] & ~1 or any(incompat[1:]):
                    r.issue(pos, t, "UNSUPPORTED_FLAGS", "Unknown ULog incompatibility flags", "error")
                    r.record(name, t)
                    return
                appended = struct.unpack_from("<Q", payload, 16)[0]
                if incompat[0] & 1 and end <= appended < limit:
                    r.summary["appended_bytes"] = limit - appended
                    limit = appended
            elif tag == b"I":
                n = payload[0]
                if not n or len(payload) < n + 1:
                    raise ValueError
                name = "INFO " + text_field(payload[1 : 1 + n]).split()[-1]
            elif tag == b"M":
                n = payload[1]
                if not n or len(payload) < n + 2:
                    raise ValueError
                name = "INFO " + text_field(payload[2 : 2 + n]).split()[-1]
            elif tag in (b"P", b"Q"):
                ulog_param(r, payload, tag == b"Q")
            elif tag in (b"L", b"C"):
                # Logged text: level, (tag for C), timestamp, message. Identical messages are counted once.
                head = 9 if tag == b"L" else 11
                (us,) = struct.unpack_from("<Q", payload, head - 8)
                t = r.time(us)
                level = payload[0]
                if level in b"01234":
                    r.log_text(pos, t, payload[head:head + 256].decode("utf-8", "replace"),
                               "warn" if level == ord("4") else "error")
            elif tag == b"O":
                (duration,) = struct.unpack("<H", payload)
                r.issue(pos, t, "DROPOUT", f"Logger reported {duration} ms of lost data", start_s=t - duration / 1000)
        except (KeyError, IndexError, ValueError, UnicodeDecodeError, struct.error):
            r.issue(pos, t, "INVALID_RECORD", f"Invalid {tag!r} message or missing topic definition", "error")
        r.record(name, t)
        pos = end
    if pos < limit:
        r.issue(pos, t, "TRUNCATED_TAIL", "Incomplete ULog message", "error")
        r.truncated(pos, t, limit - pos)


def read_ocean(r):
    r.format = "netcdf3"
    for reader, label in ((read_argo_netcdf, "Argo"), (read_oceangliders_netcdf, "OceanGliders")):
        try:
            result = reader(r.data)
            break
        except (
            ValueError,
            KeyError,
            IndexError,
            TypeError,
            AttributeError,
            OverflowError,
            struct.error,
            RecursionError,
        ):
            continue
    else:
        r.issue(0, 0, "INVALID_PROFILE", "Unsupported or malformed NetCDF-3 ocean profile", "error")
        return
    profile = result["profile"]
    view = profile_view(profile)
    r.summary.update(
        profile_format=label,
        vertical_profile=view,
        summary_bytes=view["summary_bytes"],
        pressure_dbar=[level.get("pressure_dbar") for level in profile["levels"]],
        mark=result["mark"]["status"],
    )
    # Files without a node receipt get a local inspection receipt for this summary.
    receipt = profile["timestamps"].get("received_at")
    if receipt is None:
        receipt = time.time_ns() // 1_000_000
        result = envelope(profile, received_at=receipt)
    try:
        compact = compact_profile(result)
        r.summary.update(
            summary_bytes=len(compact), summary_hex=compact.hex(), summary_received_at_ms=receipt
        )
    except (ValueError, OverflowError, struct.error):
        view["summary_bytes"] = r.summary["summary_bytes"] = None
        r.issue(0, 0, "SUMMARY_RANGE", "Cast exceeds the compact profile representation")
    for i, level in enumerate(profile["levels"]):
        if level.get("depth_m") is not None:
            # A vertical section uses level order as its display axis when sample times are absent.
            r.position(i * .2, profile["location"]["lat_deg"], profile["location"]["lon_deg"],
                       -level["depth_m"], "depth section")
        for item in level["measurements"]:
            r.record(item["quantity"])
    if result["mark"]["status"] != "OK":
        r.issue(0, 0, "PROFILE_QC", result["mark"]["reason_code"])


def observation_row(row):
    if not isinstance(row, dict):
        return None
    envelope = row.get("envelope", row)
    if not isinstance(envelope, dict):
        return None
    obs = envelope.get("observation", envelope)
    if not isinstance(obs, dict):
        return None
    if not obs.keys() & {"platform_id", "source", "node_id", "vertical_profile", "lat_deg", "observed_at_us"}:
        return None
    return obs


def read_text(r):
    try:
        text = r.data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return
    stream = io.StringIO(text, newline="")
    lead = text.lstrip()[:1]
    if lead == "{":
        offset = 3 if r.data.startswith(b"\xef\xbb\xbf") else 0
        for line in stream:
            if line.strip():
                try:
                    obs = observation_row(json.loads(line, parse_constant=reject_constant))
                except (ValueError, RecursionError):
                    obs = None
                if obs is None:
                    if r.format == "unknown_raw":
                        return
                    r.issue(offset, 0, "INVALID_OBSERVATION", "Malformed JSON observation", "error")
                else:
                    r.format = "jsonl"
                    record_observation(r, obs, offset)
            offset += len(line.encode())
    elif "," in text.partition("\n")[0]:
        line_offset = 3 if r.data.startswith(b"\xef\xbb\xbf") else 0

        def lines():
            nonlocal line_offset
            for line in stream:
                line_offset += len(line.encode())
                yield line

        reader = csv.DictReader(lines(), strict=True)
        try:
            headers = reader.fieldnames or []
            if (
                not observation_row(dict.fromkeys(headers))
                or len(headers) < 2
                or len(set(headers)) != len(headers)
            ):
                return
            row_start = line_offset
            for row in reader:
                if None in row or None in row.values():
                    if r.format == "unknown_raw":
                        return
                    r.issue(row_start, 0, "INVALID_OBSERVATION", "CSV column count changed", "error")
                else:
                    r.format = "csv"
                    record_observation(r, row, row_start)
                row_start = line_offset
        except csv.Error:
            if r.format == "csv":
                r.issue(0, 0, "INVALID_OBSERVATION", f"Malformed CSV near line {reader.line_num}", "error")


def reject_constant(value):
    raise ValueError("nonfinite JSON number")


def record_observation(r, obs, byte_offset):
    name = obs.get("source") or obs.get("platform_id") or obs.get("node_id") or "Observation"
    source = (str(obs.get("platform_id") or obs.get("node_id") or ""), str(name))
    t = 0.0
    for field, scale in (("received_at_ms", 1000), ("observed_at_us", 1)):
        raw = obs.get(field)
        if raw is None:
            continue
        try:
            us = int(raw) * scale
            if abs(us) < 2**63:
                t = r.time(us)
                r.summary["clock_basis"] = field
                break
        except (TypeError, ValueError, OverflowError):
            pass
    if r.first_us is None:
        t = r.primary.count * .2
    elif r.primary.last and source == r.primary.source:
        previous = r.primary.last[0]
        if t < previous:
            r.issue(byte_offset, t, "CLOCK_JUMP", "Observation timestamp moved backwards")
        elif t - previous >= 2:
            r.issue(byte_offset, t, "ABSENCE_WINDOW", f"No position records for {t - previous:.3f}s",
                    start_s=previous, channel=source)
    timing = {key: obs[key] for key in ('clock_skew_ms', 'sampling_window_ms') if key in obs}
    if timing:
        if any(finite(value) is None or abs(value) > 1e9 for value in timing.values()) or timing.get('sampling_window_ms', 0) < 0:
            r.issue(byte_offset, t, 'INVALID_EXPOSURE', 'Invalid sensor timing')
        elif len(r.exposures) < 100000:
            r.exposures[source, t] = timing
        else:
            r.truncated(byte_offset, t, 1)
    if 'twin_sample' in obs:
        sample = obs['twin_sample']
        if len(r.twin_samples) >= 100000:
            r.truncated(byte_offset, t, 1)
        elif (not isinstance(sample, dict) or not sample or set(sample)-{'real_rpy_deg','u_norm','thrust_n'}
              or any(not isinstance(values, list) or not 1 <= len(values) <= 64 or
                     any(type(value) not in (float,int) or not -1e9 <= value <= 1e9 for value in values)
                     for values in sample.values())):
            r.issue(byte_offset, t, 'INVALID_OBSERVATION', 'Invalid twin sample', 'error')
        else:
            r.twin_samples[source, t] = sample
    r.position(t, obs.get("lat_deg"), obs.get("lon_deg"), obs.get("alt_m"), source)
    r.record(str(name)[:160], t)


def inspect_log(data, filename="capture.log", *, paired=True):
    if len(data) > MAX_LOG:
        raise ValueError("log exceeds 32 MiB")
    name = PurePosixPath(filename.replace("\\", "/")).name
    name = "".join(c for c in name if c.isprintable())[:255] or "capture.log"
    r = Report(data, name)
    if data.startswith(ULOG_MAGIC):
        read_ulog(r)
    elif data.startswith((b"CDF\x01", b"CDF\x02")):
        read_ocean(r)
    elif data.startswith(b"\xa3\x95"):
        read_bin(r)
    elif data[8:9] in (b"\xfe", b"\xfd") and (tlog_chain(data) or not raw_mavlink(data)):
        read_tlog(r)
    elif raw_mavlink(data):
        read_tlog(r, stamped=False)
    else:
        read_text(r)
    return r.finish(paired)
