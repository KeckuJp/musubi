//! Profile fixtures exercise the same public entry points available to marine adapters.
use musubi_conformance::{ConformanceCase, ConformanceReport, run_conformance};
use musubi_core::{
    NormalizeError, Normalizer, RawObservation, normalize_vertical_profile, seal_digest,
};
use musubi_types::*;

fn fixture() -> VerticalProfile {
    let measured = OceanMeasurement {
        quantity: OceanQuantity::SoundSpeedMPerS,
        value: Some(1500.0),
        provenance: QuantityProvenance::Measured,
        qc: QualityFlag::Good,
        qc_reason: None,
    };
    let derived = OceanMeasurement {
        provenance: QuantityProvenance::Derived {
            formula_id: "fixture-equation".into(),
        },
        ..measured.clone()
    };
    VerticalProfile {
        profile_id: "cast".into(),
        platform_id: "float".into(),
        kind: ObservationKind::Observed,
        location: MarineLocation {
            lat_deg: None,
            lon_deg: None,
            depth_m: None,
            pressure_dbar: None,
            vertical_datum: VerticalDatum::SeaSurface,
        },
        timestamps: Timestamps {
            observed_at: None,
            received_at: 123,
            time_confidence: 1.0,
        },
        levels: vec![ProfileLevel {
            depth_m: None,
            pressure_dbar: Some(10.0),
            measurements: vec![measured, derived],
            level_qc: QualityFlag::ProbablyGood,
            qc_reason_codes: vec![],
        }],
    }
}
fn normalize(profile: VerticalProfile) -> EvidenceEnvelope {
    normalize_vertical_profile(
        profile,
        "cast-claim".into(),
        0.9,
        None,
        vec!["source:float".into()],
    )
}

struct FixtureAdapter(EvidenceEnvelope);
impl Normalizer for FixtureAdapter {
    fn normalize(&self, _: &RawObservation) -> Result<EvidenceEnvelope, NormalizeError> {
        Ok(seal_digest(self.0.clone()))
    }
}
fn qualify(env: EvidenceEnvelope) -> ConformanceReport {
    run_conformance(
        "float",
        &FixtureAdapter(env),
        &[ConformanceCase::normalizes("cast", "float", vec![], 123)],
    )
}

#[test]
fn unknown_metadata_remains_unknown_and_requires_degraded_mark() {
    let mut p = fixture();
    p.location.vertical_datum = VerticalDatum::default();
    p.kind = ObservationKind::default();
    let mut env = normalize(p);
    let ComObject::VerticalProfile(profile) = &env.observation else {
        unreachable!()
    };
    assert_eq!(profile.location.vertical_datum, VerticalDatum::Unknown);
    assert_eq!(profile.kind, ObservationKind::Unknown);
    assert_eq!(profile.location.depth_m, None);
    assert_eq!(env.claim.mark.status, MarkStatus::Degraded);
    assert!(qualify(env.clone()).passed());
    env.claim.mark.status = MarkStatus::Ok;
    assert!(
        qualify(env)
            .violations
            .iter()
            .any(|v| v.invariant == "C-OCEAN-MARK")
    );
}

#[test]
fn equal_values_retain_their_individual_origins() {
    let env = normalize(fixture());
    let ComObject::VerticalProfile(profile) = &env.observation else {
        unreachable!()
    };
    let ms = &profile.levels[0].measurements;
    assert_eq!(ms[0].value, ms[1].value);
    assert_eq!(ms[0].provenance, QuantityProvenance::Measured);
    assert_eq!(
        ms[1].provenance,
        QuantityProvenance::Derived {
            formula_id: "fixture-equation".into()
        }
    );
    assert_eq!(env.claim.mark.status, MarkStatus::Ok);
    assert!(qualify(env).passed());
}

#[test]
fn nonfinite_measurements_are_retained_and_marked_invalid() {
    for value in [f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
        let mut p = fixture();
        p.levels[0].measurements[0].value = Some(value);
        let env = normalize(p);
        assert_eq!(env.claim.mark.status, MarkStatus::Invalid);
        let ComObject::VerticalProfile(profile) = &env.observation else {
            unreachable!()
        };
        assert_eq!(
            profile.levels[0].measurements[0].value.unwrap().to_bits(),
            value.to_bits()
        );
    }
}

#[test]
fn out_of_range_time_confidence_fails_adapter_conformance() {
    let mut p = fixture();
    p.timestamps.time_confidence = 1.1;
    let env = normalize(p);
    assert_eq!(env.claim.mark.status, MarkStatus::Invalid);
    assert!(
        qualify(env)
            .violations
            .iter()
            .any(|v| v.invariant == "C-TIME")
    );
}
