//! Marine observations retain the reported coordinates, quantity definitions and quality flags.

use crate::Timestamps;

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
#[repr(u8)]
pub enum VerticalDatum {
    Wgs84Ellipsoid = 0,
    MeanSeaLevel = 1,
    SeaSurface = 2,
    Seafloor = 3,
    #[default]
    Unknown = 4,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MarineLocation {
    pub lat_deg: Option<f64>,
    pub lon_deg: Option<f64>,
    pub depth_m: Option<f64>,
    pub pressure_dbar: Option<f64>,
    pub vertical_datum: VerticalDatum,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
#[repr(u8)]
pub enum ObservationKind {
    Observed = 0,
    Estimated = 1,
    Forecast = 2,
    #[default]
    Unknown = 3,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum QuantityProvenance {
    Measured,
    Derived { formula_id: String },
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum OceanQuantity {
    InSituTemperatureDegC = 0,
    ConservativeTemperatureDegC = 1,
    PracticalSalinityPsu = 2,
    AbsoluteSalinityGPerKg = 3,
    TotalPressureDbar = 4,
    SeaPressureDbar = 5,
    ConductivitySPerM = 6,
    ConductivityMsPerCm = 7,
    SoundSpeedMPerS = 8,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum QualityFlag {
    Good = 0,
    ProbablyGood = 1,
    ProbablyBad = 2,
    Bad = 3,
    Changed = 4,
    Interpolated = 5,
    Missing = 6,
    NotEvaluated = 7,
}

#[derive(Debug, Clone, PartialEq)]
pub struct OceanMeasurement {
    pub quantity: OceanQuantity,
    pub value: Option<f64>,
    pub provenance: QuantityProvenance,
    pub qc: QualityFlag,
    pub qc_reason: Option<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ProfileLevel {
    pub depth_m: Option<f64>,
    pub pressure_dbar: Option<f64>,
    pub measurements: Vec<OceanMeasurement>,
    pub level_qc: QualityFlag,
    pub qc_reason_codes: Vec<String>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct VerticalProfile {
    pub profile_id: String,
    pub platform_id: String,
    pub location: MarineLocation,
    pub kind: ObservationKind,
    pub timestamps: Timestamps,
    pub levels: Vec<ProfileLevel>,
}
