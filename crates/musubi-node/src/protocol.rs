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
    collections::{BTreeMap, VecDeque},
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
    #[serde(skip_serializing_if = "Option::is_none")]
    alt_datum: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    clock_basis: Option<String>,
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
            "space" => PlatformDomain::Space,
            "unknown" => PlatformDomain::Unknown,
            _ => return Err(invalid("invalid platform_domain")),
        };
        let mut notes = Vec::new();
        if let Some(sigma) = o.sigma_m {
            notes.push(QualityNote::neutral(format!("sigma_m:{sigma}")));
        } else {
            notes.push(QualityNote::degraded(
                "missing sigma_m",
                "field-missing:sigma",
            ));
        }
        if o.observed_at_us.is_none() {
            notes.push(QualityNote::degraded(
                "missing observed_at_us",
                "time-missing",
            ));
        }
        // Bind optional sensor declarations into the seal; legacy envelopes omit both.
        if let Some(datum) = &o.alt_datum {
            notes.push(QualityNote::neutral(format!("alt_datum:{datum}")));
        }
        if let Some(basis) = &o.clock_basis {
            notes.push(QualityNote::neutral(format!("clock_basis:{basis}")));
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

#[derive(Default, Deserialize)]
#[serde(deny_unknown_fields)]
struct RelayOptions {
    #[serde(default)]
    priority: Lane,
    relay: Option<bool>,
    hops: Option<u32>,
    max_hops: Option<u32>,
}

#[derive(Clone, Copy, Serialize, Deserialize)]
#[serde(try_from = "u8", into = "u8")]
pub(crate) struct Lane(pub u8);
impl Default for Lane {
    fn default() -> Self {
        Self(2)
    }
}
impl TryFrom<u8> for Lane {
    type Error = &'static str;
    fn try_from(v: u8) -> Result<Self, Self::Error> {
        if v <= 3 {
            Ok(Self(v))
        } else {
            Err("priority outside 0..3")
        }
    }
}
impl From<Lane> for u8 {
    fn from(v: Lane) -> Self {
        v.0
    }
}
#[derive(Clone, Copy, Default, Serialize, Deserialize)]
pub(crate) struct Route {
    #[serde(default)]
    pub priority: Lane,
    pub hops: u32,
    pub max_hops: Option<u32>,
}

impl RelayOptions {
    fn outbound(&self, default_relay: bool) -> Option<Route> {
        let hops = self.hops.unwrap_or(0);
        (self.relay.unwrap_or(default_relay) && self.max_hops.is_none_or(|cap| hops < cap)).then(
            || Route {
                priority: self.priority,
                hops: hops.saturating_add(1),
                max_hops: self.max_hops,
            },
        )
    }
}

#[derive(Deserialize)]
#[serde(tag = "op", rename_all = "snake_case", deny_unknown_fields)]
enum Request {
    Health,
    Stats,
    Observations {
        #[serde(default)]
        after: u64,
    },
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
        #[serde(flatten)]
        options: RelayOptions,
    },
    IngestProfile {
        #[serde(default)]
        priority: Lane,
        #[serde(with = "ProfileWire")]
        profile: VerticalProfile,
        vc: Option<Clock>,
        source: String,
        received_at_ms: i64,
        #[serde(default = "one")]
        confidence: f32,
    },
    ReceiveProfile {
        envelope: Envelope<ProfileObservation>,
        vc: Clock,
        #[serde(flatten)]
        options: RelayOptions,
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
        #[serde(default)]
        priority: Lane,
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
    instance: String,
    observation_seq: u64,
    // Bounded in both bytes and records, independent of the delivery queue.
    recent: VecDeque<(u64, usize, Value)>,
    recent_bytes: usize,
    node_id: String,
    default_relay: bool,
}
impl NodeState {
    #[must_use]
    pub fn new(store: DurableStoreAndForward) -> Self {
        Self::configured(store, "local".into(), true)
    }

    #[must_use]
    pub fn configured(store: DurableStoreAndForward, node_id: String, default_relay: bool) -> Self {
        Self {
            node_id,
            default_relay,
            store,
            start: Instant::now(),
            instance: format!("{}-{}", std::process::id(), now_ms()),
            observation_seq: 0,
            recent: VecDeque::new(),
            recent_bytes: 0,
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
                json!({"ok":true,"status":"ready","node_id":self.node_id,"default_relay":self.default_relay,"version":env!("CARGO_PKG_VERSION"),"uptime_ms":self.start.elapsed().as_millis(),"link":state.link,"pending_len":state.pending.len(),"durable":self.store.durable(),"pid":std::process::id()}),
            ),
            Request::Stats => {
                let mut response = self.store.stats();
                response["node_id"] = json!(self.node_id);
                response["default_relay"] = json!(self.default_relay);
                Ok(response)
            }
            Request::Observations { after } => Ok(self.observations(after)),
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
                priority,
                vc,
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
                    &vc.unwrap_or_else(|| self.next_clock()),
                    Some(Route {
                        priority,
                        ..Route::default()
                    }),
                    now,
                )
            }
            Request::ReceiveProfile {
                envelope,
                vc,
                options,
            } => {
                let core = envelope.verified_profile()?;
                self.receive(StoredEnvelope::Profile(envelope), &core, &vc, &options, now)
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
            Request::Receive {
                mut envelope,
                vc,
                options,
            } => {
                let core = envelope.normalize()?;
                envelope.mark = Some(WireMark::from_core(&core.claim.mark));
                envelope.content_digest = Some(digest(&core)?);
                self.receive(
                    StoredEnvelope::Platform(envelope),
                    &core,
                    &vc,
                    &options,
                    now,
                )
            }
            Request::Ingest {
                observation,
                vc,
                priority,
            } => self.ingest(observation, vc, now, priority),
        }
    }

    /// Read accepted telemetry without pruning or consuming the delivery queue.
    #[must_use]
    pub fn observations(&self, after: u64) -> Value {
        let items: Vec<_> = self
            .recent
            .iter()
            .filter(|(seq, _, _)| *seq > after)
            .map(|(_, _, row)| row)
            .collect();
        let stats = self.store.observation_stats();
        json!({"ok":true, "instance":self.instance, "cursor":self.observation_seq,
               "items":items, "stats":stats})
    }

    fn ingest(
        &mut self,
        observation: Observation,
        vc: Option<Clock>,
        now: i64,
        priority: Lane,
    ) -> io::Result<Value> {
        let vc = vc.unwrap_or_else(|| self.next_clock());
        let core = PlatformNormalizer
            .normalize(&RawObservation {
                source_id: observation.source_id().to_owned(),
                received_at: observation.received_at_ms,
                payload: serde_json::to_vec(&observation)?,
            })
            .map_err(|e| invalid(e.mark.reason_code))?;
        let envelope = Envelope::sealed(observation, &core)?;
        self.push(
            StoredEnvelope::Platform(envelope),
            &core,
            &vc,
            Some(Route {
                priority,
                ..Route::default()
            }),
            now,
        )
    }

    fn receive(
        &mut self,
        envelope: StoredEnvelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        options: &RelayOptions,
        now: i64,
    ) -> io::Result<Value> {
        let route = options.outbound(self.default_relay);
        let mut response = self.push(envelope, core, vc, route, now)?;
        response["relayed"] = json!(response["ok"] == true && route.is_some());
        Ok(response)
    }

    fn next_clock(&self) -> Clock {
        let mut clock = VectorClock(self.store.state.local_vc.clone());
        clock.increment(&self.node_id);
        clock.0
    }

    fn push(
        &mut self,
        envelope: StoredEnvelope,
        core: &EvidenceEnvelope,
        vc: &Clock,
        route: Option<Route>,
        now: i64,
    ) -> io::Result<Value> {
        let mark = match core.claim.mark.status {
            MarkStatus::Ok => "OK",
            MarkStatus::Degraded => "DEGRADED",
            _ => "INVALID",
        };
        let digest = digest(core)?;
        let include_envelope = matches!(&envelope, StoredEnvelope::Profile(_));
        let wire = serde_json::to_value(&envelope)?;
        let key = musubi_core::store_and_forward::replay_key(core);
        let outcome = self.store.push(
            route.map(|route| Item {
                route,
                envelope,
                vc: vc.clone(),
                queued_ms: now,
            }),
            vc,
            key,
            &digest,
        )?;
        let accepted = !outcome.starts_with("rejected_");
        let mut result =
            json!({"ok":accepted,"outcome":outcome,"content_digest":digest,"mark":mark,"vc":vc});
        if accepted {
            self.observation_seq += 1;
            let seq = self.observation_seq;
            let row = json!({"seq":seq, "arrival_ms":now, "envelope":wire});
            let bytes = serde_json::to_vec(&row)?.len();
            self.recent.push_back((seq, bytes, row));
            self.recent_bytes += bytes;
            while self.recent.len() > 256 || self.recent_bytes > 4 * 1024 * 1024 {
                if let Some((_, size, _)) = self.recent.pop_front() {
                    self.recent_bytes -= size;
                }
            }
        }
        if include_envelope {
            result["accepted"] = accepted.into();
            result["envelope"] = wire;
        }
        Ok(result)
    }
}
