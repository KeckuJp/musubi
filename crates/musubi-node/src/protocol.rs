#![forbid(unsafe_code)]
use crate::durable_store::{DurableStoreAndForward, Event, Item};
use musubi_core::vector_clock::VectorClock;
use musubi_core::{
    NormalizeError, Normalizer, ObservationQuality, QualityNote, RawObservation, derive_mark,
    seal_digest,
};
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
pub struct Envelope {
    pub mark: Option<WireMark>,
    pub observation: Observation,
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
        Ok(seal_digest(EvidenceEnvelope {
            observation: ComObject::PlatformState(PlatformState {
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
            claim: Claim {
                claim_id: serde_json::to_string(&(source, &o.adapter, &o.platform_id))?,
                confidence: o.confidence,
                mark,
                confidence_basis: None,
            },
            classification: None,
            signature: None,
            content_digest: None,
            signer_id: None,
            signed_at: None,
            revocation_proof: None,
            trust_annotations: None,
        }))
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
        match self.handle_request(line) {
            Ok(v) => v,
            Err(e) if e.kind() == io::ErrorKind::InvalidData => {
                json!({"ok":false,"mark":"INVALID","error":e.to_string()})
            }
            Err(e) => json!({"ok":false,"error":e.to_string()}),
        }
    }
    fn handle_request(&mut self, line: &[u8]) -> io::Result<Value> {
        let mut input: Value = serde_json::from_slice(line).map_err(invalid)?;
        if input["op"] == "ingest" && input.get("received_at_ms").is_none() {
            input["received_at_ms"] = now_ms().into();
        }
        let req: Request = serde_json::from_value(input).map_err(invalid)?;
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
            Request::Receive { envelope, vc } => {
                let core = envelope.normalize()?;
                self.push(envelope, &core, &vc, now)
            }
            Request::Ingest { observation, vc } => {
                let vc = vc.unwrap_or_else(|| {
                    let mut clock = VectorClock(state.local_vc.clone());
                    clock.increment("local");
                    clock.0
                });
                let core = PlatformNormalizer
                    .normalize(&RawObservation {
                        source_id: observation.source_id().to_owned(),
                        received_at: observation.received_at_ms,
                        payload: serde_json::to_vec(&observation)?,
                    })
                    .map_err(|e| invalid(e.mark.reason_code))?;
                self.push(
                    Envelope {
                        mark: None,
                        observation,
                        content_digest: None,
                    },
                    &core,
                    &vc,
                    now,
                )
            }
        }
    }
    fn push(
        &mut self,
        mut envelope: Envelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        now: i64,
    ) -> io::Result<Value> {
        envelope.mark = Some(WireMark::from_core(&core.claim.mark));
        let mark = match core.claim.mark.status {
            MarkStatus::Ok => "OK",
            MarkStatus::Degraded => "DEGRADED",
            _ => "INVALID",
        };
        let digest = digest(core)?;
        envelope.content_digest = Some(digest.clone());
        let key = musubi_core::store_and_forward::replay_key(core);
        let outcome = self.store.push(
            Item {
                envelope,
                vc: vc.clone(),
                queued_ms: now,
            },
            key,
        )?;
        Ok(
            json!({"ok":outcome!="rejected_duplicate","outcome":outcome,"content_digest":digest,"mark":mark,"vc":vc}),
        )
    }
}
