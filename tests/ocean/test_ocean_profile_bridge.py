import csv
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import ocean_profile_bridge as bridge

EXAMPLES = ROOT / "examples/ocean_saved_inputs"
HEADER = "depth_m,pressure_dbar,temp_c,salinity_psu,conductivity_s_m,sound_speed_m_s,qc_flag\n"


def convert(text, fmt="civil", **opts):
    return bridge.convert(io.StringIO(text), fmt, profile_id="cast", platform_id="float", **opts)


def level(doc):
    return doc["observation"]["vertical_profile"]["levels"][0]


class SavedBridge(unittest.TestCase):
    def test_examples_cli_and_cross_language_digest(self):
        subprocess.run([sys.executable, str(EXAMPLES / "check_examples.py")], check=True,
                       capture_output=True)

    def test_missing_and_unknown_datum(self):
        doc = convert(HEADER + "0,0,-1,,0,1450,good\n")
        self.assertEqual(doc["claim"]["mark"]["status"], "DEGRADED")
        self.assertIn("vertical-datum-unknown", doc["claim"]["mark"]["reason_code"])
        self.assertEqual(level(doc)["level_qc"], "missing")
        self.assertIn("missing:salinity_psu", level(doc)["qc_reason_codes"])
        m = level(doc)["measurements"][1]
        self.assertIsNone(m["value"])
        self.assertEqual(m["qc"], "missing")

    def test_unknown_datum_alone_degrades(self):
        doc = convert((EXAMPLES / "civil_ctd_cast_sample.csv").read_text())
        self.assertEqual(doc["claim"]["mark"]["reason_code"], "vertical-datum-unknown")
        self.assertEqual(level(doc)["level_qc"], "good")

    def test_bad_numeric_and_physical_ranges(self):
        for raw, value, reason in [("900", 900, "out-of-range"), ("NaN", None, "nonfinite"),
                                   ("+inf", None, "nonfinite"), ("oops", None, "invalid-number")]:
            with self.subTest(raw=raw):
                doc = convert(HEADER + f"-1,1,{raw},35,4,,good\n")
                self.assertEqual(doc["claim"]["mark"]["status"], "INVALID")
                m = level(doc)["measurements"][0]
                self.assertEqual((m["qc"], m["value"]), ("bad", value))
                self.assertEqual(m["qc_reason"], reason + ":temp_c")
                self.assertIn("out-of-range:depth_m", level(doc)["qc_reason_codes"])
                json.dumps(doc, allow_nan=False)

    def test_reported_bad_qc_survives_valid_readings(self):
        doc = convert(HEADER + "0,0,10,35,4,1490,bad\n")
        self.assertEqual(level(doc)["level_qc"], "bad")
        self.assertIn("reported-qc:bad", level(doc)["qc_reason_codes"])
        self.assertEqual(doc["claim"]["mark"]["status"], "INVALID")

    def test_digest_binds_values_qc_datum_receipt_and_mark(self):
        text = (EXAMPLES / "civil_ctd_cast_sample.csv").read_text()
        original = convert(text)
        digest = original["content_digest"]
        for doc in [convert(text.replace("1490", "1491")), convert(text.replace("good", "bad")),
                    convert(text, received_at_ms=1), convert(text, vertical_datum="sea_surface")]:
            self.assertNotEqual(doc["content_digest"], digest)
        self.assertEqual(convert(text)["content_digest"], digest)
        original["claim"]["mark"]["provenance"].append("changed")
        self.assertNotEqual(bridge.content_digest(original), digest)

    def test_empty_cast_and_invalid_input(self):
        self.assertEqual(convert(HEADER)["claim"]["mark"]["status"], "INVALID")
        for text in [HEADER.replace("depth_m,", ""), HEADER.replace("depth_m,", "temp_c,"),
                     HEADER + "0,1\n", HEADER + "0,1,2,3,4,5,good,extra\n",
                     HEADER + "0,1,2,3,4,5,unrecognized\n"]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                convert(text)

    def test_imc_optional_conductivity_and_units(self):
        text = "temperature_k,external_pressure_pa,depth_m,sound_speed_m_s,salinity_psu\n"
        doc = convert(text + "273.15,101325,0,1480,35\n", "imc", vertical_datum="sea_surface")
        self.assertEqual(doc["claim"]["mark"]["status"], "OK")
        measurements = {m["quantity"]: m for m in level(doc)["measurements"]}
        self.assertEqual(measurements["in_situ_temperature_deg_c"]["value"], 0)
        self.assertEqual(measurements["total_pressure_dbar"]["value"], 10.1325)
        self.assertNotIn("conductivity_s_m", measurements)
        self.assertTrue(all(m["provenance"] == "measured" for m in measurements.values()))

    def test_sparse_imc_does_not_join_distinct_instants(self):
        text = (EXAMPLES / "imc_ctd_sample.csv").read_text()
        reader = csv.DictReader(io.StringIO(text))
        rows = list(reader)
        rows[0]["source_timestamp_s"] = "1000.0000001"
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=reader.fieldnames)
        writer.writeheader()
        writer.writerows(rows)
        levels = convert(out.getvalue(), "imc")["observation"]["vertical_profile"]["levels"]
        self.assertEqual(len(levels), 3)
        self.assertIsNone(levels[0]["depth_m"])
        self.assertEqual(levels[0]["level_qc"], "missing")
        self.assertIsNone(levels[1]["measurements"][0]["value"])

    def test_imc_rejects_ambiguous_duplicates_and_mixed_sources(self):
        header = ("message_id,source_id,record_time_us,temperature_k,external_pressure_pa,"
                  "depth_m,sound_speed_m_s,salinity_psu\n")
        row = "265,1,100,,,1,,\n"
        for extra in [row, "263,2,100,288,,,,\n"]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                convert(header + row + extra, "imc")


if __name__ == "__main__":
    unittest.main()
