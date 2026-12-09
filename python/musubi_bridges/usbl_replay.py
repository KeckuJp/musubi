"""Deterministic replay of saved USBL acoustic fixes from one or more surface motherships.

Read-only and stdlib-only. Input is JSONL; output is per-fix dictionaries, explicit gap records,
line-numbered refusals and detached ``observation_extension`` NDJSON lines whose keys come from
``crates/field-contracts/data/uxv-field-registry-v1.json`` (namespace ``subsurface.uuv``).

Each acoustic channel is the pair ``(mothership_id, transponder_id)``. Two ships may reuse the
same transponder slot label for different vehicles; the pair keeps their tracks apart. A slot
label heard by more than one ship without a binding to a vehicle is flagged
``ambiguous_transponder_id`` and is not ingested as a vehicle position.

Geometry convention: ``bearing_deg`` is clockwise from true north at the transceiver and
``elevation_deg`` is measured from the horizontal, negative below it. Local fixes may instead give
``east_m``/``north_m``/``depth_m`` relative to the transceiver. Depth is positive down and is
relative to the transceiver, which is assumed to sit at the sea surface.
"""
import hashlib
import json
import math

from .common import BridgeStats, Refusal, number, position
from .sidecar import SidecarBuffer, make_artifact_ref, make_episode_annotation

NAMESPACE = "subsurface.uuv"
SEMANTIC_VERSION = "1.0.0"
SIGMA_STATISTIC_KIND = "cep_1sigma_slant_projected"
TRANSFORMER_ID = "usbl_slant_projection"
TRANSFORMER_VERSION = "1.0.0"
CLOCK_BASES = ("gps_locked", "gps_suspect", "rtc_set_once", "boot_relative_offset_estimated",
               "host_received", "boot_relative", "unknown")
LATE_REASON = "clock_skew_or_acoustic_delay"
AMBIGUOUS_REASON = "ambiguous_transponder_id"
BLACKOUT_REASON = "acoustic_blackout"
MAX_LOCAL_OFFSET_M = 10000.0
_WGS84_A = 6378137.0
_WGS84_E2 = 0.00669437999014


def _reject_constant(value):
    raise Refusal("nonfinite_json")


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode()


def _sha256(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _check_label(value, name):
    """Identifier-safe label; ``/`` is reserved as the channel separator."""
    if (not isinstance(value, str) or not value or len(value) > 128
            or not all(ch.isascii() and (ch.isalnum() or ch in "_-.:") for ch in value)):
        raise Refusal(f"invalid_{name}")
    return value


def _label(record, key):
    return _check_label(record.get(key), key)


def _round6(value):
    """Stable decimal text for derived sidecar values."""
    return round(value, 6)


def _millis(record, key):
    value = record.get(key)
    if type(value) is not int or value < 0:
        raise Refusal(f"invalid_{key}")
    return value


def _optional_number(record, key):
    return None if record.get(key) is None else number(record[key])


def _offset_to_geodetic(lat_deg, lon_deg, east_m, north_m):
    """Small-offset local ENU to WGS84 using the meridian and prime-vertical radii."""
    lat = math.radians(lat_deg)
    if math.hypot(east_m, north_m) > MAX_LOCAL_OFFSET_M or abs(lat) >= math.radians(85):
        raise Refusal("outside_local_enu_approximation")
    factor = 1 - _WGS84_E2 * math.sin(lat) ** 2
    meridian = _WGS84_A * (1 - _WGS84_E2) / factor ** 1.5
    prime = _WGS84_A / math.sqrt(factor)
    lon = lon_deg + math.degrees(east_m / (prime * math.cos(lat)))
    return lat_deg + math.degrees(north_m / meridian), (lon + 180) % 360 - 180


def _geometry(record, slant):
    bearing_opt = None if record.get("bearing_deg") is None else number(record["bearing_deg"])
    elevation_opt = None if record.get("elevation_deg") is None else number(record["elevation_deg"])
    if bearing_opt is not None and not 0 <= bearing_opt <= 360:
        raise Refusal("invalid_geometry")
    if elevation_opt is not None and not -90 <= elevation_opt <= 90:
        raise Refusal("invalid_geometry")
    if all(record.get(k) is not None for k in ("east_m", "north_m", "depth_m")):
        east, north, depth = (number(record[k]) for k in ("east_m", "north_m", "depth_m"))
        basis = "local_offset"
    elif bearing_opt is not None and elevation_opt is not None:
        horizontal = slant * math.cos(math.radians(elevation_opt))
        east = horizontal * math.sin(math.radians(bearing_opt))
        north = horizontal * math.cos(math.radians(bearing_opt))
        depth = -slant * math.sin(math.radians(elevation_opt))
        basis = "bearing_elevation"
    else:
        raise Refusal("missing_geometry")
    if depth < 0:
        raise Refusal("invalid_geometry")
    return east, north, depth, basis, bearing_opt, elevation_opt


class UsblReplayEngine:
    """Replay acoustic fixes; never transmits, and never merges two acoustic channels."""

    def __init__(self, channel_bindings=None, *, gap_threshold_ms=5000, range_sigma_m=0.1,
                 client=None, platform_prefix="uuv", sidecar_sink=None):
        if type(gap_threshold_ms) is not int or gap_threshold_ms <= 0:
            raise ValueError("gap_threshold_ms must be a positive integer")
        if number(range_sigma_m) < 0:
            raise ValueError("range_sigma_m must be non-negative")
        self.bindings = {}
        for (ship, transponder), vehicle in dict(channel_bindings or {}).items():
            channel = (_check_label(ship, "mothership_id"),
                       _check_label(transponder, "transponder_id"))
            self.bindings[channel] = _check_label(vehicle, "vehicle_id")
        self.gap_threshold_ms = gap_threshold_ms
        self.range_sigma_m = float(range_sigma_m)
        self.client = client
        self.platform_prefix = platform_prefix
        self.stats = BridgeStats()
        self.sidecar = SidecarBuffer(sink=sidecar_sink)
        config = dict(gap_threshold_ms=gap_threshold_ms, range_sigma_m=self.range_sigma_m,
                      sigma_statistic_kind=SIGMA_STATISTIC_KIND)
        self.configuration_digest = _sha256(_canonical(config))

    @property
    def sidecar_lines(self):
        return self.sidecar.lines

    def drain_sidecar_ndjson(self):
        return self.sidecar.drain_ndjson()

    # -- input ---------------------------------------------------------------------------------

    def replay_jsonl(self, lines, *, end_ms=None):
        records = []
        refusals = []
        for index, line in enumerate(lines, 1):
            try:
                record = json.loads(line, parse_constant=_reject_constant)
                if not isinstance(record, dict):
                    raise Refusal("invalid_record")
                records.append((index, record))
            except Refusal as exc:
                refusals.append(dict(line=index, reason=str(exc)))
            except (ValueError, TypeError, RecursionError):
                refusals.append(dict(line=index, reason="invalid_json"))
        result = self.replay(records, end_ms=end_ms)
        result["refusals"] = sorted(refusals + result["refusals"], key=lambda r: r["line"])
        return result

    def replay(self, records, *, end_ms=None):
        """Replay ``records`` (dicts, or ``(line, dict)`` pairs) in arrival order."""
        numbered = [r if isinstance(r, tuple) else (i, r) for i, r in enumerate(records, 1)]
        refusals = []
        parsed = []
        for line, record in numbered:
            self.stats.frames_seen += 1
            try:
                parsed.append(self._parse(line, record))
            except Refusal as exc:
                self.stats.refuse(str(exc))
                refusals.append(dict(line=line, reason=str(exc)))
        # A slot label heard by two ships is ambiguous unless every such channel is bound.
        ships_by_slot = {}
        for fix in parsed:
            ships_by_slot.setdefault(fix["transponder_id"], set()).add(fix["mothership_id"])
        fixes, gaps, lines = [], [], []
        last_seen = {}
        for fix in parsed:
            channel = fix["channel"]
            if fix["vehicle_id"] is None and len(ships_by_slot[fix["transponder_id"]]) > 1:
                fix["reason"] = AMBIGUOUS_REASON
            previous = last_seen.get(channel)
            if previous is not None and fix["observed_at_ms"] < previous:
                fix["late"] = True
                fix["flags"].append(LATE_REASON)
            elif previous is not None and fix["observed_at_ms"] - previous > self.gap_threshold_ms:
                gaps.append(self._gap(fix, previous, fix["observed_at_ms"]))
            if fix["acoustic_one_way_delay_ms"] < 0 and LATE_REASON not in fix["flags"]:
                fix["flags"].append(LATE_REASON)
            if previous is None or fix["observed_at_ms"] > previous:
                last_seen[channel] = fix["observed_at_ms"]
            fix["sequence"] = len(fixes)
            fixes.append(fix)
            self._ingest(fix)
        if end_ms is not None:
            for channel, previous in sorted(last_seen.items()):
                if end_ms - previous > self.gap_threshold_ms:
                    sample = next(f for f in fixes if f["channel"] == channel)
                    gaps.append(self._gap(sample, previous, end_ms, trailing=True))
        for fix in fixes:
            lines.extend(self._observation_lines(fix))
        for gap in gaps:
            lines.append(self._gap_line(gap))
        episode_lines = self._episode_lines(fixes, gaps)
        self.sidecar.emit_lines(lines)
        self.sidecar.emit_lines(episode_lines)
        return dict(
            fixes=fixes,
            gaps=gaps,
            refusals=refusals,
            ndjson_lines=lines,
            episode_lines=episode_lines,
        )

    def _parse(self, line, record):
        ship, slot = _label(record, "mothership_id"), _label(record, "transponder_id")
        bound = self.bindings.get((ship, slot))
        vehicle = record.get("vehicle_id")
        if vehicle is not None:
            vehicle = _label(record, "vehicle_id")
            if bound is not None and bound != vehicle:
                raise Refusal("binding_conflict")
        vehicle = vehicle or bound
        observed, received = _millis(record, "observed_at_ms"), _millis(record, "received_at_ms")
        clock = record.get("clock_basis", "unknown")
        if clock not in CLOCK_BASES:
            raise Refusal("invalid_clock_basis")
        slant = number(record.get("slant_range_m"))
        angular = number(record.get("angular_sigma_deg"))
        range_sigma = _optional_number(record, "range_sigma_m")
        range_sigma = self.range_sigma_m if range_sigma is None else range_sigma
        if slant <= 0 or angular < 0 or range_sigma < 0:
            raise Refusal("invalid_range_or_sigma")
        sound_speed = _optional_number(record, "sound_speed_mps")
        if sound_speed is not None and not 1300 <= sound_speed <= 1800:
            raise Refusal("invalid_sound_speed")
        basis = record.get("sound_speed_basis")
        if basis is not None:
            basis = _label(record, "sound_speed_basis")
        ship_position = position(record.get("mothership_lat_deg"), record.get("mothership_lon_deg"))
        east, north, depth, geometry, bearing_deg, elevation_deg = _geometry(record, slant)
        error_orientation_deg = _optional_number(record, "error_orientation_deg")
        if error_orientation_deg is not None and not 0.0 <= error_orientation_deg <= 360.0:
            raise Refusal("invalid_geometry")
        lat, lon = _offset_to_geodetic(ship_position["lat_deg"], ship_position["lon_deg"],
                                       east, north)
        cross_range = slant * math.radians(angular)
        sigma = math.hypot(range_sigma, cross_range)
        return dict(
            line=line, channel=f"{ship}/{slot}", mothership_id=ship, transponder_id=slot,
            vehicle_id=vehicle, reason=None, late=False, flags=[], observed_at_ms=observed,
            received_at_ms=received, acoustic_one_way_delay_ms=received - observed,
            clock_basis=clock, slant_range_m=slant, geometry_basis=geometry,
            bearing_deg=bearing_deg, elevation_deg=elevation_deg,
            error_orientation_deg=error_orientation_deg,
            depth_given="depth_m" in record and geometry == "local_offset",
            east_m=east, north_m=north, depth_m=depth, lat_deg=lat, lon_deg=lon, alt_m=-depth,
            sigma_m=sigma, error_major_m=max(range_sigma, cross_range),
            error_minor_m=min(range_sigma, cross_range), sigma_statistic_kind=SIGMA_STATISTIC_KIND,
            sound_speed_mps=sound_speed, sound_speed_basis=basis,
            raw_digest=_sha256(_canonical(record)))

    def _gap(self, fix, start_ms, end_ms, trailing=False):
        return dict(kind="negative_observation", reason=BLACKOUT_REASON, channel=fix["channel"],
                    mothership_id=fix["mothership_id"], transponder_id=fix["transponder_id"],
                    vehicle_id=fix["vehicle_id"], start_ms=start_ms, end_ms=end_ms,
                    gap_ms=end_ms - start_ms, trailing=trailing, raw_digest=fix["raw_digest"])

    # -- local node ingest (surface-projected positions only) -----------------------------------

    def _ingest(self, fix):
        if self.client is None or fix["late"] or fix["reason"] is not None:
            return
        platform = fix["vehicle_id"] or f"{self.platform_prefix}-{fix['mothership_id']}-" \
                                         f"{fix['transponder_id']}"
        fields = dict(platform_id=platform, platform_domain="subsurface", adapter="usbl-replay",
                      source=fix["channel"], lat_deg=fix["lat_deg"], lon_deg=fix["lon_deg"],
                      alt_m=fix["alt_m"], alt_datum="sea_surface_acoustic",
                      sigma_m=fix["sigma_m"], clock_basis=fix["clock_basis"],
                      observed_at_us=fix["observed_at_ms"] * 1000,
                      time_confidence=0.5 if fix["flags"] else 1.0,
                      received_at_ms=fix["received_at_ms"])
        try:
            reply = self.client.ingest(**fields)
            if not isinstance(reply, dict) or reply.get("ok") is not True:
                raise ValueError("node refused request")
        except (OSError, ValueError):
            self.stats.node_errors += 1
            return
        self.stats.observations_ingested += 1

    # -- detached sidecar export ---------------------------------------------------------------

    @staticmethod
    def _quality(fix):
        flags = []
        if LATE_REASON in fix["flags"]:
            flags.append("clock_skew")
        if fix["sound_speed_basis"] in (None, "assumed_constant"):
            flags.append("calibration_unknown")
        return ("suspect" if fix["reason"] or fix["flags"] else "good"), flags

    def _record(self, fix, semantic_id, value_kind, value, unit, *, derived=False, missing=None,
                time_ms=None, quality=None):
        status, flags = self._quality(fix) if quality is None else quality
        record = dict(
            schema_version="1", namespace=NAMESPACE, semantic_id=semantic_id,
            semantic_version=SEMANTIC_VERSION,
            event_time_ns=(fix["observed_at_ms"] if time_ms is None else time_ms) * 1_000_000,
            clock_basis=fix["clock_basis"],
            source=dict(source_id=fix["channel"], sensor_location="usbl_transceiver"),
            observation_kind="derived" if derived else "raw", value_kind=value_kind,
            value=None if value is None else dict(type=value_kind, value=value),
            missing=missing if value is None else None, unit=unit, resolution=None,
            valid_range=None, quality=dict(status=status, score=None, flags=sorted(flags)),
            raw_artifacts=[dict(digest=fix["raw_digest"], media_type="application/x-ndjson",
                                role="raw_input")],
            transformer=dict(transformer_id=TRANSFORMER_ID, transformer_version=TRANSFORMER_VERSION,
                             configuration_digest=self.configuration_digest) if derived else None)
        if value is None and missing is None:
            record["missing"] = dict(reason="not_observed")
        return json.dumps(dict(record_type="observation_extension", record=record),
                          separators=(",", ":"), allow_nan=False)

    def _observation_lines(self, fix):
        rounded = _round6
        out = [
            self._record(fix, "mothership_id", "text", fix["mothership_id"], None),
            self._record(fix, "transponder_beacon_id", "text", fix["transponder_id"], None),
            self._record(fix, "usbl_slant_range_m", "f64", fix["slant_range_m"], "m"),
            self._record(fix, "usbl_error_major_m", "f64", rounded(fix["error_major_m"]), "m",
                         derived=True),
            self._record(fix, "usbl_error_minor_m", "f64", rounded(fix["error_minor_m"]), "m",
                         derived=True),
            self._record(fix, "sigma_statistic_kind", "text", fix["sigma_statistic_kind"], None),
            self._record(fix, "sound_speed_applied_mps", "f64", fix["sound_speed_mps"], "m/s"),
            self._record(fix, "sound_speed_basis", "text", fix["sound_speed_basis"], None),
            self._record(fix, "acoustic_one_way_delay_ms", "f64",
                         float(fix["acoustic_one_way_delay_ms"]), "ms", derived=True),
        ]
        if fix["depth_given"]:
            out.append(self._record(fix, "depth_positive_down_m", "f64", fix["depth_m"], "m"))
        if fix.get("bearing_deg") is not None:
            out.append(self._record(fix, "usbl_bearing_deg", "f64", fix["bearing_deg"], "deg"))
        if fix.get("elevation_deg") is not None:
            out.append(self._record(fix, "usbl_elevation_deg", "f64", fix["elevation_deg"], "deg"))
        if fix.get("error_orientation_deg") is not None:
            out.append(self._record(
                fix, "usbl_error_orientation_deg", "f64", fix["error_orientation_deg"], "deg"
            ))
        return out

    def _episode_lines(self, fixes, gaps):
        out = []
        for idx, gap in enumerate(gaps):
            out.append(make_episode_annotation(
                episode_id=(
                    f"usbl_blackout_{gap['mothership_id']}_{gap['transponder_id']}"
                    f"_{idx}_{gap['start_ms']}_{gap['end_ms']}"
                ),
                window_start_ns=gap["start_ms"] * 1_000_000,
                window_end_ns=gap["end_ms"] * 1_000_000,
                taxonomy_namespace=NAMESPACE,
                taxonomy_version=SEMANTIC_VERSION,
                label="acoustic_blackout",
                annotation_kind="observation",
                certainty="suspected",
                label_source={"kind": "post_run_inspection"},
                annotator_id="musubi_bridges.usbl_replay",
                evidence=[make_artifact_ref(gap["raw_digest"], "application/x-ndjson", "raw_input")],
            ))

        colliding_by_slot = {}
        for fix in fixes:
            if fix["reason"] == AMBIGUOUS_REASON:
                colliding_by_slot.setdefault(fix["transponder_id"], []).append(fix)
        for slot in sorted(colliding_by_slot):
            slot_fixes = colliding_by_slot[slot]
            start_ms = min(f["observed_at_ms"] for f in slot_fixes)
            end_ms = max(f["observed_at_ms"] for f in slot_fixes)
            digests = list(dict.fromkeys(f["raw_digest"] for f in slot_fixes))
            out.append(make_episode_annotation(
                episode_id=f"usbl_slot_collision_{slot}_{start_ms}_{end_ms}",
                window_start_ns=start_ms * 1_000_000,
                window_end_ns=end_ms * 1_000_000,
                taxonomy_namespace=NAMESPACE,
                taxonomy_version=SEMANTIC_VERSION,
                label="transponder_slot_collision",
                annotation_kind="cause_candidate",
                certainty="ambiguous",
                label_source={"kind": "post_run_inspection"},
                annotator_id="musubi_bridges.usbl_replay",
                evidence=[make_artifact_ref(d, "application/x-ndjson", "raw_input") for d in digests],
            ))

        runs_by_channel = {}
        active_run = {}
        for fix in fixes:
            ch = (fix["mothership_id"], fix["transponder_id"])
            uncalibrated = fix["sound_speed_basis"] in (None, "assumed_constant")
            if uncalibrated:
                if ch not in active_run:
                    run = []
                    runs_by_channel.setdefault(ch, []).append(run)
                    active_run[ch] = run
                active_run[ch].append(fix)
            else:
                active_run.pop(ch, None)
        for (ship, slot) in sorted(runs_by_channel):
            for idx, run in enumerate(runs_by_channel[(ship, slot)]):
                start_ms = min(f["observed_at_ms"] for f in run)
                end_ms = max(f["observed_at_ms"] for f in run)
                digests = list(dict.fromkeys(f["raw_digest"] for f in run))
                out.append(make_episode_annotation(
                    episode_id=f"usbl_uncalibrated_svp_{ship}_{slot}_{idx}_{start_ms}_{end_ms}",
                    window_start_ns=start_ms * 1_000_000,
                    window_end_ns=end_ms * 1_000_000,
                    taxonomy_namespace=NAMESPACE,
                    taxonomy_version=SEMANTIC_VERSION,
                    label="sound_speed_basis_uncalibrated",
                    annotation_kind="observation",
                    certainty="suspected",
                    label_source={"kind": "post_run_inspection"},
                    annotator_id="musubi_bridges.usbl_replay",
                    evidence=[
                        make_artifact_ref(d, "application/x-ndjson", "raw_input") for d in digests
                    ],
                ))
        return out

    def _gap_line(self, gap):
        fix = dict(channel=gap["channel"], clock_basis="unknown", observed_at_ms=gap["start_ms"],
                   raw_digest=gap["raw_digest"])
        detail = f"{BLACKOUT_REASON} gap_ms={gap['gap_ms']}"
        return self._record(fix, "usbl_slant_range_m", "f64", None, "m",
                            missing=dict(reason="unknown", detail=detail),
                            time_ms=gap["start_ms"] + self.gap_threshold_ms,
                            quality=("unknown", []))

    @staticmethod
    def ndjson_text(result):
        return "".join(line + "\n" for line in result["ndjson_lines"])

    @staticmethod
    def episode_ndjson_text(result):
        return "".join(line + "\n" for line in result.get("episode_lines", ()))

    @staticmethod
    def sidecar_ndjson_text(result):
        combined = list(result["ndjson_lines"]) + list(result.get("episode_lines", ()))
        return "".join(line + "\n" for line in combined)
