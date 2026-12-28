use super::*;
use crate::store_and_forward::{LinkState, StoreAndForwardBuffer, replay_key};
use crate::vector_clock::VectorClock;
use crate::{canonical_bytes, seal_digest, verify_digest};
use musubi_types::{MarineLocation, OceanMeasurement, OceanQuantity, ProfileLevel};

fn profile() -> VerticalProfile {
    VerticalProfile {
        profile_id: "水".into(),
        platform_id: "float".into(),
        location: MarineLocation {
            lat_deg: None,
            lon_deg: Some(-180.0),
            depth_m: None,
            pressure_dbar: None,
            vertical_datum: VerticalDatum::SeaSurface,
        },
        kind: ObservationKind::Observed,
        timestamps: Timestamps {
            observed_at: Some(10),
            received_at: 20,
            time_confidence: 0.5,
        },
        levels: vec![ProfileLevel {
            depth_m: Some(1.0),
            pressure_dbar: None,
            measurements: vec![OceanMeasurement {
                quantity: OceanQuantity::SoundSpeedMPerS,
                value: Some(1490.0),
                provenance: QuantityProvenance::Measured,
                qc: QualityFlag::Good,
                qc_reason: None,
            }],
            level_qc: QualityFlag::Good,
            qc_reason_codes: vec![],
        }],
    }
}
fn envelope(p: VerticalProfile) -> EvidenceEnvelope {
    normalize_vertical_profile(
        p,
        "claim".into(),
        0.8,
        Some(ConfidenceBasis::AdapterAssigned),
        vec!["source:float".into()],
    )
}

#[test]
fn exact_float_bits_presence_and_utf8_framing() {
    for bits in [
        0,
        (-0.0_f64).to_bits(),
        0x7ff8_0000_0000_0001,
        0x7ff8_0000_0000_0002,
    ] {
        let mut p = profile();
        p.location.lat_deg = Some(f64::from_bits(bits));
        let env = envelope(p);
        let mut prefix = b"\x04\x03\0\0\0".to_vec();
        prefix.extend_from_slice("水".as_bytes());
        prefix.extend_from_slice(b"\x05\0\0\0float\x01");
        prefix.extend_from_slice(&bits.to_le_bytes());
        assert!(canonical_bytes(&env).starts_with(&prefix));
        assert_eq!(canonical_bytes(&env), canonical_bytes(&env.clone()));
        assert_eq!(verify_digest(&seal_digest(env)).status, MarkStatus::Ok);
    }
}

#[test]
fn sealing_and_replay_bind_profile_fields() {
    let original = seal_digest(envelope(profile()));
    let edits: &[fn(&mut VerticalProfile)] = &[
        |p| p.levels[0].depth_m = None,
        |p| p.location.vertical_datum = VerticalDatum::Seafloor,
        |p| p.levels[0].measurements[0].quantity = OceanQuantity::SeaPressureDbar,
        |p| {
            p.levels[0].measurements[0].provenance = QuantityProvenance::Derived {
                formula_id: "f".into(),
            }
        },
        |p| p.kind = ObservationKind::Forecast,
        |p| p.levels[0].level_qc = QualityFlag::Changed,
        |p| p.levels[0].measurements[0].qc = QualityFlag::Bad,
        |p| p.levels[0].measurements[0].qc_reason = Some(String::new()),
        |p| p.levels[0].qc_reason_codes.push("range".into()),
        |p| p.timestamps.observed_at = None,
    ];
    for edit in edits {
        let mut changed = original.clone();
        let ComObject::VerticalProfile(p) = &mut changed.observation else {
            unreachable!()
        };
        edit(p);
        assert_ne!(replay_key(&changed), replay_key(&original));
        assert_eq!(verify_digest(&changed).status, MarkStatus::Invalid);
    }
}

#[test]
fn qc_flags_and_mark_reasons() {
    for (qc, status) in [
        (QualityFlag::Good, MarkStatus::Ok),
        (QualityFlag::ProbablyGood, MarkStatus::Ok),
        (QualityFlag::Changed, MarkStatus::Ok),
        (QualityFlag::Interpolated, MarkStatus::Ok),
        (QualityFlag::ProbablyBad, MarkStatus::Degraded),
        (QualityFlag::Bad, MarkStatus::Degraded),
        (QualityFlag::Missing, MarkStatus::Degraded),
        (QualityFlag::NotEvaluated, MarkStatus::Degraded),
    ] {
        let mut p = profile();
        p.levels[0].level_qc = qc;
        assert_eq!(envelope(p.clone()).claim.mark.status, status);
        p.levels[0].level_qc = QualityFlag::Good;
        p.levels[0].measurements[0].qc = qc;
        assert_eq!(envelope(p).claim.mark.status, status);
    }
    let mut p = profile();
    p.location.vertical_datum = VerticalDatum::Unknown;
    p.kind = ObservationKind::Unknown;
    p.timestamps.time_confidence = 0.499;
    p.levels[0].depth_m = None;
    let mark = envelope(p).claim.mark;
    assert_eq!(mark.status, MarkStatus::Degraded);
    assert_eq!(
        mark.reason_code,
        "kind-unknown|level-vertical-missing|time-suspect|vertical-datum-unknown"
    );
    assert_eq!(mark.provenance, ["source:float"]);
}

#[test]
fn malformed_fields_override_degradation() {
    let edits: &[fn(&mut VerticalProfile)] = &[
        |p| p.profile_id.clear(),
        |p| p.platform_id.clear(),
        |p| p.levels.clear(),
        |p| p.location.lat_deg = Some(90.01),
        |p| p.location.lon_deg = Some(-180.01),
        |p| p.location.lat_deg = Some(f64::NAN),
        |p| p.location.lon_deg = Some(f64::INFINITY),
        |p| p.location.depth_m = Some(f64::NEG_INFINITY),
        |p| p.location.pressure_dbar = Some(f64::NAN),
        |p| p.levels[0].depth_m = Some(f64::NAN),
        |p| p.levels[0].pressure_dbar = Some(f64::INFINITY),
        |p| p.levels[0].measurements[0].value = Some(f64::NAN),
        |p| p.timestamps.time_confidence = f32::NAN,
    ];
    for edit in edits {
        let mut p = profile();
        p.kind = ObservationKind::Unknown;
        edit(&mut p);
        assert_eq!(envelope(p).claim.mark.status, MarkStatus::Invalid);
    }
}

#[test]
fn causal_drain_deduplicates_reobserved_receipts() {
    let p = profile();
    let first = seal_digest(envelope(p.clone()));
    let mut later = p.clone();
    later.timestamps.observed_at = Some(11);
    let second = seal_digest(envelope(later));
    let mut retransmission = p;
    retransmission.timestamps.received_at += 8;
    retransmission.timestamps.time_confidence = 0.1;
    let resend = seal_digest(envelope(retransmission));
    assert_ne!(first.content_digest, resend.content_digest);
    assert_ne!(first.claim.mark, resend.claim.mark);
    let mut buffer = StoreAndForwardBuffer::new(LinkState::Down);
    buffer.push(second.clone(), VectorClock::single("float", 2));
    buffer.push(first.clone(), VectorClock::single("float", 1));
    assert!(
        buffer
            .push(resend, VectorClock::single("float", 3))
            .is_duplicate()
    );
    assert!(buffer.drain().is_empty());
    buffer.set_link(LinkState::Up);
    let drained = buffer.drain();
    assert_eq!(
        drained
            .iter()
            .map(super::super::store_and_forward::DrainedItem::envelope)
            .collect::<Vec<_>>(),
        [&first, &second]
    );
    assert!(drained.iter().all(|item| !item.order_unknown));
}
