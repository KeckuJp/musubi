# Musubi 3D Studio

Open Studio from a checkout with Python 3.10 or later. The default local session starts with four simulated runs and removes its temporary directory when the server closes.

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --open-browser
```

The opening run compares a quadrotor with its clean baseline. At 4.2 s the replacement receiver switches altitude reference and the companion clock leads by 384 ms. At 9.4 s the simulated cage blocks a climb above 22 m. The rover example shows a sideways IMU mount. The catamaran example shows a 4.8 s loss of fixes and growing position uncertainty.

## Share a session with a coding agent

Start both processes with the same directory. The MCP process uses standard input and output for its client connection.

```sh
export MUSUBI_STUDIO_DIR="$PWD/.musubi-studio"
export PYTHONPATH=python
python3 -m musubi_bench.cli
# In the MCP client's launch configuration, use the same environment.
python3 -m musubi_mcp.server
```

Either process accepts an explicit `--studio-dir DIR`. Without a configured directory, the first stateful MCP tool initializes `.musubi-studio` under its checkout. Keep a shared directory outside version control when it contains local captures. It holds the current assembly in `rig.json`, its revision snapshots under `rigs/`, spatial replays under `runs/` and the selection and revision in `index.json`. Studio writers serialize changes and atomically replace each JSON file. The open event stream checks the index every 40 ms.

| MCP tool | What it does |
| --- | --- |
| `musubi_list_uxv_assets` | Lists shipped and local chassis and parts, full geometry, body axes and mount examples. |
| `musubi_compose_uxv` | Takes a name, chassis, JSON part list and optional cage settings and span in meters. Opens a rig inspection and reports rotor strikes, mount and wiring findings. |
| `musubi_scaffold_uxv_asset` | Creates an editable chassis or part manifest. |
| `musubi_check_uxv_asset` | Checks a manifest or inspects a saved rig. |
| `musubi_record_run` | Takes a title and JSON frame list. Evaluates recorded poses against the supplied or last composed rig and optional baseline. |
| `musubi_export_rig_config` | Exports FRD controller parameters, safe QGC diff patches (`px4_patch`, `ardupilot_patch`) or a FLU robot model. |
| `musubi_run_drc` | Runs the six deterministic UxV ERC/DRC checks (including GNSS sky-cone occlusion and compass magnetic keep-out) on the selected or composed rig. |
| `musubi_audit_fc_params` | Compares saved parameters against a selected rig and optionally records findings. |
| `musubi_analyze_flight_log` | Imports a local capture with optional rig binding and baseline comparison. |
| `musubi_inspect_run` | Returns the diagnosis, agent brief and verification command for a selected run or the active run. |

Body axes point forward, left and up. Local world axes point east, north and up. Positions use meters and mount angles use roll, pitch and yaw in degrees. A camera at pitch −30° looks downward. An IMU at yaw +90° points left.

Both the state and metadata endpoints return `asset_catalog`. Its `chassis_defs` and `part_defs` map slugs to manifests, including overrides under the session's `catalog/chassis` and `catalog/parts` directories. The rig uses its chassis's default span unless you supply `chassis_span_m`. [Build a UxV asset](build-a-uxv-asset.md) · [QGroundControl and Mission Planner workflow](qgc-workflow.md)

Every run carries a `comparison` with track labels, a delta label and a measurement basis. The two quadrotor samples use `sensor_cross_check` for the fused barometer and port GNSS versus the starboard receiver. The rover fixture uses `sim_ground_truth` for a prescribed physics path versus an estimator. The boat uses `command_vs_estimate` for a reconstructed track versus a dead-reckoned hold. Node fixes, static inspections and single-stream captures use `single_observation`. Paired captures on a bound rig identify both streams and their common coordinate basis. The brief describes each source and reports separation only for a two-track comparison.

**Copy Brief for Agent** includes the selected part or event, mount, binding, discrepancy and an executable check. Use the run ID from the brief for `RUN_ID` in the example. Run it from the checkout while the temporary session is open, or use a persistent directory. The check reads the saved verdict. To evaluate a correction, record the revised frames and verify their new run ID.

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --verify-run "$RUN_ID"
```

Exit status 0 means `NOMINAL`. Warnings, issues, missing adapters and unknown run IDs return 1.

## Inspect a capture

Drop a log, choose a built-in capture, or upload up to 32 MiB to the local server.

```sh
curl --data-binary @flight.tlog -H 'Content-Type: application/octet-stream' \
  -H 'X-Filename: flight.tlog' http://127.0.0.1:8765/api/v1/log-drop
```

The decoder reads timestamped MAVLink, DataFlash, ULog, supported NetCDF-3 profiles, and observation JSONL or CSV. After composition, imports bind to the current assembly. To explicitly select this behavior, send `X-Bind-Rig: 1` or JSON `bind_rig: true`. Use `false` for a standalone inspection. Studio projects positions relative to the first reference fix. Intermediate poses and course headings are display estimates. CRC failures, sequence gaps, clock jumps and logged dropouts appear as events. With no usable 3D position, Studio shows one stationary bench pose and provides a byte preview and adapter scaffold command. Pressure-only casts retain their pressure units.

MAVLink local NED positions can be paired with absolute local position targets from the same system. Fused MSL and raw GNSS observations can also be compared. DataFlash accepts POS, GPS and second-receiver fixes, or actual and desired CTUN climb with observed horizontal position. ULog accepts local position and trajectory setpoints, or global position and receiver fixes. Frame separation is measured during the shared time interval. The rig cage checks replayed positions and speeds. Battery, vibration and controller messages identify the affected mounted parts.

## Inspect an assembly and its next revision

The physical budget reports mass in grams, the center of gravity in body meters, lift margin, host port counts and estimated electrical load. Endurance assumes 80% usable battery energy. On each replay the Pre-Arm panel summarizes clearance, balance, ports, controller configuration and stream evidence. Any failed check gives `NO_GO`. A static inspection without failures gives `PROPS_OFF_CHECK_NEEDED`. A replay without failures gives `READY`. Check details identify pending evidence such as measured attitude.

Export the selected rig as an ArduPilot parameter file, a PX4 parameter file or ROS2 URDF. Controller coordinates are forward, right and down. A GNSS receiver mounted 52 mm left and 135 mm above the rig origin exports Y = −0.052 m and Z = −0.135 m. The exported horizontal fence uses the largest origin-centered circle inside the XY bounds. Limits that cannot be expressed as a positive home distance, such as a zero surface ceiling, appear in the export limitations. URDF keeps forward, left and up. It includes fixed part mounts and an assembly inertia estimate using uniform boxes. Exported files follow published coordinate conventions and make no claim of tested compatibility with any specific firmware or vehicle; verify parameters on the bench with propellers removed.

Drop a saved `.param` or `.params` file to audit the selected rig. The audit checks the controller board rotation, sensor offsets and cage settings. It identifies lever-arm errors above 30 mm and ceilings more than 0.5 m above the configured limit. A matching partial file leaves FC sync pending. Studio uses the board mount for board rotation and the navigation IMU mount for the IMU offset. With only an IMU mount, it also supplies the board rotation. The export profile uses `GPS_POS1_*` and `GPS_POS2_*`. The auditor also accepts `GPS1_POS_*` and `GPS2_POS_*` from newer firmware. Check the parameter names for the installed release. [ArduPilot parameter reference](https://ardupilot.org/copter/docs/parameters.html) · [PX4 parameter reference](https://docs.px4.io/main/en/advanced_config/parameter_reference)

Composition advances the rig revision and archives the assembly. Pin a field note to a replay time and optional part to include the observation in the agent brief. Select a comparison run or import with `baseline_run_id` to see changed mounts, wiring, mass distribution, verdict, peak separation and cage block counts. Without an explicit comparison, a revised assembly uses its parent rig history.

## Observe a local node

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --node /tmp/musubi-node.sock
# Or use a node listening on a local TCP port.
PYTHONPATH=python python3 -m musubi_bench.cli --node http://127.0.0.1:8766
```

Studio polls the node's read-only observations about four times per second. The first position stream supplies the live trajectory. On a restart, the new node instance gets a new run and local origin. A disconnected node holds its last pose with a silent signal. The live badge identifies observation mode. Guard evaluation in recorded runs is local to Studio.

## Local API

The default address is `http://127.0.0.1:8765/`. Use `--port 0` for an available port. A non-loopback bind requires `--allow-remote-bind`. If the frontend bundle is absent, the landing page links to the current state.

| Method and route | Result |
| --- | --- |
| `GET /api/v1/meta` | Studio version, connection status and asset catalog |
| `GET /api/v1/state` | Run list, active run, comparison and sample captures |
| `GET /api/v1/stream` | Immediate state, revisions and a heartbeat every two idle seconds |
| `POST /api/v1/runs/select` | Select a run ID and optional comparison ID |
| `POST /api/v1/log-drop` | Import bytes with a filename header, or JSON with filename and base64 content |
| `POST /api/v1/log-sample` | Import a built-in capture by its sample ID |
| `GET /api/v1/agent-brief` | Markdown, title, run ID and verification command, optionally filtered by part or event |
| `GET /api/v1/rig-export` | Export the active or specified `run_id`. Select `target=ardupilot`, `px4` or `ros2_urdf`. |
| `POST /api/v1/param-audit` | Supply `param_text` and optional `run_id`. Returns the recorded audit and Studio state. Use `record_run: false` for the audit alone. |
| `POST /api/v1/runs/note` | Append `text` to a `run_id`, optionally with `t_s` and `part_id`. Returns updated state and publishes a revision. |
