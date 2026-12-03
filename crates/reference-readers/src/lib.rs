#![forbid(unsafe_code)]
#![allow(
    clippy::cast_possible_truncation,
    clippy::cast_possible_wrap,
    clippy::cast_precision_loss,
    clippy::cast_sign_loss,
    clippy::doc_markdown,
    clippy::too_many_lines,
    clippy::missing_const_for_fn,
    clippy::module_name_repetitions,
    clippy::struct_excessive_bools,
    clippy::cognitive_complexity
)]
#![cfg_attr(test, allow(clippy::expect_used, clippy::unwrap_used))]

pub mod absence;
pub mod bin;
pub mod blackbox;
pub mod catalog;
pub mod cause;
pub mod edgetx;
pub mod flight_log {
    //! Resource limits and source metadata for binary flight-log reports.
    use crate::{FieldValue, ReadError};

    #[derive(Debug, Clone, Copy)]
    pub struct FlightLogLimits {
        pub max_file_bytes: usize,
        /// Includes complete metadata and data records.
        pub max_records: usize,
        /// Budget for decoded field storage, charged once per retained field plus names and text.
        pub max_field_bytes: usize,
    }

    impl Default for FlightLogLimits {
        fn default() -> Self {
            Self {
                max_file_bytes: 16 * 1024 * 1024,
                max_records: 100_000,
                max_field_bytes: 256 * 1024 * 1024,
            }
        }
    }

    impl FlightLogLimits {
        pub(crate) fn check_file(self, size: usize, format: &str) -> Result<(), ReadError> {
            if size > self.max_file_bytes {
                return Err(ReadError::Malformed {
                    offset: self.max_file_bytes,
                    what: format!(
                        "{format} file size {size} exceeds max_file_bytes {}; increase the configured byte limit",
                        self.max_file_bytes
                    ),
                });
            }
            Ok(())
        }
        pub(crate) fn charge_fields(
            self,
            used: &mut usize,
            fields: &[(String, FieldValue)],
            offset: usize,
            kind: impl Into<u32>,
        ) -> Result<(), ReadError> {
            let kind = kind.into();
            for (name, value) in fields {
                let text_len = match value {
                    FieldValue::Text(s) => s.capacity(),
                    _ => 0,
                };
                *used = used
                    .saturating_add(size_of::<(String, FieldValue)>())
                    .saturating_add(name.capacity())
                    .saturating_add(text_len);
            }
            if *used > self.max_field_bytes {
                return Err(ReadError::Malformed {
                    offset,
                    what: format!(
                        "record type {kind:#04x} exceeds max_field_bytes {}; increase the decoded-field budget",
                        self.max_field_bytes
                    ),
                });
            }
            Ok(())
        }
        pub(crate) fn check_record(
            self,
            index: usize,
            offset: usize,
            kind: impl Into<u32>,
        ) -> Result<(), ReadError> {
            let kind = kind.into();
            if index >= self.max_records {
                return Err(ReadError::Malformed {
                    offset,
                    what: format!(
                        "record type {kind:#04x} exceeds max_records {}; increase the configured record limit",
                        self.max_records
                    ),
                });
            }
            Ok(())
        }
    }

    #[derive(Debug, PartialEq, Eq)]
    pub struct TruncatedTail {
        pub offset: usize,
        pub trailing_bytes: usize,
        /// DataFlash message ID or ULog message type, when the header is available.
        pub record_type: Option<u8>,
    }

    /// Producer-reported version evidence, in file order.
    #[derive(Debug, PartialEq)]
    pub struct VersionEntry {
        pub offset: usize,
        pub key: String,
        pub value: FieldValue,
    }

    pub(crate) fn describe_measurement(
        fields: &mut Vec<(String, FieldValue)>,
        key: &str,
        unit: &str,
        valid: bool,
    ) {
        fields.push((format!("{key}.unit"), FieldValue::Text(unit.into())));
        fields.push((
            format!("{key}.validity"),
            FieldValue::Text(if valid { "present" } else { "unknown" }.into()),
        ));
    }
}

pub mod eval;
mod mavlink_header;
pub mod mavlog_json;
pub mod mavlog_stream;
pub mod mseed_waveform;
pub mod profile;
pub mod recorded_failure;
pub mod telemetry_csv;
pub mod time_align;
pub mod tlog;
pub mod tlog_sender_batch;
pub mod ulog;
pub mod video;

pub use musubi_reference_types::{
    ChannelId, ClockBasis, DigestRef, ExpectationModel, FamilyProfile, NegativeObservation,
    SourceRole,
};

#[derive(Debug, Clone, PartialEq)]
pub enum FieldValue {
    I64(i64),
    F64(f64),
    Text(String),
    Blank,
}

impl FieldValue {
    pub(crate) fn float32_bits(raw: [u8; 4]) -> Self {
        let value = f32::from_le_bytes(raw);
        if value.is_finite() {
            Self::F64(f64::from(value))
        } else {
            Self::Text(format!(
                "nonfinite_float32:0x{:08x}",
                u32::from_le_bytes(raw)
            ))
        }
    }

    pub(crate) fn float64_bits(raw: [u8; 8]) -> Self {
        let value = f64::from_le_bytes(raw);
        if value.is_finite() {
            Self::F64(value)
        } else {
            Self::Text(format!(
                "nonfinite_float64:0x{:016x}",
                u64::from_le_bytes(raw)
            ))
        }
    }

    #[must_use]
    pub fn as_f64(&self) -> Option<f64> {
        match self {
            Self::I64(i) => Some(*i as f64),
            Self::F64(f) => Some(*f),
            Self::Text(_) | Self::Blank => None,
        }
    }
}

#[derive(Debug, Clone, PartialEq)]
pub struct Observation {
    pub t_ms: i64,
    pub clock_basis: ClockBasis,
    pub time_confidence: f32,
    pub source_role: SourceRole,
    pub channel: ChannelId,
    pub fields: Vec<(String, FieldValue)>,
    pub stale: bool,
    pub digest: DigestRef,
    pub t_boot_us: Option<u64>,
    pub anchor_unix_us: Option<i64>,
    pub wall_ms: Option<i64>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum ReadError {
    NotImplemented {
        format: &'static str,
        ledger: &'static str,
    },
    UnsupportedFormat {
        format: String,
    },
    Malformed {
        offset: usize,
        what: String,
    },
    Profile(String),
}

impl std::fmt::Display for ReadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::NotImplemented { format, ledger } => {
                write!(f, "reader for {format} not implemented ({ledger})")
            }
            Self::UnsupportedFormat { format } => write!(f, "no reader for format {format}"),
            Self::Malformed { offset, what } => {
                write!(f, "malformed input at byte {offset}: {what}")
            }
            Self::Profile(s) => write!(f, "profile error: {s}"),
        }
    }
}

impl std::error::Error for ReadError {}

pub trait ProfileReader {
    fn format_id(&self) -> &'static str;
    fn read(&self, profile: &FamilyProfile, bytes: &[u8]) -> Result<Vec<Observation>, ReadError>;
}

#[must_use]
pub fn reader_for(format: &str) -> Option<Box<dyn ProfileReader>> {
    match format {
        "mavlink_tlog" => Some(Box::new(tlog::TlogReader)),
        "edgetx_csv" => Some(Box::new(edgetx::EdgeTxCsvReader)),
        "ardupilot_dataflash_bin" => Some(Box::new(bin::ArduPilotBinReader)),
        "px4_ulog" => Some(Box::new(ulog::Px4UlgReader)),
        "blackbox_decoded_csv" => Some(Box::new(blackbox::BlackboxCsvReader)),
        "telemetry_csv_us" => Some(Box::new(telemetry_csv::TelemetryCsvReader)),
        "pymavlink_dataflash_jsonl" => Some(Box::new(mavlog_json::MavlogJsonReader)),
        "video_presence" => Some(Box::new(video::VideoPresenceReader)),
        _ => None,
    }
}

#[must_use]
pub fn profiles_for_extension<'a>(
    profiles: &'a [FamilyProfile],
    ext: &str,
) -> Vec<&'a FamilyProfile> {
    let ext = ext.trim_start_matches('.').to_ascii_lowercase();
    profiles
        .iter()
        .filter(|p| p.extensions.contains(&ext))
        .collect()
}

#[must_use]
pub const fn default_time_confidence(basis: ClockBasis) -> f32 {
    match basis {
        ClockBasis::GpsLocked => 0.9,
        ClockBasis::RtcSetOnce => 0.6,
        ClockBasis::BootRelativeOffsetEstimated => 0.55,
        ClockBasis::GpsSuspect => 0.3,
        ClockBasis::HostReceived | ClockBasis::BootRelative => 0.2,
        ClockBasis::Unknown => 0.0,
    }
}

#[must_use]
pub fn observation_digest(
    t_ms: i64,
    channel: ChannelId,
    fields: &[(String, FieldValue)],
) -> DigestRef {
    use sha2::{Digest, Sha256};
    let mut h = Sha256::new();
    h.update(t_ms.to_le_bytes());
    h.update(channel.as_str().as_bytes());
    for (k, v) in fields {
        h.update(k.as_bytes());
        h.update(b"=");
        match v {
            FieldValue::I64(i) => h.update(i.to_le_bytes()),
            FieldValue::F64(f) => h.update(f.to_bits().to_le_bytes()),
            FieldValue::Text(s) => h.update(s.as_bytes()),
            FieldValue::Blank => h.update(b"<blank>"),
        }
        h.update(b";");
    }
    DigestRef(h.finalize().into())
}

#[must_use]
pub fn is_time_like_field(name: &str) -> bool {
    if matches!(
        name,
        "MAVLINK.packet_sequence" | "MAVLINK.host_received_us" | "MAVLINK.raw_frame_hex"
    ) {
        return true;
    }
    let n = name.rsplit('.').next().unwrap_or(name);
    matches!(
        n,
        "TimeUS"
            | "TimeMS"
            | "timestamp"
            | "timestamp_last_signal"
            | "time_boot_ms"
            | "time_usec"
            | "time_unix_usec"
            | "time"
            | "loopIteration"
            | "tmr10ms"
            | "Date"
            | "Time"
            | "SMS"
            | "GMS"
    )
}

#[must_use]
pub fn value_digest(fields: &[(String, FieldValue)]) -> DigestRef {
    let v: Vec<(String, FieldValue)> = fields
        .iter()
        .filter(|(k, _)| !is_time_like_field(k))
        .cloned()
        .collect();
    observation_digest(0, ChannelId::Onboard, &v)
}

#[must_use]
pub fn observation(
    profile: &FamilyProfile,
    t_ms: i64,
    channel: ChannelId,
    fields: Vec<(String, FieldValue)>,
    stale: bool,
) -> Observation {
    let basis = profile.default_clock_basis;
    let host_axis = matches!(basis, ClockBasis::HostReceived);
    Observation {
        t_ms,
        clock_basis: basis,
        time_confidence: default_time_confidence(basis),
        source_role: profile.source_role,
        channel,
        digest: observation_digest(t_ms, channel, &fields),
        fields,
        stale,
        t_boot_us: None,
        anchor_unix_us: None,
        wall_ms: if host_axis { Some(t_ms) } else { None },
    }
}

#[must_use]
pub fn field<'a>(o: &'a Observation, name: &str) -> Option<&'a FieldValue> {
    o.fields.iter().find(|(k, _)| k == name).map(|(_, v)| v)
}
