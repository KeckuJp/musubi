#!/usr/bin/env python3
"""Generate a standalone read-only Rust adapter or a synthetic civil CSV cast."""
import argparse
import json
import os
from pathlib import Path
import re


RUST = '''//! Synthetic record: latitude_deg longitude_deg observed_epoch_us [altitude_m_msl].
use musubi_core::quarantine::{QUARANTINE_REASON_CODE, quarantine_payload_size};
use musubi_core::{NormalizeError, Normalizer, ObservationQuality, QualityNote, RawObservation};
use musubi_types::{
    Claim, ComObject, ConfidenceBasis, EvidenceEnvelope, Mark, MarkStatus, PlatformDomain,
    PlatformState, Position, Timestamps,
};

pub struct Manifest {
    pub egress_bytes: usize,
    pub emits_heartbeat: bool,
    pub emits_command: bool,
}

pub const MANIFEST: Manifest = Manifest {
    egress_bytes: 0,
    emits_heartbeat: false,
    emits_command: false,
};

pub trait ReadOnlyTap {
    fn poll(&mut self) -> Option<RawObservation>;
}

const ADAPTER_NAME: &str = "SLUG";
type Decoded = Result<(Position, i64), &'static str>;

// Replace this parser with your device wire decoder
fn parse_IDENT(payload: &[u8]) -> Decoded {
    let text = std::str::from_utf8(payload).map_err(|_| "invalid-utf8")?;
    let fields: Vec<_> = if text.contains(',') {
        text.split(',').map(str::trim).collect()
    } else {
        text.split_whitespace().collect()
    };
    if !(3..=4).contains(&fields.len()) {
        return Err("field-count");
    }
    let number = |field: &str| {
        field
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite())
            .ok_or("invalid-number")
    };
    let lat_deg = number(fields[0])?;
    let lon_deg = number(fields[1])?;
    if !(-90.0..=90.0).contains(&lat_deg) || !(-180.0..=180.0).contains(&lon_deg) {
        return Err("position-out-of-range");
    }
    let observed = fields[2].parse().map_err(|_| "invalid-observed-time")?;
    let alt_m = match fields.get(3) {
        None | Some(&"-" | &"") => None,
        Some(field) => Some(number(field)?),
    };
    Ok((
        Position {
            lat_deg,
            lon_deg,
            alt_m,
        },
        observed,
    ))
}

pub struct Adapter;

fn invalid(raw: &RawObservation, reason: &str) -> NormalizeError {
    NormalizeError {
        source_id: raw.source_id.clone(),
        mark: Mark {
            status: MarkStatus::Invalid,
            reason_code: reason.into(),
            provenance: vec![
                format!("adapter:{ADAPTER_NAME}"),
                format!("source:{}", raw.source_id.escape_default()).replace(';', "%3B"),
            ],
        },
    }
}

impl Normalizer for Adapter {
    fn normalize(&self, raw: &RawObservation) -> Result<EvidenceEnvelope, NormalizeError> {
        quarantine_payload_size(&raw.payload, 1024)
            .map_err(|_| invalid(raw, QUARANTINE_REASON_CODE))?;
        if raw.source_id.trim().is_empty() || raw.source_id.contains(';') {
            return Err(invalid(raw, "invalid-source-id"));
        }
        let sample = parse_IDENT(&raw.payload);
        let (position, observed) = sample.map_err(|why| invalid(raw, why))?;
        let mut notes = vec![QualityNote::neutral("confidence:adapter-assigned")];
        if position.alt_m.is_none() {
            notes.push(QualityNote::degraded(
                "altitude absent",
                "field-missing:alt",
            ));
        }
        let time_confidence = 0.75;
        let mark = musubi_core::derive_mark(&ObservationQuality {
            source_id: raw.source_id.clone(),
            adapter_slug: ADAPTER_NAME.into(),
            time_confidence,
            notes,
        });
        Ok(musubi_core::seal_digest(EvidenceEnvelope {
            observation: ComObject::PlatformState(PlatformState {
                platform_id: raw.source_id.clone(),
                position: Some(position),
                mode: None,
                platform_domain: PlatformDomain::DOMAIN,
                timestamps: Timestamps {
                    observed_at: Some(observed),
                    received_at: raw.received_at,
                    time_confidence,
                },
            }),
            claim: Claim {
                claim_id: format!("{}:{ADAPTER_NAME}:{observed}", raw.source_id),
                confidence: 0.6,
                confidence_basis: Some(ConfidenceBasis::AdapterAssigned),
                mark,
            },
            classification: None,
            signature: None,
            content_digest: None,
            signer_id: None,
            signed_at: None,
            revocation_proof: None,
            trust_annotations: None,
        }))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn raw(bytes: &[u8]) -> RawObservation {
        RawObservation {
            source_id: "station".into(),
            received_at: 7,
            payload: bytes.into(),
        }
    }

    #[test]
    fn golden() {
        let env = Adapter.normalize(&raw(b"12,34,5000,6")).unwrap();
        assert_eq!(env.claim.mark.status, MarkStatus::Ok);
        assert!(env.content_digest.is_some());
        let ComObject::PlatformState(p) = env.observation else {
            panic!("expected platform")
        };
        assert_eq!(p.platform_domain, PlatformDomain::DOMAIN);
        assert_eq!(
            (p.timestamps.observed_at, p.timestamps.received_at),
            (Some(5000), 7)
        );
        assert_eq!(
            p.position.unwrap(),
            Position {
                lat_deg: 12.0,
                lon_deg: 34.0,
                alt_m: Some(6.0)
            }
        );
    }

    #[test]
    fn missing_altitude() {
        let env = Adapter.normalize(&raw(b"12 34 5000")).unwrap();
        assert_eq!(env.claim.mark.status, MarkStatus::Degraded);
        assert_eq!(env.claim.mark.reason_code, "field-missing:alt");
    }

    #[test]
    fn malformed() {
        let err = Adapter.normalize(&raw(b"12,,5000,6")).unwrap_err();
        assert_eq!(err.source_id, "station");
        assert_eq!(err.mark.status, MarkStatus::Invalid);
        assert_eq!(err.mark.reason_code, "invalid-number");
    }

    #[test]
    fn oversize() {
        let err = Adapter.normalize(&raw(&[255; 1025])).unwrap_err();
        assert_eq!(err.mark.reason_code, QUARANTINE_REASON_CODE);
    }

    #[test]
    fn read_only_manifest() {
        assert_eq!(MANIFEST.egress_bytes, 0);
        assert!(!MANIFEST.emits_heartbeat && !MANIFEST.emits_command);
    }
}
'''

CONFORMANCE = '''use musubi_adapter_IDENT::Adapter;
use musubi_conformance::{ConformanceCase, check_no_write_surface, run_conformance};
use std::path::Path;

#[test]
fn contract() {
    let cases = [
        ConformanceCase::normalizes("complete", "station", b"1 2 3000 4".to_vec(), 9),
        ConformanceCase::normalizes("missing altitude", "station", b"1 2 3000".to_vec(), 9),
        ConformanceCase::rejects("bad time", "station", b"1 2 ?".to_vec(), 9),
    ];
    let report = run_conformance(env!("CARGO_PKG_NAME"), &Adapter, &cases);
    assert!(report.passed(), "{}", report.summary());
    let src = Path::new(env!("CARGO_MANIFEST_DIR")).join("src");
    assert!(src.join("lib.rs").is_file());
    let violations = check_no_write_surface(&src, &[]);
    assert!(violations.is_empty(), "{violations:?}");
}
'''

OCEAN_TEST = '''import json
from pathlib import Path
import subprocess
import sys
import unittest

HERE = Path(__file__).resolve().parent
ROOT = HERE / ROOT_PATH
sys.path.insert(0, str(ROOT / "python"))
from musubi_ocean import read_oceangliders_netcdf, write_oceangliders_netcdf


class BridgeTest(unittest.TestCase):
    def test_synthetic_cast(self):
        profile = json.loads((HERE / "profile.json").read_text())
        result = subprocess.check_output([
            sys.executable, ROOT / "scripts/ocean_profile_bridge.py", HERE / profile["input"],
            "--format", profile["format"], "--profile-id", profile["profile_id"],
            "--platform-id", profile["platform_id"], "--vertical-datum", profile["vertical_datum"],
        ])
        envelope = json.loads(result)
        self.assertEqual(envelope["claim"]["mark"]["status"], "OK")
        self.assertRegex(envelope["content_digest"], r"^[0-9a-f]{64}$")
        cast = envelope["observation"]["vertical_profile"]
        restored = read_oceangliders_netcdf(write_oceangliders_netcdf(cast))["profile"]
        self.assertEqual(restored["profile_id"], cast["profile_id"])
        self.assertEqual([level["depth_m"] for level in restored["levels"]], [2, 10])
        speeds = [m["value"] for level in restored["levels"] for m in level["measurements"]
                  if m["quantity"] == "sound_speed_m_per_s" and m["qc"] == "good"]
        self.assertEqual(speeds, [1500, 1495])


if __name__ == "__main__":
    unittest.main()
'''

PROMPT = """Adapt the synthetic parser to the supplied field and unit specification. Quarantine
bytes first. Preserve source and both clocks. Report malformed input as INVALID and
missing values as quality notes. Use derive_mark and seal_digest. Keep reserved MARKs
out of the adapter, the tap poll-only, and device egress zero. Use safe Rust, synthetic
fixtures and a network-free core. Run the unit and conformance tests. Describe the
digest as tamper-evident and limit claims to the inputs actually checked."""


def rust_files(name, domain, root):
    ident = name.replace("-", "_")
    manifest = f'''[package]
name = "musubi-adapter-{name}"
version = "0.1.0"
edition = "2024"
license = "Apache-2.0"

[workspace]

[lints.rust]
unsafe_code = "forbid"

[dependencies]
musubi-types = {{ path = {json.dumps(str(root / "crates/types"), ensure_ascii=False)} }}
musubi-core = {{ path = {json.dumps(str(root / "crates/core"), ensure_ascii=False)} }}

[dev-dependencies]
musubi-conformance = {{ path = {json.dumps(str(root / "crates/conformance"), ensure_ascii=False)} }}
'''
    return {
        "Cargo.toml": manifest,
        "src/lib.rs": RUST.replace("IDENT", ident).replace("DOMAIN", domain.title()).replace("SLUG", name),
        "tests/conformance.rs": CONFORMANCE.replace("IDENT", ident),
        "README.md": f"""# {name} read-only adapter

Input is a synthetic latitude, longitude, observation time (epoch microseconds)
and optional MSL altitude in metres. Separate fields with commas or whitespace.

Give your coding agent this prompt together with the input specification:

> {PROMPT}

From this crate's directory run:

```sh
cargo test --lib
cargo test --test conformance
```
""",
    }


def ocean_files(name, root):
    profile = dict(input="sample_profile.csv", format="civil", profile_id=name,
                   platform_id="ctd-demo", vertical_datum="sea_surface")
    return {
        "profile.json": json.dumps(profile, indent=2) + "\n",
        "sample_profile.csv": (
            "depth_m,temp_c,salinity_psu,pressure_dbar,conductivity_s_m,sound_speed_m_s,qc_flag\n"
            "2,15,34,2,4,1500,good\n10,12,35,10,4.2,1495,good\n"
        ),
        "test_profile_bridge.py": OCEAN_TEST.replace("ROOT_PATH", repr(str(root))),
    }


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--name", required=True)
    cli.add_argument("--kind", choices=("rust", "ocean-csv"), default="rust")
    cli.add_argument("--domain", choices=("air", "ground", "surface", "subsurface", "unknown"),
                     default="unknown")
    cli.add_argument("--out", required=True, type=Path)
    cli.add_argument("--musubi-root", type=Path, default=Path("../.."),
                     help="Musubi checkout, relative to the generated directory or absolute")
    cli.add_argument("--force", action="store_true", help="replace existing scaffold files")
    args = cli.parse_args()
    if not re.fullmatch(r"[a-z][a-z0-9_-]{1,40}", args.name):
        cli.error("name must match [a-z][a-z0-9_-]{1,40}")
    root = args.musubi_root
    if root.is_absolute():
        root = Path(os.path.relpath(root.resolve(), args.out.resolve()))
    files = (rust_files(args.name, args.domain, root) if args.kind == "rust"
             else ocean_files(args.name, root))
    try:
        out = args.out
        if out.is_symlink() or (out.exists() and not out.is_dir()):
            cli.error("output must be a directory")
        if out.exists() and not args.force and any(out.iterdir()):
            cli.error("output directory is non-empty (use --force to replace scaffold files)")
        for name in files:
            path = out / name
            if path.is_symlink() or path.parent.is_symlink() or (path.exists() and not path.is_file()):
                cli.error(f"invalid scaffold destination: {name}")
            if path.parent.exists() and not path.parent.is_dir():
                cli.error(f"invalid scaffold directory: {path.parent.name}")
        for name, content in files.items():
            path = out / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
    except OSError as error:
        cli.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
