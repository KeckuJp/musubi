"""Synthetic capture, validation and non-consuming node readback."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import unittest

import musubi_py as api

DOMAINS = ("air", "ground", "surface", "subsurface", "space")
CROSS = "cross_modality_or_surface_required"
REPOSITION = "reposition_same_modality"
VERTICAL = dict(alt_m=40, node_role="reference_station", horizontal_crs="EPSG:4326",
                vertical_datum="wgs84_ellipsoid_hae", geoid_separation_m=-10, geoid_model="egm96",
                mesh_base_msl_m=100, mesh_layer_step_m=20)
FRAME = dict(keyframe_id="pic", subject_id="cell", sensor_id="cam", modality="optical_rgb",
             sof_monotonic_ns=40, captured_utc_ms=100, clock_synced=True, clock_max_error_ms=2,
             lat_deg=0, lon_deg=0, alt_m=10, vertical_datum="relative_home", roll_deg=0,
             pitch_deg=0, yaw_deg=0, mount_roll_deg=0, mount_pitch_deg=-90, mount_yaw_deg=0,
             hfov_deg=90, vfov_deg=60, pos_sigma_m=1, alt_sigma_m=2, att_sigma_deg=3,
             artifact_sha256=hashlib.sha256(b"abc").hexdigest(), artifact_length_bytes=3)
LOSS = dict(spool_id="spool", subject_id="cell", sensor_id="cam", evicted_ids=["pic"],
            evicted_count=1, window_start_monotonic_ns=40, window_end_monotonic_ns=50,
            freed_bytes=3, reason="retention-ttl-expired")
RESOLUTION = dict(resolution_id="r", finding_id="f", episode_id="e", outcome="rescued",
                  responder_role="field_team", signature_hex="f"*128, resolved_at_utc_ms=200,
                  on_scene_start_utc_ms=100, on_scene_end_utc_ms=150, on_scene_radius_m=1)
OBS = dict(subject_id="cell", sensor_id="cam", modality="optical_rgb", pipeline_modality="optical_rgb",
           nuc_state="not_applicable", requires_quantitative_temperature=False, time_coupled=False,
           radiometric_basis="raw", self_occluded=False, window_fouling_or_wetting=False,
           thermal_contrast_collapsed=False, candidate_count=1, disposition="candidate_observed",
           calibration_id="sim", threshold_calibration_id="sim", effective_ifov_rad=.001,
           slant_range_m=100, projected_target_extent_m=1, min_detectable_extent_px=5)
DIFF = dict(region_id="region", region_kind="linear_corridor", observed_coverage_permille=500,
            local_candidates=["f"], global_disposition="abstain", observability=OBS,
            shadow_or_seasonal_ambiguity=False, baseline_staleness_suspected=False,
            baseline=dict(baseline_id="base", source_kind="prior_survey", edition="v1",
                          captured_at_ms=1, sha256_hex="0"*64))


def capture(t, confidence, cell="cell", remediation=None):
    band = dict(band_id="scale", characteristic_extent_mm=1000, min_required_pixels_permille=5000,
                verdict="abstain" if remediation else "observed", reason_code="scale-check",
                remediation_class=remediation or "unspecified")
    m = dict(observation_id=f"view-{t}", subject_id=cell, sensor_id="cam", modality="optical_rgb",
             nuc_state="not_applicable", origin_basis="simulated", barrier_basis="unspecified",
             slant_range_m=50, effective_ifov_rad=.001, self_occluded=False,
             overhead_or_medium_barrier=False, bands=[band])
    return dict(observed_at_us=t*1000, confidence=confidence, **api.multi_scale_observability_wire("air", m))


class Contracts(unittest.TestCase):
    def test_vertical(self):
        for domain, role in zip(DOMAINS, ("small_uav", "ground_fixed_radio", "surface_vessel",
                                          "subsurface_vehicle", "spacecraft")):
            ctx = dict(VERTICAL, node_role=role)
            mark = api.vertical_position_mark(domain, ctx)
            self.assertEqual((mark["msl_alt_m"], mark["layer_index"]), (50, -3))
            self.assertNotIn("alt_m", api.vertical_position_wire(domain, ctx)["vertical_context"])
            with self.assertRaisesRegex(ValueError, "node-role-domain-mismatch"):
                api.vertical_position_wire("air" if domain != "air" else "space", ctx)
        for change, reason in [(dict(geoid_model="unspecified"), "geoid-separation-missing"),
                               (dict(geoid_separation_m=None), "geoid-separation-missing"),
                               (dict(vertical_datum=None), "vertical-datum-unspecified"),
                               (dict(vertical_datum="agl_ground"), "msl-conversion-reference-missing")]:
            self.assertEqual(api.vertical_position_mark("ground", dict(VERTICAL, **change))["reason_code"], reason)
        for change in [dict(geoid_separation_m=float("nan")), dict(horizontal_crs="a|b"), dict(mesh_layer_step_m=0)]:
            with self.assertRaises(ValueError):
                api.vertical_position_wire("air", dict(VERTICAL, **change))

    def test_diff(self):
        self.assertEqual(api.spatial_diff_mark(DIFF)["reason_code"], "partial-coverage-unobserved")
        full = dict(DIFF, observed_coverage_permille=1000, global_disposition="change_detected")
        data = api.spatial_diff_wire("surface", full)["spatial_diff"]
        self.assertEqual(data["disposition"], "change_or_obstruction_candidate")
        self.assertEqual(data["change_candidate_count"], 1)
        self.assertEqual(api.spatial_diff_mark(data)["status"], "OK")
        partial_wire = dict(data, observed_coverage_permille=700)
        partial_summary = api.summarize_embodied_observations(
            [dict(platform_domain="unknown", lat_deg=0, lon_deg=0, sigma_m=1, spatial_diff=partial_wire)]
        )
        self.assertEqual(partial_summary["spatial_diffs"][0]["global_disposition"], "abstain")
        self.assertEqual(partial_summary["spatial_diffs"][0]["local_candidates"], 1)
        self.assertIn("partial-coverage-unobserved", partial_summary["spatial_diffs"][0]["mark"]["reason_code"])
        clear_full = dict(
            data,
            change_candidate_count=0,
            disposition="no_change_candidate_in_fully_observed_region",
            observability=dict(OBS, candidate_count=0, disposition="no_candidate_in_observable_region"),
        )
        self.assertEqual(api.spatial_diff_mark(clear_full)["status"], "OK")
        for change in [dict(global_disposition=v) for v in ("passable", "cleared", "absent", "change_detected")] + [
                dict(baseline=dict(DIFF["baseline"], sha256_hex="G"*64)), dict(observed_coverage_permille=1001),
                dict(observability=dict(OBS, candidate_count=0)), dict(local_candidates=[None])]:
            with self.assertRaises(ValueError):
                api.spatial_diff_wire("air", dict(DIFF, **change))

    def test_capture_boundaries(self):
        for change in [dict(artifact_length_bytes=0), dict(hfov_deg=180), dict(vfov_deg=0),
                       dict(clock_max_error_ms=None), dict(mount_roll_deg=181), dict(pitch_deg=91),
                       dict(artifact_sha256="a"*63), dict(pos_sigma_m=-1), dict(clock_synced=1),
                       dict(sof_monotonic_ns=2**64), dict(unknown=1)]:
            with self.assertRaises(ValueError):
                api.spatial_keyframe_wire("air", dict(FRAME, **change))
        for change in [dict(evicted_ids=["pic", "pic"], evicted_count=2), dict(freed_bytes=0),
                       dict(reason="unknown"), dict(window_start_monotonic_ns=60)]:
            with self.assertRaises(ValueError):
                api.keyframe_eviction_wire("air", dict(LOSS, **change))
        for change in [dict(outcome="unknown"), dict(signature_hex="A"*128), dict(on_scene_end_utc_ms=1),
                       dict(on_scene_radius_m=None), dict(on_scene_radius_m=-1), dict(responder_role="")]:
            with self.assertRaises(ValueError):
                api.field_resolution_wire("ground", dict(RESOLUTION, **change))

    def test_real_node(self):
        binary = Path(__file__).resolve().parents[3]/"target/debug/musubi-node"
        rows = [dict(platform_id=domain, lat_deg=0, lon_deg=0, sigma_m=1, received_at_ms=100+i,
                     observed_at_us=100000+i, **builder(domain, data))
                for domain in DOMAINS for i, (builder, data) in enumerate([
                    (api.vertical_position_wire, VERTICAL), (api.spatial_diff_wire, DIFF),
                    (api.spatial_keyframe_wire, FRAME), (api.keyframe_eviction_wire, LOSS),
                    (api.field_resolution_wire, RESOLUTION)])]
        with subprocess.Popen([str(binary), "--stdio"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True) as node:
            class Reader(api.MusubiNodeClient):
                if not hasattr(api.MusubiNodeClient, "observations"):
                    def observations(self, after=0):
                        return self.request("observations", after=after)

                def request(self, op, **fields):
                    print(json.dumps(dict(fields, op=op)), file=node.stdin, flush=True)
                    return json.loads(node.stdout.readline())
            client = Reader()
            for row in rows:
                self.assertEqual(client.ingest(**row)["outcome"], "accepted")
            items = client.observations()["items"]
            self.assertEqual(client.observations()["items"], items)
        self.assertEqual(len(items), 25)
        report = api.summarize_embodied_observations(items)
        self.assertEqual(len(report["field_resolutions"]), 5)
        self.assertEqual([k["status"] for k in report["keyframes"]], ["evicted"]*5)
        for item, source in zip(items, rows):
            obs = item["envelope"]["observation"]
            self.assertEqual(obs["platform_domain"], source["platform_domain"])
            for field in ("vertical_context", "spatial_diff", "spatial_keyframe", "keyframe_eviction", "field_resolution"):
                if field in source:
                    for key, value in source[field].items():
                        if isinstance(value, dict):
                            self.assertEqual({k: obs[field][key][k] for k in value}, value)
                        else:
                            self.assertEqual(obs[field][key], value)
            if "spatial_diff" in obs:
                self.assertIn("partial-coverage-unobserved", item["envelope"]["mark"]["reason_code"])


class Reduction(unittest.TestCase):
    def test_out_of_order(self):
        items = [capture(30, .9), capture(40, 1, remediation=REPOSITION), capture(21, .2),
                 capture(19, 1), capture(20, 1), capture(50, .3, "blocked", CROSS),
                 capture(51, .3, "near", REPOSITION)]
        original = deepcopy(items)
        cuts = [dict(cell_id="cell", invalidated_at_utc_ms=t) for t in (20, 10)]
        report = api.summarize_embodied_observations(items, invalidations=cuts)
        self.assertEqual(items, original)
        self.assertEqual(report, api.summarize_embodied_observations(
            "\n".join(map(json.dumps, items)), invalidations=cuts))
        self.assertEqual(report["coverage"], api.summarize_embodied_observations(
            reversed(items), invalidations=reversed(cuts))["coverage"])
        self.assertEqual(report[CROSS], ["blocked"])
        self.assertEqual(report[REPOSITION], ["near"])
        self.assertEqual(len(report["coverage_history"]), 7)
        row = next(r for r in report["coverage"] if r["cell_id"] == "cell")
        self.assertEqual((row["first_observed_utc_ms"], row["best_observation_ref"]), (21, "view-30"))
        self.assertFalse(api.summarize_embodied_observations(items[3:5], invalidations=cuts)["coverage"])

    def test_artifact_and_presence(self):
        k = api.spatial_keyframe_wire("air", FRAME)
        loss = api.keyframe_eviction_wire("air", LOSS)
        resolve = dict(api.field_resolution_wire("ground", RESOLUTION), lat_deg=0, lon_deg=.000015)
        for inputs, attached, status in [([k], [b"xyz"], "pending_p3"), ([k], [b"abc"], "verified_attached"),
                                         ([loss, k], [b"abc"], "evicted")]:
            row = api.summarize_embodied_observations([resolve]+inputs, attached_artifacts=attached)["keyframes"][0]
            self.assertEqual(row["status"], status)
            self.assertTrue(row["responder_presence_overlap"])
        self.assertFalse(api.summarize_embodied_observations([k, dict(resolve, lon_deg=1)])["responder_presence_overlap"])

    def test_order(self):
        frames = [api.spatial_keyframe_wire("air", dict(FRAME, captured_utc_ms=t, clock_synced=t != 140))
                  for t in (100, 104, 120, 140)]
        self.assertEqual(api.summarize_embodied_observations(frames)["order_unknown_count"], 3)
        anchor = dict(status="synchronized", clock_id="a", boot_epoch=3, monotonic_ref_ns=0,
                      correlated_utc_ref_ns=1800000000000000000, valid_window_monotonic_ns=[0, 500],
                      base_uncertainty_ns=5, drift_ppb=1)
        rows = [dict(clock_anchor=dict(anchor, clock_id=str(n)), observed_monotonic_ns=n) for n in (1, 13, 26)]
        self.assertEqual(api.summarize_embodied_observations(rows)["order_unknown_count"], 2)


class HandlingEvidence(unittest.TestCase):
    def setUp(self):
        self.lineage = dict(redaction_id="r", parent_observation_digest="0"*64, parent_artifact_sha256_hex="1"*64,
                            derived_artifact_sha256_hex="2"*64, transform_kind="spatial_mask", tool_or_model_id="mask",
                            tool_version="1", config_digest="3"*64, applied_scope="frame", generated_at_utc_ms=4,
                            handling_profile_before="civil_restricted_pii", handling_profile_after="civil_open")
        self.hold = dict(hold_id="h", policy_id="policy", reason="legal_preservation", authorized_role="safety_auditor",
                         authorization_signature_hex="a"*64, window_start_utc_ms=1, window_end_utc_ms=1,
                         target_artifact_digests=["4"*64], created_at_utc_ms=2, expires_at_utc_ms=100)
        self.purge = dict(purge_id="p", purge_basis="authorized_post_mission_purge", policy_id="policy",
                          handling_profile="controlled_defense", authorized_role="privacy_officer",
                          authorization_signature_hex="a"*128, terminal_rest_confirmed=True,
                          active_retention_hold_overlap=False, purged_artifact_digests=["5"*64], purged_bytes=12,
                          storage_verified_unlinked=True, unmanaged_external_media_remaining=["card"],
                          executed_at_utc_ms=5)
        self.media = dict(stream_session_id="s", sensor_id="cam", modality="optical_rgb", transport_kind="web_rtc",
                          handling_profile="public_synthetic", clock_synced=True,
                          pose_binding_status="mount_unspecified_degraded", window_start_utc_ms=1, window_end_utc_ms=9,
                          frame_count=1, allocated_media_kbps=0, preemption_state=api.embodied_evidence.MEDIA_PREEMPTION_STATES[2],
                          preempted_duration_ms=4, linked_keyframe_digests=["6"*64])

    @staticmethod
    def run_node(rows):
        binary = Path(__file__).resolve().parents[3]/"target/debug/musubi-node"
        requests = [dict(op="ingest", platform_id="station", lat_deg=0, lon_deg=0, received_at_ms=10,
                         observed_at_us=10000+i, sigma_m=1, **r) for i, r in enumerate(rows)]
        data = "".join(json.dumps(r)+"\n" for r in requests+[dict(op="observations")])
        result = subprocess.run([str(binary), "--stdio"], input=data, text=True, capture_output=True, check=True)
        responses = [json.loads(line) for line in result.stdout.splitlines()]
        return responses[:-1], responses[-1]["items"]

    def test_wire_and_summary_across_domains(self):
        rows = []
        for domain, profile, transport in zip(
                DOMAINS, ("unspecified", "public_synthetic", "civil_open", "civil_restricted_pii", "critical_infrastructure"),
                ("web_rtc", "rtsp", "srt", "acoustic_burst", "space_payload_downlink")):
            row = dict(data_handling_profile=api.validate_data_handling_profile(profile))
            row.update(api.build_redaction_lineage_wire(domain, self.lineage))
            row.update(api.build_retention_hold_wire(dict(self.hold, platform_domain=domain)))
            row.update(api.build_purge_audit_wire(platform_domain=domain, **self.purge))
            row.update(api.build_media_stream_anchor_wire(domain, dict(self.media, transport_kind=transport)))
            rows.append(row)
        responses, items = self.run_node(rows)
        self.assertEqual(len(items), 5, responses)
        self.assertNotIn("hold_cleared", self.hold)
        for item, row in zip(items, rows):
            env = item["envelope"]
            self.assertEqual({k: env["observation"][k] for k in row}, row)
            self.assertIn("mount-angles-unspecified", env["mark"]["reason_code"])
            self.assertIn("unmanaged-external-media-present", env["mark"]["reason_code"])
        report = api.summarize_embodied_observations(items)
        self.assertEqual(report["handling_profile_counts"], {r["data_handling_profile"]: 1 for r in rows})
        self.assertEqual(len(report["redaction_lineages"]), 5)
        self.assertEqual(len(report["active_retention_holds"]), 5)
        self.assertEqual(report["purge_audits"]["purged_bytes"], 60)
        self.assertEqual(report["purge_audits"]["unmanaged_external_media_warnings"], 5)
        self.assertEqual(report["media_stream_anchors"]["preempted_stream_count"], 5)
        self.assertEqual(report["media_stream_anchors"]["total_preempted_duration_ms"], 20)
        self.assertEqual(report["media_stream_anchors"]["records"][-1]["transport_kind"], "space_payload_downlink")

    def test_clearance_expiry_and_omission(self):
        hold = api.build_retention_hold_wire("surface", self.hold)
        cleared = api.build_retention_hold_wire("surface", dict(self.hold, hold_cleared=True))
        for rows in ([hold, cleared], [cleared, hold], [hold, dict(observed_at_us=100000)]):
            self.assertFalse(api.summarize_embodied_observations(rows)["active_retention_holds"])
        purge = dict(self.purge, purge_basis="privacy_minimization_purge", authorized_role=None,
                     authorization_signature_hex=None, unmanaged_external_media_remaining=[], terminal_rest_confirmed=False)
        wire = api.build_purge_audit_wire("air", purge)
        for key in ("authorized_role", "authorization_signature_hex", "unmanaged_external_media_remaining"):
            self.assertNotIn(key, wire["purge_audit"])
        anchor = api.build_media_stream_anchor_wire("air", dict(self.media, linked_keyframe_digests=[],
                                                               clip_artifact_sha256_hex=None))
        self.assertNotIn("linked_keyframe_digests", anchor["media_stream_anchor"])
        self.assertNotIn("clip_artifact_sha256_hex", anchor["media_stream_anchor"])
        self.assertEqual(len(self.run_node([wire, anchor])[1]), 2)

    def test_sdk_and_node_reject_the_same_invalid_records(self):
        with self.assertRaises(ValueError):
            api.validate_data_handling_profile("unknown")
        cases = [
            ("redaction_lineage", self.lineage, "redaction-lineage-invalid",
             [dict(redaction_id=" "), dict(tool_or_model_id=""), dict(tool_version=""), dict(applied_scope=""),
              dict(parent_observation_digest="A"*64), dict(parent_artifact_sha256_hex="0"*65),
              dict(derived_artifact_sha256_hex="1"*64), dict(config_digest="a"*63),
              dict(handling_profile_after="unspecified")]),
            ("redaction_lineage", self.lineage, "controlled-defense-downgrade-forbidden",
             [dict(handling_profile_before="controlled_defense", handling_profile_after=p)
              for p in ("public_synthetic", "civil_open")]),
            ("retention_hold", self.hold, "retention-hold-invalid",
             [dict(hold_id=""), dict(policy_id=" "), dict(authorized_role=""), dict(authorization_signature_hex="a"*63),
              dict(authorization_signature_hex="A"*64), dict(window_end_utc_ms=0), dict(expires_at_utc_ms=2),
              dict(target_artifact_digests=["g"*64])]),
            ("purge_audit", self.purge, "purge-blocked-by-retention-hold", [dict(active_retention_hold_overlap=True)]),
            ("purge_audit", self.purge, "purge-in-flight-forbidden", [dict(terminal_rest_confirmed=False)]),
            ("purge_audit", self.purge, "purge-audit-invalid",
             [dict(purge_id=""), dict(policy_id=""), dict(purged_artifact_digests=[]),
              dict(purged_artifact_digests=["c"*65]), dict(storage_verified_unlinked=False),
              dict(authorized_role=None), dict(authorized_role=" "), dict(authorization_signature_hex=None),
              dict(authorization_signature_hex="a"*63), dict(authorization_signature_hex="A"*64)]),
            ("media_stream_anchor", self.media, "media-preemption-nonzero-kbps", [dict(allocated_media_kbps=1)]),
            ("media_stream_anchor", self.media, "media-unsynced-pose-claim", [dict(clock_synced=False)]),
            ("media_stream_anchor", self.media, "media-clip-digest-missing",
             [dict(transport_kind="recorded_clip_pull", clip_artifact_sha256_hex=d) for d in (None, "B"*64)]),
            ("media_stream_anchor", self.media, "media-stream-anchor-invalid",
             [dict(stream_session_id=""), dict(sensor_id=""), dict(window_end_utc_ms=0),
              dict(linked_keyframe_digests=["x"*64]), dict(clip_artifact_sha256_hex="0"*63)]),
        ]
        rows, reasons = [], []
        for key, record, reason, changes in cases:
            for change in changes:
                row = {key: dict(record, platform_domain="ground", **change)}
                with self.assertRaisesRegex(ValueError, reason):
                    api.summarize_embodied_observations([row])
                rows.append(row)
                reasons.append(reason)
        responses, items = self.run_node(rows)
        self.assertEqual(items, [])
        self.assertEqual([r["error"] for r in responses], reasons)
