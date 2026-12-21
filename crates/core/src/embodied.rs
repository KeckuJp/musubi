//! Versioned spatial claim. Raw measurement quality is independent.
use musubi_types::{
    EmbodiedObservation as Observation, Mark, MarkStatus, RadiometricBasis,
    SpaceAndEmbodiedClockBasis,
};
use sha2::{Digest, Sha256};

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

#[cfg(test)]
mod tests {
    use super::*;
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
