//! Deterministic encoding and quality assessment of marine profiles.

use crate::{push_opt_str, push_str, push_strs};
use musubi_types::{
    Claim, ComObject, ConfidenceBasis, EvidenceEnvelope, Mark, MarkStatus, ObservationKind,
    QualityFlag, QuantityProvenance, Timestamps, VerticalDatum, VerticalProfile,
};
use std::collections::BTreeSet;

// Profiles preserve supplied f64 bits, including NaN payloads on INVALID observations.
fn push_reading(buf: &mut Vec<u8>, reading: Option<f64>) {
    buf.push(u8::from(reading.is_some()));
    if let Some(v) = reading {
        buf.extend_from_slice(&v.to_bits().to_le_bytes());
    }
}

pub(super) fn push_vertical_profile(buf: &mut Vec<u8>, profile: &VerticalProfile) {
    push_profile(buf, profile, crate::push_timestamps);
}

pub(super) fn push_vertical_profile_replay_key(buf: &mut Vec<u8>, profile: &VerticalProfile) {
    push_profile(buf, profile, |buf, time| {
        crate::push_opt_i64(buf, time.observed_at);
    });
}

/// The digest and replay identity share this layout except for receipt-dependent timestamps.
fn push_profile(
    buf: &mut Vec<u8>,
    p: &VerticalProfile,
    push_time: impl FnOnce(&mut Vec<u8>, &Timestamps),
) {
    buf.push(0x04);
    push_str(buf, &p.profile_id);
    push_str(buf, &p.platform_id);
    let loc = &p.location;
    for v in [loc.lat_deg, loc.lon_deg, loc.depth_m, loc.pressure_dbar] {
        push_reading(buf, v);
    }
    buf.push(loc.vertical_datum as u8);
    buf.push(p.kind as u8);
    push_time(buf, &p.timestamps);
    buf.extend_from_slice(&(p.levels.len() as u64).to_le_bytes());
    for level in &p.levels {
        push_reading(buf, level.depth_m);
        push_reading(buf, level.pressure_dbar);
        buf.extend_from_slice(&(level.measurements.len() as u64).to_le_bytes());
        for m in &level.measurements {
            buf.push(m.quantity as u8);
            push_reading(buf, m.value);
            match &m.provenance {
                QuantityProvenance::Measured => buf.push(0),
                QuantityProvenance::Derived { formula_id } => {
                    buf.push(1);
                    push_str(buf, formula_id);
                }
            }
            buf.push(m.qc as u8);
            push_opt_str(buf, m.qc_reason.as_deref());
        }
        buf.push(level.level_qc as u8);
        push_strs(buf, &level.qc_reason_codes);
    }
}

const fn suspect(qc: QualityFlag) -> bool {
    matches!(
        qc,
        QualityFlag::ProbablyBad
            | QualityFlag::Bad
            | QualityFlag::Missing
            | QualityFlag::NotEvaluated
    )
}

fn nonfinite(value: Option<f64>) -> bool {
    value.is_some_and(|v| !v.is_finite())
}

/// Assess reported fields without substituting values. Distinct reasons appear in lexical order.
#[must_use]
pub fn derive_vertical_profile_mark(p: &VerticalProfile, provenance: Vec<String>) -> Mark {
    let mut invalid = BTreeSet::new();
    let mut degraded = BTreeSet::new();
    let loc = &p.location;
    if p.profile_id.trim().is_empty() {
        invalid.insert("profile-id-missing");
    }
    if p.platform_id.trim().is_empty() {
        invalid.insert("platform-id-missing");
    }
    if p.levels.is_empty() {
        invalid.insert("levels-empty");
    }
    if loc.lat_deg.is_some_and(|v| !(-90.0..=90.0).contains(&v)) {
        invalid.insert("latitude-invalid");
    }
    if loc.lon_deg.is_some_and(|v| !(-180.0..=180.0).contains(&v)) {
        invalid.insert("longitude-invalid");
    }
    if nonfinite(loc.depth_m) || nonfinite(loc.pressure_dbar) {
        invalid.insert("location-vertical-nonfinite");
    }
    if loc.vertical_datum == VerticalDatum::Unknown {
        degraded.insert("vertical-datum-unknown");
    }
    if p.kind == ObservationKind::Unknown {
        degraded.insert("kind-unknown");
    }
    if !(0.0..=1.0).contains(&p.timestamps.time_confidence) {
        invalid.insert("time-confidence-invalid");
    } else if p.timestamps.time_confidence < 0.5 {
        degraded.insert("time-suspect");
    }
    for level in &p.levels {
        if nonfinite(level.depth_m) || nonfinite(level.pressure_dbar) {
            invalid.insert("level-vertical-nonfinite");
        }
        if level.depth_m.is_none() && level.pressure_dbar.is_none() {
            degraded.insert("level-vertical-missing");
        }
        if suspect(level.level_qc) {
            degraded.insert("level-qc");
        }
        for m in &level.measurements {
            if nonfinite(m.value) {
                invalid.insert("measurement-nonfinite");
            }
            if suspect(m.qc) {
                degraded.insert("measurement-qc");
            }
        }
    }
    let status = if !invalid.is_empty() {
        MarkStatus::Invalid
    } else if !degraded.is_empty() {
        MarkStatus::Degraded
    } else {
        MarkStatus::Ok
    };
    invalid.append(&mut degraded);
    let reason_code = if invalid.is_empty() {
        "normalized".into()
    } else {
        invalid.into_iter().collect::<Vec<_>>().join("|")
    };
    Mark {
        status,
        reason_code,
        provenance,
    }
}

/// Normalize the supplied profile, retaining invalid observations for inspection.
/// Call `seal_digest` before fan-out.
#[must_use]
pub fn normalize_vertical_profile(
    profile: VerticalProfile,
    claim_id: String,
    confidence: f32,
    confidence_basis: Option<ConfidenceBasis>,
    source_provenance: Vec<String>,
) -> EvidenceEnvelope {
    let mark = derive_vertical_profile_mark(&profile, source_provenance);
    EvidenceEnvelope {
        observation: ComObject::VerticalProfile(Box::new(profile)),
        claim: Claim {
            claim_id,
            confidence,
            confidence_basis,
            mark,
        },
        classification: None,
        signature: None,
        content_digest: None,
        signer_id: None,
        signed_at: None,
        revocation_proof: None,
        trust_annotations: None,
    }
}

#[cfg(test)]
#[path = "ocean_tests.rs"]
mod tests;
