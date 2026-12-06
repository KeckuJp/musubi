# Musubi

Musubi turns signals from equipment you cannot fully trust into **evidence you can check**, and gives coding agents and UXV builders a **single-screen 3D Studio and 15-tool MCP bridge** to inspect assemblies, controller parameters and recorded flights before touching hardware.

A sensor, a vehicle or a saved flight log tells you something. Musubi normalizes that into one object model, attaches a `MARK` saying how much of it is intact and why, seals a content digest over the result, and hands it on. Everything in this repository is strictly read-only on the device side (`egress=0`).

This is a **source preview**. See [What this preview is not](#what-this-preview-is-not) before you rely on anything here.

## Core principles

Most integration middleware answers *"what is the value?"*. Musubi answers a second question alongside it: **"how much of this can you rely on, and what happened to the rest?"**

- **A failure is an object, not an absence.** A malformed frame becomes an `INVALID` mark with the source and specific reason attached. A missing altitude or horizontal uncertainty becomes a `DEGRADED` mark (`field-missing:alt`, `field-missing:sigma`). Nothing is silently dropped.
- **Quality is derived in one place.** An adapter reports facts about what it saw; `musubi-core` derives `OK` versus `DEGRADED` from those facts so the vocabulary cannot drift across adapters.
- **Order is not invented.** Causally incomparable updates are marked `ORDER_UNKNOWN` rather than sorted into a sequence that was never observed.
- **Spatial and coordinate mismatches are caught before flight.** `Musubi Studio` models chassis and sensors in body FLU (`+X` forward, `+Y` left, `+Z` up), checks rotor keep-out, 3D center of gravity and host bus port budgets, exports or audits ArduPilot/PX4 FRD (`.param` / `.params`) and ROS 2 (`URDF`) configurations, and binds recorded `.tlog` / `.bin` / `.ulg` logs onto the assembled rig.

## 5-Minute Quickstart

Run these examples from the checkout with the pinned Rust toolchain (`rust-toolchain.toml`) and Python 3.10+.

**1. Run the offline Rust workspace.**

```sh
cargo test --workspace
```

**2. Open 3D Musubi Studio and connect a coding agent over MCP.**

```sh
# Launch the single-screen WebGL2 3D Studio on http://127.0.0.1:8765/
PYTHONPATH=python python3 -m musubi_bench.cli --studio-dir /tmp/musubi-studio --port 8765 --open-browser

# Register the zero-dependency 15-tool stdio MCP server (Codex / Claude Code / Cursor)
codex mcp add musubi --env PYTHONPATH="$PWD/python" -- python3 -m musubi_mcp.server --repo-root "$PWD" --studio-dir /tmp/musubi-studio
```

**3. Start a local DDIL store-and-forward node.**

```sh
cargo build -p musubi-node
PYTHONPATH=python python3 - <<'PYTHON'
from pathlib import Path
from tempfile import TemporaryDirectory
from musubi_py import MusubiNodeProcess

with TemporaryDirectory() as directory:
    with MusubiNodeProcess("target/debug/musubi-node", unix=Path(directory) / "node.sock") as node:
        print(node.health())
PYTHON
```

**4. Extend the UXV catalog or scaffold a read-only Rust adapter.**

```sh
# Scaffold and validate a declarative JSON sensor or chassis asset for Studio
python3 scripts/musubi_uxv_asset.py init --category part --slug stereo_bar --target-dir /tmp/musubi-studio/catalog/parts
python3 scripts/musubi_uxv_asset.py check /tmp/musubi-studio/catalog/parts/stereo_bar.json

# Scaffold and test a read-only Rust observation adapter
python3 scripts/musubi_adapter_init.py --name demo-probe --out adapters/demo-probe
cargo test --manifest-path adapters/demo-probe/Cargo.toml
```

## Architecture & components

The Rust workspace contains 25 crates alongside five zero-dependency Python packages.

| Layer | Components | Role |
|---|---|---|
| **Core model & DDIL node** | `musubi-types`, `musubi-core`, `musubi-adapter-spi`, `musubi-conformance`, `musubi-node`, `python/musubi_py` | Common Object Model subset (`PlatformState`, `Track`, `PayloadFeed`, `Health`, `VerticalProfile`), `MARK` derivation, content digests, quarantine boundary, causal store-and-forward WAL daemon, and structural conformance checks. |
| **3D Studio & Coding-Agent MCP** | `python/musubi_bench`, `python/musubi_mcp`, `scripts/musubi_uxv_asset.py` | Single-screen WebGL2 3D UXV & Run Studio (7 chassis, 14 parts, local/PR JSON catalog overlay), mass/CoG/thrust/port budget, 5-check Pre-Arm gate, FLU↔FRD `.param`/`.params` & ROS 2 `URDF` exporter/auditor, active-rig `.tlog`/`.bin`/`.ulg` replay, builder field notes, `Rev N → Rev N+1` iteration diff, and 15 stdio MCP tools. |
| **Read-only live & file ingest** | `musubi-adapter-mavlink`, `musubi-adapter-usv-json`, `musubi-adapter-template`, `python/musubi_bridges`, `scripts/musubi_adapter_init.py` | Zero-egress MAVLink UDP, NMEA-0183 and ROS 2 WebSocket bridges (`musubi-bridge`), Rust telemetry adapters, and the Agent Adapter Kit generator. |
| **Recorded logs, ocean & northbound** | `musubi-recorded-readers`, `musubi-reference-readers`, `musubi-decoded-csv`, `musubi-jsonl-log`, `musubi-miniseed2`, `python/musubi_ocean`, `musubi-northbound`, `musubi-reference-fanout` | Offline TLOG (307 pinned MAVLink message IDs), DataFlash, ULog, Blackbox, CSV, JSONL, miniSEED2, Argo/OceanGliders NetCDF-3 codecs, and CoT/NVG projections. |
| **Synthetic packs & offline verification** | `musubi-civil-reference-pack`, `musubi-reference-*`, `musubi-integration-case`, `musubi-field-contracts`, `musubi-cable-sim`, `musubi-cable-ml-eval` | Deterministic seed-generated fixtures, scenario pipelines, offline report viewer (`musubi-reference-viewer`), and field contracts. |

## Documentation map

| Task | Guides |
|---|---|
| Inspect rigs, controller params & flight logs in 3D | [Musubi 3D Studio](docs/musubi-bench.md) · [Add a chassis or sensor](docs/build-a-uxv-asset.md) · [Musubi MCP server (15 tools)](docs/mcp-server.md) |
| Connect read-only live streams or build an adapter | [Live ingest bridges](docs/live-bridges.md) · [Build an adapter with AI](docs/build-an-adapter-with-ai.md) · [Node guide](crates/musubi-node/README.md) · [Ocean NetCDF mapping](docs/ocean-format-mapping.md) |
| Adapt & convert recorded telemetry | [Adapt a recorded input](docs/adapt-recorded-input.md) · [Offline components](docs/offline-components.md) · [Recorded observations](docs/recorded-observations.md) · [Position CSV](docs/adapt-position-csv.md) · [PX4 GPS CSV](docs/adapt-px4-position-csv.md) · [Recorded position CSV](docs/recorded-position-csv.md) · [Trajectory time](docs/recorded-trajectory.md) · [Boot counters](docs/migrate-recorded-counter.md) · [Pose text](docs/recorded-pose-text.md) · [Blackbox](docs/recorded-blackbox.md) · [Value/unit corrections](docs/recorded-value-corrections.md) |
| Compare saved inputs & check licences | [Saved declarations](docs/saved-inputs.md) · [Additional saved inputs](docs/additional-saved-inputs.md) · [Input windows](docs/saved-input-windows.md) · [Comparisons](docs/saved-input-comparisons.md) · [Reference viewer](docs/reference-viewer.md) · [Recorded-input dependencies](docs/recorded-dependencies.md) · [Dependency licences](docs/dependency-license-notices.md) |

## Read-only, by construction

- The adapter tap trait has no send, connect or acknowledge method; `musubi-conformance` scans adapter sources for undeclared public surfaces and fails closed.
- `python/musubi_bridges` keeps device-command and sensor-data egress at zero (`egress=0`); see the [bridge traffic table](docs/live-bridges.md#input-and-egress).
- `musubi-core` has zero network or async-runtime crates in its dependency closure (`cargo deny`), and `unsafe` is forbidden workspace-wide.

## What this preview is not

- **Source only.** No binary is published, and none is claimed to work anywhere.
- **No compatibility claim.** Musubi makes no claim of compatibility with any product, platform, firmware release, protocol implementation or device. Parameter and URDF exports in Studio follow published coordinate conventions and must be verified on the bench with propellers removed.
- **Synthetic fixtures only.** Every bundled fixture is generated deterministically from a seed (`crates/civil-reference-pack/src/synth.rs`); none is an anonymized field recording.
- **Tamper-evident, not tamper-proof.** Content digests detect accidental corruption; cryptographic signing and key management are not included in this preview.
- **No instructions to devices.** Everything in this repository is strictly read-only toward external equipment and originates or transports no device command.
- **No independent-maintenance claim.** Whether someone outside the original authors can maintain this has not been demonstrated.

## Licence & Governance

Apache License 2.0 — see [LICENSE](LICENSE) and [NOTICE](NOTICE).
Contribution and security guidelines: [AGENTS.md](AGENTS.md), [CONTRIBUTING.md](CONTRIBUTING.md), [SUPPORT.md](SUPPORT.md), [SECURITY.md](SECURITY.md) and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md).
