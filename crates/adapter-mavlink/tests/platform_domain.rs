//! Source-declared domain must be sealed before northbound serialization (contract).
use musubi_adapter_mavlink::MavlinkNormalizer;
use musubi_core::{Normalizer, RawObservation, verify_digest};
use musubi_northbound::{CotPublisher, NorthboundPublisher};
use musubi_types::{ComObject, MarkStatus, PlatformDomain};

fn golden() -> RawObservation {
    RawObservation {
        source_id: "uav-01".into(),
        received_at: 1_700_000_000_000,
        payload: vec![
            0xFD, 0x1C, 0, 0, 0, 1, 1, 0x21, 0, 0, 0x39, 0x30, 0, 0, 0x4C, 0x52, 0x40, 0x1C, 0x44,
            0xF4, 0x17, 0x05, 0x40, 0x72, 0x07, 0, 0x50, 0xC3, 0, 0, 0x64, 0, 0, 0, 0xF6, 0xFF,
            0x78, 0x69, 0x21, 0xA3,
        ],
    }
}

#[test]
fn undeclared_domain_stays_unknown_until_explicitly_configured() {
    let publisher = CotPublisher::new();
    for normalizer in [MavlinkNormalizer::new(), MavlinkNormalizer::default()] {
        let envelope = normalizer.normalize(&golden()).unwrap();
        let ComObject::PlatformState(ps) = &envelope.observation else {
            panic!("expected platform state");
        };
        assert_eq!(ps.platform_domain, PlatformDomain::Unknown);
        let xml = String::from_utf8(publisher.publish(&envelope).unwrap()).unwrap();
        assert!(xml.contains("type=\"a-u-X\""), "{xml}");
    }
}

#[test]
fn invalid_wire_positions_return_a_source_scoped_mark() {
    for (lat, lon, alt) in [
        (0_i32, 0_i32, 0_i32),
        (900_000_001, 1, 0),
        (1, -1_800_000_001, 0),
        (1, 1, 100_000_001),
        (1, 1, -12_000_001),
    ] {
        let mut raw = golden();
        raw.payload[14..18].copy_from_slice(&lat.to_le_bytes());
        raw.payload[18..22].copy_from_slice(&lon.to_le_bytes());
        raw.payload[22..26].copy_from_slice(&alt.to_le_bytes());
        let error = MavlinkNormalizer::new().normalize(&raw).unwrap_err();
        assert_eq!(error.source_id, raw.source_id);
        assert_eq!(error.mark.status, MarkStatus::Invalid);
        assert_eq!(error.mark.reason_code, "invalid-position");
    }
}

#[test]
fn ground_domain_is_sealed_and_rendered_without_relabeling_source_data() {
    let air = MavlinkNormalizer::with_domain(PlatformDomain::Air)
        .normalize(&golden())
        .unwrap();
    let ground = MavlinkNormalizer::with_platform_domain(PlatformDomain::Ground)
        .normalize(&golden())
        .unwrap();
    let ComObject::PlatformState(ps) = &ground.observation else {
        panic!("expected platform state");
    };
    assert_eq!(ps.platform_domain, PlatformDomain::Ground);
    assert_eq!(
        ps.platform_id, "uav-01/sys1",
        "source labels do not select the domain"
    );
    assert_eq!(verify_digest(&ground).status, MarkStatus::Ok);
    assert_ne!(ground.content_digest, air.content_digest);
    assert_eq!(ground.claim, air.claim);
    let xml = String::from_utf8(CotPublisher::new().publish(&ground).unwrap()).unwrap();
    assert!(xml.contains("type=\"a-u-G\""));
    assert!(xml.contains("lat=\"47.397742\""));
    let mut tampered = ground;
    let ComObject::PlatformState(ps) = &mut tampered.observation else {
        unreachable!()
    };
    ps.platform_domain = PlatformDomain::Air;
    assert_eq!(verify_digest(&tampered).status, MarkStatus::Invalid);
}
