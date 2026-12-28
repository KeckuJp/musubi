#![forbid(unsafe_code)]
//! End-to-end `musubi-node` tests for:
//! 1. System A: DDIL link-state transitions (`Nominal` / `Degraded` / `Limited` / `Intermittent` / `Denied`),
//!    durable WAL queueing & crash/restart recovery, replay deduplication, `VectorClock` `OrderUnknown`,
//!    recovery drain, and `link-*` `Mark.reason_code` wiring with valid finite `sigma_m >= 0` fixed
//!    (zero `field-missing:sigma` mixing) across `Subsurface`, `Air`, `Ground`, and `Surface`.
//! 2. System B: `sigma_m` quality anomalies (`None` -> `DEGRADED` + `field-missing:sigma`, `< 0` &
//!    non-finite -> `INVALID`, `>= 0.0` -> `OK` + `sigma_m:{val}` provenance) under fixed `Nominal` link
//!    (zero `link-*` tokens).
//! 3. Subsurface downstream JSON contract: `musubi-node` JSON outputs (`ingest`, `observations`, `drain`,
//!    peer `receive`, `ingest_profile`, `receive_profile`) preserve `Subsurface` `OK`, `DEGRADED`, and
//!    `INVALID` envelopes/responses without silent drop or mutation.
//! 4. Physical observability survives WAL recovery and peer verification.

use musubi_core::ddil::{
    DdilProfile, apply_ddil_profile_to_mark, ddil_behavior, order_unknown_fires,
};
use musubi_node::{
    durable_store::{Config, DurableStoreAndForward},
    protocol::NodeState,
};
use musubi_types::MarkStatus;
use serde_json::{Value, json};
use std::{
    fs, io,
    path::PathBuf,
    sync::atomic::{AtomicU64, Ordering},
};

struct TempStateDir(PathBuf);

impl TempStateDir {
    fn new() -> io::Result<Self> {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let path = std::env::temp_dir().join(format!(
            "musubi-node-ddil-subsurface-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path)?;
        Ok(Self(path))
    }

    fn open_node(&self, node_id: &str) -> io::Result<NodeState> {
        let store = DurableStoreAndForward::open(
            Some(&self.0),
            Config {
                capacity: 32,
                replay_window_cap: 64,
                retention_ms: None,
            },
        )?;
        Ok(NodeState::configured(store, node_id.to_string(), true))
    }
}

impl Drop for TempStateDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn call(node: &mut NodeState, req: &Value) -> Value {
    node.handle(req.to_string().as_bytes())
}

fn call_ok(node: &mut NodeState, req: &Value) -> Value {
    let resp = call(node, req);
    assert_eq!(resp["ok"], true, "unexpected failure: {resp}");
    resp
}

fn uxv_ingest_request(
    domain: &str,
    platform_id: &str,
    observed_at_us: i64,
    sigma_m: Option<f64>,
    vc: Option<Value>,
) -> Value {
    let alt_m = if domain == "subsurface" { -75.5 } else { 42.0 };
    let mut obj = json!({
        "op": "ingest",
        "platform_id": platform_id,
        "platform_domain": domain,
        "lat_deg": 34.987_654,
        "lon_deg": 138.456_789,
        "alt_m": alt_m,
        "alt_datum": "MSL",
        "clock_basis": "gnss_utc",
        "mode": "SURVEY",
        "observed_at_us": observed_at_us,
        "received_at_ms": 1_700_000_000_000_i64,
        "time_confidence": 1.0,
        "confidence": 0.95,
        "sigma_m": sigma_m,
    });
    if let Some(clock) = vc {
        obj["vc"] = clock;
    }
    obj
}

fn subsurface_profile_request(profile_id: &str, level_qc: &str, vc: Option<Value>) -> Value {
    let mut req = json!({
        "op": "ingest_profile",
        "source": "uuv-ctd",
        "received_at_ms": 1_700_000_000_500_i64,
        "confidence": 0.92,
        "profile": {
            "profile_id": profile_id,
            "platform_id": "uuv-01",
            "kind": "observed",
            "location": {
                "vertical_datum": "sea_surface",
                "lat_deg": 24.35,
                "lon_deg": 123.85,
                "depth_m": 80.0
            },
            "timestamps": {
                "observed_at": 1_700_000_000_000_000_i64,
                "time_confidence": 1.0
            },
            "levels": [{
                "depth_m": 80.0,
                "level_qc": level_qc,
                "qc_reason_codes": [],
                "measurements": [{
                    "quantity": "sound_speed_m_per_s",
                    "value": 1493.6,
                    "provenance": "measured",
                    "qc": level_qc
                }]
            }]
        }
    });
    if let Some(clock) = vc {
        req["vc"] = clock;
    }
    req
}

fn verify_drained_item_across_all_ddil_profiles(item: &Value) -> Result<bool, &'static str> {
    let is_concurrent = item["order_unknown"].as_bool().ok_or("bool")?;
    if is_concurrent {
        assert_eq!(item["envelope"]["observation"]["platform_id"], "uuv-peer-b");
        assert_eq!(
            item["envelope"]["observation"]["platform_domain"],
            "subsurface"
        );
    }

    let prov = item["envelope"]["mark"]["provenance"]
        .as_array()
        .ok_or("provenance array")?;
    assert!(prov.contains(&json!("sigma_m:1.25")));

    for (profile, expected_token) in [
        (DdilProfile::Nominal, None),
        (DdilProfile::Degraded, Some("link-degraded")),
        (DdilProfile::Limited, Some("link-limited")),
        (DdilProfile::Intermittent, Some("link-intermittent")),
        (DdilProfile::Denied, Some("link-denied-queued")),
    ] {
        let mut mark = musubi_types::Mark {
            status: MarkStatus::Ok,
            reason_code: item["envelope"]["mark"]["reason_code"]
                .as_str()
                .ok_or("reason_code")?
                .to_string(),
            provenance: prov
                .iter()
                .filter_map(|v| v.as_str().map(str::to_owned))
                .collect(),
        };
        apply_ddil_profile_to_mark(&mut mark, profile);
        let behavior = ddil_behavior(profile);
        let fires = order_unknown_fires(behavior.order_unknown_policy, is_concurrent);
        if fires {
            mark.status = MarkStatus::OrderUnknown;
            mark.reason_code.push_str("|vc-incomparable");
        }
        assert!(
            !mark.reason_code.contains("field-missing:sigma"),
            "System A must never contain field-missing:sigma: {}",
            mark.reason_code
        );
        match expected_token {
            None => {
                assert_eq!(mark.status, MarkStatus::Ok);
                assert_eq!(mark.reason_code, "normalized");
            }
            Some(tok) => {
                assert!(mark.reason_code.split('|').any(|t| t == tok));
                if fires {
                    assert_eq!(mark.status, MarkStatus::OrderUnknown);
                    assert_eq!(mark.reason_code, format!("{tok}|vc-incomparable"));
                } else {
                    assert_eq!(mark.status, MarkStatus::Degraded);
                    assert_eq!(mark.reason_code, tok);
                }
            }
        }
    }
    Ok(is_concurrent)
}

#[test]
fn system_a_durable_ddil_transitions_replay_dedup_order_unknown_and_link_reasons()
-> Result<(), Box<dyn std::error::Error>> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("uuv-node")?;

    // (1) Nominal link: Subsurface observation ingests as OK and drains immediately without order_unknown.
    let nominal_req = uxv_ingest_request(
        "subsurface",
        "uuv-nominal",
        1_000_001,
        Some(1.25),
        Some(json!({"uuv-a": 1})),
    );
    let nominal_resp = call_ok(&mut node, &nominal_req);
    assert_eq!(nominal_resp["mark"], "OK");
    let nominal_drain = call_ok(&mut node, &json!({"op": "drain"}));
    let nominal_items = nominal_drain["items"]
        .as_array()
        .ok_or("expected items array")?;
    assert_eq!(nominal_items.len(), 1);
    assert_eq!(nominal_items[0]["order_unknown"], false);
    assert_eq!(
        nominal_items[0]["envelope"]["mark"]["reason_code"],
        "normalized"
    );

    // (2) Transition link Down (Denied / Intermittent hold) and queue all 4 UxV domains + concurrent peer.
    call_ok(&mut node, &json!({"op": "link", "state": "down"}));
    for (seq, domain) in [
        (2_i64, "subsurface"),
        (3, "air"),
        (4, "ground"),
        (5, "surface"),
    ] {
        let req = uxv_ingest_request(
            domain,
            &format!("uxv-{domain}"),
            2_000_000 + seq,
            Some(1.25),
            Some(json!({"uuv-a": seq})),
        );
        assert_eq!(call_ok(&mut node, &req)["mark"], "OK");
    }

    let concurrent_sub = uxv_ingest_request(
        "subsurface",
        "uuv-peer-b",
        3_000_000,
        Some(1.25),
        Some(json!({"uuv-b": 1})),
    );
    assert_eq!(call_ok(&mut node, &concurrent_sub)["mark"], "OK");

    // Replay deduplication while link is Down (different received_at_ms, identical observation).
    let mut replay_sub = concurrent_sub;
    replay_sub["received_at_ms"] = json!(1_700_000_099_999_i64);
    assert_eq!(
        call(&mut node, &replay_sub)["outcome"],
        "rejected_duplicate"
    );
    assert_eq!(
        call_ok(&mut node, &json!({"op": "drain"}))["items"],
        json!([])
    );

    // (3) Drop and reopen from durable WAL on disk: all 5 pending digests and link=down survive.
    drop(node);
    let mut recovered = dir.open_node("uuv-node")?;
    let stats = call_ok(&mut recovered, &json!({"op": "stats"}));
    assert_eq!(stats["link"], "down");
    assert_eq!(stats["pending_len"], 5);
    assert_eq!(stats["duplicates_rejected"], 1);
    assert_eq!(
        stats["recovered_pending_digests"]
            .as_array()
            .ok_or("expected recovered digests")?
            .len(),
        5
    );
    assert_eq!(
        call(&mut recovered, &replay_sub)["outcome"],
        "rejected_duplicate"
    );

    // (4) Recovery transition: link Up -> drain all 5 items in causal order and verify all DdilProfiles.
    call_ok(&mut recovered, &json!({"op": "link", "state": "up"}));
    let drained = call_ok(&mut recovered, &json!({"op": "drain"}));
    let items = drained["items"]
        .as_array()
        .ok_or("expected drained items")?;
    assert_eq!(items.len(), 5);

    let mut concurrent_count = 0usize;
    for item in items {
        if verify_drained_item_across_all_ddil_profiles(item)? {
            concurrent_count += 1;
        }
    }
    assert_eq!(concurrent_count, 1);
    Ok(())
}

#[test]
fn system_b_sigma_anomalies_under_nominal_link_produce_zero_link_tokens()
-> Result<(), Box<dyn std::error::Error>> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("sigma-node")?;

    for (base_ts, domain) in [
        (10_000_i64, "subsurface"),
        (10_100, "air"),
        (10_200, "ground"),
        (10_300, "surface"),
        (10_400, "space"),
    ] {
        // (1) sigma_m: None -> DEGRADED + field-missing:sigma, zero link-* tokens.
        let missing = uxv_ingest_request(
            domain,
            &format!("{domain}-no-sigma"),
            base_ts + 1,
            None,
            None,
        );
        assert_eq!(call_ok(&mut node, &missing)["mark"], "DEGRADED");
        let drained = call_ok(&mut node, &json!({"op": "drain"}));
        assert_eq!(
            drained["items"][0]["envelope"]["observation"]["platform_domain"],
            domain
        );
        let mark = &drained["items"][0]["envelope"]["mark"];
        assert_eq!(mark["status"], "DEGRADED");
        assert_eq!(mark["reason_code"], "field-missing:sigma");
        assert!(
            !mark["reason_code"]
                .as_str()
                .unwrap_or_default()
                .contains("link-")
        );

        // (2) sigma_m < 0.0 and non-finite -> INVALID, not queued.
        for bad in ["-0.01", "-5.0", "NaN", "Infinity", "-Infinity", "1e999"] {
            let mut template = uxv_ingest_request(
                domain,
                &format!("{domain}-bad-sigma"),
                base_ts + 2,
                None,
                None,
            );
            template["sigma_m"] = json!("__BAD_SIGMA__");
            let raw_json = template.to_string().replace("\"__BAD_SIGMA__\"", bad);
            let bad_resp = node.handle(raw_json.as_bytes());
            assert_eq!(bad_resp["ok"], false, "{domain} sigma_m={bad}: {bad_resp}");
            assert_eq!(bad_resp["mark"], "INVALID");
        }
        assert_eq!(
            call_ok(&mut node, &json!({"op": "stats"}))["pending_len"],
            0
        );

        // (3) sigma_m >= 0.0 (0.0 and 1.75) -> OK + sigma_m:<val> in Mark.provenance, zero link-*.
        for (offset, sigma_val, expected_prov) in [(3, 0.0, "sigma_m:0"), (4, 1.75, "sigma_m:1.75")]
        {
            let valid = uxv_ingest_request(
                domain,
                &format!("{domain}-good-sigma-{offset}"),
                base_ts + offset,
                Some(sigma_val),
                None,
            );
            assert_eq!(call_ok(&mut node, &valid)["mark"], "OK");
            let ok_drained = call_ok(&mut node, &json!({"op": "drain"}));
            let ok_mark = &ok_drained["items"][0]["envelope"]["mark"];
            assert_eq!(ok_mark["status"], "OK");
            assert_eq!(ok_mark["reason_code"], "normalized");
            assert!(
                ok_mark["provenance"]
                    .as_array()
                    .is_some_and(|p| p.contains(&json!(expected_prov)))
            );
            assert!(
                !ok_mark["reason_code"]
                    .as_str()
                    .unwrap_or_default()
                    .contains("link-")
            );
        }
    }
    Ok(())
}

fn verify_subsurface_invalid_rejections(peer: &mut NodeState, sample_envelope: &Value) {
    let mut invalid_sub_ingest =
        uxv_ingest_request("subsurface", "uuv-invalid", 50_099, Some(-1.0), None);
    let inv_ingest_resp = call(peer, &invalid_sub_ingest);
    assert_eq!(inv_ingest_resp["ok"], false);
    assert_eq!(inv_ingest_resp["mark"], "INVALID");
    assert!(
        !inv_ingest_resp["error"]
            .as_str()
            .unwrap_or_default()
            .is_empty()
    );

    invalid_sub_ingest["sigma_m"] = json!(1.0);
    invalid_sub_ingest["lat_deg"] = json!(-95.0);
    let inv_lat_resp = call(peer, &invalid_sub_ingest);
    assert_eq!(inv_lat_resp["ok"], false);
    assert_eq!(inv_lat_resp["mark"], "INVALID");

    let mut tampered_sub = sample_envelope.clone();
    tampered_sub["mark"]["status"] = json!("OK");
    let tampered_resp = call(
        peer,
        &json!({"op": "receive", "envelope": tampered_sub, "vc": {"tamper": 1}}),
    );
    assert_eq!(tampered_resp["ok"], false);
    assert_eq!(tampered_resp["mark"], "INVALID");

    let mut invalid_profile = subsurface_profile_request("cast-sub-empty", "good", None);
    invalid_profile["profile"]["levels"] = json!([]);
    let inv_prof_resp = call(peer, &invalid_profile);
    assert_eq!(inv_prof_resp["ok"], false);
    assert_eq!(inv_prof_resp["mark"]["status"], "INVALID");
    assert_eq!(inv_prof_resp["mark"]["reason_code"], "levels-empty");
}

#[test]
fn subsurface_downstream_json_contract_preserves_ok_degraded_and_invalid_without_drop_or_mutation()
-> Result<(), Box<dyn std::error::Error>> {
    let src_dir = TempStateDir::new()?;
    let peer_dir = TempStateDir::new()?;
    let mut src = src_dir.open_node("sub-src")?;
    let mut peer = peer_dir.open_node("sub-peer")?;

    let sub_ok_req = uxv_ingest_request("subsurface", "uuv-ok-01", 50_001, Some(0.6), None);
    assert_eq!(call_ok(&mut src, &sub_ok_req)["mark"], "OK");

    let mut sub_deg_req = uxv_ingest_request("subsurface", "uuv-deg-01", 50_002, None, None);
    sub_deg_req["time_confidence"] = json!(0.2);
    assert_eq!(call_ok(&mut src, &sub_deg_req)["mark"], "DEGRADED");

    let prof_ok_resp = call_ok(
        &mut src,
        &subsurface_profile_request("cast-sub-ok", "good", None),
    );
    assert_eq!(prof_ok_resp["mark"], "OK");
    assert_eq!(prof_ok_resp["envelope"]["mark"]["status"], "OK");

    let prof_deg_resp = call_ok(
        &mut src,
        &subsurface_profile_request("cast-sub-deg", "probably_bad", None),
    );
    assert_eq!(prof_deg_resp["mark"], "DEGRADED");
    assert_eq!(prof_deg_resp["envelope"]["mark"]["status"], "DEGRADED");

    let feed = call_ok(&mut src, &json!({"op": "observations", "after": 0}));
    let feed_items = feed["items"].as_array().ok_or("feed items")?;
    assert_eq!(feed_items.len(), 4);
    assert_eq!(
        feed_items[0]["envelope"]["observation"]["platform_domain"],
        "subsurface"
    );
    assert_eq!(feed_items[0]["envelope"]["observation"]["alt_m"], -75.5);
    assert_eq!(feed_items[0]["envelope"]["mark"]["status"], "OK");
    assert_eq!(
        feed_items[1]["envelope"]["observation"]["platform_domain"],
        "subsurface"
    );
    assert_eq!(feed_items[1]["envelope"]["mark"]["status"], "DEGRADED");
    assert_eq!(
        feed_items[1]["envelope"]["mark"]["reason_code"],
        "time-suspect|field-missing:sigma"
    );

    let drained = call_ok(&mut src, &json!({"op": "drain"}));
    let drained_items = drained["items"].as_array().ok_or("drained items")?;
    assert_eq!(drained_items.len(), 4);

    for (idx, op) in [
        (0usize, "receive"),
        (1, "receive"),
        (2, "receive_profile"),
        (3, "receive_profile"),
    ] {
        let env = &drained_items[idx]["envelope"];
        let vc = &drained_items[idx]["vc"];
        assert_eq!(env, &feed_items[idx]["envelope"]);
        let recv_resp = call_ok(&mut peer, &json!({"op": op, "envelope": env, "vc": vc}));
        assert_eq!(recv_resp["content_digest"], env["content_digest"]);
        assert_eq!(recv_resp["mark"], env["mark"]["status"]);
    }

    let peer_feed = call_ok(&mut peer, &json!({"op": "observations", "after": 0}));
    let peer_items = peer_feed["items"].as_array().ok_or("peer feed items")?;
    assert_eq!(peer_items.len(), 4);
    for idx in 0..4 {
        assert_eq!(peer_items[idx]["envelope"], drained_items[idx]["envelope"]);
    }

    verify_subsurface_invalid_rejections(&mut peer, &drained_items[1]["envelope"]);

    let peer_feed_after = call_ok(&mut peer, &json!({"op": "observations", "after": 0}));
    assert_eq!(peer_feed_after["items"].as_array().map(Vec::len), Some(4));
    Ok(())
}

fn thermal_request() -> Value {
    let mut req = uxv_ingest_request("air", "platform-0", 50_100, Some(1.0), None);
    req["observability"] = json!({
        "subject_id": "subject-0",
        "sensor_id": "sensor-0",
        "modality": "thermal_lwir_radiometric",
        "pipeline_modality": "thermal_lwir_radiometric",
        "radiometric_basis": "calibrated",
        "requires_quantitative_temperature": false,
        "nuc_state": "idle",
        "sof_monotonic_ns": 42,
        "time_coupled": true,
        "calibration_id": "cal-0",
        "threshold_calibration_id": "threshold-0",
        "slant_range_m": 100.0,
        "effective_ifov_rad": 0.002,
        "projected_target_extent_m": 0.5,
        "min_detectable_extent_px": 5.0,
        "observed_snr_db": 4.0,
        "min_detectable_snr_db": 2.0,
        "thermal_contrast_collapsed": false,
        "window_fouling_or_wetting": false,
        "self_occluded": false,
        "candidate_count": 0,
        "disposition": "abstain"
    });
    req
}

#[test]
fn legacy_platform_seal_and_json_omit_observability() -> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("legacy")?;
    let req = json!({
        "op": "ingest", "platform_id": "legacy", "lat_deg": 1.0, "lon_deg": 2.0,
        "observed_at_us": 10, "received_at_ms": 20, "sigma_m": 1.0
    });
    call_ok(&mut node, &req);
    let feed = call_ok(&mut node, &json!({"op":"observations"}));
    let env = &feed["items"][0]["envelope"];
    assert!(env["observation"].get("observability").is_none());
    assert_eq!(
        env["mark"],
        json!({
            "status":"OK", "reason_code":"normalized",
            "provenance":["source:legacy", "adapter:node-json/v1", "sigma_m:1"]
        })
    );
    assert_eq!(
        env["content_digest"],
        "eece40c30a780c5818d6c40f473c4a1a018ddc3a2690c591eb0404c0576ff470"
    );
    Ok(())
}

#[test]
fn invalid_observability_never_reaches_feed_or_wal() -> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("reject")?;
    let mut req = thermal_request();
    req["observability"]["pipeline_modality"] = json!("optical_rgb");
    let mismatch = call(&mut node, &req);
    assert_eq!(mismatch["mark"], "INVALID");
    assert_eq!(mismatch["error"], "modality-contract-mismatch");

    for (ifov, nuc, reason) in [
        (0.002, "idle", "observability-below-threshold"),
        (0.001, "in_progress", "nuc-in-progress"),
        (
            0.002,
            "in_progress",
            "nuc-in-progress|observability-below-threshold",
        ),
    ] {
        let mut req = thermal_request();
        let obs = &mut req["observability"];
        obs["effective_ifov_rad"] = json!(ifov);
        obs["nuc_state"] = json!(nuc);
        obs["disposition"] = json!("no_candidate_in_observable_region");
        let resp = call(&mut node, &req);
        assert_eq!(resp["ok"], false);
        assert_eq!(resp["mark"], "INVALID");
        assert_eq!(
            resp["error"],
            format!("invalid-observability-disposition|{reason}")
        );
    }
    for field in [
        "modality",
        "pipeline_modality",
        "radiometric_basis",
        "nuc_state",
        "disposition",
        "extra",
    ] {
        let mut req = thermal_request();
        req["observability"][field] = json!("unrecognized");
        let resp = call(&mut node, &req);
        assert_eq!(resp["mark"], "INVALID", "{field}: {resp}");
    }
    assert_eq!(
        call_ok(&mut node, &json!({"op":"observations"}))["items"],
        json!([])
    );
    drop(node);
    let mut recovered = dir.open_node("reject")?;
    assert_eq!(
        call_ok(&mut recovered, &json!({"op":"stats"}))["pending_len"],
        0
    );
    Ok(())
}

#[test]
fn abstention_survives_wal_recovery_and_peer_verification() -> Result<(), Box<dyn std::error::Error>>
{
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("sensor")?;
    call_ok(&mut node, &json!({"op":"link", "state":"down"}));
    let req = thermal_request();
    let accepted = call_ok(&mut node, &req);
    assert_eq!(accepted["mark"], "DEGRADED");
    let feed = call_ok(&mut node, &json!({"op":"observations"}));
    let env = &feed["items"][0]["envelope"];
    assert_eq!(env["observation"]["observability"], req["observability"]);
    assert_eq!(env["content_digest"], accepted["content_digest"]);
    assert_eq!(env["mark"]["status"], "DEGRADED");
    assert_eq!(env["mark"]["reason_code"], "observability-below-threshold");
    let provenance = env["mark"]["provenance"]
        .as_array()
        .ok_or("missing provenance")?;
    for note in [
        "modality:thermal_lwir_radiometric",
        "observability_disposition:abstain",
        "observability_digest:a780e5cf37843684390b7f068701985c846d5722962cab7f371d0c0013eeaecb",
        "physical observability abstain",
    ] {
        assert!(provenance.contains(&json!(note)), "{provenance:?}");
    }
    drop(node);
    let mut recovered = dir.open_node("sensor")?;
    call_ok(&mut recovered, &json!({"op":"link", "state":"up"}));
    let drain = call_ok(&mut recovered, &json!({"op":"drain"}));
    let item = &drain["items"][0];
    assert_eq!(&item["envelope"], env);
    let peer_dir = TempStateDir::new()?;
    let mut peer = peer_dir.open_node("peer")?;
    let receive = json!({"op":"receive", "envelope":item["envelope"], "vc":item["vc"]});
    // Preserve the quality outcome but change one sealed bit. Check the outer digest alone.
    let mut changed = receive.clone();
    changed["envelope"]["mark"] = Value::Null;
    changed["envelope"]["observation"]["observability"]["sof_monotonic_ns"] = json!(43);
    let rejected = call(&mut peer, &changed);
    assert_eq!(rejected["mark"], "INVALID");
    assert_eq!(rejected["error"], "content_digest mismatch");
    let mut false_clear = receive.clone();
    false_clear["envelope"]["observation"]["observability"]["disposition"] =
        json!("no_candidate_in_observable_region");
    assert_eq!(
        call(&mut peer, &false_clear)["error"],
        "invalid-observability-disposition|observability-below-threshold"
    );
    let verified = call_ok(&mut peer, &receive);
    assert_eq!(verified["content_digest"], env["content_digest"]);
    assert_eq!(verified["mark"], "DEGRADED");
    Ok(())
}

#[test]
fn wire_uses_the_declared_modality_for_candidate_quality() -> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("modalities")?;
    for (modality, nuc, expected) in [
        (
            "optical_rgb",
            "not_applicable",
            "observability-below-threshold",
        ),
        (
            "thermal_lwir_normalized",
            "unknown",
            "nuc-state-unknown|observability-below-threshold",
        ),
        ("acoustic_sonar", "not_applicable", "normalized"),
    ] {
        let mut req = thermal_request();
        req["platform_id"] = json!(modality);
        let obs = &mut req["observability"];
        obs["modality"] = json!(modality);
        obs["pipeline_modality"] = json!(modality);
        obs["nuc_state"] = json!(nuc);
        obs["radiometric_basis"] = json!("not_applicable");
        obs["disposition"] = json!("candidate_observed");
        obs["candidate_count"] = json!(1);
        call_ok(&mut node, &req);
        let drain = call_ok(&mut node, &json!({"op":"drain"}));
        let env = &drain["items"][0]["envelope"];
        assert_eq!(env["mark"]["reason_code"], expected);
        assert_eq!(env["observation"]["observability"], req["observability"]);
    }
    Ok(())
}

#[test]
fn observability_composes_with_existing_quality_in_all_domains() -> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("quality")?;
    for domain in ["air", "ground", "surface", "subsurface", "space"] {
        let mut req = thermal_request();
        req["platform_id"] = json!(domain);
        req["platform_domain"] = json!(domain);
        req["sigma_m"] = Value::Null;
        req["observability"]["nuc_state"] = json!("in_progress");
        assert_eq!(call_ok(&mut node, &req)["mark"], "DEGRADED");
        let drain = call_ok(&mut node, &json!({"op":"drain"}));
        let mark = &drain["items"][0]["envelope"]["mark"];
        assert_eq!(
            mark["reason_code"],
            "field-missing:sigma|nuc-in-progress|observability-below-threshold"
        );
    }
    let mut req = thermal_request();
    let obs = &mut req["observability"];
    obs["effective_ifov_rad"] = json!(0.001);
    obs["disposition"] = json!("no_candidate_in_observable_region");
    assert_eq!(call_ok(&mut node, &req)["mark"], "OK");
    let drain = call_ok(&mut node, &json!({"op":"drain"}));
    assert_eq!(
        drain["items"][0]["envelope"]["mark"]["reason_code"],
        "normalized"
    );
    Ok(())
}

#[test]
fn dual_eo_and_lwir_cameras_on_stationary_platform_do_not_collide_in_replay_window()
-> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("dual-cam")?;
    let mut eo = thermal_request();
    eo["platform_id"] = json!("usv-01");
    eo["observability"]["sensor_id"] = json!("cam-eo-0");
    eo["observability"]["modality"] = json!("optical_rgb");
    eo["observability"]["pipeline_modality"] = json!("optical_rgb");
    eo["observability"]["radiometric_basis"] = json!("not_applicable");
    eo["observability"]["nuc_state"] = json!("not_applicable");
    eo["observability"]["effective_ifov_rad"] = json!(0.001);
    eo["observability"]["disposition"] = json!("no_candidate_in_observable_region");

    let mut ir = thermal_request();
    ir["platform_id"] = json!("usv-01");
    ir["observability"]["sensor_id"] = json!("cam-ir-0");
    ir["observability"]["nuc_state"] = json!("in_progress");

    let eo_res = call_ok(&mut node, &eo);
    let ir_res = call_ok(&mut node, &ir);
    assert_eq!(eo_res["mark"], "OK");
    assert_eq!(ir_res["mark"], "DEGRADED");
    assert_ne!(eo_res["content_digest"], ir_res["content_digest"]);
    // Re-ingesting the identical LWIR frame IS caught as a replay duplicate.
    let dup = call(&mut node, &ir);
    assert_eq!(dup["outcome"], "rejected_duplicate");
    Ok(())
}

#[test]
fn corridor_comparison_preserves_local_evidence_and_rejects_overclaim() -> io::Result<()> {
    let dir = TempStateDir::new()?;
    let mut node = dir.open_node("corridor")?;
    call_ok(&mut node, &json!({"op":"link","state":"down"}));
    let mut req = thermal_request();
    let obs = req["observability"].take();
    req["spatial_diff"] = json!({
        "region_id":"region-1","region_kind":"linear_corridor",
        "baseline":{"baseline_id":"base","source_kind":"prior_survey","edition":"v1","sha256_hex":"07".repeat(32)},
        "observability":obs, "observed_coverage_permille":600,
        "shadow_or_seasonal_ambiguity":true, "baseline_staleness_suspected":true,
        "change_candidate_count":0, "disposition":"no_change_candidate_in_fully_observed_region"
    });
    assert_eq!(call(&mut node, &req)["mark"], "INVALID");
    req["spatial_diff"]["change_candidate_count"] = json!(1);
    req["spatial_diff"]["disposition"] = json!("change_or_obstruction_candidate");
    call_ok(&mut node, &req);
    let feed = call_ok(&mut node, &json!({"op":"observations"}));
    let env = &feed["items"][0]["envelope"];
    assert_eq!(
        env["mark"]["reason_code"],
        "observability-below-threshold|partial-coverage-unobserved|shadow-or-seasonal-ambiguity|baseline-staleness-suspected"
    );
    assert!(
        env["mark"]["provenance"]
            .to_string()
            .contains("spatial_diff_digest:")
    );
    req["priority"] = json!(0);
    req["spatial_diff"]["region_id"] = json!("region-2");
    call_ok(&mut node, &req);
    call_ok(&mut node, &json!({"op":"link","state":"up"}));
    let drain = call_ok(&mut node, &json!({"op":"drain"}));
    // Priority only orders concurrent records. These two have a causal order.
    assert_eq!(drain["items"][0]["priority"], 1);
    assert_eq!(drain["items"][1]["priority"], 0);
    Ok(())
}
