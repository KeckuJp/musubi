"""Validate declared scale bands without inferring absence from an abstention."""
from copy import deepcopy
from math import isfinite
import re

_DOMAINS = ("air", "ground", "surface", "subsurface", "space")
_MODALITIES = ("optical_rgb", "thermal_lwir_radiometric", "thermal_lwir_normalized", "acoustic_sonar")
_ORIGINS = ("measured", "reported", "inferred", "simulated", "synthetic_fixture")
_BASES = ("unspecified", "elevation_delta_dsm_dem", "sensor_modality_classifier",
          "acoustic_propagation_shadow", "declared_map_mask")
_CROSS = "cross_modality_or_surface_required"
_CLASSES = ("unspecified", "transient_sensor_state", "reposition_same_modality", _CROSS)
_FORBIDDEN = ("木の下", "under_trees", "tree_canopy", "absent", "cleared", "passable",
              "居ない", "不在", "通れる", ";")
_RECORD_KEYS = {
    "task_refs", "thermal_polarity", "scene_delta_k", "contrast_delta_k",
    "illumination_regime", "illumination_basis", "candidate_regions",
    "observation_id", "subject_id", "sensor_id", "modality", "origin_basis", "barrier_basis",
    "validity_window_ms", "slant_range_m", "effective_ifov_rad", "incidence_cos_permille",
    "observed_snr_db", "nuc_state", "self_occluded", "overhead_or_medium_barrier", "bands",
}
_BAND_KEYS = {"expected_target_extent_px", "band_id", "characteristic_extent_mm", "min_required_pixels_permille",
              "min_snr_cb", "verdict", "remediation_class", "reason_code"}
_CONTEXT = "invalid-multiscale-observability-context"
_VERDICT = "invalid-multiscale-band-verdict"


def _integer(value, lo, hi):
    return type(value) is int and lo <= value <= hi


def _finite(value):
    try:
        return type(value) in (int, float) and isfinite(value)
    except OverflowError:
        return False


def _text(value):
    return isinstance(value, str) and bool(value.strip()) and not any(
        0xD800 <= ord(c) <= 0xDFFF for c in value)


def _valid_refs(refs):
    return isinstance(refs, list) and all(
        isinstance(ref, str) and re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", ref)
        and not (re.fullmatch(r"[0-9.-]+", ref) and sum(c.isdigit() for c in ref) >= 7)
        for ref in refs)


def _valid_region(row):
    if not isinstance(row, dict) or row.keys() != {"region_id", "observed_fraction_permille", "verdict", "reason_code"}:
        return False
    for key in ("region_id", "reason_code"):
        if not _text(row[key]) or any(t in row[key].lower() for t in _FORBIDDEN):
            return False
    fraction, verdict = row["observed_fraction_permille"], row["verdict"]
    return (_integer(fraction, 0, 1000) and (verdict in ("partially_observed", "abstained")
            or (verdict == "unobserved" and fraction == 0) or (verdict == "fully_observed" and fraction == 1000)))


def _valid_context(record):
    if not isinstance(record, dict) or not record.keys() <= _RECORD_KEYS:
        return False
    if not all(_text(record.get(k)) for k in ("observation_id", "sensor_id", "subject_id")):
        return False
    if any(type(record.get(k)) is not bool for k in ("self_occluded", "overhead_or_medium_barrier")):
        return False
    modality, nuc = record.get("modality"), record.get("nuc_state")
    regions = record.get("candidate_regions", [])
    polarity = record.get("thermal_polarity")
    if (not _valid_refs(record.get("task_refs", [])) or not isinstance(regions, list)
            or not all(map(_valid_region, regions))
            or polarity not in (None, "white_hot", "black_hot", "unknown", "not_applicable")
            or (modality in ("optical_rgb", "acoustic_sonar") and polarity in ("white_hot", "black_hot"))
            or any(record.get(k) is not None and not _finite(record[k]) for k in ("scene_delta_k", "contrast_delta_k"))
            or record.get("illumination_regime") not in (None, "daylight", "twilight", "night", "aphotic", "unknown")
            or record.get("illumination_basis") not in (None, "lux_sensor", "frame_radiance", "solar_geometry", "unspecified")):
        return False
    origin, basis = record.get("origin_basis"), record.get("barrier_basis")
    if (modality not in _MODALITIES or nuc not in ("not_applicable", "idle", "in_progress", "unknown")
            or ((modality in ("optical_rgb", "acoustic_sonar")) != (nuc == "not_applicable"))
            or origin not in _ORIGINS or basis not in _BASES
            or (basis == "declared_map_mask" and origin == "measured")
            or (record["overhead_or_medium_barrier"] and basis == "unspecified")):
        return False
    for key in ("slant_range_m", "effective_ifov_rad", "observed_snr_db"):
        value = record.get(key)
        if value is not None and (not _finite(value) or (key != "observed_snr_db" and value <= 0)):
            return False
    window, cosine = record.get("validity_window_ms"), record.get("incidence_cos_permille")
    if ((window is not None and not _integer(window, 1, 2**64 - 1))
            or (cosine is not None and not _integer(cosine, 0, 1000))):
        return False
    bands = record.get("bands")
    if not isinstance(bands, list) or not bands:
        return False
    ids = set()
    for band in bands:
        if not isinstance(band, dict) or not band.keys() <= _BAND_KEYS:
            return False
        for value in (band.get("band_id"), band.get("reason_code")):
            if not _text(value) or any(token in value.lower() for token in _FORBIDDEN):
                return False
        extent = band.get("expected_target_extent_px")
        if extent is not None and (not _finite(extent) or extent < 0):
            return False
        pixels, snr = band.get("min_required_pixels_permille"), band.get("min_snr_cb")
        if (band["band_id"] in ids or not _integer(band.get("characteristic_extent_mm"), 1, 2**32 - 1)
                or (pixels is not None and not _integer(pixels, 1, 2**32 - 1))
                or (snr is not None and not _integer(snr, -(2**31), 2**31 - 1))):
            return False
        ids.add(band["band_id"])
    return True


def _supported(record, band):
    remediation = band.get("remediation_class")
    if remediation not in _CLASSES:
        return False
    barrier, nuc = record["overhead_or_medium_barrier"], record["nuc_state"]
    if band.get("verdict") == "abstain":
        return remediation != "unspecified" and (
            not barrier or nuc == "in_progress" or remediation == _CROSS)
    if (band.get("verdict") != "observed" or remediation != "unspecified" or barrier
            or record["self_occluded"] or nuc in ("unknown", "in_progress")):
        return False
    sonar = record["modality"] == "acoustic_sonar"
    snr, threshold = record.get("observed_snr_db"), band.get("min_snr_cb")
    if sonar or threshold is not None:
        if snr is None or threshold is None or snr * 10.0 < threshold:
            return False
    if sonar:
        return True
    distance, ifov = record.get("slant_range_m"), record.get("effective_ifov_rad")
    minimum = band.get("min_required_pixels_permille")
    if distance is None or ifov is None or minimum is None:
        return False
    cosine = record.get("incidence_cos_permille")
    projected = (band["characteristic_extent_mm"] / 1000.0) * (
        1.0 if cosine is None else cosine / 1000.0)
    footprint = float(distance) * float(ifov)
    if not footprint:
        return False
    pixels = projected / footprint
    return isfinite(pixels) and pixels >= minimum / 1000.0


def multi_scale_observability_mark(record: dict) -> dict:
    """Return the core MARK for a nested multi_scale_observability wire object."""
    def mark(status, code):
        return dict(status=status, reason_code=code, provenance=["multiscale-observability-v1"])

    if not _valid_context(record):
        return mark("INVALID", _CONTEXT)
    bands = record["bands"]
    if (record["modality"] == "thermal_lwir_normalized" and record.get("thermal_polarity") == "unknown"
            and any(b.get("verdict") == "observed" for b in bands)):
        return mark("INVALID", "uncalibrated-thermal-polarity-unknown")
    if (record["modality"] != "thermal_lwir_radiometric"
            and any(record.get(k) is not None for k in ("scene_delta_k", "contrast_delta_k"))):
        return mark("INVALID", "non-radiometric-delta-k-forbidden")
    if not all(_supported(record, band) for band in bands):
        return mark("INVALID", _VERDICT)
    reasons = []
    if record["overhead_or_medium_barrier"] or any(b["remediation_class"] == _CROSS for b in bands):
        reasons.append("overhead-or-medium-barrier-occluded")
    if any(b["verdict"] == "abstain" for b in bands):
        reasons.append("multiscale-band-abstained")
    if record["origin_basis"] in ("inferred", "simulated", "synthetic_fixture"):
        reasons.append("barrier-origin-inferred-or-simulated")
    if reasons:
        return mark("DEGRADED", "|".join(reasons))
    return mark("OK", "multiscale-observability-verified")


def multi_scale_observability_wire(platform_domain: str, record: dict) -> dict:
    """Build validated keyword fields for MusubiNodeClient.ingest alongside position and time."""
    if platform_domain not in _DOMAINS:
        raise ValueError("invalid platform_domain")
    mark = multi_scale_observability_mark(record)
    if mark["status"] == "INVALID":
        raise ValueError(mark["reason_code"])
    return dict(platform_domain=platform_domain, multi_scale_observability=deepcopy(record))
