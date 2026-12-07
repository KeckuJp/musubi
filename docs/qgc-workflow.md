# QGroundControl and Mission Planner workflow

Musubi Studio prepares parameter files, design-rule reports and a printable bench sheet from the rig you assembled. It never talks to the flight controller. QGroundControl (QGC) or Mission Planner stays the only program that writes parameters or reboots the vehicle, and a person approves every write. The observation path is receive-only (`egress=0`): Musubi sends no `PARAM_SET`, `COMMAND_LONG` or mission items and opens no outbound UDP or serial writer.

Every command runs from the repository root with Python 3.10 or later. `--studio-dir DIR` (or `MUSUBI_STUDIO_DIR`) selects a shared Studio session; without it the commands use the four bundled simulated runs.

## 1. Load a safe diff patch

The safe patch contains only parameters derived from the rig: board rotation, IMU, GNSS, optical-flow and rangefinder lever arms in the FRD body frame, geofence limits, and serial port settings for peripherals wired to the flight controller. It never contains calibration (`CAL_*`, `COMPASS_OFS*`, `INS_ACCOFFS*`, `INS_GYROFFS*`), RC mapping (`RC*`) or tuned gains (`MC_*`, `ATC_*`, `MOT_*`). Airframe selection (`SYS_AUTOSTART`, `FRAME_CLASS`, `Q_ENABLE`) appears only when a saved backup or the previous rig revision shows a different value. Choose the airframe itself in the QGC Airframe page.

```sh
PYTHONPATH=python python3 - <<'PY'
from musubi_bench.fc_params import export_qgc_patch
from musubi_bench.studio_samples import sample_rig
rig = sample_rig(1)
print(export_qgc_patch(rig, "px4")["content"])                      # minimal rig-derived subset
print(export_qgc_patch(rig, "ardupilot", prev_rig=rig)["content"])  # Rev N -> Rev N+1: changed keys only
PY
```

The MCP tool `musubi_export_rig_config` accepts `target` values `px4_patch` and `ardupilot_patch`, and every Studio run carries the same files in `run.qgc_diff.stacks`. With `baseline_param_text` set to a saved backup, `export_qgc_patch` writes only the keys whose rig-derived value differs from that backup.

- **PX4 (`*-qgc-diff.params`)**: tab-separated `1 1 NAME VALUE TYPE` rows. Type `6` marks integer enum and port keys and type `9` marks floats. In QGC open *Vehicle Setup -> Parameters -> Tools -> Load from file*.
- **ArduPilot (`*-mp-diff.param`)**: `NAME,VALUE` rows. In Mission Planner open *Config -> Full Parameter List -> Load from file*, review the highlighted rows, then write them. QGC loads the same file from its Parameters page.

Menu names can differ between QGC and Mission Planner releases; look for the parameter file load action if a path above does not match.

Each changed key appears in a `# [DIFF] NAME: OLD -> NEW` comment. A `# [REBOOT REQUIRED] NAME` comment marks keys the controller applies only after a reboot: board orientation, `SYS_AUTOSTART`, `GPS_1_CONFIG`, `GPS_2_CONFIG`, `SERIALn_PROTOCOL`, `FRAME_CLASS`, `Q_ENABLE`, `EKF2_GPS_CTRL` and the CAN driver keys. After QGC uploads such a file, reboot the controller from QGC and reload the parameters before the next check.

Serial allocation maps the first two GNSS receivers on the flight controller to `GPS1` and `GPS2` (PX4 `GPS_1_CONFIG=201`, `SER_GPS1_BAUD=115200`; ArduPilot `SERIAL3_PROTOCOL=5`, `SERIAL3_BAUD=115`, `GPS1_TYPE=1`, then `SERIAL4` and `GPS2_TYPE` for the second). UART rangefinders and flow sensors on `TELEM1` or `TELEM2` get ArduPilot `SERIALn_PROTOCOL=9`; PX4 selects those drivers by driver-specific keys, so set them in QGC. `TELEM3` and `TELEM4` are allocated and checked for conflicts but get no parameters, because their serial numbering differs between boards. The `SERIAL1`..`SERIAL4` numbers follow the common ArduPilot layout; check them against your board's port map before loading. GNSS instances follow the GPS port order, so `GPS_n_CONFIG`, `GPSn_TYPE` and the n-th GNSS lever arm always name the same receiver; a receiver on a `TELEM` port gets no GNSS keys. GNSS types (`GPS1_TYPE`, `GPS2_TYPE`) in the ArduPilot patch come only from receivers wired to the flight controller. Name a port in the binding (`serial://gps1?baud=230400`, `uart://telem2`) to pin it. Two parts on the same host with the same URI, the same I2C address (`i2c://0x1e`) or the same named serial port, or more devices than the host's connectors, are reported in `qgc_diff.port_conflicts` and left out of the patch.

## 2. Audit a full parameter backup

Save the complete parameter list from QGC (*Parameters -> Tools -> Save to file*) or Mission Planner and compare it with the rig. Full dumps may contain comments, rows for other components (only component 1 is read), integer, decimal and scientific-notation values, and hundreds of unrelated keys. Empty input, NaN or infinity, malformed rows, conflicting duplicate keys and files that mix PX4 and ArduPilot keys are refused.

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --drc --params vehicle.params
PYTHONPATH=python python3 -m musubi_bench.cli --drc --json --run-id <RUN_ID> --params vehicle.params
```

The audit checks every rig-derived key present in the backup: board rotation (`SENS_BOARD_ROT`, `AHRS_ORIENTATION`), lever arms with FLU vs FRD sign-flip diagnosis, and geofence (`GF_*`, `FENCE_*`). It also reports drift outside the export: a PX4 `SYS_AUTOSTART` outside the chassis range (quadrotor 4000..4999, hexacopter 6000..6999, fixed wing 2100..2999, VTOL 13000..13999, rover 50000..50999, boat 51000..51999, underwater 60000..60999), ArduPilot `FRAME_CLASS` and `Q_ENABLE`, GNSS port keys that disagree with the wiring (`GPS_n_CONFIG`, `SERIALn_PROTOCOL`, `GPSn_TYPE`) and `EKF2_GPS_CTRL=0` while GNSS is mounted. Each finding carries `reboot_required`. Range and fusion findings set `expected` to `null` and give the allowed range in `expected_range` or in `detail`.

Dropping a `.param` or `.params` file on Studio records the same audit as a run. Agents use the MCP tools `musubi_audit_fc_params` and `musubi_run_drc` with `param_text`.

## 3. Observe next to QGC without taking the link

Keep QGC as the primary ground station on USB, a SiK telemetry radio or UDP 14550. In QGC open *Application Settings -> MAVLink*, enable *MAVLink Forwarding* and set the host to `127.0.0.1:14445`. QGC then copies the traffic it receives to that local port while it keeps sole control of the vehicle link.

```sh
cargo build -p musubi-node --locked
target/debug/musubi-node --unix /tmp/musubi-node.sock
```

```sh
PYTHONPATH=python python3 -m musubi_bridges.cli mavlink-udp --qgc-forwarding --node-unix /tmp/musubi-node.sock
PYTHONPATH=python python3 -m musubi_bench.cli --node /tmp/musubi-node.sock
```

`--qgc-forwarding` binds the receive-only socket to `127.0.0.1:14445` unless `--bind` names another address. The bridge prints `egress_packets_sent=0` when it stops. Studio reads the node journal and shows the vehicle pose; it cannot arm, change modes or write parameters. `run.qgc_diff.forwarding_guide` repeats these steps for the UI and agents.

## 4. Bench checks with propellers removed

Remove every propeller before powering the vehicle on the bench.

```sh
PYTHONPATH=python python3 -m musubi_bench.cli --drc
PYTHONPATH=python python3 -m musubi_bench.cli --bench-sheet --format html --out bench-sheet.html
```

`--drc` runs six deterministic rules in a fixed order: rotor and mount clearance, mass, CoG and hover thrust margin, port and address allocation, FLU to FRD transform and parameter completeness, GNSS sky cone and sensor field-of-view occlusion, and the compass keep-out from batteries and other high-current parts (fail below 100 mm, warn below 125 mm). It exits 0 when no rule fails. `--bench-sheet` prints a one-page sheet (`md`, `html` or `json`) with caliper offsets from the flight controller center in FLU millimetres, the wiring matrix with the matching QGC parameters, the target CoG and the props-off checks.

With the vehicle level and QGC showing attitude:

1. Raise the nose about 15 degrees. Pitch must read positive.
2. Lower the right side about 15 degrees. Roll must read positive.
3. Point the nose north, then rotate 90 degrees clockwise to east. The NED heading goes from 0 to +90 degrees (ENU yaw from +90 to 0) and the QGC compass and GNSS heading agree.
4. Measure each part with calipers against the sheet (+/- 5 mm) and check harness slack, connector locks, the anti-vibration pad and the compass keep-out.

The Studio sign-off checklist (`run.human_signoff_checklist`) always reports `HUMAN_REVIEW_REQUIRED` with `agent_auto_pass_allowed: false`. Agents may fix DRC findings, but only a person ticks the placement, parameter, reboot and bench items.
