# Musubi

Musubi turns signals from equipment you cannot fully trust into **evidence you can check**.

A sensor, a vehicle or a human report tells you something. Musubi normalizes that into one
object model, attaches a MARK saying how much of it is intact and why, seals a content digest
over the result, and hands it on. What it never does is take the reading at face value, and
what it never does is quietly drop one.

This is a **source preview**. See [What this preview is not](#what-this-preview-is-not) before
you rely on anything here.

## The one idea

Most integration middleware answers "what is the value?". Musubi answers a second question
alongside it: **"how much of this can you rely on, and what happened to the rest?"**

Three things follow from taking that seriously:

- **A failure is an object, not an absence.** A malformed frame becomes an INVALID mark with
  the source and the specific reason attached. A missing altitude becomes a DEGRADED mark that
  says `field-missing:alt`. Nothing is dropped, because a dropped observation is
  indistinguishable from one that never arrived.
- **Quality is derived in one place.** An adapter reports facts about what it saw; the core
  decides OK versus DEGRADED from those facts. If each adapter decided for itself, the
  vocabulary would drift and two sources' marks would stop being comparable.
- **Order is not invented.** When two updates are causally incomparable, they are marked
  `ORDER_UNKNOWN` rather than sorted into a line that was never observed.

## 5-Minute Quickstart

Run these examples from the checkout with the pinned Rust toolchain and Python 3. The first build needs the Cargo dependencies available locally or fetched once.

**1. Run the offline Rust workspace.**

```sh
cargo test --workspace
```

**2. Start a local DDIL store-and-forward node.** The Python client starts a child, checks its health over a Unix socket and stops it on exit.

```sh
cargo build -p musubi-node
# Optionally install the Python packages editable: python3 -m pip install -e python/
PYTHONPATH=python python3 - <<'PYTHON'
from pathlib import Path
from tempfile import TemporaryDirectory
from musubi_py import MusubiNodeProcess

with TemporaryDirectory() as directory:
    with MusubiNodeProcess("target/debug/musubi-node", unix=Path(directory) / "node.sock") as node:
        print(node.health())
PYTHON
```

**3. Normalize and seal a synthetic vertical profile.** The CSV bridge emits a `VerticalProfile` envelope. The generated test reads the cast back through the OceanGliders CF-1.8 NetCDF-3 projection. The Python package also reads single-profile Argo NetCDF-3 files and writes the Argo-3.1 CF-1.6 convention. The Rust codec tests exercise the separate 168-byte acoustic summary.

```sh
python3 scripts/musubi_adapter_init.py --name demo-cast --kind ocean-csv --out adapters/demo-cast
python3 scripts/ocean_profile_bridge.py adapters/demo-cast/sample_profile.csv --format civil --profile-id demo-cast --platform-id ctd-demo --vertical-datum sea_surface
python3 adapters/demo-cast/test_profile_bridge.py
cargo test -p musubi-core ocean_summary
```

**4. Build a read-only adapter in 15 minutes.** Start with a synthetic parser and its conformance tests. The agent guide below includes a prompt for adapting the parser to your own field specification.

```sh
python3 scripts/musubi_adapter_init.py --name demo-probe --out adapters/demo-probe
cargo test --manifest-path adapters/demo-probe/Cargo.toml
```

## What is here

The Rust workspace has 25 crates. The table groups related crates and lists the Python packages and adapter generator alongside them.

| Component | what it is |
|---|---|
| `musubi-miniseed2` | An offline, dependency-free reader for big-endian miniSEED2 Steim-1/2 records. Retains raw blockettes and declared time metadata; returns instrument counts, not calibrated physical values. See [reader usage and limits](crates/miniseed2/README.md). |
| `musubi-types` | The Common Object Model subset, including oceanographic `VerticalProfile` data, and the Evidence envelope. Pure data: no value in the crate carries a method. |
| `musubi-core` | Ocean profile normalization and a 168-byte summary codec, MARK derivation, canonical bytes and the content digest, the quarantine boundary for untrusted input, and a store-and-forward buffer that holds observations across a broken link and drains them in causal order. No network crate in its dependency closure. |
| `musubi-adapter-spi` | The contract an adapter implements, plus one worked adapter over a synthetic wire. Copy it and rewrite one function. |
| `musubi-decoded-csv` | A dependency-free reader for unquoted decoded telemetry CSV. Keeps unknown columns and units, and rejects malformed rows or unsupported time units. See `crates/decoded-csv/README.md`. |
| `musubi-jsonl-log` | An offline reader for decoded JSONL exports. Retains unknown fields and untimed records alongside explicit boot-time indices; does not infer units or platform identity. See `crates/jsonl-log/README.md`. |
| `musubi-conformance` | A harness that checks any adapter against the structural invariants, including a static scan for a write surface the adapter has not declared. Runnable against your own crate. |
| `musubi-civil-reference-pack` | Seven synthetic sources -- an agricultural aircraft and ground vehicle, a camera, a multispectral head, an RTK base, a weather station, health telemetry -- and six consumer views, so you can exercise all of the above without any other data. |
| `musubi-node` | Local JSON daemon for platform observations and `VerticalProfile` ingest and receive. Supports 168-byte summaries and durable replay. `--node-id` names the local clock. `--no-relay`, `relay`, `hops` and `max_hops` control forwarding. Missing platform `sigma_m` yields DEGRADED (`field-missing:sigma`). See the [node guide](crates/musubi-node/README.md). |
| `musubi-adapter-template`, `musubi-adapter-mavlink`, `musubi-adapter-usv-json` | A starter and two read-only telemetry adapters. |
| `musubi-recorded-readers`, `musubi-reference-readers` | Flight log readers keep complete records before a truncated tail, account for ArduPilot `FILE` records, and normalize sentinels, units and clock bases. |
| `musubi-northbound`, `musubi-reference-fanout` | CoT and NVG projections preserve observation and receipt times, label replay shifts, distinguish absences from degraded observations, and isolate malformed input. An undeclared domain stays Unknown (CoT `a-u-X`). For uncorrected MSL altitude, CoT emits `hae="9999999.0"` and carries the source value in `m:alt_m` with `m:alt_ref="MSL-assumed"`. |
| `musubi-reference-types`, `musubi-reference-scenario`, `musubi-reference-writers`, `musubi-reference-pipeline`, `musubi-reference-viewer` | Types, synthetic scenarios, log generation, offline analysis and a local report viewer. |
| `musubi-integration-case`, `musubi-field-contracts`, `musubi-cable-sim`, `musubi-cable-ml-eval` | Integration cases, field contracts, simulation and offline evaluation. |
| `python/musubi_bridges` | Tier-1 read-only MAVLink UDP, NMEA-0183 and ROS 2 WebSocket ingest. Start with `musubi-bridge`. See [Live ingest bridges](docs/live-bridges.md). |
| `python/musubi_py` | Client and process manager for the local node. `sync_drain_to_peer` relays one drain to a peer and reports individual delivery outcomes. |
| `python/musubi_mcp` | Six local stdio tools for read-only node queries and adapter development, with zero external Python runtime dependencies. See the [Musubi MCP Server guide](docs/mcp-server.md). |
| `python/musubi_ocean` | Single-profile Argo and OceanGliders NetCDF-3 projections with quantity definitions and QC flags. |
| `scripts/musubi_adapter_init.py` | Generates a Rust adapter with conformance tests or a civil CTD CSV example. |

## Read-only, by construction

The live bridges send no device instructions. Their `egress=0` count covers commands and sensor data sent back to the source. TCP acknowledgments, loopback WebSocket setup, subscriptions, Pong and Close frames, and requests to the local node are separate traffic. See the [bridge traffic table](docs/live-bridges.md#input-and-egress).

- The tap trait has no send, connect or acknowledge method. An implementation cannot acquire
  one without changing the trait, which is a reviewable event.
- The source manifest declares zero egress, no heartbeat and no command, and a test asserts it.
- The conformance harness scans an adapter's own source for public functions outside a reviewed
  list, and fails closed on anything it has not been told about.
- No crate in this workspace uses `unsafe`. The lint forbids it and CI scans for the token,
  because a lint a crate can opt out of is not a floor.

## What this preview is not

Being specific about this is part of the work rather than a disclaimer.

- **Source only.** No binary is published, and none is claimed to work anywhere.
- **No compatibility claim.** Musubi makes no claim of compatibility with any product,
  platform, protocol implementation or device. Nothing here has been tested against one.
- **The fixtures are synthetic, and provably so.** Every value in the reference pack is
  computed from an integer seed by `crates/civil-reference-pack/src/synth.rs`. There is no data
  file, nothing is loaded at run time, and nothing is a recording with its identifying values
  replaced. Read the generator and reproduce every byte.
- **Tamper-evident, not tamper-proof.** The content digest detects a flipped bit or a
  transmission error. Without a signature, an adversary can recompute it to match altered
  content. Signing and key management are not in this preview, and the code says so where it
  would otherwise be easy to assume otherwise.
- **No independent-maintenance claim.** Whether someone outside the original authors can
  maintain this has not been demonstrated.
- **No instructions to devices.** This preview is Musubi core, the read-only part of Musubi
  (everything in this repository, not only the `musubi-core` crate). Musubi core originates and
  transports no instruction to any device.

## Additional offline guides & reference viewer

| Task | Guides |
|---|---|
| Build an adapter | [Build an adapter with AI](docs/build-an-adapter-with-ai.md) · [Adapt a recorded input](docs/adapt-recorded-input.md) · [Offline components](docs/offline-components.md) |
| Map positions and clocks | [Position CSV](docs/adapt-position-csv.md) · [GPS CSV layouts](docs/adapt-px4-position-csv.md) · [Recorded position CSV](docs/recorded-position-csv.md) · [Boot counters](docs/migrate-recorded-counter.md) · [Time-column conversion](docs/recorded-trajectory.md) |
| Decode saved records | [Recorded observations](docs/recorded-observations.md) · [Pose text](docs/recorded-pose-text.md) · [Blackbox recordings](docs/recorded-blackbox.md) · [Value and unit corrections](docs/recorded-value-corrections.md) |
| Select and compare inputs | [Saved declarations](docs/saved-inputs.md) · [Additional saved inputs](docs/additional-saved-inputs.md) · [Input windows](docs/saved-input-windows.md) · [Comparisons](docs/saved-input-comparisons.md) |
| Inspect a report | [Reference viewer](docs/reference-viewer.md) |
| Check dependencies | [Recorded-input dependencies](docs/recorded-dependencies.md) · [Dependency licences](docs/dependency-license-notices.md) |

Open the bundled synthetic report with `cargo run -p musubi-reference-viewer -- --report --in samples/viewer/observations.json`.

## Licence

Apache License 2.0. See [LICENSE](LICENSE) and [NOTICE](NOTICE).

## Contributing, support, security

[CONTRIBUTING.md](CONTRIBUTING.md), [SUPPORT.md](SUPPORT.md), [SECURITY.md](SECURITY.md) and
[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
