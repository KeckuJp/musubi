# Domain physics DRC and electrical ERC

The headless UxV DRC (`python/musubi_bench/drc.py`, mirrored in the browser by `runDrc` in
`python/musubi_bench/ui/client_reconstruct.js`) still reports exactly six rules in the same order, under the
`musubi.uxv.drc/1` schema. The checks below add violation codes and metrics inside two existing rules:

- `mass_cog_thrust` adds domain physics.
- `bus_port_conflict` adds electrical checks.

Like every DRC finding, these are advisory evidence for a person. They do not replace a bench check, a wet test or a
wiring inspection.

For the checks on this page, the Python reference and the browser copy return the same violations, rules, summary
and overlays for the same rig. `tests/bench/test_phase11_physics_and_electrical_erc.py` checks this by running Node.

The `frame_param_completeness` rule is outside that guarantee. Each side has a few lever-arm and mount-range codes the
other lacks, and the existing parity test filters them.

## Inputs

The checks read the normalized rig, the catalog and a few optional fields.

| Field | Where | Used by |
|---|---|---|
| `buoyancy_center_xyz_m` | rig, or chassis definition | Center of buoyancy override |
| `net_buoyancy_n`, `displaced_volume_l` | rig | Submerged trim |
| `target_depth_m` | rig | Depth rating; otherwise the safety-cage floor is used |
| `max_depth_m` | mounted part, or part definition | Depth rating |
| `enclosure` (`"pressure_housing"`) | mounted part | Lets an open-air sensor dive |
| `supply_voltage_v`, `voltage_range_v` | mounted part (`voltage_range_v` also on the part definition) | Supply voltage |
| `nominal_voltage_v` | mounted part, or part definition | Battery pack voltage |
| `bec_limit_a` | flight-controller part, or its definition | BEC current limit (default 3 A) |
| `can_terminated` (`false`) | rig, or the CAN host part | CAN termination |

`normalize_rig` and the catalog manifest schema do not accept these fields yet. Today the DRC honors them only in two
cases:

- The field is set on a rig dict passed to `run_drc` / `runDrc` after normalization.
- The field is in an in-memory catalog passed as `asset_catalog`.

Accepting them in stored rigs and manifest files is a separate change. When none of the fields is given, each check
falls back to a deterministic default described below.

## Surface and subsurface hydrostatics (`mass_cog_thrust`)

**Center of buoyancy (CB).** The CB comes from the first of these that is available:

1. An explicit `buoyancy_center_xyz_m` on the rig or the chassis definition.
2. The volume-weighted centroid of the chassis primitives (scaled with the rig span) and the mounted parts'
   primitives (placed at their mount pose).

In the centroid, primitives made of `buoyancy_yellow`, `hull` or `shell` count three times their volume. Every other
material counts once. Boxes, cylinders, spheres, cones and rods contribute; wing panels do not.

Surface and subsurface rigs record `cb_xyz_m` and `cb_source` (`explicit` or `derived`).

**Subsurface only.** Subsurface rigs also record `metacentric_dz_mm`: the CB height above the budget CoG
(`cog_xyz_m`), in millimeters. This value drives two checks:

| Condition | Code | Severity |
|---|---|---|
| CB below CG (`metacentric_dz_mm < 0`) | `DRC_BUOYANCY_INVERTED` | error |
| Explicit CB less than 10 mm above CG | `DRC_BUOYANCY_MARGIN_LOW` | warn |

The low-margin warning applies only to an explicit CB. The derived centroid cannot see internal ballast. The budget
also places the chassis empty mass at the body origin. As a result, a hull that is symmetric about its axis (the
stock `auv_torpedo` derives a margin of about 0.5 mm) would always warn even though it is trimmed in practice.

A derived CB that falls below the CG still fails. Set `buoyancy_center_xyz_m` to apply the 10 mm margin to a
specific vehicle.

**Trim.** The trim check runs when `net_buoyancy_n` is given, or when it can be computed from `displaced_volume_l`.
The computation uses seawater at 1025 kg/m³ and g = 9.80665 m/s².

| Net buoyancy | Severity of `DRC_BUOYANCY_TRIM` |
|---|---|
| −25 N to +40 N | none |
| Outside −25 N to +40 N, within −50 N to +60 N | warn |
| Outside −50 N to +60 N | error |

**Depth rating.** The target depth is `target_depth_m`. If that is not set, the target is the absolute value of the
safety-cage floor `bounds_m.z[0]`, provided the floor is below zero. A part's rating comes from the first of these
that applies:

1. Its `max_depth_m`.
2. Its definition's `max_depth_m`.
3. A `depth_pressure_<N>bar` slug, read as N × 10 m.

If none applies, the part is not checked. The check raises `DRC_DEPTH_RATING_EXCEEDED` (error) in two cases:

- A rated part is rated shallower than the target. The violation metrics carry `target_depth_m` and
  `rated_depth_m`.
- An open-air sensor is mounted on a subsurface rig without `enclosure: "pressure_housing"`. Open-air sensors are
  `airspeed_pitot*`, `optical_flow`, `lidar_2d_safety_ugv` and `gas_methane_laser_sensor`.

Surfaced mast parts (GNSS, satcom) are flagged only when they carry an explicit rating.

## Ground rollover and belly clearance (`mass_cog_thrust`)

**Rollover.** Ground rigs record `ssf` and `tipover_angle_deg`, computed as follows:

- `half_track_m` is half the chassis `bounds_m` Y span, scaled by the rig span.
- `cog_height_m` is the CoG height above the chassis contact plane `bounds_m[0][2]`, with a floor of 10 mm.
- `track_center_y` is the scaled midpoint of the chassis Y bounds.
- `lateral_support_margin_m = half_track_m - abs(cog_y - track_center_y)`. Zero or less means the CoG reaches or crosses a lateral support edge.
- `ssf = lateral_support_margin_m / cog_height_m`, rounded to 3 decimal places for display.
- `tipover_angle_deg = atan(unrounded_ssf)`, converted to degrees.

A tip-over angle below 26° raises `DRC_UGV_ROLLOVER_RISK` as a warning; below 20° it is an error.

**Belly clearance.** A mounted part whose axis-aligned box bottom sits more than 0.1 mm below the contact plane raises
`DRC_GROUND_CLEARANCE` (error). The violation metrics carry `protrusion_mm`.

## Electrical ERC (`bus_port_conflict`)

**Supply voltage (`DRC_VOLTAGE_MISMATCH`, error).** A part's supply voltage comes from the first of these that is
available:

1. Its `supply_voltage_v`.
2. Its binding. The DRC reads `?v=` / `?voltage=` on any scheme, and a `<N>v` token on `power://` or `smbus://`
   (`power://24v`, `power://3v3`, `power://lamp-12v`). Names such as `power://main` or `power://lamp-1` carry no
   voltage.

A part's rated input comes from the first of these that is available:

1. `voltage_range_v` on the part.
2. `voltage_range_v` on its definition.
3. 4.5–5.5 V for logic-level families: `flight_controller`, `fc_*`, `gnss*`, `rtk_*`, `compass_*`, `imu*`,
   `optical_flow`, `rangefinder_laser`, `uwb_*`, `rc_elrs*`.
4. 4.5–60 V for any other part.

**Batteries wired straight to a host.** A battery's voltage is its `nominal_voltage_v`, or else the leading
`<N> V` in its catalog description: 44.4 V for `battery_12s_solidstate`, 51.2 V for `battery_ugv_48v_lifepo4` and
22.2 V for `battery_6s_16000mah_heavy`. The pack voltage is checked against the host's rated input when the battery
reaches the host over a data bus (`uart`, `serial`, `i2c`, `spi`, `can`, `usb`). A rail voltage written in the
battery's binding is checked the same way. A plain `power://main` or `smbus://` link is assumed to pass through a
power module and is not flagged.

Violation metrics carry `supply_v` and `max_rated_v`. An over-voltage into a 5 V device suggests a 5 V BEC or
step-down regulator.

**Flight-controller BEC (`DRC_BEC_OVERCURRENT`).** The host is any FC / IMU / navigator part that provides ports. The
check sums the `power_w` of parts that are connected to that host over `uart`/`serial`, `i2c`, `can`, `spi` or `usb`.
It skips `eth` and `power`/`smbus` links. It also skips parts that bring their own supply: batteries, ESCs, PDBs,
power-bus loads and port-providing hosts such as companion computers.

The current is the summed load divided by 5 V:

| BEC current | Severity of `DRC_BEC_OVERCURRENT` |
|---|---|
| Above 2.2 A | warn |
| Above the limit (`bec_limit_a`, default 3 A) | error |

The rule's metrics always include `max_bec_current_a`.

**CAN termination (`DRC_CAN_TERMINATION`, warn).** This check needs two or more parts with `can://` bindings. It
warns when the rig sets `can_terminated: false`, or when a CAN host part does. The fix is to fit a 120-ohm terminator
at each bus end.

## Verify

Run both suites from the checkout root:

```sh
PYTHONPATH=python python3 -m unittest discover -s tests/bench
PYTHONPATH=python python3 -m unittest tests/test_studio_static_demo.py
```
