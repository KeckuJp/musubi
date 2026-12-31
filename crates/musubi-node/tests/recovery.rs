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
    let mut sent = ok(&mut source, &obs(1));
    let items = ok(&mut source, &json!({"op":"drain"}));
    let item = items["items"][0].clone();
    let destination_dir = Dir::new()?;
    let mut dest = destination_dir.open(None)?;
    let received = ok(
        &mut dest,
        &json!({"op":"receive","envelope":item["envelope"],"vc":item["vc"]}),
    );
    sent["relayed"] = json!(true);
    sent["durable"] = json!(true);
    sent["receipt_node_id"] = json!("local");
    assert_eq!(sent, received);
    let out = ok(&mut dest, &json!({"op":"drain"}));
    let mut expected = items;
    expected["items"][0]["hops"] = 1.into();
    assert_eq!(expected, out);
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

#[test]
fn distinct_node_clocks_and_restart() -> io::Result<()> {
    for id in ["A", "B", "C"] {
        let dir = Dir::new()?;
        let start = || -> io::Result<NodeState> {
            Ok(NodeState::configured(
                dir.open(None)?.store,
                id.into(),
                true,
            ))
        };
        let mut node = start()?;
        for op in ["health", "stats"] {
            let response = ok(&mut node, &json!({"op":op}));
            assert_eq!(response["node_id"], id);
            assert_eq!(response["default_relay"], true);
        }
        assert_eq!(ok(&mut node, &obs(1))["vc"], json!({id:1}));
        drop(node);
        let mut node = start()?;
        assert_eq!(ok(&mut node, &cast())["vc"], json!({id:2}));
        let mut explicit = cast();
        explicit["profile"]["profile_id"] = "other".into();
        explicit["vc"] = json!({"external":5});
        assert_eq!(ok(&mut node, &explicit)["vc"], explicit["vc"]);
        assert_eq!(node.store.stats()["local_vc"], json!({id:2,"external":5}));
    }
    Ok(())
}

#[test]
fn local_receipts_survive_wal_and_snapshot() -> io::Result<()> {
    let src_dir = Dir::new()?;
    let mut src = src_dir.open(None)?;
    ok(&mut src, &obs(1));
    ok(&mut src, &cast());
    let items = ok(&mut src, &json!({"op":"drain"}));
    let dir = Dir::new()?;
    let mut peer = dir.open(None)?;
    let platform = json!({"op":"receive","envelope":items["items"][0]["envelope"],"vc":{"src":1},"relay":false});
    let profile = json!({"op":"receive_profile","envelope":items["items"][1]["envelope"],"vc":{"src":2},"hops":1,"max_hops":1});
    for req in [&platform, &profile] {
        let response = ok(&mut peer, req);
        assert_eq!(response["relayed"], false);
        assert_eq!(response["outcome"], "accepted");
    }
    drop(peer);
    for _ in 0..2 {
        let mut peer = dir.open(None)?;
        assert_eq!(peer.store.stats()["local_vc"], json!({"src":2}));
        assert_eq!(ok(&mut peer, &json!({"op":"drain"}))["items"], json!([]));
        for req in [&platform, &profile] {
            let mut retry = req.clone();
            retry["relay"] = true.into();
            retry["max_hops"] = Value::Null;
            assert_eq!(call(&mut peer, &retry)["outcome"], "rejected_duplicate");
        }
        ok(&mut peer, &json!({"op":"compact"}));
    }
    Ok(())
}

#[test]
fn sigma_quality_reaches_sealed_mark() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    let mut observation = obs(1);
    observation["time_confidence"] = 1.into();
    assert_eq!(ok(&mut node, &observation)["mark"], "DEGRADED");
    let batch = ok(&mut node, &json!({"op":"drain"}));
    assert_eq!(
        batch["items"][0]["envelope"]["mark"]["reason_code"],
        "field-missing:sigma"
    );
    observation["observed_at_us"] = 2.into();
    observation["sigma_m"] = (-0.1).into();
    assert_eq!(call(&mut node, &observation)["mark"], "INVALID");
    observation["sigma_m"] = "invalid-number".into();
    for token in ["NaN", "Infinity", "-Infinity", "1e999"] {
        let request = observation.to_string().replace("\"invalid-number\"", token);
        assert_eq!(node.handle(request.as_bytes())["mark"], "INVALID");
    }
    observation["sigma_m"] = 2.5.into();
    assert_eq!(ok(&mut node, &observation)["mark"], "OK");
    let batch = ok(&mut node, &json!({"op":"drain"}));
    assert!(
        batch["items"][0]["envelope"]["mark"]["provenance"]
            .as_array()
            .is_some_and(|p| p.contains(&json!("sigma_m:2.5")))
    );
    Ok(())
}

#[test]
fn local_receipts_age_replay_keys_without_changing_outbound_queue() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut peer = dir.open(None)?;
    let origin = Dir::new()?;
    let mut source = origin.open(None)?;
    ok(&mut peer, &obs(0));
    for i in 1..=4 {
        ok(&mut source, &obs(i));
        let item = &ok(&mut source, &json!({"op":"drain"}))["items"][0];
        ok(
            &mut peer,
            &json!({"op":"receive","envelope":item["envelope"],"vc":{"source":i},"max_hops":0}),
        );
    }
    ok(&mut peer, &obs(0));
    let batch = ok(&mut peer, &json!({"op":"drain"}));
    assert_eq!(batch["items"].as_array().map(Vec::len), Some(2));
    assert_eq!(
        batch["items"][0]["content_digest"],
        batch["items"][1]["content_digest"]
    );
    assert_eq!(batch["items"][1]["vc"], json!({"source":4,"local":2}));
    Ok(())
}

#[test]
fn recovered_legacy_seal_is_preserved_and_verified_by_receivers() -> io::Result<()> {
    let dir = Dir::new()?;
    drop(dir.open(None)?);
    // Generated by the recovery test's synthetic obs(7) with the previous platform WAL format.
    fs::write(
        dir.0.join("wal.ndjson"),
        include_bytes!("fixtures/legacy-platform.wal.ndjson"),
    )?;
    let mut source = dir.open(None)?;
    assert_eq!(call(&mut source, &obs(7))["outcome"], "rejected_duplicate");
    ok(&mut source, &json!({"op":"link","state":"up"}));
    let upgraded = ok(&mut source, &json!({"op":"peek_drain"}));
    assert_eq!(upgraded["items"][0]["wal_item_id"], 1);
    drop(source);
    let mut source = dir.open(None)?;
    assert_eq!(source.store.stats()["in_flight_len"], 1);
    let item = &ok(&mut source, &json!({"op":"drain"}))["items"][0];
    assert_eq!(item["envelope"]["mark"]["reason_code"], "time-suspect");
    assert_eq!(
        item["content_digest"],
        "57b5c759ba26f96da36402f916ac9f2d6b509e657f44453a88df2d1bfe6b72fa"
    );
    assert_eq!(item["hops"], 0);
    let peer_dir = Dir::new()?;
    let mut peer = peer_dir.open(None)?;
    let rejected = call(
        &mut peer,
        &json!({"op":"receive","envelope":item["envelope"],"vc":item["vc"]}),
    );
    assert_eq!(rejected["mark"], "INVALID");
    assert_eq!(peer.store.stats()["local_vc"], json!({}));
    Ok(())
}

#[test]
fn capped_three_node_profile_relay() -> io::Result<()> {
    let a_dir = Dir::new()?;
    let b_dir = Dir::new()?;
    let c_dir = Dir::new()?;
    let mut a = NodeState::configured(a_dir.open(None)?.store, "A".into(), true);
    let mut b = NodeState::configured(b_dir.open(None)?.store, "B".into(), false);
    let mut c = NodeState::configured(c_dir.open(None)?.store, "C".into(), true);
    ok(&mut a, &cast());
    let item = &ok(&mut a, &json!({"op":"drain"}))["items"][0];
    assert_eq!(
        ok(
            &mut b,
            &json!({"op":"receive_profile","envelope":item["envelope"],"vc":item["vc"],
        "relay":true,"hops":item["hops"],"max_hops":1})
        )["relayed"],
        true
    );
    assert_eq!(ok(&mut b, &obs(1))["vc"], json!({"A":1,"B":1}));
    drop(b);
    let mut b = NodeState::configured(b_dir.open(None)?.store, "B".into(), false);
    let item = &ok(&mut b, &json!({"op":"drain"}))["items"][0];
    assert_eq!(item["hops"], 1);
    assert_eq!(item["max_hops"], 1);
    assert_eq!(
        ok(
            &mut c,
            &json!({"op":"receive_profile","envelope":item["envelope"],"vc":item["vc"],
        "hops":item["hops"],"max_hops":item["max_hops"]})
        )["relayed"],
        false
    );
    assert_eq!(ok(&mut c, &json!({"op":"drain"}))["items"], json!([]));
    assert_eq!(ok(&mut c, &obs(2))["vc"], json!({"A":1,"C":1}));
    Ok(())
}

#[test]
fn observation_feed_preserves_seals_queue_and_replay_accounting()
-> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    let mut input = obs(1);
    input["sigma_m"] = json!(1.4);
    input["time_confidence"] = json!(1);
    input["clock_basis"] = json!("gnss_utc");
    input["alt_datum"] = json!("MSL");
    let first = ok(&mut n, &input);
    assert_eq!(first["mark"], "OK");
    let view = ok(&mut n, &json!({"op":"observations"}));
    assert_eq!(view["stats"]["pending_len"], 1);
    assert_eq!(
        view["items"][0]["envelope"]["content_digest"],
        first["content_digest"]
    );
    assert_eq!(view, n.observations(0));
    ok(&mut n, &json!({"op":"drain"}));
    assert_eq!(n.observations(1)["stats"]["replayed_total"], 0);
    ok(&mut n, &json!({"op":"link","state":"down"}));
    input["alt_datum"] = json!("HAE");
    input["observed_at_us"] = json!(2);
    input["sigma_m"] = Value::Null;
    assert_eq!(ok(&mut n, &input)["mark"], "DEGRADED");
    let view = n.observations(1);
    let envelope = &view["items"][0]["envelope"];
    assert_eq!(envelope["mark"]["reason_code"], "field-missing:sigma");
    assert_eq!(envelope["observation"]["alt_datum"], "HAE");
    let mut altered = envelope.clone();
    altered["observation"]["alt_datum"] = json!("MSL");
    assert_eq!(
        call(&mut n, &json!({"op":"receive","envelope":altered,"vc":{}}))["ok"],
        false
    );
    assert_eq!(view["stats"]["held_count"], 1);
    ok(&mut n, &json!({"op":"compact"}));
    drop(n);
    let mut n = dir.open(None)?;
    ok(&mut n, &json!({"op":"link","state":"up"}));
    ok(&mut n, &json!({"op":"drain"}));
    assert_eq!(n.observations(0)["stats"]["replayed_total"], 1);
    Ok(())
}

#[test]
fn priority_survives_reopen() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    for (i, p) in (0..).zip([3, 2, 0, 1, 0]) {
        let mut q = obs(i);
        q["priority"] = json!(p);
        q["vc"] = json!({i.to_string():1});
        ok(&mut n, &q);
    }
    drop(n);
    let mut n = dir.open(None)?;
    let mut q = obs(8);
    q["priority"] = json!(3);
    assert_eq!(call(&mut n, &q)["outcome"], "rejected_priority");
    ok(&mut n, &json!({"op":"link","state":"up"}));
    let v = ok(&mut n, &json!({"op":"drain"}));
    assert_eq!(
        v["items"]
            .as_array()
            .ok_or_else(|| io::Error::other("expected drain items"))?
            .iter()
            .map(|v| v["priority"].clone())
            .collect::<Vec<_>>(),
        [0, 0, 1]
    );
    Ok(())
}

#[test]
fn full_safety_lane_refuses_new_writes() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    for i in 0..3 {
        let mut q = obs(i);
        q["priority"] = json!(0);
        ok(&mut n, &q);
    }
    ok(&mut n, &json!({"op":"compact"}));
    drop(n);
    let mut n = dir.open(None)?;
    for p in 0..4 {
        let mut q = obs(4);
        q["priority"] = json!(p);
        assert_eq!(call(&mut n, &q)["outcome"], "rejected_priority");
    }
    assert_eq!(ok(&mut n, &json!({"op":"stats"}))["evicted_total"], 0);
    Ok(())
}

fn receipt(item: &Value) -> Value {
    json!({"wal_item_id":item["wal_item_id"],"content_digest":item["content_digest"],"peer_durable":true})
}

fn commit_request(receipts: &[Value]) -> Value {
    json!({"op":"commit_drain","peer_node_id":"peer","receipts":receipts})
}

fn deliver(peer: &mut NodeState, batch: &Value, outcome: &str) -> io::Result<Value> {
    let mut receipts = Vec::new();
    for item in batch["items"]
        .as_array()
        .ok_or_else(|| io::Error::other("missing batch"))?
    {
        let profile = item["envelope"]["observation"]
            .get("vertical_profile")
            .is_some();
        let op = if profile {
            "receive_profile"
        } else {
            "receive"
        };
        let mut request =
            json!({"op":op,"envelope":item["envelope"],"vc":item["vc"],"relay":!profile});
        if let Some(priority) = item.get("priority") {
            request["priority"] = priority.clone();
        }
        let ack = call(peer, &request);
        assert_eq!(ack["outcome"], outcome, "{ack}");
        assert_eq!(ack["receipt_node_id"], "peer");
        assert_eq!(ack["content_digest"], item["content_digest"]);
        assert_eq!(ack["durable"], peer.store.durable());
        receipts.push(json!({"wal_item_id":item["wal_item_id"],"content_digest":ack["content_digest"],"peer_durable":ack["durable"]}));
    }
    Ok(commit_request(&receipts))
}

#[test]
fn peer_aborts_before_durable_receipt_and_all_items_can_be_retried() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut sender = dir.open(None)?;
    let peek_request = json!({"op":"peek_drain"});
    let wal = dir.0.join("wal.ndjson");
    assert_eq!(
        ok(&mut sender, &peek_request),
        json!({"ok":true,"items":[],"deferred_len":0,"pending_len":0})
    );
    assert!(fs::read(&wal)?.is_empty());
    ok(&mut sender, &obs(1));
    ok(&mut sender, &cast());
    ok(&mut sender, &obs(2));
    let batch = ok(&mut sender, &peek_request);
    assert_eq!(batch["pending_len"], 3);
    let memory = DurableStoreAndForward::open(
        None,
        Config {
            capacity: 3,
            replay_window_cap: 4,
            retention_ms: None,
        },
    )?;
    let mut peer = NodeState::configured(memory, "peer".into(), true);
    let unconfirmed = deliver(&mut peer, &batch, "accepted")?;
    drop(peer);
    let before = fs::read(&wal)?;
    assert_eq!(
        call(&mut sender, &unconfirmed)["error"],
        "peer receipt is not durable"
    );
    assert_eq!(fs::read(&wal)?, before);
    drop(sender);

    let mut sender = dir.open(None)?;
    assert_eq!(sender.store.stats()["in_flight_len"], 3);
    let retry = ok(&mut sender, &peek_request);
    assert_eq!(retry, batch);
    let dest = Dir::new()?;
    let mut peer = NodeState::configured(dest.open(None)?.store, "peer".into(), true);
    let confirmed = deliver(&mut peer, &retry, "accepted")?;
    assert_eq!(ok(&mut sender, &confirmed)["committed_count"], 3);
    assert_eq!(sender.store.stats()["pending_len"], 0);
    assert_eq!(
        peer.observations(0)["items"].as_array().map(Vec::len),
        Some(3)
    );
    drop(peer);
    let mut peer = NodeState::configured(dest.open(None)?.store, "peer".into(), true);
    assert_eq!(deliver(&mut peer, &retry, "rejected_duplicate")?, confirmed);
    Ok(())
}

#[test]
fn lost_ack_and_sender_process_kill_before_commit_replay_exactly_once()
-> Result<(), Box<dyn std::error::Error>> {
    use std::{
        io::{BufRead, BufReader},
        process::{Command, Stdio},
    };
    let dir = Dir::new()?;
    let dest = Dir::new()?;
    let mut peer = NodeState::configured(dest.open(None)?.store, "peer".into(), true);
    let mut child = Command::new(env!("CARGO_BIN_EXE_musubi-node"))
        .args([
            "--stdio",
            "--capacity",
            "3",
            "--replay-window-cap",
            "4",
            "--state-dir",
        ])
        .arg(&dir.0)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut input = child.stdin.take().ok_or("missing stdin")?;
    let mut output = BufReader::new(child.stdout.take().ok_or("missing stdout")?);
    let peek_request = json!({"op":"peek_drain"});
    let mut batch = Value::Null;
    for request in [
        json!({"op":"link","state":"down"}),
        obs(1),
        cast(),
        json!({"op":"link","state":"up"}),
        obs(2),
        peek_request.clone(),
    ] {
        writeln!(input, "{request}")?;
        let mut line = String::new();
        output.read_line(&mut line)?;
        batch = serde_json::from_str(&line)?;
        assert_eq!(batch["ok"], true, "{batch}");
    }
    assert_eq!(batch["pending_len"], 3);
    let lost = deliver(&mut peer, &batch, "accepted")?;
    // No acknowledgement reaches the sender before the process is killed.
    child.kill()?;
    child.wait()?;
    let mut sender = dir.open(None)?;
    assert_eq!(sender.store.stats()["in_flight_len"], 3);
    let retry = ok(&mut sender, &peek_request);
    assert_eq!(retry, batch);
    let ack = deliver(&mut peer, &retry, "rejected_duplicate")?;
    assert_eq!(ack, lost);
    let observations = peer.observations(0);
    let rows = observations["items"]
        .as_array()
        .ok_or("missing observations")?;
    assert_eq!(rows.len(), 3);
    for (i, row) in rows.iter().enumerate() {
        assert_eq!(row["envelope"], batch["items"][i]["envelope"]);
    }
    assert_eq!(peer.store.stats()["duplicates_rejected"], 3);
    let receipts = ack["receipts"].as_array().ok_or("missing receipts")?;
    // A partial commit can remove a held item and a newer item out of order.
    let partial = commit_request(&[
        receipts[2].clone(),
        receipts[1].clone(),
        receipts[1].clone(),
    ]);
    assert_eq!(ok(&mut sender, &partial)["committed_count"], 2);
    assert_eq!(sender.observations(0)["stats"]["held_count"], 1);
    assert_eq!(sender.store.stats()["in_flight_len"], 1);
    drop(sender);
    let mut sender = dir.open(None)?;
    let result = ok(&mut sender, &ack);
    assert_eq!(
        result,
        json!({"ok":true,"peer_node_id":"peer","committed_count":1,
        "already_committed_count":2,"pending_len":0})
    );
    drop(sender);
    for _ in 0..2 {
        let mut sender = dir.open(None)?;
        let wal = dir.0.join("wal.ndjson");
        let before = fs::read(&wal)?;
        let result = ok(&mut sender, &ack);
        assert_eq!(result["committed_count"], 0);
        assert_eq!(result["already_committed_count"], 3);
        assert_eq!(fs::read(wal)?, before);
        assert_eq!(sender.store.stats()["drained_total"], 3);
        assert_eq!(sender.store.stats()["in_flight_len"], 0);
        assert_eq!(sender.observations(0)["stats"]["replayed_total"], 2);
        ok(&mut sender, &json!({"op":"compact"}));
    }
    Ok(())
}

#[test]
fn invalid_receipt_batches_leave_wal_and_queue_untouched() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    ok(&mut node, &obs(1));
    ok(&mut node, &obs(2));
    let batch = ok(&mut node, &json!({"op":"peek_drain"}));
    let first = receipt(&batch["items"][0]);
    let second = receipt(&batch["items"][1]);
    let wal = dir.0.join("wal.ndjson");
    let before = fs::read(&wal)?;
    let stats = node.store.stats();
    let mut blank = commit_request(&[]);
    blank["peer_node_id"] = json!("  ");
    assert_eq!(call(&mut node, &blank)["error"], "peer_node_id required");
    for (field, value, error) in [
        ("wal_item_id", json!(0), "invalid wal_item_id"),
        ("wal_item_id", json!(99), "unknown or evicted wal_item_id"),
        (
            "content_digest",
            json!("A".repeat(64)),
            "invalid receipt content_digest",
        ),
        (
            "content_digest",
            json!("a".repeat(63)),
            "invalid receipt content_digest",
        ),
        (
            "content_digest",
            json!("g".repeat(64)),
            "invalid receipt content_digest",
        ),
        (
            "content_digest",
            first["content_digest"].clone(),
            "receipt digest mismatch",
        ),
        (
            "wal_item_id",
            first["wal_item_id"].clone(),
            "conflicting drain receipts",
        ),
        ("peer_durable", json!(false), "peer receipt is not durable"),
    ] {
        let mut bad = second.clone();
        bad[field] = value;
        let result = call(&mut node, &commit_request(&[first.clone(), bad]));
        assert_eq!(result["mark"], "INVALID");
        assert_eq!(result["error"], error);
    }
    let mut extra = second;
    extra["unexpected"] = json!(true);
    assert_eq!(call(&mut node, &commit_request(&[extra]))["ok"], false);
    assert_eq!(fs::read(wal)?, before);
    assert_eq!(node.store.stats(), stats);
    assert_eq!(
        ok(&mut node, &json!({"op":"drain"}))["items"],
        batch["items"]
    );
    assert_eq!(node.store.stats()["in_flight_len"], 0);
    assert_eq!(
        call(&mut node, &commit_request(&[first]))["error"],
        "unknown or evicted wal_item_id"
    );
    Ok(())
}

#[test]
fn eviction_protects_in_flight_items_even_when_all_are_in_flight() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    let peek_request = json!({"op":"peek_drain"});
    let mut q = obs(1);
    q["priority"] = json!(3);
    ok(&mut node, &q);
    let protected = ok(&mut node, &peek_request);
    let first = &protected["items"][0];
    assert_eq!(first["wal_item_id"], 1);
    ok(&mut node, &json!({"op":"compact"}));
    drop(node);
    let mut node = dir.open(None)?;
    assert_eq!(node.store.stats()["in_flight_len"], 1);
    for (i, lane) in [(2, 1), (3, 2), (4, 1)] {
        let mut q = obs(i);
        q["priority"] = json!(lane);
        ok(&mut node, &q);
    }
    drop(node);
    let mut node = dir.open(None)?;
    let batch = ok(&mut node, &peek_request);
    assert_eq!(&batch["items"][0], first);
    assert_eq!(batch["items"][1]["wal_item_id"], 2);
    assert_eq!(batch["items"][2]["wal_item_id"], 4);
    assert_eq!(node.store.stats()["in_flight_len"], 3);
    let mut urgent = obs(5);
    urgent["priority"] = json!(0);
    assert_eq!(call(&mut node, &urgent)["outcome"], "rejected_priority");
    assert_eq!(node.store.stats()["in_flight_len"], 3);
    assert_eq!(node.store.stats()["evicted_total"], 1);
    assert_eq!(ok(&mut node, &peek_request), batch);
    assert_eq!(
        ok(&mut node, &commit_request(&[receipt(first)]))["committed_count"],
        1
    );
    Ok(())
}

#[test]
fn committed_receipts_age_out_without_reusing_ids() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut requests = Vec::new();
    for i in 1..=5 {
        let mut node = dir.open(None)?;
        ok(&mut node, &obs(i));
        let batch = ok(&mut node, &json!({"op":"peek_drain"}));
        let item = &batch["items"][0];
        assert_eq!(item["wal_item_id"], i);
        let request = commit_request(&[receipt(item)]);
        ok(&mut node, &request);
        requests.push(request);
        ok(&mut node, &json!({"op":"compact"}));
    }
    let mut node = dir.open(None)?;
    assert_eq!(
        call(&mut node, &requests[0])["error"],
        "unknown or evicted wal_item_id"
    );
    for req in &requests[1..] {
        assert_eq!(ok(&mut node, req)["already_committed_count"], 1);
    }
    let mut wrong = requests[1].clone();
    wrong["receipts"][0]["content_digest"] = requests[0]["receipts"][0]["content_digest"].clone();
    assert_eq!(
        call(&mut node, &wrong)["error"],
        "unknown or evicted wal_item_id"
    );
    assert_eq!(node.store.stats()["drained_total"], 5);
    Ok(())
}

#[test]
fn legacy_snapshot_assigns_ids_before_replaying_new_wal() -> Result<(), Box<dyn std::error::Error>>
{
    use sha2::{Digest, Sha256};
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    ok(&mut node, &obs(1));
    ok(&mut node, &cast());
    ok(&mut node, &json!({"op":"compact"}));
    drop(node);
    let path = dir.0.join("snapshot.json");
    let mut snapshot: Value = serde_json::from_slice(&fs::read(&path)?)?;
    let mut payload: Value =
        serde_json::from_str(snapshot["payload"].as_str().ok_or("missing payload")?)?;
    let state = payload["state"].as_object_mut().ok_or("missing state")?;
    for field in ["next_item_id", "in_flight_ids", "committed_receipts"] {
        state.remove(field);
    }
    for item in state["pending"].as_array_mut().ok_or("missing pending")? {
        item.as_object_mut()
            .ok_or("missing item")?
            .remove("wal_item_id");
    }
    let payload = payload.to_string();
    snapshot["sha256"] = json!(format!("{:x}", Sha256::digest(payload.as_bytes())));
    snapshot["payload"] = json!(payload);
    fs::write(path, format!("{snapshot}\n"))?;

    let mut node = dir.open(None)?;
    ok(&mut node, &obs(3));
    let batch = ok(&mut node, &json!({"op":"peek_drain"}));
    for i in 0..3 {
        assert_eq!(batch["items"][i]["wal_item_id"], i + 1);
    }
    ok(&mut node, &commit_request(&[receipt(&batch["items"][0])]));
    drop(node);
    let mut node = dir.open(None)?;
    assert_eq!(node.store.stats()["in_flight_len"], 2);
    ok(&mut node, &obs(4));
    let recovered = ok(&mut node, &json!({"op":"peek_drain"}));
    assert_eq!(recovered["items"][0], batch["items"][1]);
    assert_eq!(recovered["items"][1], batch["items"][2]);
    assert_eq!(recovered["items"][2]["wal_item_id"], 4);
    Ok(())
}

#[test]
fn down_peek_and_invalid_commit_never_append_even_when_prune_is_due() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(Some(0))?;
    ok(&mut node, &json!({"op":"link","state":"down"}));
    let stored = ok(&mut node, &obs(1));
    let wal = dir.0.join("wal.ndjson");
    let before = fs::read(&wal)?;
    assert_eq!(
        ok(&mut node, &json!({"op":"peek_drain"})),
        json!({"ok":true,"items":[],"deferred_len":0,"pending_len":1})
    );
    let expired =
        json!({"wal_item_id":1,"content_digest":stored["content_digest"],"peer_durable":true});
    assert_eq!(
        call(&mut node, &commit_request(&[expired]))["error"],
        "unknown or evicted wal_item_id"
    );
    assert_eq!(fs::read(wal)?, before);
    assert_eq!(node.store.stats()["pending_len"], 1);
    assert_eq!(ok(&mut node, &json!({"op":"stats"}))["expired_total"], 1);
    Ok(())
}

#[test]
fn budgeted_summary_precedes_concurrent_cutout_and_defers_it_durably() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    let mut chunk = obs(1);
    chunk["priority"] = json!(3);
    chunk["vc"] = json!({"camera":1});
    chunk["mode"] = json!("cutout".repeat(256));
    let mut summary = obs(2);
    summary["priority"] = json!(1);
    summary["vc"] = json!({"coverage":1});
    ok(&mut node, &chunk);
    ok(&mut node, &summary);
    for field in ["max_items", "max_bytes"] {
        assert_eq!(
            call(&mut node, &json!({"op":"peek_drain", field:0}))["error"],
            "peek_drain budget must be positive"
        );
    }
    let small = ok(&mut node, &json!({"op":"peek_drain","max_bytes":1024}));
    assert_eq!(small["pending_len"], 2);
    assert_eq!(small["deferred_len"], 1);
    let first = &small["items"][0];
    assert_eq!(first["priority"], 1);
    assert_eq!(first["wal_item_id"], 2);
    let size = serde_json::to_vec(first)?.len();
    assert_eq!(
        ok(&mut node, &json!({"op":"peek_drain","max_bytes":size})),
        small
    );
    assert_eq!(
        ok(&mut node, &json!({"op":"peek_drain","max_bytes":size-1}))["deferred_len"],
        2
    );
    assert_eq!(
        ok(&mut node, &json!({"op":"peek_drain","max_items":1})),
        small
    );
    assert_eq!(node.store.stats()["in_flight_len"], 1);
    ok(&mut node, &commit_request(&[receipt(first)]));
    drop(node);
    let mut node = dir.open(None)?;
    assert_eq!(node.store.stats()["in_flight_len"], 0);
    let rest = ok(&mut node, &json!({"op":"peek_drain"}));
    assert_eq!(rest["deferred_len"], 0);
    assert_eq!(rest["items"][0]["priority"], 3);
    assert_eq!(
        ok(&mut node, &commit_request(&[receipt(&rest["items"][0])]))["pending_len"],
        0
    );
    Ok(())
}

#[test]
fn causal_predecessor_cannot_be_overtaken_by_a_higher_lane() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut node = dir.open(None)?;
    for (seq, lane) in [(2, 1), (1, 3)] {
        let mut q = obs(seq);
        q["vc"] = json!({"source":seq});
        q["priority"] = json!(lane);
        ok(&mut node, &q);
    }
    let batch = ok(&mut node, &json!({"op":"peek_drain"}));
    assert_eq!(batch["items"][0]["priority"], 3);
    assert_eq!(batch["items"][1]["priority"], 1);
    Ok(())
}

#[test]
fn concurrent_subprocess_spawn_does_not_block_store_reopen()
-> Result<(), Box<dyn std::error::Error>> {
    use std::{
        process::{Command, Stdio},
        sync::{
            Arc,
            atomic::{AtomicBool, Ordering},
        },
        thread,
    };
    let dir = Dir::new()?;
    let exe = std::env::current_exe()?;
    let done = Arc::new(AtomicBool::new(false));
    let worker_done = Arc::clone(&done);
    let spawner = thread::spawn(move || -> io::Result<()> {
        while !worker_done.load(Ordering::Relaxed) {
            let status = Command::new(&exe)
                .args(["--exact", "__musubi_noop_flock_spawn_probe__"])
                .stdin(Stdio::null())
                .stdout(Stdio::null())
                .stderr(Stdio::null())
                .status()?;
            assert!(status.success());
        }
        Ok(())
    });
    for i in 0..120 {
        let mut node = dir.open(None)?;
        if i % 16 == 0 {
            ok(&mut node, &obs(i));
            ok(&mut node, &json!({"op":"compact"}));
        }
        drop(node);
    }
    done.store(true, Ordering::Relaxed);
    spawner.join().map_err(|_| "spawner thread panicked")??;
    Ok(())
}

fn concurrent_capture_requests() -> [Value; 6] {
    let mut bulk = obs(1);
    bulk["mode"] = json!("bulk".repeat(1024));
    bulk["priority"] = json!(3);
    let mut frame = obs(1);
    frame["spatial_keyframe"] = json!({
        "keyframe_id":"current","subject_id":"rig","sensor_id":"eye","modality":"optical_rgb",
        "sof_monotonic_ns":23,"clock_synced":true,"captured_utc_ms":100,"clock_max_error_ms":1,
        "lat_deg":12.5,"lon_deg":5,"alt_m":20,"vertical_datum":"relative_home",
        "roll_deg":0,"pitch_deg":0,"yaw_deg":5,"mount_roll_deg":0,"mount_pitch_deg":-90,
        "mount_yaw_deg":0,"hfov_deg":70,"vfov_deg":45,"pos_sigma_m":0.5,"alt_sigma_m":1,
        "att_sigma_deg":0.1,"artifact_sha256_hex":"ab".repeat(32),"artifact_length_bytes":4096
    });
    let mut conclusion = obs(1);
    conclusion["observability"] = json!({
        "subject_id":"rig","sensor_id":"eye","modality":"optical_rgb","pipeline_modality":"optical_rgb",
        "radiometric_basis":"not_applicable","requires_quantitative_temperature":false,
        "nuc_state":"not_applicable","sof_monotonic_ns":23,"time_coupled":true,
        "thermal_contrast_collapsed":false,"window_fouling_or_wetting":false,"self_occluded":false,
        "candidate_count":0,"disposition":"abstain"
    });
    let mut diff = obs(1);
    diff["spatial_diff"] = json!({
        "region_id":"cell","region_kind":"area_cell","observability":conclusion["observability"],
        "baseline":{"baseline_id":"old","source_kind":"prior_survey","edition":"v1","sha256_hex":"01".repeat(32)},
        "observed_coverage_permille":500,"shadow_or_seasonal_ambiguity":false,
        "baseline_staleness_suspected":false,"change_candidate_count":0,"disposition":"abstain"
    });
    let mut loss = obs(1);
    loss["keyframe_eviction"] = json!({
        "spool_id":"spool","subject_id":"rig","sensor_id":"eye","evicted_ids":["a","b"],
        "evicted_count":2,"window_start_monotonic_ns":1,"window_end_monotonic_ns":22,
        "freed_bytes":8192,"reason":"retention-ttl-expired"
    });
    let mut alarm = obs(2);
    alarm["priority"] = json!(0);
    let mut requests = [bulk, frame, conclusion, diff, loss, alarm];
    for (i, q) in requests.iter_mut().enumerate() {
        // Independent producers: lane priority only orders causally ready items.
        q["vc"] = json!({i.to_string():1});
        q["time_confidence"] = json!(1);
        q["sigma_m"] = json!(1);
    }
    requests
}

fn crash_after_capture(dir: &Dir) -> Result<(), Box<dyn std::error::Error>> {
    use std::{
        io::{BufRead, BufReader},
        process::{Command, Stdio},
    };
    let mut child = Command::new(env!("CARGO_BIN_EXE_musubi-node"))
        .args([
            "--stdio",
            "--capacity",
            "8",
            "--replay-window-cap",
            "16",
            "--state-dir",
        ])
        .arg(&dir.0)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .spawn()?;
    let mut input = child.stdin.take().ok_or("missing stdin")?;
    let mut output = BufReader::new(child.stdout.take().ok_or("missing stdout")?);
    for q in
        std::iter::once(json!({"op":"link","state":"down"})).chain(concurrent_capture_requests())
    {
        writeln!(input, "{q}")?;
        let mut line = String::new();
        output.read_line(&mut line)?;
        let result: Value = serde_json::from_str(&line)?;
        assert_eq!(result["ok"], true, "{result}");
    }
    child.kill()?;
    child.wait()?;
    Ok(())
}

fn capture_node(dir: &Dir, id: &str) -> io::Result<NodeState> {
    let store = DurableStoreAndForward::open(
        Some(&dir.0),
        Config {
            capacity: 8,
            replay_window_cap: 16,
            retention_ms: None,
        },
    )?;
    Ok(NodeState::configured(store, id.into(), true))
}

#[test]
fn budgeted_capture_replays_loss_once_after_crash_and_lost_receipts()
-> Result<(), Box<dyn std::error::Error>> {
    let dir = Dir::new()?;
    let dest = Dir::new()?;
    crash_after_capture(&dir)?;
    let mut sender = capture_node(&dir, "source")?;
    let mut peer = capture_node(&dest, "peer")?;
    let one_item = json!({"op":"peek_drain","max_items":1});
    assert_eq!(ok(&mut sender, &one_item)["items"], json!([]));
    ok(&mut sender, &json!({"op":"link","state":"up"}));
    for (id, lane, field) in [
        (6, 0, "platform_id"),
        (3, 1, "observability"),
        (4, 1, "spatial_diff"),
        (5, 1, "keyframe_eviction"),
        (2, 2, "spatial_keyframe"),
        (1, 3, "mode"),
    ] {
        let batch = ok(&mut sender, &one_item);
        assert_eq!(batch["items"].as_array().map(Vec::len), Some(1));
        let item = &batch["items"][0];
        assert_eq!(item["wal_item_id"], id);
        assert_eq!(item["priority"].as_u64().unwrap_or(2), lane);
        let env = &item["envelope"];
        assert!(env["observation"].get(field).is_some());
        let bytes = serde_json::to_vec(item)?.len();
        let short = ok(&mut sender, &json!({"op":"peek_drain","max_bytes":bytes-1}));
        assert_eq!(short["items"], json!([]));
        assert_eq!(
            ok(&mut sender, &json!({"op":"peek_drain","max_bytes":bytes})),
            batch
        );
        if lane == 2 || field == "keyframe_eviction" {
            let mut forged = env.clone();
            if lane == 2 {
                forged["observation"][field]["hfov_deg"] = json!(71);
            } else {
                assert_eq!(env["mark"]["reason_code"], "keyframe-p3-evicted");
                forged["observation"][field]["freed_bytes"] = json!(1);
            }
            let r = call(
                &mut peer,
                &json!({"op":"receive","envelope":forged,"vc":item["vc"]}),
            );
            assert_eq!(r["error"], "MARK mismatch");
        }
        let lost = deliver(&mut peer, &batch, "accepted")?;
        drop(sender);
        drop(peer);
        sender = capture_node(&dir, "source")?;
        peer = capture_node(&dest, "peer")?;
        let retry = ok(&mut sender, &one_item);
        assert_eq!(retry, batch);
        let ack = deliver(&mut peer, &retry, "rejected_duplicate")?;
        assert_eq!(ack, lost);
        assert_eq!(ok(&mut sender, &ack)["committed_count"], 1);
        assert_eq!(ok(&mut sender, &ack)["already_committed_count"], 1);
    }
    assert_eq!(sender.store.stats()["pending_len"], 0);
    assert_eq!(peer.store.stats()["duplicates_rejected"], 6);
    let received = ok(&mut peer, &json!({"op":"peek_drain"}));
    let rows = received["items"]
        .as_array()
        .ok_or("missing received rows")?;
    assert_eq!(rows.len(), 6);
    assert_eq!(
        rows.iter()
            .map(|row| row["priority"].as_u64().unwrap_or(2))
            .collect::<Vec<_>>(),
        [0, 1, 1, 1, 2, 3]
    );
    let losses: Vec<_> = rows
        .iter()
        .filter_map(|item| item["envelope"]["observation"].get("keyframe_eviction"))
        .collect();
    assert_eq!(losses.len(), 1);
    assert_eq!(losses[0]["evicted_count"], 2);
    assert_eq!(losses[0]["freed_bytes"], 8192);
    Ok(())
}

#[test]
fn exclusive_store_reopens_and_appends_at_zero_after_compaction() -> io::Result<()> {
    let parent = Dir::new()?;
    let dir = Dir(parent.0.join("new-store"));
    let mut node = dir.open(None)?;
    assert!(dir.0.join("store.lock").is_file());
    let error = dir
        .open(None)
        .err()
        .ok_or_else(|| io::Error::other("second writer admitted"))?;
    assert!(error.to_string().contains("cannot lock state directory"));
    let wal = dir.0.join("wal.ndjson");
    ok(&mut node, &obs(1));
    assert!(fs::metadata(&wal)?.len() > 0);
    ok(&mut node, &json!({"op":"compact"}));
    assert_eq!(fs::metadata(&wal)?.len(), 0);
    ok(&mut node, &obs(2));
    assert!(fs::read(&wal)?.starts_with(b"{"));
    drop(node);
    let mut reopened = dir.open(None)?;
    assert_eq!(reopened.store.stats()["pending_len"], 2);
    ok(&mut reopened, &json!({"op":"compact"}));
    drop(reopened);
    assert_eq!(dir.open(None)?.store.stats()["pending_len"], 2);
    Ok(())
}

fn handling_request(domain: &str) -> Value {
    json!({"op":"ingest","platform_id":"station","lat_deg":1,"lon_deg":5,"observed_at_us":1000,
        "received_at_ms":42,"sigma_m":1,"platform_domain":domain,"priority":3,
        "data_handling_profile":"unspecified",
        "redaction_lineage":{
            "redaction_id":"r","platform_domain":domain,"parent_observation_digest":"0".repeat(64),
            "parent_artifact_sha256_hex":"1".repeat(64),"derived_artifact_sha256_hex":"2".repeat(64),
            "transform_kind":"spatial_mask","tool_or_model_id":"mask","tool_version":"1",
            "config_digest":"3".repeat(64),"applied_scope":"frame","generated_at_utc_ms":1,
            "handling_profile_before":"civil_restricted_pii","handling_profile_after":"civil_open"},
        "retention_hold":{
            "hold_id":"h","platform_domain":domain,"policy_id":"policy","reason":"incident_investigation",
            "authorized_role":"incident_commander","authorization_signature_hex":"a".repeat(64),
            "window_start_utc_ms":1,"window_end_utc_ms":1,"target_artifact_digests":["a".repeat(64)],
            "created_at_utc_ms":1,"expires_at_utc_ms":2},
        "purge_audit":{
            "purge_id":"p","platform_domain":domain,"purge_basis":"authorized_post_mission_purge",
            "policy_id":"policy","handling_profile":"critical_infrastructure","authorized_role":"privacy_officer",
            "authorization_signature_hex":"b".repeat(128),"terminal_rest_confirmed":true,
            "active_retention_hold_overlap":false,"purged_artifact_digests":["c".repeat(64)],
            "purged_bytes":15,"storage_verified_unlinked":true,"unmanaged_external_media_remaining":["card"],
            "executed_at_utc_ms":3},
        "media_stream_anchor":{
            "stream_session_id":"session","platform_domain":domain,"sensor_id":"cam","modality":"optical_rgb",
            "transport_kind":"recorded_clip_pull","handling_profile":"civil_open","clock_synced":false,
            "pose_binding_status":"clock_unsynced_abstain","window_start_utc_ms":1,"window_end_utc_ms":9,
            "frame_count":4,"allocated_media_kbps":0,"preemption_state":"paused_for_priority_preemption",
            "preempted_duration_ms":5,"linked_keyframe_digests":["e".repeat(64)],
            "clip_artifact_sha256_hex":"d".repeat(64)}})
}

const HANDLING_FIELDS: [&str; 5] = [
    "data_handling_profile",
    "redaction_lineage",
    "retention_hold",
    "purge_audit",
    "media_stream_anchor",
];

#[test]
fn legacy_contact_seal_omits_absent_handling_fields() -> io::Result<()> {
    let mut request = json!({"op":"ingest","platform_id":"station","lat_deg":1,"lon_deg":5,
        "observed_at_us":1000,"received_at_ms":42,"sigma_m":1,"boot_epoch":7,"task_refs":["task-1"],
        "platform_domain":"ground","platform_contact_state":{"contact_state":"unknown","confirmation_basis":"unmeasured"}});
    for explicit_null in [false, true] {
        if explicit_null {
            for field in HANDLING_FIELDS {
                request[field] = Value::Null;
            }
        }
        let dir = Dir::new()?;
        let mut n = dir.open(None)?;
        assert_eq!(
            ok(&mut n, &request)["content_digest"],
            "7844689bfc71c66b158858ef6f0871d1db4dcdf35edc22c8f4bf33c765782279"
        );
        let row = n.observations(0);
        for field in HANDLING_FIELDS {
            assert!(
                row["items"][0]["envelope"]["observation"]
                    .get(field)
                    .is_none()
            );
        }
    }
    Ok(())
}

#[test]
fn handling_wal_and_relay_preserve_priority_and_seal() -> io::Result<()> {
    for domain in ["air", "ground", "surface", "subsurface", "space"] {
        let dir = Dir::new()?;
        let dest = Dir::new()?;
        let mut n = capture_node(&dir, "source")?;
        let mut peer = capture_node(&dest, "peer")?;
        let full = handling_request(domain);
        for field in HANDLING_FIELDS {
            let mut request = full.clone();
            for other in HANDLING_FIELDS {
                if other != field {
                    request[other] = Value::Null;
                }
            }
            ok(&mut n, &request);
        }
        let mut urgent = full.clone();
        urgent["priority"] = json!(0);
        ok(&mut n, &urgent);
        let before = ok(&mut n, &json!({"op":"peek_drain"}));
        drop(n);
        let mut n = capture_node(&dir, "source")?;
        let batch = ok(&mut n, &json!({"op":"drain"}));
        assert_eq!(before["items"], batch["items"]);
        for (i, lane) in [3, 1, 1, 1, 2, 0].iter().enumerate() {
            let item = &batch["items"][i];
            assert_eq!(item["priority"].as_u64().unwrap_or(2), *lane);
            let env = &item["envelope"];
            if i == 5 {
                assert_eq!(env["observation"]["retention_hold"]["hold_cleared"], false);
                assert_eq!(
                    env["mark"]["reason_code"],
                    "handling-profile-unspecified|unmanaged-external-media-present|media-clock-unsynced-abstain"
                );
            }
            let relay =
                json!({"op":"receive","envelope":env,"vc":item["vc"],"priority":3,"relay":true});
            if let Some(field) = HANDLING_FIELDS.get(i) {
                let mut forged = relay.clone();
                let r = &mut forged["envelope"]["observation"][*field];
                match *field {
                    "redaction_lineage" => r["tool_version"] = json!("2"),
                    "retention_hold" => r["expires_at_utc_ms"] = json!(3),
                    "purge_audit" => r["purged_bytes"] = json!(16),
                    "media_stream_anchor" => r["frame_count"] = json!(5),
                    _ => *r = json!("civil_open"),
                }
                assert_eq!(call(&mut peer, &forged)["error"], "MARK mismatch");
            }
            assert_eq!(
                ok(&mut peer, &relay)["content_digest"],
                item["content_digest"]
            );
        }
        drop(peer);
        let mut peer = capture_node(&dest, "peer")?;
        let items = ok(&mut peer, &json!({"op":"drain"}));
        for (i, lane) in [3, 1, 1, 1, 2, 1].iter().enumerate() {
            assert_eq!(items["items"][i]["priority"].as_u64().unwrap_or(2), *lane);
            assert_eq!(items["items"][i]["envelope"], batch["items"][i]["envelope"]);
        }
    }
    Ok(())
}

#[test]
fn handling_failures_leave_wal_and_feed_untouched() -> io::Result<()> {
    let dir = Dir::new()?;
    let mut n = dir.open(None)?;
    let wal = dir.0.join("wal.ndjson");
    let before = fs::read(&wal)?;
    for domain in ["air", "ground", "surface", "subsurface", "space"] {
        for (field, key, value, reason) in [
            (
                "redaction_lineage",
                "derived_artifact_sha256_hex",
                json!("1".repeat(64)),
                "redaction-lineage-invalid",
            ),
            (
                "redaction_lineage",
                "handling_profile_before",
                json!("controlled_defense"),
                "controlled-defense-downgrade-forbidden",
            ),
            (
                "retention_hold",
                "expires_at_utc_ms",
                json!(1),
                "retention-hold-invalid",
            ),
            (
                "retention_hold",
                "authorization_signature_hex",
                json!("A".repeat(64)),
                "retention-hold-invalid",
            ),
            (
                "purge_audit",
                "active_retention_hold_overlap",
                json!(true),
                "purge-blocked-by-retention-hold",
            ),
            (
                "purge_audit",
                "terminal_rest_confirmed",
                json!(false),
                "purge-in-flight-forbidden",
            ),
            (
                "purge_audit",
                "authorized_role",
                Value::Null,
                "purge-audit-invalid",
            ),
            (
                "purge_audit",
                "storage_verified_unlinked",
                json!(false),
                "purge-audit-invalid",
            ),
            (
                "media_stream_anchor",
                "allocated_media_kbps",
                json!(1),
                "media-preemption-nonzero-kbps",
            ),
            (
                "media_stream_anchor",
                "pose_binding_status",
                json!("clock_synced_bound"),
                "media-unsynced-pose-claim",
            ),
            (
                "media_stream_anchor",
                "clip_artifact_sha256_hex",
                Value::Null,
                "media-clip-digest-missing",
            ),
            (
                "media_stream_anchor",
                "linked_keyframe_digests",
                json!(["bad"]),
                "media-stream-anchor-invalid",
            ),
        ] {
            let mut request = handling_request(domain);
            request[field][key] = value;
            let response = call(&mut n, &request);
            assert_eq!(response["error"], reason, "{response}");
            assert_eq!(response["mark"], "INVALID");
        }
        let mut request = handling_request(domain);
        request["data_handling_profile"] = json!("undeclared");
        assert_eq!(call(&mut n, &request)["mark"], "INVALID");
    }
    assert_eq!(n.observations(0)["items"], json!([]));
    assert_eq!(fs::read(wal)?, before);
    drop(n);
    assert_eq!(dir.open(None)?.store.stats()["pending_len"], 0);
    Ok(())
}
