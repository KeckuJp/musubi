#![forbid(unsafe_code)]
//! Two-axis orthogonality regression suite between DDIL link-state profiles (`link-*`)
//! and positional uncertainty (`sigma_m`) quality signals across all four `UxV` domains
//! (`Air`, `Ground`, `Surface`, `Subsurface`) and marine `VerticalProfile` observations.

use musubi_core::ddil::{
    DdilProfile, apply_ddil_profile_to_mark, ddil_behavior, ddil_quality_note, order_unknown_fires,
};
use musubi_core::store_and_forward::{LinkState, PushOutcome, StoreAndForwardBuffer};
use musubi_core::vector_clock::VectorClock;
use musubi_core::{
    ObservationQuality, QualityNote, derive_mark, normalize_vertical_profile, seal_digest,
    verify_digest,
};
use musubi_types::{
    Claim, ComObject, ConfidenceBasis, EvidenceEnvelope, MarineLocation, Mark, MarkStatus,
    ObservationKind, OceanMeasurement, OceanQuantity, PlatformDomain, PlatformState, Position,
    ProfileLevel, QualityFlag, QuantityProvenance, Timestamps, VerticalDatum, VerticalProfile,
};

const ALL_UXV_DOMAINS: [PlatformDomain; 5] = [
    PlatformDomain::Air,
    PlatformDomain::Ground,
    PlatformDomain::Surface,
    PlatformDomain::Subsurface,
    PlatformDomain::Space,
];

fn build_uxv_envelope_with_sigma(
    domain: PlatformDomain,
    platform_id: &str,
    sigma_m: Option<f64>,
    observed_at_us: i64,
) -> Result<EvidenceEnvelope, Mark> {
    if let Some(sigma) = sigma_m
        && (!sigma.is_finite() || sigma < 0.0)
    {
        return Err(Mark {
            status: MarkStatus::Invalid,
            reason_code: "invalid-sigma".to_string(),
            provenance: vec![
                format!("source:{platform_id}"),
                "adapter:node-json/v1".to_string(),
            ],
        });
    }

    let mut notes = Vec::new();
    if let Some(sigma) = sigma_m {
        notes.push(QualityNote::neutral(format!("sigma_m:{sigma}")));
    } else {
        notes.push(QualityNote::degraded(
            "missing sigma_m",
            "field-missing:sigma",
        ));
    }

    let mark = derive_mark(&ObservationQuality {
        source_id: platform_id.to_string(),
        adapter_slug: "node-json/v1".to_string(),
        time_confidence: 1.0,
        notes,
    });

    let alt_m = if domain == PlatformDomain::Subsurface {
        Some(-60.0)
    } else {
        Some(15.0)
    };

    Ok(seal_digest(EvidenceEnvelope {
        observation: ComObject::PlatformState(PlatformState {
            platform_id: platform_id.to_string(),
            position: Some(Position {
                lat_deg: 35.123_456,
                lon_deg: 139.654_321,
                alt_m,
            }),
            mode: Some("SURVEY".to_string()),
            timestamps: Timestamps {
                observed_at: Some(observed_at_us),
                received_at: 1_700_000_000_000,
                time_confidence: 1.0,
            },
            platform_domain: domain,
        }),
        claim: Claim {
            claim_id: format!("{platform_id}:obs:{observed_at_us}"),
            confidence: 0.9,
            mark,
            confidence_basis: Some(ConfidenceBasis::Measured {
                calibration_id: None,
            }),
        },
        classification: None,
        signature: None,
        content_digest: None,
        signer_id: None,
        signed_at: None,
        revocation_proof: None,
        trust_annotations: None,
    }))
}

fn build_subsurface_vertical_profile(profile_id: &str, observed_at_us: i64) -> EvidenceEnvelope {
    seal_digest(normalize_vertical_profile(
        VerticalProfile {
            profile_id: profile_id.to_string(),
            platform_id: "uuv-profiler-01".to_string(),
            location: MarineLocation {
                lat_deg: Some(24.5),
                lon_deg: Some(124.2),
                depth_m: Some(95.0),
                pressure_dbar: None,
                vertical_datum: VerticalDatum::SeaSurface,
            },
            kind: ObservationKind::Observed,
            timestamps: Timestamps {
                observed_at: Some(observed_at_us),
                received_at: 1_700_000_000_000,
                time_confidence: 1.0,
            },
            levels: vec![ProfileLevel {
                depth_m: Some(95.0),
                pressure_dbar: None,
                measurements: vec![OceanMeasurement {
                    quantity: OceanQuantity::SoundSpeedMPerS,
                    value: Some(1495.2),
                    provenance: QuantityProvenance::Measured,
                    qc: QualityFlag::Good,
                    qc_reason: None,
                }],
                level_qc: QualityFlag::Good,
                qc_reason_codes: vec![],
            }],
        },
        format!("claim:{profile_id}"),
        0.95,
        Some(ConfidenceBasis::Measured {
            calibration_id: None,
        }),
        vec![
            "source:uuv-profiler-01".to_string(),
            "sigma_m:0.8".to_string(),
        ],
    ))
}

#[test]
fn system_a_ddil_profile_transitions_never_mix_sigma_degradation() -> Result<(), Mark> {
    for domain in ALL_UXV_DOMAINS {
        let base_env = build_uxv_envelope_with_sigma(domain, "uxv-sys-a", Some(1.25), 1_000)?;
        assert_eq!(base_env.claim.mark.status, MarkStatus::Ok);
        assert_eq!(base_env.claim.mark.reason_code, "normalized");
        assert!(
            base_env
                .claim
                .mark
                .provenance
                .contains(&"sigma_m:1.25".to_string())
        );

        for (profile, expected_status, expected_reason) in [
            (DdilProfile::Nominal, MarkStatus::Ok, "normalized"),
            (DdilProfile::Degraded, MarkStatus::Degraded, "link-degraded"),
            (DdilProfile::Limited, MarkStatus::Degraded, "link-limited"),
            (
                DdilProfile::Intermittent,
                MarkStatus::Degraded,
                "link-intermittent",
            ),
            (
                DdilProfile::Denied,
                MarkStatus::Degraded,
                "link-denied-queued",
            ),
        ] {
            let mut m = base_env.claim.mark.clone();
            apply_ddil_profile_to_mark(&mut m, profile);
            assert_eq!(m.status, expected_status, "{domain:?} / {profile:?}");
            assert_eq!(m.reason_code, expected_reason, "{domain:?} / {profile:?}");
            assert!(
                !m.reason_code.contains("field-missing:sigma"),
                "System A must never mix sigma degradation into link variation"
            );
            assert!(m.provenance.contains(&"sigma_m:1.25".to_string()));

            let mut notes = vec![QualityNote::neutral("sigma_m:1.25")];
            notes.extend(ddil_quality_note(profile));
            let direct = derive_mark(&ObservationQuality {
                source_id: "uxv-sys-a".to_string(),
                adapter_slug: "node-json/v1".to_string(),
                time_confidence: 1.0,
                notes,
            });
            assert_eq!(direct, m);
        }
    }
    Ok(())
}

#[test]
fn system_a_denied_and_intermittent_queue_dedup_order_unknown_and_drain() -> Result<(), Mark> {
    for domain in ALL_UXV_DOMAINS {
        let denied = ddil_behavior(DdilProfile::Denied);
        let mut buf = StoreAndForwardBuffer::new(denied.link_state);
        assert_eq!(buf.link(), LinkState::Down);

        let e1 = build_uxv_envelope_with_sigma(domain, "uxv-alpha", Some(0.5), 10_001)?;
        let e2 = build_uxv_envelope_with_sigma(domain, "uxv-alpha", Some(0.5), 10_002)?;
        let concurrent_peer = build_uxv_envelope_with_sigma(domain, "uxv-beta", Some(0.5), 10_003)?;

        assert_eq!(
            buf.push(e1.clone(), VectorClock::single("alpha", 1)),
            PushOutcome::Accepted
        );
        let mut e1_replay = e1;
        if let ComObject::PlatformState(ps) = &mut e1_replay.observation {
            ps.timestamps.received_at += 5_000;
        }
        e1_replay = seal_digest(e1_replay);
        assert_eq!(
            buf.push(e1_replay, VectorClock::single("alpha", 1)),
            PushOutcome::RejectedDuplicate
        );
        assert_eq!(
            buf.push(e2, VectorClock::single("alpha", 2)),
            PushOutcome::Accepted
        );
        assert_eq!(
            buf.push(concurrent_peer, VectorClock::single("beta", 1)),
            PushOutcome::Accepted
        );
        assert!(buf.drain().is_empty(), "Denied link holds all envelopes");

        buf.set_link(LinkState::Up);
        let drained = buf.drain();
        assert_eq!(drained.len(), 3);

        let mut ou_seen = 0usize;
        let mut causal_seen = 0usize;
        for item in &drained {
            let mut republished = item.envelope().clone();
            apply_ddil_profile_to_mark(&mut republished.claim.mark, DdilProfile::Denied);
            if order_unknown_fires(denied.order_unknown_policy, item.order_unknown) {
                ou_seen += 1;
                republished.claim.mark.status = MarkStatus::OrderUnknown;
                republished
                    .claim
                    .mark
                    .reason_code
                    .push_str("|vc-incomparable");
            } else {
                causal_seen += 1;
            }
            let sealed = seal_digest(republished);
            assert_eq!(verify_digest(&sealed).status, MarkStatus::Ok);
            assert!(
                !sealed
                    .claim
                    .mark
                    .reason_code
                    .contains("field-missing:sigma")
            );
            if item.order_unknown {
                assert_eq!(sealed.claim.mark.status, MarkStatus::OrderUnknown);
                assert_eq!(
                    sealed.claim.mark.reason_code,
                    "link-denied-queued|vc-incomparable"
                );
            } else {
                assert_eq!(sealed.claim.mark.status, MarkStatus::Degraded);
                assert_eq!(sealed.claim.mark.reason_code, "link-denied-queued");
            }
        }
        assert_eq!(causal_seen, 2);
        assert_eq!(ou_seen, 1);
    }
    Ok(())
}

#[test]
fn system_a_intermittent_vertical_profile_queue_and_drain() {
    let intermittent = ddil_behavior(DdilProfile::Intermittent);
    let mut vp_buf = StoreAndForwardBuffer::new(intermittent.link_state);
    let vp1 = build_subsurface_vertical_profile("cast-1", 20_001);
    let vp2 = build_subsurface_vertical_profile("cast-2", 20_002);
    assert_eq!(vp1.claim.mark.status, MarkStatus::Ok);
    assert_eq!(
        vp_buf.push(vp1, VectorClock::single("uuv", 1)),
        PushOutcome::Accepted
    );
    assert_eq!(
        vp_buf.push(vp2, VectorClock::single("uuv", 2)),
        PushOutcome::Accepted
    );
    vp_buf.set_link(LinkState::Up);
    for item in vp_buf.drain() {
        let mut env = item.envelope().clone();
        apply_ddil_profile_to_mark(&mut env.claim.mark, DdilProfile::Intermittent);
        assert!(order_unknown_fires(
            intermittent.order_unknown_policy,
            item.order_unknown
        ));
        env.claim.mark.status = MarkStatus::OrderUnknown;
        env.claim.mark.reason_code.push_str("|vc-incomparable");
        let resealed = seal_digest(env);
        assert_eq!(verify_digest(&resealed).status, MarkStatus::Ok);
        assert_eq!(resealed.claim.mark.status, MarkStatus::OrderUnknown);
        assert_eq!(
            resealed.claim.mark.reason_code,
            "link-intermittent|vc-incomparable"
        );
    }
}

#[test]
fn system_b_sigma_quality_anomaly_only_under_nominal_link_never_emits_link_tokens()
-> Result<(), Mark> {
    for domain in ALL_UXV_DOMAINS {
        let mut missing_sigma = build_uxv_envelope_with_sigma(domain, "uxv-sys-b", None, 30_001)?;
        apply_ddil_profile_to_mark(&mut missing_sigma.claim.mark, DdilProfile::Nominal);
        assert_eq!(missing_sigma.claim.mark.status, MarkStatus::Degraded);
        assert_eq!(missing_sigma.claim.mark.reason_code, "field-missing:sigma");
        assert!(
            !missing_sigma
                .claim
                .mark
                .reason_code
                .split('|')
                .any(|tok| tok.starts_with("link-"))
        );

        for bad_sigma in [-0.001, -10.0, f64::NAN, f64::INFINITY, f64::NEG_INFINITY] {
            let Err(mut inv_mark) =
                build_uxv_envelope_with_sigma(domain, "uxv-sys-b", Some(bad_sigma), 30_002)
            else {
                panic!("negative or non-finite sigma_m must be INVALID");
            };
            apply_ddil_profile_to_mark(&mut inv_mark, DdilProfile::Nominal);
            assert_eq!(inv_mark.status, MarkStatus::Invalid);
            assert!(
                !inv_mark
                    .reason_code
                    .split('|')
                    .any(|tok| tok.starts_with("link-"))
            );
        }

        for (good_sigma, expected_prov) in [(0.0, "sigma_m:0"), (2.75, "sigma_m:2.75")] {
            let mut ok_env =
                build_uxv_envelope_with_sigma(domain, "uxv-sys-b", Some(good_sigma), 30_003)?;
            apply_ddil_profile_to_mark(&mut ok_env.claim.mark, DdilProfile::Nominal);
            assert_eq!(ok_env.claim.mark.status, MarkStatus::Ok);
            assert_eq!(ok_env.claim.mark.reason_code, "normalized");
            assert!(
                ok_env
                    .claim
                    .mark
                    .provenance
                    .contains(&expected_prov.to_string())
            );
            assert!(
                !ok_env
                    .claim
                    .mark
                    .reason_code
                    .split('|')
                    .any(|tok| tok.starts_with("link-"))
            );
        }
    }
    Ok(())
}
