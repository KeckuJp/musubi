# Musubi

**Catch bad sensor mounts, CoG drift, and flight-log lies in 3D — before you spin props.** Built for UxV builders and coding agents (Claude Code / Codex).

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-2f81f7?style=flat-square)](LICENSE)
[![egress=0 read-only](https://img.shields.io/badge/egress%3D0-read--only-2ea043?style=flat-square)](#read-only-by-construction)
[![Zero-dep 3D Studio](https://img.shields.io/badge/3D%20Studio-zero--dep%20WebGL2-0e8a9e?style=flat-square)](docs/musubi-bench.md)
[![23-tool MCP](https://img.shields.io/badge/MCP-23%20tools-8957e5?style=flat-square)](docs/mcp-server.md)
[![Source preview](https://img.shields.io/badge/status-source%20preview-d29922?style=flat-square)](#what-this-preview-is-not)

### [▶ Try Live 3D Demo in Browser](https://keckujp.github.io/musubi/)

The browser demo runs the full Studio locally in your browser tab (`egress=0`, 0 bytes uploaded): drop your own QGC `.params` / ArduPilot `.param` or `.ulg` / `.bin` / `.tlog` (or click a built-in `.params` preset) to reconstruct your 3D rig, run 6-rule ERC/DRC, and export a safe QGC patch + 1-page bench sheet with zero install. Connecting a coding agent over MCP or running `musubi-node` runs locally below.

![Musubi 3D Studio: 6-rule automated Agent ERC/DRC with 3D Rev 2→3 ghosts and sky/keep-out volumes, QGC [REBOOT] safe-patch sign-off, 1-page physical bench caliper sheet, and 3D flight-log replay](docs/media/hero-studio-loop.gif)

<sub>Synthetic rigs and synthetic logs, recorded from the Studio in this repository. The before/after numbers come from scripted runs and illustrate the workflow; they are not a measured hardware fix.</sub>

**One `egress=0` pipeline — before and after flight:**
- **Before props spin (`python/musubi_bench` + 23-tool `musubi_mcp`)**: Drop an existing QGC `.params` / ArduPilot `.param` backup, ROS 2 `URDF` + STL/OBJ/glTF meshes, or `.ulg` / `.bin` / `.tlog` flight log across UAV, UGV, USV, or subsea ROV/UUV to reconstruct the 3D rig automatically (20 chassis + 95 parts built in), run deterministic **6-rule Headless `UxV ERC/DRC`** (clearance & UGV ground contact, mass/CoG/thrust + UUV buoyancy/depth & UGV static rollover, UART/CAN/bus conflicts + supply voltage/BEC/CAN-termination ERC, FLU↔FRD sync, GNSS sky-cone / 360° LiDAR / DVL occlusion, compass magnetic keep-out), verify closed-loop fault tolerance in the **4-domain headless SITL harness**, and hand a **safe differential QGC patch + 1-page caliper/wiring bench sheet** to a human for physical sign-off.
- **On the wire & in logs (`musubi-core` + `musubi-node` + `musubi_bridges` + [Compatibility Atlas](docs/compatibility-atlas.md))**: Ingest untrusted MAVLink (including ArduRover & ArduSub), NMEA-0183, Vector CAN `.dbc` / J1939 / NMEA 2000 / DroneCAN, Modbus RTU / binary UART frames, ROS 2, USBL acoustic JSONL, CSV/JSONL, Argo/OceanGliders, or 391 open-spec declarative text & binary protocol profiles strictly read-only (`egress=0`), synthesize text or binary/CAN profiles for unknown logs on the fly, triage field captures into ready-to-file Issue reports, turn missing or corrupted frames into explicit `MARK` provenance + content digests instead of silent drops, store-and-forward across DDIL link cuts, and replay them on the active 3D rig.

This is a **source preview**. See [What this preview is not](#what-this-preview-is-not) before you rely on anything here.

## 30-Second Quickstart

**Option A — Zero-clone launch with `uvx`** (Python 3.10+, zero external dependencies; see also [Prebuilt Linux / macOS / Windows binary & wheel quickstart](docs/alpha-release-quickstart.md)):

```sh
uvx --from "git+https://github.com/KeckuJp/musubi#subdirectory=python" musubi-studio --studio-dir /tmp/musubi-studio --port 8765 --open-browser
```

**Option B — From a local checkout** (Steps 1–3 need only Python 3.10+; step 4 uses the pinned Rust toolchain in `rust-toolchain.toml`):

**1. Launch the 3D Studio — or reconstruct a 3D rig straight from a `.params` / `.ulg` / `.bin` file.**

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --studio-dir /tmp/musubi-studio --port 8765 --open-browser
# Headless 3D reconstruction + 6-rule ERC/DRC gate (non-zero exit on error violations):
PYTHONPATH=python python3 -m musubi_bench.cli --studio-dir /tmp/musubi-studio --reconstruct path/to/backup.params --drc --json
```

**2. Hook up Claude Code or Codex over the 23-tool MCP server**, and watch each rig revision land in the open Studio.

```sh
# Claude Code
claude mcp add --transport stdio musubi --env PYTHONPATH="$PWD/python" -- python3 -m musubi_mcp.server --repo-root "$PWD" --studio-dir /tmp/musubi-studio

# Codex
codex mcp add musubi --env PYTHONPATH="$PWD/python" -- python3 -m musubi_mcp.server --repo-root "$PWD" --studio-dir /tmp/musubi-studio
```

Then ask your agent, for example:

> Compose a quadrotor in Musubi with a forward EO/IR pod and a nose sonar on a fifth UART. Inspect it, then fix every failing pre-arm check by moving or rewiring parts, and export the ArduPilot `.param` for the fixed rig.

**3. Add your own frame or sensor** — one JSON manifest, a 3D preview in the Studio, and a check you can run before opening a PR.

```sh
python3 scripts/musubi_uxv_asset.py init --category part --slug stereo_bar --target-dir /tmp/musubi-studio/catalog/parts
python3 scripts/musubi_uxv_asset.py check /tmp/musubi-studio/catalog/parts/stereo_bar.json
```

**4. Rust observation core and the DDIL store-and-forward node (`musubi-node`).** The first build takes a few minutes.

```sh
cargo test --workspace
cargo build -p musubi-node
PYTHONPATH=python python3 - <<'PYTHON'
from pathlib import Path
from tempfile import TemporaryDirectory
from musubi_py import MusubiNodeProcess

with TemporaryDirectory() as directory:
    with MusubiNodeProcess("target/debug/musubi-node", unix=Path(directory) / "node.sock") as node:
        print(node.health())
PYTHON

# Scaffold and test a read-only Rust observation adapter
python3 scripts/musubi_adapter_init.py --name demo-probe --out adapters/demo-probe
cargo test --manifest-path adapters/demo-probe/Cargo.toml
```

## What the Studio shows

| Agent ERC/DRC & Human Sign-Off | Flight Log 3D Replay | Custom VTOL Asset PR |
|---|---|---|
| [![A quadrotor rig in the Studio with 3D Rev 2→3 ghost vectors, GNSS sky cones, compass magnetic keep-out spheres, and 6/6 automated Agent ERC/DRC rules separated from Human Sign-Off](docs/media/studio-build-prearm.png)](docs/media/studio-build-prearm.png) | [![A synthetic flight log replayed on the same rig, with a Safety Guard block and the setpoint error drawn in 3D](docs/media/studio-flight-replay.png)](docs/media/studio-flight-replay.png) | [![A QuadPlane VTOL carrying a builder-authored stereo bar from a JSON manifest, with its build checks passing and bench checks pending](docs/media/studio-vtol-asset.png)](docs/media/studio-vtol-asset.png) |
| 6-rule headless ERC/DRC (clearance, CoG/thrust, bus ports, FLU↔FRD, sky-cone occlusion, compass keep-out) separated from QGC `[REBOOT]` diff & 1-page bench caliper sheet. | Drop a `.tlog` / `.bin` / `.ulg` and it replays on the active rig: command vs estimate, guard blocks, controller messages and pinned field notes. | Describe a chassis or sensor in one JSON file, preview it in 3D, validate it with `musubi_uxv_asset.py check`, and send it as a PR. |

## Core principles

Most integration middleware answers *"what is the value?"*. Musubi also answers **"how much of this can you rely on, and what happened to the rest?"**

- **A failure is an object, not an absence.** A malformed frame becomes an `INVALID` `MARK` with its source and reason; a missing field becomes `DEGRADED` (`field-missing:alt`, `field-missing:sigma`). Nothing is silently dropped, and only `musubi-core` derives `OK` vs `DEGRADED`.
- **Every result carries a content digest.** It is tamper-evident, not tamper-proof: it detects accidental corruption, and signing is not part of this preview.
- **Order is never invented.** Causally incomparable updates are marked `ORDER_UNKNOWN` instead of being sorted into a sequence nobody observed.
- **Frames are explicit, before flight.** The Studio models the rig in body FLU (`+X` forward, `+Y` left, `+Z` up), converts to FRD for ArduPilot / PX4 `.param` / `.params`, emits ROS 2 `URDF`, and runs the Pre-Arm checks before props go on. Verify every export on the bench with propellers removed.

<details>
<summary><b>Architecture & components</b> — 25 Rust crates and five zero-dependency Python packages</summary>

| Layer | Components | Role |
|---|---|---|
| **Core model & DDIL node** | `musubi-types`, `musubi-core`, `musubi-adapter-spi`, `musubi-conformance`, `musubi-node`, `python/musubi_py` | Common Object Model subset (`PlatformState`, `Track`, `PayloadFeed`, `Health`, `VerticalProfile`), `MARK` derivation, content digests, quarantine boundary, causal store-and-forward WAL daemon, and structural conformance checks. |
| **3D Studio & Coding-Agent MCP** | `python/musubi_bench`, `python/musubi_mcp`, `scripts/musubi_uxv_asset.py` | Single-screen WebGL2 3D UxV & Run Studio (20 chassis and 95 parts across Air UAV, Ground UGV, Surface USV, and Subsurface ROV/AUV, plus local/PR JSON catalog overlay), 1-drop `.params`/`.param`/log 3D rig reconstruction, ROS 2 URDF & STL/OBJ/glTF mesh import, 6-rule headless UxV ERC/DRC (clearance & UGV ground plane, mass/CoG/thrust + UUV buoyancy/depth & UGV rollover, bus ports + rail voltage/BEC/CAN-termination ERC, FLU↔FRD sync, GNSS sky-cone / 360° LiDAR / DVL FOV occlusion, compass magnetic keep-out) vs Human Sign-Off, 4-domain headless SITL closed-loop fault-injection verifier, field discovery triage generator, safe QGC `.params`/`.param` diff patches & 1-page bench caliper/wiring sheet, active-rig `.tlog`/`.bin`/`.ulg` replay, builder field notes, `Rev N → Rev N+1` 3D ghost diff, and 23 stdio MCP tools. |
| **Read-only live & file ingest** | `musubi-adapter-mavlink`, `musubi-adapter-usv-json`, `musubi-adapter-template`, `python/musubi_bridges`, `scripts/musubi_adapter_init.py` | Zero-egress MAVLink UDP, NMEA-0183, ROS 2 WebSocket and multi-mothership USBL replay bridges (`musubi-bridge`), Vector CAN `.dbc` / J1939 / DroneCAN / binary-frame decoder & sidecar indexer, 391-profile declarative Compatibility Atlas & unknown text/binary profile synthesizers, Rust telemetry adapters, and the Agent Adapter Kit generator. |
| **Recorded logs, ocean & northbound** | `musubi-recorded-readers`, `musubi-reference-readers`, `musubi-decoded-csv`, `musubi-jsonl-log`, `musubi-miniseed2`, `python/musubi_ocean`, `musubi-northbound`, `musubi-reference-fanout` | Offline TLOG (307 pinned MAVLink message IDs), DataFlash, ULog, Blackbox, CSV, JSONL, miniSEED2, Argo/OceanGliders NetCDF-3 codecs, and CoT/NVG projections. |
| **Synthetic packs & offline verification** | `musubi-civil-reference-pack`, `musubi-reference-*`, `musubi-integration-case`, `musubi-field-contracts`, `musubi-cable-sim`, `musubi-cable-ml-eval` | Deterministic seed-generated fixtures, scenario pipelines, offline report viewer (`musubi-reference-viewer`), and field contracts. |

</details>

<details>
<summary><b>Documentation map</b> — Studio, live ingest, recorded telemetry, saved inputs</summary>

| Task | Guides |
|---|---|
| Inspect rigs, controller params & flight logs in 3D | [Musubi 3D Studio](docs/musubi-bench.md) · [QGC & bench workflow](docs/qgc-workflow.md) · [Binary & wheel quickstart](docs/alpha-release-quickstart.md) · [Add a chassis or sensor](docs/build-a-uxv-asset.md) · [Musubi MCP server (23 tools)](docs/mcp-server.md) · [Compatibility Atlas](docs/compatibility-atlas.md) · [Domain physics & electrical ERC](docs/domain-physics-and-electrical-erc.md) · [URDF, CAD meshes & SITL loop](docs/cad-and-sitl-loop.md) · [Field discovery triage](docs/field-discovery-harness.md) |
| Connect read-only live streams or build an adapter | [Live ingest bridges](docs/live-bridges.md) · [Binary & CAN .dbc bridges](docs/binary-and-can-bridges.md) · [Build an adapter with AI](docs/build-an-adapter-with-ai.md) · [Node guide](crates/musubi-node/README.md) · [Ocean NetCDF mapping](docs/ocean-format-mapping.md) |
| Adapt & convert recorded telemetry | [Adapt a recorded input](docs/adapt-recorded-input.md) · [Offline components](docs/offline-components.md) · [Recorded observations](docs/recorded-observations.md) · [Position CSV](docs/adapt-position-csv.md) · [PX4 GPS CSV](docs/adapt-px4-position-csv.md) · [Recorded position CSV](docs/recorded-position-csv.md) · [Trajectory time](docs/recorded-trajectory.md) · [Boot counters](docs/migrate-recorded-counter.md) · [Pose text](docs/recorded-pose-text.md) · [Blackbox](docs/recorded-blackbox.md) · [Value/unit corrections](docs/recorded-value-corrections.md) |
| Compare saved inputs & check licences | [Saved declarations](docs/saved-inputs.md) · [Additional saved inputs](docs/additional-saved-inputs.md) · [Input windows](docs/saved-input-windows.md) · [Comparisons](docs/saved-input-comparisons.md) · [Reference viewer](docs/reference-viewer.md) · [Recorded-input dependencies](docs/recorded-dependencies.md) · [Dependency licences](docs/dependency-license-notices.md) |

</details>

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
