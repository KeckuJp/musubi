# AGENTS.md

Instructions for a coding agent working in this repository. Human contributor rules in [CONTRIBUTING.md](CONTRIBUTING.md) also apply. Encode enforceable rules in types, tests or CI checks rather than expanding prose.

## Commands

```sh
# Rust workspace & core boundary
cargo fmt --all --check
cargo build --workspace --all-targets --locked
cargo test --workspace
cargo clippy --workspace --all-targets
cargo deny --manifest-path crates/core/Cargo.toml check bans

# Python 3D Studio, 32-tool MCP server, bridges, Compatibility Atlas, node client & ocean codecs
PYTHONPATH=python python3 -m unittest discover -s tests/bench -v
PYTHONPATH=python python3 -m unittest discover -s python/musubi_mcp/tests -v
PYTHONPATH=python python3 -m unittest discover -s tests/bridges -v
PYTHONPATH=python python3 -m unittest discover -s python/musubi_ocean/tests -v
```

`cargo deny` is scoped to `crates/core/Cargo.toml` on purpose: running it at the workspace root does not scope per crate.

## Source preview 16 checks

- Keep the Tier-0 3D stage free of nominal floating DOM callouts (`safeRect >= 0.90` at `1440×900`), keep `ui/reflex_kernel.js <= 20,480` bytes and `ui/spatial_ui.js <= 8,192` bytes with zero `eval` or `new Function`, and strip prose from Tier-0 `Musubi SpatialUI` primitives (`TIER0_PROSE_STRIPPED`).
- Audit external `musubi.sim_trace/1` frames through the Constitutional Physics Referee (`byop_trace.py`), keep flip-on-takeoff positive-feedback checks strictly read-only (`NO_GO` without editing controller gains), and keep `advisory_notch_proposal` separate from `qgc_diff` behind human approval.
- Preserve fixed rigs at `internal_dof == 0`. Test attachment and separation, sampled occlusions and joint poses in Python and Node.js. Report MJCF/SDFormat import and export losses and distinguish F2 calculations from F3 trace comparisons.
- Keep spatial seals independent of raw quality, preserve P0–P3 recovery order, reject telecommands in the passive telemetry decoder, keep local vault inputs local, and cap automated evidence grades at M4.

## Invariants (Do not break)

- **Keep device ingest and Studio read-only.** The tap trait has no device write method, `python/musubi_bridges/` keeps command and sensor-data egress at zero ([bridge guide](docs/live-bridges.md#input-and-egress)), and neither `musubi_bench` nor `musubi_mcp` transmits commands to hardware.
- **Never drop an observation silently.** Malformed input yields an `INVALID` `MARK` with its source and reason; missing fields yield `DEGRADED` facts. Never return a silent `None`.
- **Derive `MARK` status only in `musubi-core`.** Adapters report quality facts as notes and call `musubi_core::derive_mark`; never construct `MarkStatus::Ok` or `MarkStatus::Degraded` or fire reserved `MARK` reasons (`OrderUnknown`, `Withheld`, `StaleRevocation`, `SelfAssertedTime`, `BufferSaturated`) inside an adapter.
- **Keep `musubi-core` free of network and async-runtime crates**, directly or transitively.
- **Never write `unsafe`.**
- **Never invent causal order.** Causally incomparable updates are marked `ORDER_UNKNOWN`.
- **Never put `;` in a reason code or provenance token.**
- **Never change a golden digest just to turn a test green.** Re-pin only when serialization intentionally changed, and explain why in the commit message.
- **Synthetic fixtures only.** Generate test data deterministically from seeds; never commit recorded captures with scrubbed identifiers.

## Claims boundary

Never claim in code, UI text, docs or commit messages that:
- content digests are tamper-proof (they are tamper-evident without signatures);
- anything here is compatible with, tested against, or certified for a specific product, firmware or device;
- synthetic fixtures came from real deployments, or that anything here is field- or production-tested.

## Subsystems & guides

- **3D Studio & UxV asset catalog (`python/musubi_bench/`, `scripts/musubi_uxv_asset.py`)**: Keep the browser UI single-screen, self-hosted (zero external CDN fetches) and demand-driven (`0%` idle rendering when paused). Body coordinates use FLU (`+X` forward, `+Y` left, `+Z` up); ArduPilot/PX4 exports convert lever arms and board rotations into FRD (`+X` forward, `+Y` right, `+Z` down). Follow [Musubi 3D Studio](docs/musubi-bench.md) and [Add a chassis or sensor](docs/build-a-uxv-asset.md).
- **MCP server (`python/musubi_mcp/`)**: Thirty-two stdio tools using only the Python standard library ([guide](docs/mcp-server.md)). Keep node queries read-only and enforce symlink-refusing, root-anchored file access.
- **Node, ocean profiles & adapters**: Exercise `musubi-node` with platform observations, `VerticalProfile` (`0x04`), 168-byte summaries, `--node-id`, `--no-relay` / `hops` / `max_hops`, WAL recovery, and missing-`sigma_m` `DEGRADED` (`field-missing:sigma`). Follow [Build an adapter with AI](docs/build-an-adapter-with-ai.md) for new adapters.
- **Recorded inputs & northbound exports**: Retain valid prefixes before truncated log tails, account for ArduPilot `FILE` records, preserve observation and receipt clocks in CoT/NVG, keep undeclared domains `Unknown` (`a-u-X`), and emit `hae="9999999.0"` with `m:alt_m` and `m:alt_ref="MSL-assumed"` for uncorrected MSL altitude.
