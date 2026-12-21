#![forbid(unsafe_code)]
use crate::protocol::{Clock, Link, Route, StoredEnvelope, hex, invalid};
use musubi_core::vector_clock::{CausalRelation, VectorClock};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::VecDeque,
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, Write},
    path::{Path, PathBuf},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Config {
    pub capacity: usize,
    pub replay_window_cap: usize,
    pub retention_ms: Option<u64>,
}
#[derive(Clone, Serialize, Deserialize)]
pub(crate) struct Item {
    pub envelope: StoredEnvelope,
    pub vc: Clock,
    #[serde(default)]
    pub route: Route,
    pub queued_ms: i64,
}
#[derive(Serialize, Deserialize)]
#[serde(untagged)]
enum ReplayEntry {
    Receipt { key: [u8; 32], digest: String },
    LegacyKey([u8; 32]),
}

impl ReplayEntry {
    fn matches(&self, candidate: &[u8; 32], digest: &str) -> bool {
        match self {
            Self::Receipt {
                key,
                digest: stored,
            } => key == candidate || stored == digest,
            Self::LegacyKey(key) => key == candidate,
        }
    }
}

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct State {
    pub pending: VecDeque<Item>,
    recent: VecDeque<ReplayEntry>,
    pub link: Link,
    pub local_vc: Clock,
    duplicates_rejected: u64,
    evicted_total: u64,
    expired_total: u64,
    drained_total: u64,
    // Prefix held during a link outage. Cleared only by drain or removal.
    #[serde(default)]
    held_prefix: usize,
    #[serde(default)]
    replayed_total: u64,
}
#[derive(Serialize, Deserialize)]
pub(crate) enum Event {
    Push(Box<Item>, [u8; 32]),
    LocalReceipt(Clock, [u8; 32], String),
    Duplicate,
    Link(Link),
    Drain,
    Prune(usize),
    Merge(Clock),
}
#[derive(Serialize, Deserialize)]
struct Checkpoint {
    config: Config,
    seq: u64,
    state: State,
}
#[derive(Serialize, Deserialize)]
struct Entry<E> {
    seq: u64,
    event: E,
}

/// Hash the exact stored bytes, independently of JSON parser/formatter changes.
#[derive(Serialize, Deserialize)]
struct Checked {
    sha256: String,
    payload: String,
}
fn encode<T: Serialize>(v: &T) -> io::Result<Vec<u8>> {
    let payload = serde_json::to_string(v)?;
    let mut line = serde_json::to_vec(&Checked {
        sha256: hex(&Sha256::digest(payload.as_bytes())),
        payload,
    })?;
    line.push(b'\n');
    Ok(line)
}
fn decode<T: DeserializeOwned>(line: &[u8]) -> io::Result<T> {
    if !line.ends_with(b"\n") {
        return Err(invalid("incomplete record"));
    }
    let rec: Checked = serde_json::from_slice(line).map_err(invalid)?;
    if rec.sha256 != hex(&Sha256::digest(rec.payload.as_bytes())) {
        return Err(invalid("checksum mismatch"));
    }
    serde_json::from_str(&rec.payload).map_err(invalid)
}
struct Disk {
    dir: PathBuf,
    wal: File,
    _lock: File,
}
pub struct DurableStoreAndForward {
    pub(crate) state: State,
    config: Config,
    seq: u64,
    disk: Option<Disk>,
    failed: bool,
    recovered: Vec<String>,
}

impl DurableStoreAndForward {
    /// # Errors
    /// Returns an error for invalid settings, inaccessible storage or inconsistent saved state.
    pub fn open(dir: Option<&Path>, config: Config) -> io::Result<Self> {
        if config.capacity == 0 || config.replay_window_cap == 0 {
            return Err(invalid("capacity and replay_window_cap must be positive"));
        }
        let mut store = Self {
            state: State::default(),
            config,
            seq: 0,
            disk: None,
            failed: false,
            recovered: vec![],
        };
        let Some(dir) = dir else { return Ok(store) };
        if !dir.exists() {
            fs::create_dir(dir)?;
            let parent = dir.canonicalize()?;
            File::open(parent.parent().ok_or_else(|| invalid("missing parent"))?)?.sync_all()?;
        }
        let lock = open_file(&dir.join("store.lock"))?;
        lock.try_lock()
            .map_err(|e| io::Error::other(format!("cannot lock state directory: {e}")))?;
        let snap = dir.join("snapshot.json");
        let existing = snap.try_exists()?;
        let wal_path = dir.join("wal.ndjson");
        let wal = if existing {
            OpenOptions::new().read(true).append(true).open(&wal_path)?
        } else {
            open_file(&wal_path)?
        };
        let mut reader = BufReader::new(wal.try_clone()?);
        store.disk = Some(Disk {
            dir: dir.into(),
            wal,
            _lock: lock,
        });
        if existing {
            let cp: Checkpoint =
                decode(&fs::read(snap)?).map_err(|e| invalid(format!("snapshot: {e}")))?;
            if cp.config != config {
                return Err(invalid(
                    "stored capacity, replay window or retention differs from startup configuration",
                ));
            }
            store.seq = cp.seq;
            store.state = cp.state;
        } else {
            if !reader.fill_buf()?.is_empty() {
                return Err(invalid("WAL exists without initial snapshot"));
            }
            store.compact()?;
        }
        let mut line = Vec::new();
        let mut offset = 0;
        let mut previous = None;
        while reader.read_until(b'\n', &mut line)? > 0 {
            let entry: Entry<Event> =
                decode(&line).map_err(|e| invalid(format!("wal.ndjson at byte {offset}: {e}")))?;
            if previous.is_some_and(|s: u64| s.checked_add(1) != Some(entry.seq)) {
                return Err(invalid("WAL sequence gap"));
            }
            previous = Some(entry.seq);
            if entry.seq > store.seq {
                if entry.seq != store.seq + 1 {
                    return Err(invalid("WAL sequence gap after snapshot"));
                }
                store.apply(entry.event);
                store.seq = entry.seq;
            }
            offset += line.len();
            line.clear();
        }
        store.prune(crate::protocol::now_ms())?;
        store.recovered = store
            .state
            .pending
            .iter()
            .filter_map(|i| i.envelope.content_digest().cloned())
            .collect();
        Ok(store)
    }
    #[must_use]
    pub const fn durable(&self) -> bool {
        self.disk.is_some()
    }
    #[must_use]
    pub fn stats(&self) -> Value {
        let s = &self.state;
        json!({"ok":true,"link":s.link,"pending_len":s.pending.len(),"drained_total":s.drained_total,"duplicates_rejected":s.duplicates_rejected,
            "evicted_total":s.evicted_total,"expired_total":s.expired_total,"capacity":self.config.capacity,"replay_window_cap":self.config.replay_window_cap,
            "retention_ms":self.config.retention_ms,"local_vc":s.local_vc,"recovered_pending_digests":self.recovered})
    }
    pub(crate) fn observation_stats(&self) -> Value {
        let s = &self.state;
        json!({"link":s.link,"pending_len":s.pending.len(),"held_count":s.held_prefix,
            "replayed_total":s.replayed_total,"evicted_total":s.evicted_total,
            "expired_total":s.expired_total,"capacity":self.config.capacity})
    }
    fn ready(&self) -> io::Result<()> {
        if self.failed {
            Err(io::Error::other(
                "storage failure: restart and reconcile before continuing",
            ))
        } else {
            Ok(())
        }
    }
    pub(crate) fn commit(&mut self, event: Event) -> io::Result<()> {
        self.ready()?;
        let seq = self
            .seq
            .checked_add(1)
            .ok_or_else(|| io::Error::other("sequence exhausted"))?;
        if let Some(d) = &mut self.disk {
            let bytes = encode(&Entry { seq, event: &event })?;
            self.failed = true;
            d.wal.write_all(&bytes)?;
            d.wal.sync_data()?;
            self.failed = false;
        }
        self.apply(event);
        self.seq = seq;
        Ok(())
    }
    fn apply(&mut self, event: Event) {
        let s = &mut self.state;
        match event {
            Event::Push(item, key) => {
                s.remember(
                    &item.vc,
                    key,
                    item.envelope.content_digest().cloned(),
                    self.config.replay_window_cap,
                );
                if s.pending.len() == self.config.capacity {
                    let i = musubi_core::store_and_forward::eviction_index(
                        s.pending.iter().map(|v| v.route.priority.0),
                    )
                    .unwrap_or_default();
                    s.pending.remove(i);
                    if i < s.held_prefix {
                        s.held_prefix -= 1;
                    }
                    s.evicted_total += 1;
                }
                s.pending.push_back(*item);
                if s.link == Link::Down {
                    s.held_prefix = s.pending.len();
                }
            }
            Event::LocalReceipt(vc, key, digest) => {
                s.remember(&vc, key, Some(digest), self.config.replay_window_cap);
            }
            Event::Duplicate => s.duplicates_rejected += 1,
            Event::Link(link) => {
                if link == Link::Down || s.link == Link::Down {
                    s.held_prefix = s.pending.len();
                }
                s.link = link;
            }
            Event::Merge(vc) => merge(&mut s.local_vc, &vc),
            Event::Drain => {
                s.drained_total += s.pending.len() as u64;
                s.replayed_total += s.held_prefix as u64;
                s.held_prefix = 0;
                s.pending.clear();
            }
            Event::Prune(n) => {
                s.pending.drain(..n);
                s.held_prefix = s.held_prefix.saturating_sub(n);
                s.expired_total += n as u64;
            }
        }
    }
    pub(crate) fn push(
        &mut self,
        item: Option<Item>,
        vc: &Clock,
        key: [u8; 32],
        digest: &str,
    ) -> io::Result<&'static str> {
        if self
            .state
            .recent
            .iter()
            .any(|entry| entry.matches(&key, digest))
        {
            self.commit(Event::Duplicate)?;
            return Ok("rejected_duplicate");
        }
        let Some(mut item) = item else {
            self.commit(Event::LocalReceipt(vc.clone(), key, digest.to_owned()))?;
            return Ok("accepted");
        };
        // Keep residence timestamps monotonic across wall-clock corrections for FIFO expiry.
        if let Some(last) = self.state.pending.back() {
            item.queued_ms = item.queued_ms.max(last.queued_ms);
        }
        let evict = self.state.pending.len() == self.config.capacity;
        if evict
            && self
                .state
                .pending
                .iter()
                .all(|p| p.route.priority.0 == 0 || p.route.priority.0 < item.route.priority.0)
        {
            return Ok("rejected_priority");
        }
        self.commit(Event::Push(Box::new(item), key))?;
        Ok(if evict {
            "accepted_with_eviction"
        } else {
            "accepted"
        })
    }
    pub(crate) fn prune(&mut self, now: i64) -> io::Result<()> {
        self.ready()?;
        if let Some(ttl) = self.config.retention_ms {
            let n = self
                .state
                .pending
                .iter()
                .take_while(|i| now >= i.queued_ms && now.abs_diff(i.queued_ms) >= ttl)
                .count();
            if n > 0 {
                self.commit(Event::Prune(n))?;
            }
        }
        Ok(())
    }
    pub(crate) fn drain(&mut self) -> io::Result<Value> {
        if self.state.link == Link::Down || self.state.pending.is_empty() {
            return Ok(json!({"ok":true,"items":[]}));
        }
        // Admission already checked replay history. Receive-only events can age a key
        // out of that window between two adjacent outbound items with the same key.
        let clocks: Vec<_> = self
            .state
            .pending
            .iter()
            .map(|i| VectorClock(i.vc.clone()))
            .collect();
        let mut predecessors = vec![0usize; clocks.len()];
        let mut isolated = vec![clocks.len() > 1; clocks.len()];
        for (i, clock) in clocks.iter().enumerate() {
            for (j, other) in clocks[..i].iter().enumerate() {
                match clock.relation(other) {
                    CausalRelation::HappensAfter => predecessors[i] += 1,
                    CausalRelation::HappensBefore => predecessors[j] += 1,
                    CausalRelation::Equal => (),
                    CausalRelation::Concurrent => continue,
                }
                isolated[i] = false;
                isolated[j] = false;
            }
        }
        let mut items = Vec::with_capacity(clocks.len());
        while items.len() < clocks.len() {
            // Earliest arrival among items whose predecessors have all been emitted.
            let i = predecessors
                .iter()
                .position(|&n| n == 0)
                .ok_or_else(|| invalid("clock cycle"))?;
            predecessors[i] = usize::MAX;
            let item = &self.state.pending[i];
            let mut wire = json!({"envelope":item.envelope,"vc":item.vc,"content_digest":item.envelope.content_digest(),"order_unknown":isolated[i],"hops":item.route.hops});
            if let Some(cap) = item.route.max_hops {
                wire["max_hops"] = cap.into();
            }
            items.push((item.route.priority.0, wire));
            for (j, count) in predecessors.iter_mut().enumerate() {
                if *count != usize::MAX
                    && clocks[i].relation(&clocks[j]) == CausalRelation::HappensBefore
                {
                    *count -= 1;
                }
            }
        }
        items.sort_by_key(|(priority, _)| *priority);
        let items: Vec<_> = items
            .into_iter()
            .map(|(p, mut v)| {
                if p != 2 {
                    v["priority"] = p.into();
                }
                v
            })
            .collect();
        self.commit(Event::Drain)?;
        Ok(json!({"ok":true,"items":items}))
    }
    /// # Errors
    /// Returns an error if storage is unavailable or the snapshot cannot be persisted.
    pub fn compact(&mut self) -> io::Result<()> {
        #[derive(Serialize)]
        struct Snapshot<'a> {
            config: Config,
            seq: u64,
            state: &'a State,
        }
        self.ready()?;
        let Some(d) = &mut self.disk else {
            return Ok(());
        };
        let data = encode(&Snapshot {
            config: self.config,
            seq: self.seq,
            state: &self.state,
        })?;
        self.failed = true;
        let tmp = d.dir.join("snapshot.tmp");
        let mut f = File::create(&tmp)?;
        f.write_all(&data)?;
        f.sync_all()?;
        fs::rename(tmp, d.dir.join("snapshot.json"))?;
        File::open(&d.dir)?.sync_all()?;
        d.wal.set_len(0)?;
        d.wal.sync_all()?;
        self.failed = false;
        Ok(())
    }
}

impl State {
    fn remember(&mut self, vc: &Clock, key: [u8; 32], digest: Option<String>, cap: usize) {
        merge(&mut self.local_vc, vc);
        if self.recent.len() == cap {
            self.recent.pop_front();
        }
        self.recent
            .push_back(
                digest.map_or(ReplayEntry::LegacyKey(key), |digest| ReplayEntry::Receipt {
                    key,
                    digest,
                }),
            );
    }
}

fn merge(local: &mut Clock, peer: &Clock) {
    let mut clock = VectorClock(std::mem::take(local));
    clock.merge(&VectorClock(peer.clone()));
    *local = clock.0;
}
fn open_file(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .create(true)
        .read(true)
        .append(true)
        .open(path)
}
