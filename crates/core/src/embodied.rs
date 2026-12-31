//! Spatial claims, physical observability and clock correlation.
#![forbid(unsafe_code)]

use musubi_types::{
    AnchoredInstant, BarrierEvidenceBasis, CausalOrdering, ClockSyncStatus,
    EmbodiedObservation as Observation, EvidenceOriginBasis, FieldResolutionRecord, GeoidModelKind,
    KeyframeEvictionRecord, Mark, MarkStatus, MultiScaleObservabilityRecord, NodeRoleKind,
    NucState, ObservabilityAssessment, ObservabilityDisposition, OcclusionRemediationClass,
    PlatformDomain, RadiometricBasis, ResolvedMslMeshLayer, ScaleBandVerdict, SensorModality,
    SpaceAndEmbodiedClockBasis, SpatialDiffAssessment, SpatialDiffDisposition,
    SpatialKeyframeRecord, TargetScaleBand, VerticalPositionContext, VerticalReferenceDatum,
};
use musubi_types::{
    DataHandlingProfile, MediaPlaneTransportKind, MediaPoseBindingStatus, MediaPreemptionState,
    MediaStreamAnchorRecord, PurgeAuditRecord, PurgeBasis, RedactionLineageRecord,
    RetentionHoldRecord,
};
use sha2::{Digest, Sha256};
use std::cmp::Ordering;

/// Earliest accepted UTC reference (2020-01-01T00:00:00Z).
pub const MIN_PLAUSIBLE_CORRELATED_UTC_NS: i128 = 1_577_836_800_000_000_000;

/// Report all faults in the correlation, giving malformed anchors precedence.
#[must_use]
pub fn clock_anchor_mark(instant: &AnchoredInstant) -> Mark {
    let anchor = &instant.anchor;
    let (start, end) = anchor.valid_window_monotonic_ns;
    let invalid = anchor.clock_id.trim().is_empty() || start > end;
    let mut reasons = Vec::new();
    if invalid {
        reasons.push("invalid-clock-anchor");
    }
    if anchor.status == ClockSyncStatus::ReferenceCut {
        reasons.push("clock-reference-cut");
    }
    if anchor.status == ClockSyncStatus::Unsynchronized
        || anchor
            .correlated_utc_ref_ns
            .is_none_or(|utc| utc < MIN_PLAUSIBLE_CORRELATED_UTC_NS)
    {
        reasons.push("clock-unanchored");
    }
    if !(start..=end).contains(&instant.observed_monotonic_ns) {
        reasons.push("clock-correlation-expired");
    }
    let status = if invalid {
        MarkStatus::Invalid
    } else if reasons.is_empty() {
        reasons.push("clock-anchored");
        MarkStatus::Ok
    } else {
        MarkStatus::Degraded
    };
    Mark {
        status,
        reason_code: reasons.join("|"),
        provenance: vec!["clock-anchor-v1".into()],
    }
}

/// Round drift away from zero on either side of the reference instant.
#[must_use]
pub fn anchored_uncertainty_ns(instant: &AnchoredInstant) -> Option<u64> {
    if clock_anchor_mark(instant).status != MarkStatus::Ok {
        return None;
    }
    let anchor = &instant.anchor;
    let elapsed = instant
        .observed_monotonic_ns
        .abs_diff(anchor.monotonic_ref_ns);
    let drift = (u128::from(elapsed) * u128::from(anchor.drift_ppb))
        .div_ceil(1_000_000_000)
        .try_into()
        .ok()?;
    anchor.base_uncertainty_ns.checked_add(drift)
}

/// Return UTC and its uncertainty only if both are supported and representable.
#[must_use]
pub fn project_correlated_utc_ns(instant: &AnchoredInstant) -> Option<(i128, u64)> {
    let sigma = anchored_uncertainty_ns(instant)?;
    let delta =
        i128::from(instant.observed_monotonic_ns) - i128::from(instant.anchor.monotonic_ref_ns);
    let utc = instant.anchor.correlated_utc_ref_ns?.checked_add(delta)?;
    Some((utc, sigma))
}

/// Use a shared monotonic timeline within one boot. Else require strict UTC separation.
#[must_use]
pub fn compare_anchored_instants(a: &AnchoredInstant, b: &AnchoredInstant) -> CausalOrdering {
    let order = if !a.anchor.clock_id.trim().is_empty()
        && a.anchor.clock_id == b.anchor.clock_id
        && a.anchor.boot_epoch == b.anchor.boot_epoch
    {
        a.observed_monotonic_ns.cmp(&b.observed_monotonic_ns)
    } else {
        let (Some((utc_a, sigma_a)), Some((utc_b, sigma_b))) =
            (project_correlated_utc_ns(a), project_correlated_utc_ns(b))
        else {
            return CausalOrdering::OrderUnknown;
        };
        // The distance between two representable instants can exceed i128::MAX.
        let bound = u128::from(sigma_a) + u128::from(sigma_b);
        if utc_a.abs_diff(utc_b) <= bound {
            return CausalOrdering::OrderUnknown;
        }
        utc_a.cmp(&utc_b)
    };
    match order {
        Ordering::Less => CausalOrdering::Before,
        Ordering::Greater => CausalOrdering::After,
        Ordering::Equal => CausalOrdering::OrderUnknown,
    }
}

#[must_use]
pub fn spatial_mark(o: &Observation) -> Mark {
    let mut reasons = Vec::new();
    let (start, end) = o.sampling_window_us;
    let invalid = start > end || o.subject_id.trim().is_empty();
    if invalid {
        reasons.push("invalid-spatial-context");
    }
    if o.joints_required {
        if o.joint_samples_digest.is_none() || o.joint_sample_us.is_none() {
            reasons.push("joint-state-missing");
        } else if o
            .joint_sample_us
            .is_some_and(|t| !(start..=end).contains(&t))
        {
            reasons.push("joint-state-stale");
        }
    }
    if o.clock_skew_us
        .is_some_and(|v| v.unsigned_abs() > o.max_skew_us)
    {
        reasons.push("clock-skew-exceeded");
    }
    if o.joints_required && o.clock_skew_us.is_none() {
        reasons.push("clock-skew-unknown");
    }
    if !o.frame_chain_complete || o.source_frame.trim().is_empty() || o.root_frame.trim().is_empty()
    {
        reasons.push("frame-chain-incomplete");
    }
    if o.self_occluded {
        reasons.push("self-occluded");
    }
    if o.radiometric_basis == RadiometricBasis::VendorAutocorrected {
        reasons.push("radiometric-vendor-autocorrected");
    }
    if o.saa_seu_suspect {
        reasons.push("saa-radiation-seu-suspect");
    }
    if o.clock_basis == SpaceAndEmbodiedClockBasis::SpacecraftElapsedCcsds
        && o.correlation_digest.is_none()
    {
        reasons.push("clock-sclk-uncorrelated");
    }
    Mark {
        status: if invalid {
            MarkStatus::Invalid
        } else if reasons.is_empty() {
            MarkStatus::Ok
        } else {
            MarkStatus::Degraded
        },
        reason_code: reasons.join("|"),
        provenance: vec!["embodied-v1".into()],
    }
}

/// Length-prefixed UTF-8, big endian integers, explicit option discriminants.
#[must_use]
pub fn canonical_bytes(o: &Observation) -> Vec<u8> {
    let mut b = b"musubi.embodied/1\0".to_vec();
    b.extend(o.observation_digest);
    for s in [&o.subject_id, &o.source_frame, &o.root_frame] {
        b.extend((s.len() as u64).to_be_bytes());
        b.extend(s.as_bytes());
    }
    b.extend(o.sampling_window_us.0.to_be_bytes());
    b.extend(o.sampling_window_us.1.to_be_bytes());
    b.extend(o.configuration_digest);
    for d in [
        o.joint_samples_digest,
        o.calibration_digest,
        o.correlation_digest,
    ] {
        b.push(u8::from(d.is_some()));
        if let Some(v) = d {
            b.extend(v);
        }
    }
    for t in [o.clock_skew_us, o.joint_sample_us] {
        b.push(u8::from(t.is_some()));
        if let Some(v) = t {
            b.extend(v.to_be_bytes());
        }
    }
    b.extend(o.max_skew_us.to_be_bytes());
    b.extend([
        o.clock_basis as u8,
        o.radiometric_basis as u8,
        u8::from(o.joints_required),
        u8::from(o.frame_chain_complete),
        u8::from(o.self_occluded),
        u8::from(o.saa_seu_suspect),
    ]);
    b.extend(spatial_mark(o).reason_code.as_bytes());
    b
}
#[must_use]
pub fn content_digest(o: &Observation) -> [u8; 32] {
    Sha256::digest(canonical_bytes(o)).into()
}

/// Small-angle projected extent in effective pixels at the supplied slant range.
#[must_use]
pub fn expected_optical_extent_px(
    projected_target_extent_m: f64,
    slant_range_m: f64,
    effective_ifov_rad: f64,
) -> Option<f64> {
    if !projected_target_extent_m.is_finite()
        || projected_target_extent_m < 0.0
        || !slant_range_m.is_finite()
        || slant_range_m <= 0.0
        || !effective_ifov_rad.is_finite()
        || effective_ifov_rad <= 0.0
    {
        return None;
    }
    let px = projected_target_extent_m / (slant_range_m * effective_ifov_rad);
    px.is_finite().then_some(px)
}

fn invalid_observability_context(a: &ObservabilityAssessment) -> bool {
    a.subject_id.trim().is_empty()
        || a.sensor_id.trim().is_empty()
        || (matches!(
            a.modality,
            SensorModality::OpticalRgb | SensorModality::AcousticSonar
        ) != (a.nuc_state == NucState::NotApplicable))
        || [
            a.slant_range_m,
            a.effective_ifov_rad,
            a.min_detectable_extent_px,
        ]
        .into_iter()
        .flatten()
        .any(|v| !v.is_finite() || v <= 0.0)
        || a.projected_target_extent_m
            .is_some_and(|v| !v.is_finite() || v < 0.0)
        // SNR in decibels can legitimately be negative.
        || a.observed_snr_db.is_some_and(|v| !v.is_finite())
        || a.min_detectable_snr_db.is_some_and(|v| !v.is_finite())
}

fn threshold_fault(a: &ObservabilityAssessment) -> Option<&'static str> {
    let Some(range) = a.slant_range_m else {
        return Some("slant-range-unknown");
    };
    let below = match a.modality {
        SensorModality::OpticalRgb
        | SensorModality::ThermalLwirRadiometric
        | SensorModality::ThermalLwirNormalized => {
            let (Some(extent), Some(ifov), Some(min_px)) = (
                a.projected_target_extent_m,
                a.effective_ifov_rad,
                a.min_detectable_extent_px,
            ) else {
                return Some("calibration-missing");
            };
            expected_optical_extent_px(extent, range, ifov).is_none_or(|px| px < min_px)
        }
        SensorModality::AcousticSonar => {
            let (Some(snr), Some(min_snr)) = (a.observed_snr_db, a.min_detectable_snr_db) else {
                return Some("calibration-missing");
            };
            snr < min_snr
        }
    };
    below.then_some("observability-below-threshold")
}

/// Assess the declared observation without inferring absence from zero detections.
#[must_use]
pub fn observability_mark(a: &ObservabilityAssessment) -> Mark {
    use ObservabilityDisposition::{CandidateObserved, NoCandidateInObservableRegion};

    let mut reasons = Vec::new();
    if invalid_observability_context(a) {
        reasons.push("invalid-observability-context");
    }
    if a.modality != a.pipeline_modality {
        reasons.push("modality-contract-mismatch");
    }
    if (a.requires_quantitative_temperature
        && (a.modality != SensorModality::ThermalLwirRadiometric
            || a.radiometric_basis != RadiometricBasis::Calibrated))
        || (a.modality == SensorModality::ThermalLwirNormalized
            && a.radiometric_basis == RadiometricBasis::Calibrated)
    {
        reasons.push("radiometric-claim-unsupported");
    }
    if (a.candidate_count == 0 && a.disposition == CandidateObserved)
        || (a.candidate_count > 0 && a.disposition == NoCandidateInObservableRegion)
    {
        reasons.push("invalid-observability-disposition");
    }

    let status = if reasons.is_empty() {
        physical_observability(a, &mut reasons)
    } else {
        MarkStatus::Invalid
    };
    Mark {
        status,
        reason_code: reasons.join("|"),
        provenance: vec!["observability-v1".into()],
    }
}

fn physical_observability(
    a: &ObservabilityAssessment,
    reasons: &mut Vec<&'static str>,
) -> MarkStatus {
    if a.time_coupled && a.sof_monotonic_ns.is_none() {
        reasons.push("sof-timestamp-missing");
    }
    if a.self_occluded {
        reasons.push("self-occluded");
    }
    if a.nuc_state == NucState::InProgress {
        reasons.push("nuc-in-progress");
    }
    if matches!(
        a.modality,
        SensorModality::ThermalLwirRadiometric | SensorModality::ThermalLwirNormalized
    ) && a.nuc_state == NucState::Unknown
    {
        reasons.push("nuc-state-unknown");
    }
    if a.window_fouling_or_wetting {
        reasons.push("window-fouling-or-wetting");
    }
    if a.thermal_contrast_collapsed {
        reasons.push("thermal-contrast-collapsed");
    }
    if a.radiometric_basis == RadiometricBasis::VendorAutocorrected {
        reasons.push("radiometric-vendor-autocorrected");
    }
    if a.calibration_id
        .as_deref()
        .is_none_or(|s| s.trim().is_empty())
    {
        reasons.push("calibration-missing");
    }
    if a.threshold_calibration_id
        .as_deref()
        .is_none_or(|s| s.trim().is_empty())
    {
        reasons.push("observability-threshold-uncalibrated");
    }
    if let Some(reason) = threshold_fault(a)
        && !reasons.contains(&reason)
    {
        reasons.push(reason);
    }
    if reasons.is_empty() {
        if a.disposition == ObservabilityDisposition::Abstain {
            reasons.push("observability-abstained");
        } else {
            reasons.push("observability-verified");
            return MarkStatus::Ok;
        }
    } else if a.candidate_count == 0 && a.disposition != ObservabilityDisposition::Abstain {
        reasons.insert(0, "invalid-observability-disposition");
        return MarkStatus::Invalid;
    }
    MarkStatus::Degraded
}

fn put_string(bytes: &mut Vec<u8>, text: &str) {
    bytes.extend((text.len() as u64).to_be_bytes());
    bytes.extend(text.as_bytes());
}

/// Declaration order, big-endian integers, UTF-8 with u64 byte lengths,
/// one-byte tags for options, enums and flags, then the derived reason string.
#[must_use]
pub fn observability_canonical_bytes(a: &ObservabilityAssessment) -> Vec<u8> {
    let mut b = b"musubi.observability/1\0".to_vec();
    put_string(&mut b, &a.subject_id);
    put_string(&mut b, &a.sensor_id);
    b.extend([
        a.modality as u8,
        a.pipeline_modality as u8,
        a.radiometric_basis as u8,
        u8::from(a.requires_quantitative_temperature),
        a.nuc_state as u8,
        u8::from(a.sof_monotonic_ns.is_some()),
    ]);
    if let Some(ns) = a.sof_monotonic_ns {
        b.extend(ns.to_be_bytes());
    }
    b.push(u8::from(a.time_coupled));
    for id in [&a.calibration_id, &a.threshold_calibration_id] {
        b.push(u8::from(id.is_some()));
        if let Some(s) = id {
            put_string(&mut b, s);
        }
    }
    for value in [
        a.slant_range_m,
        a.effective_ifov_rad,
        a.projected_target_extent_m,
        a.min_detectable_extent_px,
        a.observed_snr_db,
        a.min_detectable_snr_db,
    ] {
        b.push(u8::from(value.is_some()));
        if let Some(v) = value {
            let normalized = if v == 0.0 { 0.0 } else { v };
            b.extend(normalized.to_bits().to_be_bytes());
        }
    }
    b.extend([
        u8::from(a.thermal_contrast_collapsed),
        u8::from(a.window_fouling_or_wetting),
        u8::from(a.self_occluded),
    ]);
    b.extend(a.candidate_count.to_be_bytes());
    b.push(a.disposition as u8);
    put_string(&mut b, &observability_mark(a).reason_code);
    b
}

#[must_use]
pub fn observability_content_digest(a: &ObservabilityAssessment) -> [u8; 32] {
    Sha256::digest(observability_canonical_bytes(a)).into()
}

#[must_use]
pub fn subsystem_fault_content_digest(r: &musubi_types::SubsystemFaultInterval) -> [u8; 32] {
    let mut b = b"musubi.subsystem-fault/1\0".to_vec();
    put_string(&mut b, &r.fault_id);
    b.push(r.subsystem_kind as u8);
    put_string(&mut b, &r.fault_code);
    b.push(r.state as u8);
    b.extend(r.opened_at_us.to_be_bytes());
    put_optional_word(&mut b, r.closed_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.boot_epoch.map(u64::to_be_bytes));
    b.push(r.evidence_basis as u8);
    Sha256::digest(b).into()
}

#[must_use]
pub fn operating_envelope_audit_content_digest(
    r: &musubi_types::OperatingEnvelopeAuditRecord,
) -> [u8; 32] {
    let mut b = b"musubi.operating-envelope-audit/1\0".to_vec();
    put_string(&mut b, &r.envelope_id);
    b.push(r.verdict as u8);
    put_optional_word(&mut b, r.horizontal_margin_m.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.vertical_margin_m.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.time_margin_ms.map(i64::to_be_bytes));
    b.push(r.vertical_datum as u8);
    put_optional_word(&mut b, r.breach_opened_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.breach_closed_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.max_excursion_m.map(f64::to_be_bytes));
    put_string(&mut b, &r.reason_code);
    Sha256::digest(b).into()
}

#[must_use]
pub fn platform_contact_state_content_digest(
    r: &musubi_types::PlatformContactStateRecord,
) -> [u8; 32] {
    let mut b = b"musubi.platform-contact-state/1\0".to_vec();
    b.push(r.contact_state as u8);
    b.push(r.confirmation_basis as u8);
    put_optional_word(&mut b, r.intervention_phase.map(|v| [v as u8]));
    optional_text(&mut b, r.intervention_id.as_deref());
    put_optional_word(&mut b, r.transition_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.battery_remaining_pct.map(u8::to_be_bytes));
    put_optional_word(&mut b, r.battery_voltage_mv.map(u32::to_be_bytes));
    Sha256::digest(b).into()
}

#[must_use]
pub fn spatial_field_summary_content_digest(
    r: &musubi_types::SpatialFieldObservationSummary,
) -> [u8; 32] {
    let mut b = b"musubi.spatial-field-summary/1\0".to_vec();
    put_string(&mut b, &r.cell_or_segment_id);
    b.extend(r.window_start_us.to_be_bytes());
    b.extend(r.window_end_us.to_be_bytes());
    put_optional_word(&mut b, r.link_rssi_dbm.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.link_delivery_permille.map(u16::to_be_bytes));
    put_optional_word(&mut b, r.comm_lost_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.comm_restored_at_us.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.battery_remaining_pct.map(u8::to_be_bytes));
    put_optional_word(&mut b, r.power_draw_w.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.disturbance_speed_mps.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.disturbance_heading_deg.map(f64::to_be_bytes));
    put_optional_word(&mut b, r.disturbance_kind.map(|v| [v as u8]));
    put_optional_word(
        &mut b,
        r.estimated_remaining_endurance_s.map(u64::to_be_bytes),
    );
    put_optional_word(&mut b, r.estimated_return_duration_s.map(u64::to_be_bytes));
    put_optional_word(&mut b, r.endurance_uncertainty_s.map(u64::to_be_bytes));
    optional_text(&mut b, r.estimation_basis.as_deref());
    Sha256::digest(b).into()
}

#[must_use]
pub fn outbound_suppression_content_digest(
    r: &musubi_types::OutboundSuppressionSummary,
) -> [u8; 32] {
    let mut b = b"musubi.outbound-suppression/1\0".to_vec();
    put_string(&mut b, &r.record_kind);
    put_string(&mut b, &r.subject_or_region_id);
    b.extend(r.suppressed_count.to_be_bytes());
    b.extend(r.window_start_us.to_be_bytes());
    b.extend(r.window_end_us.to_be_bytes());
    b.push(r.reason as u8);
    Sha256::digest(b).into()
}

fn segment_distance([x, y]: [f64; 2], [ax, ay]: [f64; 2], [bx, by]: [f64; 2]) -> Option<f64> {
    let (dx, dy) = (bx - ax, by - ay);
    let length = dx.hypot(dy);
    if !length.is_finite() || length == 0.0 {
        return None;
    }
    let (ux, uy) = (dx / length, dy / length);
    let projection = (y - ay).mul_add(uy, (x - ax) * ux).clamp(0.0, length);
    let distance = (x - ax - projection * ux).hypot(y - ay - projection * uy);
    distance.is_finite().then_some(distance)
}

fn horizontal_margin(shape: &musubi_types::EnvelopeShape, point: [f64; 2]) -> Option<f64> {
    use musubi_types::EnvelopeShape::{Corridor, Point, Polygon};
    let [x, y] = point;
    if !x.is_finite() || !y.is_finite() {
        return None;
    }
    let margin = match shape {
        Point {
            center_m: [cx, cy],
            radius_m,
        } if *radius_m >= 0.0 => radius_m - (x - cx).hypot(y - cy),
        Corridor {
            path_m,
            half_width_m,
        } if path_m.len() >= 2 && *half_width_m >= 0.0 => {
            let mut min = f64::INFINITY;
            for pair in path_m.windows(2) {
                min = min.min(segment_distance(point, pair[0], pair[1])?);
            }
            half_width_m - min
        }
        Polygon { vertices_m } if vertices_m.len() >= 3 => {
            // Accept both open and explicitly closed rings.
            let vertices_m = if vertices_m.first() == vertices_m.last() {
                &vertices_m[..vertices_m.len() - 1]
            } else {
                vertices_m.as_slice()
            };
            if vertices_m.len() < 3 {
                return None;
            }
            let mut inside = false;
            let mut min = f64::INFINITY;
            let mut area = 0.0;
            let mut a = *vertices_m.last()?;
            for &b in vertices_m {
                min = min.min(segment_distance(point, a, b)?);
                area += a[1].mul_add(-b[0], a[0] * b[1]);
                if (a[1] > y) != (b[1] > y)
                    && x < (b[0] - a[0]).mul_add((y - a[1]) / (b[1] - a[1]), a[0])
                {
                    inside = !inside;
                }
                a = b;
            }
            if !area.is_finite() || area == 0.0 {
                return None;
            }
            if inside { min } else { -min }
        }
        _ => return None,
    };
    margin.is_finite().then_some(margin)
}

/// Signed margins are positive inside. A single sample cannot establish a breach interval.
#[must_use]
pub fn evaluate_operating_envelope_4d(
    envelope: &musubi_types::OperatingEnvelope4D,
    sample: &musubi_types::EnvelopeSample,
) -> musubi_types::OperatingEnvelopeAuditRecord {
    use musubi_types::{
        EnvelopeVerdict as Verdict,
        VerticalReferenceDatum::{MslGeoid, Unspecified, Wgs84EllipsoidHae},
    };
    let mut record = musubi_types::OperatingEnvelopeAuditRecord {
        envelope_id: envelope.envelope_id.clone(),
        vertical_datum: envelope.vertical_datum,
        verdict: Verdict::Abstain,
        horizontal_margin_m: horizontal_margin(&envelope.shape, sample.xy_m),
        vertical_margin_m: None,
        time_margin_ms: None,
        breach_opened_at_us: None,
        breach_closed_at_us: None,
        max_excursion_m: None,
        reason_code: "invalid-envelope-geometry-or-window".into(),
    };
    let Some(horizontal) = record.horizontal_margin_m else {
        return record;
    };
    if envelope.envelope_id.trim().is_empty()
        || envelope.start_ms > envelope.end_ms
        || envelope.floor_m > envelope.ceiling_m
        || envelope.approach_ms < 0
        || envelope.approach_m < 0.0
        || ![envelope.floor_m, envelope.ceiling_m, envelope.approach_m]
            .into_iter()
            .all(f64::is_finite)
    {
        return record;
    }
    let time = sample
        .time_ms
        .saturating_sub(envelope.start_ms)
        .min(envelope.end_ms.saturating_sub(sample.time_ms));
    record.time_margin_ms = Some(time);
    record.reason_code = "vertical-reference-unresolved".into();
    let Some(coordinate) = sample.vertical_m else {
        return record;
    };
    let height = match (
        sample.vertical_datum,
        envelope.vertical_datum,
        sample.geoid_separation_m,
    ) {
        (Unspecified, _, _) | (_, Unspecified, _) => return record,
        (a, b, _) if a == b => coordinate,
        (Wgs84EllipsoidHae, MslGeoid, Some(sep)) => coordinate - sep,
        (MslGeoid, Wgs84EllipsoidHae, Some(sep)) => coordinate + sep,
        _ => return record,
    };
    let vertical = (height - envelope.floor_m).min(envelope.ceiling_m - height);
    if !vertical.is_finite() {
        return record;
    }
    record.vertical_margin_m = Some(vertical);
    let (verdict, reason) = if horizontal.min(vertical) < 0.0 || time < 0 {
        (Verdict::Breached, "outside-4d-envelope")
    } else if horizontal.min(vertical) <= envelope.approach_m || time <= envelope.approach_ms {
        (Verdict::ApproachingBoundary, "near-4d-boundary")
    } else {
        (Verdict::Inside, "within-4d-envelope")
    };
    record.verdict = verdict;
    record.reason_code = reason.into();
    record
}

fn optional_text(b: &mut Vec<u8>, text: Option<&str>) {
    b.push(u8::from(text.is_some()));
    if let Some(value) = text {
        put_string(b, value);
    }
}
fn put_refs(b: &mut Vec<u8>, refs: &[String]) {
    b.extend((refs.len() as u64).to_be_bytes());
    for id in refs {
        put_string(b, id);
    }
}

/// Reject phone-like identifiers as well as free text.
#[must_use]
pub fn valid_task_refs(refs: &[String]) -> bool {
    refs.iter().all(|id| {
        (1..=64).contains(&id.len())
            && id
                .bytes()
                .all(|x| x.is_ascii_alphanumeric() || b"._:-".contains(&x))
            && !(id.bytes().all(|x| x.is_ascii_digit() || b".-".contains(&x))
                && id.bytes().filter(u8::is_ascii_digit).count() >= 7)
    })
}

fn evidence_mark(kind: &str, invalid: bool, degraded: bool) -> Mark {
    let (status, reason_code) = if invalid {
        (MarkStatus::Invalid, format!("invalid-{kind}"))
    } else if degraded {
        (MarkStatus::Degraded, kind.to_owned())
    } else {
        (MarkStatus::Ok, format!("{kind}-verified"))
    };
    Mark {
        status,
        reason_code,
        provenance: vec![format!("{kind}-v1")],
    }
}
fn handling_mark(kind: &str, status: MarkStatus, reason: &str) -> Mark {
    Mark {
        status,
        reason_code: reason.into(),
        provenance: vec![format!("{kind}-v1")],
    }
}

fn valid_hex(value: &str) -> bool {
    value.len() >= 64
        && value
            .bytes()
            .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
}

fn valid_digest(value: &str) -> bool {
    value.len() == 64 && valid_hex(value)
}

#[must_use]
pub fn data_handling_profile_mark(profile: &DataHandlingProfile) -> Mark {
    if *profile == DataHandlingProfile::Unspecified {
        handling_mark(
            "handling-profile",
            MarkStatus::Degraded,
            "handling-profile-unspecified",
        )
    } else {
        evidence_mark("handling-profile", false, false)
    }
}

#[must_use]
pub fn redaction_lineage_mark(r: &RedactionLineageRecord) -> Mark {
    let kind = "redaction-lineage";
    if [
        &r.redaction_id,
        &r.tool_or_model_id,
        &r.tool_version,
        &r.applied_scope,
    ]
    .iter()
    .any(|s| s.trim().is_empty())
        || [
            &r.parent_observation_digest,
            &r.parent_artifact_sha256_hex,
            &r.derived_artifact_sha256_hex,
            &r.config_digest,
        ]
        .iter()
        .any(|s| !valid_digest(s))
        || r.derived_artifact_sha256_hex == r.parent_artifact_sha256_hex
        || r.handling_profile_after == DataHandlingProfile::Unspecified
    {
        return handling_mark(kind, MarkStatus::Invalid, "redaction-lineage-invalid");
    }
    if r.handling_profile_before == DataHandlingProfile::ControlledDefense
        && matches!(
            r.handling_profile_after,
            DataHandlingProfile::CivilOpen | DataHandlingProfile::PublicSynthetic
        )
    {
        return handling_mark(
            kind,
            MarkStatus::Invalid,
            "controlled-defense-downgrade-forbidden",
        );
    }
    evidence_mark(kind, false, false)
}

#[must_use]
pub fn retention_hold_mark(r: &RetentionHoldRecord) -> Mark {
    let kind = "retention-hold";
    if r.hold_id.trim().is_empty()
        || r.policy_id.trim().is_empty()
        || r.authorized_role.trim().is_empty()
        || !valid_hex(&r.authorization_signature_hex)
        || r.window_end_utc_ms < r.window_start_utc_ms
        || r.expires_at_utc_ms <= r.created_at_utc_ms
        || r.target_artifact_digests.iter().any(|d| !valid_digest(d))
    {
        return handling_mark(kind, MarkStatus::Invalid, "retention-hold-invalid");
    }
    evidence_mark(kind, false, false)
}

#[must_use]
pub fn purge_audit_mark(r: &PurgeAuditRecord) -> Mark {
    let kind = "purge-audit";
    if r.active_retention_hold_overlap {
        return handling_mark(kind, MarkStatus::Invalid, "purge-blocked-by-retention-hold");
    }
    let post_mission = r.purge_basis == PurgeBasis::AuthorizedPostMissionPurge;
    if post_mission && !r.terminal_rest_confirmed {
        return handling_mark(kind, MarkStatus::Invalid, "purge-in-flight-forbidden");
    }
    if r.purge_id.trim().is_empty()
        || r.policy_id.trim().is_empty()
        || r.purged_artifact_digests.is_empty()
        || r.purged_artifact_digests.iter().any(|d| !valid_digest(d))
        || !r.storage_verified_unlinked
        || (post_mission
            && (r
                .authorized_role
                .as_ref()
                .is_none_or(|s| s.trim().is_empty())
                || !r
                    .authorization_signature_hex
                    .as_deref()
                    .is_some_and(valid_hex)))
    {
        return handling_mark(kind, MarkStatus::Invalid, "purge-audit-invalid");
    }
    if !r.unmanaged_external_media_remaining.is_empty() {
        return handling_mark(
            kind,
            MarkStatus::Degraded,
            "unmanaged-external-media-present",
        );
    }
    evidence_mark(kind, false, false)
}

#[must_use]
pub fn media_stream_anchor_mark(r: &MediaStreamAnchorRecord) -> Mark {
    let kind = "media-stream-anchor";
    if r.preemption_state == MediaPreemptionState::PausedForPriorityPreemption
        && r.allocated_media_kbps > 0
    {
        return handling_mark(kind, MarkStatus::Invalid, "media-preemption-nonzero-kbps");
    }
    if !r.clock_synced && r.pose_binding_status != MediaPoseBindingStatus::ClockUnsyncedAbstain {
        return handling_mark(kind, MarkStatus::Invalid, "media-unsynced-pose-claim");
    }
    if r.transport_kind == MediaPlaneTransportKind::RecordedClipPull
        && !r
            .clip_artifact_sha256_hex
            .as_deref()
            .is_some_and(valid_digest)
    {
        return handling_mark(kind, MarkStatus::Invalid, "media-clip-digest-missing");
    }
    if r.stream_session_id.trim().is_empty()
        || r.sensor_id.trim().is_empty()
        || r.window_end_utc_ms < r.window_start_utc_ms
        || r.linked_keyframe_digests.iter().any(|d| !valid_digest(d))
        || r.clip_artifact_sha256_hex
            .as_ref()
            .is_some_and(|d| !valid_digest(d))
    {
        return handling_mark(kind, MarkStatus::Invalid, "media-stream-anchor-invalid");
    }
    match r.pose_binding_status {
        MediaPoseBindingStatus::ClockUnsyncedAbstain => {
            handling_mark(kind, MarkStatus::Degraded, "media-clock-unsynced-abstain")
        }
        MediaPoseBindingStatus::MountUnspecifiedDegraded => {
            handling_mark(kind, MarkStatus::Degraded, "mount-angles-unspecified")
        }
        MediaPoseBindingStatus::ClockSyncedBound => evidence_mark(kind, false, false),
    }
}

#[must_use]
pub fn data_handling_profile_canonical_bytes(profile: &DataHandlingProfile) -> Vec<u8> {
    let mut b = b"musubi.data-handling-profile/1\0".to_vec();
    b.push(*profile as u8);
    b
}

#[must_use]
pub fn data_handling_profile_content_digest(profile: &DataHandlingProfile) -> [u8; 32] {
    Sha256::digest(data_handling_profile_canonical_bytes(profile)).into()
}

#[must_use]
pub fn redaction_lineage_canonical_bytes(r: &RedactionLineageRecord) -> Vec<u8> {
    let mut b = b"musubi.redaction-lineage/1\0".to_vec();
    put_string(&mut b, &r.redaction_id);
    crate::push_platform_domain(&mut b, r.platform_domain);
    put_string(&mut b, &r.parent_observation_digest);
    put_string(&mut b, &r.parent_artifact_sha256_hex);
    put_string(&mut b, &r.derived_artifact_sha256_hex);
    b.push(r.transform_kind as u8);
    put_string(&mut b, &r.tool_or_model_id);
    put_string(&mut b, &r.tool_version);
    put_string(&mut b, &r.config_digest);
    put_string(&mut b, &r.applied_scope);
    b.extend(r.generated_at_utc_ms.to_be_bytes());
    b.extend([
        r.handling_profile_before as u8,
        r.handling_profile_after as u8,
    ]);
    b
}

#[must_use]
pub fn redaction_lineage_content_digest(r: &RedactionLineageRecord) -> [u8; 32] {
    Sha256::digest(redaction_lineage_canonical_bytes(r)).into()
}

#[must_use]
pub fn retention_hold_canonical_bytes(r: &RetentionHoldRecord) -> Vec<u8> {
    let mut b = b"musubi.retention-hold/1\0".to_vec();
    put_string(&mut b, &r.hold_id);
    crate::push_platform_domain(&mut b, r.platform_domain);
    put_string(&mut b, &r.policy_id);
    b.push(r.reason as u8);
    put_string(&mut b, &r.authorized_role);
    put_string(&mut b, &r.authorization_signature_hex);
    b.extend(r.window_start_utc_ms.to_be_bytes());
    b.extend(r.window_end_utc_ms.to_be_bytes());
    put_refs(&mut b, &r.target_artifact_digests);
    b.extend(r.created_at_utc_ms.to_be_bytes());
    b.extend(r.expires_at_utc_ms.to_be_bytes());
    b.push(u8::from(r.hold_cleared));
    b
}

#[must_use]
pub fn retention_hold_content_digest(r: &RetentionHoldRecord) -> [u8; 32] {
    Sha256::digest(retention_hold_canonical_bytes(r)).into()
}

#[must_use]
pub fn purge_audit_canonical_bytes(r: &PurgeAuditRecord) -> Vec<u8> {
    let mut b = b"musubi.purge-audit/1\0".to_vec();
    put_string(&mut b, &r.purge_id);
    crate::push_platform_domain(&mut b, r.platform_domain);
    b.push(r.purge_basis as u8);
    put_string(&mut b, &r.policy_id);
    b.push(r.handling_profile as u8);
    optional_text(&mut b, r.authorized_role.as_deref());
    optional_text(&mut b, r.authorization_signature_hex.as_deref());
    b.extend([
        u8::from(r.terminal_rest_confirmed),
        u8::from(r.active_retention_hold_overlap),
    ]);
    put_refs(&mut b, &r.purged_artifact_digests);
    b.extend(r.purged_bytes.to_be_bytes());
    b.push(u8::from(r.storage_verified_unlinked));
    put_refs(&mut b, &r.unmanaged_external_media_remaining);
    b.extend(r.executed_at_utc_ms.to_be_bytes());
    b
}

#[must_use]
pub fn purge_audit_content_digest(r: &PurgeAuditRecord) -> [u8; 32] {
    Sha256::digest(purge_audit_canonical_bytes(r)).into()
}

#[must_use]
pub fn media_stream_anchor_canonical_bytes(r: &MediaStreamAnchorRecord) -> Vec<u8> {
    let mut b = b"musubi.media-stream-anchor/1\0".to_vec();
    put_string(&mut b, &r.stream_session_id);
    crate::push_platform_domain(&mut b, r.platform_domain);
    put_string(&mut b, &r.sensor_id);
    b.extend([
        r.modality as u8,
        r.transport_kind as u8,
        r.handling_profile as u8,
        u8::from(r.clock_synced),
        r.pose_binding_status as u8,
    ]);
    b.extend(r.window_start_utc_ms.to_be_bytes());
    b.extend(r.window_end_utc_ms.to_be_bytes());
    b.extend(r.frame_count.to_be_bytes());
    b.extend(r.allocated_media_kbps.to_be_bytes());
    b.push(r.preemption_state as u8);
    b.extend(r.preempted_duration_ms.to_be_bytes());
    put_refs(&mut b, &r.linked_keyframe_digests);
    optional_text(&mut b, r.clip_artifact_sha256_hex.as_deref());
    b
}

#[must_use]
pub fn media_stream_anchor_content_digest(r: &MediaStreamAnchorRecord) -> [u8; 32] {
    Sha256::digest(media_stream_anchor_canonical_bytes(r)).into()
}

#[must_use]
pub fn subsystem_fault_mark(r: &musubi_types::SubsystemFaultInterval) -> Mark {
    use musubi_types::SubsystemFaultState::{ResolvedRecovered, UnmonitoredUnknown};
    let invalid = r.fault_id.trim().is_empty()
        || r.fault_code.trim().is_empty()
        || r.closed_at_us
            .is_some_and(|t| t < r.opened_at_us || r.state != ResolvedRecovered)
        || (r.state == ResolvedRecovered && r.closed_at_us.is_none())
        || (r.evidence_basis == musubi_types::FaultEvidenceBasis::Unmonitored
            && r.state != UnmonitoredUnknown);
    evidence_mark("subsystem-fault", invalid, r.state != ResolvedRecovered)
}
#[must_use]
pub fn operating_envelope_audit_mark(r: &musubi_types::OperatingEnvelopeAuditRecord) -> Mark {
    use musubi_types::EnvelopeVerdict::Abstain;
    let invalid = r.envelope_id.trim().is_empty()
        || r.reason_code.trim().is_empty()
        || (r.vertical_datum == VerticalReferenceDatum::Unspecified && r.verdict != Abstain)
        || [
            r.horizontal_margin_m,
            r.vertical_margin_m,
            r.max_excursion_m,
        ]
        .into_iter()
        .flatten()
        .any(|v| !v.is_finite())
        || r.max_excursion_m.is_some_and(|v| v < 0.0)
        || r.breach_closed_at_us
            .is_some_and(|t| r.breach_opened_at_us.is_none_or(|start| start > t));
    evidence_mark("operating-envelope-audit", invalid, r.verdict == Abstain)
}
#[must_use]
pub fn platform_contact_state_mark(r: &musubi_types::PlatformContactStateRecord) -> Mark {
    use musubi_types::{
        ContactConfirmationBasis as Basis, InterventionPhase, PlatformContactKind as Contact,
    };
    let unconfirmed = matches!(
        r.confirmation_basis,
        Basis::ModeAckOnlyUnconfirmed | Basis::Unmeasured
    );
    let terminal = matches!(
        r.contact_state,
        Contact::OnGround
            | Contact::HaltedBraked
            | Contact::MooredOrStationkeeping
            | Contact::SurfacedOrBottomed
            | Contact::SafeHoldAttitude
    );
    let confirmed = r.intervention_phase == Some(InterventionPhase::TerminalRestConfirmed);
    if (unconfirmed && terminal) || (confirmed && !terminal) {
        return Mark {
            reason_code: "unconfirmed-terminal-rest-claim".into(),
            ..evidence_mark("platform-contact-state", true, false)
        };
    }
    evidence_mark(
        "platform-contact-state",
        r.battery_remaining_pct.is_some_and(|v| v > 100)
            || r.battery_voltage_mv
                .is_some_and(|v| v == u32::from(u16::MAX) || v > 1_000_000)
            || r.intervention_id
                .as_ref()
                .is_some_and(|id| id.trim().is_empty()),
        unconfirmed || r.contact_state == Contact::Unknown,
    )
}
#[must_use]
pub fn spatial_field_summary_mark(r: &musubi_types::SpatialFieldObservationSummary) -> Mark {
    let invalid = r.window_end_us < r.window_start_us
        || r.link_delivery_permille.is_some_and(|v| v > 1000)
        || r.battery_remaining_pct.is_some_and(|v| v > 100)
        || [
            r.link_rssi_dbm,
            r.power_draw_w,
            r.disturbance_speed_mps,
            r.disturbance_heading_deg,
        ]
        .into_iter()
        .flatten()
        .any(|v| !v.is_finite())
        || r.disturbance_speed_mps.is_some_and(|v| v < 0.0)
        || r.disturbance_heading_deg
            .is_some_and(|v| !(0.0..=360.0).contains(&v))
        || std::iter::once(&r.cell_or_segment_id)
            .chain(&r.estimation_basis)
            .any(|s| {
                let text = s.to_ascii_lowercase();
                text.trim().is_empty()
                    || ["reachable", "can_reach", "行ける", "届く", "guaranteed"]
                        .iter()
                        .any(|t| text.contains(t))
            });
    evidence_mark("spatial-field-summary", invalid, false)
}
#[must_use]
pub fn outbound_suppression_mark(r: &musubi_types::OutboundSuppressionSummary) -> Mark {
    let invalid = r.suppressed_count == 0
        || r.window_end_us < r.window_start_us
        || r.record_kind.trim().is_empty()
        || r.record_kind.trim().eq_ignore_ascii_case("p0_safety_alert")
        || r.subject_or_region_id.trim().is_empty();
    evidence_mark("outbound-suppression", invalid, false)
}
fn invalid_region(r: &musubi_types::CandidateRegionCoverage) -> bool {
    invalid_band_text(&r.region_id)
        || invalid_band_text(&r.reason_code)
        || r.observed_fraction_permille > 1000
        || match r.verdict.as_str() {
            "fully_observed" => r.observed_fraction_permille != 1000,
            "unobserved" => r.observed_fraction_permille != 0,
            "partially_observed" | "abstained" => false,
            _ => true,
        }
}
fn invalid_diff_text(d: &SpatialDiffAssessment) -> bool {
    let o = &d.observability;
    [
        &d.region_id,
        &d.baseline.baseline_id,
        &d.baseline.edition,
        &o.subject_id,
        &o.sensor_id,
    ]
    .into_iter()
    .chain(&o.calibration_id)
    .chain(&o.threshold_calibration_id)
    .chain(&d.previous_keyframe_id)
    .chain(&d.initial_keyframe_id)
    .chain(&d.task_refs)
    .any(|s| {
        let text = s.to_ascii_lowercase();
        text.trim().is_empty()
            || ["通れる", "安全", "危険", "動いていない", "passable", "safe"]
                .iter()
                .any(|t| text.contains(t))
    })
}

fn invalid_band_text(text: &str) -> bool {
    let lower = text.to_ascii_lowercase();
    text.trim().is_empty()
        || [
            "木の下",
            "under_trees",
            "tree_canopy",
            "absent",
            "cleared",
            "passable",
            "居ない",
            "不在",
            "通れる",
            ";",
        ]
        .iter()
        .any(|token| lower.contains(token))
}

fn invalid_multiscale_context(r: &MultiScaleObservabilityRecord) -> bool {
    let mut ids = std::collections::BTreeSet::new();
    r.observation_id.trim().is_empty()
        || r.subject_id.trim().is_empty()
        || r.sensor_id.trim().is_empty()
        || r.bands.is_empty()
        || r.bands.iter().any(|b| {
            !ids.insert(&b.band_id)
                || invalid_band_text(&b.band_id)
                || invalid_band_text(&b.reason_code)
                || b.expected_target_extent_px
                    .is_some_and(|v| !v.is_finite() || v < 0.0)
                || b.characteristic_extent_mm == 0
                || b.min_required_pixels_permille == Some(0)
        })
        || (matches!(
            r.modality,
            SensorModality::OpticalRgb | SensorModality::AcousticSonar
        ) != (r.nuc_state == NucState::NotApplicable))
        || [r.slant_range_m, r.effective_ifov_rad]
            .into_iter()
            .flatten()
            .any(|v| !v.is_finite() || v <= 0.0)
        || r.incidence_cos_permille.is_some_and(|v| v > 1000)
        || r.observed_snr_db.is_some_and(|v| !v.is_finite())
        || r.validity_window_ms == Some(0)
        || (r.barrier_basis == BarrierEvidenceBasis::DeclaredMapMask
            && r.origin_basis == EvidenceOriginBasis::Measured)
        || (r.overhead_or_medium_barrier && r.barrier_basis == BarrierEvidenceBasis::Unspecified)
}

fn supported_band(r: &MultiScaleObservabilityRecord, b: &TargetScaleBand) -> bool {
    use OcclusionRemediationClass::{CrossModalityOrSurfaceRequired, Unspecified};
    if b.verdict == ScaleBandVerdict::Abstain {
        return b.remediation_class != Unspecified
            && (!r.overhead_or_medium_barrier
                || r.nuc_state == NucState::InProgress
                || b.remediation_class == CrossModalityOrSurfaceRequired);
    }
    if b.remediation_class != Unspecified
        || matches!(r.nuc_state, NucState::InProgress | NucState::Unknown)
        || r.self_occluded
        || r.overhead_or_medium_barrier
    {
        return false;
    }
    let sonar = r.modality == SensorModality::AcousticSonar;
    if sonar || b.min_snr_cb.is_some() {
        let (Some(snr), Some(min)) = (r.observed_snr_db, b.min_snr_cb) else {
            return false;
        };
        if snr * 10.0 < f64::from(min) {
            return false;
        }
    }
    if sonar {
        return true;
    }
    let (Some(range), Some(ifov), Some(min)) = (
        r.slant_range_m,
        r.effective_ifov_rad,
        b.min_required_pixels_permille,
    ) else {
        return false;
    };
    let projected_m = (f64::from(b.characteristic_extent_mm) / 1000.0)
        * (f64::from(r.incidence_cos_permille.unwrap_or(1000)) / 1000.0);
    expected_optical_extent_px(projected_m, range, ifov)
        .is_some_and(|px| px >= f64::from(min) / 1000.0)
}

/// Validate all band declarations before interpreting any observed scale.
#[must_use]
pub fn multi_scale_observability_mark(record: &MultiScaleObservabilityRecord) -> Mark {
    let mark = |status, reason_code: &str| Mark {
        status,
        reason_code: reason_code.into(),
        provenance: vec!["multiscale-observability-v1".into()],
    };
    let polarity = record.thermal_polarity.as_deref();
    if record.modality == SensorModality::ThermalLwirNormalized
        && polarity == Some("unknown")
        && record
            .bands
            .iter()
            .any(|b| b.verdict == ScaleBandVerdict::Observed)
    {
        return mark(MarkStatus::Invalid, "uncalibrated-thermal-polarity-unknown");
    }
    let delta = [record.scene_delta_k, record.contrast_delta_k];
    if record.modality != SensorModality::ThermalLwirRadiometric
        && delta.iter().any(Option::is_some)
    {
        return mark(MarkStatus::Invalid, "non-radiometric-delta-k-forbidden");
    }
    if invalid_multiscale_context(record)
        || !valid_task_refs(&record.task_refs)
        || record.candidate_regions.iter().any(invalid_region)
        || !matches!(
            polarity,
            None | Some("white_hot" | "black_hot" | "unknown" | "not_applicable")
        )
        || (matches!(
            record.modality,
            SensorModality::OpticalRgb | SensorModality::AcousticSonar
        ) && matches!(polarity, Some("white_hot" | "black_hot")))
        || !matches!(
            record.illumination_regime.as_deref(),
            None | Some("daylight" | "twilight" | "night" | "aphotic" | "unknown")
        )
        || !matches!(
            record.illumination_basis.as_deref(),
            None | Some("lux_sensor" | "frame_radiance" | "solar_geometry" | "unspecified")
        )
        || delta.into_iter().flatten().any(|v| !v.is_finite())
    {
        return mark(
            MarkStatus::Invalid,
            "invalid-multiscale-observability-context",
        );
    }
    if !record.bands.iter().all(|b| supported_band(record, b)) {
        return mark(MarkStatus::Invalid, "invalid-multiscale-band-verdict");
    }
    let mut reasons = Vec::new();
    if record.overhead_or_medium_barrier
        || record.bands.iter().any(|b| {
            b.remediation_class == OcclusionRemediationClass::CrossModalityOrSurfaceRequired
        })
    {
        reasons.push("overhead-or-medium-barrier-occluded");
    }
    if record
        .bands
        .iter()
        .any(|b| b.verdict == ScaleBandVerdict::Abstain)
    {
        reasons.push("multiscale-band-abstained");
    }
    if matches!(
        record.origin_basis,
        EvidenceOriginBasis::Inferred
            | EvidenceOriginBasis::Simulated
            | EvidenceOriginBasis::SyntheticFixture
    ) {
        reasons.push("barrier-origin-inferred-or-simulated");
    }
    if reasons.is_empty() {
        mark(MarkStatus::Ok, "multiscale-observability-verified")
    } else {
        mark(MarkStatus::Degraded, &reasons.join("|"))
    }
}

/// Declaration order, big endian, u64 byte lengths and band count, one-byte
/// option tags. Preserve band order and normalize signed zero as in observability v1.
#[must_use]
pub fn multi_scale_observability_canonical_bytes(
    record: &MultiScaleObservabilityRecord,
) -> Vec<u8> {
    let mut bytes = b"musubi.multiscale-observability/1\0".to_vec();
    for id in [
        &record.observation_id,
        &record.subject_id,
        &record.sensor_id,
    ] {
        put_string(&mut bytes, id);
    }
    bytes.extend([
        record.modality as u8,
        record.origin_basis as u8,
        record.barrier_basis as u8,
    ]);
    let float_bytes = |v: f64| (if v == 0.0 { 0.0 } else { v }).to_be_bytes();
    put_optional_word(&mut bytes, record.validity_window_ms.map(u64::to_be_bytes));
    put_optional_word(&mut bytes, record.slant_range_m.map(float_bytes));
    put_optional_word(&mut bytes, record.effective_ifov_rad.map(float_bytes));
    put_optional_word(
        &mut bytes,
        record.incidence_cos_permille.map(u16::to_be_bytes),
    );
    put_optional_word(&mut bytes, record.observed_snr_db.map(float_bytes));
    bytes.extend([
        record.nuc_state as u8,
        u8::from(record.self_occluded),
        u8::from(record.overhead_or_medium_barrier),
    ]);
    bytes.extend((record.bands.len() as u64).to_be_bytes());
    for band in &record.bands {
        put_string(&mut bytes, &band.band_id);
        bytes.extend(band.characteristic_extent_mm.to_be_bytes());
        put_optional_word(
            &mut bytes,
            band.min_required_pixels_permille.map(u32::to_be_bytes),
        );
        put_optional_word(&mut bytes, band.min_snr_cb.map(i32::to_be_bytes));
        bytes.extend([band.verdict as u8, band.remediation_class as u8]);
        put_string(&mut bytes, &band.reason_code);
    }
    put_string(
        &mut bytes,
        &multi_scale_observability_mark(record).reason_code,
    );
    let texts = [
        record.thermal_polarity.as_deref(),
        record.illumination_regime.as_deref(),
        record.illumination_basis.as_deref(),
    ];
    let delta = [record.scene_delta_k, record.contrast_delta_k];
    if texts.iter().any(Option::is_some)
        || delta.iter().any(Option::is_some)
        || !record.candidate_regions.is_empty()
        || !record.task_refs.is_empty()
        || record
            .bands
            .iter()
            .any(|b| b.expected_target_extent_px.is_some())
    {
        bytes.extend(b"extended/1");
        for band in &record.bands {
            put_optional_word(&mut bytes, band.expected_target_extent_px.map(float_bytes));
        }
        for text in texts {
            optional_text(&mut bytes, text);
        }
        for v in delta {
            put_optional_word(&mut bytes, v.map(float_bytes));
        }
        bytes.extend((record.candidate_regions.len() as u64).to_be_bytes());
        for r in &record.candidate_regions {
            put_string(&mut bytes, &r.region_id);
            bytes.extend(r.observed_fraction_permille.to_be_bytes());
            put_string(&mut bytes, &r.verdict);
            put_string(&mut bytes, &r.reason_code);
        }
        put_refs(&mut bytes, &record.task_refs);
    }
    bytes
}

#[must_use]
pub fn multi_scale_observability_content_digest(
    record: &MultiScaleObservabilityRecord,
) -> [u8; 32] {
    Sha256::digest(multi_scale_observability_canonical_bytes(record)).into()
}

/// Check the record structure and signature encoding. Authenticating the
/// responder requires a separate signature check with a trusted key.
#[must_use]
pub fn field_resolution_mark(record: &FieldResolutionRecord) -> Mark {
    let valid_text = [
        &record.resolution_id,
        &record.finding_id,
        &record.episode_id,
        &record.responder_role,
    ]
    .iter()
    .all(|text| !text.trim().is_empty() && !text.contains(';'));
    let valid_scene = match (
        record.on_scene_start_utc_ms,
        record.on_scene_end_utc_ms,
        record.on_scene_radius_m,
    ) {
        (None, None, None) => true,
        (Some(start), Some(end), Some(radius)) => {
            start > 0 && end >= start && radius.is_finite() && radius >= 0.0
        }
        _ => false,
    };
    let valid_signature = record.signature_hex.len() == 128
        && record
            .signature_hex
            .bytes()
            .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'));
    let (status, reason) =
        if valid_text && record.resolved_at_utc_ms > 0 && valid_scene && valid_signature {
            (MarkStatus::Ok, "field-resolution-verified")
        } else {
            (MarkStatus::Invalid, "invalid-field-resolution-context")
        };
    Mark {
        status,
        reason_code: reason.into(),
        provenance: vec!["field-resolution-v1".into()],
    }
}

/// Declaration order, big-endian words, length-prefixed UTF-8 and one-byte
/// option tags. Seal the supplied signature and the derived reason as well.
#[must_use]
pub fn field_resolution_canonical_bytes(record: &FieldResolutionRecord) -> Vec<u8> {
    let mut bytes = b"musubi.field-resolution/1\0".to_vec();
    for id in [
        &record.resolution_id,
        &record.finding_id,
        &record.episode_id,
    ] {
        put_string(&mut bytes, id);
    }
    bytes.push(record.outcome as u8);
    bytes.extend(record.resolved_at_utc_ms.to_be_bytes());
    put_string(&mut bytes, &record.responder_role);
    put_optional_word(
        &mut bytes,
        record.on_scene_start_utc_ms.map(i64::to_be_bytes),
    );
    put_optional_word(&mut bytes, record.on_scene_end_utc_ms.map(i64::to_be_bytes));
    let radius = record
        .on_scene_radius_m
        .map(|r| if r == 0.0 { 0.0 } else { r });
    put_optional_word(&mut bytes, radius.map(f64::to_be_bytes));
    put_string(&mut bytes, &record.signature_hex);
    put_string(&mut bytes, &field_resolution_mark(record).reason_code);
    bytes
}

#[must_use]
pub fn field_resolution_content_digest(record: &FieldResolutionRecord) -> [u8; 32] {
    Sha256::digest(field_resolution_canonical_bytes(record)).into()
}

/// A positive sighting is local. A negative claim quantifies over the whole region.
#[must_use]
pub fn spatial_diff_mark(d: &SpatialDiffAssessment) -> Mark {
    use SpatialDiffDisposition::{
        Abstain, ChangeOrObstructionCandidate, NoChangeCandidateInFullyObservedRegion,
    };
    let mark = |status, code: &str| Mark {
        status,
        reason_code: code.into(),
        provenance: vec!["spatial-diff-v1".into()],
    };
    let obs = observability_mark(&d.observability);
    if d.overlap_permille.is_some_and(|p| p < 1000)
        && d.disposition == NoChangeCandidateInFullyObservedRegion
    {
        return mark(
            MarkStatus::Invalid,
            "partial-overlap-cannot-claim-no-change",
        );
    }
    if invalid_diff_text(d)
        || !valid_task_refs(&d.task_refs)
        || d.overlap_permille.is_some_and(|p| p > 1000)
        || [
            d.changed_area_m2,
            d.residual_clear_span_m,
            d.extent_sigma_m,
            d.pose_offset_m,
            d.pose_offset_deg,
        ]
        .into_iter()
        .flatten()
        .any(|v| !v.is_finite() || v < 0.0)
        || d.baseline.baseline_id.trim().is_empty()
        || d.baseline.edition.trim().is_empty()
        || d.observed_coverage_permille > 1000
        || d.baseline.captured_at_ms.is_some_and(|t| t < 0)
        || obs.status == MarkStatus::Invalid
    {
        return mark(MarkStatus::Invalid, "invalid-spatial-diff-context");
    }
    let partial =
        d.observed_coverage_permille < 1000 || d.overlap_permille.is_some_and(|p| p < 1000);
    if (d.disposition == ChangeOrObstructionCandidate && d.change_candidate_count == 0)
        || (d.disposition == NoChangeCandidateInFullyObservedRegion
            && (d.change_candidate_count > 0
                || partial
                || d.baseline_staleness_suspected
                || d.shadow_or_seasonal_ambiguity
                || d.observability.disposition == ObservabilityDisposition::Abstain
                || obs.status != MarkStatus::Ok))
    {
        return mark(MarkStatus::Invalid, "invalid-spatial-diff-disposition");
    }
    let mut reasons = Vec::new();
    if obs.status == MarkStatus::Degraded {
        reasons.extend(obs.reason_code.split('|'));
    }
    if partial {
        reasons.push("partial-coverage-unobserved");
    }
    if d.shadow_or_seasonal_ambiguity {
        reasons.push("shadow-or-seasonal-ambiguity");
    }
    if d.baseline_staleness_suspected {
        reasons.push("baseline-staleness-suspected");
    }
    if reasons.is_empty() && d.disposition == Abstain {
        reasons.push("spatial-diff-abstained");
    }
    if reasons.is_empty() {
        mark(MarkStatus::Ok, "spatial-diff-verified")
    } else {
        mark(MarkStatus::Degraded, &reasons.join("|"))
    }
}

#[must_use]
pub fn spatial_diff_canonical_bytes(d: &SpatialDiffAssessment) -> Vec<u8> {
    let mut bytes = b"musubi.spatial-diff/1\0".to_vec();
    let base = &d.baseline;
    for s in [&d.region_id, &base.baseline_id, &base.edition] {
        bytes.extend((s.len() as u64).to_be_bytes());
        bytes.extend(s.as_bytes());
    }
    bytes.extend([
        d.region_kind as u8,
        base.source_kind as u8,
        u8::from(base.captured_at_ms.is_some()),
    ]);
    if let Some(t) = base.captured_at_ms {
        bytes.extend(t.to_be_bytes());
    }
    bytes.extend(base.sha256_digest);
    bytes.extend(observability_content_digest(&d.observability));
    bytes.extend(d.observed_coverage_permille.to_be_bytes());
    bytes.extend([
        u8::from(d.shadow_or_seasonal_ambiguity),
        u8::from(d.baseline_staleness_suspected),
    ]);
    bytes.extend(d.change_candidate_count.to_be_bytes());
    bytes.push(d.disposition as u8);
    bytes.extend(spatial_diff_mark(d).reason_code.as_bytes());
    let extents = [
        d.changed_area_m2,
        d.residual_clear_span_m,
        d.extent_sigma_m,
        d.pose_offset_m,
        d.pose_offset_deg,
    ];
    if extents.iter().any(Option::is_some)
        || d.overlap_permille.is_some()
        || d.previous_keyframe_id.is_some()
        || d.initial_keyframe_id.is_some()
        || !d.task_refs.is_empty()
    {
        bytes.extend(b"\0extended/1");
        for v in extents {
            put_optional_word(&mut bytes, v.map(f64::to_be_bytes));
        }
        put_optional_word(&mut bytes, d.overlap_permille.map(u16::to_be_bytes));
        optional_text(&mut bytes, d.previous_keyframe_id.as_deref());
        optional_text(&mut bytes, d.initial_keyframe_id.as_deref());
        put_refs(&mut bytes, &d.task_refs);
    }
    bytes
}

#[must_use]
pub fn spatial_diff_content_digest(d: &SpatialDiffAssessment) -> [u8; 32] {
    Sha256::digest(spatial_diff_canonical_bytes(d)).into()
}

/// Validate capture metadata independently of artifact arrival.
#[must_use]
pub fn spatial_keyframe_mark(k: &SpatialKeyframeRecord) -> Mark {
    let mark = |status, code: &str| Mark {
        status,
        reason_code: code.into(),
        provenance: vec!["spatial-keyframe-v1".into()],
    };
    let sigmas = [k.pos_sigma_m, k.alt_sigma_m, k.att_sigma_deg];
    let valid_pose = |roll: f64, pitch: f64, yaw: f64| {
        roll.abs() <= 180.0 && pitch.abs() <= 90.0 && yaw.abs() <= 360.0
    };
    let measured = match (
        k.mount_roll_deg,
        k.mount_pitch_deg,
        k.mount_yaw_deg,
        k.mount_angles_status.as_deref(),
    ) {
        (Some(r), Some(p), Some(y), None | Some("measured")) if valid_pose(r, p, y) => true,
        (Some(_), Some(_), Some(_), None | Some("measured")) => {
            return mark(MarkStatus::Invalid, "invalid-spatial-keyframe-context");
        }
        (None, None, None, None | Some("unspecified")) => false,
        _ => return mark(MarkStatus::Invalid, "invalid-spatial-keyframe-mount"),
    };
    if !valid_task_refs(&k.task_refs)
        || [&k.keyframe_id, &k.subject_id, &k.sensor_id]
            .into_iter()
            .any(|id| id.trim().is_empty())
        || k.handling_profile_id
            .as_ref()
            .is_some_and(|id| id.trim().is_empty())
        || !(-90.0..=90.0).contains(&k.lat_deg)
        || !(-180.0..=180.0).contains(&k.lon_deg)
        || k.alt_m.is_some_and(|v| !v.is_finite())
        || !valid_pose(k.roll_deg, k.pitch_deg, k.yaw_deg)
        || ![k.hfov_deg, k.vfov_deg]
            .into_iter()
            .all(|v| v > 0.0 && v < 180.0)
        || sigmas
            .into_iter()
            .flatten()
            .any(|v| !v.is_finite() || v < 0.0)
        || k.artifact_length_bytes == 0
        || k.captured_utc_ms.is_some_and(|t| t < 0)
        || (k.clock_synced && (k.captured_utc_ms.is_none() || k.clock_max_error_ms.is_none()))
    {
        return mark(MarkStatus::Invalid, "invalid-spatial-keyframe-context");
    }
    let mut reasons = Vec::new();
    if !measured {
        reasons.push("mount-angles-unspecified");
    }
    if !k.clock_synced {
        reasons.push("clock-unanchored");
    }
    if k.alt_m.is_some() && k.vertical_datum == VerticalReferenceDatum::Unspecified {
        reasons.push("vertical-datum-unspecified");
    }
    if sigmas.contains(&None) {
        reasons.push("keyframe-uncertainty-incomplete");
    }
    if reasons.is_empty() {
        mark(MarkStatus::Ok, "spatial-keyframe-verified")
    } else {
        mark(MarkStatus::Degraded, &reasons.join("|"))
    }
}

fn put_optional_word<const N: usize>(bytes: &mut Vec<u8>, word: Option<[u8; N]>) {
    bytes.push(u8::from(word.is_some()));
    if let Some(value) = word {
        bytes.extend(value);
    }
}

/// An installation domain must be explicit, even for a reference station.
#[must_use]
pub fn node_role_matches_domain(role: NodeRoleKind, domain: PlatformDomain) -> bool {
    use NodeRoleKind::{
        GroundFixedRadio, GroundMobileRadio, ReferenceStation, SmallUav, Spacecraft,
        StratosphericHaps, SubsurfaceVehicle, SurfaceVessel, TetheredUav,
    };
    match role {
        SmallUav | TetheredUav | StratosphericHaps => domain == PlatformDomain::Air,
        GroundFixedRadio | GroundMobileRadio => domain == PlatformDomain::Ground,
        SurfaceVessel => domain == PlatformDomain::Surface,
        SubsurfaceVehicle => domain == PlatformDomain::Subsurface,
        Spacecraft => domain == PlatformDomain::Space,
        ReferenceStation => domain != PlatformDomain::Unknown,
    }
}

#[must_use]
pub fn vertical_position_mark(
    domain: PlatformDomain,
    alt_m: Option<f64>,
    ctx: &VerticalPositionContext,
) -> Mark {
    resolve_msl_mesh_layer(domain, alt_m, ctx).0
}

/// Preserve the raw coordinate. Only direct MSL or a documented ellipsoid
/// conversion can supply an MSL height, and the mesh has no implicit origin.
#[must_use]
pub fn resolve_msl_mesh_layer(
    domain: PlatformDomain,
    alt_m: Option<f64>,
    ctx: &VerticalPositionContext,
) -> (Mark, Option<ResolvedMslMeshLayer>) {
    let mark = |status, code: &str| Mark {
        status,
        reason_code: code.into(),
        provenance: vec!["vertical-position-v1".into()],
    };
    let invalid = || {
        (
            mark(MarkStatus::Invalid, "invalid-vertical-position-context"),
            None,
        )
    };
    let degraded = |code| (mark(MarkStatus::Degraded, code), None);
    let verified = || mark(MarkStatus::Ok, "vertical-position-verified");
    if !node_role_matches_domain(ctx.node_role, domain) {
        return (mark(MarkStatus::Invalid, "node-role-domain-mismatch"), None);
    }
    if ctx.horizontal_crs.trim().is_empty()
        || ctx.horizontal_crs.contains([';', '|'])
        || ctx.horizontal_crs.chars().any(char::is_control)
        || alt_m.is_some_and(|v| !v.is_finite())
        || ctx.geoid_separation_m.is_some_and(|v| !v.is_finite())
        || ctx
            .mesh_layer_step_m
            .is_some_and(|v| !v.is_finite() || v <= 0.0)
        || ctx.mesh_base_msl_m.is_some_and(|v| !v.is_finite())
    {
        return invalid();
    }
    let Some(alt) = alt_m else {
        return degraded("field-missing:alt");
    };
    let (msl_alt_m, provenance) = match ctx.vertical_datum {
        VerticalReferenceDatum::Unspecified => return degraded("vertical-datum-unspecified"),
        VerticalReferenceDatum::MslGeoid => (alt, "direct-msl"),
        VerticalReferenceDatum::Wgs84EllipsoidHae => {
            let Some(n) = ctx
                .geoid_separation_m
                .filter(|_| ctx.geoid_model != GeoidModelKind::Unspecified)
            else {
                return degraded("geoid-separation-missing");
            };
            (alt - n, "converted-hae-to-msl")
        }
        VerticalReferenceDatum::AglGround
        | VerticalReferenceDatum::RelativeHome
        | VerticalReferenceDatum::DepthBelowSurface
        | VerticalReferenceDatum::PressureStandard => {
            return if ctx.mesh_layer_step_m.is_some() {
                degraded("msl-conversion-reference-missing")
            } else {
                (verified(), None)
            };
        }
    };
    if !msl_alt_m.is_finite() {
        return invalid();
    }
    let layer_index = if let (Some(step), Some(base)) = (ctx.mesh_layer_step_m, ctx.mesh_base_msl_m)
    {
        // The upper bound is exclusive. A saturating cast would invent a layer.
        const LIMIT: f64 = 9_223_372_036_854_775_808.0;
        let layer = ((msl_alt_m - base) / step).floor();
        if !(-LIMIT..LIMIT).contains(&layer) {
            return invalid();
        }
        #[allow(clippy::cast_possible_truncation)]
        Some(layer as i64)
    } else {
        None
    };
    (
        verified(),
        Some(ResolvedMslMeshLayer {
            msl_alt_m,
            layer_index,
            conversion_provenance: provenance.into(),
        }),
    )
}

/// Seal the platform domain tag, optional raw altitude, context in declaration
/// order, derived MARK and optional MSL result independently of legacy COM bytes.
#[must_use]
pub fn vertical_position_canonical_bytes(
    domain: PlatformDomain,
    alt_m: Option<f64>,
    ctx: &VerticalPositionContext,
) -> Vec<u8> {
    let mut b = b"musubi.vertical-position/1\0".to_vec();
    crate::push_platform_domain(&mut b, domain);
    put_optional_word(&mut b, alt_m.map(f64::to_be_bytes));
    b.extend([
        ctx.node_role as u8,
        ctx.vertical_datum as u8,
        ctx.geoid_model as u8,
    ]);
    put_optional_word(&mut b, ctx.geoid_separation_m.map(f64::to_be_bytes));
    put_string(&mut b, &ctx.horizontal_crs);
    put_optional_word(&mut b, ctx.mesh_layer_step_m.map(f64::to_be_bytes));
    put_optional_word(&mut b, ctx.mesh_base_msl_m.map(f64::to_be_bytes));
    let (mark, resolved) = resolve_msl_mesh_layer(domain, alt_m, ctx);
    b.push(crate::mark_status_tag(mark.status));
    put_string(&mut b, &mark.reason_code);
    b.push(u8::from(resolved.is_some()));
    if let Some(layer) = resolved {
        b.extend(layer.msl_alt_m.to_be_bytes());
        put_optional_word(&mut b, layer.layer_index.map(i64::to_be_bytes));
        put_string(&mut b, &layer.conversion_provenance);
    }
    b
}

#[must_use]
pub fn vertical_position_content_digest(
    domain: PlatformDomain,
    alt_m: Option<f64>,
    ctx: &VerticalPositionContext,
) -> [u8; 32] {
    Sha256::digest(vertical_position_canonical_bytes(domain, alt_m, ctx)).into()
}

/// Declaration order with big-endian words, exact float bits, length-prefixed
/// strings, one-byte flags, option and enum tags, then the derived reason.
#[must_use]
pub fn spatial_keyframe_canonical_bytes(k: &SpatialKeyframeRecord) -> Vec<u8> {
    let angles = [k.mount_roll_deg, k.mount_pitch_deg, k.mount_yaw_deg];
    let mut b = if angles.contains(&None) {
        b"musubi.spatial-keyframe/2\0"
    } else {
        b"musubi.spatial-keyframe/1\0"
    }
    .to_vec();
    for id in [&k.keyframe_id, &k.subject_id, &k.sensor_id] {
        put_string(&mut b, id);
    }
    b.push(k.modality as u8);
    b.extend(k.sof_monotonic_ns.to_be_bytes());
    put_optional_word(&mut b, k.captured_utc_ms.map(i64::to_be_bytes));
    b.push(u8::from(k.clock_synced));
    put_optional_word(&mut b, k.clock_max_error_ms.map(u64::to_be_bytes));
    b.extend(k.lat_deg.to_bits().to_be_bytes());
    b.extend(k.lon_deg.to_bits().to_be_bytes());
    put_optional_word(&mut b, k.alt_m.map(f64::to_be_bytes));
    b.push(k.vertical_datum as u8);
    for v in [k.roll_deg, k.pitch_deg, k.yaw_deg] {
        b.extend(v.to_be_bytes());
    }
    if angles.contains(&None) {
        for angle in angles {
            put_optional_word(&mut b, angle.map(f64::to_be_bytes));
        }
    } else {
        for v in angles.into_iter().flatten() {
            b.extend(v.to_be_bytes());
        }
    }
    for v in [k.hfov_deg, k.vfov_deg] {
        b.extend(v.to_be_bytes());
    }
    for sigma in [k.pos_sigma_m, k.alt_sigma_m, k.att_sigma_deg] {
        put_optional_word(&mut b, sigma.map(f64::to_be_bytes));
    }
    b.extend(k.artifact_sha256);
    b.extend(k.artifact_length_bytes.to_be_bytes());
    b.push(u8::from(k.handling_profile_id.is_some()));
    if let Some(id) = &k.handling_profile_id {
        put_string(&mut b, id);
    }
    put_string(&mut b, &spatial_keyframe_mark(k).reason_code);
    if k.mount_angles_status.is_some() || k.boot_epoch.is_some() || !k.task_refs.is_empty() {
        optional_text(&mut b, k.mount_angles_status.as_deref());
        put_optional_word(&mut b, k.boot_epoch.map(u64::to_be_bytes));
        put_refs(&mut b, &k.task_refs);
    }
    b
}

#[must_use]
pub fn spatial_keyframe_content_digest(k: &SpatialKeyframeRecord) -> [u8; 32] {
    Sha256::digest(spatial_keyframe_canonical_bytes(k)).into()
}

/// Even a well-formed eviction reports a loss of evidence.
#[must_use]
pub fn keyframe_eviction_mark(e: &KeyframeEvictionRecord) -> Mark {
    let mut seen = std::collections::BTreeSet::new();
    let invalid = [&e.spool_id, &e.subject_id, &e.sensor_id]
        .into_iter()
        .any(|id| id.trim().is_empty())
        || e.evicted_count == 0
        || (!e.evicted_ids.is_empty() && e.evicted_ids.len() as u64 != e.evicted_count)
        || e.evicted_ids
            .iter()
            .any(|id| id.trim().is_empty() || !seen.insert(id))
        || e.freed_bytes == 0
        || e.window_end_monotonic_ns < e.window_start_monotonic_ns
        || e.window_start_utc_ms.is_some_and(|t| t < 0)
        || e.window_end_utc_ms.is_some_and(|t| t < 0)
        || e.window_start_utc_ms
            .zip(e.window_end_utc_ms)
            .is_some_and(|(start, end)| end < start);
    let (status, reason) = if invalid {
        (MarkStatus::Invalid, "invalid-keyframe-eviction-context")
    } else {
        (MarkStatus::Degraded, "keyframe-p3-evicted")
    };
    Mark {
        status,
        reason_code: reason.into(),
        provenance: vec!["keyframe-eviction-v1".into()],
    }
}

#[must_use]
pub fn keyframe_eviction_canonical_bytes(e: &KeyframeEvictionRecord) -> Vec<u8> {
    let mut b = b"musubi.keyframe-eviction/1\0".to_vec();
    for id in [&e.spool_id, &e.subject_id, &e.sensor_id] {
        put_string(&mut b, id);
    }
    b.extend((e.evicted_ids.len() as u64).to_be_bytes());
    for id in &e.evicted_ids {
        put_string(&mut b, id);
    }
    b.extend(e.evicted_count.to_be_bytes());
    b.extend(e.window_start_monotonic_ns.to_be_bytes());
    b.extend(e.window_end_monotonic_ns.to_be_bytes());
    put_optional_word(&mut b, e.window_start_utc_ms.map(i64::to_be_bytes));
    put_optional_word(&mut b, e.window_end_utc_ms.map(i64::to_be_bytes));
    b.extend(e.freed_bytes.to_be_bytes());
    b.push(e.reason as u8);
    put_string(&mut b, &keyframe_eviction_mark(e).reason_code);
    b
}

#[must_use]
pub fn keyframe_eviction_content_digest(e: &KeyframeEvictionRecord) -> [u8; 32] {
    Sha256::digest(keyframe_eviction_canonical_bytes(e)).into()
}

#[cfg(test)]
mod tests {
    use super::*;
    use musubi_types::{
        CausalOrdering::{After, Before, OrderUnknown},
        ClockAnchor,
        ObservabilityDisposition::{Abstain, CandidateObserved, NoCandidateInObservableRegion},
    };

    #[test]
    fn field_resolution_requires_a_complete_finite_scene_or_none() {
        let mut record = FieldResolutionRecord {
            resolution_id: "r".into(),
            finding_id: "f".into(),
            episode_id: "e".into(),
            outcome: musubi_types::FieldResolutionKind::Rescued,
            resolved_at_utc_ms: 30,
            responder_role: "responder".into(),
            on_scene_start_utc_ms: None,
            on_scene_end_utc_ms: None,
            on_scene_radius_m: None,
            signature_hex: "ab".repeat(64),
        };
        let absent_digest = field_resolution_content_digest(&record);
        assert!(
            field_resolution_canonical_bytes(&record).starts_with(b"musubi.field-resolution/1\0")
        );
        let mark = field_resolution_mark(&record);
        assert_eq!(mark.status, MarkStatus::Ok);
        assert_eq!(mark.reason_code, "field-resolution-verified");
        assert_eq!(mark.provenance, ["field-resolution-v1"]);
        for mask in 1..7 {
            record.on_scene_start_utc_ms = (mask & 1 != 0).then_some(10);
            record.on_scene_end_utc_ms = (mask & 2 != 0).then_some(10);
            record.on_scene_radius_m = (mask & 4 != 0).then_some(0.0);
            let mark = field_resolution_mark(&record);
            assert_eq!(mark.status, MarkStatus::Invalid);
            assert_eq!(mark.reason_code, "invalid-field-resolution-context");
        }
        record.on_scene_start_utc_ms = Some(10);
        record.on_scene_end_utc_ms = Some(10);
        record.on_scene_radius_m = Some(0.0);
        assert_eq!(field_resolution_mark(&record).status, MarkStatus::Ok);
        let zero_digest = field_resolution_content_digest(&record);
        assert_ne!(zero_digest, absent_digest);
        record.on_scene_radius_m = Some(-0.0);
        assert_eq!(zero_digest, field_resolution_content_digest(&record));
        for radius in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN, -0.01] {
            record.on_scene_radius_m = Some(radius);
            assert_eq!(field_resolution_mark(&record).status, MarkStatus::Invalid);
        }
    }

    fn vertical() -> VerticalPositionContext {
        VerticalPositionContext {
            node_role: NodeRoleKind::SmallUav,
            vertical_datum: VerticalReferenceDatum::Wgs84EllipsoidHae,
            geoid_model: GeoidModelKind::Egm2008,
            geoid_separation_m: Some(-10.0),
            horizontal_crs: "EPSG:4326".into(),
            mesh_layer_step_m: Some(50.0),
            mesh_base_msl_m: Some(0.0),
        }
    }

    #[test]
    fn role_domain_matrix_requires_an_explicit_installation() {
        use PlatformDomain::{Air, Ground, Space, Subsurface, Surface, Unknown};
        for domain in [Air, Ground, Surface, Subsurface, Space, Unknown] {
            for (role, expected) in [
                (NodeRoleKind::SmallUav, Air),
                (NodeRoleKind::TetheredUav, Air),
                (NodeRoleKind::StratosphericHaps, Air),
                (NodeRoleKind::GroundFixedRadio, Ground),
                (NodeRoleKind::GroundMobileRadio, Ground),
                (NodeRoleKind::SurfaceVessel, Surface),
                (NodeRoleKind::SubsurfaceVehicle, Subsurface),
                (NodeRoleKind::Spacecraft, Space),
            ] {
                assert_eq!(node_role_matches_domain(role, domain), domain == expected);
            }
            assert_eq!(
                node_role_matches_domain(NodeRoleKind::ReferenceStation, domain),
                domain != Unknown
            );
        }
        let mut ctx = vertical();
        ctx.horizontal_crs.clear();
        let mark = vertical_position_mark(Ground, None, &ctx);
        assert_eq!(mark.status, MarkStatus::Invalid);
        assert_eq!(mark.reason_code, "node-role-domain-mismatch");
    }

    #[test]
    fn signed_separation_and_explicit_mesh_origin() {
        let mut ctx = vertical();
        let resolve = |ctx: &VerticalPositionContext| {
            resolve_msl_mesh_layer(PlatformDomain::Air, Some(90.0), ctx)
        };
        let (mark, layer) = resolve(&ctx);
        assert_eq!(mark.status, MarkStatus::Ok);
        assert_eq!(mark.reason_code, "vertical-position-verified");
        assert_eq!(
            layer,
            Some(ResolvedMslMeshLayer {
                msl_alt_m: 100.0,
                layer_index: Some(2),
                conversion_provenance: "converted-hae-to-msl".into()
            })
        );
        let digest = |ctx: &VerticalPositionContext| {
            vertical_position_content_digest(PlatformDomain::Air, Some(90.0), ctx)
        };
        let reference = digest(&ctx);
        assert_eq!(
            format!(
                "{:x}",
                Sha256::digest(vertical_position_canonical_bytes(
                    PlatformDomain::Air,
                    Some(90.0),
                    &ctx
                ))
            ),
            "591e349cd21419d56fd5d7313f3339f170e2b39b997a8f6a9f346b8507b8db7a"
        );
        ctx.geoid_model = GeoidModelKind::DeclaredSeparation;
        assert_ne!(digest(&ctx), reference);
        assert_eq!(resolve(&ctx).1, layer);
        ctx.geoid_separation_m = Some(12.0);
        ctx.mesh_base_msl_m = Some(80.0);
        assert_eq!(
            resolve(&ctx).1,
            Some(ResolvedMslMeshLayer {
                msl_alt_m: 78.0,
                layer_index: Some(-1),
                conversion_provenance: "converted-hae-to-msl".into()
            })
        );
        ctx.vertical_datum = VerticalReferenceDatum::MslGeoid;
        ctx.mesh_base_msl_m = None;
        let direct = Some(ResolvedMslMeshLayer {
            msl_alt_m: 90.0,
            layer_index: None,
            conversion_provenance: "direct-msl".into(),
        });
        assert_eq!(resolve(&ctx).1, direct);
        ctx.mesh_base_msl_m = Some(80.0);
        ctx.mesh_layer_step_m = None;
        assert_eq!(resolve(&ctx).1, direct);
    }

    #[test]
    fn vertical_missing_evidence_never_invents_a_height_or_layer() {
        let withheld = |ctx: &VerticalPositionContext, alt, reason: &str| {
            let (mark, layer) = resolve_msl_mesh_layer(PlatformDomain::Air, alt, ctx);
            assert_eq!(mark.status, MarkStatus::Degraded);
            assert_eq!(mark.reason_code, reason);
            assert_eq!(layer, None);
        };
        let mut ctx = vertical();
        withheld(&ctx, None, "field-missing:alt");
        let alt = Some(0.0);
        ctx.geoid_separation_m = None;
        withheld(&ctx, alt, "geoid-separation-missing");
        ctx.geoid_model = GeoidModelKind::Unspecified;
        ctx.geoid_separation_m = Some(0.0);
        withheld(&ctx, alt, "geoid-separation-missing");
        ctx.vertical_datum = VerticalReferenceDatum::Unspecified;
        withheld(&ctx, alt, "vertical-datum-unspecified");
        for datum in [
            VerticalReferenceDatum::AglGround,
            VerticalReferenceDatum::RelativeHome,
            VerticalReferenceDatum::DepthBelowSurface,
            VerticalReferenceDatum::PressureStandard,
        ] {
            ctx.vertical_datum = datum;
            ctx.mesh_layer_step_m = Some(50.0);
            withheld(&ctx, alt, "msl-conversion-reference-missing");
            ctx.mesh_layer_step_m = None;
            let (mark, layer) = resolve_msl_mesh_layer(PlatformDomain::Air, alt, &ctx);
            assert_eq!(mark.status, MarkStatus::Ok);
            assert_eq!(layer, None);
        }
    }

    #[test]
    fn invalid_vertical_inputs_and_overflow_fail_closed() {
        let invalid = |ctx: &VerticalPositionContext, alt| {
            let (mark, layer) = resolve_msl_mesh_layer(PlatformDomain::Air, Some(alt), ctx);
            assert_eq!(mark.status, MarkStatus::Invalid);
            assert_eq!(mark.reason_code, "invalid-vertical-position-context");
            assert_eq!(layer, None);
        };
        for v in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            invalid(&vertical(), v);
            invalid(
                &VerticalPositionContext {
                    geoid_separation_m: Some(v),
                    ..vertical()
                },
                0.0,
            );
            invalid(
                &VerticalPositionContext {
                    mesh_base_msl_m: Some(v),
                    ..vertical()
                },
                0.0,
            );
        }
        for step in [f64::NAN, f64::INFINITY, -1.0, 0.0, f64::MIN_POSITIVE] {
            invalid(
                &VerticalPositionContext {
                    mesh_layer_step_m: Some(step),
                    ..vertical()
                },
                0.0,
            );
        }
        invalid(
            &VerticalPositionContext {
                geoid_separation_m: Some(-f64::MAX),
                ..vertical()
            },
            f64::MAX,
        );
        invalid(
            &VerticalPositionContext {
                horizontal_crs: " ".into(),
                ..vertical()
            },
            0.0,
        );
    }

    fn keyframe() -> SpatialKeyframeRecord {
        SpatialKeyframeRecord {
            mount_angles_status: None,
            boot_epoch: None,
            task_refs: vec![],

            keyframe_id: "k1".into(),
            subject_id: "rig".into(),
            sensor_id: "eye".into(),
            modality: SensorModality::AcousticSonar,
            sof_monotonic_ns: 9,
            captured_utc_ms: Some(100),
            clock_synced: true,
            clock_max_error_ms: Some(2),
            lat_deg: -90.0,
            lon_deg: 180.0,
            alt_m: Some(7.0),
            vertical_datum: VerticalReferenceDatum::DepthBelowSurface,
            roll_deg: -180.0,
            pitch_deg: 90.0,
            yaw_deg: -360.0,
            mount_roll_deg: Some(180.0),
            mount_pitch_deg: Some(-90.0),
            mount_yaw_deg: Some(360.0),
            hfov_deg: 60.0,
            vfov_deg: 40.0,
            pos_sigma_m: Some(0.0),
            alt_sigma_m: Some(0.5),
            att_sigma_deg: Some(1.0),
            artifact_sha256: [0xab; 32],
            artifact_length_bytes: 4096,
            handling_profile_id: Some("local".into()),
        }
    }

    #[test]
    fn extension_fields_change_the_content_digest() {
        let mut frame = keyframe();
        let legacy = spatial_keyframe_content_digest(&frame);
        frame.boot_epoch = Some(0);
        assert_ne!(legacy, spatial_keyframe_content_digest(&frame));
        frame.boot_epoch = None;
        frame.mount_roll_deg = None;
        assert_eq!(spatial_keyframe_mark(&frame).status, MarkStatus::Invalid);
        frame.mount_pitch_deg = None;
        frame.mount_yaw_deg = None;
        assert_eq!(
            spatial_keyframe_mark(&frame).reason_code,
            "mount-angles-unspecified"
        );
        assert_ne!(legacy, spatial_keyframe_content_digest(&frame));
        let mut record = multiscale();
        let digest = multi_scale_observability_content_digest(&record);
        record.bands[0].expected_target_extent_px = Some(0.0);
        assert_ne!(digest, multi_scale_observability_content_digest(&record));
        let extended = multi_scale_observability_content_digest(&record);
        record.task_refs.push("map:1".into());
        assert_ne!(extended, multi_scale_observability_content_digest(&record));
    }

    #[test]
    fn keyframe_v1_seals_exact_bits_and_combines_only_applicable_reasons() {
        let mut k = keyframe();
        assert_eq!(spatial_keyframe_mark(&k).status, MarkStatus::Ok);
        assert_eq!(
            spatial_keyframe_mark(&k).reason_code,
            "spatial-keyframe-verified"
        );
        let digest = spatial_keyframe_content_digest(&k);
        assert_eq!(
            digest,
            [
                65, 72, 99, 205, 25, 115, 170, 183, 242, 203, 101, 255, 189, 193, 50, 84, 110, 133,
                245, 189, 174, 66, 174, 98, 181, 117, 103, 139, 63, 185, 108, 52
            ]
        );
        k.pos_sigma_m = Some(-0.0);
        assert_ne!(spatial_keyframe_content_digest(&k), digest);
        k.clock_synced = false;
        k.captured_utc_ms = None;
        k.vertical_datum = VerticalReferenceDatum::Unspecified;
        k.att_sigma_deg = None;
        let mark = spatial_keyframe_mark(&k);
        assert_eq!(mark.status, MarkStatus::Degraded);
        assert_eq!(
            mark.reason_code,
            "clock-unanchored|vertical-datum-unspecified|keyframe-uncertainty-incomplete"
        );
        k.alt_m = None;
        assert_eq!(
            spatial_keyframe_mark(&k).reason_code,
            "clock-unanchored|keyframe-uncertainty-incomplete"
        );
        k.mount_roll_deg = Some(f64::NAN);
        assert_eq!(spatial_keyframe_mark(&k).status, MarkStatus::Invalid);
        assert_eq!(
            spatial_keyframe_mark(&k).reason_code,
            "invalid-spatial-keyframe-context"
        );
    }

    #[test]
    fn nonfinite_keyframe_fields_are_invalid() {
        for v in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            macro_rules! reject {
                ($($field:ident: $value:expr),+) => {
                    $(
                        let k = SpatialKeyframeRecord { $field: $value, ..keyframe() };
                        assert_eq!(spatial_keyframe_mark(&k).status, MarkStatus::Invalid, stringify!($field));
                    )+
                };
            }
            reject!(lat_deg:v, lon_deg:v, alt_m:Some(v), roll_deg:v, pitch_deg:v, yaw_deg:v,
                mount_roll_deg:Some(v), mount_pitch_deg:Some(v), mount_yaw_deg:Some(v), hfov_deg:v, vfov_deg:v,
                pos_sigma_m:Some(v), alt_sigma_m:Some(v), att_sigma_deg:Some(v));
        }
    }

    #[test]
    fn eviction_v1_binds_ordered_ids_and_degrades_even_for_aggregate_loss() {
        let mut e = KeyframeEvictionRecord {
            spool_id: "spool".into(),
            subject_id: "rig".into(),
            sensor_id: "eye".into(),
            evicted_ids: vec!["k1".into(), "k2".into()],
            evicted_count: 2,
            window_start_monotonic_ns: 9,
            window_end_monotonic_ns: 10,
            window_start_utc_ms: Some(100),
            window_end_utc_ms: Some(101),
            freed_bytes: 8192,
            reason: musubi_types::KeyframeEvictionReason::RetentionTtlExpired,
        };
        let digest = keyframe_eviction_content_digest(&e);
        assert_eq!(
            digest,
            [
                107, 245, 238, 10, 174, 26, 81, 208, 29, 128, 241, 228, 134, 222, 52, 101, 45, 13,
                3, 158, 40, 159, 172, 217, 110, 120, 141, 157, 220, 110, 60, 40
            ]
        );
        e.evicted_ids.swap(0, 1);
        assert_ne!(keyframe_eviction_content_digest(&e), digest);
        e.evicted_ids.clear();
        e.window_end_monotonic_ns = e.window_start_monotonic_ns;
        e.window_end_utc_ms = None;
        assert_eq!(keyframe_eviction_mark(&e).status, MarkStatus::Degraded);
        assert_eq!(
            keyframe_eviction_mark(&e).reason_code,
            "keyframe-p3-evicted"
        );
        e.window_start_utc_ms = Some(-1);
        assert_eq!(keyframe_eviction_mark(&e).status, MarkStatus::Invalid);
    }

    #[test]
    fn comparison_requires_full_visibility_only_for_region_wide_conclusions() {
        use SpatialDiffDisposition::{
            ChangeOrObstructionCandidate, NoChangeCandidateInFullyObservedRegion,
        };
        use musubi_types::{BaselineRef, BaselineSourceKind, SpatialRegionKind};
        let mut d = SpatialDiffAssessment {
            changed_area_m2: None,
            residual_clear_span_m: None,
            extent_sigma_m: None,
            pose_offset_m: None,
            pose_offset_deg: None,
            overlap_permille: None,
            previous_keyframe_id: None,
            initial_keyframe_id: None,
            task_refs: vec![],

            region_id: "cell".into(),
            region_kind: SpatialRegionKind::AreaCell,
            baseline: BaselineRef {
                baseline_id: "base".into(),
                source_kind: BaselineSourceKind::PreEventDem,
                edition: "1".into(),
                captured_at_ms: None,
                sha256_digest: [9; 32],
            },
            observability: assessment(),
            observed_coverage_permille: 1000,
            shadow_or_seasonal_ambiguity: false,
            baseline_staleness_suspected: false,
            change_candidate_count: 0,
            disposition: NoChangeCandidateInFullyObservedRegion,
        };
        assert_eq!(spatial_diff_mark(&d).status, MarkStatus::Invalid);
        d.observability.disposition = NoCandidateInObservableRegion;
        assert_eq!(spatial_diff_mark(&d).reason_code, "spatial-diff-verified");
        let original = spatial_diff_content_digest(&d);
        d.baseline.captured_at_ms = Some(0);
        assert_ne!(original, spatial_diff_content_digest(&d));
        d.shadow_or_seasonal_ambiguity = true;
        assert_eq!(spatial_diff_mark(&d).status, MarkStatus::Invalid);
        d.shadow_or_seasonal_ambiguity = false;
        d.observed_coverage_permille = 999;
        assert_eq!(spatial_diff_mark(&d).status, MarkStatus::Invalid);
        d.disposition = ChangeOrObstructionCandidate;
        assert_eq!(spatial_diff_mark(&d).status, MarkStatus::Invalid);
        d.change_candidate_count = 1;
        assert_eq!(
            spatial_diff_mark(&d).reason_code,
            "partial-coverage-unobserved"
        );
        d.baseline.captured_at_ms = Some(-1);
        assert_eq!(
            spatial_diff_mark(&d).reason_code,
            "invalid-spatial-diff-context"
        );
    }

    fn multiscale() -> MultiScaleObservabilityRecord {
        MultiScaleObservabilityRecord {
            thermal_polarity: None,
            scene_delta_k: None,
            contrast_delta_k: None,
            illumination_regime: None,
            illumination_basis: None,
            candidate_regions: vec![],
            task_refs: vec![],

            observation_id: "capture".into(),
            subject_id: "scene".into(),
            sensor_id: "sensor".into(),
            modality: SensorModality::OpticalRgb,
            origin_basis: EvidenceOriginBasis::Measured,
            barrier_basis: BarrierEvidenceBasis::Unspecified,
            validity_window_ms: None,
            slant_range_m: Some(100.0),
            effective_ifov_rad: Some(0.001),
            incidence_cos_permille: None,
            observed_snr_db: None,
            nuc_state: NucState::NotApplicable,
            self_occluded: false,
            overhead_or_medium_barrier: false,
            bands: vec![TargetScaleBand {
                expected_target_extent_px: None,

                band_id: "medium".into(),
                characteristic_extent_mm: 500,
                min_required_pixels_permille: Some(5000),
                min_snr_cb: None,
                verdict: ScaleBandVerdict::Observed,
                remediation_class: OcclusionRemediationClass::Unspecified,
                reason_code: "resolved".into(),
            }],
        }
    }

    #[test]
    fn multiscale_context_precedes_verdict_and_rejects_unsupported_claims() {
        let invalid = |r: &MultiScaleObservabilityRecord| {
            let mark = multi_scale_observability_mark(r);
            assert_eq!(mark.status, MarkStatus::Invalid);
            assert_eq!(mark.reason_code, "invalid-multiscale-observability-context");
        };
        for token in [
            "木の下",
            "Under_Trees",
            "TREE_CANOPY",
            "absent",
            "cleared",
            "Passable",
            "居ない",
            "不在",
            "通れる",
            ";",
            " ",
        ] {
            let mut r = multiscale();
            r.bands[0].band_id = token.into();
            invalid(&r);
            r.bands[0].band_id = "large".into();
            r.bands[0].reason_code = token.into();
            invalid(&r);
        }
        for v in [f64::INFINITY, f64::NEG_INFINITY, f64::NAN, 0.0, -1.0] {
            invalid(&MultiScaleObservabilityRecord {
                slant_range_m: Some(v),
                ..multiscale()
            });
            invalid(&MultiScaleObservabilityRecord {
                effective_ifov_rad: Some(v),
                ..multiscale()
            });
            if !v.is_finite() {
                invalid(&MultiScaleObservabilityRecord {
                    observed_snr_db: Some(v),
                    ..multiscale()
                });
            }
        }
        let mut r = multiscale();
        r.barrier_basis = BarrierEvidenceBasis::DeclaredMapMask;
        r.overhead_or_medium_barrier = true;
        invalid(&r);
        r.origin_basis = EvidenceOriginBasis::Reported;
        assert_eq!(
            multi_scale_observability_mark(&r).reason_code,
            "invalid-multiscale-band-verdict"
        );
    }

    #[test]
    fn multiscale_thresholds_and_nuc_exception_are_modality_specific() {
        use OcclusionRemediationClass::{CrossModalityOrSurfaceRequired, TransientSensorState};
        let mut r = multiscale();
        let mark = multi_scale_observability_mark(&r);
        assert_eq!(mark.status, MarkStatus::Ok);
        assert_eq!(mark.reason_code, "multiscale-observability-verified");
        assert_eq!(mark.provenance, ["multiscale-observability-v1"]);
        let status = |r: &MultiScaleObservabilityRecord| multi_scale_observability_mark(r).status;
        r.modality = SensorModality::AcousticSonar;
        r.slant_range_m = None;
        r.effective_ifov_rad = None;
        r.bands[0].min_required_pixels_permille = None;
        assert_eq!(status(&r), MarkStatus::Invalid);
        r.observed_snr_db = Some(-2.0);
        assert_eq!(status(&r), MarkStatus::Invalid);
        r.bands[0].min_snr_cb = Some(-20);
        assert_eq!(status(&r), MarkStatus::Ok);
        r.observed_snr_db = Some(-2.01);
        assert_eq!(status(&r), MarkStatus::Invalid);
        for modality in [
            SensorModality::ThermalLwirNormalized,
            SensorModality::ThermalLwirRadiometric,
        ] {
            let mut r = multiscale();
            r.modality = modality;
            assert_eq!(status(&r), MarkStatus::Invalid);
            r.nuc_state = NucState::Idle;
            assert_eq!(status(&r), MarkStatus::Ok);
            for nuc in [NucState::InProgress, NucState::Unknown] {
                r.nuc_state = nuc;
                assert_eq!(status(&r), MarkStatus::Invalid);
            }
            r.barrier_basis = BarrierEvidenceBasis::SensorModalityClassifier;
            r.overhead_or_medium_barrier = true;
            r.bands[0].verdict = ScaleBandVerdict::Abstain;
            r.bands[0].remediation_class = TransientSensorState;
            assert_eq!(status(&r), MarkStatus::Invalid);
            r.nuc_state = NucState::InProgress;
            assert_eq!(status(&r), MarkStatus::Degraded);
            r.nuc_state = NucState::Idle;
            assert_eq!(status(&r), MarkStatus::Invalid);
            r.bands[0].remediation_class = CrossModalityOrSurfaceRequired;
            assert_eq!(status(&r), MarkStatus::Degraded);
        }
    }

    fn assessment() -> ObservabilityAssessment {
        ObservabilityAssessment {
            subject_id: "subject-0".into(),
            sensor_id: "sensor-0".into(),
            modality: SensorModality::ThermalLwirRadiometric,
            pipeline_modality: SensorModality::ThermalLwirRadiometric,
            radiometric_basis: RadiometricBasis::Calibrated,
            requires_quantitative_temperature: false,
            nuc_state: NucState::Idle,
            sof_monotonic_ns: Some(42),
            time_coupled: true,
            calibration_id: Some("cal-0".into()),
            threshold_calibration_id: Some("threshold-0".into()),
            slant_range_m: Some(100.0),
            effective_ifov_rad: Some(0.001),
            projected_target_extent_m: Some(0.5),
            min_detectable_extent_px: Some(5.0),
            observed_snr_db: Some(4.0),
            min_detectable_snr_db: Some(2.0),
            thermal_contrast_collapsed: false,
            window_fouling_or_wetting: false,
            self_occluded: false,
            candidate_count: 0,
            disposition: Abstain,
        }
    }

    fn check_mark(a: &ObservabilityAssessment, status: MarkStatus, reason: &str) {
        let mark = observability_mark(a);
        assert_eq!(mark.status, status, "{mark:?}");
        assert_eq!(mark.reason_code, reason);
        assert_eq!(mark.provenance, ["observability-v1"]);
    }

    #[test]
    fn optical_extent_rejects_invalid_inputs_and_nonfinite_results() {
        let extent = expected_optical_extent_px;
        assert_eq!(extent(0.5, 100.0, 0.001), Some(5.0));
        assert_eq!(extent(0.0, 100.0, 0.001), Some(0.0));
        for v in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY, -1.0] {
            assert_eq!(extent(v, 1.0, 1.0), None);
            assert_eq!(extent(1.0, v, 1.0), None);
            assert_eq!(extent(1.0, 1.0, v), None);
        }
        assert_eq!(extent(1.0, 0.0, 1.0), None);
        assert_eq!(extent(1.0, 1.0, -0.0), None);
        assert_eq!(extent(f64::MAX, 0.5, 1.0), None);
    }

    #[test]
    fn contract_violations_precede_physical_checks() {
        let mut a = assessment();
        a.pipeline_modality = SensorModality::OpticalRgb;
        a.self_occluded = true;
        check_mark(&a, MarkStatus::Invalid, "modality-contract-mismatch");
        a.modality = SensorModality::OpticalRgb;
        check_mark(&a, MarkStatus::Invalid, "invalid-observability-context");
        a.nuc_state = NucState::NotApplicable;
        a.requires_quantitative_temperature = true;
        check_mark(&a, MarkStatus::Invalid, "radiometric-claim-unsupported");
        let mut a = assessment();
        a.requires_quantitative_temperature = true;
        a.disposition = NoCandidateInObservableRegion;
        check_mark(&a, MarkStatus::Ok, "observability-verified");
        a.radiometric_basis = RadiometricBasis::Raw;
        check_mark(&a, MarkStatus::Invalid, "radiometric-claim-unsupported");
        a.requires_quantitative_temperature = false;
        a.candidate_count = 1;
        check_mark(&a, MarkStatus::Invalid, "invalid-observability-disposition");
        a.disposition = CandidateObserved;
        check_mark(&a, MarkStatus::Ok, "observability-verified");
        a.candidate_count = 0;
        check_mark(&a, MarkStatus::Invalid, "invalid-observability-disposition");
        let mut ir_bad_nuc = assessment();
        ir_bad_nuc.nuc_state = NucState::NotApplicable;
        check_mark(
            &ir_bad_nuc,
            MarkStatus::Invalid,
            "invalid-observability-context",
        );
        let mut norm_cal = assessment();
        norm_cal.modality = SensorModality::ThermalLwirNormalized;
        norm_cal.pipeline_modality = SensorModality::ThermalLwirNormalized;
        norm_cal.radiometric_basis = RadiometricBasis::Calibrated;
        check_mark(
            &norm_cal,
            MarkStatus::Invalid,
            "radiometric-claim-unsupported",
        );
    }

    #[test]
    fn invalid_measurements_are_rejected_even_on_unused_axes() {
        macro_rules! invalid_field {
            ($field:ident, $value:expr) => {
                check_mark(
                    &ObservabilityAssessment {
                        $field: $value,
                        ..assessment()
                    },
                    MarkStatus::Invalid,
                    "invalid-observability-context",
                );
            };
        }
        invalid_field!(subject_id, "  ".into());
        invalid_field!(sensor_id, String::new());
        for v in [0.0, -1.0, f64::INFINITY, f64::NAN] {
            invalid_field!(slant_range_m, Some(v));
            invalid_field!(effective_ifov_rad, Some(v));
            invalid_field!(min_detectable_extent_px, Some(v));
            if v != 0.0 {
                invalid_field!(projected_target_extent_m, Some(v));
            }
            if !v.is_finite() {
                invalid_field!(observed_snr_db, Some(v));
                invalid_field!(min_detectable_snr_db, Some(v));
            }
        }
    }

    #[test]
    fn every_impairment_requires_abstention_for_zero_detections() {
        macro_rules! impaired {
            ($field:ident, $value:expr, $reason:literal) => {{
                let mut a = ObservabilityAssessment {
                    $field: $value,
                    ..assessment()
                };
                check_mark(&a, MarkStatus::Degraded, $reason);
                a.disposition = NoCandidateInObservableRegion;
                check_mark(
                    &a,
                    MarkStatus::Invalid,
                    concat!("invalid-observability-disposition|", $reason),
                );
                a.candidate_count = 1;
                a.disposition = CandidateObserved;
                check_mark(&a, MarkStatus::Degraded, $reason);
            }};
        }
        check_mark(
            &assessment(),
            MarkStatus::Degraded,
            "observability-abstained",
        );
        impaired!(sof_monotonic_ns, None, "sof-timestamp-missing");
        impaired!(self_occluded, true, "self-occluded");
        impaired!(nuc_state, NucState::InProgress, "nuc-in-progress");
        impaired!(nuc_state, NucState::Unknown, "nuc-state-unknown");
        impaired!(window_fouling_or_wetting, true, "window-fouling-or-wetting");
        impaired!(
            thermal_contrast_collapsed,
            true,
            "thermal-contrast-collapsed"
        );
        impaired!(
            radiometric_basis,
            RadiometricBasis::VendorAutocorrected,
            "radiometric-vendor-autocorrected"
        );
        impaired!(calibration_id, Some(" ".into()), "calibration-missing");
        impaired!(
            threshold_calibration_id,
            None,
            "observability-threshold-uncalibrated"
        );
        impaired!(slant_range_m, None, "slant-range-unknown");
        impaired!(effective_ifov_rad, None, "calibration-missing");
        impaired!(slant_range_m, Some(101.0), "observability-below-threshold");
        impaired!(
            effective_ifov_rad,
            Some(0.002),
            "observability-below-threshold"
        );
        impaired!(
            projected_target_extent_m,
            Some(0.0),
            "observability-below-threshold"
        );
    }

    #[test]
    fn sonar_uses_range_and_signed_snr_without_optical_inputs() {
        let mut a = ObservabilityAssessment {
            modality: SensorModality::AcousticSonar,
            pipeline_modality: SensorModality::AcousticSonar,
            radiometric_basis: RadiometricBasis::NotApplicable,
            nuc_state: NucState::NotApplicable,
            effective_ifov_rad: None,
            projected_target_extent_m: None,
            min_detectable_extent_px: None,
            observed_snr_db: Some(-2.0),
            min_detectable_snr_db: Some(-2.0),
            time_coupled: false,
            sof_monotonic_ns: None,
            disposition: NoCandidateInObservableRegion,
            ..assessment()
        };
        check_mark(&a, MarkStatus::Ok, "observability-verified");
        a.observed_snr_db = Some(-3.0);
        check_mark(
            &a,
            MarkStatus::Invalid,
            "invalid-observability-disposition|observability-below-threshold",
        );
        a.disposition = Abstain;
        check_mark(&a, MarkStatus::Degraded, "observability-below-threshold");
        a.min_detectable_snr_db = None;
        check_mark(&a, MarkStatus::Degraded, "calibration-missing");
        a.slant_range_m = None;
        check_mark(&a, MarkStatus::Degraded, "slant-range-unknown");
    }

    #[test]
    fn observability_v1_seals_each_field_independently_of_the_mark() {
        let a = assessment();
        let digest = observability_content_digest(&a);
        assert_eq!(
            digest,
            [
                114, 194, 153, 234, 16, 157, 1, 92, 83, 195, 255, 159, 35, 11, 0, 16, 149, 149,
                179, 164, 165, 62, 169, 37, 252, 36, 95, 18, 170, 222, 62, 121,
            ]
        );
        let bytes = observability_canonical_bytes(&a);
        let fields_end = bytes.len() - 8 - "observability-abstained".len();
        // One bit per field must change in the body even if the derived reason changes too.
        macro_rules! flip {
            ($field:ident, $value:expr) => {{
                let changed = ObservabilityAssessment {
                    $field: $value,
                    ..a.clone()
                };
                let other = observability_canonical_bytes(&changed);
                let bits: u32 = bytes[..fields_end]
                    .iter()
                    .zip(&other)
                    .map(|(x, y)| (x ^ y).count_ones())
                    .sum();
                assert_eq!(bits, 1, stringify!($field));
                assert_ne!(
                    digest,
                    observability_content_digest(&changed),
                    stringify!($field)
                );
            }};
        }
        flip!(subject_id, "subject-1".into());
        flip!(sensor_id, "sensor-1".into());
        flip!(modality, SensorModality::AcousticSonar);
        flip!(pipeline_modality, SensorModality::AcousticSonar);
        flip!(radiometric_basis, RadiometricBasis::Raw);
        flip!(requires_quantitative_temperature, true);
        flip!(nuc_state, NucState::Unknown);
        flip!(sof_monotonic_ns, Some(43));
        flip!(time_coupled, false);
        flip!(calibration_id, Some("cal-1".into()));
        flip!(threshold_calibration_id, Some("threshold-1".into()));
        let toggle = |v: f64| Some(f64::from_bits(v.to_bits() ^ 1));
        flip!(slant_range_m, toggle(100.0));
        flip!(effective_ifov_rad, toggle(0.001));
        flip!(projected_target_extent_m, toggle(0.5));
        flip!(min_detectable_extent_px, toggle(5.0));
        flip!(observed_snr_db, toggle(4.0));
        flip!(min_detectable_snr_db, toggle(2.0));
        flip!(thermal_contrast_collapsed, true);
        flip!(window_fouling_or_wetting, true);
        flip!(self_occluded, true);
        flip!(candidate_count, 1);
        flip!(disposition, CandidateObserved);
    }

    #[test]
    fn canonical_zero_is_unsigned_and_distinct_from_missing() {
        let mut a = assessment();
        a.observed_snr_db = Some(-0.0);
        let digest = observability_content_digest(&a);
        a.observed_snr_db = Some(0.0);
        assert_eq!(digest, observability_content_digest(&a));
        a.observed_snr_db = None;
        assert_ne!(digest, observability_content_digest(&a));
        a.calibration_id = None;
        let missing = observability_content_digest(&a);
        a.calibration_id = Some(String::new());
        assert_ne!(missing, observability_content_digest(&a));
    }

    fn instant(id: &str, observed_monotonic_ns: u64) -> AnchoredInstant {
        AnchoredInstant {
            anchor: ClockAnchor {
                clock_id: id.into(),
                boot_epoch: 1,
                status: ClockSyncStatus::Synchronized,
                monotonic_ref_ns: 100,
                correlated_utc_ref_ns: Some(MIN_PLAUSIBLE_CORRELATED_UTC_NS),
                base_uncertainty_ns: 5,
                drift_ppb: 0,
                valid_window_monotonic_ns: (0, 200),
            },
            observed_monotonic_ns,
        }
    }

    #[test]
    fn unusable_correlations_withhold_utc_and_cross_clock_order() {
        use ClockSyncStatus::{ReferenceCut, Synchronized, Unsynchronized};
        let reference = instant("a", 0);
        let utc = reference.anchor.correlated_utc_ref_ns;
        for (status, time, tick, reason) in [
            (Synchronized, Some(0), 100, "clock-unanchored"),
            (Synchronized, None, 100, "clock-unanchored"),
            (Unsynchronized, utc, 100, "clock-unanchored"),
            (ReferenceCut, utc, 100, "clock-reference-cut"),
            (Synchronized, utc, 201, "clock-correlation-expired"),
            (
                ReferenceCut,
                None,
                201,
                "clock-reference-cut|clock-unanchored|clock-correlation-expired",
            ),
        ] {
            let mut sample = instant("b", tick);
            sample.anchor.status = status;
            sample.anchor.correlated_utc_ref_ns = time;
            let mark = clock_anchor_mark(&sample);
            assert_eq!(mark.status, MarkStatus::Degraded);
            assert_eq!(mark.reason_code, reason);
            assert_eq!(anchored_uncertainty_ns(&sample), None);
            assert_eq!(project_correlated_utc_ns(&sample), None);
            assert_eq!(compare_anchored_instants(&reference, &sample), OrderUnknown);
            assert_eq!(compare_anchored_instants(&sample, &reference), OrderUnknown);
        }
    }

    #[test]
    fn invalid_anchors_cannot_supply_a_shared_reference() {
        let mut sample = instant(" ", 100);
        assert_eq!(clock_anchor_mark(&sample).status, MarkStatus::Invalid);
        assert_eq!(
            clock_anchor_mark(&sample).reason_code,
            "invalid-clock-anchor"
        );
        assert_eq!(
            compare_anchored_instants(&sample, &instant(" ", 0)),
            OrderUnknown
        );
        sample.anchor.clock_id = "a".into();
        sample.anchor.valid_window_monotonic_ns = (101, 99);
        assert_eq!(clock_anchor_mark(&sample).status, MarkStatus::Invalid);
        assert_eq!(project_correlated_utc_ns(&sample), None);
    }

    #[test]
    fn drift_rounds_up_in_both_directions_including_window_endpoints() {
        let mut sample = instant("a", 100);
        sample.anchor.drift_ppb = 15_000_000;
        assert_eq!(clock_anchor_mark(&sample).status, MarkStatus::Ok);
        assert_eq!(clock_anchor_mark(&sample).reason_code, "clock-anchored");
        for (tick, sigma) in [(0, 7), (99, 6), (100, 5), (101, 6), (200, 7)] {
            sample.observed_monotonic_ns = tick;
            let utc = MIN_PLAUSIBLE_CORRELATED_UTC_NS + i128::from(tick) - 100;
            assert_eq!(project_correlated_utc_ns(&sample), Some((utc, sigma)));
        }
    }

    #[test]
    fn only_strictly_disjoint_intervals_establish_cross_clock_order() {
        let a = instant("a", 100);
        for tick in [100, 109, 110] {
            assert_eq!(
                compare_anchored_instants(&a, &instant("b", tick)),
                OrderUnknown
            );
        }
        let mut b = instant("b", 111);
        assert_eq!(compare_anchored_instants(&a, &b), Before);
        assert_eq!(compare_anchored_instants(&b, &a), After);
        b.anchor.drift_ppb = 1;
        assert_eq!(compare_anchored_instants(&a, &b), OrderUnknown);
    }

    #[test]
    fn monotonic_order_survives_unsynchronized_time_only_within_one_boot() {
        let mut a = instant("a", 100);
        a.anchor.status = ClockSyncStatus::Unsynchronized;
        let mut b = a.clone();
        assert_eq!(compare_anchored_instants(&a, &b), OrderUnknown);
        b.observed_monotonic_ns += 1;
        assert_eq!(compare_anchored_instants(&a, &b), Before);
        assert_eq!(compare_anchored_instants(&b, &a), After);
        b.anchor.boot_epoch += 1;
        assert_eq!(compare_anchored_instants(&a, &b), OrderUnknown);
    }

    #[test]
    fn arithmetic_limits_do_not_wrap_or_invent_an_order() {
        let mut a = instant("a", 0);
        let mut b = instant("b", 100);
        a.anchor.monotonic_ref_ns = u64::MAX;
        b.anchor.correlated_utc_ref_ns = Some(i128::MAX);
        assert_eq!(compare_anchored_instants(&a, &b), Before);
        b.observed_monotonic_ns += 1;
        assert_eq!(project_correlated_utc_ns(&b), None);
        assert_eq!(compare_anchored_instants(&a, &b), OrderUnknown);
        a.anchor.drift_ppb = u64::MAX;
        assert_eq!(anchored_uncertainty_ns(&a), None);
        a.anchor.drift_ppb = 1_000_000_000;
        assert_eq!(anchored_uncertainty_ns(&a), None);
    }

    #[test]
    fn spatial_binding() {
        let mut o = Observation {
            observation_digest: [1; 32],
            subject_id: "eye".into(),
            source_frame: "head".into(),
            root_frame: "base".into(),
            sampling_window_us: (0, 1),
            configuration_digest: [0; 32],
            joint_samples_digest: Some([0; 32]),
            calibration_digest: Some([0; 32]),
            clock_basis: SpaceAndEmbodiedClockBasis::SpacecraftElapsedCcsds,
            correlation_digest: None,
            clock_skew_us: Some(i64::MIN),
            max_skew_us: 1,
            radiometric_basis: RadiometricBasis::VendorAutocorrected,
            joints_required: true,
            joint_sample_us: Some(-1),
            frame_chain_complete: false,
            self_occluded: true,
            saa_seu_suspect: true,
        };
        assert_eq!(
            spatial_mark(&o).reason_code,
            "joint-state-stale|clock-skew-exceeded|frame-chain-incomplete|self-occluded|radiometric-vendor-autocorrected|saa-radiation-seu-suspect|clock-sclk-uncorrelated"
        );
        for bit in 0..256 {
            for which in 0..3 {
                let mut changed = o.clone();
                let d = match which {
                    0 => &mut changed.configuration_digest,
                    1 => changed.joint_samples_digest.get_or_insert([0; 32]),
                    _ => changed.calibration_digest.get_or_insert([0; 32]),
                };
                d[bit / 8] ^= 1 << (bit % 8);
                assert_ne!(content_digest(&o), content_digest(&changed));
            }
        }
        o.joint_samples_digest = None;
        assert!(
            spatial_mark(&o)
                .reason_code
                .starts_with("joint-state-missing")
        );
    }
}

#[cfg(test)]
mod envelope_tests {
    use super::evaluate_operating_envelope_4d;
    use musubi_types::{
        EnvelopeSample, EnvelopeShape, EnvelopeVerdict, OperatingEnvelope4D, VerticalReferenceDatum,
    };

    #[test]
    fn signed_margins_and_vertical_references() {
        use EnvelopeVerdict::{Abstain, ApproachingBoundary, Breached, Inside};
        use VerticalReferenceDatum::{MslGeoid, Unspecified, Wgs84EllipsoidHae};
        for shape in [
            EnvelopeShape::Point {
                center_m: [0.0, 0.0],
                radius_m: 5.0,
            },
            EnvelopeShape::Corridor {
                path_m: vec![[0.0, -10.0], [0.0, 10.0]],
                half_width_m: 5.0,
            },
            EnvelopeShape::Polygon {
                vertices_m: vec![[-5.0, -5.0], [5.0, -5.0], [5.0, 5.0], [-5.0, 5.0]],
            },
        ] {
            let envelope = OperatingEnvelope4D {
                envelope_id: "sample".into(),
                shape,
                vertical_datum: MslGeoid,
                floor_m: 0.0,
                ceiling_m: 20.0,
                start_ms: 0,
                end_ms: 100,
                approach_m: 1.0,
                approach_ms: 5,
            };
            let sample = EnvelopeSample {
                xy_m: [0.0, 0.0],
                vertical_m: Some(41.0),
                vertical_datum: Wgs84EllipsoidHae,
                geoid_separation_m: Some(31.0),
                time_ms: 50,
            };
            let verdict = |s| evaluate_operating_envelope_4d(&envelope, &s).verdict;
            assert_eq!(verdict(sample), Inside);
            assert_eq!(
                verdict(EnvelopeSample {
                    geoid_separation_m: None,
                    ..sample
                }),
                Abstain
            );
            assert_eq!(
                verdict(EnvelopeSample {
                    vertical_datum: Unspecified,
                    ..sample
                }),
                Abstain
            );
            assert_eq!(
                verdict(EnvelopeSample {
                    xy_m: [4.0, 0.0],
                    ..sample
                }),
                ApproachingBoundary
            );
            assert_eq!(
                verdict(EnvelopeSample {
                    xy_m: [6.0, 0.0],
                    ..sample
                }),
                Breached
            );
            assert_eq!(
                verdict(EnvelopeSample {
                    time_ms: 101,
                    ..sample
                }),
                Breached
            );
            assert_eq!(
                verdict(EnvelopeSample {
                    vertical_m: Some(52.0),
                    ..sample
                }),
                Breached
            );
        }
    }
}

#[cfg(test)]
mod handling_tests {
    use super::*;
    use musubi_types::{RedactionTransformKind, RetentionHoldReason};

    #[test]
    fn handling_profile_tags_and_quality_are_stable() {
        use DataHandlingProfile::{
            CivilOpen, CivilRestrictedPii, ControlledDefense, CriticalInfrastructure,
            PublicSynthetic, Unspecified,
        };
        for (tag, profile) in (0_u8..).zip([
            Unspecified,
            PublicSynthetic,
            CivilOpen,
            CivilRestrictedPii,
            CriticalInfrastructure,
            ControlledDefense,
        ]) {
            let mut bytes = b"musubi.data-handling-profile/1\0".to_vec();
            bytes.push(tag);
            assert_eq!(data_handling_profile_canonical_bytes(&profile), bytes);
            assert_eq!(
                data_handling_profile_content_digest(&profile),
                <[u8; 32]>::from(Sha256::digest(bytes))
            );
            assert_eq!(
                data_handling_profile_mark(&profile).status,
                if tag == 0 {
                    MarkStatus::Degraded
                } else {
                    MarkStatus::Ok
                }
            );
        }
    }

    fn sample_records(
        platform_domain: PlatformDomain,
    ) -> (
        RedactionLineageRecord,
        RetentionHoldRecord,
        PurgeAuditRecord,
        MediaStreamAnchorRecord,
    ) {
        let lineage = RedactionLineageRecord {
            redaction_id: "r".into(),
            platform_domain,
            parent_observation_digest: "0".repeat(64),
            parent_artifact_sha256_hex: "1".repeat(64),
            derived_artifact_sha256_hex: "2".repeat(64),
            transform_kind: RedactionTransformKind::SpatialMask,
            tool_or_model_id: "mask".into(),
            tool_version: "1".into(),
            config_digest: "3".repeat(64),
            applied_scope: "frame".into(),
            generated_at_utc_ms: 1,
            handling_profile_before: DataHandlingProfile::CivilRestrictedPii,
            handling_profile_after: DataHandlingProfile::CivilOpen,
        };
        let hold = RetentionHoldRecord {
            hold_id: "h".into(),
            platform_domain,
            policy_id: "policy".into(),
            reason: RetentionHoldReason::SafetyMishap,
            authorized_role: "safety_auditor".into(),
            authorization_signature_hex: "b".repeat(64),
            window_start_utc_ms: 1,
            window_end_utc_ms: 1,
            target_artifact_digests: vec![],
            created_at_utc_ms: 1,
            expires_at_utc_ms: 2,
            hold_cleared: false,
        };
        let purge = PurgeAuditRecord {
            purge_id: "p".into(),
            platform_domain,
            purge_basis: PurgeBasis::RetentionTtlExpired,
            policy_id: "policy".into(),
            handling_profile: DataHandlingProfile::CriticalInfrastructure,
            authorized_role: None,
            authorization_signature_hex: None,
            terminal_rest_confirmed: false,
            active_retention_hold_overlap: false,
            purged_artifact_digests: vec!["b".repeat(64)],
            purged_bytes: u64::MAX,
            storage_verified_unlinked: true,
            unmanaged_external_media_remaining: vec![],
            executed_at_utc_ms: 3,
        };
        let media = MediaStreamAnchorRecord {
            stream_session_id: "s".into(),
            platform_domain,
            sensor_id: "sensor".into(),
            modality: SensorModality::AcousticSonar,
            transport_kind: MediaPlaneTransportKind::AcousticBurst,
            handling_profile: DataHandlingProfile::CivilOpen,
            clock_synced: true,
            pose_binding_status: MediaPoseBindingStatus::ClockSyncedBound,
            window_start_utc_ms: 1,
            window_end_utc_ms: 2,
            frame_count: 1,
            allocated_media_kbps: 1,
            preemption_state: MediaPreemptionState::ActiveNominal,
            preempted_duration_ms: 0,
            linked_keyframe_digests: vec![],
            clip_artifact_sha256_hex: None,
        };
        (lineage, hold, purge, media)
    }

    #[test]
    fn handling_records_bind_all_five_domains_and_optional_evidence() {
        let mut digests = std::collections::HashSet::new();
        for platform_domain in [
            PlatformDomain::Air,
            PlatformDomain::Ground,
            PlatformDomain::Surface,
            PlatformDomain::Subsurface,
            PlatformDomain::Space,
        ] {
            let (mut lineage, mut hold, mut purge, mut media) = sample_records(platform_domain);
            for mark in [
                redaction_lineage_mark(&lineage),
                retention_hold_mark(&hold),
                purge_audit_mark(&purge),
                media_stream_anchor_mark(&media),
            ] {
                assert_eq!(mark.status, MarkStatus::Ok);
            }
            for digest in [
                redaction_lineage_content_digest(&lineage),
                retention_hold_content_digest(&hold),
                purge_audit_content_digest(&purge),
                media_stream_anchor_content_digest(&media),
            ] {
                assert!(digests.insert(digest));
            }
            lineage.handling_profile_before = DataHandlingProfile::ControlledDefense;
            assert_eq!(
                redaction_lineage_mark(&lineage).reason_code,
                "controlled-defense-downgrade-forbidden"
            );
            hold.hold_cleared = true;
            purge.authorized_role = Some("privacy_officer".into());
            media.clip_artifact_sha256_hex = Some("0".repeat(64));
            for digest in [
                redaction_lineage_content_digest(&lineage),
                retention_hold_content_digest(&hold),
                purge_audit_content_digest(&purge),
                media_stream_anchor_content_digest(&media),
            ] {
                assert!(digests.insert(digest));
            }
            media.pose_binding_status = MediaPoseBindingStatus::MountUnspecifiedDegraded;
            assert_eq!(
                media_stream_anchor_mark(&media).reason_code,
                "mount-angles-unspecified"
            );
        }
    }
}
