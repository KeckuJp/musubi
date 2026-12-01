"""Exercise the scaffold CLI and the files delivered to an adapter author."""
import csv
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[2]
INIT = ROOT / "scripts/musubi_adapter_init.py"


class AdapterInitTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name) / "adapter"

    def invoke(self, *args, name="ctd-probe_2", ok=True):
        proc = subprocess.run(
            [sys.executable, INIT, "--name", name, "--out", self.out, *args],
            capture_output=True, text=True, check=False,
        )
        if ok:
            self.assertEqual(proc.returncode, 0, proc.stderr)
        else:
            self.assertNotEqual(proc.returncode, 0)
        return proc

    def check_public_text(self):
        # Publication reviewers can supply additional non-public literals out of tree.
        blocked = os.environ.get("MUSUBI_PREVIEW_EXCLUDED_TEXT", "").splitlines()
        for path in self.out.rglob("*"):
            if path.is_file():
                text = path.read_text()
                with self.subTest(file=path.name):
                    self.assertNotIn(str(ROOT), text)
                    self.assertNotIn(str(self.out), text)
                    self.assertNotRegex(text, r"(?i)(?:https?://|file://|[A-Z]:\\|/home/|/tmp/)")
                    self.assertNotRegex(text, r"(?i)\b(?:private[-_]repo|internal[-_]only)\b")
                    self.assertFalse(any(t.casefold() in text.casefold() for t in blocked if t))

    def test_rust_layout_identifier_and_domain(self):
        self.invoke("--domain", "subsurface")
        files = {p.relative_to(self.out).as_posix() for p in self.out.rglob("*") if p.is_file()}
        self.assertEqual(files, {"Cargo.toml", "src/lib.rs", "tests/conformance.rs", "README.md"})
        source = (self.out / "src/lib.rs").read_text()
        self.assertIn("fn parse_ctd_probe_2(", source)
        self.assertIn("PlatformDomain::Subsurface", source)
        self.assertIn("use musubi_adapter_ctd_probe_2::Adapter",
                      (self.out / "tests/conformance.rs").read_text())
        self.assertIn('"../../crates/core"', (self.out / "Cargo.toml").read_text())
        denied = r"\bfn\s+(?:execute|send|dispatch|write|command|actuate|arm|disarm|takeoff|land|connect|ack|fire|launch|release|set_mode|upload_mission)\b"
        self.assertNotRegex(source, denied)
        self.assertEqual(re.findall(r"\bfn\s+(\w+)", source.split("pub trait ReadOnlyTap {")[1].split("}")[0]), ["poll"])
        self.check_public_text()

    def test_invalid_slugs_leave_no_files(self):
        for name in ("", "a", "ab/c", "ab cd", "Ab", "éa", "ab\n", "1a", "a" * 42):
            with self.subTest(name=name):
                self.invoke(name=name, ok=False)
                self.assertFalse(self.out.exists())

    def test_empty_directory_and_force(self):
        self.out.mkdir()
        self.invoke()
        readme = self.out / "README.md"
        readme.write_text("user edits")
        keep = self.out / "notes.txt"
        keep.write_text("keep")
        self.invoke(ok=False)
        self.assertEqual(readme.read_text(), "user edits")
        self.invoke("--force", "--domain", "ground")
        self.assertIn("PlatformDomain::Ground", (self.out / "src/lib.rs").read_text())
        self.assertEqual(keep.read_text(), "keep")

    def test_force_refuses_linked_file_before_replacing_anything(self):
        self.out.mkdir()
        other = self.out.parent / "other"
        other.write_text("keep")
        (self.out / "README.md").symlink_to(other)
        self.invoke("--force", ok=False)
        self.assertFalse((self.out / "Cargo.toml").exists())
        self.assertEqual(other.read_text(), "keep")

    def test_ocean_profile_and_round_trip(self):
        self.invoke("--kind", "ocean-csv")
        self.check_public_text()
        profile = json.loads((self.out / "profile.json").read_text())
        self.assertEqual(profile["profile_id"], "ctd-probe_2")
        self.assertEqual(profile["vertical_datum"], "sea_surface")
        with (self.out / profile["input"]).open(newline="") as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual([float(row["depth_m"]) for row in rows], [2, 10])
        self.invoke("--kind", "ocean-csv", "--force", "--musubi-root", ROOT)
        subprocess.run([sys.executable, self.out / "test_profile_bridge.py"], check=True,
                       capture_output=True)

if __name__ == "__main__":
    unittest.main()
