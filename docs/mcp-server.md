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

The server lists 33 tools.

| Tool | Inputs and result |
|---|---|
| `musubi_sim_export` | Supply optional `run_id`, checkout-relative `rig_path`, or inline `param_text`. Exports offline rigid-body and mechanism physics parameters, `MJCF` and `URDF` scene text, and read-only positive-feedback (`flip_on_takeoff`) screening without modifying controller gains. |
| `musubi_sim_present` | Supply `title` and `trace_json` (`musubi.sim_trace/1` JSON or NDJSON frames), plus optional `rig_json`, `run_id`, bounded `scene_sui` (`musubi.spatial_ui/1`, up to 64 KiB), `sim_engine`, and `save_in_studio` (`true` by default). Runs the Constitutional Physics Referee (finite numbers, `dt > 0`, quaternion norm, power conservation, saturation bounds) and optionally saves the replay in Studio (`HUMAN_REVIEW_REQUIRED`). ||
| `musubi_evaluate_system_drc` | Supply `system_json` and optional `transition_steps` (interior samples per consecutive pair). Joint angles are radians. A sampled clear result requires human review. |
| `musubi_evaluate_system_assembly` | Supply `assembly_json` and optional `events_json`, `state_json`, `evidence_json`. Returns the final snapshot, event receipts, compiled system, DRC, RNEA and evidence maturity. |
| `musubi_evaluate_inverse_dynamics` | Supply `system_json` and `duty_profile_json`, optionally `state_json` and `sim_samples_json`. Returns `rnea`, `mission_erc` and optional `external_simulation`. Offline, human review required. |
| `musubi_evaluate_hbom_swap` | Supply `system_json`, `hbom_json`, `instance_id`, `replacement_json` and `mission_json`. Returns advisory supply and physical differences, affected calibrations and qualification gaps. Local vault paths are unavailable over MCP. |
| `musubi_import_c2a_tlm` | Supply `text` containing CSV or a JSON field list for one telemetry payload with name, type, byte offset (offset), unit, scale and bias. Returns Atlas and binary profiles with synthetic self-test details. |
| `musubi_list_capabilities` | Lists Tier-1 adapters, profile formats, node and adapter kit paths, the declarative profile count and the atlas and synthesizer module paths. |
| `musubi_node_health` | Reads health from a running node. Supply a checkout-local `unix` socket (default `musubi-node.sock`), or a TCP `port` and optional loopback `host`. |
| `musubi_audit_embodied_evidence` | Read a local observation window using the node endpoint and optional `after` cursor, or supply `observations_json` as an array, JSON text or NDJSON. Optional `invalidations_json` entries contain `cell_id` and `invalidated_at_utc_ms`. Returns active coverage, history, spatial differences, keyframes, field resolutions, timing uncertainty and a `scene_sui` overlay for Studio. The clock offset visualizes the reported error bound. |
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
| `musubi_run_drc` | Runs the deterministic UxV ERC/DRC checks (rotor and mount clearance, mass/CoG/thrust, UART/I2C/CAN port allocation, FLU↔FRD parameter sync, sensor/GNSS sky-cone occlusion, and compass magnetic keep-out; set optional `include_8axis: true` to attach the universal 8-axis `DomainRegime` audit covering voltage sag, thermal/eclipse energy, structural/launch Grms, observability, link budget, and failsafe fit) on the active run, a selected `run_id`, or a checkout-relative `rig_path`, with optional saved `param_text`. |
| `musubi_reconstruct_rig` | Reconstructs a 3D UxV rig directly from PX4 `.params`, ArduPilot `.param`, or embedded parameters in a `.ulg` / `.bin` / `.tlog` capture (`param_text` or checkout/Studio-relative `path`), runs the six-rule ERC/DRC and parameter audit, and optionally saves the run in Studio (`save_in_studio: true` by default). |
| `musubi_audit_fc_params` | Supply `param_text` and optional `run_id`. Returns the detected stack, checked count, coverage and findings. Set `record_run: true` (alias `record_in_studio`) to save the audit and publish its revision. |
| `musubi_analyze_flight_log` | Supply a relative capture `path` under the checkout or Studio directory (32 MiB maximum). The tool reads the checkout first. It saves the decoded replay against the current rig and returns its verdict, events and optional iteration diff. Use `bind_current_rig: false` for standalone inspection or `baseline_run_id` for comparison. |
| `musubi_query_atlas` | Filters the [compatibility atlas](compatibility-atlas.md) by optional `domain`, `wire_family`, `evidence_tier` and free-text `query`, returning up to `limit` entries (1 to 1000, default 50) with counts by domain, tier and wire family. Add `sample_text` (up to 1 MiB of CSV, TSV, JSONL or NMEA 0183) and an optional `filename` to rank candidate profiles. When the best candidate scores 0.6 or more, the result includes its decoded observation batch with present, blank and non-finite fields and the batch MARK. Otherwise it points to `musubi_synthesize_profile`. |
| `musubi_synthesize_profile` | Supply `sample_text` (CSV, TSV, JSONL or `KEY=value` lines, up to 1 MiB, first 200 rows inspected) with an optional `name` and `domain`. Returns a draft declarative profile, recorded `PROFILE.json` and `MEANINGS.json` text, per-column inference and a five-check conformance self-test. Units come only from explicit tokens in column names. A column such as `ch1` stays untyped and is flagged for human unit confirmation. The draft is never saved or applied. |
| `musubi_triage_field_log` | Supply a checkout- or Studio-relative `path` (up to 32 MiB) or inline `sample_text` (up to 1 MiB) from a field capture, `.params`/`.param`, CAN dump or telemetry snippet. Detects unmapped IDs/fields, clock pathologies, framing/CRC errors, non-finite numbers and embedded physical DRC findings, and returns ready-to-file GitHub Issue Markdown (`issue_markdown`) with all individual owner fields defaulted to `未定`. `privacy_mode` defaults to `"internal"` (masks credentials/secrets while keeping diagnostic hex, IDs and values); set `"redacted"` for full zero-leak public OSS redaction. |
| `musubi_synthesize_binary_profile` | Supply exactly one of `dbc_text` (Vector `.dbc`), `c_struct_text` (C struct layout) or `spec_json` (`musubi.binary-frame-profile/1` layout), optional `sample_hex_frames_json`, `name`, `domain` and `endian`. Returns a read-only binary/CAN profile draft and a five-check binary conformance report; command-shaped or writable definitions are refused. |
| `musubi_import_urdf` | Supply `urdf_text` or a checkout-relative `.urdf`/`.xml` `path`, optional checkout-relative `mesh_root` (for STL, OBJ or glTF/GLB meshes), `chassis_override` and `save_in_studio`. Composes the kinematic chain in body FLU, runs the six-rule ERC/DRC, verifies URDF export round-trip consistency, and optionally saves the rig in Studio. |
| `musubi_run_sitl_check` | Runs the deterministic 5-domain (`air`, `ground`, `surface`, `subsurface`, `space`) headless SITL closed-loop trajectory, 6-DoF attitude/control-allocation screening (`physics_mode`: `"auto"`, `"rigid_body_6dof"`, or `"point_mass_legacy"`), and fault-injection verification harness (`egress=0`) on the active run, a selected `run_id`, a checkout-relative `rig_path` or inline `param_text`, with optional `duration_s`, `faults_json` and `seed`. Add `compare_run_id` or `compare_rig_path` to compare two rig revisions quantitatively (`IMPROVED`, `REGRESSED`, `UNCHANGED`) with explicit `physics_fidelity` and `model_assumptions`. |
| `musubi_render_snapshot` | Renders a deterministic pure-stdlib headless engineering PNG snapshot (`view`: `"quad_panel"`, `"iso"`, `"top"`, `"side"`, or `"trajectory_compare"`, configurable `width` and `height`, `egress=0`) of a Studio `run_id`, checkout-relative `rig_path`, or inline `param_text` (optionally running closed-loop SITL when `run_sitl: true`), showing 3D colored parts, CoG/buoyancy/sun vectors, FOV/keep-out overlays, and trajectory/attitude/energy waveforms. Optionally writes the PNG to a checkout-relative `out_path`. |
| `musubi_generate_iteration_report` | Generates a self-contained offline Before/After Human Review Iteration Report (`Rev N -> Rev N+1`, HTML with embedded base64 multi-angle & waveform PNG snapshots + Markdown + `HUMAN_REVIEW_REQUIRED` checklist with `agent_auto_pass_allowed: false` and individual owner fields set to `未定`) comparing two Studio runs (`before_run_id` vs `after_run_id`) or two checkout-relative rig/param files (`before_rig_path` vs `after_rig_path`), with explicit `physics_fidelity` and `model_assumptions` banners. Optionally writes the report bundle to checkout-relative `output_dir`. |

Select a shared directory with `--studio-dir` or `MUSUBI_STUDIO_DIR`. Place local definitions in its `catalog/chassis` and `catalog/parts` subdirectories. By default, scaffolding writes to the package catalog in a full checkout or to the root catalog in a standalone checkout. [Build a UxV asset](build-a-uxv-asset.md) · [QGroundControl and Mission Planner workflow](qgc-workflow.md)

A recording defaults to `command_vs_estimate`, with a guarded estimate and a proposed trajectory. Use `comparison_mode` to declare `sensor_cross_check`, `sim_ground_truth` or `single_observation` where appropriate. The optional `reference_label`, `secondary_label` and `basis_note` identify the actual sources. Single observations have one label. The brief retains the declared basis.

Try “List the supported ocean formats”, “Read node stats on loopback port 7878”, or “Scaffold a subsurface Rust adapter named survey-probe and scan its source”.

## Why `musubi-mcp` Instead of Ad-Hoc Agent Scripts

An agent can write a one-off script for one vehicle quickly. Problems usually appear later, when that vehicle is revised, re-flashed or flown over a lossy link. The checks below come from deterministic tool behaviour, not from model judgement. A person still approves every change.

| Hazard | Typical ad-hoc script | With `musubi-mcp` |
|---|---|---|
| Body frame | Copies FLU mount offsets into FRD parameters, or also applies the board rotation to the GNSS lever arm | `musubi_run_drc` and `musubi_audit_fc_params` derive `SENS_BOARD_ROT` and the FRD `EKF2_GPS_POS_*` lever arm from the 3D rig and report each mismatched axis |
| Forgotten lever arm | Keeps a saved `[0, 0, 0]` | Flags each axis more than 30 mm away from the rig value and notes a likely FLU vs FRD sign flip |
| Magnetic interference | Not checked | The compass keep-out rule measures each compass position to the nearest high-current part: an error under 100 mm and a warning under 125 mm |
| GNSS sky view | Not checked | The sky-cone rule casts a fixed ray bundle, warns on any occlusion and fails above 15 % |
| Applying parameters | Loads a full template table over calibration, RC mapping and tuned gains | `px4_patch` and `ardupilot_patch` write only changed keys and never write `CAL_*`, `RC*`, `MC_*`, `ATC_*` or `MOT_*`. Keys that need a reboot are marked `# [REBOOT REQUIRED]` |
| Missing values | Turns an empty reading into `0.0` or passes a sentinel through as a number | `musubi_bridge_ocean_csv` keeps an empty measurement absent and reports it in the profile MARK, for example `DEGRADED` with `missing:salinity_psu` |
| Network and vehicle | May fetch packages or talk to the vehicle | Local stdio only, with no network egress and no device command entry point |
| Approval | The agent declares success | Each Studio run carries a sign-off checklist with status `HUMAN_REVIEW_REQUIRED`. An agent cannot complete it |

A deterministic lab comparison used synthetic fixtures. In it, a hexacopter's flight controller was turned 180° in yaw, and an RTK receiver was added 62 mm from the battery. The saved backup had no GNSS lever arm.

In its first pass, this tool path flagged the keep-out violation and all three lever-arm axes, and its patch left calibration untouched. Three other approaches each left at least one error: a direct script, a full-table write, and a three-revision corpus of unconstrained agent glue. That corpus was written for the comparison to reproduce common failure patterns; it was not sampled from a model. None of the three approaches included a keep-out check.

For a one-shot or static 2×2 telemetry conversion, error-free direct scripts needed 2.4 to 3.6 times fewer lines than the Musubi path. A single fixed job therefore does not need it.

These are lab self-attested results, not field acceptance.

## Scope

The MCP transport is local stdio using protocol version `2024-11-05`. Node access requires an already-running local service and exposes only health and stats. Device command transmission and arbitrary shell execution have no tool entry points. Unix socket directories must be owned by the launching user or root and disallow group and other writes. Use a trusted node endpoint and checkout, including its scripts, Rust dependencies and build configuration.

Scaffolding writes new files. The optional conformance run requires the pinned Rust toolchain and cached dependencies, and Cargo may write build outputs. The scan reads the selected source without compiling it. To exercise a generated adapter's own conformance tests, review its code and use the returned next-step command. A lexical scan can miss indirect behaviour. The atlas reads profile packs from the installed package. It also reads checkout `scripts/*.py` file names and docstrings and `tests/**/*.py` text as plain text; it never imports or runs them. The profile digest supports change detection against a known digest. Origin authentication requires separate evidence.

### Inverse dynamics and cycle budgets

Pass each document as a JSON string. Declare gravity in `environment_fields`, including explicit zero for free fall.
The optional state accepts `q`, `dq`, `ddq` maps in radians or metres and their SI derivatives.
Omitting `q` selects the first configuration. Missing entries in supplied maps are zero.
Base motion uses `base_linear_accel_m_s2`, `base_angular_vel_rad_s` and `base_angular_accel_rad_s2`.
`tip_wrenches` maps link IDs to world-axis `force_xyz_n` and `torque_xyz_nm` applied at link origins.
The base wrench acts on the tree. Set `max_base_reaction_torque_nm` on the system for a norm limit.

Example duty profile for one orbit

```json
{"orbit_period_s":5400,"sunlight_fraction":0.62,"solar_power_w":90,
 "battery_wh":80,"max_dod":0.35,"base_power_w":18,"radiator_capacity_w":45,
 "loads":[{"power_w":430,"heat_w":310,"duty":0.04,"data_mbps":500}],
 "pass_duration_s":420,"downlink_mbps":150,"recorder_capacity_gb":16}
```

Use `cycle_s` for periodic work. The base load defaults to summed link power. Supply a separate base value when duty loads are already included in the links. Duty is uniform across eclipse. Recorder peak assumes all data arrive before one pass.
Saved comparison rows require increasing `t_s`, complete `q`, `dq`, `ddq`, `sim_joint_torques` maps and `sim_com_xyz_m` in the same frame. Prismatic efforts are in newtons. MATCH uses an absolute tolerance of 1e-6 for each SI residual. This comparison assumes a stationary base and no external loads. It does not launch a simulator or establish hardware qualification.

### Offline assembly replay

Build the starting snapshot in Python and pass `json.dumps(snapshot)` as `assembly_json`.
The snapshot records configuration order explicitly so sorting JSON keys preserves transitions.

```python
from musubi_bench.system_assembly import (
    client_target_cubesat, create_assembly, cross_morphology_archetypes,
)

snapshot = create_assembly({
    "host": cross_morphology_archetypes()["orbital_servicing_osam_sat"],
    "target": client_target_cubesat(),
}, root_member="host")
```

Pass this array as a JSON string in `events_json` to simulate capture.

```json
[{"operation":"dock","attachment_id":"port","parent_member":"host","parent_link":"left_gripper","child_member":"target","child_link":"cube","origin_xyz_m":[0.16,0,0.2],"origin_rpy_deg":[0,0,0],"latch_mode":"capture_grapple"}]
```

Reuse the returned `assembly` with `[{"operation":"separate","attachment_id":"port"}]` to detach.
The child link must be its tree root. The anchor selects the connected component.
Detached members stay in the snapshot. Each event records the previous generation and
affected sensor IDs. Consumers must enforce revocation locally. No device receives a command.
Use qualified IDs in `state_json`, for example `{"ddq":{"host::left_shoulder":1}}`.
The solver assumes rigid latches and prescribed base motion. Fluid and tether forces require explicit loads.

Nonempty evidence must identify the final `assembly_digest`. The tool derives schema, pose
and F2 checks and reads `analytical_budget` (true values for `mass`, `power`, `inertia`)
and the F3 comparison report in `external_simulation`. Automated screening ends at M4.
M5 and M6 record supplied `hardware_bench` (SHA-256 `report_digest`, timezone-aware
`timestamp`) and `field_trial.sealed_log_digest`. Their presence cannot authenticate a measurement.
Only a trusted Python host can provide a signature and authority verifier for acceptance,
legal review, export review and release GO. MCP has no such verifier and cannot grant M7 or M8.
