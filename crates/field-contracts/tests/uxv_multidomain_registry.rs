#![allow(
    clippy::expect_used,
    clippy::missing_const_for_fn,
    // Values are exact decimal literals that must survive the NDJSON round trip unchanged.
    clippy::float_cmp,
    clippy::too_many_lines
)]
//! Multi-domain (UUV, UGV, UAV, USV) public registry seed: admission, retention and NDJSON.
//!
//! Everything here is detached, read-only sidecar data. No record names a command, actuation,
//! or transmission; unfamiliar vendor keys are preserved rather than dropped.

use std::collections::{BTreeMap, BTreeSet};

use musubi_field_contracts::*;
use serde_json::{Value, json};

const REGISTRY_JSON: &str = include_str!("../data/uxv-field-registry-v1.json");

/// Lines exactly as emitted by `python/musubi_bridges/usbl_replay.py`: a text value, a raw
/// range, a derived uncertainty, an unobserved sound-speed basis on a late (suspect) fix, and
/// an acoustic-blackout gap. Pinned so exporter/contract drift fails on either side.
const PYTHON_USBL_LINES: [&str; 5] = [
    r#"{"record_type":"observation_extension","record":{"schema_version":"1","namespace":"subsurface.uuv","semantic_id":"mothership_id","semantic_version":"1.0.0","event_time_ns":1000000000,"clock_basis":"host_received","source":{"source_id":"ship-a/beacon_1","sensor_location":"usbl_transceiver"},"observation_kind":"raw","value_kind":"text","value":{"type":"text","value":"ship-a"},"missing":null,"unit":null,"resolution":null,"valid_range":null,"quality":{"status":"good","score":null,"flags":[]},"raw_artifacts":[{"digest":"sha256:69b2c1d38b259b50499e232b4b0cb84da60158e8bcc3990f85a099ba51b2a14f","media_type":"application/x-ndjson","role":"raw_input"}],"transformer":null}}"#,
    r#"{"record_type":"observation_extension","record":{"schema_version":"1","namespace":"subsurface.uuv","semantic_id":"usbl_slant_range_m","semantic_version":"1.0.0","event_time_ns":1000000000,"clock_basis":"host_received","source":{"source_id":"ship-a/beacon_1","sensor_location":"usbl_transceiver"},"observation_kind":"raw","value_kind":"f64","value":{"type":"f64","value":250.0},"missing":null,"unit":"m","resolution":null,"valid_range":null,"quality":{"status":"good","score":null,"flags":[]},"raw_artifacts":[{"digest":"sha256:69b2c1d38b259b50499e232b4b0cb84da60158e8bcc3990f85a099ba51b2a14f","media_type":"application/x-ndjson","role":"raw_input"}],"transformer":null}}"#,
    r#"{"record_type":"observation_extension","record":{"schema_version":"1","namespace":"subsurface.uuv","semantic_id":"usbl_error_major_m","semantic_version":"1.0.0","event_time_ns":1000000000,"clock_basis":"host_received","source":{"source_id":"ship-a/beacon_1","sensor_location":"usbl_transceiver"},"observation_kind":"derived","value_kind":"f64","value":{"type":"f64","value":2.181662},"missing":null,"unit":"m","resolution":null,"valid_range":null,"quality":{"status":"good","score":null,"flags":[]},"raw_artifacts":[{"digest":"sha256:69b2c1d38b259b50499e232b4b0cb84da60158e8bcc3990f85a099ba51b2a14f","media_type":"application/x-ndjson","role":"raw_input"}],"transformer":{"transformer_id":"usbl_slant_projection","transformer_version":"1.0.0","configuration_digest":"sha256:4e08e5524397d02d0a691e76a1b165f8e422783bce3d7d7826d7459f11490210"}}}"#,
    r#"{"record_type":"observation_extension","record":{"schema_version":"1","namespace":"subsurface.uuv","semantic_id":"sound_speed_basis","semantic_version":"1.0.0","event_time_ns":4000000000,"clock_basis":"host_received","source":{"source_id":"ship-a/beacon_1","sensor_location":"usbl_transceiver"},"observation_kind":"raw","value_kind":"text","value":null,"missing":{"reason":"not_observed"},"unit":null,"resolution":null,"valid_range":null,"quality":{"status":"suspect","score":null,"flags":["calibration_unknown","clock_skew"]},"raw_artifacts":[{"digest":"sha256:5bb51229d9ca91515abc83f15cd42a28af67bcd686957890ff337b1b1ffaafab","media_type":"application/x-ndjson","role":"raw_input"}],"transformer":null}}"#,
    r#"{"record_type":"observation_extension","record":{"schema_version":"1","namespace":"subsurface.uuv","semantic_id":"usbl_slant_range_m","semantic_version":"1.0.0","event_time_ns":6000000000,"clock_basis":"unknown","source":{"source_id":"ship-a/beacon_1","sensor_location":"usbl_transceiver"},"observation_kind":"raw","value_kind":"f64","value":null,"missing":{"reason":"unknown","detail":"acoustic_blackout gap_ms=8000"},"unit":"m","resolution":null,"valid_range":null,"quality":{"status":"unknown","score":null,"flags":[]},"raw_artifacts":[{"digest":"sha256:c696c7b56424988dfa5fef13a2afd3e06af0b21c07a3b9d540dab2a5082dea83","media_type":"application/x-ndjson","role":"raw_input"}],"transformer":null}}"#,
];

fn registry() -> RegistryV1 {
    serde_json::from_str(REGISTRY_JSON).expect("registry JSON deserializes")
}

fn digest(byte: char) -> DigestV1 {
    DigestV1::new(format!("sha256:{}", byte.to_string().repeat(64))).expect("valid digest")
}

fn transformer() -> TransformerReferenceV1 {
    TransformerReferenceV1 {
        transformer_id: "usbl_slant_projection".to_owned(),
        transformer_version: "1.0.0".to_owned(),
        configuration_digest: digest('c'),
    }
}

/// Build an observation that matches a registry entry's kind, value kind and unit exactly.
fn observation_for(
    entry: &RegistryEntryV1,
    source_id: &str,
    time_ns: i64,
) -> ObservationExtensionV1 {
    let value = match entry.value_kind {
        PrimitiveValueKindV1::Bool => ObservationValueV1::Bool(true),
        PrimitiveValueKindV1::I64 => ObservationValueV1::I64(-3),
        PrimitiveValueKindV1::U64 => ObservationValueV1::U64(7),
        PrimitiveValueKindV1::F64 => ObservationValueV1::F64(12.5),
        PrimitiveValueKindV1::Text => ObservationValueV1::Text("synthetic".to_owned()),
    };
    let derived = entry.key.kind == RegistryKindV1::DerivedFeature;
    ObservationExtensionV1 {
        schema_version: SCHEMA_VERSION_V1.to_owned(),
        namespace: entry.key.namespace.clone(),
        semantic_id: entry.key.semantic_id.clone(),
        semantic_version: entry.key.semantic_version.clone(),
        event_time_ns: time_ns,
        clock_basis: ClockBasisV1::HostReceived,
        source: SourceReferenceV1 {
            source_id: source_id.to_owned(),
            sensor_location: "synthetic".to_owned(),
        },
        observation_kind: if derived {
            ObservationKindV1::Derived
        } else {
            ObservationKindV1::Raw
        },
        value_kind: entry.value_kind,
        value: Some(value),
        missing: None,
        unit: entry.unit.clone(),
        resolution: None,
        valid_range: None,
        quality: QualityV1 {
            status: QualityStatusV1::Good,
            score: None,
            flags: Vec::new(),
        },
        raw_artifacts: vec![ArtifactReferenceV1 {
            digest: digest('a'),
            media_type: "application/x-ndjson".to_owned(),
            role: ArtifactRoleV1::RawInput,
        }],
        transformer: derived.then(transformer),
    }
}

fn annotation_for(entry: &RegistryEntryV1, episode_id: &str, time_ns: i64) -> EpisodeAnnotationV1 {
    EpisodeAnnotationV1 {
        schema_version: SCHEMA_VERSION_V1.to_owned(),
        episode_id: episode_id.to_owned(),
        window_start_ns: time_ns,
        window_end_ns: time_ns + 500,
        taxonomy_namespace: entry.key.namespace.clone(),
        taxonomy_version: entry.key.semantic_version.clone(),
        label: entry.key.semantic_id.clone(),
        annotation_kind: AnnotationKindV1::Observation,
        certainty: AnnotationCertaintyV1::Suspected,
        label_source: AnnotationSourceV1::PostRunInspection,
        annotator_id: "synthetic_verifier".to_owned(),
        evidence: vec![ArtifactReferenceV1 {
            digest: digest('e'),
            media_type: "application/x-ndjson".to_owned(),
            role: ArtifactRoleV1::RawInput,
        }],
    }
}

fn entry<'a>(registry: &'a RegistryV1, namespace: &str, semantic_id: &str) -> &'a RegistryEntryV1 {
    registry
        .entries
        .iter()
        .find(|entry| {
            entry.key.namespace == namespace
                && entry.key.semantic_id == semantic_id
                && entry.key.kind != RegistryKindV1::AnnotationLabel
        })
        .unwrap_or_else(|| panic!("registry entry {namespace}/{semantic_id}"))
}

fn entry_with_kind<'a>(
    registry: &'a RegistryV1,
    kind: RegistryKindV1,
    namespace: &str,
    semantic_id: &str,
) -> &'a RegistryEntryV1 {
    registry
        .entries
        .iter()
        .find(|entry| {
            entry.key.kind == kind
                && entry.key.namespace == namespace
                && entry.key.semantic_id == semantic_id
        })
        .unwrap_or_else(|| panic!("registry entry {kind}|{namespace}|{semantic_id}"))
}

fn known(registry: &RegistryV1, observation: &ObservationExtensionV1) -> bool {
    matches!(
        registry.validate_observation(observation),
        Ok(ObservationRegistryOutcomeV1::KnownValidated { .. })
    )
}

fn text_observation(
    registry: &RegistryV1,
    semantic_id: &str,
    source_id: &str,
    time_ns: i64,
    text: &str,
) -> ObservationExtensionV1 {
    let mut observation = observation_for(
        entry(registry, "subsurface.uuv", semantic_id),
        source_id,
        time_ns,
    );
    observation.value = Some(ObservationValueV1::Text(text.to_owned()));
    observation
}

fn f64_observation(
    registry: &RegistryV1,
    semantic_id: &str,
    source_id: &str,
    time_ns: i64,
    value: f64,
) -> ObservationExtensionV1 {
    let mut observation = observation_for(
        entry(registry, "subsurface.uuv", semantic_id),
        source_id,
        time_ns,
    );
    observation.value = Some(ObservationValueV1::F64(value));
    observation
}

#[test]
fn registry_file_deserializes_validates_and_spans_four_domains() {
    let registry = registry();
    registry.validate().expect("registry validates");
    assert_eq!(registry.scope, RegistryScopeV1::Public);
    assert!(registry.entries.len() >= 30, "at least 30 public semantics");

    let mut per_namespace: BTreeMap<&str, usize> = BTreeMap::new();
    for entry in &registry.entries {
        *per_namespace
            .entry(entry.key.namespace.as_str())
            .or_default() += 1;
        assert!(!entry.deprecated, "seed entries are current");
        lint_identifier(&entry.key.semantic_id).expect("non-command identifier");
        // Text and boolean semantics are unitless so admission compares `None` exactly.
        if matches!(
            entry.value_kind,
            PrimitiveValueKindV1::Text | PrimitiveValueKindV1::Bool
        ) {
            assert_eq!(entry.unit, None, "{}", entry.key);
        } else {
            assert!(entry.unit.is_some(), "{}", entry.key);
        }
    }
    assert!(per_namespace["subsurface.uuv"] >= 12);
    assert!(per_namespace["ground.ugv"] >= 9);
    assert!(per_namespace["air.uav"] >= 6);
    assert!(per_namespace["surface.usv"] >= 4);
    assert!(per_namespace["space.sat"] >= 6);
    assert_eq!(per_namespace.len(), 5);

    for required in [
        "depth_positive_down_m",
        "sea_pressure_dbar",
        "vertical_datum",
        "dvl_bottom_lock",
        "usbl_slant_range_m",
        "usbl_error_major_m",
        "usbl_error_minor_m",
        "sigma_statistic_kind",
        "sound_speed_applied_mps",
        "sound_speed_basis",
        "mothership_id",
        "transponder_beacon_id",
    ] {
        entry(&registry, "subsurface.uuv", required);
    }

    // Serialization is lossless: the file re-reads to an identical registry.
    let text = serde_json::to_string(&registry).expect("serialize");
    assert_eq!(
        serde_json::from_str::<RegistryV1>(&text).expect("re-read"),
        registry
    );
}

#[test]
fn every_domain_admits_known_records_and_preserves_unseen_vendor_keys() {
    let registry = registry();
    for (namespace, semantic_id) in [
        ("subsurface.uuv", "dvl_altitude_m"),
        ("subsurface.uuv", "dvl_bottom_lock"),
        ("subsurface.uuv", "usbl_error_major_m"),
        ("ground.ugv", "wheel_slip_ratio"),
        ("ground.ugv", "track_left_rpm"),
        ("air.uav", "vibration_clip_total"),
        ("air.uav", "agl_laser_m"),
        ("surface.usv", "true_heading_deg"),
        ("surface.usv", "hull_draft_depth_m"),
        ("space.sat", "rw_momentum_x_nms"),
        ("space.sat", "solar_array_power_w"),
    ] {
        let observation = observation_for(entry(&registry, namespace, semantic_id), "unit_1", 1);
        assert!(
            known(&registry, &observation),
            "{namespace}/{semantic_id} should be KnownValidated"
        );
    }
    // Every entry in the file is admissible as-is.
    for (idx, entry) in registry.entries.iter().enumerate() {
        if entry.key.kind == RegistryKindV1::AnnotationLabel {
            let episode_id = format!("episode_{idx}");
            let annotation = annotation_for(entry, &episode_id, 1);
            assert!(
                matches!(
                    registry.validate_annotation(&annotation),
                    Ok(AnnotationRegistryOutcomeV1::KnownValidated { .. })
                ),
                "{}",
                entry.key
            );
        } else {
            assert!(
                known(&registry, &observation_for(entry, "unit_1", 1)),
                "{}",
                entry.key
            );
        }
    }

    // A known key with a mismatched unit is an error, never a silent coercion.
    let mut wrong_unit = observation_for(entry(&registry, "air.uav", "baro_altitude_m"), "u", 1);
    wrong_unit.unit = Some("ft".to_owned());
    assert!(registry.validate_observation(&wrong_unit).is_err());

    // An unseen vendor key is retained with its full key, not dropped.
    let mut vendor = observation_for(entry(&registry, "ground.ugv", "track_left_rpm"), "u", 1);
    vendor.namespace = "vendor.example_crawler".to_owned();
    vendor.semantic_id = "hydraulic_temp_deg_c".to_owned();
    let outcome = registry.validate_observation(&vendor).expect("admission");
    assert_eq!(
        outcome,
        ObservationRegistryOutcomeV1::UnknownPreserved {
            key: RegistryKeyV1 {
                kind: RegistryKindV1::Observation,
                namespace: "vendor.example_crawler".to_owned(),
                semantic_id: "hydraulic_temp_deg_c".to_owned(),
                semantic_version: "1.0.0".to_owned(),
            }
        }
    );

    // Command-shaped identifiers cannot enter as vendor extensions either.
    let mut shaped = vendor;
    shaped.semantic_id = "cmd_vel_x".to_owned();
    assert!(registry.validate_observation(&shaped).is_err());
}

#[test]
fn multi_domain_ndjson_stream_round_trips() {
    let registry = registry();
    let mut records = vec![RecordV1::Registry(registry.clone())];
    for (index, entry) in registry.entries.iter().enumerate() {
        let time = i64::try_from(index).expect("small index") * 1_000;
        if entry.key.kind == RegistryKindV1::AnnotationLabel {
            let episode_id = format!("episode_{index}");
            records.push(RecordV1::EpisodeAnnotation(annotation_for(
                entry,
                &episode_id,
                time,
            )));
        } else {
            records.push(RecordV1::ObservationExtension(observation_for(
                entry, "unit_1", time,
            )));
        }
    }
    let mut missing = observation_for(entry(&registry, "subsurface.uuv", "dvl_altitude_m"), "u", 9);
    missing.value = None;
    missing.missing = Some(MissingValueV1::Unknown {
        detail: "bottom_out_of_range".to_owned(),
    });
    records.push(RecordV1::ObservationExtension(missing));

    let bytes = encode_ndjson(&records).expect("encode");
    let text = std::str::from_utf8(&bytes).expect("utf8");
    assert_eq!(text.lines().count(), records.len());
    assert!(text.ends_with('\n'));
    let decoded = decode_ndjson(&bytes).expect("decode");
    assert_eq!(decoded, records);
    assert_eq!(encode_ndjson(&decoded).expect("re-encode"), bytes);
}

#[test]
fn python_usbl_exporter_lines_decode_and_are_known_validated() {
    let registry = registry();
    let stream: String = PYTHON_USBL_LINES
        .iter()
        .flat_map(|line| [*line, "\n"])
        .collect();
    let decoded = decode_ndjson(stream.as_bytes()).expect("decode");
    let observations: Vec<_> = decoded
        .iter()
        .map(|record| match record {
            RecordV1::ObservationExtension(observation) => observation,
            other => panic!("unexpected record {other:?}"),
        })
        .collect();
    for observation in &observations {
        assert_eq!(observation.source.source_id, "ship-a/beacon_1");
        assert!(known(&registry, observation), "{}", observation.semantic_id);
    }
    assert_eq!(
        observations[0].value,
        Some(ObservationValueV1::Text("ship-a".to_owned()))
    );
    assert_eq!(observations[1].value, Some(ObservationValueV1::F64(250.0)));
    assert_eq!(observations[2].observation_kind, ObservationKindV1::Derived);
    assert!(observations[2].transformer.is_some());
    let late = observations[3];
    assert_eq!(late.semantic_id, "sound_speed_basis");
    assert_eq!(late.missing, Some(MissingValueV1::NotObserved));
    assert_eq!(late.quality.status, QualityStatusV1::Suspect);
    assert_eq!(
        late.quality.flags,
        vec![QualityFlagV1::CalibrationUnknown, QualityFlagV1::ClockSkew]
    );
    assert_eq!(observations[4].value, None);
    assert!(matches!(
        &observations[4].missing,
        Some(MissingValueV1::Unknown { detail }) if detail.starts_with("acoustic_blackout")
    ));
}

/// A naive flat JSON merge keyed by the acoustic slot loses the facts an auditor needs. The
/// sidecar path keeps channel binding, sound-speed basis, uncertainty statistic, the reason a
/// value is missing during an acoustic dropout, and unfamiliar vendor keys.
#[test]
fn oss_differentiation_provenance_and_ddil_case() {
    let registry = registry();
    // Two surface ships each track a different vehicle that happens to use slot `beacon_1`.
    let fixes = [
        (
            "ship-a",
            "beacon_1",
            1_000_000_000_i64,
            250.0,
            "measured_svp",
        ),
        (
            "ship-b",
            "beacon_1",
            1_200_000_000_i64,
            410.0,
            "assumed_constant",
        ),
    ];

    // --- Naive path: flat dictionary merge keyed by transponder slot. ---
    let mut naive: BTreeMap<String, Value> = BTreeMap::new();
    for (ship, beacon, time, range, basis) in fixes {
        // Typical ad-hoc producer: only the "important" numbers, keyed by the slot label.
        let _ = (ship, basis);
        naive.insert(beacon.to_owned(), json!({"t": time, "range_m": range}));
    }
    // Acoustic dropout at ship-a: the naive producer writes null and drops the reason.
    naive.insert(
        "beacon_1".to_owned(),
        json!({"t": 1_400_000_000_i64, "range_m": null}),
    );
    naive.insert("vendor_gain".to_owned(), json!(3));
    let naive_text = serde_json::to_string(&naive).expect("naive json");
    assert_eq!(naive.len(), 2, "two vehicles collapsed into one slot entry");
    assert!(!naive_text.contains("ship-a") && !naive_text.contains("ship-b"));
    assert!(!naive_text.contains("measured_svp"));
    assert!(!naive_text.contains("cep_1sigma_slant_projected"));
    assert!(
        !naive_text.contains("410"),
        "ship-b fix was silently overwritten"
    );
    assert!(naive["beacon_1"]["range_m"].is_null());
    assert!(
        !naive_text.contains("acoustic_blackout"),
        "the dropout is an unexplained null"
    );

    // --- Musubi path: field-contracts records bound to (mothership, transponder). ---
    let mut records = Vec::new();
    for (ship, beacon, time, range, basis) in fixes {
        let source = format!("{ship}/{beacon}");
        records.push(text_observation(
            &registry,
            "mothership_id",
            &source,
            time,
            ship,
        ));
        records.push(text_observation(
            &registry,
            "transponder_beacon_id",
            &source,
            time,
            beacon,
        ));
        records.push(f64_observation(
            &registry,
            "usbl_slant_range_m",
            &source,
            time,
            range,
        ));
        records.push(text_observation(
            &registry,
            "sound_speed_basis",
            &source,
            time,
            basis,
        ));
        records.push(text_observation(
            &registry,
            "sigma_statistic_kind",
            &source,
            time,
            "cep_1sigma_slant_projected",
        ));
        // Rounded producer output: serde_json without `float_roundtrip` may move the last ULP.
        records.push(f64_observation(
            &registry,
            "usbl_error_major_m",
            &source,
            time,
            (range * 0.5_f64.to_radians() * 1_000.0).round() / 1_000.0,
        ));
    }
    // Dropout: the expected range is absent, with the reason retained.
    let mut dropout = f64_observation(
        &registry,
        "usbl_slant_range_m",
        "ship-a/beacon_1",
        1_400_000_000,
        0.0,
    );
    dropout.value = None;
    dropout.missing = Some(MissingValueV1::Unknown {
        detail: "acoustic_blackout gap_ms=400".to_owned(),
    });
    dropout.quality.status = QualityStatusV1::Unknown;
    records.push(dropout);
    // Unfamiliar vendor key from one ship's transceiver.
    let mut vendor = f64_observation(&registry, "usbl_slant_range_m", "ship-b/beacon_1", 1, 3.0);
    vendor.namespace = "vendor.example_usbl".to_owned();
    vendor.semantic_id = "receiver_gain_db".to_owned();
    vendor.unit = Some("dB".to_owned());
    records.push(vendor);

    let stream: Vec<_> = records
        .iter()
        .cloned()
        .map(RecordV1::ObservationExtension)
        .collect();
    let decoded = decode_ndjson(&encode_ndjson(&stream).expect("encode")).expect("decode");
    assert_eq!(decoded, stream, "nothing is merged, overwritten or dropped");

    let mut channels = BTreeSet::new();
    let mut ranges = BTreeMap::new();
    let mut bases = BTreeMap::new();
    let mut statistics = BTreeSet::new();
    let mut missing_reasons = Vec::new();
    let mut unknown_preserved = Vec::new();
    for record in &decoded {
        let RecordV1::ObservationExtension(observation) = record else {
            panic!("only observations were written");
        };
        let outcome = registry
            .validate_observation(observation)
            .expect("admission");
        if let ObservationRegistryOutcomeV1::UnknownPreserved { key } = outcome {
            unknown_preserved.push(key.semantic_id.clone());
            continue;
        }
        channels.insert(observation.source.source_id.clone());
        match (observation.semantic_id.as_str(), &observation.value) {
            ("usbl_slant_range_m", Some(ObservationValueV1::F64(range))) => {
                ranges.insert(observation.source.source_id.clone(), *range);
            }
            ("sound_speed_basis", Some(ObservationValueV1::Text(declared))) => {
                bases.insert(observation.source.source_id.clone(), declared.clone());
            }
            ("sigma_statistic_kind", Some(ObservationValueV1::Text(kind))) => {
                statistics.insert(kind.clone());
            }
            (_, None) => missing_reasons.push(observation.missing.clone()),
            _ => {}
        }
    }
    assert_eq!(
        channels,
        BTreeSet::from(["ship-a/beacon_1".to_owned(), "ship-b/beacon_1".to_owned()]),
        "colliding slot labels stay distinct per mothership"
    );
    assert_eq!(ranges["ship-a/beacon_1"], 250.0);
    assert_eq!(ranges["ship-b/beacon_1"], 410.0);
    assert_eq!(bases["ship-a/beacon_1"], "measured_svp");
    assert_eq!(bases["ship-b/beacon_1"], "assumed_constant");
    assert_eq!(
        statistics,
        BTreeSet::from(["cep_1sigma_slant_projected".to_owned()])
    );
    assert_eq!(
        missing_reasons,
        vec![Some(MissingValueV1::Unknown {
            detail: "acoustic_blackout gap_ms=400".to_owned()
        })]
    );
    assert_eq!(unknown_preserved, vec!["receiver_gain_db".to_owned()]);
}

#[test]
fn symmetric_four_domain_sensor_hydrostatic_and_episode_coverage() {
    let registry = registry();
    let domains = ["air.uav", "ground.ugv", "surface.usv", "subsurface.uuv"];
    let shared_observations = [
        ("attitude_roll_deg", PrimitiveValueKindV1::F64, Some("deg")),
        ("attitude_pitch_deg", PrimitiveValueKindV1::F64, Some("deg")),
        ("attitude_yaw_deg", PrimitiveValueKindV1::F64, Some("deg")),
        ("heading_true_deg", PrimitiveValueKindV1::F64, Some("deg")),
        (
            "angular_rate_z_rad_s",
            PrimitiveValueKindV1::F64,
            Some("rad/s"),
        ),
        ("odom_speed_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        ("odom_vx_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        ("odom_vy_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        ("odom_vz_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        ("ground_speed_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        (
            "course_over_ground_deg",
            PrimitiveValueKindV1::F64,
            Some("deg"),
        ),
        ("battery_voltage_v", PrimitiveValueKindV1::F64, Some("V")),
        ("battery_current_a", PrimitiveValueKindV1::F64, Some("A")),
        (
            "battery_remaining_pct",
            PrimitiveValueKindV1::F64,
            Some("%"),
        ),
        (
            "rangefinder_distance_m",
            PrimitiveValueKindV1::F64,
            Some("m"),
        ),
        (
            "lidar_nearest_obstacle_m",
            PrimitiveValueKindV1::F64,
            Some("m"),
        ),
        (
            "lidar_nearest_bearing_rad",
            PrimitiveValueKindV1::F64,
            Some("rad"),
        ),
        ("fluid_pressure_pa", PrimitiveValueKindV1::F64, Some("Pa")),
        ("sea_pressure_dbar", PrimitiveValueKindV1::F64, Some("dbar")),
        (
            "depth_positive_down_m",
            PrimitiveValueKindV1::F64,
            Some("m"),
        ),
        (
            "reference_atmosphere_hpa",
            PrimitiveValueKindV1::F64,
            Some("hPa"),
        ),
        (
            "water_density_kg_m3",
            PrimitiveValueKindV1::F64,
            Some("kg/m3"),
        ),
        ("depth_conversion_basis", PrimitiveValueKindV1::Text, None),
        ("water_temp_deg_c", PrimitiveValueKindV1::F64, Some("degC")),
        ("air_temp_deg_c", PrimitiveValueKindV1::F64, Some("degC")),
        ("wind_speed_mps", PrimitiveValueKindV1::F64, Some("m/s")),
        ("wind_angle_deg", PrimitiveValueKindV1::F64, Some("deg")),
        (
            "relative_humidity_pct",
            PrimitiveValueKindV1::F64,
            Some("%"),
        ),
        (
            "transducer_angle_deg",
            PrimitiveValueKindV1::F64,
            Some("deg"),
        ),
        ("gnss_rms_m", PrimitiveValueKindV1::F64, Some("m")),
        ("gnss_error_major_m", PrimitiveValueKindV1::F64, Some("m")),
        ("gnss_error_minor_m", PrimitiveValueKindV1::F64, Some("m")),
        (
            "gnss_error_orientation_deg",
            PrimitiveValueKindV1::F64,
            Some("deg"),
        ),
    ];
    let shared_derived = [
        "attitude_roll_deg",
        "attitude_pitch_deg",
        "attitude_yaw_deg",
        "odom_speed_mps",
        "lidar_nearest_obstacle_m",
        "lidar_nearest_bearing_rad",
        "sea_pressure_dbar",
        "depth_positive_down_m",
        "reference_atmosphere_hpa",
        "water_density_kg_m3",
        "depth_conversion_basis",
    ];
    let shared_labels = [
        "gap_exceeds_1.5x_median",
        "timestamps_backwards",
        "chunk_timestamp_count_mismatch",
    ];

    for domain in domains {
        for (semantic_id, expected_kind, expected_unit) in shared_observations {
            let found =
                entry_with_kind(&registry, RegistryKindV1::Observation, domain, semantic_id);
            assert_eq!(found.value_kind, expected_kind, "{domain}/{semantic_id}");
            assert_eq!(
                found.unit.as_deref(),
                expected_unit,
                "{domain}/{semantic_id}"
            );
        }
        for semantic_id in shared_derived {
            let found = entry_with_kind(
                &registry,
                RegistryKindV1::DerivedFeature,
                domain,
                semantic_id,
            );
            assert!(!found.deprecated, "{domain}/{semantic_id}");
        }
        for label in shared_labels {
            let found = entry_with_kind(&registry, RegistryKindV1::AnnotationLabel, domain, label);
            assert_eq!(found.value_kind, PrimitiveValueKindV1::Text);
            assert_eq!(found.unit, None);
        }
    }

    for usbl_id in [
        "usbl_bearing_deg",
        "usbl_elevation_deg",
        "usbl_error_orientation_deg",
    ] {
        let found = entry_with_kind(
            &registry,
            RegistryKindV1::Observation,
            "subsurface.uuv",
            usbl_id,
        );
        assert_eq!(found.value_kind, PrimitiveValueKindV1::F64);
        assert_eq!(found.unit.as_deref(), Some("deg"));
    }
    for usbl_label in [
        "acoustic_blackout",
        "transponder_slot_collision",
        "sound_speed_basis_uncalibrated",
    ] {
        let found = entry_with_kind(
            &registry,
            RegistryKindV1::AnnotationLabel,
            "subsurface.uuv",
            usbl_label,
        );
        assert_eq!(found.value_kind, PrimitiveValueKindV1::Text);
        assert_eq!(found.unit, None);
    }
}
