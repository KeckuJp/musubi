#!/usr/bin/env python3
"""Run both saved examples through the CLI and compare their declared casts."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
BRIDGE = HERE.parents[1] / "scripts/ocean_profile_bridge.py"


class SavedExamples(unittest.TestCase):
    def test_cli_conformance(self):
        levels = {}
        for fmt, file in [("imc", "imc_ctd_sample.csv"), ("civil", "civil_ctd_cast_sample.csv")]:
            result = subprocess.run(
                [sys.executable, str(BRIDGE), str(HERE / file), "--format", fmt,
                 "--profile-id", "cast", "--platform-id", "float", "--vertical-datum", "sea_surface"],
                check=True, text=True, capture_output=True)
            doc = json.loads(result.stdout)
            self.assertEqual(doc["claim"]["mark"]["status"], "OK")
            self.assertRegex(doc["content_digest"], r"^[0-9a-f]{64}$")
            if fmt == "civil":
                # Also sealed independently in the Rust codec tests.
                self.assertEqual(doc["content_digest"],
                                 "6bb666e8ffd7884fbe5a3952b7cab9bd636de89f84f87237972120e0bcf5ad14")
            levels[fmt] = doc["observation"]["vertical_profile"]["levels"]
            self.assertEqual(len(levels[fmt]), 2)
        for i, (imc, civil) in enumerate(zip(levels["imc"], levels["civil"])):
            self.assertEqual(imc["depth_m"], civil["depth_m"])
            self.assertEqual(imc["pressure_dbar"], 11 + i)
            self.assertEqual(civil["pressure_dbar"], 1 + i)
            for a, b in zip(imc["measurements"], civil["measurements"]):
                if a["quantity"] == "total_pressure_dbar":
                    self.assertEqual(b["quantity"], "sea_pressure_dbar")
                else:
                    self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
