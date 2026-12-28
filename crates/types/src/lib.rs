//! Musubi — the Common Object Model subset and the MARK envelope.
//!
//! Pure data. Nothing in this crate carries a method, so no value defined here can act on
//! anything: a normalizer fills the fields and a reader consumes them. That is a property of
//! the crate rather than a convention, and the conformance harness checks it by scanning for
//! public functions that are not on a reviewed list.
//!
//! - [`com`] the observation types: timestamps, position, platform domain and state, track,
//!   payload feed, health, and the host-state observation and the values it carries.
//! - [`mark`] the MARK envelope: the integrity and quality metadata this node attaches.
//! - [`evidence`] the claim, the object enumeration and the Evidence envelope.

pub mod com;
pub mod evidence;
pub mod mark;
pub mod ocean;

pub use com::{
    Health, HostStateCounter, HostStateHost, HostStateLoad, HostStateMemory,
    HostStateNetworkInterface, HostStateObservation, HostStateOsIdentity, PayloadFeed,
    PlatformDomain, PlatformState, Position, Timestamps, Track,
};
pub use evidence::{Claim, ComObject, ConfidenceBasis, EvidenceEnvelope};
pub use mark::{Mark, MarkStatus};
pub use ocean::{
    MarineLocation, ObservationKind, OceanMeasurement, OceanQuantity, ProfileLevel, QualityFlag,
    QuantityProvenance, VerticalDatum, VerticalProfile,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SpaceAndEmbodiedClockBasis {
    TaiAtomic = 0,
    SpacecraftElapsedCcsds = 1,
    GroundCorrelatedUtc = 2,
}
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum RadiometricBasis {
    Raw = 0,
    Calibrated = 1,
    VendorAutocorrected = 2,
    NotApplicable = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SensorModality {
    OpticalRgb = 0,
    ThermalLwirRadiometric = 1,
    ThermalLwirNormalized = 2,
    AcousticSonar = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum NucState {
    NotApplicable = 0,
    Idle = 1,
    InProgress = 2,
    Unknown = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum ObservabilityDisposition {
    CandidateObserved = 0,
    /// Zero detections in a verified region never establish target absence.
    NoCandidateInObservableRegion = 1,
    /// Withhold a conclusion, including when conditions preclude detection.
    Abstain = 2,
}

/// Sensor evidence and the detector contract for one sampling instant.
#[derive(Debug, Clone, PartialEq)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "The contract requirements and physical impairments vary independently"
)]
pub struct ObservabilityAssessment {
    pub subject_id: String,
    pub sensor_id: String,
    pub modality: SensorModality,
    /// Input modality required by the downstream pipeline.
    pub pipeline_modality: SensorModality,
    pub radiometric_basis: RadiometricBasis,
    pub requires_quantitative_temperature: bool,
    pub nuc_state: NucState,
    pub sof_monotonic_ns: Option<u64>,
    pub time_coupled: bool,
    pub calibration_id: Option<String>,
    pub threshold_calibration_id: Option<String>,
    pub slant_range_m: Option<f64>,
    /// Calibrated radians per effective pixel after cropping and resampling.
    pub effective_ifov_rad: Option<f64>,
    /// Extent after incidence angle and partial occlusion.
    pub projected_target_extent_m: Option<f64>,
    pub min_detectable_extent_px: Option<f64>,
    pub observed_snr_db: Option<f64>,
    pub min_detectable_snr_db: Option<f64>,
    pub thermal_contrast_collapsed: bool,
    pub window_fouling_or_wetting: bool,
    pub self_occluded: bool,
    pub candidate_count: u32,
    pub disposition: ObservabilityDisposition,
}

/// Spatial interpretation of a separately sealed observation.
#[derive(Debug, Clone, PartialEq, Eq)]
#[expect(
    clippy::struct_excessive_bools,
    reason = "The four independently sealed flags can occur in any combination"
)]
pub struct EmbodiedObservation {
    pub observation_digest: [u8; 32],
    pub subject_id: String,
    pub source_frame: String,
    pub root_frame: String,
    pub sampling_window_us: (i64, i64),
    pub configuration_digest: [u8; 32],
    pub joint_samples_digest: Option<[u8; 32]>,
    pub calibration_digest: Option<[u8; 32]>,
    pub clock_basis: SpaceAndEmbodiedClockBasis,
    pub correlation_digest: Option<[u8; 32]>,
    pub clock_skew_us: Option<i64>,
    pub max_skew_us: u64,
    pub radiometric_basis: RadiometricBasis,
    pub joints_required: bool,
    pub joint_sample_us: Option<i64>,
    pub frame_chain_complete: bool,
    pub self_occluded: bool,
    pub saa_seu_suspect: bool,
}

/// Trust state of the time reference for one monotonic clock.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum ClockSyncStatus {
    Synchronized = 0,
    /// The clock has not synchronized, for example after a cold boot.
    Unsynchronized = 1,
    /// The reference was disconnected because its integrity is suspect.
    ReferenceCut = 2,
}

/// Correlation between a boot-local monotonic clock and an optional UTC reference.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ClockAnchor {
    pub clock_id: String,
    pub boot_epoch: u64,
    pub status: ClockSyncStatus,
    pub monotonic_ref_ns: u64,
    pub correlated_utc_ref_ns: Option<i128>,
    /// Uncertainty at the reference instant, before drift is added.
    pub base_uncertainty_ns: u64,
    /// Upper bound on clock drift in parts per billion.
    pub drift_ppb: u64,
    /// Inclusive monotonic interval in which the correlation applies.
    pub valid_window_monotonic_ns: (u64, u64),
}

/// An observation retains its monotonic reading even when UTC is unavailable.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct AnchoredInstant {
    pub anchor: ClockAnchor,
    pub observed_monotonic_ns: u64,
}

/// Relative order established by local readings or disjoint UTC intervals.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum CausalOrdering {
    Before = 0,
    After = 1,
    /// The available evidence cannot establish strict order.
    OrderUnknown = 2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum BaselineSourceKind {
    PreEventDem = 0,
    PreEventOrtho = 1,
    VectorRoadMap = 2,
    NavigationalChart = 3,
    PriorSurvey = 4,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BaselineRef {
    pub baseline_id: String,
    pub source_kind: BaselineSourceKind,
    pub edition: String,
    pub captured_at_ms: Option<i64>,
    pub sha256_digest: [u8; 32],
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SpatialRegionKind {
    AreaCell = 0,
    LinearCorridor = 1,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SpatialDiffDisposition {
    ChangeOrObstructionCandidate = 0,
    NoChangeCandidateInFullyObservedRegion = 1,
    Abstain = 2,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SpatialDiffAssessment {
    pub region_id: String,
    pub region_kind: SpatialRegionKind,
    pub baseline: BaselineRef,
    pub observability: ObservabilityAssessment,
    pub observed_coverage_permille: u16,
    pub shadow_or_seasonal_ambiguity: bool,
    pub baseline_staleness_suspected: bool,
    pub change_candidate_count: u32,
    pub disposition: SpatialDiffDisposition,
}
