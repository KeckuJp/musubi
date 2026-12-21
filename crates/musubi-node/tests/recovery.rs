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
    let item = items["items"][0].clone();
    let destination_dir = Dir::new()?;
    let mut dest = destination_dir.open(None)?;
    let mut received = ok(
        &mut dest,
        &json!({"op":"receive","envelope":item["envelope"],"vc":item["vc"]}),
    );
    assert_eq!(
        received
            .as_object_mut()
            .and_then(|obj| obj.remove("relayed")),
        Some(json!(true))
    );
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
