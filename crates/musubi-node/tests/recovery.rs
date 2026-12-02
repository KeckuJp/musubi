#![forbid(unsafe_code)]
use musubi_node::{
    durable_store::{Config, DurableStoreAndForward},
    protocol::NodeState,
};
use serde_json::{Value, json};
use std::{
    fs,
    io::{self, Write},
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

struct Dir(PathBuf);
impl Dir {
    fn new() -> io::Result<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "node-test-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path)?;
        Ok(Self(path))
    }
    fn open(&self, ttl: Option<u64>) -> std::io::Result<NodeState> {
        DurableStoreAndForward::open(
            Some(&self.0),
            Config {
                capacity: 3,
                replay_window_cap: 4,
                retention_ms: ttl,
            },
        )
        .map(NodeState::new)
    }
}
impl Drop for Dir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
fn call(n: &mut NodeState, q: &Value) -> Value {
    n.handle(q.to_string().as_bytes())
}
fn obs(i: i32) -> Value {
    json!({"op":"ingest","platform_id":"station","lat_deg":12.458_773_312_563_39,"lon_deg":5,"observed_at_us":i,"time_confidence":0.2,"received_at_ms":42})
}
fn ok(n: &mut NodeState, q: &Value) -> Value {
    let r = call(n, q);
    assert_eq!(r["ok"], true, "{r}");
    r
}

#[test]
fn wal_snapshot_overlap_and_post_drain_replay() -> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    assert!(dir.open(None).is_err());
    ok(&mut n, &json!({"op":"link","state":"down"}));
    for i in 0..4 {
        assert_eq!(ok(&mut n, &obs(i))["mark"], "DEGRADED");
    }
    assert_eq!(ok(&mut n, &json!({"op":"drain"}))["items"], json!([]));
    let path = dir.0.join("wal.ndjson");
    let old = fs::read(&path)?;
    ok(&mut n, &json!({"op":"compact"}));
    drop(n);
    // Crash point between publishing the new snapshot and truncating the WAL.
    fs::write(&path, old)?;
    let mut n = dir.open(None)?;
    let s = n.store.stats();
    assert_eq!(s["evicted_total"], 1);
    assert_eq!(
        s["recovered_pending_digests"]
            .as_array()
            .ok_or("expected an array")?
            .len(),
        3
    );
    assert_eq!(s["link"], "down");
    ok(&mut n, &json!({"op":"link","state":"up"}));
    let result = ok(&mut n, &json!({"op":"drain"}));
    for (i, item) in result["items"]
        .as_array()
        .ok_or("expected an array")?
        .iter()
        .enumerate()
    {
        assert_eq!(item["vc"]["local"], i + 2);
        assert_eq!(item["order_unknown"], false);
    }
    drop(n);
    let mut n = dir.open(None)?;
    let mut replay = obs(2);
    replay["received_at_ms"] = 999.into();
    assert_eq!(call(&mut n, &replay)["outcome"], "rejected_duplicate");
    drop(n);
    let s = dir.open(None)?.store.stats();
    assert_eq!(s["duplicates_rejected"], 1);
    assert_eq!(s["drained_total"], 3);
    assert_eq!(s["local_vc"]["local"], 4);
    Ok(())
}

#[test]
fn torn_and_corrupted_records_fail_closed() -> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    ok(&mut n, &obs(1));
    drop(n);
    let wal = dir.0.join("wal.ndjson");
    let good = fs::read(&wal)?;
    fs::OpenOptions::new()
        .append(true)
        .open(&wal)?
        .write_all(b"{")?;
    assert!(
        dir.open(None)
            .err()
            .ok_or("damaged store opened")?
            .to_string()
            .contains("incomplete record")
    );
    assert!(fs::read(&wal)?.starts_with(&good));
    let mut damaged = good;
    let pos = damaged
        .iter()
        .position(|&b| b == b':')
        .ok_or("missing record delimiter")?
        + 2;
    damaged[pos] = if damaged[pos] == b'1' { b'2' } else { b'1' };
    fs::write(&wal, damaged)?;
    assert!(
        dir.open(None)
            .err()
            .ok_or("damaged store opened")?
            .to_string()
            .contains("checksum mismatch")
    );
    Ok(())
}

#[test]
fn retention_preserves_replay_history() -> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut n = dir.open(Some(0))?;
    ok(&mut n, &obs(1));
    drop(n);
    let mut n = dir.open(Some(0))?;
    let s = n.store.stats();
    assert_eq!(s["expired_total"], 1);
    assert_eq!(s["pending_len"], 0);
    assert_eq!(call(&mut n, &obs(1))["outcome"], "rejected_duplicate");
    ok(&mut n, &json!({"op":"compact"}));
    drop(n);
    assert_eq!(dir.open(Some(0))?.store.stats()["expired_total"], 1);
    Ok(())
}

#[test]
fn causal_order_concurrency_and_validation() -> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    let mut a = obs(1);
    a["vc"] = json!({"a":2});
    ok(&mut n, &a);
    let mut b = obs(2);
    b["vc"] = json!({"b":1});
    ok(&mut n, &b);
    let mut c = obs(3);
    c["vc"] = json!({"a":1});
    ok(&mut n, &c);
    let items = ok(&mut n, &json!({"op":"drain"}))["items"]
        .as_array()
        .ok_or("expected an array")?
        .clone();
    assert_eq!(items.len(), 3);
    assert_eq!(items[0]["vc"], json!({"b":1}));
    assert_eq!(items[0]["order_unknown"], true);
    assert_eq!(items[1]["vc"], json!({"a":1}));
    assert_eq!(items[2]["vc"], json!({"a":2}));
    let mut envelope = items[1]["envelope"].clone();
    envelope["observation"]["lat_deg"] = 0.into();
    assert_eq!(
        call(&mut n, &json!({"op":"receive","envelope":envelope,"vc":{}}))["mark"],
        "INVALID"
    );
    let mut bad = obs(4);
    bad["lon_deg"] = 181.into();
    assert_eq!(call(&mut n, &bad)["mark"], "INVALID");
    assert_eq!(ok(&mut n, &json!({"op":"stats"}))["pending_len"], 0);
    Ok(())
}

#[test]
fn acknowledged_push_survives_process_kill() -> Result<(), Box<dyn std::error::Error>> {
    use std::{
        io::{BufRead, BufReader},
        process::{Command, Stdio},
    };
    const DIR_VAR: &str = "MUSUBI_NODE_TEST_CRASH_DIR";
    if let Some(path) = std::env::var_os(DIR_VAR) {
        let store = DurableStoreAndForward::open(
            Some(PathBuf::from(path).as_path()),
            Config {
                capacity: 3,
                replay_window_cap: 4,
                retention_ms: None,
            },
        )?;
        let mut node = NodeState::new(store);
        ok(&mut node, &json!({"op":"link","state":"down"}));
        ok(&mut node, &obs(7));
        ok(&mut node, &cast());
        writeln!(std::io::stdout(), "push committed")?;
        std::io::stdout().flush()?;
        let _ = std::io::stdin().read_line(&mut String::new());
        return Ok(());
    }

    let dir = Dir::new()?;
    let mut child = Command::new(std::env::current_exe()?)
        .args([
            "--exact",
            "acknowledged_push_survives_process_kill",
            "--nocapture",
        ])
        .env(DIR_VAR, &dir.0)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let output = BufReader::new(child.stdout.take().ok_or("missing child stdout")?);
    let committed = output
        .lines()
        .map_while(Result::ok)
        .any(|line| line.ends_with("push committed"));
    child.kill()?;
    child.wait()?;
    assert!(committed);
    let mut node = dir.open(None)?;
    assert_eq!(node.store.stats()["pending_len"], 2);
    assert_eq!(node.store.stats()["link"], "down");
    assert_eq!(call(&mut node, &obs(7))["outcome"], "rejected_duplicate");
    ok(&mut node, &json!({"op":"link","state":"up"}));
    let items = ok(&mut node, &json!({"op":"drain"}));
    assert_eq!(items["items"][1]["vc"]["local"], 2);
    assert_eq!(
        items["items"][1]["envelope"]["observation"]["vertical_profile"]["profile_id"],
        "cast-1"
    );
    Ok(())
}

#[test]
fn sealed_observation_round_trip_between_nodes() -> Result<(), Box<dyn std::error::Error>> {
    let sender = Dir::new()?;
    let mut source = sender.open(None)?;
    let sent = ok(&mut source, &obs(1));
    let items = ok(&mut source, &json!({"op":"drain"}));
    let item = &items["items"][0];
    let destination_dir = Dir::new()?;
    let mut dest = destination_dir.open(None)?;
    let received = ok(
        &mut dest,
        &json!({"op":"receive","envelope":item["envelope"],"vc":item["vc"]}),
    );
    assert_eq!(sent, received);
    let out = ok(&mut dest, &json!({"op":"drain"}));
    assert_eq!(items, out);
    let mut bad = item["envelope"].clone();
    bad["mark"]["status"] = "OK".into();
    assert_eq!(
        call(&mut dest, &json!({"op":"receive","envelope":bad,"vc":{}}))["mark"],
        "INVALID"
    );
    Ok(())
}

fn cast() -> Value {
    json!({"op":"ingest_profile","source":"ctd","received_at_ms":123,
        "profile":{"profile_id":"cast-1","platform_id":"float","kind":"observed",
        "location":{"vertical_datum":"sea_surface","lat_deg":24.3},"timestamps":{"observed_at":44,"time_confidence":1.0},
        "levels":[{"depth_m":12.3,"level_qc":"good","qc_reason_codes":[],"measurements":[
        {"quantity":"sound_speed_m_per_s","value":1490.8,"provenance":"measured","qc":"good"}]}]}})
}

#[test]
fn mixed_recovery_summary_and_peer_verification() -> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut source = dir.open(None)?;
    let profile = ok(&mut source, &cast());
    assert_eq!(profile["accepted"], true);
    ok(&mut source, &json!({"op":"compact"}));
    ok(&mut source, &obs(2));
    drop(source);
    let mut source = dir.open(None)?;
    let batch = ok(&mut source, &json!({"op":"drain"}));
    let item = &batch["items"][0];
    assert_eq!(item["envelope"], profile["envelope"]);
    assert_eq!(batch["items"][1]["vc"], json!({"local":2}));
    let peer_dir = Dir::new()?;
    let mut peer = peer_dir.open(None)?;
    let req = json!({"op":"receive_profile","envelope":item["envelope"],"vc":item["vc"]});
    let mut bad = req.clone();
    bad["envelope"]["observation"]["vertical_profile"]["timestamps"]["observed_at"] = 45.into();
    assert_eq!(call(&mut peer, &bad)["mark"]["status"], "INVALID");
    assert_eq!(peer.store.stats()["local_vc"], json!({}));
    ok(&mut peer, &req);
    assert_eq!(peer.store.stats()["local_vc"], item["vc"]);
    assert_eq!(call(&mut peer, &req)["outcome"], "rejected_duplicate");
    let encoded = json!({"op":"encode_profile_summary","envelope":item["envelope"]});
    let summary = ok(&mut peer, &encoded);
    assert_eq!(summary, ok(&mut peer, &encoded));
    assert_eq!(summary["byte_len"], 168);
    assert_eq!(
        summary["summary_hex"]
            .as_str()
            .ok_or("missing frame")?
            .len(),
        336
    );
    let decoded = ok(
        &mut peer,
        &json!({"op":"decode_profile_summary","summary_hex":summary["summary_hex"],"source":"relay","received_at_ms":177}),
    );
    let envelope = &decoded["envelope"];
    assert_eq!(
        envelope["observation"]["vertical_profile"]["kind"],
        "estimated"
    );
    assert_eq!(envelope["mark"]["status"], "DEGRADED");
    assert_eq!(envelope["mark"]["reason_code"], "summary-reconstructed");
    ok(
        &mut peer,
        &json!({"op":"receive_profile","envelope":envelope,"vc":{"relay":1}}),
    );
    for invalid in [json!(null), json!([])] {
        let mut bad = cast();
        bad["profile"]["levels"] = invalid;
        assert_eq!(call(&mut peer, &bad)["mark"]["status"], "INVALID");
    }
    Ok(())
}
