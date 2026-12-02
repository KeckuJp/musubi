#![forbid(unsafe_code)]
use crate::protocol::{hex, invalid};
use musubi_core::{
    normalize_vertical_profile, ocean_summary::decode_vertical_profile_summary, seal_digest,
};
use musubi_types::{
    ComObject, EvidenceEnvelope, MarineLocation, MarkStatus, ObservationKind, OceanMeasurement,
    OceanQuantity, ProfileLevel, QualityFlag, QuantityProvenance, Timestamps, VerticalDatum,
    VerticalProfile,
};
use serde::{Deserialize, Serialize};
use std::io;

macro_rules! remote_enum {
    ($wire:ident, $name:literal, $($variant:ident),+) => {
        #[derive(Serialize, Deserialize)]
        #[serde(remote = $name, rename_all = "snake_case")]
        enum $wire { $($variant),+ }
    };
}
remote_enum!(
    Kind,
    "ObservationKind",
    Observed,
    Estimated,
    Forecast,
    Unknown
);
remote_enum!(
    Datum,
    "VerticalDatum",
    Wgs84Ellipsoid,
    MeanSeaLevel,
    SeaSurface,
    Seafloor,
    Unknown
);
remote_enum!(
    Quality,
    "QualityFlag",
    Good,
    ProbablyGood,
    ProbablyBad,
    Bad,
    Changed,
    Interpolated,
    Missing,
    NotEvaluated
);

#[derive(Serialize, Deserialize)]
#[serde(remote = "OceanQuantity", rename_all = "snake_case")]
enum Quantity {
    InSituTemperatureDegC,
    ConservativeTemperatureDegC,
    PracticalSalinityPsu,
    AbsoluteSalinityGPerKg,
    TotalPressureDbar,
    SeaPressureDbar,
    #[serde(rename = "conductivity_s_m", alias = "conductivity_s_per_m")]
    ConductivitySPerM,
    ConductivityMsPerCm,
    #[serde(alias = "sound_speed_m_s")]
    SoundSpeedMPerS,
}

#[derive(Serialize, Deserialize)]
#[serde(
    remote = "QuantityProvenance",
    rename_all = "snake_case",
    deny_unknown_fields
)]
enum Provenance {
    Measured,
    Derived { formula_id: String },
}

// Saved CSV profiles use the tagged enum. The NetCDF projection also permits
// the formula object directly. Both identify the same core derived quantity.
fn decode_provenance<'de, D: serde::Deserializer<'de>>(
    d: D,
) -> Result<QuantityProvenance, D::Error> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct Formula {
        formula_id: String,
    }
    #[derive(Deserialize)]
    #[serde(untagged)]
    enum Input {
        Tagged(#[serde(with = "Provenance")] QuantityProvenance),
        Formula(Formula),
    }
    Ok(match Input::deserialize(d)? {
        Input::Tagged(value) => value,
        Input::Formula(Formula { formula_id }) => QuantityProvenance::Derived { formula_id },
    })
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "Timestamps", deny_unknown_fields)]
struct Times {
    observed_at: Option<i64>,
    received_at: i64,
    time_confidence: f32,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "MarineLocation", deny_unknown_fields)]
struct Location {
    lat_deg: Option<f64>,
    lon_deg: Option<f64>,
    depth_m: Option<f64>,
    pressure_dbar: Option<f64>,
    #[serde(with = "Datum")]
    vertical_datum: VerticalDatum,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "OceanMeasurement", deny_unknown_fields)]
struct Measurement {
    #[serde(with = "Quantity")]
    quantity: OceanQuantity,
    value: Option<f64>,
    #[serde(
        serialize_with = "Provenance::serialize",
        deserialize_with = "decode_provenance"
    )]
    provenance: QuantityProvenance,
    #[serde(with = "Quality")]
    qc: QualityFlag,
    qc_reason: Option<String>,
}

// Serde remote derives apply to individual elements, including inside these vectors.
macro_rules! remote_list {
    ($module:ident, $item:ident, $wire:literal) => {
        mod $module {
            use super::*;
            pub(super) fn serialize<S: serde::Serializer>(
                items: &[$item],
                s: S,
            ) -> Result<S::Ok, S::Error> {
                #[derive(Serialize)]
                struct Ref<'a>(#[serde(with = $wire)] &'a $item);
                s.collect_seq(items.iter().map(Ref))
            }
            pub(super) fn deserialize<'de, D: serde::Deserializer<'de>>(
                d: D,
            ) -> Result<Vec<$item>, D::Error> {
                #[derive(Deserialize)]
                struct Owned(#[serde(with = $wire)] $item);
                Ok(Vec::<Owned>::deserialize(d)?
                    .into_iter()
                    .map(|item| item.0)
                    .collect())
            }
        }
    };
}
remote_list!(measurements, OceanMeasurement, "Measurement");
remote_list!(levels, ProfileLevel, "LevelWire");

#[derive(Serialize, Deserialize)]
#[serde(remote = "ProfileLevel", deny_unknown_fields)]
struct LevelWire {
    depth_m: Option<f64>,
    pressure_dbar: Option<f64>,
    #[serde(with = "measurements")]
    measurements: Vec<OceanMeasurement>,
    #[serde(with = "Quality")]
    level_qc: QualityFlag,
    qc_reason_codes: Vec<String>,
}

#[derive(Serialize, Deserialize)]
#[serde(remote = "VerticalProfile", deny_unknown_fields)]
pub struct ProfileWire {
    profile_id: String,
    platform_id: String,
    #[serde(with = "Location")]
    location: MarineLocation,
    #[serde(with = "Kind")]
    kind: ObservationKind,
    #[serde(with = "Times")]
    timestamps: Timestamps,
    #[serde(with = "levels")]
    levels: Vec<ProfileLevel>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ProfileObservation {
    #[serde(with = "ProfileWire")]
    pub vertical_profile: VerticalProfile,
    pub source: String,
    pub confidence: f32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub summary_hex: Option<String>,
}

impl ProfileObservation {
    pub fn normalize(&self) -> io::Result<EvidenceEnvelope> {
        if self.source.trim().is_empty() || !(0.0..=1.0).contains(&self.confidence) {
            return Err(invalid("invalid profile source or confidence"));
        }
        if let Some(frame) = &self.summary_hex {
            let (_, mut core) = Self::decode(
                frame,
                self.source.clone(),
                self.vertical_profile.timestamps.received_at,
            )?;
            core.observation = ComObject::VerticalProfile(Box::new(self.vertical_profile.clone()));
            core.claim.confidence = self.confidence;
            if musubi_core::verify_digest(&core).status != MarkStatus::Ok {
                return Err(invalid("summary reconstruction mismatch"));
            }
            return Ok(core);
        }
        let core = normalize_vertical_profile(
            self.vertical_profile.clone(),
            self.source.clone(),
            self.confidence,
            None,
            vec![format!("source:{}", self.source)],
        );
        if core.claim.mark.status == MarkStatus::Invalid {
            return Err(invalid(core.claim.mark.reason_code));
        }
        Ok(seal_digest(core))
    }

    pub fn decode(
        frame: &str,
        source: String,
        received: i64,
    ) -> io::Result<(Self, EvidenceEnvelope)> {
        if frame.len() != 336 || source.trim().is_empty() {
            return Err(invalid("expected 168-byte summary and nonempty source"));
        }
        let bytes = decode_hex(frame)?;
        let core = decode_vertical_profile_summary(&bytes, received, source.clone())
            .map_err(|e| invalid(format!("invalid profile summary: {e:?}")))?;
        let ComObject::VerticalProfile(profile) = &core.observation else {
            return Err(invalid("expected vertical profile"));
        };
        Ok((
            Self {
                vertical_profile: (**profile).clone(),
                source,
                confidence: core.claim.confidence,
                summary_hex: Some(hex(&bytes)),
            },
            core,
        ))
    }
}

pub fn decode_hex(value: &str) -> io::Result<Vec<u8>> {
    if !value.len().is_multiple_of(2) || !value.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err(invalid("invalid hex encoding"));
    }
    (0..value.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(&value[i..i + 2], 16).map_err(invalid))
        .collect()
}
