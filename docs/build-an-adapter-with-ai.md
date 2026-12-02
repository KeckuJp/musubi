# Build a read-only adapter with an AI coding agent

Allow about 15 minutes for a first synthetic example with Rust and Python 3 installed and Cargo dependencies cached. Run the commands from the Musubi checkout.

## 1. Pick the smallest integration that fits

| Your input | Starting point |
|---|---|
| Records already covered by a Tier-1 adapter | Try the existing fixtures in `crates/adapter-mavlink` or `crates/adapter-usv-json` and compare the decoded fields and units. |
| Already-decoded platform positions | Use the local `musubi-node` JSON ingest interface through `python/musubi_py`. |
| Bytes with a new field layout | Generate a Rust normalizer. Its synthetic wire carries latitude, longitude, observation time and optional altitude. |
| Civil CTD cast with one row per depth | Generate the ocean CSV profile and exercise the bridge and NetCDF round trip. |

## 2. Scaffold and run the starting example

```sh
python3 scripts/musubi_adapter_init.py --name survey-probe --domain surface --out adapters/survey-probe
cargo test --manifest-path adapters/survey-probe/Cargo.toml
```

For a water-column profile:

```sh
python3 scripts/musubi_adapter_init.py --name survey-cast --kind ocean-csv --out adapters/survey-cast
python3 adapters/survey-cast/test_profile_bridge.py
```

Use an empty output directory. If you place it elsewhere, pass `--musubi-root` with the checkout path relative to the generated directory or an absolute path.

## 3. Agent prompt template

Give Codex, Claude Code or another coding agent a field specification, declared units, missing-value rules and synthetic examples. Paste this prompt:

> Replace the generated parser with a deterministic decoder for the supplied layout. Quarantine payload size first and check untrusted strings before mapping. Preserve source identity, declared domain, units, observation time and receipt time. Return INVALID with a specific reason for every rejected record. Preserve missing optional fields and attach quality notes. Use `musubi_core::derive_mark` and `musubi_core::seal_digest`. Leave reserved MARKs to their owning paths. Keep reason and provenance tokens free of semicolons. Keep the tap poll-only, device egress zero, heartbeat and command flags false. Use safe Rust, keep the types crate data-only and the core free of network dependencies. Preserve causal uncertainty. Exercise golden, degraded, malformed and oversize synthetic records plus the manifest and conformance checks. Investigate changed golden digests. Describe the digest as tamper-evident and report only what the fixtures demonstrate.

## 4. Verify your decoder

```sh
cargo test --manifest-path adapters/survey-probe/Cargo.toml --lib
cargo test --manifest-path adapters/survey-probe/Cargo.toml --test conformance
```

The second command runs `musubi-conformance` on accepted and rejected inputs and scans the generated source for unreviewed public functions. Set the golden assertions from the input specification, including units and missing fields. For an optional local node check, run the Python health example in the [quickstart](../README.md#5-minute-quickstart). It exercises the JSON interface independently of the generated normalizer.

## What this does not prove

Passing checks establish the behaviour of the tested source on the supplied records. Device compatibility, live protocol acceptance and field performance require separate evidence. A content digest detects changes against a known digest. Anyone who alters an unsigned record can recompute its digest.
