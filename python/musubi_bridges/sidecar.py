"""Unified detached-sidecar NDJSON emitter and configurable hydrostatic converter.

Pure Python 3.10+ stdlib only, strictly read-only (`egress=0`). Emits compact single-line JSON
records matching ``crates/field-contracts`` ``RecordV1`` (`observation_extension` and
`episode_annotation`) byte-for-byte.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re

SCHEMA_VERSION = "1"
SEMANTIC_VERSION = "1.0.0"

NAMESPACE_BY_DOMAIN = {
    "air": "air.uav",
    "ground": "ground.ugv",
    "surface": "surface.usv",
    "subsurface": "subsurface.uuv",
    "space": "space.sat",
}

CLOCK_BASES = frozenset({
    "gps_locked",
    "gps_suspect",
    "rtc_set_once",
    "boot_relative_offset_estimated",
    "host_received",
    "boot_relative",
    "unknown",
})
QUALITY_STATUSES = frozenset({"good", "suspect", "bad", "unknown"})
QUALITY_FLAGS = frozenset({
    "clock_skew",
    "saturated",
    "calibration_unknown",
    "observer_degraded",
    "interpolated",
    "out_of_declared_range",
})
VALUE_KINDS = frozenset({"bool", "i64", "u64", "f64", "text"})
OBSERVATION_KINDS = frozenset({"raw", "derived"})
ANNOTATION_KINDS = frozenset({"observation", "cause_candidate", "ground_truth"})
ANNOTATION_CERTAINTIES = frozenset({"suspected", "ambiguous", "unknown", "confirmed"})
ARTIFACT_ROLES = frozenset({"raw_input", "evidence", "fixture", "candidate", "receipt"})
SIMPLE_ANNOTATION_SOURCES = frozenset({
    "controlled_fixture",
    "operator_annotation",
    "post_run_inspection",
    "video",
    "motion_capture",
    "continuity_test",
    "deterministic_injection",
})
CONFIRMED_ANNOTATION_SOURCES = frozenset({
    "controlled_fixture",
    "post_run_inspection",
    "video",
    "motion_capture",
    "continuity_test",
    "deterministic_injection",
    "other_independent_evidence",
})

_BANNED_TOKENS = frozenset({
    "command",
    "commands",
    "cmd",
    "execute",
    "dispatch",
    "route",
    "actuate",
    "actuation",
    "destination",
})
_BANNED_COMPACT = (
    "recommendedaction",
    "actionrecommendation",
    "desiredstate",
    "sendcommand",
    "injectcommand",
    "overridecontrol",
    "uploadmission",
    "deploypayload",
)
_EXTRA_COMMAND_TOKENS = frozenset({
    "cmds",
    "setpoint",
    "setpoints",
    "override",
    "disarm",
    "takeoff",
    "engage",
    "write",
    "writes",
})
_ALLOWED_ID_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-.:/")
_HEX_LOWER = frozenset("0123456789abcdef")
_MEDIA_TYPE_RE = re.compile(r"^[A-Za-z0-9][\w.+-]*/[\w.+-]+$")

STANDARD_ATMOSPHERE_HPA = 1013.25
STANDARD_GRAVITY_MPS2 = 9.80665
SEAWATER_DENSITY_KG_M3 = 1025.0
FRESHWATER_DENSITY_KG_M3 = 998.2
LEGACY_METRES_PER_DBAR = 0.992


def resolve_namespace(domain: str | None = None, *, default: str = "ground.ugv") -> str:
    """Map a platform domain (`air`, `ground`, `surface`, `subsurface`) to its registry namespace."""
    if domain is None:
        return lint_identifier(default)
    if domain in NAMESPACE_BY_DOMAIN:
        return NAMESPACE_BY_DOMAIN[domain]
    if domain in NAMESPACE_BY_DOMAIN.values():
        return domain
    raise ValueError(f"unsupported platform domain {domain!r}")


def _require_non_empty(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty string")
    return value


def _require_finite_float(value: int | float, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{field} must be finite")
    return out


def _require_i64(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if not -(1 << 63) <= value < (1 << 63):
        raise ValueError(f"{field} must fit in signed 64-bit integer")
    return value


def _require_u64(value: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an unsigned integer")
    if not 0 <= value < (1 << 64):
        raise ValueError(f"{field} must fit in unsigned 64-bit integer")
    return value


def lint_identifier(identifier: str) -> str:
    """Validate an identifier using the exact Rust ``musubi_field_contracts::lint_identifier`` rules."""
    _require_non_empty(identifier, "identifier")
    if not all(ch in _ALLOWED_ID_CHARS for ch in identifier):
        raise ValueError(f"identifier {identifier!r} contains disallowed characters")
    lower = identifier.lower()
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", lower) if tok]
    compact = "".join(ch for ch in lower if ch.isalnum())
    if any(tok in _BANNED_TOKENS for tok in tokens) or any(b in compact for b in _BANNED_COMPACT):
        raise ValueError(f"command-shaped identifier rejected: {identifier!r}")
    return identifier


def is_command_identifier(identifier: str) -> bool:
    """Return True when ``identifier`` is command-shaped or fails ``lint_identifier``."""
    try:
        lint_identifier(identifier)
    except ValueError:
        return True
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", identifier)
    tokens = {tok for tok in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if tok}
    return bool(tokens & (_BANNED_TOKENS | _EXTRA_COMMAND_TOKENS))


def canonical_json_bytes(value: object) -> bytes:
    """Canonical strict-JSON UTF-8 bytes with sorted keys and no NaN/Infinity."""
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def sha256_digest(data: bytes | bytearray | memoryview) -> str:
    """Compute a ``sha256:<64-lowercase-hex>`` wire digest."""
    return "sha256:" + hashlib.sha256(bytes(data)).hexdigest()


def validate_digest(digest: str) -> str:
    """Validate a ``sha256:<64-lowercase-hex>`` digest matching Rust ``DigestV1``."""
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        raise ValueError("digest must start with 'sha256:'")
    hex_part = digest[7:]
    if len(hex_part) != 64 or not all(ch in _HEX_LOWER for ch in hex_part):
        raise ValueError("digest must contain 64 lowercase hexadecimal characters")
    return digest


def make_artifact_ref(
    digest: str,
    media_type: str = "application/octet-stream",
    role: str = "raw_input",
) -> dict[str, str]:
    """Construct and validate an ``ArtifactReferenceV1`` dictionary."""
    validate_digest(digest)
    _require_non_empty(media_type, "artifact.media_type")
    if "/" not in media_type or not _MEDIA_TYPE_RE.match(media_type):
        raise ValueError(f"invalid IANA media_type {media_type!r}")
    if role not in ARTIFACT_ROLES:
        raise ValueError(f"unsupported artifact role {role!r}")
    return {"digest": digest, "media_type": media_type, "role": role}


def make_transformer_ref(
    transformer_id: str,
    transformer_version: str = "1.0.0",
    *,
    configuration: object | None = None,
    configuration_digest: str | None = None,
) -> dict[str, str]:
    """Construct and validate a ``TransformerReferenceV1`` dictionary."""
    lint_identifier(transformer_id)
    _require_non_empty(transformer_version, "transformer.transformer_version")
    if configuration_digest is None:
        payload = {"transformer_id": transformer_id, "version": transformer_version}
        if configuration is not None:
            payload["configuration"] = configuration
        configuration_digest = sha256_digest(canonical_json_bytes(payload))
    else:
        validate_digest(configuration_digest)
    return {
        "transformer_id": transformer_id,
        "transformer_version": transformer_version,
        "configuration_digest": configuration_digest,
    }


QUATERNION_EULER_TRANSFORMER = make_transformer_ref(
    "quaternion_to_euler_zyx",
    "1.0.0",
    configuration={"convention": "tait_bryan_zyx_deg"},
)
ODOM_SPEED_TRANSFORMER = make_transformer_ref(
    "odometry_euclidean_speed",
    "1.0.0",
    configuration={"norm": "l2_xyz_mps"},
)
LASERSCAN_NEAREST_TRANSFORMER = make_transformer_ref(
    "laserscan_nearest_return",
    "1.0.0",
    configuration={"selection": "minimum_in_bounds_range"},
)


def quaternion_to_euler_deg(
    w: float,
    x: float,
    y: float,
    z: float,
) -> tuple[float, float, float] | None:
    """Convert a quaternion ``(w, x, y, z)`` into ``(roll_deg, pitch_deg, yaw_deg)`` (ZYX).

    Returns ``None`` if any component is non-finite or the quaternion norm is near zero.
    """
    if not all(isinstance(c, (int, float)) and not isinstance(c, bool) and math.isfinite(c)
               for c in (w, x, y, z)):
        return None
    norm = math.hypot(w, x, y, z)
    if norm <= 1e-9:
        return None
    qw, qx, qy, qz = w / norm, x / norm, y / norm, z / norm
    roll = math.atan2(2.0 * (qw * qx + qy * qz), 1.0 - 2.0 * (qx * qx + qy * qy))
    sinp = max(-1.0, min(1.0, 2.0 * (qw * qy - qz * qx)))
    pitch = math.asin(sinp)
    yaw = math.atan2(2.0 * (qw * qz + qx * qy), 1.0 - 2.0 * (qy * qy + qz * qz))
    return (math.degrees(roll), math.degrees(pitch), math.degrees(yaw))


def _validate_missing(missing: dict[str, str] | None) -> dict[str, str]:
    if missing is None:
        return {"reason": "not_observed"}
    if not isinstance(missing, dict):
        raise ValueError("missing must be a dictionary")
    reason = missing.get("reason")
    if reason in ("not_observed", "sensor_unavailable", "clock_untrusted", "redacted"):
        if set(missing) != {"reason"}:
            raise ValueError(f"unexpected fields on missing reason {reason!r}")
        return {"reason": reason}
    if reason == "sentinel":
        if set(missing) != {"reason", "encoded_value"}:
            raise ValueError("sentinel missing value requires exactly reason and encoded_value")
        return {
            "reason": "sentinel",
            "encoded_value": _require_non_empty(missing["encoded_value"], "missing.encoded_value"),
        }
    if reason == "unknown":
        if set(missing) != {"reason", "detail"}:
            raise ValueError("unknown missing value requires exactly reason and detail")
        return {
            "reason": "unknown",
            "detail": _require_non_empty(missing["detail"], "missing.detail"),
        }
    raise ValueError(f"unsupported missing reason {reason!r}")


def _encode_observation_value(value_kind: str, value: object) -> dict[str, object]:
    if value_kind == "bool":
        if not isinstance(value, bool):
            raise ValueError("bool observation requires a boolean value")
        return {"type": "bool", "value": value}
    if value_kind == "i64":
        return {"type": "i64", "value": _require_i64(value, "observation.value")}  # type: ignore[arg-type]
    if value_kind == "u64":
        return {"type": "u64", "value": _require_u64(value, "observation.value")}  # type: ignore[arg-type]
    if value_kind == "f64":
        return {"type": "f64", "value": _require_finite_float(value, "observation.value")}  # type: ignore[arg-type]
    if value_kind == "text":
        return {"type": "text", "value": _require_non_empty(value, "observation.value")}  # type: ignore[arg-type]
    raise ValueError(f"unsupported value_kind {value_kind!r}")


def _validate_artifact_list(artifacts: list[dict[str, str]], field: str, *, allow_empty: bool = False) -> list[dict[str, str]]:
    if not isinstance(artifacts, (list, tuple)) or (not allow_empty and not artifacts):
        raise ValueError(f"{field} must be a non-empty list of artifact references")
    return [
        make_artifact_ref(a["digest"], a["media_type"], a["role"])
        for a in artifacts
    ]


def observation_extension_dict(
    *,
    namespace: str,
    semantic_id: str,
    value_kind: str,
    value: object = None,
    missing: dict[str, str] | None = None,
    unit: str | None = None,
    event_time_ns: int = 0,
    clock_basis: str = "unknown",
    source_id: str,
    sensor_location: str,
    raw_artifacts: list[dict[str, str]],
    observation_kind: str = "raw",
    transformer: dict[str, str] | None = None,
    quality_status: str = "good",
    quality_score: float | None = None,
    quality_flags: list[str] | tuple[str, ...] = (),
    resolution: float | None = None,
    valid_range: tuple[float, float] | dict[str, float] | None = None,
    semantic_version: str = SEMANTIC_VERSION,
) -> dict[str, object]:
    """Build and validate a ``RecordV1::ObservationExtension`` dictionary."""
    lint_identifier(namespace)
    lint_identifier(semantic_id)
    _require_non_empty(semantic_version, "semantic_version")
    _require_i64(event_time_ns, "event_time_ns")
    if clock_basis not in CLOCK_BASES:
        raise ValueError(f"unsupported clock_basis {clock_basis!r}")
    _require_non_empty(source_id, "source.source_id")
    _require_non_empty(sensor_location, "source.sensor_location")
    if observation_kind not in OBSERVATION_KINDS:
        raise ValueError(f"unsupported observation_kind {observation_kind!r}")
    if value_kind not in VALUE_KINDS:
        raise ValueError(f"unsupported value_kind {value_kind!r}")
    if value is not None and missing is not None:
        raise ValueError("exactly one of value and missing may be provided")
    if value is not None:
        encoded_value: dict[str, object] | None = _encode_observation_value(value_kind, value)
        encoded_missing: dict[str, str] | None = None
    else:
        encoded_value = None
        encoded_missing = _validate_missing(missing)
    if unit is not None:
        _require_non_empty(unit, "observation.unit")
    encoded_resolution: float | None = None
    if resolution is not None:
        encoded_resolution = _require_finite_float(resolution, "observation.resolution")
        if encoded_resolution <= 0.0:
            raise ValueError("observation.resolution must be greater than zero")
    encoded_range: dict[str, float] | None = None
    if valid_range is not None:
        if isinstance(valid_range, dict):
            lo = _require_finite_float(valid_range["minimum"], "valid_range.minimum")
            hi = _require_finite_float(valid_range["maximum"], "valid_range.maximum")
        else:
            lo = _require_finite_float(valid_range[0], "valid_range.minimum")
            hi = _require_finite_float(valid_range[1], "valid_range.maximum")
        if lo > hi:
            raise ValueError("valid_range.minimum must not exceed maximum")
        encoded_range = {"minimum": lo, "maximum": hi}
    if quality_status not in QUALITY_STATUSES:
        raise ValueError(f"unsupported quality.status {quality_status!r}")
    encoded_score: float | None = None
    if quality_score is not None:
        encoded_score = _require_finite_float(quality_score, "quality.score")
        if not 0.0 <= encoded_score <= 1.0:
            raise ValueError("quality.score must be in [0, 1]")
    flags_sorted = sorted(set(quality_flags))
    unknown_flags = set(flags_sorted) - QUALITY_FLAGS
    if unknown_flags:
        raise ValueError(f"unsupported quality.flags: {sorted(unknown_flags)}")
    validated_artifacts = _validate_artifact_list(raw_artifacts, "observation.raw_artifacts")
    encoded_transformer: dict[str, str] | None = None
    if observation_kind == "raw":
        if transformer is not None:
            raise ValueError("raw observations must not name a transformer")
    else:
        if not isinstance(transformer, dict):
            raise ValueError("derived observations require a transformer reference")
        encoded_transformer = make_transformer_ref(
            transformer["transformer_id"],
            transformer["transformer_version"],
            configuration_digest=transformer["configuration_digest"],
        )
    return {
        "record_type": "observation_extension",
        "record": {
            "schema_version": SCHEMA_VERSION,
            "namespace": namespace,
            "semantic_id": semantic_id,
            "semantic_version": semantic_version,
            "event_time_ns": event_time_ns,
            "clock_basis": clock_basis,
            "source": {
                "source_id": source_id,
                "sensor_location": sensor_location,
            },
            "observation_kind": observation_kind,
            "value_kind": value_kind,
            "value": encoded_value,
            "missing": encoded_missing,
            "unit": unit,
            "resolution": encoded_resolution,
            "valid_range": encoded_range,
            "quality": {
                "status": quality_status,
                "score": encoded_score,
                "flags": flags_sorted,
            },
            "raw_artifacts": validated_artifacts,
            "transformer": encoded_transformer,
        },
    }


def make_observation_extension(**kwargs: object) -> str:
    """Serialize a validated ``RecordV1::ObservationExtension`` as a compact single-line JSON string."""
    record = observation_extension_dict(**kwargs)  # type: ignore[arg-type]
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _validate_label_source(label_source: dict[str, str]) -> dict[str, str]:
    if not isinstance(label_source, dict):
        raise ValueError("annotation.label_source must be a dictionary")
    kind = label_source.get("kind")
    if kind in SIMPLE_ANNOTATION_SOURCES:
        if set(label_source) != {"kind"}:
            raise ValueError(f"unexpected fields in label_source for kind {kind!r}")
        return {"kind": kind}
    if kind == "model_output":
        if set(label_source) != {"kind", "model_id", "model_version"}:
            raise ValueError("model_output label_source requires kind, model_id, model_version")
        return {
            "kind": "model_output",
            "model_id": lint_identifier(label_source["model_id"]),
            "model_version": _require_non_empty(label_source["model_version"], "model_version"),
        }
    if kind == "other_independent_evidence":
        if set(label_source) != {"kind", "description"}:
            raise ValueError("other_independent_evidence label_source requires kind and description")
        return {
            "kind": "other_independent_evidence",
            "description": _require_non_empty(label_source["description"], "description"),
        }
    raise ValueError(f"unsupported label_source kind {kind!r}")


def episode_annotation_dict(
    *,
    episode_id: str,
    window_start_ns: int,
    window_end_ns: int,
    taxonomy_namespace: str,
    label: str,
    annotation_kind: str,
    certainty: str,
    label_source: dict[str, str],
    annotator_id: str,
    evidence: list[dict[str, str]] | None = None,
    taxonomy_version: str = SEMANTIC_VERSION,
) -> dict[str, object]:
    """Build and validate a ``RecordV1::EpisodeAnnotation`` dictionary."""
    lint_identifier(episode_id)
    lint_identifier(taxonomy_namespace)
    _require_non_empty(taxonomy_version, "annotation.taxonomy_version")
    lint_identifier(label)
    _require_non_empty(annotator_id, "annotation.annotator_id")
    start_ns = _require_i64(window_start_ns, "annotation.window_start_ns")
    end_ns = _require_i64(window_end_ns, "annotation.window_end_ns")
    if start_ns > end_ns:
        raise ValueError("window_start_ns must not exceed window_end_ns")
    if annotation_kind not in ANNOTATION_KINDS:
        raise ValueError(f"unsupported annotation_kind {annotation_kind!r}")
    if certainty not in ANNOTATION_CERTAINTIES:
        raise ValueError(f"unsupported certainty {certainty!r}")
    validated_source = _validate_label_source(label_source)
    validated_evidence = _validate_artifact_list(list(evidence or ()), "annotation.evidence", allow_empty=True)
    if label.startswith("confirmed_") and certainty != "confirmed":
        raise ValueError("labels in the reserved confirmed_* namespace require confirmed certainty")
    if certainty == "confirmed":
        if annotation_kind != "ground_truth":
            raise ValueError("confirmed annotations must have annotation_kind='ground_truth'")
        if not validated_evidence:
            raise ValueError("confirmed annotations require non-empty evidence")
        if validated_source["kind"] not in CONFIRMED_ANNOTATION_SOURCES:
            raise ValueError("confirmed ground truth requires an independent non-operator, non-model source")
        if not any(art["role"] in ("evidence", "fixture") for art in validated_evidence):
            raise ValueError("confirmed ground truth requires at least one evidence or fixture artifact role")
    return {
        "record_type": "episode_annotation",
        "record": {
            "schema_version": SCHEMA_VERSION,
            "episode_id": episode_id,
            "window_start_ns": start_ns,
            "window_end_ns": end_ns,
            "taxonomy_namespace": taxonomy_namespace,
            "taxonomy_version": taxonomy_version,
            "label": label,
            "annotation_kind": annotation_kind,
            "certainty": certainty,
            "label_source": validated_source,
            "annotator_id": annotator_id,
            "evidence": validated_evidence,
        },
    }


def make_episode_annotation(**kwargs: object) -> str:
    """Serialize a validated ``RecordV1::EpisodeAnnotation`` as a compact single-line JSON string."""
    record = episode_annotation_dict(**kwargs)  # type: ignore[arg-type]
    return json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _unesco_gravity_mps2(latitude_deg: float, sea_pressure_dbar: float = 0.0) -> float:
    """International gravity formula with free-air ocean pressure term (Fofonoff & Millard 1983)."""
    sin_lat = math.sin(math.radians(latitude_deg))
    x = sin_lat * sin_lat
    return 9.780318 * (1.0 + (5.2788e-3 + 2.36e-5 * x) * x) + 1.092e-6 * sea_pressure_dbar


def _unesco_depth_m(sea_pressure_dbar: float, latitude_deg: float) -> float:
    """UNESCO 1983 (Saunders & Fofonoff) seawater depth in metres from sea pressure in decibars."""
    if sea_pressure_dbar <= 0.0:
        return 0.0
    p = sea_pressure_dbar
    numerator = (((-1.82e-15 * p + 2.279e-10) * p - 2.2512e-5) * p + 9.72659) * p
    return numerator / _unesco_gravity_mps2(latitude_deg, p)


@dataclass(frozen=True)
class HydrostaticDepthResult:
    """Result of converting an absolute fluid pressure measurement into gauge pressure and depth."""

    fluid_pressure_pa: float
    sea_pressure_dbar: float
    depth_positive_down_m: float
    reference_atmosphere_hpa: float
    water_density_kg_m3: float
    depth_conversion_basis: str
    formula_id: str
    is_approximation: bool
    configuration_digest: str


class HydrostaticDepthConfig:
    """Configurable hydrostatic pressure-to-depth converter with explicit calibration provenance."""

    TRANSFORMER_ID = "hydrostatic_depth_conversion"
    TRANSFORMER_VERSION = "1.0.0"

    def __init__(
        self,
        *,
        atmosphere_hpa: float = STANDARD_ATMOSPHERE_HPA,
        water_type: str = "seawater",
        water_density_kg_m3: float | None = None,
        latitude_deg: float | None = None,
        atmosphere_measured: bool = False,
        density_measured: bool = False,
        formula: str | None = None,
    ) -> None:
        atm = _require_finite_float(atmosphere_hpa, "atmosphere_hpa")
        if not 100.0 <= atm <= 5000.0:
            raise ValueError("atmosphere_hpa must be in [100.0, 5000.0]")
        if water_type not in ("seawater", "freshwater", "custom"):
            raise ValueError("water_type must be 'seawater', 'freshwater', or 'custom'")
        custom_density = water_density_kg_m3 is not None
        if water_density_kg_m3 is None:
            if water_type == "seawater":
                density = SEAWATER_DENSITY_KG_M3
            elif water_type == "freshwater":
                density = FRESHWATER_DENSITY_KG_M3
            else:
                raise ValueError("water_density_kg_m3 is required when water_type='custom'")
        else:
            density = _require_finite_float(water_density_kg_m3, "water_density_kg_m3")
            if not 500.0 <= density <= 2000.0:
                raise ValueError("water_density_kg_m3 must be in [500.0, 2000.0]")
        lat: float | None = None
        if latitude_deg is not None:
            lat = _require_finite_float(latitude_deg, "latitude_deg")
            if not -90.0 <= lat <= 90.0:
                raise ValueError("latitude_deg must be in [-90.0, 90.0]")
        if not isinstance(atmosphere_measured, bool) or not isinstance(density_measured, bool):
            raise ValueError("atmosphere_measured and density_measured must be booleans")

        if formula is None:
            if lat is not None and water_type == "seawater" and not custom_density:
                selected_formula = "unesco_fofonoff_1983"
            else:
                selected_formula = "hydrostatic_rho_g"
        elif formula in ("unesco_fofonoff_1983", "hydrostatic_rho_g", "legacy_linear_0p992"):
            if formula == "unesco_fofonoff_1983" and lat is None:
                raise ValueError("unesco_fofonoff_1983 requires latitude_deg")
            selected_formula = formula
        else:
            raise ValueError(f"unsupported hydrostatic formula {formula!r}")

        self.atmosphere_hpa = atm
        self.atmosphere_pa = atm * 100.0
        self.water_type = water_type
        self.effective_density_kg_m3 = density
        self.latitude_deg = lat
        self.atmosphere_measured = atmosphere_measured
        self.density_measured = density_measured
        self.formula_id = selected_formula
        self.is_approximation = (
            (not atmosphere_measured)
            or (not density_measured)
            or (selected_formula == "legacy_linear_0p992")
        )

        atm_part = "measured_atm" if atmosphere_measured else "standard_atm"
        water_part = f"measured_{water_type}" if density_measured else f"assumed_{water_type}"
        if selected_formula == "unesco_fofonoff_1983":
            grav_part = "unesco_lat"
        elif selected_formula == "legacy_linear_0p992":
            grav_part = "legacy_0p992"
        elif lat is not None:
            grav_part = "lat_gravity"
        else:
            grav_part = "std_gravity"
        cal_part = "approx" if self.is_approximation else "calibrated"
        self.basis_label = f"{atm_part}_{water_part}_{grav_part}_{cal_part}"

        config_payload = {
            "atmosphere_hpa": self.atmosphere_hpa,
            "atmosphere_measured": self.atmosphere_measured,
            "density_measured": self.density_measured,
            "formula_id": self.formula_id,
            "latitude_deg": self.latitude_deg,
            "water_density_kg_m3": self.effective_density_kg_m3,
            "water_type": self.water_type,
        }
        self.configuration_digest = sha256_digest(canonical_json_bytes(config_payload))
        self._transformer = make_transformer_ref(
            self.TRANSFORMER_ID,
            self.TRANSFORMER_VERSION,
            configuration_digest=self.configuration_digest,
        )

    @classmethod
    def legacy_default(cls) -> HydrostaticDepthConfig:
        """Unconfigured linear 0.992 m/dbar approximation retained for unconfigured legacy callers."""
        return cls(
            atmosphere_hpa=STANDARD_ATMOSPHERE_HPA,
            water_type="seawater",
            atmosphere_measured=False,
            density_measured=False,
            formula="legacy_linear_0p992",
        )

    def transformer_reference(self) -> dict[str, str]:
        """Return a fresh ``TransformerReferenceV1`` dict bound to this configuration."""
        return dict(self._transformer)

    def quality_flags(self, extra: list[str] | tuple[str, ...] = ()) -> list[str]:
        """Return sorted quality flags, attaching ``calibration_unknown`` whenever approximate."""
        flags = set(extra)
        if self.is_approximation:
            flags.add("calibration_unknown")
        return sorted(flags)

    def quality_status(self, default: str = "good") -> str:
        """Return ``suspect`` when uncalibrated/approximate, else ``default``."""
        return "suspect" if self.is_approximation else default

    def convert_pressure_pa(self, fluid_pressure_pa: float) -> HydrostaticDepthResult:
        """Convert absolute fluid pressure in Pascals to gauge sea pressure and positive-down depth."""
        pressure_pa = _require_finite_float(fluid_pressure_pa, "fluid_pressure_pa")
        if pressure_pa < 0.0:
            raise ValueError("fluid_pressure_pa must be non-negative")
        gauge_pa = max(0.0, pressure_pa - self.atmosphere_pa)
        sea_dbar = gauge_pa / 10000.0
        if self.formula_id == "legacy_linear_0p992":
            depth_m = sea_dbar * LEGACY_METRES_PER_DBAR
        elif self.formula_id == "unesco_fofonoff_1983":
            assert self.latitude_deg is not None
            depth_m = _unesco_depth_m(sea_dbar, self.latitude_deg)
        else:
            gravity = (
                _unesco_gravity_mps2(self.latitude_deg, sea_dbar)
                if self.latitude_deg is not None
                else STANDARD_GRAVITY_MPS2
            )
            depth_m = gauge_pa / (self.effective_density_kg_m3 * gravity)
        return HydrostaticDepthResult(
            fluid_pressure_pa=pressure_pa,
            sea_pressure_dbar=sea_dbar,
            depth_positive_down_m=depth_m,
            reference_atmosphere_hpa=self.atmosphere_hpa,
            water_density_kg_m3=self.effective_density_kg_m3,
            depth_conversion_basis=self.basis_label,
            formula_id=self.formula_id,
            is_approximation=self.is_approximation,
            configuration_digest=self.configuration_digest,
        )

    def convert_pressure_hpa(self, press_abs_hpa: float) -> HydrostaticDepthResult:
        """Convert absolute pressure in hectopascals (millibars) to gauge pressure and depth."""
        hpa = _require_finite_float(press_abs_hpa, "press_abs_hpa")
        return self.convert_pressure_pa(hpa * 100.0)


class SidecarBuffer:
    """In-memory detached-sidecar NDJSON accumulator with optional callback, stream, or path sink."""

    def __init__(self, sink: object | None = None) -> None:
        if sink is not None and not (
            callable(sink)
            or isinstance(sink, (str, os.PathLike, io.TextIOBase))
            or hasattr(sink, "flush")
        ):
            raise TypeError("sidecar sink must be a callable, text file-like object, path, or None")
        self._sink = sink
        self._lines: list[str] = []

    def _deliver_sink(self, line: str) -> None:
        sink = self._sink
        if sink is None:
            return
        if callable(sink):
            sink(line)
            return
        if isinstance(sink, (str, os.PathLike)):
            with Path(sink).open("a", encoding="utf-8") as handle:
                print(line, file=handle)
            return
        print(line, file=sink)

    def emit_line(self, line: str) -> str:
        """Append one validated single-line JSON record and forward to ``sink`` if configured."""
        if not isinstance(line, str) or not line or "\n" in line or "\r" in line:
            raise ValueError("sidecar record must be a non-empty single-line JSON string")
        self._lines.append(line)
        self._deliver_sink(line)
        return line

    def emit_lines(self, lines: list[str] | tuple[str, ...]) -> list[str]:
        """Append multiple validated single-line JSON records."""
        for line in lines:
            self.emit_line(line)
        return list(lines)

    def emit_observation(self, **kwargs: object) -> str:
        """Validate, serialize, and append one ``ObservationExtensionV1`` record."""
        return self.emit_line(make_observation_extension(**kwargs))

    def emit_episode(self, **kwargs: object) -> str:
        """Validate, serialize, and append one ``EpisodeAnnotationV1`` record."""
        return self.emit_line(make_episode_annotation(**kwargs))

    @property
    def lines(self) -> list[str]:
        """Return a copy of buffered NDJSON lines."""
        return list(self._lines)

    def __len__(self) -> int:
        return len(self._lines)

    def ndjson_text(self) -> str:
        """Return buffered records as trailing-newline NDJSON without clearing the buffer."""
        return "".join(line + "\n" for line in self._lines)

    def drain_lines(self) -> list[str]:
        """Return and clear all buffered single-line JSON records."""
        drained = list(self._lines)
        self._lines.clear()
        return drained

    def drain_ndjson(self) -> str:
        """Return and clear buffered records as trailing-newline NDJSON."""
        text = self.ndjson_text()
        self._lines.clear()
        return text

    def clear(self) -> None:
        """Clear all buffered records."""
        self._lines.clear()
