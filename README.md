<p align="center">
  <img src="docs/media/musubi-banner.png" width="100%" alt="Musubi — 5-Domain 3D UxV & Spacecraft Studio, 8-Axis Physics/Electrical DRC, 6-DoF SITL & Read-Only Telemetry Kernel">
</p>

<p align="center">
  <b>Drop <code>.params</code>, <code>URDF</code>, or raw logs — catch 3D physical, electrical, 6-DoF attitude &amp; telemetry bugs before hardware spins.</b><br>
  <sub>Built for UAV · UGV · USV · Subsea ROV/AUV · 6U LEO CubeSat builders and coding agents (Claude Code / Codex). Zero cloud upload (<code>egress=0</code>).</sub>
</p>

<p align="center">
  <a href="https://keckujp.github.io/musubi/"><img src="https://img.shields.io/badge/%E2%96%B6_Live_3D_Studio-0_Install-10b981?style=flat-square" alt="Launch Live 3D Studio"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-2f81f7?style=flat-square" alt="License: Apache-2.0"></a>
  <a href="#read-only--preview-scope"><img src="https://img.shields.io/badge/egress%3D0-read--only-2ea043?style=flat-square" alt="egress=0 read-only"></a>
  <a href="docs/mcp-server.md"><img src="https://img.shields.io/badge/MCP-32%20tools-8957e5?style=flat-square" alt="32-tool MCP"></a>
  <a href="docs/compatibility-atlas.md"><img src="https://img.shields.io/badge/atlas-393%20protocols-0e8a9e?style=flat-square" alt="393 protocols"></a>
</p>

<p align="center">
  <a href="https://keckujp.github.io/musubi/">
    <img src="docs/media/hero-studio-loop.gif" width="760" alt="Musubi 3D Studio smoothly orbiting 6U LEO CubeSat, Subsea ROV, Ground UGV 360-degree LiDAR, QuadPlane VTOL, and Dual-RTK Catamaran USV">
  </a><br>
  <sub>Synthetic 5-domain rigs &amp; logs rendered in Musubi Studio (<code>egress=0</code>). <a href="https://keckujp.github.io/musubi/"><b>Try the interactive WebGL2 Studio in your browser →</b></a></sub>
</p>

| Layer | What runs locally (`egress=0`) |
|---|---|
| **1-Drop 3D Rig & CAD** | Reconstruct from QGC `.params`, ArduPilot `.param`, `.ulg`/`.bin`/`.tlog`, or ROS 2 `URDF` + `STL`/`OBJ`/`glTF` across **24 chassis & 121 parts** (`UAV` · `UGV` · `USV` · `UUV` · **`Space 6U CubeSat`**). |
| **8-Axis DRC & 6-DoF SITL** | **8-axis / 6-rule ERC/DRC** (CoG/inertia, **6-DoF attitude PID & mixer saturation**, **RW/MTQ desaturation & eclipse DOD**, **UUV buoyancy/depth**, **360° LiDAR / sky / star-tracker baffle**, mag keep-out) + pluggable `DomainRegime` SPI. |
| **Agent Visual Closed-Loop** | Agents simulate 6-DoF runs, capture **4-panel 3D/waveform PNG snapshots** (`musubi_render_snapshot`), tune rigs/gains, and emit **offline CSP-locked Before/After HTML reports** for human sign-off (`agent_auto_pass_allowed: false`). |
| **393 Protocols & 32-Tool MCP** | Read-only MAVLink, NMEA-0183, **Vector CAN `.dbc` / J1939 / DroneCAN**, **CCSDS / OMM orbital telemetry**, ROS 2, NetCDF, AI profile synthesizer, DDIL WAL daemon (`musubi-node`), and 32 stdio MCP tools. |

| 8-Axis Physics & 360° LiDAR DRC | Agent 6-DoF Visual Closed-Loop (`Before → After`) |
|---|---|
| [![4WD UGV Rover with 360-degree LiDAR occlusion ring and automated ERC/DRC vs Human Sign-Off](docs/media/studio-build-prearm.png)](docs/media/studio-build-prearm.png) | [![Agent 6-DoF Visual Closed-Loop Before and After diagnostic snapshots and Human Review report](docs/media/studio-visual-loop.png)](docs/media/studio-visual-loop.png) |
| Automated 8-axis / 6-rule ERC/DRC separated from human sign-off. | Agents simulate, snapshot, fix 6-DoF rigs/PIDs & emit human review reports. |
| **3D Flight-Log & Telemetry Replay** | **145-Asset 5-Domain Catalog (`UAV`–`Space`)** |
| [![3D flight-log trajectory replay with Safety Cage and Guard Block](docs/media/studio-flight-replay.png)](docs/media/studio-flight-replay.png) | [![6U LEO CubeSat with 145-asset 5-domain Catalog Explorer open on Space](docs/media/studio-vtol-asset.png)](docs/media/studio-vtol-asset.png) |
| Replay `.ulg`/`.bin`/`.tlog` against the active 3D rig. | 24 chassis + 121 parts across Air, Ground, Sea, Subsea & Space. |

## Source preview 16 · Calm Zero-Text Living Twin, BYOP Co-Simulation and Compositional Physical-AI Kernel

Can a rover reach a sample without blocking its camera or tipping over — and can you spot attitude vibration, positive-feedback motor reversal, or stopping-distance overrun on a calm 3D stage before hardware spins? Start with a chassis, poke or simulate the rig in WebGL2 Studio, or stream a coding-agent physics trace (`egress=0`). The examples use synthetic inputs.

- **Calm Zero-Text 3D Stage & bounded `SpatialUI`.** The Tier-0 viewport reserves over 90% of a `1440×900` frame for the 3D scene with zero floating DOM callout labels in nominal state; parameter tables, DRC rules, bench sheets and `Human Sign-Off` live in an on-demand Tier-2 Audit Drawer. [Musubi SpatialUI](python/musubi_bench/spatial_ui.py) (`musubi.spatial_ui/1`) streams twelve bounded 3D diagnostic primitives (ghost poses, force/torque arrows, vibration rings, ZMP support membranes, stopping cones, EMI tori, FOV frustums, heat links and separation traces) with proximity wake and zero prose on the 3D stage.
- **Featherlight browser reflex & BYOP coding-agent co-simulation.** A `<20 KiB` zero-build WebWorker reflex kernel (`ui/reflex_kernel.js`) provides instant 60 fps 3D `PokeHandle` disturbance response and four-layer attitude vibration separation (command vs gyro vs actuator notch proposal vs sensor-mount flutter) in the browser, while [`musubi_sim_export` and `musubi_sim_present`](docs/simulate-with-coding-agent.md) let coding agents run external physics (Python, MuJoCo `MJCF` via [`mjcf_export.py`](python/musubi_bench/mjcf_export.py), or custom integrators) and present traces audited by the [Constitutional Physics Referee](python/musubi_bench/byop_trace.py) and [Shadow Sim-to-Real twin](python/musubi_bench/shadow_twin.py). Flip-on-takeoff positive-feedback checks remain strictly read-only (`NO_GO` + 3D flip ghost, zero gain edits).
- **Compose a body.** [Mechanism graphs](python/musubi_bench/mechanism_graph.py) represent fixed rigs in all five domains with `internal_dof == 0`. In `musubi.system/1`, describe four independent aspects of a rig — mechanism, environment, actuation and sensing. Six operators cover joint effort, rolling and intermittent contact, fluid reaction, mass expulsion and internal momentum. [SystemAssembly](python/musubi_bench/system_assembly.py) records attachment and separation in `musubi.assembly/1`. Try a wheeled manipulator, a legged wheeled humanoid, a dual-arm ROV, a 6U satellite with folding panels or a dual-arm orbital servicer.
- **Inspect motion.** Ray casts flag an arm crossing a camera view or a panel blocking a star tracker. [Dynamics](python/musubi_bench/multibody_dynamics.py) exposes tree RNEA inverse dynamics and dynamic ZMP margins (F2), exports [loss-transparent MJCF](python/musubi_bench/mjcf_export.py) and reports MJCF/SDFormat import losses, and compares external simulator traces (F3). [Parity tests](tests/bench/test_phase17_dynamics_and_studio.py) compare selected Node.js and Python values to ten decimal places.
- **Trace an observation & check a part swap.** SHA-256 binds an `EmbodiedObservation` to its spatial and timing context across four WAL priority lanes (P0–P3), while the [passive CCSDS 133.0-B-2 decoder](python/musubi_bridges/space_ccsds_c2a.py) accepts saved telemetry, rejects telecommands and imports C2A telemetry definitions. [Open HBOM](python/musubi_bench/open_hbom.py) joins physical and supply-chain graphs by `instance_id` for CycloneDX 1.6 / SPDX 3.0.1 screening against a local BYO-Vault (`advisory_only: true`, `legal_determination: false`). The [32 MCP tools](docs/mcp-server.md) support local inspection, and automated screening stops at M4 on the [eight-stage ladder](python/musubi_bench/maturity_ladder.py).

## 30-Second Quickstart

Requires Python 3.10+ (zero third-party dependencies). Prebuilt `musubi-node` binaries for Linux, macOS & Windows: **[Release Quickstart →](docs/alpha-release-quickstart.md)**

```sh
# 1. Launch 3D Studio with zero clone (uvx)
uvx --from "git+https://github.com/KeckuJp/musubi#subdirectory=python" \
  musubi-studio --studio-dir /tmp/musubi-studio --open-browser

# 2. Headless 8-axis DRC, 6-DoF SITL snapshot, or Before/After Human Review HTML report
PYTHONPATH=python python3 -m musubi_bench.cli --reconstruct backup.params --drc --include-8axis
PYTHONPATH=python python3 -m musubi_bench.cli --sitl rev1.json --physics-mode rigid_body_6dof --snapshot rev1.png
PYTHONPATH=python python3 -m musubi_bench.cli --iteration-report rev1.json rev2.json --out-dir /tmp/musubi-review

# 3. Connect Claude Code or Codex to the 32-tool stdio MCP server
claude mcp add --transport stdio musubi --env PYTHONPATH="$PWD/python" -- \
  python3 -m musubi_mcp.server --repo-root "$PWD" --studio-dir /tmp/musubi-studio
```

<details>
<summary><b>Architecture (25 Rust crates + 5 zero-dependency Python packages)</b></summary>

| Component | Role |
|---|---|
| `musubi-types`, `musubi-core`, `musubi-conformance`, `musubi-node`, `musubi_py` | Common Object Model (`PlatformState`, `Track`, `PayloadFeed`, `Health`, `VerticalProfile`), `MARK` provenance (`INVALID` / `DEGRADED` / `ORDER_UNKNOWN`, zero silent drops), content digests, and DDIL store-and-forward WAL daemon. |
| `python/musubi_bench`, `python/musubi_mcp`, `scripts/musubi_uxv_asset.py` | Single-screen Calm Zero-Text WebGL2 3D Studio, `<20 KiB` browser reflex kernel, bounded `Musubi SpatialUI` & BYOP `Constitutional Physics Referee`, 145-asset 5-domain catalog, pluggable `DomainRegime` SPI, `.params`/log/URDF/MJCF/CAD import & export, 8-axis / 6-rule DRC, 6-DoF rigid-body & orbital SITL screening, pure-stdlib PNG snapshot & HTML iteration report engines, and 32 stdio MCP tools. |
| `musubi-adapter-*`, `python/musubi_bridges`, `python/musubi_ocean` | Zero-egress MAVLink, NMEA-0183, ROS 2, USBL, Vector CAN `.dbc`, CCSDS/OMM & binary-frame bridges, 5-domain detached NDJSON sidecars, 393-profile Compatibility Atlas, unknown-log synthesizers, Argo/OceanGliders NetCDF-3 codecs, and CoT/NVG projections. |

</details>

<details>
<summary><b>Documentation Map</b></summary>

- **3D Studio & Agent Visual Loop**: [Musubi 3D Studio](docs/musubi-bench.md) · [Simulate with a Coding Agent](docs/simulate-with-coding-agent.md) · [Domain Abstraction Shuttle & 8-Axis SPI](docs/domain-abstraction-shuttle.md) · [QGC & Bench Workflow](docs/qgc-workflow.md) · [Domain Physics & Electrical ERC](docs/domain-physics-and-electrical-erc.md) · [URDF, CAD Meshes & SITL Loop](docs/cad-and-sitl-loop.md) · [Field Discovery Triage](docs/field-discovery-harness.md) · [32-Tool MCP Server](docs/mcp-server.md) · [Add a UxV Asset](docs/build-a-uxv-asset.md) · [Alpha Binary & Wheel Quickstart](docs/alpha-release-quickstart.md)
- **Protocols, Bridges & Core**: [Compatibility Atlas](docs/compatibility-atlas.md) · [Binary & CAN `.dbc` Bridges](docs/binary-and-can-bridges.md) · [Live Bridges](docs/live-bridges.md) · [Build an Adapter with AI](docs/build-an-adapter-with-ai.md) · [Node Guide](crates/musubi-node/README.md) · [Ocean NetCDF Mapping](docs/ocean-format-mapping.md) · [Recorded Telemetry](docs/recorded-observations.md) · [Saved Inputs](docs/saved-inputs.md) · [Dependency Licences](docs/dependency-license-notices.md)

</details>

## Read-Only & Preview Scope

- **Read-only by construction (`egress=0`)**: Adapter tap traits have no transmit or command methods (`musubi-conformance`), `musubi-core` has zero network/async crates (`cargo deny`) and forbids `unsafe` workspace-wide, and Studio/MCP/bridges send zero commands to hardware.
- **Screening & preview scope — no compatibility claim**: Rigid-body 6-DoF and orbital checks carry explicit `physics_fidelity` and `model_assumptions` provenance (excluding CFD wake, aero stall, and flexible modes) and never authorize flight or orbital operations. No binary is tracked in git, and no compatibility, certification, or fitness to operate is claimed for any vehicle, spacecraft, firmware, or device.
- **Synthetic fixtures & tamper-evident digests**: All bundled fixtures are deterministically seed-generated (`crates/civil-reference-pack/src/synth.rs`). Content digests detect accidental corruption; cryptographic signing is not included.

Apache License 2.0 — [LICENSE](LICENSE) · [NOTICE](NOTICE) · [AGENTS.md](AGENTS.md) · [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [SUPPORT.md](SUPPORT.md) · [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)
