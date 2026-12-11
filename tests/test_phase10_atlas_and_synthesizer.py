"""Table-driven conformance over every declarative profile, checkout converter discovery and the synthesizer."""
import json
import math
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
sys.path.insert(0, str(ROOT / "scripts"))

from musubi_bench.catalog_loader import PRIVATE  # noqa: E402
from musubi_bridges import atlas  # noqa: E402
from musubi_bridges.synthesizer import _command_shaped, synthesize_profile  # noqa: E402
from verify_public_alpha_bundle import contains_forbidden_component, contains_host_path  # noqa: E402

PACK_MINIMUMS = {"uav_flight_stacks": 68, "ugv_ground_robotics": 68, "usv_surface_maritime": 58,
                 "uuv_subsurface_ocean": 66, "positioning_env_infra": 68, "space_orbital_systems": 2}
OWNED = ["python/musubi_bridges/atlas.py", "python/musubi_bridges/synthesizer.py", "python/musubi_mcp/tools.py",
         "python/musubi_mcp/tests/test_mcp_server.py", "docs/mcp-server.md", "docs/compatibility-atlas.md",
         "tests/test_phase10_atlas_and_synthesizer.py",
         *(f"python/musubi_bridges/profile_catalog/{pack}.json" for pack in PACK_MINIMUMS)]
PROFILES = atlas.load_declarative_profiles()


def expected(field, raw):
    if field.get("kind") == "text":
        return str(raw)
    if isinstance(raw, int) and field["scale"] == 1.0 and field["offset"] == 0.0:
        return raw
    return float(f"{float(raw) * field['scale'] + field['offset']:.12g}")


def nmea_line(body):
    checksum = 0
    for char in body.encode("ascii"):
        checksum ^= char
    return f"${body}*{checksum:02X}"


class CatalogShapeTest(unittest.TestCase):
    def test_pack_minimums_and_total(self):
        packs = atlas.pack_index()
        self.assertEqual(set(packs), set(PACK_MINIMUMS))
        for pack, minimum in PACK_MINIMUMS.items():
            self.assertGreaterEqual(len(packs[pack]), minimum, pack)
        self.assertGreaterEqual(len(PROFILES), 325)
        self.assertEqual(sum(len(ids) for ids in packs.values()), len(PROFILES))

    def test_uniqueness_gate(self):
        signatures = [(p["title"], tuple(f["source_field"] for f in p["fields"])) for p in PROFILES.values()]
        self.assertEqual(len(set(signatures)), len(signatures))
        self.assertEqual(len({p["title"] for p in PROFILES.values()}), len(PROFILES))
        for pid, profile in PROFILES.items():
            self.assertTrue(set(f["source_field"] for f in profile["fields"]) <= set(profile["golden_sample"]), pid)

    def test_vocabularies(self):
        self.assertEqual(len(atlas.WIRE_FAMILIES), 12)
        self.assertEqual(atlas.EVIDENCE_TIERS, ("verified_converter", "declarative_conformance", "vendor_gated_kit_ready"))
        seen_families = {p["wire_family"] for p in PROFILES.values()}
        self.assertEqual(seen_families, set(atlas.WIRE_FAMILIES))
        self.assertEqual({p["evidence_tier"] for p in PROFILES.values()}, {"declarative_conformance"})
        self.assertTrue({p["domain"] for p in PROFILES.values()} <= set(atlas.DOMAINS))

    def test_known_spot_values(self):
        cases = [("mavlink.common.global_position_int", "lat", 473977418, 47.3977418),
                 ("mavlink.common.global_position_int", "hdg", 9130, 91.3),
                 ("isobus.j1939.eec1_engine_speed", "engine_speed", 14000, 1750.0),
                 ("isobus.j1939.et1_engine_temperature", "engine_coolant_temperature", 128, 88.0),
                 ("nmea2000.pgn128267.water_depth", "depth", 1245, 12.45),
                 ("ais.type1_position_report", "lon", 83859259, 139.765431667),
                 ("dronecan.gnss.fix2", "latitude_deg_1e8", 4739774180, 47.3977418),
                 ("argo.netcdf.core_profile", "PRES", 102.4, 1024000.0)]
        for pid, field, raw, value in cases:
            report = atlas.decode_with_profile(pid, {field: raw})
            entry = {f["name"]: f for f in report["records"][0]["fields"]}[field]
            self.assertAlmostEqual(entry["value"], value, places=6, msg=pid)


class EveryProfileConformanceTest(unittest.TestCase):
    """Golden decode plus blank, non-finite, sentinel, range and clock pathology for every profile."""

    def test_every_profile(self):
        for pid, profile in PROFILES.items():
            with self.subTest(profile=pid):
                self.check_one(pid, profile)

    def check_one(self, pid, profile):
        atlas.check_profile(profile)
        self.assertGreaterEqual(len(profile["fields"]), 3)
        self.assertIsNone(PRIVATE.search(json.dumps(profile, ensure_ascii=False)))
        self.assertEqual(_command_shaped([f["source_field"] for f in profile["fields"]]), [])
        golden = profile["golden_sample"]
        report = atlas.decode_with_profile(pid, golden)
        self.assertEqual(report["mark_status"], "OK", report["mark_reasons"])
        self.assertEqual(report["profile_sha256"], atlas.profile_sha256(profile))
        self.assertEqual(report, atlas.decode_with_profile(pid, dict(golden)))
        json.dumps(report, allow_nan=False)
        entries = {f["name"]: f for f in report["records"][0]["fields"]}
        for field in profile["fields"]:
            entry = entries[field["source_field"]]
            self.assertEqual(entry["disposition"], "present")
            self.assertEqual(entry["value"], expected(field, golden[field["source_field"]]))
            self.assertEqual((entry["meaning"], entry["unit"], entry["basis"]),
                             (field["canonical_meaning"], field["canonical_unit"], field["basis"]))
        first = profile["fields"][0]["source_field"]
        blank = atlas.decode_with_profile(pid, dict(golden, **{first: None}))["records"][0]
        self.assertEqual(blank["fields"][0], dict(blank["fields"][0], value=None, disposition="blank"))
        self.assertEqual(blank["mark_status"], "DEGRADED")
        self.assertIn(f"missing:{first}", blank["mark_reasons"])
        numeric = [f for f in profile["fields"] if f.get("kind", "number") == "number"]
        if numeric:
            name = numeric[0]["source_field"]
            for raw, text in (("NaN", "NaN"), (float("inf"), "Infinity"), ("-inf", "-Infinity")):
                rec = atlas.decode_with_profile(pid, dict(golden, **{name: raw}))
                json.dumps(rec, allow_nan=False)
                entry = {f["name"]: f for f in rec["records"][0]["fields"]}[name]
                self.assertEqual((entry["disposition"], entry["value"]), ("nonfinite-as-text", text))
                self.assertNotEqual(rec["mark_status"], "OK")
        for field in profile["fields"]:
            for sentinel in field["sentinel_values"]:
                rec = atlas.decode_with_profile(pid, dict(golden, **{field["source_field"]: sentinel}))["records"][0]
                entry = {f["name"]: f for f in rec["fields"]}[field["source_field"]]
                self.assertEqual((entry["disposition"], entry["value"]), ("blank", None))
                self.assertIn(f"sentinel:{field['source_field']}", rec["mark_reasons"])
            if field.get("min_valid") is not None:
                raw = ((field["min_valid"] - 1.0) - field["offset"]) / field["scale"]
                if raw not in field["sentinel_values"]:
                    rec = atlas.decode_with_profile(pid, dict(golden, **{field["source_field"]: raw}))
                    self.assertEqual(rec["mark_status"], "SUSPECT")
                    self.assertIn(f"out_of_range:{field['source_field']}", rec["mark_reasons"])
        clock = profile["clock_field"]
        if clock is not None:
            earlier = "2000-01-01T00:00:00Z" if profile["clock_unit"] == "iso8601" else golden[clock] - 1
            rec = atlas.decode_with_profile(pid, [golden, dict(golden, **{clock: earlier})])
            self.assertEqual(rec["records"][0]["mark_reasons"], [])
            self.assertIn("clock_suspect", rec["records"][1]["mark_reasons"])
            self.assertEqual(rec["mark_status"], "SUSPECT")


class InputFormsTest(unittest.TestCase):
    def test_csv_tsv_jsonl_and_lists(self):
        pid = "mavlink.common.attitude"
        rows = [{"time_boot_ms": 1, "roll": 0.1, "pitch": 0.2, "yaw": 0.3, "rollspeed": 0, "pitchspeed": 0,
                 "yawspeed": 0}, {"time_boot_ms": 2, "roll": "", "pitch": 0.2, "yaw": 9.0, "rollspeed": 0,
                                  "pitchspeed": 0, "yawspeed": 0}]
        header = list(rows[0])
        csv_text = ",".join(header) + "\n" + "\n".join(",".join(str(r[h]) for h in header) for r in rows) + "\n"
        tsv_text = csv_text.replace(",", "\t")
        jsonl = "\n".join(json.dumps(r) for r in rows) + "\n"
        reports = [atlas.decode_with_profile(pid, form) for form in (rows, csv_text, tsv_text, jsonl)]
        for report in reports:
            self.assertEqual(report["record_count"], 2)
            self.assertEqual(report["records"][1]["mark_reasons"], ["missing:roll", "out_of_range:yaw"])
            self.assertEqual(report["mark_status"], "SUSPECT")
        self.assertEqual(atlas.decode_with_profile(pid, [])["mark_reasons"], ["no_records"])
        self.assertRaises(ValueError, atlas.decode_with_profile, "no.such.profile", {})
        self.assertRaises(ValueError, atlas.decode_with_profile, pid, "a,b\n" + "x" * (1024 * 1024))
        bad = atlas.decode_with_profile(pid, {"time_boot_ms": 1, "roll": True, "pitch": "abc", "yaw": [1]})
        self.assertEqual(bad["records"][0]["fields"][0]["disposition"], "blank")
        self.assertIn("unparseable:pitch", bad["mark_reasons"])

    def test_nmea_lines_and_checksums(self):
        good = nmea_line("GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,")
        self.assertTrue(good.endswith("*47"))
        report = atlas.decode_with_profile("nmea0183.gga", good + "\n")
        self.assertEqual(report["mark_status"], "OK")
        broken = good[:-2] + "00"
        report = atlas.decode_with_profile("nmea0183.gga", broken)
        self.assertIn("nmea_checksum_mismatch", report["mark_reasons"])
        other = atlas.decode_with_profile("nmea0183.gga", nmea_line("SDDPT,12.4,-0.5,100"))
        self.assertEqual(other["mark_reasons"], ["no_records"])

    def test_text_sentinels_for_missing_markers(self):
        sample = dict(atlas.get_profile("noaa.ndbc.stdmet")["golden_sample"], WVHT="MM", DPD="99.00")
        report = atlas.decode_with_profile("noaa.ndbc.stdmet", sample)
        self.assertEqual(sorted(report["mark_reasons"]), ["sentinel:DPD", "sentinel:WVHT"])


class AtlasQueryTest(unittest.TestCase):
    def test_counts_and_filters_without_checkout(self):
        result = atlas.query_atlas(limit=500)
        self.assertEqual(result["checkout_converter_count"], 0)
        self.assertEqual(result["binary_profile_count"], 6)
        self.assertEqual(result["total"], len(PROFILES) + len(atlas.VENDOR_GATED) + result["binary_profile_count"])
        self.assertEqual(set(result["counts"]["by_domain"]), set(atlas.DOMAINS))
        subsurface = atlas.query_atlas(domain="subsurface", limit=500)
        self.assertTrue(all(e["domain"] == "subsurface" for e in subsurface["entries"]))
        self.assertEqual(subsurface["matched_count"], result["counts"]["by_domain"]["subsurface"])
        rtk = atlas.query_atlas(wire_family="gnss_rinex_rtcm", query="rtcm 1005")
        self.assertEqual([e["id"] for e in rtk["entries"]], ["rtcm3.msg1005.station_arp"])
        self.assertRaises(ValueError, atlas.query_atlas, limit=0)
        self.assertRaises(ValueError, atlas.query_atlas, limit=1001)
        self.assertRaises(ValueError, atlas.query_atlas, limit=True)

    def test_repeated_queries_are_cached_and_fast(self):
        atlas.query_atlas(query="depth")
        start = time.perf_counter()
        for _ in range(20):
            atlas.query_atlas(query="depth")
        self.assertLess((time.perf_counter() - start) / 20, 0.01)
        start = time.perf_counter()
        atlas.load_declarative_profiles()
        self.assertLess(time.perf_counter() - start, 0.002)

    def test_identification(self):
        csv_text = ("TimeUS,Status,NSats,HDop,Lat,Lng,Alt,Spd,GCrs,VZ\n"
                    "1000,3,14,0.9,47.3977418,8.5455939,488.1,1.5,91.0,0.0\n")
        result = atlas.identify_and_decode(csv_text)
        self.assertEqual(result["candidates"][0]["profile_id"], "ardupilot.dataflash.gps")
        self.assertEqual(result["decoded"]["mark_status"], "OK")
        jsonl = json.dumps({"class": "TPV", "mode": 3, "time": "2024-05-01T12:00:00Z", "lat": 35.0, "lon": 139.0,
                            "altHAE": 50.0, "altMSL": 10.0, "speed": 1.0, "track": 90.0, "climb": 0.0, "epx": 2.0,
                            "epy": 2.0, "epv": 4.0}) + "\n"
        self.assertEqual(atlas.identify_and_decode(jsonl)["candidates"][0]["profile_id"], "gpsd.json.tpv")
        mixed = nmea_line("IIMWV,42.0,R,12.3,N,A") + "\n" + nmea_line("SDDPT,12.4,-0.5,100") + "\n"
        ranked = [c["profile_id"] for c in atlas.identify_and_decode(mixed)["candidates"]]
        self.assertEqual(set(ranked[:2]), {"nmea0183.mwv", "nmea0183.dpt"})
        low = atlas.identify_and_decode("lat,foo,bar,baz\n1,2,3,4\n")
        self.assertIsNone(low["decoded"])


class ConverterDiscoveryTest(unittest.TestCase):
    def test_real_checkout(self):
        entries, info = atlas.discover_checkout_converters(ROOT)
        self.assertEqual(info["guard"], "active")
        min_converters = 200 if (ROOT / "TRACEABILITY.md").is_file() else 160
        self.assertGreaterEqual(len(entries), min_converters)
        for entry in entries:
            self.assertEqual(entry["evidence_tier"], "verified_converter")
            self.assertTrue(entry["source"].startswith("scripts/") and entry["source"].endswith(".py"))
            self.assertIsNone(PRIVATE.search(json.dumps(entry)))
        total = atlas.query_atlas(limit=1000, repo_root=ROOT)
        self.assertGreaterEqual(total["total"], 385 + min_converters)
        self.assertEqual(len(total["entries"]), total["total"])
        self.assertEqual(total["counts"]["by_evidence_tier"]["verified_converter"], len(entries))

    def test_guarded_untested_and_never_executed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            (root / "tests").mkdir()
            (root / "scripts" / "convert_good_log.py").write_text(
                'raise SystemExit("never imported")\n"""Convert a saved log."""\n')
            (root / "scripts" / "convert_hidden_log.py").write_text('"""Reads exports under ' + "/" + 'home/example_builder/logs."""\n')
            (root / "scripts" / "convert_untested_log.py").write_text('"""Convert another log."""\n')
            (root / "scripts" / "helper_tool.py").write_text('"""Not a converter."""\n')
            (root / "tests" / "test_x.py").write_text("convert_good_log convert_hidden_log helper_tool\n")
            entries, info = atlas.discover_checkout_converters(root)
            self.assertEqual([e["id"] for e in entries], ["scripts/convert_good_log.py"])
            self.assertEqual(entries[0]["summary"], "Convert a saved log.")
            self.assertEqual((info["skipped_restricted"], info["skipped_untested"]), (1, 1))
            self.assertEqual(atlas.discover_checkout_converters(None)[0], [])


class SynthesizerTest(unittest.TestCase):
    def test_honesty_invariant_and_inference(self):
        sample = ("timestamp,lat,lon,depth_m,pressure_dbar,range_cm,vel_knots,roll_deg,yaw_rad,voltage_v,current_a,"
                  "consumed_mah,battery_pct,rpm,ch1,val_a,mode\n"
                  "17,35.1,139.2,5.2,5.25,120,3.1,1.5,0.2,15.8,2.1,120,78,1200,1023,4,AUTO\n"
                  "18,35.2,139.3,5.3,5.36,121,3.2,1.6,0.3,15.7,2.2,121,77,1210,1020,5,AUTO\n")
        result = synthesize_profile(sample, name="probe", domain="subsurface")
        fields = {f["source_field"]: f for f in result["declarative_profile"]["fields"]}
        for name in ("timestamp", "ch1", "val_a"):
            self.assertEqual(fields[name]["inferred_confidence"], "untyped_raw")
            self.assertTrue(fields[name]["requires_human_unit_confirmation"])
            self.assertIsNone(fields[name]["basis"])
            self.assertIsNone(fields[name]["canonical_unit"])
        self.assertEqual(result["clock"]["unit"], "none")
        self.assertTrue(any("timestamp" in note for note in result["handoff_notes"]))
        units = {k: (f["source_unit"], f["canonical_unit"]) for k, f in fields.items()}
        self.assertEqual(units["pressure_dbar"], ("dbar", "Pa"))
        self.assertEqual(units["range_cm"], ("cm", "m"))
        self.assertEqual(units["vel_knots"], ("knots", "m/s"))
        self.assertEqual(units["current_a"], ("A", "A"))
        self.assertEqual(units["consumed_mah"], ("mAh", "mAh"))
        self.assertEqual(fields["battery_pct"]["canonical_meaning"], "battery_remaining")
        self.assertEqual(fields["mode"]["kind"], "text")
        self.assertTrue(result["conformance_self_test"]["passed"])
        self.assertEqual(result["evidence_tier"], "vendor_gated_kit_ready")

    def test_clock_units_formats_and_checks(self):
        cases = [("time_boot_ms,alt_m,temp_c,raw_adc\n100,1,2,512\n200,1,2,513\n", "delimited", "ms", "air"),
                 ("TimeUS\tspeed_mps\twheel_rpm\tch_a\n100\t1\t60\t9\n200\t1\t62\t8\n", "delimited", "us", "ground"),
                 ('{"epoch_s": 1714564800, "heading_deg": 91, "vel_knots": 4.2, "aux0": 7}\n'
                  '{"epoch_s": 1714564801, "heading_deg": 92, "vel_knots": 4.3, "aux0": 8}\n', "jsonl", "s", "surface"),
                 ("utc=2024-05-01T12:00:00Z depth_m=32.5 pressure_dbar=32.8 volt_v=14.8 ch1=42\n"
                  "utc=2024-05-01T12:00:01Z depth_m=32.7 pressure_dbar=33.0 volt_v=14.7 ch1=43\n",
                  "key_value", "iso8601", "subsurface")]
        for text, kind, unit, dom in cases:
            with self.subTest(kind=kind, unit=unit, domain=dom):
                result = synthesize_profile(text, domain=dom)
                self.assertEqual((result["input_format"], result["clock"]["unit"]), (kind, unit))
                self.assertEqual(result["declarative_profile"]["domain"], dom)
                self.assertTrue(result["requires_human_unit_confirmation"])
                checks = {c["name"]: c for c in result["conformance_self_test"]["checks"]}
                self.assertEqual(len(checks), 5)
                self.assertTrue(all(c["passed"] for c in checks.values()), checks)
                self.assertEqual(checks["clock_regression_guard"]["status"], "passed")
                json.dumps(result, allow_nan=False)
                report = atlas.decode_with_profile(result["declarative_profile"], text)
                self.assertEqual(report["profile_sha256"], result["profile_sha256"])

    def test_recorded_documents_and_bounds(self):
        result = synthesize_profile("t_ms,depth_m,ch2\n1,2,3\n", domain="surface")
        recorded = json.loads(result["recorded_profile_json"])
        self.assertEqual(recorded["fields"]["time"], "t_ms")
        self.assertEqual(recorded["platform_domain"], "surface")
        self.assertEqual(recorded["units"], {"t_ms": "ms", "depth_m": "m"})
        meanings = json.loads(result["recorded_meanings_json"])["fields"]
        self.assertEqual(meanings, {"depth_m": {"meaning": "depth", "unit": "m", "basis": "reported"}})
        many = "x_m\n" + "1\n" * 500
        self.assertEqual(synthesize_profile(many)["rows_inspected"], 200)
        self.assertFalse(synthesize_profile("cmd_speed_mps\n1\n")["conformance_self_test"]["passed"])
        for bad in ("", "a,b\n", nmea_line("SDDPT,1,0,10"), "x\n" + "1\n" * (600 * 1024), '{"a": [' * 5000 + "\n"):
            self.assertRaises(ValueError, synthesize_profile, bad)
        self.assertRaises(ValueError, synthesize_profile, "x_m\n1\n", domain="orbit")


class MissingPackTest(unittest.TestCase):
    def test_missing_packs_fail_as_value_error_and_capabilities_still_answer(self):
        from musubi_mcp.tools import capabilities
        try:
            with tempfile.TemporaryDirectory() as tmp, mock.patch.object(atlas, "PACK_DIR", Path(tmp)):
                atlas._catalog.cache_clear()
                atlas._profile_entries.cache_clear()
                self.assertRaisesRegex(ValueError, "not installed", atlas.query_atlas)
                self.assertIsNone(capabilities()["declarative_profile_count"])
        finally:
            atlas._catalog.cache_clear()
            atlas._profile_entries.cache_clear()
        self.assertEqual(capabilities()["declarative_profile_count"], len(PROFILES))


class PublicSurfaceTest(unittest.TestCase):
    def test_owned_files_are_public_safe(self):
        for rel in OWNED:
            data = (ROOT / rel).read_bytes()
            with self.subTest(path=rel):
                self.assertIsNone(PRIVATE.search(data.decode("utf-8")))
                self.assertFalse(contains_forbidden_component(data))
                self.assertFalse(contains_host_path(data))
        full_atlas = json.dumps(atlas.query_atlas(limit=1000, repo_root=ROOT), ensure_ascii=False)
        raw_atlas = full_atlas.encode("utf-8")
        self.assertIsNone(PRIVATE.search(full_atlas))
        self.assertFalse(contains_forbidden_component(raw_atlas))
        self.assertFalse(contains_host_path(raw_atlas))
        self.assertTrue(PRIVATE.search("/" + "home/example/x"))

    def test_atlas_modules_have_no_send_or_exec_surface(self):
        for rel in ("python/musubi_bridges/atlas.py", "python/musubi_bridges/synthesizer.py"):
            source = (ROOT / rel).read_text()
            for token in ("import socket", "import subprocess", "eval(", "exec(", "urllib", "http.client", "runpy",
                          "importlib", ".send(", ".connect("):
                self.assertNotIn(token, source, (rel, token))


if __name__ == "__main__":
    unittest.main()
