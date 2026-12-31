"""Read-only evidence projections. Keep capture facts separate from derived claims."""
from copy import deepcopy
import hashlib
import json
import math
import re

from .multiscale_observability import (
    _DOMAINS, _MODALITIES, _finite, _integer, _text, _valid_refs, multi_scale_observability_mark,
)

_DATUM = ("unspecified", "wgs84_ellipsoid_hae", "msl_geoid", "agl_ground", "relative_home",
          "depth_below_surface", "pressure_standard")
_MODELS = ("unspecified", "gsigeo2011_jgd2011", "egm96", "egm2008", "declared_separation")
_ROLES = dict(small_uav="air", tethered_uav="air", stratospheric_haps="air",
              ground_fixed_radio="ground", ground_mobile_radio="ground", surface_vessel="surface",
              subsurface_vehicle="subsurface", spacecraft="space", reference_station=None)
_U64 = 2**64 - 1
_I64 = 2**63 - 1


def _mark(kind, reasons=(), *, invalid=None, **details):
    return dict(status="INVALID" if invalid else "DEGRADED" if reasons else "OK",
                reason_code=invalid or "|".join(reasons) or kind + "-verified",
                provenance=[kind + "-v1"], **details)


def _valid(value, rule):
    if isinstance(rule, tuple):
        return value in rule
    if rule == "i64":
        return _integer(value, -2**63, _I64)
    if rule == "text":
        return _text(value)
    if rule == "string":
        return isinstance(value, str) and not any(0xD800 <= ord(c) <= 0xDFFF for c in value)
    if rule == "digests":
        return isinstance(value, list) and all(_valid(d, "sha") for d in value)
    if rule == "flag":
        return type(value) is bool
    if rule in ("sha", "signature"):
        return isinstance(value, str) and bool(re.fullmatch(
            r"[0-9a-f]{64}" if rule == "sha" else r"[0-9a-f]{128}", value))
    if rule in ("number", "positive", "sigma"):
        return _finite(value) and (rule == "number" or (value > 0 if rule == "positive" else value >= 0))
    if rule == "mv":
        return _integer(value, 0, 1_000_000) and value != 65535
    return _integer(value, 0, {"utc": _I64, "u64": _U64, "u32": 2**32-1, "coverage": 1000, "pct": 100}[rule])


def _fields(data, required, optional=None):
    optional = optional or {}
    return (isinstance(data, dict) and data.keys() <= required.keys() | optional.keys()
            and all(_valid(data.get(k), rule) for k, rule in required.items())
            and all(data.get(k) is None or _valid(data[k], rule) for k, rule in optional.items()))


def _wire(domain, name, record, mark):
    if domain not in _DOMAINS:
        raise ValueError("invalid platform_domain")
    if mark["status"] == "INVALID":
        raise ValueError(mark["reason_code"])
    return {"platform_domain": domain, name: deepcopy(record)}


def vertical_position_mark(domain, context):
    kind = "vertical-position"
    invalid = _mark(kind, invalid="invalid-vertical-position-context")
    if not _fields(context, dict(node_role=tuple(_ROLES), horizontal_crs="text"),
                   dict(alt_m="number", vertical_datum=_DATUM, geoid_model=_MODELS,
                        geoid_separation_m="number", mesh_layer_step_m="positive", mesh_base_msl_m="number")):
        return invalid
    if domain not in _DOMAINS or _ROLES[context["node_role"]] not in (None, domain):
        return _mark(kind, invalid="node-role-domain-mismatch")
    if re.search(r"[;|\x00-\x1f\x7f-\x9f]", context["horizontal_crs"]):
        return invalid
    alt, datum = context.get("alt_m"), context.get("vertical_datum") or "unspecified"
    step, base = context.get("mesh_layer_step_m"), context.get("mesh_base_msl_m")
    if alt is None:
        return _mark(kind, ["field-missing:alt"])
    if datum == "unspecified":
        return _mark(kind, ["vertical-datum-unspecified"])
    provenance = "direct-msl"
    if datum == "wgs84_ellipsoid_hae":
        if context.get("geoid_separation_m") is None or context.get("geoid_model") in (None, "unspecified"):
            return _mark(kind, ["geoid-separation-missing"])
        alt = float(alt) - float(context["geoid_separation_m"])
        provenance = "converted-hae-to-msl"
    elif datum != "msl_geoid":
        return _mark(kind, ["msl-conversion-reference-missing"] if step is not None else [])
    if not _finite(alt):
        return invalid
    layer = None
    if step is not None and base is not None:
        index = (float(alt) - float(base)) / step
        if not -2**63 <= index < 2**63:
            return invalid
        layer = math.floor(index)
    return _mark(kind, msl_alt_m=alt, layer_index=layer, conversion_provenance=provenance)


def vertical_position_wire(domain, context):
    result = _wire(domain, "vertical_context", context, vertical_position_mark(domain, context))
    result["alt_m"] = result["vertical_context"].pop("alt_m", None)
    return result


def _observability_reasons(o):
    """None means invalid. Otherwise preserve the physical MARK reason order."""
    required = dict(subject_id="text", sensor_id="text", modality=_MODALITIES, pipeline_modality=_MODALITIES,
                    radiometric_basis=("raw", "calibrated", "vendor_autocorrected", "not_applicable"),
                    nuc_state=("not_applicable", "idle", "in_progress", "unknown"), candidate_count="u32",
                    disposition=("candidate_observed", "no_candidate_in_observable_region", "abstain"),
                    requires_quantitative_temperature="flag", self_occluded="flag", time_coupled="flag",
                    window_fouling_or_wetting="flag", thermal_contrast_collapsed="flag")
    ids = ("calibration_id", "threshold_calibration_id")
    if not isinstance(o, dict) or any(o.get(k) is not None and not isinstance(o[k], str) for k in ids):
        return None
    if not _fields({k: v for k, v in o.items() if k not in ids}, required,
                   dict(sof_monotonic_ns="u64", slant_range_m="positive", effective_ifov_rad="positive",
                        projected_target_extent_m="sigma", min_detectable_extent_px="positive",
                        observed_snr_db="number", min_detectable_snr_db="number")):
        return None
    modality, nuc, basis = o["modality"], o["nuc_state"], o["radiometric_basis"]
    thermal = modality.startswith("thermal")
    abstain = o["disposition"] == "abstain"
    if (modality != o["pipeline_modality"] or thermal == (nuc == "not_applicable")
            or (o["requires_quantitative_temperature"] and
                (modality != "thermal_lwir_radiometric" or basis != "calibrated"))
            or (modality == "thermal_lwir_normalized" and basis == "calibrated")
            or (not abstain and bool(o["candidate_count"]) != (o["disposition"] == "candidate_observed"))):
        return None
    reasons = [code for fault, code in (
        (o["time_coupled"] and o.get("sof_monotonic_ns") is None, "sof-timestamp-missing"),
        (o["self_occluded"], "self-occluded"), (nuc == "in_progress", "nuc-in-progress"),
        (thermal and nuc == "unknown", "nuc-state-unknown"),
        (o["window_fouling_or_wetting"], "window-fouling-or-wetting"),
        (o["thermal_contrast_collapsed"], "thermal-contrast-collapsed"),
        (basis == "vendor_autocorrected", "radiometric-vendor-autocorrected"),
        (not _text(o.get(ids[0])), "calibration-missing"),
        (not _text(o.get(ids[1])), "observability-threshold-uncalibrated")) if fault]
    sonar = modality == "acoustic_sonar"
    keys = (("observed_snr_db", "min_detectable_snr_db") if sonar else
            ("projected_target_extent_m", "min_detectable_extent_px", "effective_ifov_rad"))
    if o.get("slant_range_m") is None:
        reasons.append("slant-range-unknown")
    elif any(o.get(k) is None for k in keys):
        if "calibration-missing" not in reasons:
            reasons.append("calibration-missing")
    else:
        footprint = 1 if sonar else float(o["slant_range_m"]) * o[keys[2]]
        extent = o[keys[0]] / footprint if footprint else math.inf
        if not _finite(extent) or extent < o[keys[1]]:
            reasons.append("observability-below-threshold")
    if reasons and not abstain and not o["candidate_count"]:
        return None
    return reasons or (["observability-abstained"] if abstain else [])


def _diff_claim(value):
    if isinstance(value, dict):
        return any(_diff_claim(v) for v in value.values())
    if isinstance(value, list):
        return any(map(_diff_claim, value))
    return isinstance(value, str) and any(t in value.lower() for t in (
        "通れる", "安全", "危険", "動いていない", "passable", "safe", "unsafe"))


def _diff(record, *, allow_partial_wire_candidate=False):
    """Project local candidate identifiers to the count supported by the node."""
    if not isinstance(record, dict):
        return {}
    if _diff_claim(record):
        return {}
    data = dict(record)
    if "global_disposition" in data:
        disposition = data.pop("global_disposition")
        if "disposition" in data or disposition not in ("abstain", "change_detected"):
            return {}
        if disposition == "change_detected" and data.get("observed_coverage_permille") != 1000:
            return {"_invalid_disposition": True}
        data["disposition"] = "abstain" if disposition == "abstain" else "change_or_obstruction_candidate"
    elif not allow_partial_wire_candidate and data.get("disposition") == "change_or_obstruction_candidate" and data.get("observed_coverage_permille") != 1000:
        return {"_invalid_disposition": True}
    if "local_candidates" in data:
        candidates = data.pop("local_candidates")
        if isinstance(candidates, list):
            if not all(_text(c) or (isinstance(c, dict) and _text(c.get("candidate_id"))) for c in candidates):
                return {}
            candidates = len(candidates)
        if not _valid(candidates, "u32") or data.get("change_candidate_count", candidates) != candidates:
            return {}
        data["change_candidate_count"] = candidates
    return data


def spatial_diff_mark(record, *, allow_partial_wire_candidate=False):
    kind = "spatial-diff"
    data = _diff(record, allow_partial_wire_candidate=allow_partial_wire_candidate)
    if data == {"_invalid_disposition": True}:
        return _mark(kind, invalid="invalid-spatial-diff-disposition")
    baseline = data.pop("baseline", None)
    obs = data.pop("observability", None)
    reasons = _observability_reasons(obs)
    sources = ("pre_event_dem", "pre_event_ortho", "vector_road_map", "navigational_chart", "prior_survey")
    disposition = data.pop("disposition", None)
    optional = dict(changed_area_m2="sigma", residual_clear_span_m="sigma", extent_sigma_m="sigma",
                    pose_offset_m="sigma", pose_offset_deg="sigma", overlap_permille="coverage",
                    previous_keyframe_id="text", initial_keyframe_id="text")
    if (not _valid_refs(data.pop("task_refs", [])) or reasons is None or not _fields(baseline, dict(baseline_id="text", source_kind=sources,
                                                     edition="text", sha256_hex="sha"), dict(captured_at_ms="utc"))
            or not _fields(data, dict(region_id="text", region_kind=("area_cell", "linear_corridor"),
                                      observed_coverage_permille="coverage", change_candidate_count="u32",
                                      shadow_or_seasonal_ambiguity="flag", baseline_staleness_suspected="flag"), optional)):
        return _mark(kind, invalid="invalid-spatial-diff-context")
    partial = (data["observed_coverage_permille"] < 1000 or
               (data.get("overlap_permille") is not None and data["overlap_permille"] < 1000))
    if (disposition == "no_change_candidate_in_fully_observed_region"
            and data.get("overlap_permille") is not None and data["overlap_permille"] < 1000):
        return _mark(kind, invalid="partial-overlap-cannot-claim-no-change")
    valid_dispositions = ("abstain", "change_or_obstruction_candidate",
                          "no_change_candidate_in_fully_observed_region")
    if (disposition not in valid_dispositions
            or (disposition == "change_or_obstruction_candidate"
                and (not data["change_candidate_count"] or (partial and not allow_partial_wire_candidate)))
            or (disposition == "no_change_candidate_in_fully_observed_region"
                and (partial or data["change_candidate_count"] or data["shadow_or_seasonal_ambiguity"]
                     or data["baseline_staleness_suspected"] or reasons or obs.get("disposition") == "abstain"))):
        return _mark(kind, invalid="invalid-spatial-diff-disposition")
    if partial:
        reasons.append("partial-coverage-unobserved")
    if data["shadow_or_seasonal_ambiguity"]:
        reasons.append("shadow-or-seasonal-ambiguity")
    if data["baseline_staleness_suspected"]:
        reasons.append("baseline-staleness-suspected")
    if not reasons and disposition == "abstain":
        reasons.append("spatial-diff-abstained")
    return _mark(kind, reasons)


def spatial_diff_wire(domain, record):
    return _wire(domain, "spatial_diff", _diff(record), spatial_diff_mark(record))


def _frame(record):
    data = dict(record) if isinstance(record, dict) else {}
    if "artifact_sha256" in data and "artifact_sha256_hex" not in data:
        data["artifact_sha256_hex"] = data.pop("artifact_sha256")
    return data


def spatial_keyframe_mark(record):
    k = _frame(record)
    limits = dict(lat_deg=90, lon_deg=180)
    limits.update(roll_deg=180, pitch_deg=90, yaw_deg=360)
    axes = ("mount_roll_deg", "mount_pitch_deg", "mount_yaw_deg")
    angles = [k.pop(axis, None) for axis in axes]
    missing = all(v is None for v in angles)
    status = k.pop("mount_angles_status", None)
    if (status not in (None, "unspecified" if missing else "measured")
            or (not missing and None in angles)):
        return _mark("spatial-keyframe", invalid="invalid-spatial-keyframe-mount")
    if not missing and any(not _finite(v) or abs(v) > limit for v, limit in zip(angles, (180, 90, 360))):
        return _mark("spatial-keyframe", invalid="invalid-spatial-keyframe-context")
    if not _valid_refs(k.pop("task_refs", [])):
        return _mark("spatial-keyframe", invalid="invalid-task-refs")
    required = dict(keyframe_id="text", subject_id="text", sensor_id="text", modality=_MODALITIES,
                    sof_monotonic_ns="u64", clock_synced="flag", vertical_datum=_DATUM,
                    hfov_deg="positive", vfov_deg="positive", artifact_sha256_hex="sha",
                    artifact_length_bytes="u64", **dict.fromkeys(limits, "number"))
    sigmas = ("pos_sigma_m", "alt_sigma_m", "att_sigma_deg")
    optional = dict(boot_epoch="u64", handling_profile_id="text", clock_max_error_ms="u64", captured_utc_ms="utc",
                    alt_m="number", **dict.fromkeys(sigmas, "sigma"))
    if (not _fields(k, required, optional) or any(abs(k[name]) > limit for name, limit in limits.items())
            or max(k["hfov_deg"], k["vfov_deg"]) >= 180 or not k["artifact_length_bytes"]
            or (k["clock_synced"] and (k.get("captured_utc_ms") is None or k.get("clock_max_error_ms") is None))):
        return _mark("spatial-keyframe", invalid="invalid-spatial-keyframe-context")
    reasons = ["mount-angles-unspecified"] if missing else []
    if not k["clock_synced"]:
        reasons.append("clock-unanchored")
    if k.get("alt_m") is not None and k["vertical_datum"] == "unspecified":
        reasons.append("vertical-datum-unspecified")
    if any(k.get(s) is None for s in sigmas):
        reasons.append("keyframe-uncertainty-incomplete")
    return _mark("spatial-keyframe", reasons)


def spatial_keyframe_wire(domain, record):
    return _wire(domain, "spatial_keyframe", _frame(record), spatial_keyframe_mark(record))


def keyframe_eviction_wire(domain, record):
    data = dict(record) if isinstance(record, dict) else {}
    ids = data.pop("evicted_ids", [])
    required = dict(spool_id="text", subject_id="text", sensor_id="text", evicted_count="u64",
                    window_start_monotonic_ns="u64", window_end_monotonic_ns="u64", freed_bytes="u64",
                    reason=("spool-quota-exceeded", "retention-ttl-expired"))
    start, end = data.get("window_start_utc_ms"), data.get("window_end_utc_ms")
    if (not _fields(data, required, dict(window_start_utc_ms="utc", window_end_utc_ms="utc"))
            or not data["evicted_count"] or not data["freed_bytes"] or not isinstance(ids, list)
            or not all(map(_text, ids)) or len(set(ids)) != len(ids) or (ids and len(ids) != data["evicted_count"])
            or data["window_start_monotonic_ns"] > data["window_end_monotonic_ns"]
            or (start is not None and end is not None and start > end)):
        raise ValueError("invalid-keyframe-eviction-context")
    return _wire(domain, "keyframe_eviction", record, _mark("keyframe-eviction", ["keyframe-p3-evicted"]))


_OUTCOMES = ("rescued", "self_evacuated", "sheltering_in_place", "not_found_on_arrival", "hazard_secured")
_SCENE = dict(on_scene_start_utc_ms="utc", on_scene_end_utc_ms="utc", on_scene_radius_m="sigma")


def _scene_valid(data):
    return (all(_valid(data.get(k), rule) for k, rule in _SCENE.items())
            and 0 < data["on_scene_start_utc_ms"] <= data["on_scene_end_utc_ms"])


def field_resolution_mark(record):
    ids = ("resolution_id", "finding_id", "episode_id", "responder_role")
    required = dict(outcome=_OUTCOMES, resolved_at_utc_ms="utc", signature_hex="signature", **dict.fromkeys(ids, "text"))
    if (not _fields(record, required, _SCENE) or not record["resolved_at_utc_ms"]
            or any(";" in record[k] for k in ids)
            or (any(record.get(k) is not None for k in _SCENE) and not _scene_valid(record))):
        return _mark("field-resolution", invalid="invalid-field-resolution-context")
    return _mark("field-resolution")


def field_resolution_wire(domain, record):
    return _wire(domain, "field_resolution", record, field_resolution_mark(record))


def subsystem_fault_mark(r):
    kind = "subsystem-fault"
    required = dict(fault_id="text", fault_code="text", opened_at_us="u64",
                    subsystem_kind=("magnetometer_heading", "gnss_navigation", "imu_attitude",
                                    "power_battery", "propulsion_actuator", "camera_payload",
                                    "thermal_shutter", "comms_link"),
                    state=("active_unhealthy", "resolved_recovered", "unmonitored_unknown"),
                    evidence_basis=("fc_sys_status", "v4l2_frozen_frame", "v4l2_frame_timeout",
                                    "sensor_self_test", "unmonitored"))
    if (not _fields(r, required, dict(closed_at_us="u64", boot_epoch="u64"))
            or (r["state"] == "resolved_recovered") != (r.get("closed_at_us") is not None)
            or (r.get("closed_at_us") is not None and r["closed_at_us"] < r["opened_at_us"])
            or (r["evidence_basis"] == "unmonitored" and r["state"] != "unmonitored_unknown")):
        return _mark(kind, invalid="invalid-" + kind)
    return _mark(kind, [] if r["state"] == "resolved_recovered" else [kind])


def subsystem_fault_wire(domain, record):
    faults = record if isinstance(record, list) else [record]
    for fault in faults:
        mark = subsystem_fault_mark(fault)
        if mark["status"] == "INVALID":
            raise ValueError(mark["reason_code"])
    return _wire(domain, "subsystem_faults", faults, _mark("subsystem-fault"))


def operating_envelope_audit_mark(r):
    kind = "operating-envelope-audit"
    required = dict(envelope_id="text", reason_code="text", vertical_datum=_DATUM,
                    verdict=("inside", "approaching_boundary", "breached", "abstain"))
    optional = dict(horizontal_margin_m="number", vertical_margin_m="number", time_margin_ms="i64",
                    breach_opened_at_us="u64", breach_closed_at_us="u64", max_excursion_m="sigma")
    if (not _fields(r, required, optional)
            or (r["vertical_datum"] == "unspecified" and r["verdict"] != "abstain")
            or (r.get("breach_closed_at_us") is not None and (r.get("breach_opened_at_us") is None
                or r["breach_closed_at_us"] < r["breach_opened_at_us"]))):
        return _mark(kind, invalid="invalid-" + kind)
    return _mark(kind, [kind] if r["verdict"] == "abstain" else [])


def operating_envelope_audit_wire(domain, record):
    return _wire(domain, "operating_envelope_audit", record, operating_envelope_audit_mark(record))


_REST = ("on_ground", "halted_braked", "moored_or_stationkeeping", "surfaced_or_bottomed", "safe_hold_attitude")
_UNCONFIRMED = ("mode_ack_only_unconfirmed", "unmeasured")


def platform_contact_state_mark(r):
    kind = "platform-contact-state"
    required = dict(contact_state=(*_REST, "in_flight", "moving", "underway", "submerged_underway",
                                   "maneuvering", "unknown"),
                    confirmation_basis=(*_UNCONFIRMED, "fc_extended_sys_state", "disarmed_zero_velocity", "sensor_contact"))
    optional = dict(intervention_phase=("command_accepted", "motion_response_observed", "exited_volume",
                                        "terminal_rest_confirmed"), intervention_id="text", transition_at_us="u64",
                    battery_remaining_pct="pct", battery_voltage_mv="mv")
    if not _fields(r, required, optional):
        return _mark(kind, invalid="invalid-" + kind)
    unconfirmed = r["confirmation_basis"] in _UNCONFIRMED
    terminal = r["contact_state"] in _REST
    confirmed = r.get("intervention_phase") == "terminal_rest_confirmed"
    if (unconfirmed and terminal) or (confirmed and not terminal):
        return _mark(kind, invalid="unconfirmed-terminal-rest-claim")
    return _mark(kind, [kind] if unconfirmed or r["contact_state"] == "unknown" else [])


def platform_contact_state_wire(domain, record):
    return _wire(domain, "platform_contact_state", record, platform_contact_state_mark(record))


def spatial_field_summary_mark(r):
    kind = "spatial-field-summary"
    required = dict(cell_or_segment_id="text", window_start_us="u64", window_end_us="u64")
    optional = dict(link_rssi_dbm="number", link_delivery_permille="coverage", comm_lost_at_us="u64",
                    comm_restored_at_us="u64", battery_remaining_pct="pct", power_draw_w="number",
                    disturbance_speed_mps="sigma", disturbance_heading_deg="sigma",
                    disturbance_kind=("wind", "current", "none_measured"), estimated_remaining_endurance_s="u64",
                    estimated_return_duration_s="u64", endurance_uncertainty_s="u64", estimation_basis="text")
    if (not _fields(r, required, optional) or r["window_start_us"] > r["window_end_us"]
            or (r.get("disturbance_heading_deg") is not None and r["disturbance_heading_deg"] > 360)
            or any(token in text.lower() for text in (r["cell_or_segment_id"], r.get("estimation_basis") or "")
                   for token in ("reachable", "can_reach", "行ける", "届く", "guaranteed"))):
        return _mark(kind, invalid="invalid-" + kind)
    return _mark(kind)


def spatial_field_summary_wire(domain, record):
    return _wire(domain, "spatial_field_summary", record, spatial_field_summary_mark(record))


def outbound_suppression_mark(r):
    kind = "outbound-suppression"
    required = dict(record_kind="text", subject_or_region_id="text", suppressed_count="u64",
                    window_start_us="u64", window_end_us="u64",
                    reason=("unchanged_coalesced", "operator_acknowledged", "store_quota_evicted"))
    if (not _fields(r, required) or not r["suppressed_count"] or r["window_start_us"] > r["window_end_us"]
            or r["record_kind"].strip().lower() == "p0_safety_alert"):
        return _mark(kind, invalid="invalid-" + kind)
    return _mark(kind)


def outbound_suppression_wire(domain, record):
    return _wire(domain, "outbound_suppression", record, outbound_suppression_mark(record))


def _position(o):
    return {k: o.get(k) for k in ("lat_deg", "lon_deg", "sigma_m")}


def _coordinates(o):
    return all(_finite(o.get(k)) and abs(o[k]) <= limit
               for k, limit in (("lat_deg", 90), ("lon_deg", 180)))


def _overlaps(row, window):
    t = row.get("captured_utc_ms")
    if (t is None or not window["on_scene_start_utc_ms"] <= t <= window["on_scene_end_utc_ms"]
            or not _coordinates(row)):
        return False
    lat, other = map(math.radians, (row["lat_deg"], window["lat_deg"]))
    delta = math.radians(row["lon_deg"] - window["lon_deg"])
    a = math.sin((lat-other)/2)**2 + math.cos(lat)*math.cos(other)*math.sin(delta/2)**2
    distance = 12742000 * math.asin(math.sqrt(min(1, a)))
    return distance <= window["on_scene_radius_m"] + (row.get("sigma_m") or 0)


def _interval(o, k):
    """Closed UTC intervals in ns, including rounded-up drift for anchored instants."""
    anchor = o.get("clock_anchor")
    if anchor is None:
        t, error = k.get("captured_utc_ms"), k.get("clock_max_error_ms")
        if _valid(t, "utc") and _valid(error, "u64") and k.get("clock_synced") is True:
            return (t-error)*1000000, (t+error)*1000000
        return None
    if not isinstance(anchor, dict):
        return None
    ns = o.get("observed_monotonic_ns", k.get("sof_monotonic_ns"))
    window = anchor.get("valid_window_monotonic_ns")
    utc = anchor.get("correlated_utc_ref_ns")
    if (anchor.get("status") != "synchronized" or not _text(anchor.get("clock_id"))
            or not _integer(utc, 1577836800000000000, 2**127-1)
            or not all(_valid(anchor.get(key), "u64") for key in
                       ("boot_epoch", "drift_ppb", "monotonic_ref_ns", "base_uncertainty_ns"))
            or not isinstance(window, (list, tuple)) or len(window) != 2
            or not all(_valid(x, "u64") for x in (*window, ns)) or not window[0] <= ns <= window[1]):
        return None
    delta = ns - anchor["monotonic_ref_ns"]
    error = anchor["base_uncertainty_ns"] + (abs(delta)*anchor["drift_ppb"] + 999999999)//1000000000
    if error <= _U64 and utc + delta < 2**127:
        return utc + delta - error, utc + delta + error
    return None


def _coverage(rows, invalidations):
    cuts = {}
    for event in invalidations:
        if (not isinstance(event, dict) or not _text(event.get("cell_id"))
                or not _valid(event.get("invalidated_at_utc_ms"), "utc")):
            raise ValueError("invalid epoch event")
        cell = event["cell_id"]
        cuts[cell] = max(cuts.get(cell, -1), event["invalidated_at_utc_ms"])
    active = {}
    for row in rows:
        cell, t = row["cell_id"], row["captured_utc_ms"]
        row["active_epoch"] = cell not in cuts or (t is not None and t > cuts[cell])
        if not row["active_epoch"]:
            continue
        key = cell, row["band_id"]
        observed = row["verdict"] == "observed"
        # An abstention never erases a sighting. Prefer larger projected extent, confidence,
        # tighter uncertainty, then newer evidence with a stable tie break.
        extent = row.get("expected_target_extent_px")
        rank = (observed, -1 if extent is None else extent, row["confidence"], -math.inf if row["sigma_m"] is None else -row["sigma_m"],
                -1 if t is None else t, row["observation_ref"])
        prior, best, first = active.get(key, ((), None, None))
        if observed and t is not None:
            first = t if first is None else min(first, t)
        active[key] = (rank, row, first) if rank > prior else (prior, best, first)
    return [dict(best, first_observed_utc_ms=first, best_observation_ref=best["observation_ref"])
            for _, (_, best, first) in sorted(active.items())]


def _attachments(artifacts):
    """Accept content bytes or previously checked artifact digest and length pairs."""
    pairs = set()
    for item in artifacts:
        if isinstance(item, bytes):
            pairs.add((hashlib.sha256(item).hexdigest(), len(item)))
        elif isinstance(item, dict):
            digest = item.get("artifact_sha256_hex", item.get("artifact_sha256", item.get("sha256")))
            length = item.get("artifact_length_bytes", item.get("size_bytes"))
            if not _valid(digest, "sha") or not _integer(length, 1, _U64):
                raise ValueError("invalid attachment")
            pairs.add((digest, length))
        else:
            raise ValueError("invalid attachment")
    return pairs


_PROFILES = ("unspecified", "public_synthetic", "civil_open", "civil_restricted_pii",
             "critical_infrastructure", "controlled_defense")
# Match Serde's snake_case conversion, including adjacent numbered priorities.
MEDIA_PREEMPTION_STATES = tuple(
    re.sub(r"(?<!^)(?=[A-Z])", "_", variant).lower()
    for variant in ("ActiveNominal", "BitrateThrottled", "PausedForPriorityPreemption")
)
_PAUSED = MEDIA_PREEMPTION_STATES[2]
_POST_MISSION = "authorized_post_mission_purge"
_WINDOW = dict(window_start_utc_ms="u64", window_end_utc_ms="u64")


def validate_data_handling_profile(profile):
    """Return a declared wire profile, preserving explicit uncertainty."""
    if profile not in _PROFILES:
        raise ValueError("invalid data_handling_profile")
    return profile


def _handling_record(domain, record, fields, error):
    # Accept a complete record or the SDK's (domain, record) form.
    if isinstance(domain, dict) and record is None:
        record, domain = domain, None
    if record is None:
        record = fields
    elif fields or not isinstance(record, dict):
        raise ValueError(error)
    data = deepcopy(record)
    if domain is not None:
        if data.setdefault("platform_domain", domain) != domain:
            raise ValueError(error)
    if data.get("platform_domain") not in (*_DOMAINS, "unknown"):
        raise ValueError(error)
    return data


def _signature_valid(value):
    return isinstance(value, str) and bool(re.fullmatch("[0-9a-f]{64,}", value))


def build_redaction_lineage_wire(domain=None, record=None, **fields):
    error = "redaction-lineage-invalid"
    r = _handling_record(domain, record, fields, error)
    required = dict(redaction_id="text", platform_domain=(*_DOMAINS, "unknown"),
                    parent_observation_digest="sha", parent_artifact_sha256_hex="sha",
                    derived_artifact_sha256_hex="sha", config_digest="sha", tool_or_model_id="text",
                    tool_version="text", applied_scope="text", generated_at_utc_ms="u64",
                    transform_kind=("spatial_mask", "coordinate_coarsening", "temporal_trim",
                                    "radiometric_clamp", "metadata_scrub"),
                    handling_profile_before=_PROFILES, handling_profile_after=_PROFILES)
    if (not _fields(r, required) or r["parent_artifact_sha256_hex"] == r["derived_artifact_sha256_hex"]
            or r["handling_profile_after"] == "unspecified"):
        raise ValueError(error)
    if (r["handling_profile_before"] == "controlled_defense"
            and r["handling_profile_after"] in ("civil_open", "public_synthetic")):
        raise ValueError("controlled-defense-downgrade-forbidden")
    return dict(platform_domain=r["platform_domain"], redaction_lineage=r)


def build_retention_hold_wire(domain=None, record=None, **fields):
    error = "retention-hold-invalid"
    r = _handling_record(domain, record, fields, error)
    r.setdefault("hold_cleared", False)
    required = dict(hold_id="text", platform_domain=(*_DOMAINS, "unknown"), policy_id="text",
                    reason=("incident_investigation", "safety_mishap", "legal_preservation", "operator_review"),
                    authorized_role="text", authorization_signature_hex="text", target_artifact_digests="digests",
                    created_at_utc_ms="u64", expires_at_utc_ms="u64", hold_cleared="flag", **_WINDOW)
    if (not _fields(r, required) or not _signature_valid(r["authorization_signature_hex"])
            or r["window_end_utc_ms"] < r["window_start_utc_ms"]
            or r["expires_at_utc_ms"] <= r["created_at_utc_ms"]):
        raise ValueError(error)
    return dict(platform_domain=r["platform_domain"], retention_hold=r)


def build_purge_audit_wire(domain=None, record=None, **fields):
    error = "purge-audit-invalid"
    r = _handling_record(domain, record, fields, error)
    if r.get("active_retention_hold_overlap") is True:
        raise ValueError("purge-blocked-by-retention-hold")
    post = r.get("purge_basis") == _POST_MISSION
    if post and r.get("terminal_rest_confirmed") is False:
        raise ValueError("purge-in-flight-forbidden")
    required = dict(purge_id="text", platform_domain=(*_DOMAINS, "unknown"), policy_id="text",
                    handling_profile=_PROFILES, terminal_rest_confirmed="flag",
                    purge_basis=("retention_ttl_expired", "delivered_and_retired", _POST_MISSION,
                                 "privacy_minimization_purge"),
                    active_retention_hold_overlap="flag", purged_artifact_digests="digests", purged_bytes="u64",
                    storage_verified_unlinked="flag", executed_at_utc_ms="u64")
    optional = dict(authorized_role="string", authorization_signature_hex="string")
    remaining = r.pop("unmanaged_external_media_remaining", [])
    if (not _fields(r, required, optional) or not r["purged_artifact_digests"]
            or not r["storage_verified_unlinked"] or not isinstance(remaining, list)
            or not all(_valid(s, "string") for s in remaining)
            or (post and (not _text(r.get("authorized_role"))
                          or not _signature_valid(r.get("authorization_signature_hex"))))):
        raise ValueError(error)
    if remaining:
        r["unmanaged_external_media_remaining"] = remaining
    return dict(platform_domain=r["platform_domain"], purge_audit={k: v for k, v in r.items() if v is not None})


def build_media_stream_anchor_wire(domain=None, record=None, **fields):
    error = "media-stream-anchor-invalid"
    r = _handling_record(domain, record, fields, error)
    rate = r.get("allocated_media_kbps")
    if r.get("preemption_state") == _PAUSED and _valid(rate, "u32") and rate:
        raise ValueError("media-preemption-nonzero-kbps")
    if r.get("clock_synced") is False and r.get("pose_binding_status") != "clock_unsynced_abstain":
        raise ValueError("media-unsynced-pose-claim")
    if r.get("transport_kind") == "recorded_clip_pull" and not _valid(r.get("clip_artifact_sha256_hex"), "sha"):
        raise ValueError("media-clip-digest-missing")
    required = dict(stream_session_id="text", platform_domain=(*_DOMAINS, "unknown"), sensor_id="text",
                    modality=_MODALITIES, transport_kind=("web_rtc", "rtsp", "srt", "recorded_clip_pull",
                                                          "acoustic_burst", "space_payload_downlink"),
                    handling_profile=_PROFILES, clock_synced="flag", frame_count="u64", allocated_media_kbps="u32",
                    pose_binding_status=("clock_synced_bound", "clock_unsynced_abstain", "mount_unspecified_degraded"),
                    preemption_state=MEDIA_PREEMPTION_STATES,
                    preempted_duration_ms="u64", **_WINDOW)
    linked = r.pop("linked_keyframe_digests", [])
    if (not _fields(r, required, dict(clip_artifact_sha256_hex="sha")) or not _valid(linked, "digests")
            or r["window_end_utc_ms"] < r["window_start_utc_ms"]):
        raise ValueError(error)
    if linked:
        r["linked_keyframe_digests"] = linked
    return dict(platform_domain=r["platform_domain"], media_stream_anchor={k: v for k, v in r.items() if v is not None})


def _handling_summary(profiles, lineages, holds, purges, streams, observed_ms):
    # Replay against evidence time, independent of wall clock and input order.
    states = {}
    for h in holds:
        key = (h["platform_id"], h["platform_domain"], h["policy_id"], h["hold_id"], h["created_at_utc_ms"])
        if key not in states or h["hold_cleared"]:
            states[key] = h
    active = [h for h in states.values() if not h["hold_cleared"] and h["expires_at_utc_ms"] > observed_ms]
    paused = {(m["platform_id"], m["platform_domain"], m["stream_session_id"])
              for m in streams if m["preemption_state"] == _PAUSED}
    return dict(handling_profile_counts=profiles, redaction_lineages=lineages, retention_holds=holds,
                active_retention_holds=active,
                purge_audits=dict(records=purges, purged_bytes=sum(p["purged_bytes"] for p in purges),
                                  unmanaged_external_media_warnings=sum(
                                      bool(p.get("unmanaged_external_media_remaining")) for p in purges)),
                media_stream_anchors=dict(records=streams, preempted_stream_count=len(paused),
                                          total_preempted_duration_ms=sum(m["preempted_duration_ms"] for m in streams)))


def summarize_embodied_observations(items, *, invalidations=(), attached_artifacts=(), responder_windows=()):
    """Reduce saved or live envelopes without changing source rows or inferring absence."""
    if isinstance(items, (str, bytes)):
        try:
            items = json.loads(items)
        except json.JSONDecodeError:
            items = [json.loads(line) for line in items.splitlines() if line.strip()]
    if isinstance(items, dict):
        items = items.get("items", [items])
    history, frames, diffs, resolutions, vertical, evictions = [], [], [], [], [], []
    tasks, faults, audits, contacts, fields, suppressions = set(), {}, [], [], [], []
    profiles, lineages, holds, purges, streams = {}, [], [], [], []
    observed_ms = 0
    windows = list(responder_windows)
    intervals, unknown, captures = [], set(), []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError("expected observation object")
        envelope = item.get("envelope", item)
        o = envelope.get("observation", envelope) if isinstance(envelope, dict) else None
        if not isinstance(o, dict) or not o:
            raise ValueError("invalid observation")
        o = deepcopy(o)
        domain = o.get("platform_domain")
        if domain not in (*_DOMAINS, "unknown", None):
            raise ValueError("invalid platform_domain")
        wire_domain = domain if domain in _DOMAINS else "air"
        mark = envelope.get("mark", {})
        if not isinstance(mark, dict) or mark.get("status") == "INVALID":
            raise ValueError("invalid envelope")
        pos = _position(o)
        if pos["sigma_m"] is not None and not _valid(pos["sigma_m"], "sigma"):
            raise ValueError("invalid sigma")
        if not _valid_refs(o.get("task_refs", [])) or not isinstance(o.get("subsystem_faults", []), list):
            raise ValueError("invalid task references or faults")
        if o.get("boot_epoch") is not None and not _valid(o["boot_epoch"], "u64"):
            raise ValueError("invalid boot epoch")
        tasks.update(o.get("task_refs", []))
        identity = dict(platform_id=o.get("platform_id"), boot_epoch=o.get("boot_epoch"))
        if identity["platform_id"] is not None and not _text(identity["platform_id"]):
            raise ValueError("invalid platform identity")
        if o.get("data_handling_profile") is not None:
            profile = validate_data_handling_profile(o["data_handling_profile"])
            profiles[profile] = profiles.get(profile, 0) + 1
        for name, build, dest in (
                ("redaction_lineage", build_redaction_lineage_wire, lineages),
                ("retention_hold", build_retention_hold_wire, holds),
                ("purge_audit", build_purge_audit_wire, purges),
                ("media_stream_anchor", build_media_stream_anchor_wire, streams)):
            if o.get(name) is not None:
                dest.append(dict(identity, **build(record=o[name])[name]))
        impaired = False
        for fault in subsystem_fault_wire(wire_domain, o.get("subsystem_faults", []))["subsystem_faults"]:
            impaired |= (fault["state"] == "active_unhealthy"
                         and fault["subsystem_kind"] in ("camera_payload", "magnetometer_heading"))
            row = dict(identity, **fault)
            key = (row["platform_id"], row["boot_epoch"], row["subsystem_kind"], row["fault_id"], row["opened_at_us"])
            if key not in faults or row["state"] == "resolved_recovered":
                faults[key] = row
        for name, build, dest in (
                ("operating_envelope_audit", operating_envelope_audit_wire, audits),
                ("platform_contact_state", platform_contact_state_wire, contacts),
                ("spatial_field_summary", spatial_field_summary_wire, fields),
                ("outbound_suppression", outbound_suppression_wire, suppressions)):
            if o.get(name) is not None:
                dest.append(dict(identity, **build(wire_domain, o[name])[name]))
        if "vertical_context" in o:
            if not isinstance(o["vertical_context"], dict) or "alt_m" in o["vertical_context"]:
                raise ValueError("invalid-vertical-position-context")
            ctx = dict(o["vertical_context"], alt_m=o.get("alt_m"))
            mark = vertical_position_mark(domain, ctx)
            if mark["status"] == "INVALID":
                raise ValueError(mark["reason_code"])
            vertical.append(dict(ctx, mark=mark))
        if "field_resolution" in o:
            r = field_resolution_wire(wire_domain, o["field_resolution"])["field_resolution"]
            resolutions.append(dict(r, **pos))
            if r.get("on_scene_radius_m") is not None:
                windows.append(resolutions[-1])
        if "keyframe_eviction" in o:
            evictions.append(keyframe_eviction_wire(wire_domain, o["keyframe_eviction"])["keyframe_eviction"])
        if "spatial_diff" in o:
            d = _diff(o["spatial_diff"], allow_partial_wire_candidate=True)
            diff_mark = spatial_diff_mark(d, allow_partial_wire_candidate=True)
            if diff_mark["status"] == "INVALID":
                raise ValueError(diff_mark["reason_code"])
            tasks.update(d.get("task_refs", []))
            partial_diff = (d["observed_coverage_permille"] < 1000 or
                            (d.get("overlap_permille") is not None and d["overlap_permille"] < 1000))
            global_disp = ("abstain" if (partial_diff or d["disposition"] != "change_or_obstruction_candidate")
                           else "change_detected")
            diffs.append(dict(d, **pos, mark=diff_mark, local_candidates=d["change_candidate_count"],
                              global_disposition=global_disp))
        frame = {}
        if "spatial_keyframe" in o:
            frame = spatial_keyframe_wire(wire_domain, o["spatial_keyframe"])["spatial_keyframe"]
            tasks.update(frame.get("task_refs", []))
            frame["platform_id"] = identity["platform_id"]
            frame.update(mark=spatial_keyframe_mark(frame), sigma_m=pos["sigma_m"] if pos["sigma_m"] is not None
                         else frame.get("pos_sigma_m"))
            frames.append(frame)
        clock = frame or o
        if (type(clock.get("clock_synced", True)) is not bool or
                (clock.get("clock_max_error_ms") is not None and not _valid(clock["clock_max_error_ms"], "u64"))):
            raise ValueError("invalid capture clock")
        interval = _interval(o, clock)
        if (item.get("order_unknown") or clock.get("clock_synced") is False
                or ("clock_anchor" in o and interval is None)):
            unknown.add(i)
        elif interval:
            intervals.append((*interval, i))
        t = clock.get("captured_utc_ms")
        if t is None and not frame and o.get("observed_at_us") is not None:
            if not _integer(o["observed_at_us"], 0, _I64):
                raise ValueError("invalid observation time")
            t = o["observed_at_us"] // 1000
        if t is not None and not _valid(t, "utc"):
            raise ValueError("invalid capture time")
        if t is not None:
            observed_ms = max(observed_ms, t)
        ref = envelope.get("content_digest", o.get("observation_id", str(i)))
        first_band = len(history)
        if "multi_scale_observability" in o:
            m = o["multi_scale_observability"]
            mark = multi_scale_observability_mark(m)
            if mark["status"] == "INVALID":
                raise ValueError(mark["reason_code"])
            tasks.update(m.get("task_refs", []))
            if impaired and any(b["verdict"] == "observed" for b in m["bands"]):
                raise ValueError("observed-verdict-during-active-sensor-or-heading-fault")
            details = {k: m[k] for k in ("thermal_polarity", "scene_delta_k", "contrast_delta_k",
                       "illumination_regime", "illumination_basis", "candidate_regions", "task_refs") if k in m}
            confidence = o.get("confidence", 1)
            if not _finite(confidence) or not 0 <= confidence <= 1:
                raise ValueError("invalid confidence")
            ref = m["observation_id"]
            for band in m["bands"]:
                history.append(dict(band, **details, **pos, mark=mark, cell_id=m["subject_id"], confidence=confidence,
                                    captured_utc_ms=t, observation_ref=ref, modality=m["modality"]))
        if "field_resolution" not in o and "keyframe_eviction" not in o:
            captures.append((frame or dict(pos, captured_utc_ms=t), ref, history[first_band:]))

    # Count each observation at most once, even in chains of overlapping intervals.
    last_end, prior = None, None
    for start, end, i in sorted(intervals):
        if last_end is not None and start <= last_end:
            unknown.update((prior, i))
        if last_end is None or end > last_end:
            last_end, prior = end, i
    if any(not isinstance(w, dict) or not _scene_valid(w) or not _coordinates(w) for w in windows):
        raise ValueError("invalid responder window")
    overlap = []
    for capture, ref, bands in captures:
        matches = [w.get("resolution_id") for w in windows if _overlaps(capture, w)]
        capture["responder_presence_overlap"] = bool(matches)
        for band in bands:
            band["responder_presence_overlap"] = bool(matches)
        if matches:
            overlap.append(dict(observation_ref=ref, resolution_ids=matches))
    evicted = {(e["subject_id"], e["sensor_id"], kid) for e in evictions for kid in e.get("evicted_ids", [])}
    attached = _attachments(attached_artifacts)
    for k in frames:
        key = k["subject_id"], k["sensor_id"], k["keyframe_id"]
        pair = k["artifact_sha256_hex"], k["artifact_length_bytes"]
        k["status"] = "evicted" if key in evicted else "verified_attached" if pair in attached else "pending_p3"
    coverage = _coverage(history, invalidations)
    report = dict(task_refs=sorted(tasks), subsystem_faults=list(faults.values()),
                  active_subsystem_faults=[f for f in faults.values() if f["state"] == "active_unhealthy"],
                  resolved_subsystem_faults=[f for f in faults.values() if f["state"] == "resolved_recovered"],
                  operating_envelope_audits=audits,
                  operating_envelope_breaches=[a for a in audits if a["verdict"] == "breached"],
                  platform_contact_states=contacts, spatial_field_summaries=fields, outbound_suppressions=suppressions,
                  coverage=coverage, coverage_history=history, vertical_positions=vertical, spatial_diffs=diffs,
                  keyframes=frames, keyframe_evictions=evictions, field_resolutions=resolutions,
                  responder_presence_overlap=overlap, order_unknown_count=len(unknown))
    report.update(_handling_summary(profiles, lineages, holds, purges, streams, observed_ms))
    for name in ("reposition_same_modality", "cross_modality_or_surface_required"):
        report[name] = sorted({r["cell_id"] for r in coverage if r["remediation_class"] == name})
    return report
