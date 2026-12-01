//! MSOP v1, 168 bytes, little endian.
//!
//! Bytes 0..8 are magic, version, datum/kind,
//! presence mask (time, latitude, longitude), and retained level count. Next come
//! two 8-byte identifier hashes, the 16-byte original seal prefix, epoch seconds,
//! and two i32 microdegree coordinates. Twelve 9-byte slots follow, then CRC-32/ISO-HDLC.
//! Unused slots are zero. Slot byte 8 holds level QC in bits 0..2 and absent depth
//! in bit 3. Quantities outside the grid are rejected rather than saturated.
#![forbid(unsafe_code)]

use crate::{normalize_vertical_profile, seal_digest, verify_digest};
use musubi_types::{
    ComObject, EvidenceEnvelope, MarineLocation, MarkStatus, ObservationKind, OceanMeasurement,
    OceanQuantity, ProfileLevel, QualityFlag, QuantityProvenance, Timestamps, VerticalDatum,
    VerticalProfile,
};
use sha2::{Digest, Sha256};

const SLOTS: usize = 12;
const HEADER: usize = 56;
const SLOT: usize = 9;
const BODY: usize = HEADER + SLOT * SLOTS;
const SIZE: usize = BODY + 4;
const FORMULA: &str = "musubi-ocean-summary-v1";
const QUANTITIES: [OceanQuantity; 3] = [
    OceanQuantity::InSituTemperatureDegC,
    OceanQuantity::PracticalSalinityPsu,
    OceanQuantity::SoundSpeedMPerS,
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OceanSummaryError {
    NotVerticalProfile,
    MissingDigest,
    InvalidDigest,
    EmptyProfile,
    OutOfRange,
    DuplicateQuantity,
    Length,
    Integrity,
    Magic,
    Version,
    InvalidEncoding,
}

fn crc32(bytes: &[u8]) -> u32 {
    let mut crc = u32::MAX;
    for &byte in bytes {
        crc ^= u32::from(byte);
        for _ in 0..8 {
            crc = (crc >> 1) ^ (0xedb8_8320 & 0u32.wrapping_sub(crc & 1));
        }
    }
    !crc
}

#[allow(clippy::cast_possible_truncation)]
fn grid(value: f64, offset: f64, scale: f64, min: i32, max: i32) -> Result<i32, OceanSummaryError> {
    if !(offset + f64::from(min) / scale..=offset + f64::from(max) / scale).contains(&value) {
        return Err(OceanSummaryError::OutOfRange);
    }
    Ok(((value - offset) * scale).round() as i32)
}

fn append_level(buf: &mut Vec<u8>, level: &ProfileLevel) -> Result<(), OceanSummaryError> {
    let depth = grid(level.depth_m.unwrap_or_default(), 0., 10., 0, 65535)?;
    buf.extend_from_slice(
        &u16::try_from(depth)
            .map_err(|_| OceanSummaryError::OutOfRange)?
            .to_le_bytes(),
    );
    for quantity in QUANTITIES {
        let mut matches = level.measurements.iter().filter(|m| m.quantity == quantity);
        let value = matches.next().and_then(|m| m.value);
        if matches.next().is_some() {
            return Err(OceanSummaryError::DuplicateQuantity);
        }
        let word = match (quantity, value) {
            (OceanQuantity::InSituTemperatureDegC, Some(v)) => {
                i16::try_from(grid(v, 0., 100., -32767, 32767)?).map(i16::to_le_bytes)
            }
            (OceanQuantity::InSituTemperatureDegC, None) => Ok(i16::MIN.to_le_bytes()),
            (_, None) => Ok(u16::MAX.to_le_bytes()),
            (OceanQuantity::SoundSpeedMPerS, Some(v)) => {
                u16::try_from(grid(v, 1400., 10., 0, 65534)?).map(u16::to_le_bytes)
            }
            (_, Some(v)) => u16::try_from(grid(v, 0., 100., 0, 65534)?).map(u16::to_le_bytes),
        }
        .map_err(|_| OceanSummaryError::OutOfRange)?;
        buf.extend_from_slice(&word);
    }
    buf.push(level.level_qc as u8 | (u8::from(level.depth_m.is_none()) << 3));
    Ok(())
}

/// Select equally spaced input indices, including both endpoints.
/// # Errors
/// Rejects wrong observation types, missing or stale seals, and unrepresentable fields.
pub fn encode_vertical_profile_summary(
    envelope: &EvidenceEnvelope,
) -> Result<Vec<u8>, OceanSummaryError> {
    let ComObject::VerticalProfile(p) = &envelope.observation else {
        return Err(OceanSummaryError::NotVerticalProfile);
    };
    let digest = envelope
        .content_digest
        .ok_or(OceanSummaryError::MissingDigest)?;
    if verify_digest(envelope).status != MarkStatus::Ok {
        return Err(OceanSummaryError::InvalidDigest);
    }
    let count = p.levels.len().min(SLOTS);
    if count == 0 {
        return Err(OceanSummaryError::EmptyProfile);
    }
    let loc = &p.location;
    let time = p.timestamps.observed_at;
    let seconds = time.unwrap_or_default().div_euclid(1_000_000);
    seconds
        .checked_mul(1_000_000)
        .ok_or(OceanSummaryError::OutOfRange)?;
    let mut buf = Vec::with_capacity(SIZE);
    buf.extend_from_slice(b"MSOP");
    buf.extend_from_slice(&[
        1,
        loc.vertical_datum as u8 | ((p.kind as u8) << 3),
        u8::from(time.is_some())
            | (u8::from(loc.lat_deg.is_some()) << 1)
            | (u8::from(loc.lon_deg.is_some()) << 2),
        u8::try_from(count).map_err(|_| OceanSummaryError::OutOfRange)?,
    ]);
    for id in [&p.profile_id, &p.platform_id] {
        buf.extend_from_slice(&Sha256::digest(id.as_bytes())[..8]);
    }
    buf.extend_from_slice(&digest[..16]);
    buf.extend_from_slice(&seconds.to_le_bytes());
    for (coord, limit) in [(loc.lat_deg, 90_000_000), (loc.lon_deg, 180_000_000)] {
        buf.extend_from_slice(
            &grid(coord.unwrap_or_default(), 0., 1_000_000., -limit, limit)?.to_le_bytes(),
        );
    }
    for i in 0..count {
        let index = if count == 1 {
            0
        } else {
            i * (p.levels.len() - 1) / (count - 1)
        };
        append_level(&mut buf, &p.levels[index])?;
    }
    buf.resize(BODY, 0);
    buf.extend_from_slice(&crc32(&buf).to_le_bytes());
    Ok(buf)
}

fn field<const N: usize>(bytes: &[u8], at: usize) -> [u8; N] {
    let mut result = [0; N];
    result.copy_from_slice(&bytes[at..at + N]);
    result
}

fn prefix(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    bytes
        .iter()
        .flat_map(|b| [HEX[usize::from(b >> 4)], HEX[usize::from(b & 15)]])
        .map(char::from)
        .collect()
}

fn restore_level(slot: &[u8]) -> Result<ProfileLevel, OceanSummaryError> {
    use QualityFlag::{
        Bad, Changed, Good, Interpolated, Missing, NotEvaluated, ProbablyBad, ProbablyGood,
    };
    let raw_depth = u16::from_le_bytes(field(slot, 0));
    let qc = slot[8];
    if qc > 15 || (qc & 8 != 0 && raw_depth != 0) {
        return Err(OceanSummaryError::InvalidEncoding);
    }
    let level_qc = [
        Good,
        ProbablyGood,
        ProbablyBad,
        Bad,
        Changed,
        Interpolated,
        Missing,
        NotEvaluated,
    ][usize::from(qc & 7)];
    let t = i16::from_le_bytes(field(slot, 2));
    let s = u16::from_le_bytes(field(slot, 4));
    let c = u16::from_le_bytes(field(slot, 6));
    let values = [
        (t != i16::MIN).then_some(f64::from(t) / 100.),
        (s != u16::MAX).then_some(f64::from(s) / 100.),
        (c != u16::MAX).then_some(1400. + f64::from(c) / 10.),
    ];
    let measurements = QUANTITIES
        .into_iter()
        .zip(values)
        .map(|(quantity, value)| OceanMeasurement {
            quantity,
            value,
            provenance: QuantityProvenance::Derived {
                formula_id: FORMULA.into(),
            },
            qc: if value.is_some() {
                NotEvaluated
            } else {
                Missing
            },
            qc_reason: None,
        })
        .collect();
    Ok(ProfileLevel {
        depth_m: (qc & 8 == 0).then_some(f64::from(raw_depth) / 10.),
        pressure_dbar: None,
        measurements,
        level_qc,
        qc_reason_codes: vec![],
    })
}

/// Restore a separately sealed, estimated observation with explicit reconstruction provenance.
/// # Errors
/// Rejects incorrect lengths, damaged frames, unsupported headers and noncanonical slots.
pub fn decode_vertical_profile_summary(
    bytes: &[u8],
    received_at_ms: i64,
    claim_id: String,
) -> Result<EvidenceEnvelope, OceanSummaryError> {
    use VerticalDatum::{MeanSeaLevel, SeaSurface, Seafloor, Unknown, Wgs84Ellipsoid};
    if bytes.len() != SIZE {
        return Err(OceanSummaryError::Length);
    }
    if crc32(&bytes[..BODY]).to_le_bytes() != bytes[BODY..] {
        return Err(OceanSummaryError::Integrity);
    }
    if &bytes[..4] != b"MSOP" {
        return Err(OceanSummaryError::Magic);
    }
    if bytes[4] != 1 {
        return Err(OceanSummaryError::Version);
    }
    let flags = bytes[5];
    let presence = bytes[6];
    let count = usize::from(bytes[7]);
    if flags >= 32
        || presence >= 8
        || !(1..=SLOTS).contains(&count)
        || bytes[HEADER + count * SLOT..BODY].iter().any(|&b| b != 0)
    {
        return Err(OceanSummaryError::InvalidEncoding);
    }
    let vertical_datum = *[Wgs84Ellipsoid, MeanSeaLevel, SeaSurface, Seafloor, Unknown]
        .get(usize::from(flags & 7))
        .ok_or(OceanSummaryError::InvalidEncoding)?;
    let seconds = i64::from_le_bytes(field(bytes, 40));
    if presence & 1 == 0 && seconds != 0 {
        return Err(OceanSummaryError::InvalidEncoding);
    }
    let coord = |at, bit, limit| {
        let v = i32::from_le_bytes(field(bytes, at));
        if (presence & bit == 0 && v != 0) || v.unsigned_abs() > limit {
            return Err(OceanSummaryError::InvalidEncoding);
        }
        Ok((presence & bit != 0).then_some(f64::from(v) / 1_000_000.))
    };
    let profile = VerticalProfile {
        profile_id: format!("sha256-prefix:{}", prefix(&bytes[8..16])),
        platform_id: format!("sha256-prefix:{}", prefix(&bytes[16..24])),
        kind: ObservationKind::Estimated,
        location: MarineLocation {
            vertical_datum,
            lat_deg: coord(48, 2, 90_000_000)?,
            lon_deg: coord(52, 4, 180_000_000)?,
            depth_m: None,
            pressure_dbar: None,
        },
        timestamps: Timestamps {
            received_at: received_at_ms,
            observed_at: (presence & 1 != 0).then_some(
                seconds
                    .checked_mul(1_000_000)
                    .ok_or(OceanSummaryError::InvalidEncoding)?,
            ),
            time_confidence: 0.,
        },
        levels: bytes[HEADER..HEADER + count * SLOT]
            .chunks_exact(SLOT)
            .map(restore_level)
            .collect::<Result<_, _>>()?,
    };
    let mut envelope = normalize_vertical_profile(
        profile,
        claim_id,
        0.,
        None,
        vec![format!(
            "original-content-digest-prefix:{}",
            prefix(&bytes[24..40])
        )],
    );
    envelope.claim.mark.status = MarkStatus::Degraded;
    envelope.claim.mark.reason_code = "summary-reconstructed".into();
    Ok(seal_digest(envelope))
}

#[cfg(test)]
#[allow(clippy::unwrap_used, clippy::float_cmp)]
mod tests {
    use super::*;

    fn measured(quantity: OceanQuantity, value: f64) -> OceanMeasurement {
        OceanMeasurement {
            quantity,
            value: Some(value),
            provenance: QuantityProvenance::Measured,
            qc: QualityFlag::Good,
            qc_reason: None,
        }
    }

    fn profile(n: u16) -> VerticalProfile {
        VerticalProfile {
            profile_id: "cast".into(),
            platform_id: "float".into(),
            kind: ObservationKind::Observed,
            location: MarineLocation {
                vertical_datum: VerticalDatum::SeaSurface,
                lat_deg: None,
                lon_deg: Some(-71.123_456_4),
                depth_m: None,
                pressure_dbar: None,
            },
            timestamps: Timestamps {
                observed_at: Some(-1),
                received_at: 99,
                time_confidence: 0.8,
            },
            levels: (0..n)
                .map(|i| ProfileLevel {
                    depth_m: Some(f64::from(i) + 0.346),
                    pressure_dbar: None,
                    measurements: vec![
                        measured(QUANTITIES[0], -1.237),
                        measured(QUANTITIES[1], 34.678),
                        measured(QUANTITIES[2], 1490.456),
                    ],
                    level_qc: QualityFlag::ProbablyBad,
                    qc_reason_codes: vec![],
                })
                .collect(),
        }
    }

    fn sealed(p: VerticalProfile) -> EvidenceEnvelope {
        seal_digest(normalize_vertical_profile(
            p,
            "input".into(),
            0.8,
            None,
            vec![],
        ))
    }

    #[test]
    fn size_selection_and_quantization() {
        for n in [1, 8, 12, 50, 100] {
            let p = profile(n);
            let env = sealed(p.clone());
            let bytes = encode_vertical_profile_summary(&env).unwrap();
            assert_eq!(bytes.len(), 168);
            assert_eq!(encode_vertical_profile_summary(&env).unwrap(), bytes);
            let result = decode_vertical_profile_summary(&bytes, 42, "new".into()).unwrap();
            assert_eq!(result.claim.mark.status, MarkStatus::Degraded);
            assert_eq!(result.claim.mark.reason_code, "summary-reconstructed");
            assert_eq!(
                result.claim.mark.provenance,
                [format!(
                    "original-content-digest-prefix:{}",
                    prefix(&env.content_digest.unwrap()[..16])
                )]
            );
            assert_eq!(verify_digest(&result).status, MarkStatus::Ok);
            let ComObject::VerticalProfile(q) = result.observation else {
                panic!()
            };
            assert_eq!(q.kind, ObservationKind::Estimated);
            assert_eq!(q.location.vertical_datum, p.location.vertical_datum);
            assert_eq!(q.location.lat_deg, None);
            assert_eq!(q.location.lon_deg, Some(-71.123_456));
            assert_eq!(q.timestamps.received_at, 42);
            assert_eq!(q.timestamps.observed_at, Some(-1_000_000));
            assert_eq!(q.levels.len(), p.levels.len().min(12));
            for (i, level) in q.levels.iter().enumerate() {
                let src = &p.levels[i * (p.levels.len() - 1) / (q.levels.len() - 1).max(1)];
                assert_eq!(src.level_qc, level.level_qc);
                assert!((src.depth_m.unwrap() - level.depth_m.unwrap()).abs() <= 0.1);
                for ((m, original), tol) in level
                    .measurements
                    .iter()
                    .zip(&src.measurements)
                    .zip([0.01, 0.01, 0.1])
                {
                    assert_eq!(m.quantity, original.quantity);
                    assert!((m.value.unwrap() - original.value.unwrap()).abs() <= tol);
                    assert_eq!(
                        m.provenance,
                        QuantityProvenance::Derived {
                            formula_id: FORMULA.into()
                        }
                    );
                }
            }
        }
    }

    #[test]
    fn every_single_bit_corruption_fails_integrity() {
        let mut bytes = encode_vertical_profile_summary(&sealed(profile(8))).unwrap();
        for index in 0..bytes.len() {
            for bit in 0..8 {
                bytes[index] ^= 1 << bit;
                assert_eq!(
                    decode_vertical_profile_summary(&bytes, 0, String::new()),
                    Err(OceanSummaryError::Integrity)
                );
                bytes[index] ^= 1 << bit;
            }
        }
    }

    #[test]
    fn missing_and_grid_endpoints() {
        let mut p = profile(2);
        p.timestamps.observed_at = None;
        p.levels[0].depth_m = None;
        p.levels[0].measurements.clear();
        p.levels[1].depth_m = Some(6553.5);
        for (m, v) in p.levels[1]
            .measurements
            .iter_mut()
            .zip([-327.67, 655.34, 7953.4])
        {
            m.value = Some(v);
        }
        let bytes = encode_vertical_profile_summary(&sealed(p.clone())).unwrap();
        let result = decode_vertical_profile_summary(&bytes, 0, String::new()).unwrap();
        let ComObject::VerticalProfile(q) = result.observation else {
            panic!()
        };
        assert_eq!(q.timestamps.observed_at, None);
        assert_eq!(q.levels[0].depth_m, None);
        assert!(
            q.levels[0]
                .measurements
                .iter()
                .all(|m| m.value.is_none() && m.qc == QualityFlag::Missing)
        );
        assert_eq!(q.levels[1].depth_m, Some(6553.5));
        for (m, src) in q.levels[1]
            .measurements
            .iter()
            .zip(&p.levels[1].measurements)
        {
            assert_eq!(m.value, src.value);
        }
    }

    #[test]
    fn rejects_bad_seals_and_unrepresentable_values() {
        let mut env = sealed(profile(1));
        env.content_digest = None;
        assert_eq!(
            encode_vertical_profile_summary(&env),
            Err(OceanSummaryError::MissingDigest)
        );
        env.content_digest = Some([0; 32]);
        assert_eq!(
            encode_vertical_profile_summary(&env),
            Err(OceanSummaryError::InvalidDigest)
        );
        let mut p = profile(1);
        p.levels[0].measurements[2].value = Some(1399.9);
        assert_eq!(
            encode_vertical_profile_summary(&sealed(p)),
            Err(OceanSummaryError::OutOfRange)
        );
        assert_eq!(
            encode_vertical_profile_summary(&sealed(profile(0))),
            Err(OceanSummaryError::EmptyProfile)
        );
    }

    #[test]
    fn rejects_malformed_headers_and_slots_even_with_matching_crc() {
        let frame = encode_vertical_profile_summary(&sealed(profile(1))).unwrap();
        assert_eq!(
            decode_vertical_profile_summary(&frame[..BODY], 0, String::new()),
            Err(OceanSummaryError::Length)
        );
        for (at, v, error) in [
            (0, 0, OceanSummaryError::Magic),
            (4, 2, OceanSummaryError::Version),
            (5, 7, OceanSummaryError::InvalidEncoding),
            (6, 8, OceanSummaryError::InvalidEncoding),
            (7, 13, OceanSummaryError::InvalidEncoding),
            (HEADER + 8, 16, OceanSummaryError::InvalidEncoding),
            (HEADER + SLOT, 1, OceanSummaryError::InvalidEncoding),
        ] {
            let mut bytes = frame.clone();
            bytes[at] = v;
            let crc = crc32(&bytes[..BODY]);
            bytes[BODY..].copy_from_slice(&crc.to_le_bytes());
            assert_eq!(
                decode_vertical_profile_summary(&bytes, 0, String::new()),
                Err(error)
            );
        }
    }

    #[test]
    fn civil_csv_bridge_digest_matches_core_seal() {
        // Same two rows and declared metadata as civil_ctd_cast_sample.csv.
        let mut p = profile(2);
        p.timestamps = Timestamps {
            observed_at: None,
            received_at: 0,
            time_confidence: 0.,
        };
        p.location.lon_deg = None;
        for (level, i) in p.levels.iter_mut().zip([0., 1.]) {
            level.depth_m = Some(1. + i);
            level.pressure_dbar = Some(1. + i);
            level.level_qc = QualityFlag::Good;
            level.measurements = vec![
                measured(QUANTITIES[0], 12. - i),
                measured(QUANTITIES[1], 35.),
                measured(OceanQuantity::SeaPressureDbar, 1. + i),
                measured(OceanQuantity::ConductivitySPerM, 4.),
                measured(QUANTITIES[2], 1490. + i),
            ];
        }
        let mut env =
            normalize_vertical_profile(p, "cast".into(), 0., None, vec!["saved-csv:civil".into()]);
        env.claim.mark.status = MarkStatus::Ok;
        env.claim.mark.reason_code = "normalized".into();
        assert_eq!(
            prefix(&seal_digest(env).content_digest.unwrap()),
            "6bb666e8ffd7884fbe5a3952b7cab9bd636de89f84f87237972120e0bcf5ad14"
        );
    }
}
