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
