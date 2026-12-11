#![allow(
    clippy::expect_used,
    clippy::missing_const_for_fn,
    clippy::float_cmp,
    clippy::too_many_lines
)]
//! Cross-language Python -> Rust detached-sidecar round-trip conformance across all 5 bridges
//! (`mavlink_udp`, `ros2_ws`, `nmea0183`, `usbl_replay`, `binary_bus`) and all 4 UXV domains
//! (`air.uav`, `ground.ugv`, `surface.usv`, `subsurface.uuv`).

use std::collections::{BTreeMap, BTreeSet};
use std::path::Path;
use std::process::Command;

use musubi_field_contracts::*;

const REGISTRY_JSON: &str = include_str!("../data/uxv-field-registry-v1.json");

const PYTHON_FIVE_BRIDGES_GENERATOR: &str = r#"
import json
import math
import struct

from musubi_bridges import (
    BinaryBusSidecarBridge,
    HydrostaticDepthConfig,
    MavlinkUdpBridge,
    Nmea0183Bridge,
    Ros2WsBridge,
    UsblReplayEngine,
    binary_bus as bb,
)
from musubi_bridges.sidecar import lint_identifier


class NullNodeClient:
    def __init__(self):
        self.ingested = []
        self.profiles = []

    def ingest(self, **fields):
        self.ingested.append(fields)
        return {"ok": True}

    def ingest_profile(self, **fields):
        self.profiles.append(fields)
        return {"ok": True}


def crc16_mav(data):
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc


CRC_EXTRA = {1: 124, 29: 115, 30: 39, 74: 20, 132: 85, 137: 195, 331: 91}


def mav2(msg_id, payload, *, signed=False, sysid=7, compid=1):
    body = payload.rstrip(b"\0") or b"\0"
    incompat = 0x01 if signed else 0x00
    header = bytes([len(body), incompat, 0, 1, sysid, compid]) + msg_id.to_bytes(3, "little")
    crc = crc16_mav(header + body + bytes([CRC_EXTRA[msg_id]]))
    frame = bytes([0xFD]) + header + body + struct.pack("<H", crc)
    if signed:
        frame += bytes([3]) + (987654).to_bytes(6, "little") + b"\xaa\xbb\xcc\xdd\xee\xff"
    return frame


def nmea_line(body):
    chk = 0
    for ch in body.encode("ascii"):
        chk ^= ch
    return f"${body}*{chk:02X}\r\n".encode("ascii")


out_lines = []

# 1. MAVLink UDP bridge (strictly GNSS-less across all 4 domains!)
sys_status = struct.pack("<IIIHHhHHHHHHb", 1, 1, 1, 250, 24600, -350, 0, 0, 0, 0, 0, 0, 82)
sys_sentinel = struct.pack("<IIIHHhHHHHHHb", 1, 1, 1, 250, 65535, -1, 0, 0, 0, 0, 0, 0, -1)
scaled_p1 = struct.pack("<Iffh", 1200, 1015.0, 0.5, 1950)
scaled_p2 = struct.pack("<Iffh", 1250, 3018.0, 0.0, 1120)
attitude = struct.pack("<I6f", 1300, 0.1, -0.05, 1.2, 0.01, -0.02, 0.15)
vfr_hud = struct.pack("<4fhH", 14.5, 12.2, 40.0, 0.5, 185, 55)
dist_ok = struct.pack("<IHHHBBBB", 1400, 10, 5000, 340, 0, 1, 25, 0)
dist_oob = struct.pack("<IHHHBBBB", 1450, 20, 4000, 4500, 0, 2, 25, 0)
pose_cov = [float("nan")] + [0.0] * 20
vel_cov = [0.04] + [0.0] * 20
half_yaw = math.radians(45.0) / 2.0
odom = struct.pack(
    "<Qfff4fffffff21f21fBB",
    2_500_000,
    4.0,
    -2.0,
    1.0,
    math.cos(half_yaw),
    0.0,
    0.0,
    math.sin(half_yaw),
    1.2,
    -0.5,
    0.0,
    0.0,
    0.0,
    0.08,
    *pose_cov,
    *vel_cov,
    1,
    8,
)

for idx, domain in enumerate(("air", "ground", "surface", "subsurface", "space")):
    hydro = HydrostaticDepthConfig(
        atmosphere_hpa=1018.0,
        water_type="seawater" if idx % 2 == 0 else "freshwater",
        latitude_deg=35.0 if domain == "subsurface" else None,
        atmosphere_measured=(domain == "subsurface"),
        density_measured=(domain == "subsurface"),
    )
    client = NullNodeClient()
    mav_bridge = MavlinkUdpBridge(
        client,
        platform_prefix=f"veh-{domain}",
        platform_domain=domain,
        hydrostatic=hydro,
    )
    for frame in (
        mav2(1, sys_status, signed=True),
        mav2(1, sys_sentinel),
        mav2(29, scaled_p1),
        mav2(137, scaled_p2, signed=True),
        mav2(30, attitude),
        mav2(74, vfr_hud),
        mav2(132, dist_ok),
        mav2(132, dist_oob),
        mav2(331, odom),
    ):
        mav_bridge.ingest_frame(frame)
    assert client.ingested == [], "GNSS-less run must not require position ingest"
    assert mav_bridge.latest[(7, 1)][137]["signature_verified"] is False
    out_lines.extend(mav_bridge.sidecar.drain_lines())

# 2. ROS 2 WebSocket/NDJSON bridge (all 5 SENSOR_TYPES across all 4 domains + command refusal)
ros_msgs = [
    {
        "op": "publish",
        "topic": "/imu/data",
        "msg": {
            "header": {"stamp": {"sec": 100, "nanosec": 250000}},
            "orientation": {"x": 0.0, "y": 0.0, "z": math.sin(half_yaw), "w": math.cos(half_yaw)},
            "angular_velocity": {"x": 0.01, "y": -0.02, "z": 0.25},
        },
    },
    {
        "op": "publish",
        "topic": "/pressure",
        "msg": {"fluid_pressure": 251325.0, "variance": 1.0},
    },
    {
        "op": "publish",
        "topic": "/range",
        "msg": {
            "range": 2.75,
            "min_range": 0.1,
            "max_range": 10.0,
            "radiation_type": 1,
            "field_of_view": 0.2,
        },
    },
    {
        "op": "publish",
        "topic": "/scan",
        "msg": {
            "range_min": 0.15,
            "range_max": 25.0,
            "angle_min": -0.5,
            "angle_increment": 0.25,
            "ranges": [None, 0.05, 8.0, 1.75, 30.0],
        },
    },
    {
        "op": "publish",
        "topic": "/battery_state",
        "msg": {"voltage": 48.4, "current": -6.2, "percentage": 0.73},
    },
    {
        "op": "publish",
        "topic": "/cmd_vel",
        "type": "geometry_msgs/msg/Twist",
        "msg": {"linear": {"x": 1.0}},
    },
]

for domain in ("air", "ground", "surface", "subsurface", "space"):
    ros_bridge = Ros2WsBridge(
        NullNodeClient(),
        platform_id=f"ros-{domain}",
        platform_domain=domain,
        hydrostatic=HydrostaticDepthConfig(water_type="freshwater"),
    )
    ros_bridge.ingest_ndjson(json.dumps(m) for m in ros_msgs)
    assert ros_bridge.stats.refused_reasons == {"forbidden_command_topic": 1}
    out_lines.extend(ros_bridge.sidecar.drain_lines())

# 3. NMEA-0183 bridge across surface, subsurface, and ground (including vendor XDR extension)
nmea_feed = [
    nmea_line("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"),
    nmea_line("HEHDT,274.5,T"),
    nmea_line("YXMTW,13.25,C"),
    nmea_line("GPGST,172814.0,0.012,0.031,0.019,142.5,0.02,0.03,0.04"),
    nmea_line("IIXDR,P,1.01325,B,BARO,C,12.4,C,WTEMP,A,-1.5,D,TRIM,D,18.6,M,DEPTH"),
    nmea_line("IIXDR,G,0.42,,VENDOR_GAIN"),
    nmea_line("GPVTG,88.0,T,85.0,M,6.0,N,11.112,K"),
    nmea_line("WIMWV,35.0,R,5.5,M,A"),
    nmea_line("WIMDA,29.9,I,1.013,B,21.5,C,14.0,C,65.0,,12.0,C,90.0,T,87.0,M,8.0,N,4.1,M"),
    nmea_line("SDDPT,14.0,0.5"),
    nmea_line("SDDBT,36.0,f,11.0,M,6.0,F"),
]
for domain in ("surface", "subsurface", "ground"):
    nmea_bridge = Nmea0183Bridge(
        NullNodeClient(),
        platform_id=f"nmea-{domain}",
        platform_domain=domain,
    )
    nmea_bridge.ingest_lines(nmea_feed)
    assert nmea_bridge.stats.refused_frames == 0
    out_lines.extend(nmea_bridge.sidecar.drain_lines())

# 4. USBL acoustic replay (bearing/elevation/error_orientation + 3 EpisodeAnnotationV1 kinds)
usbl = UsblReplayEngine(gap_threshold_ms=2000)
usbl_records = [
    {
        "mothership_id": "ship-a",
        "transponder_id": "beacon_1",
        "observed_at_ms": 1000,
        "received_at_ms": 1250,
        "mothership_lat_deg": 35.0,
        "mothership_lon_deg": 139.0,
        "bearing_deg": 120.0,
        "elevation_deg": -35.0,
        "error_orientation_deg": 120.0,
        "slant_range_m": 320.0,
        "angular_sigma_deg": 0.4,
        "sound_speed_mps": 1500.0,
        "sound_speed_basis": "assumed_constant",
        "clock_basis": "gps_locked",
    },
    {
        "mothership_id": "ship-b",
        "transponder_id": "beacon_1",
        "observed_at_ms": 1500,
        "received_at_ms": 1700,
        "mothership_lat_deg": 35.01,
        "mothership_lon_deg": 139.01,
        "bearing_deg": 210.0,
        "elevation_deg": -25.0,
        "error_orientation_deg": 210.0,
        "slant_range_m": 280.0,
        "angular_sigma_deg": 0.4,
        "sound_speed_mps": 1495.0,
        "sound_speed_basis": "measured_svp",
        "clock_basis": "gps_locked",
    },
    {
        "mothership_id": "ship-a",
        "transponder_id": "beacon_1",
        "observed_at_ms": 6500,
        "received_at_ms": 6800,
        "mothership_lat_deg": 35.0,
        "mothership_lon_deg": 139.0,
        "bearing_deg": 125.0,
        "elevation_deg": -34.0,
        "error_orientation_deg": 125.0,
        "slant_range_m": 330.0,
        "angular_sigma_deg": 0.4,
        "sound_speed_mps": None,
        "sound_speed_basis": None,
        "clock_basis": "gps_locked",
    },
]
usbl_result = usbl.replay(usbl_records)
assert len(usbl_result["episode_lines"]) == 3
out_lines.extend(usbl.sidecar.drain_lines())

# 5. Binary & CAN bus across all 4 domains + drop EpisodeAnnotationV1
profiles = {p["name"]: p for p in bb.load_builtin_binary_profiles()}

# 5a. Air: DroneCAN static pressure + ESC status
air_bus = BinaryBusSidecarBridge(domain="air", source_id="uav-can0")
drone_prof = profiles["dronecan_esc_gnss_baro"]
msg_press = next(m for m in drone_prof["can"]["messages"] if m["name"] == "air_data_static_pressure")
payload_press = bb.build_synthetic_can_payload(
    msg_press, {"static_pressure": 101325.0, "static_pressure_variance": 1.0}
)
candump_air = "\n".join(
    bb.candump_line(cid, data, timestamp_s=1700000000.0 + i * 0.01)
    for i, (cid, data) in enumerate(bb.dronecan_transfer_frames(msg_press, payload_press))
)
air_bus.ingest_candump(drone_prof, candump_air)
air_bus.ingest_sidecar_blob(
    b"CHK1aaCHK1bbCHK1ccCHK1dd",
    media_type="application/octet-stream",
    chunk_magic=b"CHK1",
    timestamps_ns=[0, 100, 200, 900],
)
out_lines.extend(air_bus.sidecar.drain_lines())

# 5b. Ground: Custom DBC with canonical speed, vendor signal, and quarantined command message
dbc_ground = '''VERSION ""
BS_:
BU_: ECU
BO_ 256 VehicleFrame: 8 ECU
 SG_ WheelBasedVehicleSpeed : 0|16@1+ (0.01,0) [0|250] "km/h" ECU
 SG_ HydraulicTemp : 16|16@1- (0.1,0) [-40|150] "degC" ECU
BO_ 257 ActuatorCmd: 8 ECU
 SG_ TargetTorque : 0|16@1+ (1,0) [0|500] "Nm" ECU
'''
ground_bus = BinaryBusSidecarBridge(domain="ground", source_id="ugv-can0")
candump_ground = "\n".join([
    bb.candump_line(256, struct.pack("<Hh", 3600, 425) + bytes(4), extended=False),
    bb.candump_line(257, struct.pack("<H", 100) + bytes(6), extended=False),
])
rep_ground = ground_bus.ingest_candump(dbc_ground, candump_ground)
assert rep_ground["stats"]["quarantined"] == 1
ground_bus.ingest_sidecar_blob(
    b"MCAP1MCAP2MCAP3",
    media_type="application/x-mcap",
    chunk_magic=b"MCAP",
    timestamps_ns=[0, 20, 10, 30],
)
out_lines.extend(ground_bus.sidecar.drain_lines())

# 5c. Surface: Modbus RTU weather station
surface_bus = BinaryBusSidecarBridge(domain="surface", source_id="usv-rs485")
weather_prof = profiles["modbus_rtu_weather"]
weather_frame = bb.build_synthetic_frame(
    weather_prof,
    {
        "air_temperature": 215,
        "relative_humidity": 680,
        "barometric_pressure": 10132,
        "wind_speed": 540,
        "wind_direction": 1800,
    },
)
surface_bus.ingest_binary_stream(weather_prof, weather_frame)
surface_bus.ingest_sidecar_blob(
    b"SON1xxSON1yySON1zz",
    media_type="application/octet-stream",
    chunk_magic=b"SON1",
    timestamps_ns=[100, 200],
)
out_lines.extend(surface_bus.sidecar.drain_lines())

# 5d. Subsurface: Modbus RTU CTD probe
sub_bus = BinaryBusSidecarBridge(domain="subsurface", source_id="uuv-rs485")
ctd_prof = profiles["modbus_rtu_ctd"]
ctd_frame = bb.build_synthetic_frame(
    ctd_prof,
    {
        "conductivity": 4200,
        "temperature": 8450,
        "pressure": 150000,
        "salinity": 34800,
        "sound_velocity": 14985,
    },
)
sub_bus.ingest_binary_stream(ctd_prof, ctd_frame)
sub_bus.ingest_sidecar_blob(
    b"DVL1aaDVL1bbDVL1ccDVL1dd",
    media_type="application/octet-stream",
    chunk_magic=b"DVL1",
    timestamps_ns=[10, 20, 30, 200],
)
out_lines.extend(sub_bus.sidecar.drain_lines())

# Python-side command identifier gate check
for bad in ("cmd_vel", "actuate_fin", "recommended_action", "vehicle.command.mode"):
    try:
        lint_identifier(bad)
    except ValueError:
        continue
    raise AssertionError(f"expected lint_identifier rejection for {bad}")

print("\n".join(out_lines))
"#;

fn registry() -> RegistryV1 {
    serde_json::from_str(REGISTRY_JSON).expect("registry JSON deserializes")
}

fn digest(ch: char) -> DigestV1 {
    DigestV1::new(format!("sha256:{}", ch.to_string().repeat(64))).expect("valid digest")
}

#[test]
fn python_five_bridges_across_four_domains_round_trip_and_validate_in_rust() {
    let manifest_dir = Path::new(env!("CARGO_MANIFEST_DIR"));
    let workspace_root = manifest_dir
        .ancestors()
        .nth(2)
        .expect("workspace root above crates/field-contracts");
    let python_root = workspace_root.join("python");

    let output = Command::new("python3")
        .arg("-B")
        .arg("-c")
        .arg(PYTHON_FIVE_BRIDGES_GENERATOR)
        .env("PYTHONDONTWRITEBYTECODE", "1")
        .env("PYTHONPATH", &python_root)
        .output()
        .expect("invoke python3 generator for all 5 bridges");

    assert!(
        output.status.success(),
        "python3 generator failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );

    let decoded = decode_ndjson(&output.stdout).expect("Rust decode_ndjson validates every record");
    assert!(
        decoded.len() >= 120,
        "expected comprehensive 5-bridge x 4-domain record corpus, got {}",
        decoded.len()
    );

    // Lossless encode -> decode -> encode fixed point.
    let reencoded = encode_ndjson(&decoded).expect("Rust encode_ndjson succeeds");
    let redecoded = decode_ndjson(&reencoded).expect("Rust re-decode succeeds");
    assert_eq!(redecoded, decoded);

    let registry = registry();
    registry.validate().expect("public UXV registry validates");

    let mut known_by_namespace: BTreeMap<String, BTreeSet<String>> = BTreeMap::new();
    let mut unknown_preserved: BTreeSet<String> = BTreeSet::new();
    let mut episode_labels: BTreeSet<String> = BTreeSet::new();
    let mut episode_namespaces: BTreeSet<String> = BTreeSet::new();
    let mut sample_observation: Option<ObservationExtensionV1> = None;

    for record in &decoded {
        match record {
            RecordV1::ObservationExtension(obs) => {
                sample_observation.get_or_insert_with(|| obs.clone());
                match registry
                    .validate_observation(obs)
                    .expect("observation passes registry type/unit check")
                {
                    ObservationRegistryOutcomeV1::KnownValidated { key } => {
                        known_by_namespace
                            .entry(key.namespace)
                            .or_default()
                            .insert(key.semantic_id);
                    }
                    ObservationRegistryOutcomeV1::UnknownPreserved { key } => {
                        unknown_preserved.insert(format!("{}/{}", key.namespace, key.semantic_id));
                    }
                }
            }
            RecordV1::EpisodeAnnotation(ann) => {
                // Automated bridge annotations never self-promote to confirmed oracle ground truth.
                assert_ne!(ann.annotation_kind, AnnotationKindV1::GroundTruth);
                assert_ne!(ann.certainty, AnnotationCertaintyV1::Confirmed);
                assert!(ann.window_start_ns <= ann.window_end_ns);
                match registry
                    .validate_annotation(ann)
                    .expect("episode annotation passes registry label check")
                {
                    AnnotationRegistryOutcomeV1::KnownValidated { key } => {
                        episode_namespaces.insert(key.namespace);
                        episode_labels.insert(key.semantic_id);
                    }
                    AnnotationRegistryOutcomeV1::UnknownPreserved { key } => {
                        panic!("expected bridge episode label to be registered: {key}");
                    }
                }
            }
            other => panic!("unexpected record variant from bridges: {other:?}"),
        }
    }

    // All 5 autonomous/space domains received KnownValidated observations across the GNSS-less and multi-sensor bridges.
    for domain in [
        "air.uav",
        "ground.ugv",
        "surface.usv",
        "subsurface.uuv",
        "space.sat",
    ] {
        let semantics = known_by_namespace
            .get(domain)
            .unwrap_or_else(|| panic!("missing KnownValidated observations for {domain}"));
        for core_id in [
            "attitude_roll_deg",
            "attitude_pitch_deg",
            "attitude_yaw_deg",
            "angular_rate_z_rad_s",
            "odom_speed_mps",
            "battery_voltage_v",
            "battery_current_a",
            "battery_remaining_pct",
            "rangefinder_distance_m",
            "lidar_nearest_obstacle_m",
            "lidar_nearest_bearing_rad",
            "fluid_pressure_pa",
            "sea_pressure_dbar",
            "depth_positive_down_m",
        ] {
            assert!(
                semantics.contains(core_id),
                "{domain} missing KnownValidated semantic {core_id}"
            );
        }
    }

    // Subsurface hydrostatic provenance & USBL geometry semantics are KnownValidated.
    let subsurface = &known_by_namespace["subsurface.uuv"];
    for sub_id in [
        "depth_conversion_basis",
        "reference_atmosphere_hpa",
        "water_density_kg_m3",
        "usbl_bearing_deg",
        "usbl_elevation_deg",
        "usbl_error_orientation_deg",
        "sound_speed_applied_mps",
    ] {
        assert!(
            subsurface.contains(sub_id),
            "subsurface.uuv missing {sub_id}"
        );
    }

    // Surface NMEA-0183 HDT/MTW/GST/XDR/VTG/MWV/MDA semantics are KnownValidated.
    let surface = &known_by_namespace["surface.usv"];
    for surf_id in [
        "heading_true_deg",
        "water_temp_deg_c",
        "air_temp_deg_c",
        "gnss_rms_m",
        "gnss_error_major_m",
        "gnss_error_minor_m",
        "gnss_error_orientation_deg",
        "transducer_angle_deg",
        "course_over_ground_deg",
        "ground_speed_mps",
        "wind_apparent_mps",
    ] {
        assert!(surface.contains(surf_id), "surface.usv missing {surf_id}");
    }

    // Unfamiliar vendor XDR & CAN DBC extensions survive round-trip as UnknownPreserved.
    assert!(
        unknown_preserved.contains("surface.usv/xdr_vendor_gain"),
        "expected vendor XDR extension in UnknownPreserved, got {unknown_preserved:?}"
    );
    assert!(
        unknown_preserved.contains("ground.ugv/can.vehicle_frame.hydraulic_temp"),
        "expected vendor DBC signal in UnknownPreserved, got {unknown_preserved:?}"
    );

    // Command-shaped identifiers are rejected even on otherwise valid vendor observations.
    let base_obs = sample_observation.expect("at least one observation");
    for forbidden_id in [
        "cmd_vel_x",
        "actuate_thruster",
        "dispatch_waypoint",
        "recommended_action",
    ] {
        let mut bad = base_obs.clone();
        bad.namespace = "vendor.custom".to_owned();
        bad.semantic_id = forbidden_id.to_owned();
        assert!(
            registry.validate_observation(&bad).is_err(),
            "command-shaped identifier {forbidden_id} must be rejected"
        );
    }

    // All 6 EpisodeAnnotationV1 labels across all 4 domains validated as KnownValidated.
    assert_eq!(
        episode_namespaces,
        BTreeSet::from([
            "air.uav".to_owned(),
            "ground.ugv".to_owned(),
            "surface.usv".to_owned(),
            "subsurface.uuv".to_owned(),
        ])
    );
    for expected_label in [
        "acoustic_blackout",
        "transponder_slot_collision",
        "sound_speed_basis_uncalibrated",
        "gap_exceeds_1.5x_median",
        "timestamps_backwards",
        "chunk_timestamp_count_mismatch",
    ] {
        assert!(
            episode_labels.contains(expected_label),
            "missing validated episode label {expected_label}"
        );
    }
}

#[test]
fn episode_annotation_and_human_seal_enforce_non_authority_invariants() {
    // 1. Model outputs and operator annotations can never claim confirmed ground truth.
    let evidence = vec![ArtifactReferenceV1 {
        digest: digest('a'),
        media_type: "application/x-ndjson".to_owned(),
        role: ArtifactRoleV1::Evidence,
    }];
    let model_confirmed = EpisodeAnnotationV1 {
        schema_version: SCHEMA_VERSION_V1.to_owned(),
        episode_id: "ep_model_1".to_owned(),
        window_start_ns: 100,
        window_end_ns: 200,
        taxonomy_namespace: "subsurface.uuv".to_owned(),
        taxonomy_version: "1.0.0".to_owned(),
        label: "acoustic_blackout".to_owned(),
        annotation_kind: AnnotationKindV1::GroundTruth,
        certainty: AnnotationCertaintyV1::Confirmed,
        label_source: AnnotationSourceV1::ModelOutput {
            model_id: "acoustic_detector".to_owned(),
            model_version: "1.0.0".to_owned(),
        },
        annotator_id: "detector_service".to_owned(),
        evidence,
    };
    assert!(model_confirmed.validate().is_err());

    let operator_confirmed = EpisodeAnnotationV1 {
        label_source: AnnotationSourceV1::OperatorAnnotation,
        ..model_confirmed.clone()
    };
    assert!(operator_confirmed.validate().is_err());

    // Controlled fixture with independent evidence CAN record confirmed ground truth.
    let fixture_confirmed = EpisodeAnnotationV1 {
        label_source: AnnotationSourceV1::ControlledFixture,
        ..model_confirmed
    };
    fixture_confirmed
        .validate()
        .expect("controlled fixture with evidence role validates");

    // 2. Machine verification reports and detached human seals never authorize runtime hot reload or load.
    let check_ids = [
        VerificationCheckIdV1::ManifestValid,
        VerificationCheckIdV1::DeclaredBasePinMatch,
        VerificationCheckIdV1::InputDigestMatch,
        VerificationCheckIdV1::OracleDigestMatch,
        VerificationCheckIdV1::CandidateArtifactSetWithinAllowlist,
        VerificationCheckIdV1::GeneratorVerifierDistinct,
        VerificationCheckIdV1::AdapterConformance,
        VerificationCheckIdV1::ArchitectureFitness,
        VerificationCheckIdV1::RuntimeEgressZero,
    ];
    let checks: Vec<_> = check_ids
        .into_iter()
        .map(|check_id| VerificationCheckV1 {
            check_id,
            status: CheckStatusV1::Pass,
            detail_code: "CHECK_OK".to_owned(),
            evidence: ArtifactReferenceV1 {
                digest: digest('b'),
                media_type: "application/json".to_owned(),
                role: ArtifactRoleV1::Receipt,
            },
        })
        .collect();

    let report = VerificationReportV1 {
        schema_version: SCHEMA_VERSION_V1.to_owned(),
        case_id: "sidecar_five_bridges_case".to_owned(),
        candidate_kind: CandidateKindV1::Adapter,
        generator_actor_id: "candidate_builder".to_owned(),
        verifier_actor_id: "independent_verifier".to_owned(),
        input_manifest_digest: digest('c'),
        candidate_digest: digest('d'),
        checks,
        abstention_reasons: Vec::new(),
        disposition: VerificationDispositionV1::AwaitingHumanSeal,
        hot_reload_applied: false,
        runtime_load_authorized: false,
        claim_ceiling: ClaimCeilingV1::SimSelfAttest,
    };
    report
        .validate()
        .expect("awaiting_human_seal report validates");

    let mut hot_reload = report.clone();
    hot_reload.hot_reload_applied = true;
    assert!(hot_reload.validate().is_err());

    let mut machine_authorized = report.clone();
    machine_authorized.runtime_load_authorized = true;
    assert!(machine_authorized.validate().is_err());

    let report_digest = report.receipt_digest().expect("canonical receipt digest");
    let valid_seal = HumanSealV1 {
        schema_version: SCHEMA_VERSION_V1.to_owned(),
        report_digest,
        candidate_digest: digest('d'),
        approver_id: "designated_human_reviewer".to_owned(),
        identity_basis: IdentityBasisV1::SelfAttested,
        decision: HumanSealDecisionV1::ApproveForNextStart,
        sealed_at_ns: 1_700_000_000_000_000_000,
        runtime_load_authorized: false,
    };
    valid_seal
        .validate_against_report(&report)
        .expect("detached seal over exact digests validates");

    // Even a valid human seal cannot set runtime_load_authorized = true in field-contracts.
    let mut overreaching_seal = valid_seal.clone();
    overreaching_seal.runtime_load_authorized = true;
    assert!(overreaching_seal.validate().is_err());
    assert!(overreaching_seal.validate_against_report(&report).is_err());

    // Seal bound to a different candidate digest is rejected.
    let mut wrong_candidate = valid_seal.clone();
    wrong_candidate.candidate_digest = digest('f');
    assert!(wrong_candidate.validate_against_report(&report).is_err());

    // HumanSealV1 round-trips in the same NDJSON stream alongside observations and episodes.
    let stream = encode_ndjson(&[RecordV1::HumanSeal(valid_seal.clone())]).expect("encode seal");
    let parsed = decode_ndjson(&stream).expect("decode seal");
    assert_eq!(parsed, vec![RecordV1::HumanSeal(valid_seal)]);
}
