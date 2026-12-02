#![forbid(unsafe_code)]
use crate::durable_store::{DurableStoreAndForward, Event, Item};
use crate::profile::{ProfileObservation, ProfileWire};
use musubi_core::ocean_summary::encode_vertical_profile_summary;
use musubi_core::vector_clock::VectorClock;
use musubi_core::{
    NormalizeError, Normalizer, ObservationQuality, QualityNote, RawObservation, derive_mark,
    seal_observation,
};
use musubi_types::VerticalProfile;
use musubi_types::{
    Claim, ComObject, EvidenceEnvelope, Mark, MarkStatus, PlatformDomain, PlatformState, Position,
    Timestamps,
};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::BTreeMap,
    io,
    time::{Instant, SystemTime, UNIX_EPOCH},
};

pub type Clock = BTreeMap<String, u64>;

#[must_use]
pub fn now_ms() -> i64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis()
        .try_into()
        .unwrap_or(i64::MAX)
}

pub(crate) fn invalid(msg: impl Into<Box<dyn std::error::Error + Send + Sync>>) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, msg)
}

const fn one() -> f32 {
    1.0
}
fn adapter() -> String {
    "node-json/v1".into()
}
fn unknown() -> String {
    "unknown".into()
}

/// Platform observation representation used inside a wire envelope.
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Observation {
    pub platform_id: String,
    lat_deg: f64,
    lon_deg: f64,
    alt_m: Option<f64>,
    mode: Option<String>,
    #[serde(default = "unknown")]
    platform_domain: String,
    observed_at_us: Option<i64>,
    received_at_ms: i64,
    #[serde(default = "one")]
    time_confidence: f32,
    #[serde(default = "one")]
    confidence: f32,
    sigma_m: Option<f64>,
    source: Option<String>,
    #[serde(default = "adapter")]
    adapter: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WireMark {
    status: String,
    reason_code: String,
    provenance: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Envelope<O = Observation> {
    pub mark: Option<WireMark>,
    pub observation: O,
    pub content_digest: Option<String>,
}

struct PlatformNormalizer;
impl Normalizer for PlatformNormalizer {
    fn normalize(&self, raw: &RawObservation) -> Result<EvidenceEnvelope, NormalizeError> {
        let decode = || -> io::Result<EvidenceEnvelope> {
            let observation: Observation = serde_json::from_slice(&raw.payload)?;
            observation.seal(&raw.source_id, raw.received_at)
        };
        decode().map_err(|e| NormalizeError {
            source_id: raw.source_id.clone(),
            mark: Mark {
                status: MarkStatus::Invalid,
                reason_code: e.to_string(),
                provenance: vec![format!("source:{}", raw.source_id)],
            },
        })
    }
}

impl Observation {
    fn source_id(&self) -> &str {
        self.source.as_deref().unwrap_or(&self.platform_id)
    }

    fn seal(&self, source: &str, received_at: i64) -> io::Result<EvidenceEnvelope> {
        let o = self;
        if o.platform_id.is_empty()
            || !(-90.0..=90.0).contains(&o.lat_deg)
            || !(-180.0..=180.0).contains(&o.lon_deg)
            || !(0.0..=1.0).contains(&o.confidence)
            || !(0.0..=1.0).contains(&o.time_confidence)
            || o.alt_m.is_some_and(|x| !x.is_finite())
            || o.sigma_m.is_some_and(|x| !x.is_finite() || x < 0.0)
        {
            return Err(invalid("invalid observation values"));
        }
        let domain = match o.platform_domain.to_ascii_lowercase().as_str() {
            "air" => PlatformDomain::Air,
            "ground" => PlatformDomain::Ground,
            "surface" => PlatformDomain::Surface,
            "subsurface" => PlatformDomain::Subsurface,
            "unknown" => PlatformDomain::Unknown,
            _ => return Err(invalid("invalid platform_domain")),
        };
        let mut notes = Vec::new();
        if let Some(sigma) = o.sigma_m {
            notes.push(QualityNote::neutral(format!("sigma_m:{sigma}")));
        }
        if o.observed_at_us.is_none() {
            notes.push(QualityNote::degraded(
                "missing observed_at_us",
                "time-missing",
            ));
        }
        let mark = derive_mark(&ObservationQuality {
            source_id: source.to_owned(),
            adapter_slug: o.adapter.clone(),
            time_confidence: o.time_confidence,
            notes,
        });
        Ok(seal_observation(
            ComObject::PlatformState(PlatformState {
                platform_id: o.platform_id.clone(),
                mode: o.mode.clone(),
                platform_domain: domain,
                position: Some(Position {
                    lat_deg: o.lat_deg,
                    lon_deg: o.lon_deg,
                    alt_m: o.alt_m,
                }),
                timestamps: Timestamps {
                    observed_at: o.observed_at_us,
                    received_at,
                    time_confidence: o.time_confidence,
                },
            }),
            Claim {
                claim_id: serde_json::to_string(&(source, &o.adapter, &o.platform_id))?,
                confidence: o.confidence,
                mark,
                confidence_basis: None,
            },
        ))
    }
}

impl WireMark {
    fn from_core(mark: &Mark) -> Self {
        Self {
            status: format!("{:?}", mark.status).to_uppercase(),
            reason_code: mark.reason_code.clone(),
            provenance: mark.provenance.clone(),
        }
    }
}

impl Envelope {
    pub(crate) fn normalize(&self) -> io::Result<EvidenceEnvelope> {
        let o = &self.observation;
        let sealed = o.seal(o.source_id(), o.received_at_ms)?;
        self.verify(&sealed)?;
        Ok(sealed)
    }
}

impl<O> Envelope<O> {
    fn sealed(observation: O, core: &EvidenceEnvelope) -> io::Result<Self> {
        Ok(Self {
            observation,
            mark: Some(WireMark::from_core(&core.claim.mark)),
            content_digest: Some(digest(core)?),
        })
    }

    fn verify(&self, sealed: &EvidenceEnvelope) -> io::Result<()> {
        if let Some(mark) = &self.mark
            && *mark != WireMark::from_core(&sealed.claim.mark)
        {
            return Err(invalid("MARK mismatch"));
        }
        if let Some(expected) = &self.content_digest
            && expected != &digest(sealed)?
        {
            return Err(invalid("content_digest mismatch"));
        }
        Ok(())
    }
}

impl Envelope<ProfileObservation> {
    fn verified_profile(&self) -> io::Result<EvidenceEnvelope> {
        if self.content_digest.is_none() || self.mark.is_none() {
            return Err(invalid("missing profile digest or MARK"));
        }
        let core = self.observation.normalize()?;
        self.verify(&core)?;
        Ok(core)
    }
}

#[derive(Clone, Serialize, Deserialize)]
#[serde(untagged)]
pub(crate) enum StoredEnvelope {
    Platform(Envelope),
    Profile(Envelope<ProfileObservation>),
}
impl StoredEnvelope {
    pub fn normalize(&self) -> io::Result<EvidenceEnvelope> {
        match self {
            Self::Platform(e) => e.normalize(),
            Self::Profile(e) => e.verified_profile(),
        }
    }
    pub const fn content_digest(&self) -> Option<&String> {
        match self {
            Self::Platform(e) => e.content_digest.as_ref(),
            Self::Profile(e) => e.content_digest.as_ref(),
        }
    }
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    const DIGITS: &[u8; 16] = b"0123456789abcdef";
    let mut encoded = String::with_capacity(bytes.len() * 2);
    for byte in bytes {
        encoded.push(char::from(DIGITS[usize::from(byte >> 4)]));
        encoded.push(char::from(DIGITS[usize::from(byte & 15)]));
    }
    encoded
}
fn digest(e: &EvidenceEnvelope) -> io::Result<String> {
    e.content_digest
        .as_ref()
        .map(|bytes| hex(bytes))
        .ok_or_else(|| invalid("missing core digest"))
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Health,
    Stats,
    Drain,
    Compact,
    Link {
        state: Link,
    },
    Merge {
        vc: Clock,
    },
    Receive {
        envelope: Envelope,
        vc: Clock,
    },
    IngestProfile {
        #[serde(with = "ProfileWire")]
        profile: VerticalProfile,
        source: String,
        received_at_ms: i64,
        #[serde(default = "one")]
        confidence: f32,
    },
    ReceiveProfile {
        envelope: Envelope<ProfileObservation>,
        vc: Clock,
    },
    EncodeProfileSummary {
        envelope: Envelope<ProfileObservation>,
    },
    DecodeProfileSummary {
        summary_hex: String,
        source: String,
        received_at_ms: i64,
    },
    Ingest {
        #[serde(flatten)]
        observation: Observation,
        vc: Option<Clock>,
    },
}
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum Link {
    #[default]
    Up,
    Down,
}

pub struct NodeState {
    pub store: DurableStoreAndForward,
    start: Instant,
}
impl NodeState {
    #[must_use]
    pub fn new(store: DurableStoreAndForward) -> Self {
        Self {
            store,
            start: Instant::now(),
        }
    }
    pub fn handle(&mut self, line: &[u8]) -> Value {
        let mut input: Value = match serde_json::from_slice(line) {
            Ok(input) => input,
            Err(e) => return json!({"ok":false,"mark":"INVALID","error":e.to_string()}),
        };
        let profile_op = matches!(
            input["op"].as_str(),
            Some(
                "ingest_profile"
                    | "receive_profile"
                    | "encode_profile_summary"
                    | "decode_profile_summary"
            )
        );
        if input["op"] == "ingest" && input.get("received_at_ms").is_none() {
            input["received_at_ms"] = now_ms().into();
        }
        if input["op"] == "ingest_profile" {
            let received = input["received_at_ms"].clone();
            if let Some(time) = input
                .pointer_mut("/profile/timestamps")
                .and_then(Value::as_object_mut)
            {
                time.insert("received_at".into(), received);
            }
        }
        match serde_json::from_value(input)
            .map_err(invalid)
            .and_then(|req| self.handle_request(req))
        {
            Ok(v) => v,
            Err(e) if e.kind() == io::ErrorKind::InvalidData && profile_op => {
                json!({"ok":false,"mark":{"status":"INVALID","reason_code":e.to_string()},"error":e.to_string()})
            }
            Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                json!({"ok":false,"mark":"INVALID","error":e.to_string()})
            }
            Err(e) => json!({"ok":false,"error":e.to_string()}),
        }
    }
    fn handle_request(&mut self, req: Request) -> io::Result<Value> {
        let now = now_ms();
        self.store.prune(now)?;
        let state = &self.store.state;
        match req {
            Request::Health => Ok(
                json!({"ok":true,"status":"ready","version":env!("CARGO_PKG_VERSION"),"uptime_ms":self.start.elapsed().as_millis(),"link":state.link,"pending_len":state.pending.len(),"durable":self.store.durable(),"pid":std::process::id()}),
            ),
            Request::Stats => Ok(self.store.stats()),
            Request::Compact => {
                self.store.compact()?;
                Ok(json!({"ok":true}))
            }
            Request::Link { state } => {
                self.store.commit(Event::Link(state))?;
                Ok(json!({"ok":true,"link":state}))
            }
            Request::Merge { vc } => {
                self.store.commit(Event::Merge(vc))?;
                Ok(json!({"ok":true,"vc":self.store.state.local_vc}))
            }
            Request::Drain => self.store.drain(),
            Request::IngestProfile {
                mut profile,
                source,
                received_at_ms,
                confidence,
            } => {
                profile.timestamps.received_at = received_at_ms;
                let observation = ProfileObservation {
                    vertical_profile: profile,
                    source,
                    confidence,
                    summary_hex: None,
                };
                let core = observation.normalize()?;
                let envelope = Envelope::sealed(observation, &core)?;
                self.push(
                    StoredEnvelope::Profile(envelope),
                    &core,
                    &self.next_clock(),
                    now,
                )
            }
            Request::ReceiveProfile { envelope, vc } => {
                let core = envelope.verified_profile()?;
                self.push(StoredEnvelope::Profile(envelope), &core, &vc, now)
            }
            Request::EncodeProfileSummary { envelope } => {
                let bytes = encode_vertical_profile_summary(&envelope.verified_profile()?)
                    .map_err(|e| invalid(format!("invalid profile summary: {e:?}")))?;
                Ok(json!({"ok":true,"summary_hex":hex(&bytes),"byte_len":bytes.len()}))
            }
            Request::DecodeProfileSummary {
                summary_hex,
                source,
                received_at_ms,
            } => {
                let (observation, core) =
                    ProfileObservation::decode(&summary_hex, source, received_at_ms)?;
                Ok(json!({"ok":true,"envelope":Envelope::sealed(observation, &core)?}))
            }
            Request::Receive { mut envelope, vc } => {
                let core = envelope.normalize()?;
                envelope.mark = Some(WireMark::from_core(&core.claim.mark));
                envelope.content_digest = Some(digest(&core)?);
                self.push(StoredEnvelope::Platform(envelope), &core, &vc, now)
            }
            Request::Ingest { observation, vc } => {
                let vc = vc.unwrap_or_else(|| self.next_clock());
                let core = PlatformNormalizer
                    .normalize(&RawObservation {
                        source_id: observation.source_id().to_owned(),
                        received_at: observation.received_at_ms,
                        payload: serde_json::to_vec(&observation)?,
                    })
                    .map_err(|e| invalid(e.mark.reason_code))?;
                let envelope = Envelope::sealed(observation, &core)?;
                self.push(StoredEnvelope::Platform(envelope), &core, &vc, now)
            }
        }
    }

    fn next_clock(&self) -> Clock {
        let mut clock = VectorClock(self.store.state.local_vc.clone());
        clock.increment("local");
        clock.0
    }

    fn push(
        &mut self,
        envelope: StoredEnvelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        now: i64,
    ) -> io::Result<Value> {
        let mark = match core.claim.mark.status {
            MarkStatus::Ok => "OK",
            MarkStatus::Degraded => "DEGRADED",
            _ => "INVALID",
        };
        let digest = digest(core)?;
        let include_envelope = matches!(&envelope, StoredEnvelope::Profile(_));
        let wire = include_envelope
            .then(|| serde_json::to_value(&envelope))
            .transpose()?;
        let key = musubi_core::store_and_forward::replay_key(core);
        let outcome = self.store.push(
            Item {
                envelope,
                vc: vc.clone(),
                queued_ms: now,
            },
            key,
        )?;
        let accepted = outcome != "rejected_duplicate";
        let mut result =
            json!({"ok":accepted,"outcome":outcome,"content_digest":digest,"mark":mark,"vc":vc});
        if let Some(wire) = wire {
            result["accepted"] = accepted.into();
            result["envelope"] = wire;
        }
        Ok(result)
    }
}
