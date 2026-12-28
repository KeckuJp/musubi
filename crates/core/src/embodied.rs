//! Spatial claims, physical observability and clock correlation.
#![forbid(unsafe_code)]

use musubi_types::{
    AnchoredInstant, CausalOrdering, ClockSyncStatus, EmbodiedObservation as Observation, Mark,
    MarkStatus, NucState, ObservabilityAssessment, ObservabilityDisposition, RadiometricBasis,
    SensorModality, SpaceAndEmbodiedClockBasis, SpatialDiffAssessment, SpatialDiffDisposition,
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

/// Declaration order, big-endian integers, UTF-8 with u64 byte lengths,
/// one-byte tags for options, enums and flags, then the derived reason string.
#[must_use]
pub fn observability_canonical_bytes(a: &ObservabilityAssessment) -> Vec<u8> {
    fn string(bytes: &mut Vec<u8>, text: &str) {
        bytes.extend((text.len() as u64).to_be_bytes());
        bytes.extend(text.as_bytes());
    }

    let mut b = b"musubi.observability/1\0".to_vec();
    string(&mut b, &a.subject_id);
    string(&mut b, &a.sensor_id);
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
            string(&mut b, s);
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
    string(&mut b, &observability_mark(a).reason_code);
    b
}

#[must_use]
pub fn observability_content_digest(a: &ObservabilityAssessment) -> [u8; 32] {
    Sha256::digest(observability_canonical_bytes(a)).into()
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
    if d.region_id.trim().is_empty()
        || d.baseline.baseline_id.trim().is_empty()
        || d.baseline.edition.trim().is_empty()
        || d.observed_coverage_permille > 1000
        || d.baseline.captured_at_ms.is_some_and(|t| t < 0)
        || obs.status == MarkStatus::Invalid
    {
        return mark(MarkStatus::Invalid, "invalid-spatial-diff-context");
    }
    let partial = d.observed_coverage_permille < 1000;
    if (d.disposition == ChangeOrObstructionCandidate && d.change_candidate_count == 0)
        || (d.disposition == NoChangeCandidateInFullyObservedRegion
            && (d.change_candidate_count > 0
                || partial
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
    bytes
}

#[must_use]
pub fn spatial_diff_content_digest(d: &SpatialDiffAssessment) -> [u8; 32] {
    Sha256::digest(spatial_diff_canonical_bytes(d)).into()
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
    fn comparison_requires_full_visibility_only_for_region_wide_conclusions() {
        use SpatialDiffDisposition::{
            ChangeOrObstructionCandidate, NoChangeCandidateInFullyObservedRegion,
        };
        use musubi_types::{BaselineRef, BaselineSourceKind, SpatialRegionKind};
        let mut d = SpatialDiffAssessment {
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
