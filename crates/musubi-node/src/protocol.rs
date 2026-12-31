#![forbid(unsafe_code)]
use crate::durable_store::{DrainReceipt, DurableStoreAndForward, Event, Item};
use crate::profile::{ProfileObservation, ProfileWire};
use musubi_core::embodied;
use musubi_core::embodied::{
    field_resolution_content_digest, field_resolution_mark, keyframe_eviction_content_digest,
    keyframe_eviction_mark, multi_scale_observability_content_digest,
    multi_scale_observability_mark, observability_content_digest, observability_mark,
    resolve_msl_mesh_layer, spatial_diff_content_digest, spatial_diff_mark,
    spatial_keyframe_content_digest, spatial_keyframe_mark, vertical_position_content_digest,
};
use musubi_core::ocean_summary::encode_vertical_profile_summary;
use musubi_core::vector_clock::VectorClock;
use musubi_core::{
    NormalizeError, Normalizer, ObservationQuality, QualityNote, RawObservation, derive_mark,
    seal_observation,
};
use musubi_types::{
    BarrierEvidenceBasis, BaselineRef, BaselineSourceKind, Claim, ComObject, EvidenceEnvelope,
    EvidenceOriginBasis, FieldResolutionKind, FieldResolutionRecord, GeoidModelKind,
    KeyframeEvictionReason, KeyframeEvictionRecord, Mark, MarkStatus,
    MultiScaleObservabilityRecord, NodeRoleKind, NucState, ObservabilityAssessment,
    ObservabilityDisposition, OcclusionRemediationClass, PlatformDomain, PlatformState, Position,
    RadiometricBasis, ScaleBandVerdict, SensorModality, SpatialDiffAssessment,
    SpatialDiffDisposition, SpatialKeyframeRecord, SpatialRegionKind, TargetScaleBand, Timestamps,
    VerticalPositionContext, VerticalProfile, VerticalReferenceDatum,
};
use musubi_types::{
    CandidateRegionCoverage, ContactConfirmationBasis, DisturbanceKind, EnvelopeVerdict,
    FaultEvidenceBasis, InterventionPhase, OperatingEnvelopeAuditRecord,
    OutboundSuppressionSummary, PlatformContactKind, PlatformContactStateRecord,
    SpatialFieldObservationSummary, SubsystemFaultInterval, SubsystemFaultKind,
    SubsystemFaultState, SuppressionReason,
};
use musubi_types::{
    DataHandlingProfile, MediaPlaneTransportKind, MediaPoseBindingStatus, MediaPreemptionState,
    MediaStreamAnchorRecord, PurgeAuditRecord, PurgeBasis, RedactionLineageRecord,
    RedactionTransformKind, RetentionHoldReason, RetentionHoldRecord,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, VecDeque},
    io,
    time::{Instant, SystemTime, UNIX_EPOCH},
};

pub type Clock = BTreeMap<String, u64>;

#[must_use]
pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .try_into()
        .unwrap_or(i64::MAX)
}

pub(crate) fn invalid(msg: impl Into<Box<dyn std::error::Error + Send + Sync>>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg)
}

const fn one() -> f32 {
    1.0
}
fn adapter() -> String {
    "node-json/v1".into()
}
fn unknown() -> String {
    "unknown".into()
}

/// Keep the optional evidence out of the inline storage of every legacy queue item.
/// The transparent wrapper leaves the JSON object unchanged.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent, deny_unknown_fields)]
pub struct ObservabilityWire(Box<ObservabilityFields>);

/// Enum values use the `snake_case` JSON spelling.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "Mirror the independent flags in ObservabilityAssessment"
)]
struct ObservabilityFields {
    subject_id: String,
    sensor_id: String,
    modality: String,
    pipeline_modality: String,
    radiometric_basis: String,
    requires_quantitative_temperature: bool,
    nuc_state: String,
    sof_monotonic_ns: Option<u64>,
    time_coupled: bool,
    calibration_id: Option<String>,
    threshold_calibration_id: Option<String>,
    slant_range_m: Option<f64>,
    effective_ifov_rad: Option<f64>,
    projected_target_extent_m: Option<f64>,
    min_detectable_extent_px: Option<f64>,
    observed_snr_db: Option<f64>,
    min_detectable_snr_db: Option<f64>,
    thermal_contrast_collapsed: bool,
    window_fouling_or_wetting: bool,
    self_occluded: bool,
    candidate_count: u32,
    disposition: String,
}

fn sensor_modality(name: &str) -> io::Result<SensorModality> {
    Ok(match name {
        "optical_rgb" => SensorModality::OpticalRgb,
        "thermal_lwir_radiometric" => SensorModality::ThermalLwirRadiometric,
        "thermal_lwir_normalized" => SensorModality::ThermalLwirNormalized,
        "acoustic_sonar" => SensorModality::AcousticSonar,
        _ => return Err(invalid("invalid-observability-context")),
    })
}

fn nuc_state(name: &str) -> Option<NucState> {
    Some(match name {
        "not_applicable" => NucState::NotApplicable,
        "idle" => NucState::Idle,
        "in_progress" => NucState::InProgress,
        "unknown" => NucState::Unknown,
        _ => return None,
    })
}

impl ObservabilityFields {
    fn assessment(&self) -> io::Result<ObservabilityAssessment> {
        Ok(ObservabilityAssessment {
            subject_id: self.subject_id.clone(),
            sensor_id: self.sensor_id.clone(),
            modality: sensor_modality(&self.modality)?,
            pipeline_modality: sensor_modality(&self.pipeline_modality)?,
            radiometric_basis: match self.radiometric_basis.as_str() {
                "raw" => RadiometricBasis::Raw,
                "calibrated" => RadiometricBasis::Calibrated,
                "vendor_autocorrected" => RadiometricBasis::VendorAutocorrected,
                "not_applicable" => RadiometricBasis::NotApplicable,
                _ => return Err(invalid("invalid-observability-context")),
            },
            requires_quantitative_temperature: self.requires_quantitative_temperature,
            nuc_state: nuc_state(&self.nuc_state)
                .ok_or_else(|| invalid("invalid-observability-context"))?,
            sof_monotonic_ns: self.sof_monotonic_ns,
            time_coupled: self.time_coupled,
            calibration_id: self.calibration_id.clone(),
            threshold_calibration_id: self.threshold_calibration_id.clone(),
            slant_range_m: self.slant_range_m,
            effective_ifov_rad: self.effective_ifov_rad,
            projected_target_extent_m: self.projected_target_extent_m,
            min_detectable_extent_px: self.min_detectable_extent_px,
            observed_snr_db: self.observed_snr_db,
            min_detectable_snr_db: self.min_detectable_snr_db,
            thermal_contrast_collapsed: self.thermal_contrast_collapsed,
            window_fouling_or_wetting: self.window_fouling_or_wetting,
            self_occluded: self.self_occluded,
            candidate_count: self.candidate_count,
            disposition: match self.disposition.as_str() {
                "candidate_observed" => ObservabilityDisposition::CandidateObserved,
                "no_candidate_in_observable_region" => {
                    ObservabilityDisposition::NoCandidateInObservableRegion
                }
                "abstain" => ObservabilityDisposition::Abstain,
                _ => return Err(invalid("invalid-observability-disposition")),
            },
        })
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct MultiScaleObservabilityWire(Box<MultiScaleObservabilityFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct MultiScaleObservabilityFields {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    thermal_polarity: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    scene_delta_k: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    contrast_delta_k: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    illumination_regime: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    illumination_basis: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    candidate_regions: Vec<CandidateRegionCoverageWire>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    task_refs: Vec<String>,

    observation_id: String,
    subject_id: String,
    sensor_id: String,
    modality: String,
    origin_basis: String,
    barrier_basis: String,
    validity_window_ms: Option<u64>,
    slant_range_m: Option<f64>,
    effective_ifov_rad: Option<f64>,
    incidence_cos_permille: Option<u16>,
    observed_snr_db: Option<f64>,
    nuc_state: String,
    self_occluded: bool,
    overhead_or_medium_barrier: bool,
    bands: Vec<TargetScaleBandWire>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct TargetScaleBandWire {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    expected_target_extent_px: Option<f64>,

    band_id: String,
    characteristic_extent_mm: u32,
    min_required_pixels_permille: Option<u32>,
    min_snr_cb: Option<i32>,
    verdict: String,
    remediation_class: String,
    reason_code: String,
}

impl TargetScaleBandWire {
    fn band(&self) -> io::Result<TargetScaleBand> {
        Ok(TargetScaleBand {
            expected_target_extent_px: self.expected_target_extent_px,

            band_id: self.band_id.clone(),
            characteristic_extent_mm: self.characteristic_extent_mm,
            min_required_pixels_permille: self.min_required_pixels_permille,
            min_snr_cb: self.min_snr_cb,
            verdict: match self.verdict.as_str() {
                "observed" => ScaleBandVerdict::Observed,
                "abstain" => ScaleBandVerdict::Abstain,
                _ => return Err(invalid("invalid-multiscale-band-verdict")),
            },
            remediation_class: match self.remediation_class.as_str() {
                "unspecified" => OcclusionRemediationClass::Unspecified,
                "transient_sensor_state" => OcclusionRemediationClass::TransientSensorState,
                "reposition_same_modality" => OcclusionRemediationClass::RepositionSameModality,
                "cross_modality_or_surface_required" => {
                    OcclusionRemediationClass::CrossModalityOrSurfaceRequired
                }
                _ => return Err(invalid("invalid-multiscale-band-verdict")),
            },
            reason_code: self.reason_code.clone(),
        })
    }
}

impl MultiScaleObservabilityFields {
    fn record(&self) -> io::Result<MultiScaleObservabilityRecord> {
        let context = || invalid("invalid-multiscale-observability-context");
        Ok(MultiScaleObservabilityRecord {
            thermal_polarity: self.thermal_polarity.clone(),
            scene_delta_k: self.scene_delta_k,
            contrast_delta_k: self.contrast_delta_k,
            illumination_regime: self.illumination_regime.clone(),
            illumination_basis: self.illumination_basis.clone(),
            candidate_regions: self
                .candidate_regions
                .iter()
                .map(|r| CandidateRegionCoverage {
                    region_id: r.region_id.clone(),
                    observed_fraction_permille: r.observed_fraction_permille,
                    verdict: r.verdict.clone(),
                    reason_code: r.reason_code.clone(),
                })
                .collect(),
            task_refs: self.task_refs.clone(),

            observation_id: self.observation_id.clone(),
            subject_id: self.subject_id.clone(),
            sensor_id: self.sensor_id.clone(),
            modality: sensor_modality(&self.modality).map_err(|_| context())?,
            origin_basis: match self.origin_basis.as_str() {
                "measured" => EvidenceOriginBasis::Measured,
                "reported" => EvidenceOriginBasis::Reported,
                "inferred" => EvidenceOriginBasis::Inferred,
                "simulated" => EvidenceOriginBasis::Simulated,
                "synthetic_fixture" => EvidenceOriginBasis::SyntheticFixture,
                _ => return Err(context()),
            },
            barrier_basis: match self.barrier_basis.as_str() {
                "unspecified" => BarrierEvidenceBasis::Unspecified,
                "elevation_delta_dsm_dem" => BarrierEvidenceBasis::ElevationDeltaDsmDem,
                "sensor_modality_classifier" => BarrierEvidenceBasis::SensorModalityClassifier,
                "acoustic_propagation_shadow" => BarrierEvidenceBasis::AcousticPropagationShadow,
                "declared_map_mask" => BarrierEvidenceBasis::DeclaredMapMask,
                _ => return Err(context()),
            },
            validity_window_ms: self.validity_window_ms,
            slant_range_m: self.slant_range_m,
            effective_ifov_rad: self.effective_ifov_rad,
            incidence_cos_permille: self.incidence_cos_permille,
            observed_snr_db: self.observed_snr_db,
            nuc_state: nuc_state(&self.nuc_state).ok_or_else(context)?,
            self_occluded: self.self_occluded,
            overhead_or_medium_barrier: self.overhead_or_medium_barrier,
            bands: self
                .bands
                .iter()
                .map(TargetScaleBandWire::band)
                .collect::<io::Result<_>>()?,
        })
    }

    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let record = self.record()?;
        let mark = multi_scale_observability_mark(&record);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        notes.push(QualityNote::neutral(format!(
            "multiscale_observation_id:{}",
            self.observation_id
        )));
        notes.push(QualityNote::neutral(format!(
            "multiscale_observability_digest:{}",
            hex(&multi_scale_observability_content_digest(&record))
        )));
        for b in &self.bands {
            notes.push(QualityNote::neutral(format!(
                "scale_band:{}:{}:{}:{}",
                b.band_id, b.verdict, b.remediation_class, b.reason_code
            )));
        }
        if mark.status == MarkStatus::Degraded {
            for token in mark.reason_code.split('|') {
                notes.push(QualityNote::degraded("multiscale-observability", token));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct FieldResolutionWire(Box<FieldResolutionFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct FieldResolutionFields {
    resolution_id: String,
    finding_id: String,
    episode_id: String,
    outcome: String,
    resolved_at_utc_ms: i64,
    responder_role: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    on_scene_start_utc_ms: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    on_scene_end_utc_ms: Option<i64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    on_scene_radius_m: Option<f64>,
    signature_hex: String,
}

impl FieldResolutionFields {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let record = FieldResolutionRecord {
            resolution_id: self.resolution_id.clone(),
            finding_id: self.finding_id.clone(),
            episode_id: self.episode_id.clone(),
            outcome: match self.outcome.as_str() {
                "rescued" => FieldResolutionKind::Rescued,
                "self_evacuated" => FieldResolutionKind::SelfEvacuated,
                "sheltering_in_place" => FieldResolutionKind::ShelteringInPlace,
                "not_found_on_arrival" => FieldResolutionKind::NotFoundOnArrival,
                "hazard_secured" => FieldResolutionKind::HazardSecured,
                _ => return Err(invalid("invalid-field-resolution-context")),
            },
            resolved_at_utc_ms: self.resolved_at_utc_ms,
            responder_role: self.responder_role.clone(),
            on_scene_start_utc_ms: self.on_scene_start_utc_ms,
            on_scene_end_utc_ms: self.on_scene_end_utc_ms,
            on_scene_radius_m: self.on_scene_radius_m,
            signature_hex: self.signature_hex.clone(),
        };
        let mark = field_resolution_mark(&record);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        let digest = hex(&field_resolution_content_digest(&record));
        for (key, value) in [
            ("id", &self.resolution_id),
            ("finding_id", &self.finding_id),
            ("episode_id", &self.episode_id),
            ("outcome", &self.outcome),
            ("digest", &digest),
        ] {
            notes.push(QualityNote::neutral(format!(
                "field_resolution_{key}:{value}"
            )));
        }
        Ok(())
    }
}

impl ObservabilityWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let obs = &self.0;
        let assessment = obs.assessment()?;
        let mark = observability_mark(&assessment);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        let digest = hex(&observability_content_digest(&assessment));
        notes.push(QualityNote::neutral(format!("modality:{}", obs.modality)));
        notes.push(QualityNote::neutral(format!(
            "observability_disposition:{}",
            obs.disposition
        )));
        notes.push(QualityNote::neutral(format!(
            "observability_digest:{digest}"
        )));
        if mark.status == MarkStatus::Degraded {
            for token in mark.reason_code.split('|') {
                notes.push(QualityNote::degraded(
                    "physical observability abstain",
                    token,
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct SpatialDiffWire(Box<SpatialDiffFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SpatialDiffFields {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    changed_area_m2: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    residual_clear_span_m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    extent_sigma_m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pose_offset_m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pose_offset_deg: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    overlap_permille: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    previous_keyframe_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    initial_keyframe_id: Option<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    task_refs: Vec<String>,

    region_id: String,
    region_kind: String,
    baseline: BaselineWire,
    observability: ObservabilityWire,
    observed_coverage_permille: u16,
    shadow_or_seasonal_ambiguity: bool,
    baseline_staleness_suspected: bool,
    change_candidate_count: u32,
    disposition: String,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct BaselineWire {
    baseline_id: String,
    source_kind: String,
    edition: String,
    captured_at_ms: Option<i64>,
    sha256_hex: String,
}

fn parse_sha256_hex(text: &str) -> Option<[u8; 32]> {
    if text.len() != 64 {
        return None;
    }
    let nibble = |b: u8| match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        _ => None,
    };
    let bytes = text.as_bytes();
    let mut out = [0_u8; 32];
    for (i, slot) in out.iter_mut().enumerate() {
        *slot = (nibble(bytes[2 * i])? << 4) | nibble(bytes[2 * i + 1])?;
    }
    Some(out)
}

impl SpatialDiffFields {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let base = &self.baseline;
        let context = || invalid("invalid-spatial-diff-context");
        let assessment = SpatialDiffAssessment {
            changed_area_m2: self.changed_area_m2,
            residual_clear_span_m: self.residual_clear_span_m,
            extent_sigma_m: self.extent_sigma_m,
            pose_offset_m: self.pose_offset_m,
            pose_offset_deg: self.pose_offset_deg,
            overlap_permille: self.overlap_permille,
            previous_keyframe_id: self.previous_keyframe_id.clone(),
            initial_keyframe_id: self.initial_keyframe_id.clone(),
            task_refs: self.task_refs.clone(),

            region_id: self.region_id.clone(),
            region_kind: match self.region_kind.as_str() {
                "area_cell" => SpatialRegionKind::AreaCell,
                "linear_corridor" => SpatialRegionKind::LinearCorridor,
                _ => return Err(context()),
            },
            baseline: BaselineRef {
                baseline_id: base.baseline_id.clone(),
                source_kind: match base.source_kind.as_str() {
                    "pre_event_dem" => BaselineSourceKind::PreEventDem,
                    "pre_event_ortho" => BaselineSourceKind::PreEventOrtho,
                    "vector_road_map" => BaselineSourceKind::VectorRoadMap,
                    "navigational_chart" => BaselineSourceKind::NavigationalChart,
                    "prior_survey" => BaselineSourceKind::PriorSurvey,
                    _ => return Err(context()),
                },
                edition: base.edition.clone(),
                captured_at_ms: base.captured_at_ms,
                sha256_digest: parse_sha256_hex(&base.sha256_hex).ok_or_else(context)?,
            },
            observability: self.observability.0.assessment().map_err(|_| context())?,
            observed_coverage_permille: self.observed_coverage_permille,
            shadow_or_seasonal_ambiguity: self.shadow_or_seasonal_ambiguity,
            baseline_staleness_suspected: self.baseline_staleness_suspected,
            change_candidate_count: self.change_candidate_count,
            disposition: match self.disposition.as_str() {
                "change_or_obstruction_candidate" => {
                    SpatialDiffDisposition::ChangeOrObstructionCandidate
                }
                "no_change_candidate_in_fully_observed_region" => {
                    SpatialDiffDisposition::NoChangeCandidateInFullyObservedRegion
                }
                "abstain" => SpatialDiffDisposition::Abstain,
                _ => return Err(invalid("invalid-spatial-diff-disposition")),
            },
        };
        let mark = spatial_diff_mark(&assessment);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        for note in [
            format!("region_id:{}", self.region_id),
            format!("region_kind:{}", self.region_kind),
            format!("baseline_id:{}", base.baseline_id),
            format!("baseline_source_kind:{}", base.source_kind),
            format!("baseline_edition:{}", base.edition),
            format!("baseline_sha256:{}", base.sha256_hex),
            format!(
                "observed_coverage_permille:{}",
                self.observed_coverage_permille
            ),
            format!("spatial_diff_disposition:{}", self.disposition),
            format!(
                "spatial_diff_digest:{}",
                hex(&spatial_diff_content_digest(&assessment))
            ),
        ] {
            notes.push(QualityNote::neutral(note));
        }
        if mark.status == MarkStatus::Degraded {
            for token in mark.reason_code.split('|') {
                notes.push(QualityNote::degraded(
                    "spatial comparison uncertainty",
                    token,
                ));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct SpatialKeyframeWire(Box<SpatialKeyframeFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SpatialKeyframeFields {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    mount_angles_status: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    boot_epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    task_refs: Vec<String>,

    keyframe_id: String,
    subject_id: String,
    sensor_id: String,
    modality: String,
    sof_monotonic_ns: u64,
    captured_utc_ms: Option<i64>,
    clock_synced: bool,
    clock_max_error_ms: Option<u64>,
    lat_deg: f64,
    lon_deg: f64,
    alt_m: Option<f64>,
    vertical_datum: String,
    roll_deg: f64,
    pitch_deg: f64,
    yaw_deg: f64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    mount_roll_deg: Option<f64>,

    #[serde(default, skip_serializing_if = "Option::is_none")]
    mount_pitch_deg: Option<f64>,

    #[serde(default, skip_serializing_if = "Option::is_none")]
    mount_yaw_deg: Option<f64>,

    hfov_deg: f64,
    vfov_deg: f64,
    pos_sigma_m: Option<f64>,
    alt_sigma_m: Option<f64>,
    att_sigma_deg: Option<f64>,
    artifact_sha256_hex: String,
    artifact_length_bytes: u64,
    handling_profile_id: Option<String>,
}

impl SpatialKeyframeFields {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let context = || invalid("invalid-spatial-keyframe-context");
        let record = SpatialKeyframeRecord {
            mount_angles_status: self.mount_angles_status.clone(),
            boot_epoch: self.boot_epoch,
            task_refs: self.task_refs.clone(),

            keyframe_id: self.keyframe_id.clone(),
            subject_id: self.subject_id.clone(),
            sensor_id: self.sensor_id.clone(),
            modality: sensor_modality(&self.modality).map_err(|_| context())?,
            sof_monotonic_ns: self.sof_monotonic_ns,
            captured_utc_ms: self.captured_utc_ms,
            clock_synced: self.clock_synced,
            clock_max_error_ms: self.clock_max_error_ms,
            lat_deg: self.lat_deg,
            lon_deg: self.lon_deg,
            alt_m: self.alt_m,
            vertical_datum: vertical_datum(&self.vertical_datum).ok_or_else(context)?,
            roll_deg: self.roll_deg,
            pitch_deg: self.pitch_deg,
            yaw_deg: self.yaw_deg,
            mount_roll_deg: self.mount_roll_deg,
            mount_pitch_deg: self.mount_pitch_deg,
            mount_yaw_deg: self.mount_yaw_deg,
            hfov_deg: self.hfov_deg,
            vfov_deg: self.vfov_deg,
            pos_sigma_m: self.pos_sigma_m,
            alt_sigma_m: self.alt_sigma_m,
            att_sigma_deg: self.att_sigma_deg,
            artifact_sha256: parse_sha256_hex(&self.artifact_sha256_hex).ok_or_else(context)?,
            artifact_length_bytes: self.artifact_length_bytes,
            handling_profile_id: self.handling_profile_id.clone(),
        };
        let mark = spatial_keyframe_mark(&record);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        notes.push(QualityNote::neutral(format!(
            "spatial_keyframe_digest:{}",
            hex(&spatial_keyframe_content_digest(&record))
        )));
        if mark.status == MarkStatus::Degraded {
            for token in mark.reason_code.split('|') {
                notes.push(QualityNote::degraded("spatial-keyframe", token));
            }
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct KeyframeEvictionWire(Box<KeyframeEvictionFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct KeyframeEvictionFields {
    spool_id: String,
    subject_id: String,
    sensor_id: String,
    #[serde(default)]
    evicted_ids: Vec<String>,
    evicted_count: u64,
    window_start_monotonic_ns: u64,
    window_end_monotonic_ns: u64,
    window_start_utc_ms: Option<i64>,
    window_end_utc_ms: Option<i64>,
    freed_bytes: u64,
    reason: String,
}

impl KeyframeEvictionFields {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let context = || invalid("invalid-keyframe-eviction-context");
        let record = KeyframeEvictionRecord {
            spool_id: self.spool_id.clone(),
            subject_id: self.subject_id.clone(),
            sensor_id: self.sensor_id.clone(),
            evicted_ids: self.evicted_ids.clone(),
            evicted_count: self.evicted_count,
            window_start_monotonic_ns: self.window_start_monotonic_ns,
            window_end_monotonic_ns: self.window_end_monotonic_ns,
            window_start_utc_ms: self.window_start_utc_ms,
            window_end_utc_ms: self.window_end_utc_ms,
            freed_bytes: self.freed_bytes,
            reason: match self.reason.as_str() {
                "spool-quota-exceeded" => KeyframeEvictionReason::SpoolQuotaExceeded,
                "retention-ttl-expired" => KeyframeEvictionReason::RetentionTtlExpired,
                _ => return Err(context()),
            },
        };
        let mark = keyframe_eviction_mark(&record);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        notes.push(QualityNote::neutral(format!(
            "keyframe_eviction_digest:{}",
            hex(&keyframe_eviction_content_digest(&record))
        )));
        if mark.status == MarkStatus::Degraded {
            for token in mark.reason_code.split('|') {
                notes.push(QualityNote::degraded("keyframe-eviction", token));
            }
        }
        Ok(())
    }
}

fn vertical_datum(name: &str) -> Option<VerticalReferenceDatum> {
    Some(match name {
        "unspecified" => VerticalReferenceDatum::Unspecified,
        "wgs84_ellipsoid_hae" => VerticalReferenceDatum::Wgs84EllipsoidHae,
        "msl_geoid" => VerticalReferenceDatum::MslGeoid,
        "agl_ground" => VerticalReferenceDatum::AglGround,
        "relative_home" => VerticalReferenceDatum::RelativeHome,
        "depth_below_surface" => VerticalReferenceDatum::DepthBelowSurface,
        "pressure_standard" => VerticalReferenceDatum::PressureStandard,
        _ => return None,
    })
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
pub struct VerticalPositionWire(Box<VerticalPositionFields>);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct VerticalPositionFields {
    node_role: String,
    vertical_datum: Option<String>,
    geoid_model: Option<String>,
    geoid_separation_m: Option<f64>,
    horizontal_crs: String,
    mesh_layer_step_m: Option<f64>,
    mesh_base_msl_m: Option<f64>,
}

impl VerticalPositionFields {
    fn append_notes(
        &self,
        domain: PlatformDomain,
        alt_m: Option<f64>,
        notes: &mut Vec<QualityNote>,
    ) -> io::Result<()> {
        let malformed = || invalid("invalid-vertical-position-context");
        let datum = self.vertical_datum.as_deref().unwrap_or("unspecified");
        let ctx = VerticalPositionContext {
            node_role: match self.node_role.as_str() {
                "small_uav" => NodeRoleKind::SmallUav,
                "tethered_uav" => NodeRoleKind::TetheredUav,
                "stratospheric_haps" => NodeRoleKind::StratosphericHaps,
                "ground_fixed_radio" => NodeRoleKind::GroundFixedRadio,
                "ground_mobile_radio" => NodeRoleKind::GroundMobileRadio,
                "surface_vessel" => NodeRoleKind::SurfaceVessel,
                "subsurface_vehicle" => NodeRoleKind::SubsurfaceVehicle,
                "spacecraft" => NodeRoleKind::Spacecraft,
                "reference_station" => NodeRoleKind::ReferenceStation,
                _ => return Err(malformed()),
            },
            vertical_datum: vertical_datum(datum).ok_or_else(malformed)?,
            geoid_model: match self.geoid_model.as_deref().unwrap_or("unspecified") {
                "unspecified" => GeoidModelKind::Unspecified,
                "gsigeo2011_jgd2011" => GeoidModelKind::Gsigeo2011Jgd2011,
                "egm96" => GeoidModelKind::Egm96,
                "egm2008" => GeoidModelKind::Egm2008,
                "declared_separation" => GeoidModelKind::DeclaredSeparation,
                _ => return Err(malformed()),
            },
            geoid_separation_m: self.geoid_separation_m,
            horizontal_crs: self.horizontal_crs.clone(),
            mesh_layer_step_m: self.mesh_layer_step_m,
            mesh_base_msl_m: self.mesh_base_msl_m,
        };
        let (mark, resolved) = resolve_msl_mesh_layer(domain, alt_m, &ctx);
        if mark.status == MarkStatus::Invalid {
            return Err(invalid(mark.reason_code));
        }
        let digest = vertical_position_content_digest(domain, alt_m, &ctx);
        for note in [
            format!("node_role:{}", self.node_role),
            format!("vertical_datum:{datum}"),
            format!("horizontal_crs:{}", self.horizontal_crs),
            format!("vertical_digest:{}", hex(&digest)),
        ] {
            notes.push(QualityNote::neutral(note));
        }
        if let Some(layer) = resolved {
            notes.push(QualityNote::neutral(format!(
                "resolved_msl_alt_m:{}",
                layer.msl_alt_m
            )));
            notes.push(QualityNote::neutral(format!(
                "vertical_conversion:{}",
                layer.conversion_provenance
            )));
            if let Some(index) = layer.layer_index {
                notes.push(QualityNote::neutral(format!("mesh_layer_index:{index}")));
            }
        }
        if mark.status == MarkStatus::Degraded {
            notes.push(QualityNote::degraded("vertical-position", mark.reason_code));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct CandidateRegionCoverageWire {
    region_id: String,
    observed_fraction_permille: u16,
    verdict: String,
    reason_code: String,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SubsystemFaultIntervalWire {
    fault_id: String,
    subsystem_kind: String,
    fault_code: String,
    state: String,
    opened_at_us: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    closed_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    boot_epoch: Option<u64>,
    evidence_basis: String,
}
impl SubsystemFaultIntervalWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let r = SubsystemFaultInterval {
            fault_id: self.fault_id.clone(),
            subsystem_kind: match self.subsystem_kind.as_str() {
                "magnetometer_heading" => SubsystemFaultKind::MagnetometerHeading,
                "gnss_navigation" => SubsystemFaultKind::GnssNavigation,
                "imu_attitude" => SubsystemFaultKind::ImuAttitude,
                "power_battery" => SubsystemFaultKind::PowerBattery,
                "propulsion_actuator" => SubsystemFaultKind::PropulsionActuator,
                "camera_payload" => SubsystemFaultKind::CameraPayload,
                "thermal_shutter" => SubsystemFaultKind::ThermalShutter,
                "comms_link" => SubsystemFaultKind::CommsLink,
                _ => return Err(invalid("invalid-subsystem-kind")),
            },
            fault_code: self.fault_code.clone(),
            state: match self.state.as_str() {
                "active_unhealthy" => SubsystemFaultState::ActiveUnhealthy,
                "resolved_recovered" => SubsystemFaultState::ResolvedRecovered,
                "unmonitored_unknown" => SubsystemFaultState::UnmonitoredUnknown,
                _ => return Err(invalid("invalid-state")),
            },
            opened_at_us: self.opened_at_us,
            closed_at_us: self.closed_at_us,
            boot_epoch: self.boot_epoch,
            evidence_basis: match self.evidence_basis.as_str() {
                "fc_sys_status" => FaultEvidenceBasis::FcSysStatus,
                "v4l2_frozen_frame" => FaultEvidenceBasis::V4l2FrozenFrame,
                "v4l2_frame_timeout" => FaultEvidenceBasis::V4l2FrameTimeout,
                "sensor_self_test" => FaultEvidenceBasis::SensorSelfTest,
                "unmonitored" => FaultEvidenceBasis::Unmonitored,
                _ => return Err(invalid("invalid-evidence-basis")),
            },
        };
        append_evidence(
            notes,
            "subsystem_fault",
            embodied::subsystem_fault_mark(&r),
            embodied::subsystem_fault_content_digest(&r),
        )
    }
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct OperatingEnvelopeAuditWire {
    envelope_id: String,
    verdict: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    horizontal_margin_m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    vertical_margin_m: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    time_margin_ms: Option<i64>,
    vertical_datum: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    breach_opened_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    breach_closed_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    max_excursion_m: Option<f64>,
    reason_code: String,
}
impl OperatingEnvelopeAuditWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let r = OperatingEnvelopeAuditRecord {
            envelope_id: self.envelope_id.clone(),
            verdict: match self.verdict.as_str() {
                "inside" => EnvelopeVerdict::Inside,
                "approaching_boundary" => EnvelopeVerdict::ApproachingBoundary,
                "breached" => EnvelopeVerdict::Breached,
                "abstain" => EnvelopeVerdict::Abstain,
                _ => return Err(invalid("invalid-verdict")),
            },
            horizontal_margin_m: self.horizontal_margin_m,
            vertical_margin_m: self.vertical_margin_m,
            time_margin_ms: self.time_margin_ms,
            vertical_datum: vertical_datum(&self.vertical_datum)
                .ok_or_else(|| invalid("invalid-vertical-datum"))?,
            breach_opened_at_us: self.breach_opened_at_us,
            breach_closed_at_us: self.breach_closed_at_us,
            max_excursion_m: self.max_excursion_m,
            reason_code: self.reason_code.clone(),
        };
        append_evidence(
            notes,
            "operating_envelope_audit",
            embodied::operating_envelope_audit_mark(&r),
            embodied::operating_envelope_audit_content_digest(&r),
        )
    }
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct PlatformContactStateWire {
    contact_state: String,
    confirmation_basis: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    intervention_phase: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    intervention_id: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    transition_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    battery_remaining_pct: Option<u8>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    battery_voltage_mv: Option<u32>,
}
impl PlatformContactStateWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let r = PlatformContactStateRecord {
            contact_state: match self.contact_state.as_str() {
                "in_flight" => PlatformContactKind::InFlight,
                "on_ground" => PlatformContactKind::OnGround,
                "moving" => PlatformContactKind::Moving,
                "halted_braked" => PlatformContactKind::HaltedBraked,
                "underway" => PlatformContactKind::Underway,
                "moored_or_stationkeeping" => PlatformContactKind::MooredOrStationkeeping,
                "submerged_underway" => PlatformContactKind::SubmergedUnderway,
                "surfaced_or_bottomed" => PlatformContactKind::SurfacedOrBottomed,
                "maneuvering" => PlatformContactKind::Maneuvering,
                "safe_hold_attitude" => PlatformContactKind::SafeHoldAttitude,
                "unknown" => PlatformContactKind::Unknown,
                _ => return Err(invalid("invalid-contact-state")),
            },
            confirmation_basis: match self.confirmation_basis.as_str() {
                "fc_extended_sys_state" => ContactConfirmationBasis::FcExtendedSysState,
                "disarmed_zero_velocity" => ContactConfirmationBasis::DisarmedZeroVelocity,
                "mode_ack_only_unconfirmed" => ContactConfirmationBasis::ModeAckOnlyUnconfirmed,
                "sensor_contact" => ContactConfirmationBasis::SensorContact,
                "unmeasured" => ContactConfirmationBasis::Unmeasured,
                _ => return Err(invalid("invalid-confirmation-basis")),
            },
            intervention_phase: match self.intervention_phase.as_deref() {
                None => None,
                Some("command_accepted") => Some(InterventionPhase::CommandAccepted),
                Some("motion_response_observed") => Some(InterventionPhase::MotionResponseObserved),
                Some("exited_volume") => Some(InterventionPhase::ExitedVolume),
                Some("terminal_rest_confirmed") => Some(InterventionPhase::TerminalRestConfirmed),
                _ => return Err(invalid("invalid-intervention-phase")),
            },
            intervention_id: self.intervention_id.clone(),
            transition_at_us: self.transition_at_us,
            battery_remaining_pct: self.battery_remaining_pct,
            battery_voltage_mv: self.battery_voltage_mv,
        };
        append_evidence(
            notes,
            "platform_contact_state",
            embodied::platform_contact_state_mark(&r),
            embodied::platform_contact_state_content_digest(&r),
        )
    }
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct SpatialFieldSummaryWire {
    cell_or_segment_id: String,
    window_start_us: u64,
    window_end_us: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    link_rssi_dbm: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    link_delivery_permille: Option<u16>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    comm_lost_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    comm_restored_at_us: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    battery_remaining_pct: Option<u8>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    power_draw_w: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    disturbance_speed_mps: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    disturbance_heading_deg: Option<f64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    disturbance_kind: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    estimated_remaining_endurance_s: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    estimated_return_duration_s: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    endurance_uncertainty_s: Option<u64>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    estimation_basis: Option<String>,
}
impl SpatialFieldSummaryWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let r = SpatialFieldObservationSummary {
            cell_or_segment_id: self.cell_or_segment_id.clone(),
            window_start_us: self.window_start_us,
            window_end_us: self.window_end_us,
            link_rssi_dbm: self.link_rssi_dbm,
            link_delivery_permille: self.link_delivery_permille,
            comm_lost_at_us: self.comm_lost_at_us,
            comm_restored_at_us: self.comm_restored_at_us,
            battery_remaining_pct: self.battery_remaining_pct,
            power_draw_w: self.power_draw_w,
            disturbance_speed_mps: self.disturbance_speed_mps,
            disturbance_heading_deg: self.disturbance_heading_deg,
            disturbance_kind: match self.disturbance_kind.as_deref() {
                None => None,
                Some("wind") => Some(DisturbanceKind::Wind),
                Some("current") => Some(DisturbanceKind::Current),
                Some("none_measured") => Some(DisturbanceKind::NoneMeasured),
                _ => return Err(invalid("invalid-disturbance-kind")),
            },
            estimated_remaining_endurance_s: self.estimated_remaining_endurance_s,
            estimated_return_duration_s: self.estimated_return_duration_s,
            endurance_uncertainty_s: self.endurance_uncertainty_s,
            estimation_basis: self.estimation_basis.clone(),
        };
        append_evidence(
            notes,
            "spatial_field_summary",
            embodied::spatial_field_summary_mark(&r),
            embodied::spatial_field_summary_content_digest(&r),
        )
    }
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
struct OutboundSuppressionSummaryWire {
    record_kind: String,
    subject_or_region_id: String,
    suppressed_count: u64,
    window_start_us: u64,
    window_end_us: u64,
    reason: String,
}
impl OutboundSuppressionSummaryWire {
    fn append_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        let r = OutboundSuppressionSummary {
            record_kind: self.record_kind.clone(),
            subject_or_region_id: self.subject_or_region_id.clone(),
            suppressed_count: self.suppressed_count,
            window_start_us: self.window_start_us,
            window_end_us: self.window_end_us,
            reason: match self.reason.as_str() {
                "unchanged_coalesced" => SuppressionReason::UnchangedCoalesced,
                "operator_acknowledged" => SuppressionReason::OperatorAcknowledged,
                "store_quota_evicted" => SuppressionReason::StoreQuotaEvicted,
                _ => return Err(invalid("invalid-reason")),
            },
        };
        append_evidence(
            notes,
            "outbound_suppression",
            embodied::outbound_suppression_mark(&r),
            embodied::outbound_suppression_content_digest(&r),
        )
    }
}

// Remote derives keep serialization at the wire boundary. The underlying records
// are the same pure data used by the canonical encoders and validators.
#[derive(Serialize, Deserialize)]
#[serde(remote = "DataHandlingProfile", rename_all = "snake_case")]
enum DataHandlingProfileDef {
    Unspecified,
    PublicSynthetic,
    CivilOpen,
    CivilRestrictedPii,
    CriticalInfrastructure,
    ControlledDefense,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "RedactionTransformKind", rename_all = "snake_case")]
enum RedactionTransformKindDef {
    SpatialMask,
    CoordinateCoarsening,
    TemporalTrim,
    RadiometricClamp,
    MetadataScrub,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "RetentionHoldReason", rename_all = "snake_case")]
enum RetentionHoldReasonDef {
    IncidentInvestigation,
    SafetyMishap,
    LegalPreservation,
    OperatorReview,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "PurgeBasis", rename_all = "snake_case")]
enum PurgeBasisDef {
    RetentionTtlExpired,
    DeliveredAndRetired,
    AuthorizedPostMissionPurge,
    PrivacyMinimizationPurge,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "MediaPlaneTransportKind", rename_all = "snake_case")]
enum MediaPlaneTransportKindDef {
    WebRtc,
    Rtsp,
    Srt,
    RecordedClipPull,
    AcousticBurst,
    SpacePayloadDownlink,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "MediaPreemptionState", rename_all = "snake_case")]
enum MediaPreemptionStateDef {
    ActiveNominal,
    BitrateThrottled,
    PausedForPriorityPreemption,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "MediaPoseBindingStatus", rename_all = "snake_case")]
enum MediaPoseBindingStatusDef {
    ClockSyncedBound,
    ClockUnsyncedAbstain,
    MountUnspecifiedDegraded,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "PlatformDomain", rename_all = "snake_case")]
enum PlatformDomainDef {
    Air,
    Surface,
    Ground,
    Subsurface,
    Space,
    Unknown,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "SensorModality", rename_all = "snake_case")]
enum SensorModalityDef {
    OpticalRgb,
    ThermalLwirRadiometric,
    ThermalLwirNormalized,
    AcousticSonar,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "RedactionLineageRecord", deny_unknown_fields)]
struct RedactionLineageRecordDef {
    redaction_id: String,
    #[serde(with = "PlatformDomainDef")]
    platform_domain: PlatformDomain,
    parent_observation_digest: String,
    parent_artifact_sha256_hex: String,
    derived_artifact_sha256_hex: String,
    #[serde(with = "RedactionTransformKindDef")]
    transform_kind: RedactionTransformKind,
    tool_or_model_id: String,
    tool_version: String,
    config_digest: String,
    applied_scope: String,
    generated_at_utc_ms: u64,
    #[serde(with = "DataHandlingProfileDef")]
    handling_profile_before: DataHandlingProfile,
    #[serde(with = "DataHandlingProfileDef")]
    handling_profile_after: DataHandlingProfile,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "RetentionHoldRecord", deny_unknown_fields)]
struct RetentionHoldRecordDef {
    hold_id: String,
    #[serde(with = "PlatformDomainDef")]
    platform_domain: PlatformDomain,
    policy_id: String,
    #[serde(with = "RetentionHoldReasonDef")]
    reason: RetentionHoldReason,
    authorized_role: String,
    authorization_signature_hex: String,
    window_start_utc_ms: u64,
    window_end_utc_ms: u64,
    target_artifact_digests: Vec<String>,
    created_at_utc_ms: u64,
    expires_at_utc_ms: u64,
    #[serde(default)]
    hold_cleared: bool,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "PurgeAuditRecord", deny_unknown_fields)]
struct PurgeAuditRecordDef {
    purge_id: String,
    #[serde(with = "PlatformDomainDef")]
    platform_domain: PlatformDomain,
    #[serde(with = "PurgeBasisDef")]
    purge_basis: PurgeBasis,
    policy_id: String,
    #[serde(with = "DataHandlingProfileDef")]
    handling_profile: DataHandlingProfile,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    authorized_role: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    authorization_signature_hex: Option<String>,
    terminal_rest_confirmed: bool,
    active_retention_hold_overlap: bool,
    purged_artifact_digests: Vec<String>,
    purged_bytes: u64,
    storage_verified_unlinked: bool,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    unmanaged_external_media_remaining: Vec<String>,
    executed_at_utc_ms: u64,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "MediaStreamAnchorRecord", deny_unknown_fields)]
struct MediaStreamAnchorRecordDef {
    stream_session_id: String,
    #[serde(with = "PlatformDomainDef")]
    platform_domain: PlatformDomain,
    sensor_id: String,
    #[serde(with = "SensorModalityDef")]
    modality: SensorModality,
    #[serde(with = "MediaPlaneTransportKindDef")]
    transport_kind: MediaPlaneTransportKind,
    #[serde(with = "DataHandlingProfileDef")]
    handling_profile: DataHandlingProfile,
    clock_synced: bool,
    #[serde(with = "MediaPoseBindingStatusDef")]
    pose_binding_status: MediaPoseBindingStatus,
    window_start_utc_ms: u64,
    window_end_utc_ms: u64,
    frame_count: u64,
    allocated_media_kbps: u32,
    #[serde(with = "MediaPreemptionStateDef")]
    preemption_state: MediaPreemptionState,
    preempted_duration_ms: u64,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    linked_keyframe_digests: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    clip_artifact_sha256_hex: Option<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
struct DataHandlingProfileWire(#[serde(with = "DataHandlingProfileDef")] DataHandlingProfile);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
struct RedactionLineageWire(#[serde(with = "RedactionLineageRecordDef")] RedactionLineageRecord);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
struct RetentionHoldWire(#[serde(with = "RetentionHoldRecordDef")] RetentionHoldRecord);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
struct PurgeAuditWire(#[serde(with = "PurgeAuditRecordDef")] PurgeAuditRecord);

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(transparent)]
struct MediaStreamAnchorWire(#[serde(with = "MediaStreamAnchorRecordDef")] MediaStreamAnchorRecord);

fn append_evidence(
    notes: &mut Vec<QualityNote>,
    kind: &str,
    mark: Mark,
    digest: [u8; 32],
) -> io::Result<()> {
    if mark.status == MarkStatus::Invalid {
        return Err(invalid(mark.reason_code));
    }
    notes.push(QualityNote::neutral(format!(
        "{kind}_digest:{}",
        hex(&digest)
    )));
    if mark.status == MarkStatus::Degraded {
        notes.push(QualityNote::degraded(kind, mark.reason_code));
    }
    Ok(())
}
impl Observation {
    fn evidence_notes(&self, notes: &mut Vec<QualityNote>) -> io::Result<()> {
        if !embodied::valid_task_refs(&self.task_refs) {
            return Err(invalid("invalid-task-refs"));
        }
        if let Some(epoch) = self.boot_epoch {
            notes.push(QualityNote::neutral(format!("boot_epoch:{epoch}")));
        }
        for id in &self.task_refs {
            notes.push(QualityNote::neutral(format!("task_ref:{id}")));
        }
        let observed = self
            .multi_scale_observability
            .as_ref()
            .is_some_and(|m| m.0.bands.iter().any(|b| b.verdict == "observed"));
        for fault in &self.subsystem_faults {
            fault.append_notes(notes)?;
            if observed
                && fault.state == "active_unhealthy"
                && matches!(
                    fault.subsystem_kind.as_str(),
                    "camera_payload" | "magnetometer_heading"
                )
            {
                return Err(invalid(
                    "observed-verdict-during-active-sensor-or-heading-fault",
                ));
            }
        }
        if let Some(r) = &self.operating_envelope_audit {
            r.append_notes(notes)?;
        }
        if let Some(r) = &self.platform_contact_state {
            r.append_notes(notes)?;
        }
        if let Some(r) = &self.spatial_field_summary {
            r.append_notes(notes)?;
        }
        if let Some(r) = &self.outbound_suppression {
            r.append_notes(notes)?;
        }
        if let Some(r) = &self.data_handling_profile {
            append_evidence(
                notes,
                "data_handling_profile",
                embodied::data_handling_profile_mark(&r.0),
                embodied::data_handling_profile_content_digest(&r.0),
            )?;
        }
        if let Some(r) = &self.redaction_lineage {
            append_evidence(
                notes,
                "redaction_lineage",
                embodied::redaction_lineage_mark(&r.0),
                embodied::redaction_lineage_content_digest(&r.0),
            )?;
        }
        if let Some(r) = &self.retention_hold {
            append_evidence(
                notes,
                "retention_hold",
                embodied::retention_hold_mark(&r.0),
                embodied::retention_hold_content_digest(&r.0),
            )?;
        }
        if let Some(r) = &self.purge_audit {
            append_evidence(
                notes,
                "purge_audit",
                embodied::purge_audit_mark(&r.0),
                embodied::purge_audit_content_digest(&r.0),
            )?;
        }
        if let Some(r) = &self.media_stream_anchor {
            append_evidence(
                notes,
                "media_stream_anchor",
                embodied::media_stream_anchor_mark(&r.0),
                embodied::media_stream_anchor_content_digest(&r.0),
            )?;
        }
        Ok(())
    }
}

/// Platform observation representation used inside a wire envelope.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Observation {
    #[serde(default, skip_serializing_if = "Option::is_none")]
    data_handling_profile: Option<DataHandlingProfileWire>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    redaction_lineage: Option<Box<RedactionLineageWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    retention_hold: Option<Box<RetentionHoldWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    purge_audit: Option<Box<PurgeAuditWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    media_stream_anchor: Option<Box<MediaStreamAnchorWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    boot_epoch: Option<u64>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    task_refs: Vec<String>,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    subsystem_faults: Vec<SubsystemFaultIntervalWire>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    operating_envelope_audit: Option<Box<OperatingEnvelopeAuditWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    platform_contact_state: Option<Box<PlatformContactStateWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    spatial_field_summary: Option<Box<SpatialFieldSummaryWire>>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    outbound_suppression: Option<Box<OutboundSuppressionSummaryWire>>,

    pub platform_id: String,
    lat_deg: f64,
    lon_deg: f64,
    alt_m: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    vertical_context: Option<VerticalPositionWire>,
    #[serde(skip_serializing_if = "Option::is_none")]
    alt_datum: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    clock_basis: Option<String>,
    mode: Option<String>,
    #[serde(default = "unknown")]
    platform_domain: String,
    observed_at_us: Option<i64>,
    received_at_ms: i64,
    #[serde(default = "one")]
    time_confidence: f32,
    #[serde(default = "one")]
    confidence: f32,
    sigma_m: Option<f64>,
    source: Option<String>,
    #[serde(default = "adapter")]
    adapter: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    observability: Option<ObservabilityWire>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub multi_scale_observability: Option<MultiScaleObservabilityWire>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub field_resolution: Option<FieldResolutionWire>,
    #[serde(skip_serializing_if = "Option::is_none")]
    spatial_diff: Option<SpatialDiffWire>,
    #[serde(skip_serializing_if = "Option::is_none")]
    spatial_keyframe: Option<SpatialKeyframeWire>,
    #[serde(skip_serializing_if = "Option::is_none")]
    keyframe_eviction: Option<KeyframeEvictionWire>,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WireMark {
    status: String,
    reason_code: String,
    provenance: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Envelope<O = Observation> {
    pub mark: Option<WireMark>,
    pub observation: O,
    pub content_digest: Option<String>,
}

struct PlatformNormalizer;
impl Normalizer for PlatformNormalizer {
    fn normalize(&self, raw: &RawObservation) -> Result<EvidenceEnvelope, NormalizeError> {
        let decode = || -> io::Result<EvidenceEnvelope> {
            let observation: Observation = serde_json::from_slice(&raw.payload)?;
            observation.seal(&raw.source_id, raw.received_at)
        };
        decode().map_err(|e| NormalizeError {
            source_id: raw.source_id.clone(),
            mark: Mark {
                status: MarkStatus::Invalid,
                reason_code: e.to_string(),
                provenance: vec![format!("source:{}", raw.source_id)],
            },
        })
    }
}

impl Observation {
    fn source_id(&self) -> &str {
        self.source.as_deref().unwrap_or(&self.platform_id)
    }

    fn claim_id(&self, source: &str) -> io::Result<String> {
        let base = self.capture_claim_id(source)?;
        if self.data_handling_profile.is_none()
            && self.redaction_lineage.is_none()
            && self.retention_hold.is_none()
            && self.purge_audit.is_none()
            && self.media_stream_anchor.is_none()
        {
            return Ok(base);
        }
        // Distinguish concurrent records and a clearance from its original hold.
        // Receipt time stays outside the replay identity.
        Ok(serde_json::to_string(&(
            base,
            "handling-media-v1",
            &self.data_handling_profile,
            self.redaction_lineage.as_ref().map(|r| &r.0.redaction_id),
            self.retention_hold
                .as_ref()
                .map(|r| (&r.0.hold_id, r.0.created_at_utc_ms, r.0.hold_cleared)),
            self.purge_audit.as_ref().map(|r| &r.0.purge_id),
            self.media_stream_anchor.as_ref().map(|r| {
                (
                    &r.0.stream_session_id,
                    &r.0.sensor_id,
                    r.0.window_start_utc_ms,
                    r.0.window_end_utc_ms,
                )
            }),
        ))?)
    }

    fn capture_claim_id(&self, source: &str) -> io::Result<String> {
        let o = self;
        let base = match (&o.observability, &o.spatial_diff) {
            (obs, Some(diff)) => {
                let d = &diff.0;
                let sensor = &d.observability.0;
                serde_json::to_string(&(
                    source,
                    &o.adapter,
                    &o.platform_id,
                    obs.as_ref().map(|v| (&v.0.sensor_id, &v.0.subject_id)),
                    &sensor.sensor_id,
                    &sensor.subject_id,
                    &d.region_id,
                    &d.baseline.baseline_id,
                    &d.baseline.edition,
                ))?
            }
            (Some(obs), None) => serde_json::to_string(&(
                source,
                &o.adapter,
                &o.platform_id,
                &obs.0.sensor_id,
                &obs.0.subject_id,
            ))?,
            (None, None) => serde_json::to_string(&(source, &o.adapter, &o.platform_id))?,
        };
        // Preserve legacy claim bytes. Nested tuples separate sensor-local frame IDs
        // and spool windows without introducing a delimiter into user IDs.
        let frame = o
            .spatial_keyframe
            .as_ref()
            .map(|k| (&k.0.sensor_id, &k.0.keyframe_id));
        let eviction = o.keyframe_eviction.as_ref().map(|wire| {
            let e = &wire.0;
            (
                &e.spool_id,
                &e.sensor_id,
                e.window_start_monotonic_ns,
                e.window_end_monotonic_ns,
                &e.reason,
            )
        });
        let multiscale = o.multi_scale_observability.as_ref().map(|wire| {
            let m = &wire.0;
            (&m.observation_id, &m.sensor_id, &m.subject_id)
        });
        // A distinct tuple length keeps resolution IDs separate from sensor IDs,
        // even when all three strings match a multiscale observation.
        if let Some(wire) = &o.field_resolution {
            let r = &wire.0;
            let resolution = (&r.resolution_id, &r.finding_id, &r.episode_id);
            return Ok(serde_json::to_string(&(
                base, frame, eviction, multiscale, resolution,
            ))?);
        }
        if let Some(scope) = multiscale {
            return Ok(serde_json::to_string(&(base, frame, eviction, scope))?);
        }
        if frame.is_none() && eviction.is_none() {
            return Ok(base);
        }
        Ok(serde_json::to_string(&(base, frame, eviction))?)
    }

    fn seal(&self, source: &str, received_at: i64) -> io::Result<EvidenceEnvelope> {
        let o = self;
        if o.platform_id.is_empty()
            || !(-90.0..=90.0).contains(&o.lat_deg)
            || !(-180.0..=180.0).contains(&o.lon_deg)
            || !(0.0..=1.0).contains(&o.confidence)
            || !(0.0..=1.0).contains(&o.time_confidence)
            || o.alt_m.is_some_and(|x| !x.is_finite())
            || o.sigma_m.is_some_and(|x| !x.is_finite() || x < 0.0)
        {
            return Err(invalid("invalid observation values"));
        }
        let domain = match o.platform_domain.to_ascii_lowercase().as_str() {
            "air" => PlatformDomain::Air,
            "ground" => PlatformDomain::Ground,
            "surface" => PlatformDomain::Surface,
            "subsurface" => PlatformDomain::Subsurface,
            "space" => PlatformDomain::Space,
            "unknown" => PlatformDomain::Unknown,
            _ => return Err(invalid("invalid platform_domain")),
        };
        let mut notes = Vec::new();
        o.evidence_notes(&mut notes)?;
        if let Some(sigma) = o.sigma_m {
            notes.push(QualityNote::neutral(format!("sigma_m:{sigma}")));
        } else {
            notes.push(QualityNote::degraded(
                "missing sigma_m",
                "field-missing:sigma",
            ));
        }
        if o.observed_at_us.is_none() {
            notes.push(QualityNote::degraded(
                "missing observed_at_us",
                "time-missing",
            ));
        }
        // Bind optional sensor declarations into the seal; legacy envelopes omit both.
        if let Some(datum) = &o.alt_datum {
            notes.push(QualityNote::neutral(format!("alt_datum:{datum}")));
        }
        if let Some(basis) = &o.clock_basis {
            notes.push(QualityNote::neutral(format!("clock_basis:{basis}")));
        }
        if let Some(vertical) = &o.vertical_context {
            vertical.0.append_notes(domain, o.alt_m, &mut notes)?;
        }
        if let Some(obs) = &o.observability {
            obs.append_notes(&mut notes)?;
        }
        if let Some(m) = &o.multi_scale_observability {
            m.0.append_notes(&mut notes)?;
        }
        if let Some(d) = &o.spatial_diff {
            d.0.append_notes(&mut notes)?;
        }
        if let Some(k) = &o.spatial_keyframe {
            k.0.append_notes(&mut notes)?;
        }
        if let Some(e) = &o.keyframe_eviction {
            e.0.append_notes(&mut notes)?;
        }
        if let Some(resolution) = &o.field_resolution {
            resolution.0.append_notes(&mut notes)?;
        }
        let mark = derive_mark(&ObservationQuality {
            source_id: source.to_owned(),
            adapter_slug: o.adapter.clone(),
            time_confidence: o.time_confidence,
            notes,
        });
        let claim_id = self.claim_id(source)?;
        Ok(seal_observation(
            ComObject::PlatformState(PlatformState {
                platform_id: o.platform_id.clone(),
                mode: o.mode.clone(),
                platform_domain: domain,
                position: Some(Position {
                    lat_deg: o.lat_deg,
                    lon_deg: o.lon_deg,
                    alt_m: o.alt_m,
                }),
                timestamps: Timestamps {
                    observed_at: o.observed_at_us,
                    received_at,
                    time_confidence: o.time_confidence,
                },
            }),
            Claim {
                claim_id,
                confidence: o.confidence,
                mark,
                confidence_basis: None,
            },
        ))
    }
}

impl WireMark {
    fn from_core(mark: &Mark) -> Self {
        Self {
            status: format!("{:?}", mark.status).to_uppercase(),
            reason_code: mark.reason_code.clone(),
            provenance: mark.provenance.clone(),
        }
    }
}

impl Envelope {
    pub(crate) fn normalize(&self) -> io::Result<EvidenceEnvelope> {
        let o = &self.observation;
        let sealed = o.seal(o.source_id(), o.received_at_ms)?;
        self.verify(&sealed)?;
        Ok(sealed)
    }
}

impl<O> Envelope<O> {
    fn sealed(observation: O, core: &EvidenceEnvelope) -> io::Result<Self> {
        Ok(Self {
            observation,
            mark: Some(WireMark::from_core(&core.claim.mark)),
            content_digest: Some(digest(core)?),
        })
    }

    fn verify(&self, sealed: &EvidenceEnvelope) -> io::Result<()> {
        if let Some(mark) = &self.mark
            && *mark != WireMark::from_core(&sealed.claim.mark)
        {
            return Err(invalid("MARK mismatch"));
        }
        if let Some(expected) = &self.content_digest
            && expected != &digest(sealed)?
        {
            return Err(invalid("content_digest mismatch"));
        }
        Ok(())
    }
}

impl Envelope<ProfileObservation> {
    fn verified_profile(&self) -> io::Result<EvidenceEnvelope> {
        if self.content_digest.is_none() || self.mark.is_none() {
            return Err(invalid("missing profile digest or MARK"));
        }
        let core = self.observation.normalize()?;
        self.verify(&core)?;
        Ok(core)
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(untagged)]
pub(crate) enum StoredEnvelope {
    Platform(Envelope),
    Profile(Envelope<ProfileObservation>),
}
impl StoredEnvelope {
    pub(crate) fn eviction_metadata(&self) -> (&'static str, i64) {
        let o = match self {
            Self::Platform(e) => &e.observation,
            Self::Profile(e) => {
                let t = &e.observation.vertical_profile.timestamps;
                return (
                    "vertical_profile",
                    t.observed_at
                        .map_or(t.received_at, |us| us.div_euclid(1000)),
                );
            }
        };
        // Attribute a composite envelope once, to its primary evidence.
        let kind = if o.spatial_keyframe.is_some() {
            "spatial_keyframe"
        } else if o.multi_scale_observability.is_some() {
            "multi_scale_observability"
        } else if o.spatial_diff.is_some() {
            "spatial_diff"
        } else if o.keyframe_eviction.is_some() {
            "keyframe_eviction"
        } else if o.field_resolution.is_some() {
            "field_resolution"
        } else if o.observability.is_some() {
            "observability"
        } else if o.operating_envelope_audit.is_some() {
            "operating_envelope_audit"
        } else if !o.subsystem_faults.is_empty() {
            "subsystem_faults"
        } else if o.platform_contact_state.is_some() {
            "platform_contact_state"
        } else if o.spatial_field_summary.is_some() {
            "spatial_field_summary"
        } else if o.outbound_suppression.is_some() {
            "outbound_suppression"
        } else if o.redaction_lineage.is_some() {
            "redaction_lineage"
        } else if o.retention_hold.is_some() {
            "retention_hold"
        } else if o.purge_audit.is_some() {
            "purge_audit"
        } else if o.media_stream_anchor.is_some() {
            "media_stream_anchor"
        } else if o.data_handling_profile.is_some() {
            "data_handling_profile"
        } else {
            "platform_state"
        };
        (
            kind,
            o.observed_at_us
                .map_or(o.received_at_ms, |us| us.div_euclid(1000)),
        )
    }

    pub const fn content_digest(&self) -> Option<&String> {
        match self {
            Self::Platform(e) => e.content_digest.as_ref(),
            Self::Profile(e) => e.content_digest.as_ref(),
        }
    }
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut encoded = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        encoded.push(char::from(DIGITS[usize::from(byte >> 4)]));
        encoded.push(char::from(DIGITS[usize::from(byte & 15)]));
    }
    encoded
}
fn digest(e: &EvidenceEnvelope) -> io::Result<String> {
    e.content_digest
        .as_ref()
        .map(|bytes| hex(bytes))
        .ok_or_else(|| invalid("missing core digest"))
}

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct RelayOptions {
    #[serde(default)]
    priority: Lane,
    relay: Option<bool>,
    hops: Option<u32>,
    max_hops: Option<u32>,
}

#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(try_from = "u8", into = "u8")]
pub(crate) struct Lane(pub u8);
impl Default for Lane {
    fn default() -> Self {
        Self(2)
    }
}
impl TryFrom<u8> for Lane {
    type Error = &'static str;
    fn try_from(v: u8) -> Result<Self, Self::Error> {
        if v <= 3 {
            Ok(Self(v))
        } else {
            Err("priority outside 0..3")
        }
    }
}
impl From<Lane> for u8 {
    fn from(v: Lane) -> Self {
        v.0
    }
}
#[derive(Clone, Copy, Default, Serialize, Deserialize)]
pub(crate) struct Route {
    #[serde(default)]
    pub priority: Lane,
    pub hops: u32,
    pub max_hops: Option<u32>,
}

impl RelayOptions {
    fn outbound(&self, default_relay: bool) -> Option<Route> {
        let hops = self.hops.unwrap_or(0);
        (self.relay.unwrap_or(default_relay) && self.max_hops.is_none_or(|cap| hops < cap)).then(
            || Route {
                priority: self.priority,
                hops: hops.saturating_add(1),
                max_hops: self.max_hops,
            },
        )
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Health,
    Stats,
    Observations {
        #[serde(default)]
        after: u64,
    },
    Drain,
    PeekDrain {
        #[serde(default)]
        max_items: Option<usize>,
        #[serde(default)]
        max_bytes: Option<usize>,
    },
    CommitDrain {
        peer_node_id: String,
        receipts: Vec<DrainReceipt>,
    },
    Compact,
    Link {
        state: Link,
    },
    Merge {
        vc: Clock,
    },
    Receive {
        envelope: Envelope,
        vc: Clock,
        #[serde(flatten)]
        options: RelayOptions,
    },
    IngestProfile {
        #[serde(default)]
        priority: Lane,
        #[serde(with = "ProfileWire")]
        profile: VerticalProfile,
        vc: Option<Clock>,
        source: String,
        received_at_ms: i64,
        #[serde(default = "one")]
        confidence: f32,
    },
    ReceiveProfile {
        envelope: Envelope<ProfileObservation>,
        vc: Clock,
        #[serde(flatten)]
        options: RelayOptions,
    },
    EncodeProfileSummary {
        envelope: Envelope<ProfileObservation>,
    },
    DecodeProfileSummary {
        summary_hex: String,
        source: String,
        received_at_ms: i64,
    },
    Ingest {
        #[serde(default)]
        priority: Option<Lane>,
        #[serde(flatten)]
        observation: Observation,
        vc: Option<Clock>,
    },
}
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Link {
    #[default]
    Up,
    Down,
}

pub struct NodeState {
    pub store: DurableStoreAndForward,
    start: Instant,
    instance: String,
    observation_seq: u64,
    // Bounded in both bytes and records, independent of the delivery queue.
    recent: VecDeque<(u64, usize, Value)>,
    recent_bytes: usize,
    node_id: String,
    default_relay: bool,
}
impl NodeState {
    #[must_use]
    pub fn new(store: DurableStoreAndForward) -> Self {
        Self::configured(store, "local".into(), true)
    }

    #[must_use]
    pub fn configured(store: DurableStoreAndForward, node_id: String, default_relay: bool) -> Self {
        Self {
            node_id,
            default_relay,
            store,
            start: Instant::now(),
            instance: format!("{}-{}", std::process::id(), now_ms()),
            observation_seq: 0,
            recent: VecDeque::new(),
            recent_bytes: 0,
        }
    }
    pub fn handle(&mut self, line: &[u8]) -> Value {
        let mut input: Value = match serde_json::from_slice(line) {
            Ok(input) => input,
            Err(e) => return json!({"ok":false,"mark":"INVALID","error":e.to_string()}),
        };
        let profile_op = matches!(
            input["op"].as_str(),
            Some(
                "ingest_profile"
                    | "receive_profile"
                    | "encode_profile_summary"
                    | "decode_profile_summary"
            )
        );
        if input["op"] == "ingest" && input.get("received_at_ms").is_none() {
            input["received_at_ms"] = now_ms().into();
        }
        if input["op"] == "ingest_profile" {
            let received = input["received_at_ms"].clone();
            if let Some(time) = input
                .pointer_mut("/profile/timestamps")
                .and_then(Value::as_object_mut)
            {
                time.insert("received_at".into(), received);
            }
        }
        match serde_json::from_value(input)
            .map_err(invalid)
            .and_then(|req| self.handle_request(req))
        {
            Ok(v) => v,
            Err(e) if e.kind() == io::ErrorKind::InvalidData && profile_op => {
                json!({"ok":false,"mark":{"status":"INVALID","reason_code":e.to_string()},"error":e.to_string()})
            }
            Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                json!({"ok":false,"mark":"INVALID","error":e.to_string()})
            }
            Err(e) => json!({"ok":false,"error":e.to_string()}),
        }
    }
    fn stats(&self) -> Value {
        let mut response = self.store.stats();
        response["node_id"] = json!(self.node_id);
        response["default_relay"] = json!(self.default_relay);
        response
    }
    fn handle_request(&mut self, req: Request) -> io::Result<Value> {
        let now = now_ms();
        // Both drain phases decide when expiry may mutate the queue.
        if !matches!(req, Request::PeekDrain { .. } | Request::CommitDrain { .. }) {
            self.store.prune(now)?;
        }
        let state = &self.store.state;
        match req {
            Request::Health => Ok(
                json!({"ok":true,"status":"ready","node_id":self.node_id,"default_relay":self.default_relay,"version":env!("CARGO_PKG_VERSION"),"uptime_ms":self.start.elapsed().as_millis(),"link":state.link,"pending_len":state.pending.len(),"durable":self.store.durable(),"pid":std::process::id()}),
            ),
            Request::Stats => Ok(self.stats()),
            Request::Observations { after } => Ok(self.observations(after)),
            Request::Compact => {
                self.store.compact()?;
                Ok(json!({"ok":true}))
            }
            Request::Link { state } => {
                self.store.commit(Event::Link(state))?;
                Ok(json!({"ok":true,"link":state}))
            }
            Request::Merge { vc } => {
                self.store.commit(Event::Merge(vc))?;
                Ok(json!({"ok":true,"vc":self.store.state.local_vc}))
            }
            Request::Drain => self.store.drain(),
            Request::PeekDrain {
                max_items,
                max_bytes,
            } => self.store.peek_drain(now, max_items, max_bytes),
            Request::CommitDrain {
                peer_node_id,
                receipts,
            } => self.store.commit_drain(&peer_node_id, &receipts, now),
            Request::IngestProfile {
                mut profile,
                priority,
                vc,
                source,
                received_at_ms,
                confidence,
            } => {
                profile.timestamps.received_at = received_at_ms;
                let observation = ProfileObservation {
                    vertical_profile: profile,
                    source,
                    confidence,
                    summary_hex: None,
                };
                let core = observation.normalize()?;
                let envelope = Envelope::sealed(observation, &core)?;
                self.push(
                    StoredEnvelope::Profile(envelope),
                    &core,
                    &vc.unwrap_or_else(|| self.next_clock()),
                    Some(Route {
                        priority,
                        ..Route::default()
                    }),
                    now,
                )
            }
            Request::ReceiveProfile {
                envelope,
                vc,
                options,
            } => {
                let core = envelope.verified_profile()?;
                self.receive(StoredEnvelope::Profile(envelope), &core, &vc, &options, now)
            }
            Request::EncodeProfileSummary { envelope } => {
                let bytes = encode_vertical_profile_summary(&envelope.verified_profile()?)
                    .map_err(|e| invalid(format!("invalid profile summary: {e:?}")))?;
                Ok(json!({"ok":true,"summary_hex":hex(&bytes),"byte_len":bytes.len()}))
            }
            Request::DecodeProfileSummary {
                summary_hex,
                source,
                received_at_ms,
            } => {
                let (observation, core) =
                    ProfileObservation::decode(&summary_hex, source, received_at_ms)?;
                Ok(json!({"ok":true,"envelope":Envelope::sealed(observation, &core)?}))
            }
            Request::Receive {
                envelope,
                vc,
                options,
            } => self.receive_platform(envelope, &vc, &options, now),
            Request::Ingest {
                observation,
                vc,
                priority,
            } => self.ingest(observation, vc, now, priority),
        }
    }

    /// Read accepted telemetry without pruning or consuming the delivery queue.
    #[must_use]
    pub fn observations(&self, after: u64) -> Value {
        let items: Vec<_> = self
            .recent
            .iter()
            .filter(|(seq, _, _)| *seq > after)
            .map(|(_, _, row)| row)
            .collect();
        let stats = self.store.observation_stats();
        json!({"ok":true, "instance":self.instance, "cursor":self.observation_seq,
               "items":items, "stats":stats})
    }

    fn ingest(
        &mut self,
        observation: Observation,
        vc: Option<Clock>,
        now: i64,
        priority: Option<Lane>,
    ) -> io::Result<Value> {
        let priority = priority.unwrap_or_else(|| {
            if observation.spatial_diff.is_some()
                || observation.observability.is_some()
                || observation.keyframe_eviction.is_some()
            {
                Lane(1)
            } else {
                Lane(2)
            }
        });
        let vc = vc.unwrap_or_else(|| self.next_clock());
        let core = PlatformNormalizer
            .normalize(&RawObservation {
                source_id: observation.source_id().to_owned(),
                received_at: observation.received_at_ms,
                payload: serde_json::to_vec(&observation)?,
            })
            .map_err(|e| invalid(e.mark.reason_code))?;
        let envelope = Envelope::sealed(observation, &core)?;
        self.push(
            StoredEnvelope::Platform(envelope),
            &core,
            &vc,
            Some(Route {
                priority,
                ..Route::default()
            }),
            now,
        )
    }

    fn receive_platform(
        &mut self,
        mut envelope: Envelope,
        vc: &Clock,
        options: &RelayOptions,
        now: i64,
    ) -> io::Result<Value> {
        let core = envelope.normalize()?;
        envelope.mark = Some(WireMark::from_core(&core.claim.mark));
        envelope.content_digest = Some(digest(&core)?);
        self.receive(StoredEnvelope::Platform(envelope), &core, vc, options, now)
    }

    fn receive(
        &mut self,
        envelope: StoredEnvelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        options: &RelayOptions,
        now: i64,
    ) -> io::Result<Value> {
        let route = options.outbound(self.default_relay);
        let mut response = self.push(envelope, core, vc, route, now)?;
        response["durable"] = json!(self.store.durable());
        response["receipt_node_id"] = json!(self.node_id);
        response["relayed"] = json!(response["ok"] == true && route.is_some());
        Ok(response)
    }

    fn next_clock(&self) -> Clock {
        let mut clock = VectorClock(self.store.state.local_vc.clone());
        clock.increment(&self.node_id);
        clock.0
    }

    fn push(
        &mut self,
        envelope: StoredEnvelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        route: Option<Route>,
        now: i64,
    ) -> io::Result<Value> {
        let mark = match core.claim.mark.status {
            MarkStatus::Ok => "OK",
            MarkStatus::Degraded => "DEGRADED",
            _ => "INVALID",
        };
        let digest = digest(core)?;
        let include_envelope = matches!(&envelope, StoredEnvelope::Profile(_));
        let wire = serde_json::to_value(&envelope)?;
        let key = musubi_core::store_and_forward::replay_key(core);
        // Ingest and relay share priority floors. Preserve any more urgent lane.
        let mut route = route;
        let mut would_evict = false;
        if let (Some(route), StoredEnvelope::Platform(e)) = (&mut route, &envelope) {
            let o = &e.observation;
            let resolution = o.field_resolution.is_some();
            if resolution
                || o.multi_scale_observability.is_some()
                || o.redaction_lineage.is_some()
                || o.retention_hold.is_some()
                || o.purge_audit.is_some()
            {
                route.priority.0 = route.priority.0.min(1);
            } else if o.media_stream_anchor.is_some() {
                route.priority.0 = route.priority.0.min(2);
            }
            // A resolution may never displace pending sensor evidence at capacity.
            if resolution {
                let stats = self.store.observation_stats();
                would_evict = stats["pending_len"] == stats["capacity"];
            }
        }
        let outcome = if would_evict {
            "rejected_priority"
        } else {
            self.store.push(
                route.map(|route| Item {
                    wal_item_id: 0,
                    route,
                    envelope,
                    vc: vc.clone(),
                    queued_ms: now,
                }),
                vc,
                key,
                &digest,
            )?
        };
        let accepted = !outcome.starts_with("rejected_");
        let mut result =
            json!({"ok":accepted,"outcome":outcome,"content_digest":digest,"mark":mark,"vc":vc});
        if accepted {
            self.observation_seq += 1;
            let seq = self.observation_seq;
            let row = json!({"seq":seq, "arrival_ms":now, "envelope":wire});
            let bytes = serde_json::to_vec(&row)?.len();
            self.recent.push_back((seq, bytes, row));
            self.recent_bytes += bytes;
            while self.recent.len() > 256 || self.recent_bytes > 4 * 1024 * 1024 {
                if let Some((_, size, _)) = self.recent.pop_front() {
                    self.recent_bytes -= size;
                }
            }
        }
        if include_envelope {
            result["accepted"] = accepted.into();
            result["envelope"] = wire;
        }
        Ok(result)
    }
}
