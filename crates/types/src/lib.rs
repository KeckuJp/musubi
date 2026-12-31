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

#![forbid(unsafe_code)]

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

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum OcclusionRemediationClass {
    Unspecified = 0,
    TransientSensorState = 1,
    RepositionSameModality = 2,
    CrossModalityOrSurfaceRequired = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum BarrierEvidenceBasis {
    Unspecified = 0,
    ElevationDeltaDsmDem = 1,
    SensorModalityClassifier = 2,
    AcousticPropagationShadow = 3,
    DeclaredMapMask = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum EvidenceOriginBasis {
    Measured = 0,
    Reported = 1,
    Inferred = 2,
    Simulated = 3,
    SyntheticFixture = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum ScaleBandVerdict {
    Observed = 0,
    Abstain = 1,
}

#[derive(Debug, Clone, PartialEq)]
pub struct TargetScaleBand {
    pub expected_target_extent_px: Option<f64>,

    pub band_id: String,
    pub characteristic_extent_mm: u32,
    pub min_required_pixels_permille: Option<u32>,
    pub min_snr_cb: Option<i32>,
    pub verdict: ScaleBandVerdict,
    pub remediation_class: OcclusionRemediationClass,
    pub reason_code: String,
}

#[derive(Debug, Clone, PartialEq)]
pub struct MultiScaleObservabilityRecord {
    pub thermal_polarity: Option<String>,
    pub scene_delta_k: Option<f64>,
    pub contrast_delta_k: Option<f64>,
    pub illumination_regime: Option<String>,
    pub illumination_basis: Option<String>,
    pub candidate_regions: Vec<CandidateRegionCoverage>,
    pub task_refs: Vec<String>,

    pub observation_id: String,
    pub subject_id: String,
    pub sensor_id: String,
    pub modality: SensorModality,
    pub origin_basis: EvidenceOriginBasis,
    pub barrier_basis: BarrierEvidenceBasis,
    pub validity_window_ms: Option<u64>,
    pub slant_range_m: Option<f64>,
    pub effective_ifov_rad: Option<f64>,
    pub incidence_cos_permille: Option<u16>,
    pub observed_snr_db: Option<f64>,
    pub nuc_state: NucState,
    pub self_occluded: bool,
    pub overhead_or_medium_barrier: bool,
    pub bands: Vec<TargetScaleBand>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum FieldResolutionKind {
    Rescued = 0,
    SelfEvacuated = 1,
    ShelteringInPlace = 2,
    NotFoundOnArrival = 3,
    HazardSecured = 4,
}

/// Append-only response associated with a finding in one episode.
#[derive(Debug, Clone, PartialEq)]
pub struct FieldResolutionRecord {
    pub resolution_id: String,
    pub finding_id: String,
    pub episode_id: String,
    pub outcome: FieldResolutionKind,
    pub resolved_at_utc_ms: i64,
    pub responder_role: String,
    pub on_scene_start_utc_ms: Option<i64>,
    pub on_scene_end_utc_ms: Option<i64>,
    pub on_scene_radius_m: Option<f64>,
    pub signature_hex: String,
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
    pub changed_area_m2: Option<f64>,
    pub residual_clear_span_m: Option<f64>,
    pub extent_sigma_m: Option<f64>,
    pub pose_offset_m: Option<f64>,
    pub pose_offset_deg: Option<f64>,
    pub overlap_permille: Option<u16>,
    pub previous_keyframe_id: Option<String>,
    pub initial_keyframe_id: Option<String>,
    pub task_refs: Vec<String>,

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

/// Reference for the recorded vertical coordinate. No conversion is implied.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum VerticalReferenceDatum {
    Unspecified = 0,
    Wgs84EllipsoidHae = 1,
    MslGeoid = 2,
    AglGround = 3,
    RelativeHome = 4,
    DepthBelowSurface = 5,
    PressureStandard = 6,
}

/// Model declared by the source of the signed separation at this position.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum GeoidModelKind {
    Unspecified = 0,
    Gsigeo2011Jgd2011 = 1,
    Egm96 = 2,
    Egm2008 = 3,
    DeclaredSeparation = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum NodeRoleKind {
    SmallUav = 0,
    TetheredUav = 1,
    StratosphericHaps = 2,
    GroundFixedRadio = 3,
    GroundMobileRadio = 4,
    SurfaceVessel = 5,
    SubsurfaceVehicle = 6,
    Spacecraft = 7,
    ReferenceStation = 8,
}

/// Optional interpretation of the unmodified altitude in a platform observation.
#[derive(Debug, Clone, PartialEq)]
pub struct VerticalPositionContext {
    pub node_role: NodeRoleKind,
    pub vertical_datum: VerticalReferenceDatum,
    pub geoid_model: GeoidModelKind,
    /// Ellipsoid height minus mean sea level height, in metres.
    pub geoid_separation_m: Option<f64>,
    pub horizontal_crs: String,
    pub mesh_layer_step_m: Option<f64>,
    pub mesh_base_msl_m: Option<f64>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct ResolvedMslMeshLayer {
    pub msl_alt_m: f64,
    pub layer_index: Option<i64>,
    pub conversion_provenance: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum KeyframeEvictionReason {
    SpoolQuotaExceeded = 0,
    RetentionTtlExpired = 1,
}

/// Capture geometry and reference to a separately stored artifact.
#[derive(Debug, Clone, PartialEq)]
pub struct SpatialKeyframeRecord {
    pub mount_angles_status: Option<String>,
    pub boot_epoch: Option<u64>,
    pub task_refs: Vec<String>,

    pub keyframe_id: String,
    pub subject_id: String,
    pub sensor_id: String,
    pub modality: SensorModality,
    pub sof_monotonic_ns: u64,
    pub captured_utc_ms: Option<i64>,
    pub clock_synced: bool,
    pub clock_max_error_ms: Option<u64>,
    pub lat_deg: f64,
    pub lon_deg: f64,
    pub alt_m: Option<f64>,
    pub vertical_datum: VerticalReferenceDatum,
    pub roll_deg: f64,
    pub pitch_deg: f64,
    pub yaw_deg: f64,
    pub mount_roll_deg: Option<f64>,
    pub mount_pitch_deg: Option<f64>,
    pub mount_yaw_deg: Option<f64>,
    pub hfov_deg: f64,
    pub vfov_deg: f64,
    pub pos_sigma_m: Option<f64>,
    pub alt_sigma_m: Option<f64>,
    pub att_sigma_deg: Option<f64>,
    pub artifact_sha256: [u8; 32],
    pub artifact_length_bytes: u64,
    pub handling_profile_id: Option<String>,
}

/// Loss in the artifact spool. An empty ID list conveys only aggregate loss.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct KeyframeEvictionRecord {
    pub spool_id: String,
    pub subject_id: String,
    pub sensor_id: String,
    pub evicted_ids: Vec<String>,
    pub evicted_count: u64,
    pub window_start_monotonic_ns: u64,
    pub window_end_monotonic_ns: u64,
    pub window_start_utc_ms: Option<i64>,
    pub window_end_utc_ms: Option<i64>,
    pub freed_bytes: u64,
    pub reason: KeyframeEvictionReason,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CandidateRegionCoverage {
    pub region_id: String,
    pub observed_fraction_permille: u16,
    pub verdict: String,
    pub reason_code: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SubsystemFaultKind {
    MagnetometerHeading = 0,
    GnssNavigation = 1,
    ImuAttitude = 2,
    PowerBattery = 3,
    PropulsionActuator = 4,
    CameraPayload = 5,
    ThermalShutter = 6,
    CommsLink = 7,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SubsystemFaultState {
    ActiveUnhealthy = 0,
    ResolvedRecovered = 1,
    UnmonitoredUnknown = 2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum FaultEvidenceBasis {
    FcSysStatus = 0,
    V4l2FrozenFrame = 1,
    V4l2FrameTimeout = 2,
    SensorSelfTest = 3,
    Unmonitored = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum EnvelopeVerdict {
    Inside = 0,
    ApproachingBoundary = 1,
    Breached = 2,
    Abstain = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum PlatformContactKind {
    InFlight = 0,
    OnGround = 1,
    Moving = 2,
    HaltedBraked = 3,
    Underway = 4,
    MooredOrStationkeeping = 5,
    SubmergedUnderway = 6,
    SurfacedOrBottomed = 7,
    Maneuvering = 8,
    SafeHoldAttitude = 9,
    Unknown = 10,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum ContactConfirmationBasis {
    FcExtendedSysState = 0,
    DisarmedZeroVelocity = 1,
    ModeAckOnlyUnconfirmed = 2,
    SensorContact = 3,
    Unmeasured = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum InterventionPhase {
    CommandAccepted = 0,
    MotionResponseObserved = 1,
    ExitedVolume = 2,
    TerminalRestConfirmed = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum DisturbanceKind {
    Wind = 0,
    Current = 1,
    NoneMeasured = 2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum SuppressionReason {
    UnchangedCoalesced = 0,
    OperatorAcknowledged = 1,
    StoreQuotaEvicted = 2,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SubsystemFaultInterval {
    pub fault_id: String,
    pub subsystem_kind: SubsystemFaultKind,
    pub fault_code: String,
    pub state: SubsystemFaultState,
    pub opened_at_us: u64,
    pub closed_at_us: Option<u64>,
    pub boot_epoch: Option<u64>,
    pub evidence_basis: FaultEvidenceBasis,
}

#[derive(Debug, Clone, PartialEq)]
pub struct OperatingEnvelopeAuditRecord {
    pub envelope_id: String,
    pub verdict: EnvelopeVerdict,
    pub horizontal_margin_m: Option<f64>,
    pub vertical_margin_m: Option<f64>,
    pub time_margin_ms: Option<i64>,
    pub vertical_datum: VerticalReferenceDatum,
    pub breach_opened_at_us: Option<u64>,
    pub breach_closed_at_us: Option<u64>,
    pub max_excursion_m: Option<f64>,
    pub reason_code: String,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PlatformContactStateRecord {
    pub contact_state: PlatformContactKind,
    pub confirmation_basis: ContactConfirmationBasis,
    pub intervention_phase: Option<InterventionPhase>,
    pub intervention_id: Option<String>,
    pub transition_at_us: Option<u64>,
    pub battery_remaining_pct: Option<u8>,
    pub battery_voltage_mv: Option<u32>,
}

#[derive(Debug, Clone, PartialEq)]
pub struct SpatialFieldObservationSummary {
    pub cell_or_segment_id: String,
    pub window_start_us: u64,
    pub window_end_us: u64,
    pub link_rssi_dbm: Option<f64>,
    pub link_delivery_permille: Option<u16>,
    pub comm_lost_at_us: Option<u64>,
    pub comm_restored_at_us: Option<u64>,
    pub battery_remaining_pct: Option<u8>,
    pub power_draw_w: Option<f64>,
    pub disturbance_speed_mps: Option<f64>,
    pub disturbance_heading_deg: Option<f64>,
    pub disturbance_kind: Option<DisturbanceKind>,
    pub estimated_remaining_endurance_s: Option<u64>,
    pub estimated_return_duration_s: Option<u64>,
    pub endurance_uncertainty_s: Option<u64>,
    pub estimation_basis: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct OutboundSuppressionSummary {
    pub record_kind: String,
    pub subject_or_region_id: String,
    pub suppressed_count: u64,
    pub window_start_us: u64,
    pub window_end_us: u64,
    pub reason: SuppressionReason,
}

/// Horizontal coordinates share a caller-declared local Cartesian frame in metres.
#[derive(Debug, Clone, PartialEq)]
pub enum EnvelopeShape {
    Point {
        center_m: [f64; 2],
        radius_m: f64,
    },
    Corridor {
        path_m: Vec<[f64; 2]>,
        half_width_m: f64,
    },
    Polygon {
        vertices_m: Vec<[f64; 2]>,
    },
}
#[derive(Debug, Clone, PartialEq)]
pub struct OperatingEnvelope4D {
    pub envelope_id: String,
    pub shape: EnvelopeShape,
    pub vertical_datum: VerticalReferenceDatum,
    pub floor_m: f64,
    pub ceiling_m: f64,
    pub start_ms: i64,
    pub end_ms: i64,
    pub approach_m: f64,
    pub approach_ms: i64,
}
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct EnvelopeSample {
    pub xy_m: [f64; 2],
    pub vertical_m: Option<f64>,
    pub vertical_datum: VerticalReferenceDatum,
    /// Signed HAE minus MSL at this sample.
    pub geoid_separation_m: Option<f64>,
    pub time_ms: i64,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum DataHandlingProfile {
    Unspecified = 0,
    PublicSynthetic = 1,
    CivilOpen = 2,
    CivilRestrictedPii = 3,
    CriticalInfrastructure = 4,
    ControlledDefense = 5,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum RedactionTransformKind {
    SpatialMask = 0,
    CoordinateCoarsening = 1,
    TemporalTrim = 2,
    RadiometricClamp = 3,
    MetadataScrub = 4,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum RetentionHoldReason {
    IncidentInvestigation = 0,
    SafetyMishap = 1,
    LegalPreservation = 2,
    OperatorReview = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum PurgeBasis {
    RetentionTtlExpired = 0,
    DeliveredAndRetired = 1,
    AuthorizedPostMissionPurge = 2,
    PrivacyMinimizationPurge = 3,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MediaPlaneTransportKind {
    WebRtc = 0,
    Rtsp = 1,
    Srt = 2,
    RecordedClipPull = 3,
    AcousticBurst = 4,
    SpacePayloadDownlink = 5,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MediaPreemptionState {
    ActiveNominal = 0,
    BitrateThrottled = 1,
    PausedForPriorityPreemption = 2,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
#[repr(u8)]
pub enum MediaPoseBindingStatus {
    ClockSyncedBound = 0,
    ClockUnsyncedAbstain = 1,
    MountUnspecifiedDegraded = 2,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RedactionLineageRecord {
    pub redaction_id: String,
    pub platform_domain: PlatformDomain,
    pub parent_observation_digest: String,
    pub parent_artifact_sha256_hex: String,
    pub derived_artifact_sha256_hex: String,
    pub transform_kind: RedactionTransformKind,
    pub tool_or_model_id: String,
    pub tool_version: String,
    pub config_digest: String,
    pub applied_scope: String,
    pub generated_at_utc_ms: u64,
    pub handling_profile_before: DataHandlingProfile,
    pub handling_profile_after: DataHandlingProfile,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RetentionHoldRecord {
    pub hold_id: String,
    pub platform_domain: PlatformDomain,
    pub policy_id: String,
    pub reason: RetentionHoldReason,
    pub authorized_role: String,
    pub authorization_signature_hex: String,
    pub window_start_utc_ms: u64,
    pub window_end_utc_ms: u64,
    pub target_artifact_digests: Vec<String>,
    pub created_at_utc_ms: u64,
    pub expires_at_utc_ms: u64,
    pub hold_cleared: bool,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PurgeAuditRecord {
    pub purge_id: String,
    pub platform_domain: PlatformDomain,
    pub purge_basis: PurgeBasis,
    pub policy_id: String,
    pub handling_profile: DataHandlingProfile,
    pub authorized_role: Option<String>,
    pub authorization_signature_hex: Option<String>,
    pub terminal_rest_confirmed: bool,
    pub active_retention_hold_overlap: bool,
    pub purged_artifact_digests: Vec<String>,
    pub purged_bytes: u64,
    pub storage_verified_unlinked: bool,
    pub unmanaged_external_media_remaining: Vec<String>,
    pub executed_at_utc_ms: u64,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MediaStreamAnchorRecord {
    pub stream_session_id: String,
    pub platform_domain: PlatformDomain,
    pub sensor_id: String,
    pub modality: SensorModality,
    pub transport_kind: MediaPlaneTransportKind,
    pub handling_profile: DataHandlingProfile,
    pub clock_synced: bool,
    pub pose_binding_status: MediaPoseBindingStatus,
    pub window_start_utc_ms: u64,
    pub window_end_utc_ms: u64,
    pub frame_count: u64,
    pub allocated_media_kbps: u32,
    pub preemption_state: MediaPreemptionState,
    pub preempted_duration_ms: u64,
    pub linked_keyframe_digests: Vec<String>,
    pub clip_artifact_sha256_hex: Option<String>,
}
