# Musubi MCP server

From a trusted Musubi checkout, install the Python package into a Python 3.10+ environment. The server uses only the standard library at runtime.

```sh
python3 -m venv .venv
.venv/bin/python3 -m pip install -e python/
# With uv, use: uv pip install --python .venv/bin/python3 -e python/
```

## Register the local server

Run the command for your client from the checkout. Using the environment's absolute Python path also works when the client starts in another directory.

```sh
codex mcp add musubi -- "$PWD/.venv/bin/python3" -m musubi_mcp.server --repo-root "$PWD"
claude mcp add --transport stdio musubi -- "$PWD/.venv/bin/python3" -m musubi_mcp.server --repo-root "$PWD"
```

For Cursor, put this entry in the project's `.cursor/mcp.json`, replacing both example paths.

```json
{
  "mcpServers": {
    "musubi": {
      "command": "/path/to/musubi/.venv/bin/python3",
      "args": ["-m", "musubi_mcp.server", "--repo-root", "/path/to/musubi"]
    }
  }
}
```

The installed `musubi-mcp` entry point accepts the same flag. Root selection uses `--repo-root`, then non-empty `MUSUBI_ROOT`, then the checkout containing the installation when `Cargo.toml` or `scripts/musubi_uxv_asset.py` is present, and finally the current working directory (`cwd`) for standalone wheel or `uvx` runs. Keep the checkout available when using its Rust conformance or scaffold helpers.

## Tools

| Tool | Inputs and result |
|---|---|
| `musubi_list_capabilities` | Lists Tier-1 adapters, profile formats, node and adapter kit paths. |
| `musubi_node_health` | Reads health from a running node. Supply a checkout-local `unix` socket (default `musubi-node.sock`), or a TCP `port` and optional loopback `host`. |
| `musubi_node_stats` | Reads counters from the same endpoint choices. |
| `musubi_bridge_ocean_csv` | Supply `csv` (up to 1 MiB UTF-8), `profile_id`, and `platform_id`. Choose `format` (`civil` or decoded `imc`), and declare `vertical_datum` if known. Returns a VerticalProfile envelope with a SHA-256 digest and its MARK status. |
| `musubi_scaffold_adapter` | Supply a lowercase `name`, optional `kind` (`rust` or `ocean-csv`) and `domain`. Creates a fresh directory at `adapters/<name>` or `target_dir` under `adapters/`. Returns paths and commands to run from the generated directory. |
| `musubi_check_adapter_surface` | Supply `path` to an adapter's `src/lib.rs` (up to 1 MiB). Reports lexical findings for unsafe code, actuation names and missing MARK/quarantine calls. Optional `run_conformance: true` runs the trusted checkout's built-in suite with `cargo test --manifest-path Cargo.toml --frozen -p musubi-conformance`. Its exit status is reported separately from the source scan. |
| `musubi_list_uxv_assets` | Returns the merged catalog, chassis and part definitions, coordinates, mount examples and contributor guide. |
| `musubi_scaffold_uxv_asset` | Creates one new JSON manifest. Supply `category` (chassis or part), `slug`, an optional chassis `domain` and optional checkout-relative `target_dir`. Returns its path. |
| `musubi_check_uxv_asset` | Reads a checkout-relative JSON `path`. Returns `passed` and findings for a manifest or a composed rig, including rotor strikes. |
| `musubi_compose_uxv` | Opens an inspection from `name`, catalog `chassis` and `parts_json`. Optional `chassis_span_m` accepts 0.05 to 100 meters. Supply `safety_cage_json` to customize the chassis defaults. |
| `musubi_record_run` | Evaluates `frames_json` with a `title`, optional `rig_json` and `baseline_run_id`. Each frame carries time in seconds and a reference pose in meters. Compared runs also carry a secondary pose. |
| `musubi_inspect_run` | Returns the rig budget, five Pre-Arm checks, comparison, field notes and brief. Supply an optional `run_id`. To append a builder observation, include `field_note` with optional `t_s` and `part_id`. |
| `musubi_export_rig_config` | Supply `target` (`ardupilot`, `px4`, `ardupilot_patch`, `px4_patch` or `ros2_urdf`) and optional `run_id`. Returns filename, frame convention and file content for the selected assembly. |
| `musubi_run_drc` | Runs the six deterministic UxV ERC/DRC checks (rotor and mount clearance, mass/CoG/thrust, UART/I2C/CAN port allocation, FLU↔FRD parameter sync, sensor/GNSS sky-cone occlusion, and compass magnetic keep-out) on the active run, a selected `run_id`, or a checkout-relative `rig_path`, with optional saved `param_text`. |
| `musubi_reconstruct_rig` | Reconstructs a 3D UxV rig directly from PX4 `.params`, ArduPilot `.param`, or embedded parameters in a `.ulg` / `.bin` / `.tlog` capture (`param_text` or checkout/Studio-relative `path`), runs the six-rule ERC/DRC and parameter audit, and optionally saves the run in Studio (`save_in_studio: true` by default). |
| `musubi_audit_fc_params` | Supply `param_text` and optional `run_id`. Returns the detected stack, checked count, coverage and findings. Set `record_run: true` (alias `record_in_studio`) to save the audit and publish its revision. |
| `musubi_analyze_flight_log` | Supply a relative capture `path` under the checkout or Studio directory (32 MiB maximum). The tool reads the checkout first. It saves the decoded replay against the current rig and returns its verdict, events and optional iteration diff. Use `bind_current_rig: false` for standalone inspection or `baseline_run_id` for comparison. |

Select a shared directory with `--studio-dir` or `MUSUBI_STUDIO_DIR`. Place local definitions in its `catalog/chassis` and `catalog/parts` subdirectories. By default, scaffolding writes to the package catalog in a full checkout or to the root catalog in a standalone checkout. [Build a UxV asset](build-a-uxv-asset.md) · [QGroundControl and Mission Planner workflow](qgc-workflow.md)

A recording defaults to `command_vs_estimate`, with a guarded estimate and a proposed trajectory. Use `comparison_mode` to declare `sensor_cross_check`, `sim_ground_truth` or `single_observation` where appropriate. The optional `reference_label`, `secondary_label` and `basis_note` identify the actual sources. Single observations have one label. The brief retains the declared basis.

Try “List the supported ocean formats”, “Read node stats on loopback port 7878”, or “Scaffold a subsurface Rust adapter named survey-probe and scan its source”.

## Scope

The MCP transport is local stdio using protocol version `2024-11-05`. Node access requires an already-running local service and exposes only health and stats. Device command transmission and arbitrary shell execution have no tool entry points. Unix socket directories must be owned by the launching user or root and disallow group and other writes. Use a trusted node endpoint and checkout, including its scripts, Rust dependencies and build configuration.

Scaffolding writes new files. The optional conformance run requires the pinned Rust toolchain and cached dependencies, and Cargo may write build outputs. The scan reads the selected source without compiling it. To exercise a generated adapter's own conformance tests, review its code and use the returned next-step command. A lexical scan can miss indirect behaviour. The profile digest supports change detection against a known digest. Origin authentication requires separate evidence.
