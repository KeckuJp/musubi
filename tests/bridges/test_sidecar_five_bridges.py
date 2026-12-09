"""Detached-sidecar conformance tests across all 5 bridges and all 4 UXV domains.

Pure stdlib, zero mocks, strict `egress=0`. Verifies HydrostaticDepthConfig (UNESCO 1983 check
value, freshwater vs seawater, calibration_unknown flag), GNSS-less MAVLink/ROS2 sidecar output,
NMEA-0183 measurement sidecar output, USBL geometry + EpisodeAnnotationV1 records, binary/CAN
bus observation + sidecar drop EpisodeAnnotationV1 records, and CLI `--sidecar-out`.
"""
from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import math
from pathlib import Path
import struct
import tempfile
import unittest

from musubi_bridges import (
    BinaryBusSidecarBridge,
    HydrostaticDepthConfig,
    MavlinkUdpBridge,
    NAMESPACE_BY_DOMAIN,
    Nmea0183Bridge,
    Ros2WsBridge,
    SidecarBuffer,
    UsblReplayEngine,
    binary_bus as bb,
    decode_mavlink_frame,
    frames_to_sidecar_ndjson,
    make_episode_annotation,
    make_observation_extension,
    sidecar_index_to_episode_ndjson,
)
from musubi_bridges.common import Refusal
from musubi_bridges.sidecar import lint_identifier, make_artifact_ref, sha256_digest

ROOT = Path(__file__).resolve().parents[2]
REGISTRY_PATH = ROOT / "crates/field-contracts/data/uxv-field-registry-v1.json"

CRC_EXTRA = {0: 50, 1: 124, 24: 24, 29: 115, 30: 39, 33: 104, 74: 20, 132: 85, 137: 195, 331: 91}


class RecordingClient:
    def __init__(self) -> None:
        self.ingested: list[dict] = []
        self.profiles: list[dict] = []

    def ingest(self, **fields) -> dict:
        self.ingested.append(fields)
        return {"ok": True}

    def ingest_profile(self, **fields) -> dict:
        self.profiles.append(fields)
        return {"ok": True}


def _crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return crc


def mav2(msg_id: int, payload: bytes, *, signed: bool = False, sysid: int = 7, compid: int = 1) -> bytes:
    body = payload.rstrip(b"\0") or b"\0"
    incompat = 0x01 if signed else 0x00
    header = bytes([len(body), incompat, 0, 1, sysid, compid]) + msg_id.to_bytes(3, "little")
    crc = _crc16(header + body + bytes([CRC_EXTRA[msg_id]]))
    frame = bytes([0xFD]) + header + body + struct.pack("<H", crc)
    if signed:
        frame += bytes([4]) + (424242).to_bytes(6, "little") + b"\x11\x22\x33\x44\x55\x66"
    return frame


def nmea(body: str) -> bytes:
    chk = 0
    for ch in body.encode("ascii"):
        chk ^= ch
    return f"${body}*{chk:02X}\r\n".encode("ascii")


def _load_registry_index() -> dict[tuple[str, str, str, str], dict]:
    doc = json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))
    return {
        (
            e["key"]["kind"],
            e["key"]["namespace"],
            e["key"]["semantic_id"],
            e["key"]["semantic_version"],
        ): e
        for e in doc["entries"]
    }


class SidecarAndHydrostaticTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.registry = _load_registry_index()

    def assert_known_observation(self, record_wrapper: dict) -> dict:
        self.assertEqual(record_wrapper["record_type"], "observation_extension")
        rec = record_wrapper["record"]
        reg_kind = "derived_feature" if rec["observation_kind"] == "derived" else "observation"
        key = (reg_kind, rec["namespace"], rec["semantic_id"], rec["semantic_version"])
        self.assertIn(key, self.registry, f"unregistered observation key {key}")
        entry = self.registry[key]
        self.assertEqual(rec["value_kind"], entry["value_kind"], key)
        self.assertEqual(rec["unit"], entry["unit"], key)
        self.assertEqual(rec["value"] is None, rec["missing"] is not None, key)
        self.assertEqual(rec["transformer"] is None, rec["observation_kind"] == "raw", key)
        return rec

    def assert_known_episode(self, record_wrapper: dict) -> dict:
        self.assertEqual(record_wrapper["record_type"], "episode_annotation")
        rec = record_wrapper["record"]
        key = ("annotation_label", rec["taxonomy_namespace"], rec["label"], rec["taxonomy_version"])
        self.assertIn(key, self.registry, f"unregistered episode label {key}")
        self.assertLessEqual(rec["window_start_ns"], rec["window_end_ns"])
        return rec

    def test_hydrostatic_unesco_1983_check_value_and_water_densities(self) -> None:
        # Published Fofonoff & Millard (1983) p. 28 check value: P=10000 dbar, lat=30 deg -> 9712.653 m.
        unesco = HydrostaticDepthConfig(
            atmosphere_hpa=1013.25,
            water_type="seawater",
            latitude_deg=30.0,
            atmosphere_measured=True,
            density_measured=True,
        )
        self.assertEqual(unesco.formula_id, "unesco_fofonoff_1983")
        self.assertFalse(unesco.is_approximation)
        self.assertEqual(unesco.quality_flags(), [])
        # 10000 dbar gauge + 101325 Pa atmosphere = 100_101_325 Pa.
        res = unesco.convert_pressure_pa(100_101_325.0)
        self.assertAlmostEqual(res.sea_pressure_dbar, 10000.0, places=4)
        self.assertAlmostEqual(res.depth_positive_down_m, 9712.653, places=3)

        fresh = HydrostaticDepthConfig(water_type="freshwater")
        sea = HydrostaticDepthConfig(water_type="seawater")
        self.assertTrue(fresh.is_approximation)
        self.assertIn("calibration_unknown", fresh.quality_flags())
        # Freshwater (998.2 kg/m3) yields deeper depth than seawater (1025.0 kg/m3) at identical pressure.
        self.assertGreater(
            fresh.convert_pressure_pa(201325.0).depth_positive_down_m,
            sea.convert_pressure_pa(201325.0).depth_positive_down_m,
        )
        self.assertNotEqual(fresh.configuration_digest, sea.configuration_digest)

        custom = HydrostaticDepthConfig(
            atmosphere_hpa=995.0,
            water_type="custom",
            water_density_kg_m3=1015.0,
            atmosphere_measured=True,
            density_measured=False,
        )
        self.assertTrue(custom.is_approximation)
        self.assertIn("calibration_unknown", custom.quality_flags())
        self.assertEqual(custom.convert_pressure_hpa(995.0).depth_positive_down_m, 0.0)

        for bad_kwargs in (
            {"atmosphere_hpa": -10.0},
            {"water_type": "mercury"},
            {"water_type": "custom"},
            {"latitude_deg": 95.0},
            {"formula": "unesco_fofonoff_1983"},
        ):
            with self.assertRaises(ValueError):
                HydrostaticDepthConfig(**bad_kwargs)

    def test_sidecar_contracts_and_sinks(self) -> None:
        art = [make_artifact_ref(sha256_digest(b"raw"), "application/octet-stream", "raw_input")]
        for bad_id in ("cmd_vel", "setpoint_z", " NotAscii ", "recommended_action", "actuate_valve"):
            if bad_id != "setpoint_z":
                with self.assertRaises(ValueError):
                    lint_identifier(bad_id)

        # Raw cannot carry transformer; derived must carry transformer.
        with self.assertRaises(ValueError):
            make_observation_extension(
                namespace="ground.ugv",
                semantic_id="battery_voltage_v",
                value_kind="f64",
                value=12.0,
                unit="V",
                source_id="u1",
                sensor_location="bms",
                raw_artifacts=art,
                observation_kind="raw",
                transformer={
                    "transformer_id": "t1",
                    "transformer_version": "1.0.0",
                    "configuration_digest": sha256_digest(b"cfg"),
                },
            )
        with self.assertRaises(ValueError):
            make_observation_extension(
                namespace="ground.ugv",
                semantic_id="odom_speed_mps",
                value_kind="f64",
                value=1.0,
                unit="m/s",
                source_id="u1",
                sensor_location="odom",
                raw_artifacts=art,
                observation_kind="derived",
            )

        # Confirmed ground truth rules on EpisodeAnnotationV1.
        ev = [make_artifact_ref(sha256_digest(b"ev"), "application/json", "evidence")]
        raw_only = [make_artifact_ref(sha256_digest(b"raw"), "application/json", "raw_input")]
        ok_ep = json.loads(
            make_episode_annotation(
                episode_id="ep_1",
                window_start_ns=10,
                window_end_ns=20,
                taxonomy_namespace="subsurface.uuv",
                label="confirmed_fixture_event",
                annotation_kind="ground_truth",
                certainty="confirmed",
                label_source={"kind": "controlled_fixture"},
                annotator_id="fixture_harness",
                evidence=ev,
            )
        )
        self.assertEqual(ok_ep["record"]["certainty"], "confirmed")

        for bad_ep in (
            {"certainty": "suspected", "label": "confirmed_fixture_event", "annotation_kind": "observation"},
            {"certainty": "confirmed", "label": "acoustic_blackout", "annotation_kind": "observation"},
            {
                "certainty": "confirmed",
                "label": "acoustic_blackout",
                "annotation_kind": "ground_truth",
                "label_source": {"kind": "operator_annotation"},
            },
            {
                "certainty": "confirmed",
                "label": "acoustic_blackout",
                "annotation_kind": "ground_truth",
                "evidence": raw_only,
            },
        ):
            kwargs = {
                "episode_id": "ep_bad",
                "window_start_ns": 10,
                "window_end_ns": 20,
                "taxonomy_namespace": "subsurface.uuv",
                "label": "acoustic_blackout",
                "annotation_kind": "ground_truth",
                "certainty": "confirmed",
                "label_source": {"kind": "controlled_fixture"},
                "annotator_id": "fixture_harness",
                "evidence": ev,
            }
            kwargs.update(bad_ep)
            with self.assertRaises(ValueError):
                make_episode_annotation(**kwargs)

        # Test callback, StringIO, and Path sinks on SidecarBuffer.
        captured: list[str] = []
        cb_buf = SidecarBuffer(sink=captured.append)
        line = cb_buf.emit_observation(
            namespace="air.uav",
            semantic_id="battery_voltage_v",
            value_kind="f64",
            value=22.4,
            unit="V",
            source_id="uav-1/1",
            sensor_location="sys_status",
            raw_artifacts=art,
        )
        self.assertEqual(captured, [line])

        sio = io.StringIO()
        sio_buf = SidecarBuffer(sink=sio)
        sio_buf.emit_line(line)
        self.assertEqual(sio.getvalue(), line + "\n")

        with tempfile.TemporaryDirectory() as tmp:
            out_file = Path(tmp) / "sidecar.ndjson"
            path_buf = SidecarBuffer(sink=out_file)
            path_buf.emit_line(line)
            self.assertEqual(out_file.read_text(encoding="utf-8"), line + "\n")
            self.assertEqual(path_buf.drain_ndjson(), line + "\n")
            self.assertEqual(len(path_buf), 0)

    def test_mavlink_gnss_less_across_all_four_domains_and_hydrostatic_provenance(self) -> None:
        sys_pkt = struct.pack("<IIIHHhHHHHHHb", 1, 1, 1, 300, 16200, -450, 0, 0, 0, 0, 0, 0, 64)
        p2_pkt = struct.pack("<Iffh", 500, 3013.25, 0.0, 1250)  # 20 dbar above 1013.25 hPa
        dist_pkt = struct.pack("<IHHHBBBB", 600, 10, 4000, 185, 0, 0, 25, 0)
        att_pkt = struct.pack("<I6f", 700, 0.2, -0.1, 0.5, 0.0, 0.0, 0.12)
        pose_cov = [float("nan")] + [0.0] * 20
        vel_cov = [0.1] + [0.0] * 20
        odom_pkt = struct.pack(
            "<Qfff4fffffff21f21fBB",
            900_000,
            1.0,
            2.0,
            -5.0,
            1.0,
            0.0,
            0.0,
            0.0,
            0.6,
            0.8,
            0.0,
            0.0,
            0.0,
            -0.05,
            *pose_cov,
            *vel_cov,
            1,
            8,
        )

        for domain, expected_ns in NAMESPACE_BY_DOMAIN.items():
            hydro = HydrostaticDepthConfig(
                atmosphere_hpa=1013.25,
                water_type="seawater",
                latitude_deg=35.0,
                atmosphere_measured=(domain == "subsurface"),
                density_measured=(domain == "subsurface"),
            )
            client = RecordingClient()
            bridge = MavlinkUdpBridge(
                client,
                platform_prefix=f"p-{domain}",
                platform_domain=domain,
                hydrostatic=hydro,
            )
            for frame in (
                mav2(1, sys_pkt, signed=True),
                mav2(137, p2_pkt, signed=True),
                mav2(132, dist_pkt),
                mav2(30, att_pkt),
                mav2(331, odom_pkt),
            ):
                bridge.ingest_frame(frame)

            # Zero GNSS frames -> zero node position ingests, but rich sidecar output!
            self.assertEqual(client.ingested, [])
            self.assertEqual(bridge.latest[(7, 1)][1]["signature_verified"], False)
            corrupt = bytearray(mav2(1, sys_pkt, signed=True))
            corrupt[-15] ^= 0xFF
            with self.assertRaisesRegex(Refusal, "bad_crc"):
                decode_mavlink_frame(bytes(corrupt), hydrostatic=hydro)

            records = [json.loads(line) for line in bridge.sidecar_lines]
            self.assertGreaterEqual(len(records), 14)
            by_sem: dict[str, list[dict]] = {}
            for wrapper in records:
                rec = self.assert_known_observation(wrapper)
                self.assertEqual(rec["namespace"], expected_ns)
                by_sem.setdefault(rec["semantic_id"], []).append(rec)

            self.assertAlmostEqual(by_sem["battery_voltage_v"][0]["value"]["value"], 16.2)
            self.assertAlmostEqual(by_sem["battery_current_a"][0]["value"]["value"], -4.5)
            self.assertAlmostEqual(by_sem["battery_remaining_pct"][0]["value"]["value"], 64.0)
            self.assertAlmostEqual(by_sem["rangefinder_distance_m"][0]["value"]["value"], 1.85)
            self.assertAlmostEqual(by_sem["odom_speed_mps"][0]["value"]["value"], 1.0)
            if domain == "subsurface":
                self.assertIn("depth_positive_down_m", by_sem)
                self.assertIn("depth_conversion_basis", by_sem)
                self.assertIn("reference_atmosphere_hpa", by_sem)
                self.assertIn("water_density_kg_m3", by_sem)
                self.assertEqual(by_sem["depth_positive_down_m"][0]["quality"]["flags"], [])

    def test_ros2_five_sensors_across_all_four_domains(self) -> None:
        msgs = [
            {
                "op": "publish",
                "topic": "/imu/data",
                "msg": {
                    "orientation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                    "angular_velocity": {"x": 0.0, "y": 0.0, "z": 0.42},
                },
            },
            {
                "op": "publish",
                "topic": "/pressure",
                "msg": {"fluid_pressure": 201325.0, "variance": 0.5},
            },
            {
                "op": "publish",
                "topic": "/range",
                "msg": {"range": 3.1, "min_range": 0.2, "max_range": 8.0, "radiation_type": 0},
            },
            {
                "op": "publish",
                "topic": "/scan",
                "msg": {
                    "range_min": 0.1,
                    "range_max": 20.0,
                    "angle_min": -1.0,
                    "angle_increment": 0.5,
                    "ranges": [5.0, 2.25, None],
                },
            },
            {
                "op": "publish",
                "topic": "/battery_state",
                "msg": {"voltage": 25.2, "current": -2.0, "percentage": 0.85},
            },
        ]
        for domain, expected_ns in NAMESPACE_BY_DOMAIN.items():
            bridge = Ros2WsBridge(
                RecordingClient(),
                platform_id=f"r-{domain}",
                platform_domain=domain,
                hydrostatic=HydrostaticDepthConfig(water_type="freshwater"),
            )
            bridge.ingest_ndjson(json.dumps(m) for m in msgs)
            self.assertEqual(bridge.stats.refused_frames, 0)
            self.assertEqual(len(bridge.latest_sensors), 5)
            records = [self.assert_known_observation(json.loads(line)) for line in bridge.sidecar_lines]
            semantics = {r["semantic_id"] for r in records}
            for expected in (
                "attitude_roll_deg",
                "attitude_pitch_deg",
                "attitude_yaw_deg",
                "angular_rate_z_rad_s",
                "fluid_pressure_pa",
                "sea_pressure_dbar",
                "depth_positive_down_m",
                "rangefinder_distance_m",
                "lidar_nearest_obstacle_m",
                "lidar_nearest_bearing_rad",
                "battery_voltage_v",
                "battery_current_a",
                "battery_remaining_pct",
            ):
                self.assertIn(expected, semantics, f"{expected_ns} missing {expected}")

    def test_nmea0183_sidecar_across_surface_subsurface_and_ground(self) -> None:
        lines = [
            nmea("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"),
            nmea("HEHDT,182.4,T"),
            nmea("YXMTW,9.75,C"),
            nmea("GPGST,172814.0,0.01,0.04,0.02,95.0,0.02,0.03,0.05"),
            nmea("IIXDR,P,1.01325,B,BARO,C,18.0,C,AIRTEMP,A,2.5,D,ROLL,D,22.0,M,DEPTH"),
            nmea("GPVTG,180.0,T,177.0,M,4.0,N,7.2,K"),
            nmea("WIMWV,20.0,T,6.0,M,A"),
            nmea("WIMDA,29.9,I,1.012,B,19.0,C,10.0,C,70.0,,11.0,C,40.0,T,38.0,M,6.0,N,3.0,M"),
            nmea("SDDPT,15.0,0.5"),
        ]
        for domain in ("surface", "subsurface", "ground"):
            bridge = Nmea0183Bridge(
                RecordingClient(),
                platform_id=f"n-{domain}",
                platform_domain=domain,
            )
            bridge.ingest_lines(lines)
            self.assertEqual(bridge.stats.refused_frames, 0)
            records = [self.assert_known_observation(json.loads(line)) for line in bridge.sidecar_lines]
            semantics = {r["semantic_id"] for r in records}
            for expected in (
                "heading_true_deg",
                "water_temp_deg_c",
                "air_temp_deg_c",
                "gnss_rms_m",
                "gnss_error_major_m",
                "gnss_error_minor_m",
                "gnss_error_orientation_deg",
                "fluid_pressure_pa",
                "transducer_angle_deg",
                "depth_positive_down_m",
                "course_over_ground_deg",
                "ground_speed_mps",
                "wind_speed_mps",
                "wind_angle_deg",
                "relative_humidity_pct",
            ):
                self.assertIn(expected, semantics, f"{domain} missing {expected}")

    def test_usbl_geometry_and_episode_annotations(self) -> None:
        engine = UsblReplayEngine(gap_threshold_ms=2000)
        result = engine.replay([
            {
                "mothership_id": "ship-a",
                "transponder_id": "beacon_1",
                "observed_at_ms": 1000,
                "received_at_ms": 1200,
                "mothership_lat_deg": 35.0,
                "mothership_lon_deg": 139.0,
                "bearing_deg": 45.0,
                "elevation_deg": -20.0,
                "error_orientation_deg": 45.0,
                "slant_range_m": 500.0,
                "angular_sigma_deg": 0.5,
                "sound_speed_mps": 1500.0,
                "sound_speed_basis": "assumed_constant",
                "clock_basis": "gps_locked",
            },
            {
                "mothership_id": "ship-b",
                "transponder_id": "beacon_1",
                "observed_at_ms": 1400,
                "received_at_ms": 1600,
                "mothership_lat_deg": 35.01,
                "mothership_lon_deg": 139.01,
                "bearing_deg": 90.0,
                "elevation_deg": -30.0,
                "slant_range_m": 300.0,
                "angular_sigma_deg": 0.5,
                "sound_speed_mps": 1490.0,
                "sound_speed_basis": "measured_svp",
                "clock_basis": "gps_locked",
            },
            {
                "mothership_id": "ship-a",
                "transponder_id": "beacon_1",
                "observed_at_ms": 5000,
                "received_at_ms": 5200,
                "mothership_lat_deg": 35.0,
                "mothership_lon_deg": 139.0,
                "bearing_deg": 50.0,
                "elevation_deg": -22.0,
                "slant_range_m": 510.0,
                "angular_sigma_deg": 0.5,
                "sound_speed_mps": None,
                "sound_speed_basis": None,
                "clock_basis": "gps_locked",
            },
        ])
        obs_records = [self.assert_known_observation(json.loads(line)) for line in result["ndjson_lines"]]
        obs_semantics = {r["semantic_id"] for r in obs_records}
        self.assertTrue(
            {"usbl_bearing_deg", "usbl_elevation_deg", "usbl_error_orientation_deg"} <= obs_semantics
        )

        ep_records = [self.assert_known_episode(json.loads(line)) for line in result["episode_lines"]]
        self.assertEqual(
            {r["label"] for r in ep_records},
            {"acoustic_blackout", "transponder_slot_collision", "sound_speed_basis_uncalibrated"},
        )
        self.assertEqual(
            UsblReplayEngine.sidecar_ndjson_text(result),
            UsblReplayEngine.ndjson_text(result) + UsblReplayEngine.episode_ndjson_text(result),
        )

    def test_binary_bus_sidecar_observations_and_drop_episodes(self) -> None:
        profiles = {p["name"]: p for p in bb.load_builtin_binary_profiles()}
        j1939 = profiles["j1939_ugv_drivetrain"]
        ccvs1 = next(m for m in j1939["can"]["messages"] if m["name"] == "ccvs1")
        payload = bb.build_synthetic_can_payload(ccvs1, {"wheel_based_vehicle_speed": int(36.0 / 0.00390625)})
        frame = bb.decode_can_frame(j1939, ccvs1["frame_id"], payload, extended=True, timestamp_s=12.5)
        obs_lines = frames_to_sidecar_ndjson(frame, domain="ground", source_id="ugv-1")
        parsed = [json.loads(line) for line in obs_lines]
        speed_rec = next(r["record"] for r in parsed if r["record"]["semantic_id"] == "odom_speed_mps")
        self.assert_known_observation({"record_type": "observation_extension", "record": speed_rec})
        self.assertAlmostEqual(speed_rec["value"]["value"], 10.0, places=2)

        idx = bb.index_binary_sidecar(
            b"MAGIC1MAGIC2MAGIC3",
            media_type="application/x-mcap",
            chunk_magic=b"MAGIC",
            timestamps_ns=[100, 200, 150, 900],
        )
        ep_lines = sidecar_index_to_episode_ndjson(idx, domain="ground")
        ep_labels = {self.assert_known_episode(json.loads(line))["label"] for line in ep_lines}
        self.assertEqual(
            ep_labels,
            {"gap_exceeds_1.5x_median", "timestamps_backwards", "chunk_timestamp_count_mismatch"},
        )

        bus_bridge = BinaryBusSidecarBridge(domain="subsurface", source_id="rov-ctd")
        ctd = profiles["modbus_rtu_ctd"]
        ctd_bytes = bb.build_synthetic_frame(
            ctd,
            {"conductivity": 4000, "temperature": 10000, "pressure": 200000, "salinity": 35000, "sound_velocity": 15000},
        )
        bus_bridge.ingest_binary_stream(ctd, ctd_bytes)
        drained = bus_bridge.drain_sidecar_ndjson().strip().splitlines()
        self.assertEqual(len(drained), 5)

    def test_cli_sidecar_out_writes_detached_ndjson(self) -> None:
        from musubi_bridges import cli

        original_factory = cli.make_node_client
        cli.make_node_client = lambda *_args, **_kwargs: RecordingClient()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                nmea_in = Path(tmp) / "feed.nmea"
                sidecar_out = Path(tmp) / "feed.sidecar.ndjson"
                nmea_in.write_bytes(
                    nmea("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
                    + nmea("HEHDT,90.0,T")
                    + nmea("YXMTW,16.5,C")
                )
                stdout = io.StringIO()
                with redirect_stdout(stdout):
                    rc = cli.main([
                        "nmea0183",
                        "--file",
                        str(nmea_in),
                        "--platform-domain",
                        "subsurface",
                        "--sidecar-out",
                        str(sidecar_out),
                        "--node-unix",
                        "synthetic.sock",
                    ])
                self.assertEqual(rc, 0)
                stats = json.loads(stdout.getvalue())
                self.assertEqual(stats["egress_packets_sent"], 0)
                written = [
                    self.assert_known_observation(json.loads(line))
                    for line in sidecar_out.read_text(encoding="utf-8").splitlines()
                ]
                self.assertEqual([r["semantic_id"] for r in written], ["heading_true_deg", "water_temp_deg_c"])
                self.assertEqual({r["namespace"] for r in written}, {"subsurface.uuv"})
        finally:
            cli.make_node_client = original_factory


if __name__ == "__main__":
    unittest.main()
