#![forbid(unsafe_code)]
use crate::protocol::{Clock, Link, Route, StoredEnvelope, hex, invalid};
use musubi_core::store_and_forward::eviction_index;
use musubi_core::vector_clock::{CausalRelation, VectorClock};
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    collections::{BTreeMap, BTreeSet, VecDeque},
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
    #[serde(default)]
    pub wal_item_id: u64,
    pub envelope: StoredEnvelope,
    pub vc: Clock,
    #[serde(default)]
    pub route: Route,
    pub queued_ms: i64,
}
#[derive(Clone, Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DrainReceipt {
    pub wal_item_id: u64,
    pub content_digest: String,
    pub peer_durable: bool,
}

fn unique_receipts(receipts: &[DrainReceipt]) -> io::Result<Vec<&DrainReceipt>> {
    let mut seen = BTreeMap::new();
    let mut unique = Vec::new();
    for receipt in receipts {
        if receipt.wal_item_id == 0 {
            return Err(invalid("invalid wal_item_id"));
        }
        let digest = &receipt.content_digest;
        if digest.len() != 64
            || !digest
                .bytes()
                .all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
        {
            return Err(invalid("invalid receipt content_digest"));
        }
        if !receipt.peer_durable {
            return Err(invalid("peer receipt is not durable"));
        }
        match seen.insert(receipt.wal_item_id, digest) {
            Some(previous) if previous != digest => {
                return Err(invalid("conflicting drain receipts"));
            }
            Some(_) => (),
            None => unique.push(receipt),
        }
    }
    Ok(unique)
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

#[derive(Serialize, Deserialize)]
struct EvictionWindow {
    record_kind: String,
    evicted_count: u64,
    window_start_ms: i64,
    window_end_ms: i64,
    reason: String,
}
// The vocabulary of record kinds is closed. Bound retained history even if it grows.
fn record_loss(windows: &mut VecDeque<EvictionWindow>, item: &Item, reason: &str) {
    let (kind, t) = item.envelope.eviction_metadata();
    if let Some(entry) = windows
        .iter_mut()
        .find(|w| w.record_kind == kind && w.reason == reason)
    {
        entry.evicted_count = entry.evicted_count.saturating_add(1);
        entry.window_start_ms = entry.window_start_ms.min(t);
        entry.window_end_ms = entry.window_end_ms.max(t);
    } else {
        if windows.len() >= 64 {
            windows.pop_front();
        }
        windows.push_back(EvictionWindow {
            record_kind: kind.into(),
            evicted_count: 1,
            window_start_ms: t,
            window_end_ms: t,
            reason: reason.into(),
        });
    }
}

#[derive(Default, Serialize, Deserialize)]
pub(crate) struct State {
    pub pending: VecDeque<Item>,
    #[serde(default)]
    next_item_id: u64,
    #[serde(default)]
    in_flight_ids: BTreeSet<u64>,
    #[serde(default)]
    committed_receipts: VecDeque<(u64, String)>,
    recent: VecDeque<ReplayEntry>,
    pub link: Link,
    pub local_vc: Clock,
    duplicates_rejected: u64,
    #[serde(default)]
    evicted_breakdown: VecDeque<EvictionWindow>,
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
    PeekDrain(Vec<u64>),
    CommitDrain {
        peer_node_id: String,
        committed: Vec<(u64, String)>,
    },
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

#[cfg(unix)]
fn sync_dir(dir: &Path) -> io::Result<()> {
    File::open(dir)?.sync_all()
}

// Windows cannot open directories as ordinary files. Only file contents are flushed.
#[cfg(not(unix))]
#[expect(
    clippy::unnecessary_wraps,
    reason = "match the Unix sync_dir interface"
)]
const fn sync_dir(_: &Path) -> io::Result<()> {
    Ok(())
}

struct FileLock(File);

impl FileLock {
    fn acquire(file: File) -> io::Result<Self> {
        file.try_lock()
            .map_err(|e| io::Error::other(format!("cannot lock state directory: {e}")))?;
        Ok(Self(file))
    }
}

impl Drop for FileLock {
    fn drop(&mut self) {
        // Explicit LOCK_UN releases the inode flock immediately even if a concurrent
        // thread is between fork/vfork and execve with an inherited CLOEXEC fd.
        let _ = self.0.unlock();
    }
}

struct Disk {
    dir: PathBuf,
    wal: File,
    _lock: FileLock,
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
            sync_dir(parent.parent().ok_or_else(|| invalid("missing parent"))?)?;
        }
        let lock = FileLock::acquire(open_file(&dir.join("store.lock"))?)?;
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
            // Upgrade the snapshot before applying WAL events that can refer to these IDs.
            for item in &mut store.state.pending {
                item.restore_id(&mut store.state.next_item_id);
            }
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
                // Legacy WALs could admit a push by evicting an unacknowledged item.
                // Never discard that item or silently grow beyond the configured bound.
                if matches!(entry.event, Event::Push(..))
                    && store.state.pending.len() == config.capacity
                    && store.state.eviction_target().is_none()
                {
                    return Err(invalid("WAL push would evict a protected item"));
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
            "evicted_total":s.evicted_total,"evicted_breakdown":s.evicted_breakdown,"expired_total":s.expired_total,"capacity":self.config.capacity,"replay_window_cap":self.config.replay_window_cap,
            "in_flight_len":s.in_flight_ids.len(),"retention_ms":self.config.retention_ms,"local_vc":s.local_vc,"recovered_pending_digests":self.recovered})
    }
    pub(crate) fn observation_stats(&self) -> Value {
        let s = &self.state;
        json!({"link":s.link,"pending_len":s.pending.len(),"held_count":s.held_prefix,
            "replayed_total":s.replayed_total,"evicted_total":s.evicted_total,"evicted_breakdown":s.evicted_breakdown,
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
            Event::Push(mut item, key) => {
                item.restore_id(&mut s.next_item_id);
                s.remember(
                    &item.vc,
                    key,
                    item.envelope.content_digest().cloned(),
                    self.config.replay_window_cap,
                );
                if s.pending.len() == self.config.capacity
                    && let Some(i) = s.eviction_target()
                    && let Some(evicted) = s.pending.remove(i)
                {
                    s.in_flight_ids.remove(&evicted.wal_item_id);
                    if i < s.held_prefix {
                        s.held_prefix -= 1;
                    }
                    record_loss(&mut s.evicted_breakdown, &evicted, "capacity");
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
                s.in_flight_ids.clear();
            }
            Event::PeekDrain(ids) => s.in_flight_ids.extend(ids),
            Event::CommitDrain { committed, .. } => {
                for (id, digest) in committed {
                    if let Some(idx) = s.pending.iter().position(|item| {
                        item.wal_item_id == id && item.envelope.content_digest() == Some(&digest)
                    }) {
                        if idx < s.held_prefix {
                            s.held_prefix -= 1;
                            s.replayed_total += 1;
                        }
                        s.pending.remove(idx);
                        s.in_flight_ids.remove(&id);
                        s.drained_total += 1;
                        if s.committed_receipts.len() == self.config.replay_window_cap {
                            s.committed_receipts.pop_front();
                        }
                        s.committed_receipts.push_back((id, digest));
                    }
                }
            }
            Event::Prune(n) => {
                for item in s.pending.drain(..n) {
                    record_loss(&mut s.evicted_breakdown, &item, "retention_ttl");
                    s.in_flight_ids.remove(&item.wal_item_id);
                }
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
        if evict {
            // Admission must protect the highest lane even when other lanes are in flight.
            let Some(target) = self.state.eviction_target() else {
                return Ok("rejected_priority");
            };
            let lane = self.state.pending[target].route.priority.0;
            if lane < item.route.priority.0 {
                return Ok("rejected_priority");
            }
        }
        item.wal_item_id = self
            .state
            .next_item_id
            .checked_add(1)
            .ok_or_else(|| io::Error::other("wal item sequence exhausted"))?;
        self.commit(Event::Push(Box::new(item), key))?;
        Ok(if evict {
            "accepted_with_eviction"
        } else {
            "accepted"
        })
    }
    fn expired_prefix(&self, now: i64) -> usize {
        self.config.retention_ms.map_or(0, |ttl| {
            self.state
                .pending
                .iter()
                .take_while(|i| now >= i.queued_ms && now.abs_diff(i.queued_ms) >= ttl)
                .count()
        })
    }
    pub(crate) fn prune(&mut self, now: i64) -> io::Result<()> {
        self.ready()?;
        let n = self.expired_prefix(now);
        if n > 0 {
            self.commit(Event::Prune(n))?;
        }
        Ok(())
    }
    pub(crate) fn drain(&mut self) -> io::Result<Value> {
        if self.state.link == Link::Down || self.state.pending.is_empty() {
            return Ok(json!({"ok":true,"items":[]}));
        }
        let (_, items) = self.ordered_items(None, None)?;
        self.commit(Event::Drain)?;
        Ok(json!({"ok":true,"items":items}))
    }
    pub(crate) fn peek_drain(
        &mut self,
        now: i64,
        max_items: Option<usize>,
        max_bytes: Option<usize>,
    ) -> io::Result<Value> {
        if max_items == Some(0) || max_bytes == Some(0) {
            return Err(invalid("peek_drain budget must be positive"));
        }
        self.ready()?;
        let mut items = Vec::new();
        let mut total_ready = 0;
        if self.state.link == Link::Up {
            self.prune(now)?;
            total_ready = self.state.pending.len();
            let (ids, selected) = self.ordered_items(max_items, max_bytes)?;
            if !ids.is_empty() {
                self.commit(Event::PeekDrain(ids))?;
            }
            items = selected;
        }
        Ok(
            json!({"ok":true,"items":items,"pending_len":self.state.pending.len(),
            "deferred_len":total_ready.saturating_sub(items.len())}),
        )
    }
    fn ordered_items(
        &self,
        max_items: Option<usize>,
        mut max_bytes: Option<usize>,
    ) -> io::Result<(Vec<u64>, Vec<Value>)> {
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
        let limit = max_items.unwrap_or(clocks.len()).min(clocks.len());
        let mut items = Vec::with_capacity(limit);
        let mut ids = Vec::with_capacity(limit);
        while items.len() < limit {
            // Priority only breaks ties within the causally ready set.
            let i = (0..clocks.len())
                .filter(|&k| predecessors[k] == 0)
                .min_by_key(|&k| {
                    let item = &self.state.pending[k];
                    (item.route.priority.0, item.wal_item_id)
                })
                .ok_or_else(|| invalid("clock cycle"))?;
            predecessors[i] = usize::MAX;
            let item = &self.state.pending[i];
            let mut wire = json!({"wal_item_id":item.wal_item_id,"envelope":item.envelope,"vc":item.vc,"content_digest":item.envelope.content_digest(),"order_unknown":isolated[i],"hops":item.route.hops});
            if let Some(cap) = item.route.max_hops {
                wire["max_hops"] = cap.into();
            }
            if item.route.priority.0 != 2 {
                wire["priority"] = item.route.priority.0.into();
            }
            if let Some(remaining) = &mut max_bytes {
                let size = serde_json::to_vec(&wire)?.len();
                if size > *remaining {
                    break;
                }
                *remaining -= size;
            }
            ids.push(item.wal_item_id);
            items.push(wire);
            for (j, count) in predecessors.iter_mut().enumerate() {
                if *count != usize::MAX
                    && clocks[i].relation(&clocks[j]) == CausalRelation::HappensBefore
                {
                    *count -= 1;
                }
            }
        }
        Ok((ids, items))
    }
    pub(crate) fn commit_drain(
        &mut self,
        peer_node_id: &str,
        receipts: &[DrainReceipt],
        now: i64,
    ) -> io::Result<Value> {
        self.ready()?;
        if peer_node_id.trim().is_empty() {
            return Err(invalid("peer_node_id required"));
        }
        // Validate against live items without pruning or appending anything on error.
        let expired = self.expired_prefix(now);
        let mut committed = Vec::new();
        let mut already_committed = 0usize;
        for receipt in unique_receipts(receipts)? {
            let id = receipt.wal_item_id;
            let digest = &receipt.content_digest;
            if let Some(item) = self
                .state
                .pending
                .iter()
                .skip(expired)
                .find(|i| i.wal_item_id == id)
            {
                if item.envelope.content_digest() != Some(digest) {
                    return Err(invalid("receipt digest mismatch"));
                }
                committed.push((id, digest.clone()));
            } else if self
                .state
                .committed_receipts
                .iter()
                .any(|(i, d)| *i == id && d == digest)
            {
                already_committed += 1;
            } else {
                return Err(invalid("unknown or evicted wal_item_id"));
            }
        }
        let newly_committed = committed.len();
        if newly_committed > 0 {
            if expired > 0 {
                self.commit(Event::Prune(expired))?;
            }
            self.commit(Event::CommitDrain {
                peer_node_id: peer_node_id.to_owned(),
                committed,
            })?;
        }
        Ok(
            json!({"ok":true,"peer_node_id":peer_node_id,"committed_count":newly_committed,
            "already_committed_count":already_committed,"pending_len":self.state.pending.len()}),
        )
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
        drop(f);
        fs::rename(tmp, d.dir.join("snapshot.json"))?;
        sync_dir(&d.dir)?;
        #[cfg(unix)]
        {
            d.wal.set_len(0)?;
            d.wal.sync_all()?;
        }
        #[cfg(not(unix))]
        {
            // Windows append handles lack FILE_WRITE_DATA for SetEndOfFile.
            // Keep the append handle for future writes at the new end of file.
            let truncate = OpenOptions::new()
                .write(true)
                .truncate(true)
                .open(d.dir.join("wal.ndjson"))?;
            truncate.sync_all()?;
        }
        self.failed = false;
        Ok(())
    }
}

impl Item {
    fn restore_id(&mut self, next: &mut u64) {
        if self.wal_item_id == 0 {
            self.wal_item_id = next.saturating_add(1);
        }
        *next = (*next).max(self.wal_item_id);
    }
}

impl State {
    fn eviction_target(&self) -> Option<usize> {
        let eligible = self.pending.iter().enumerate().filter(|(_, item)| {
            item.route.priority.0 != 0 && !self.in_flight_ids.contains(&item.wal_item_id)
        });
        let index = eviction_index(eligible.clone().map(|(_, item)| item.route.priority.0))?;
        eligible.map(|(i, _)| i).nth(index)
    }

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

#[cfg(test)]
mod tests {
    use super::{Config, DurableStoreAndForward};
    use crate::protocol::NodeState;
    use serde_json::json;

    #[test]
    fn both_stats_preserve_evicted_kind_time_and_reason() -> std::io::Result<()> {
        let store = DurableStoreAndForward::open(
            None,
            Config {
                capacity: 1,
                replay_window_cap: 8,
                retention_ms: Some(60000),
            },
        )?;
        let mut node = NodeState::new(store);
        for time in [3000, 1000, 4000] {
            let request = json!({"op":"ingest","lat_deg":0,"lon_deg":0,"platform_id":"sample","observed_at_us":time,
                "platform_contact_state":{"contact_state":"unknown","confirmation_basis":"unmeasured"}});
            let result = node.handle(request.to_string().as_bytes());
            assert_eq!(result["ok"], true, "{result}");
        }
        node.store.prune(i64::MAX)?;
        let expected = json!([
            {"record_kind":"platform_contact_state","evicted_count":2,"window_start_ms":1,"window_end_ms":3,"reason":"capacity"},
            {"record_kind":"platform_contact_state","evicted_count":1,"window_start_ms":4,"window_end_ms":4,"reason":"retention_ttl"}]);
        assert_eq!(node.store.stats()["evicted_breakdown"], expected);
        assert_eq!(node.observations(0)["stats"]["evicted_breakdown"], expected);
        Ok(())
    }
}
