# CAD meshes, URDF rigs and the SITL closed loop

The three bench modules described here move a design from CAD to a deterministic closed-loop check of that design. They run offline and use only the Python standard library. They open no socket and send nothing to a vehicle (`egress=0`).

| Module | Input | Output |
|---|---|---|
| `musubi_bench.mesh_import` | STL (binary or ASCII), OBJ, glTF (embedded buffer) or GLB | Mesh statistics, mass and a slice proxy. Can also produce a `musubi.uxv.part/1` manifest. |
| `musubi_bench.urdf_import` | URDF text, bytes or a file, plus an optional mesh directory | A Studio rig in root-link FLU coordinates with a custom part catalog, DRC report and exporter round-trip check. |
| `musubi_bench.sitl_harness` | A rig, an import result, or `.params` / `.param` text | A `musubi.sitl.verification/1` scorecard with a Studio run and JSONL observations. |

A passing scorecard is evidence from a simulation. It does not approve a parameter write, a reboot, a flight or the human bench sign-off.

## Mesh to catalog part

```python
from musubi_bench.mesh_import import analyze_mesh, mesh_to_part_asset

report = analyze_mesh("camera_body.stl", scale=0.001)           # millimetres to metres
manifest = mesh_to_part_asset("camera_body.stl", slug="survey_eye_cad", label="Survey eye (CAD)",
                              scale=0.001, category="perception", bus_kind="eth", power_w=4.0)
```

The format is detected from the content. GLB is identified by its magic number (`0x46546C67`). Binary STL is identified by the exact size check `84 + 50 × triangles`, so a binary file whose header starts with `solid` is still read as binary. After that come ASCII STL (`solid … facet … endsolid`), glTF JSON and OBJ.

- **STL.** Each ASCII `outer loop` must have exactly three vertices.
- **OBJ.** Faces may use `v`, `v/vt`, `v//vn` or `v/vt/vn`. Indices may be negative, which counts back from the last vertex. Polygons with more than three vertices are fan-triangulated.
- **glTF and GLB.** POSITION must be FLOAT VEC3, and indices must be unsigned SCALAR values. Supported modes are triangles, strips and fans. Node translation, rotation, scale and matrices are applied through the scene hierarchy. glTF is Y-up, so it is converted to Z-up FLU unless `y_up_to_z_up=False`.

`analyze_mesh` returns these values:

| Value | Meaning |
|---|---|
| `triangle_count`, `vertex_count` | Vertex count after welding coincident vertices. |
| `bounds_m`, `center_xyz_m`, `half_extents_m`, `size_m`, `surface_area_m2` | Extent and area. |
| `volume_m3`, `centroid_xyz_m` | Sum of signed tetrahedra about the origin. Inward winding gives a negative `signed_volume_m3`, which is reported as `inverted_winding`. |
| `watertight` | Every edge is shared by exactly two triangles with opposite directions. `boundary_edge_count` and `non_manifold_edge_count` give the detail. |
| `mass_g` | A closed mesh uses volume × density. An open mesh uses its area as a 2 mm shell, and `mass_basis` says which was used. |
| `primitives` | 3 to 12 slices along the longest axis. Each slice is a `box`, an axis-aligned `cyl` or a `sphere`, chosen by the shape of its cross-section. A slab with no material is skipped. |

`mesh_to_part_asset` centres the primitives on the mesh bounds and rounds them inward. Its half extents enclose every primitive. The manifest passes `validate_manifest` and `scripts/musubi_uxv_asset.py check` without findings. Unknown keyword options raise `TypeError`.

## URDF to Studio rig

```python
from musubi_bench.urdf_import import import_urdf, merged_catalog

result = import_urdf("robot.urdf", mesh_root="ros2_ws/src")   # chassis_override="rov" when needed
rig, catalog = result["rig"], merged_catalog(result["custom_catalog"])
```

- **Frame.** Mounts are expressed in the frame of `base_link` when the tree has one. A `base_footprint` root is skipped. Otherwise the root link is used. Fixed and moving joint origins are composed as SE(3) transforms `T = T_parent · Trans(xyz) · Rz(yaw) · Ry(pitch) · Rx(roll)`. The joint angle is taken as zero. URDF axes are already forward-left-up. Studio uses `Rz(yaw) · Ry(−pitch) · Rx(roll)` with positive pitch nose-up, so a URDF pitch `p` becomes a Studio pitch of `−p` degrees. Gimbal lock (|pitch| = 90°) is resolved with roll set to zero. Angles within 0.01° of a whole degree are snapped, and the import notes when it snapped.
- **Chassis.** The import infers one of the ten built-in chassis from the moving joints and the link and robot names: rotors, propellers, wings, wheels, steering, tracks, three-segment legs, thrusters and fins. The evidence and scores are in `chassis_inference`. `chassis_override` replaces the inference and is checked against the catalog.
- **Parts.** Link names map to catalog kinds, and the domain decides between kinds (for example, a `camera_link` on a subsurface hull is the subsea camera). Links are handled as follows:

  | Link | Result |
  |---|---|
  | Rotors, wheels, legs, fins and similar actuators | Listed under `actuator_links`. |
  | Bare frames such as optical frames, with no geometry or mass | Listed under `sensor_frames`, attached to the nearest mapped ancestor. |
  | Unrecognized links | Listed under `structural_links`. |

- **Custom catalog parts.** If a mesh is analysed, or the primitive geometry differs from the catalog size by more than 25%, the import builds a custom part. The custom part copies the base kind's physical fields. Its slug is `<family>_urdf_<link>`, which keeps the base kind's family prefix (for example `gnss_`, `fc_` or `imu_`) and a `_360` suffix. That way the DRC and the parameter tools still treat a custom GNSS mast or scanner as one.
- **Inertial mass.** Each mapped link keeps its `<inertial>` mass in the rig. The base link mass is reported against the chassis empty mass.
- **Wiring.** Parts are wired to the flight controller or compute host using the free bus ports.
- **DRC and round trip.** The rig is normalized, and `run_drc` runs on it. It is then exported with `export_rig_config(rig, "ros2_urdf")` and parsed again. Every part pose must come back within 1 µm and 1e-4°, and the total mass must match.

### Containment and parser safety

- **DTDs and entities.** Any `<!DOCTYPE` or `<!ENTITY` is refused before parsing with `ValueError("DTD/entity declarations are forbidden")`. This blocks entity expansion and external entities. The check runs on the same decoded text the parser receives. Input that is not UTF-8 is refused, so a declaration cannot be hidden in UTF-16 or behind a declared UTF-7 encoding. Xacro must be expanded first.
- **Mesh paths.** A mesh `filename` is resolved only inside `mesh_root`. For `package://pkg/path` the import tries `mesh_root/pkg/path` and then `mesh_root/path`. `file://` and plain paths are also accepted. The following are refused:
  - `..` segments;
  - absolute paths outside the root;
  - symbolic links whose target is outside the root;
  - every other URI scheme (`http://`, `https://` and so on).
- **No mesh root.** Without `mesh_root`, no file is read. The import uses the catalog geometry and notes that it did.
- **Limits.** Input size, the number of mesh triangles and the number of parts are bounded. The glTF loader accepts only embedded `data:` buffers and bounds-checks every accessor.

## SITL closed loop

```python
from musubi_bench.sitl_harness import compare_sitl_revisions, run_sitl_verification

card = run_sitl_verification(rig, duration_s=60.0, dt_s=0.1, seed=42,
                             faults=[{"kind": "gnss_dropout", "start_s": 20, "end_s": 35}])
report = compare_sitl_revisions(rig_rev1, rig_rev2)
```

The input can be any of these:

- a rig object;
- a `urdf_import` result, which brings its custom catalog with it;
- `rig_reconstruct` output;
- `.params` / `.param` text, which is reconstructed into a rig.

`baseline_params` audits a rig against saved parameters. A rig without a `rig_id` gets an ID derived from its content, so the same input and seed give byte-identical output.

Each domain flies one mission inside the chassis safety cage. The cage is relative to home, so every mission starts at home (the cage origin) and is scaled to keep 15% of the cage clear on every side. A log replayed relative to its first fix therefore sees the same cage.

| Domain | Mission |
|---|---|
| Air | A figure-8 at a held altitude after a take-off climb. |
| Ground | A waypoint corridor that crosses a 6° slope. |
| Surface | A hydrographic lawnmower survey. |
| Subsurface | A dive, followed by a box transect at constant depth. |

The vehicle model is a point mass with actuator lag, drag, gusts or current, and an attitude loop. A per-axis Kalman estimator predicts from the IMU. It takes corrections from GNSS with a 5σ innovation gate (after 5 s of rejections it resets), barometer or depth, wheel odometry, DVL and USBL. The magnetometer sets the heading.

The estimator starts converged, as it would be on the pad before arming:

- Aircraft arm with the home height known.
- Underwater hulls arm with the depth zeroed at the surface.
- The t = 0 observation carries that arming height.

State constraints are applied by projection:

- Ground and surface hulls ride on the known terrain or waterline.
- An underwater hull cannot rise above the waterline.
- An aircraft cannot sink below its home field.

While an underwater hull is submerged, its GNSS antenna is dark by design. That is not reported as a degraded signal; only a `gnss_dropout` fault is.

### DRC findings that enter the physics

| DRC finding | Simulated effect |
|---|---|
| `DRC_MAG_KEEPOUT` | Magnetometer heading bias proportional to throttle: 15–45° for an error, 5–15° for a warning. The controller rotates its commands by the heading error, which produces a toilet-bowl spiral. Raises `COMPASS_INTERFERENCE`. |
| `DRC_SENSOR_OCCLUSION`, GNSS sky cone | HDOP = 0.8 / (open share)² plus multipath noise. Raises `GNSS_GLITCH`. |
| `DRC_SENSOR_OCCLUSION`, LiDAR horizon ring | A blind sector of 3.6° per occluded percent, centred on the occluder. Obstacles inside it go unseen and raise `SENSOR_BLIND_ZONE`. |
| `DRC_UNIT_TYPO`, `DRC_PARAM_MISMATCH`, `DRC_MOUNT_OUT_OF_RANGE` (GNSS) | The estimator compensates a different GNSS lever arm from the real one. In turns the error rotates and the ω × r velocity disagrees, so innovations grow, fixes are rejected and the filter resets. |
| `DRC_THRUST_MARGIN` | A lower thrust ceiling and attitude headroom, giving motor saturation and altitude sag. |
| `DRC_COG_OFFSET` | A trim torque and loss of differential thrust, giving larger attitude error. |
| Underwater hull, from the harness | Payload beyond the ballast reserve gives a buoyancy deficit (`SITL_BUOYANCY_DEFICIT`). A negative metacentric height inverts roll stability (`SITL_BUOYANCY_INVERSION`). |

### Faults

| `kind` | Target | Effect at `severity` (0–1) |
|---|---|---|
| `compass_emi_spike` | External compass or flight controller | A heading spike of 45° × severity. |
| `gnss_dropout` | GNSS | That share of fixes is lost. The default severity is 1. |
| `dvl_bottom_lock_loss` | DVL | That share of DVL velocity fixes is lost. The default severity is 1. |
| `imu_vibration_clipping` | Flight controller or IMU | Clipping noise, rectified into an acceleration bias that the estimator integrates. |
| `lidar_sector_occlusion` | 360° scanner | A blind sector 180° × severity wide at `azimuth_deg`. |
| `actuator_degradation` | Flight controller | Removes 70% × severity of the thrust or drive authority. The fault reports `remaining_authority_share`, plus `remaining_thrust_to_weight` for rotorcraft, and adds a note. A multirotor with a large margin absorbs the loss: a thrust-to-weight of 3.04 keeps 1.12 at severity 0.9 and still flies the figure-8. Close to 1.0 it saturates and loses altitude. |

Each fault takes `start_s` and `end_s`, and may take `severity` and `part_id`. A fault with no matching part on the rig is reported with `applicable: false` and has no effect. Diagnosed events are bound to the part they concern. Each event kind is reported once per episode, up to 8 times. They are `COMPASS_INTERFERENCE`, `SAFETY_CAGE_BLOCK`, `VIBRATION_CLIPPING`, `GNSS_GLITCH` and `SENSOR_BLIND_ZONE`.

### Scorecard

The score starts at 100 and loses the following penalties:

| Penalty | Amount |
|---|---|
| Tracking RMS | Up to 35 |
| Maximum tracking error | Up to 15 |
| Attitude error | Up to 10 |
| Cage breaches | 12.5 per breach onset plus 1.25 per second outside the cage, up to 25 |
| Motor saturation | Up to 10 |
| Diagnosed events | 2.5 each, up to 15 |
| DRC findings | 5 per error and 1 per warning, up to 15 |

`passed` requires all of the following:

- the closed loop held:
  - no cage breach;
  - RMS within 40% of the cage's maximum divergence;
  - maximum error within the divergence limit;
  - attitude within the tilt limit;
  - saturation at most 10%;
- no DRC error;
- a score of at least 70.

`metrics` contains `rms_position_error_m`, `max_position_error_m`, `max_attitude_error_deg`, `ekf_innovation_peak`, `safety_cage_breaches` and `motor_saturation_pct`, followed by diagnostic extras such as `safety_cage_breach_s`.

The `run` field is a Studio run with source `agent_sim` and comparison `command_vs_estimate` (SITL physics truth against the mission reference). It can be saved with `StudioStore.save`. `observations_jsonl` is read back through `log_xray.inspect_log`. When every part is a built-in catalog part, it is also read back through `studio_replay.log_run`. The reprojection error is reported in `observation_check`.

`compare_sitl_revisions` flies both revisions with the same seed, duration and fault profile. It returns:

- `score_delta`;
- `rms_error_reduction_pct`;
- `resolved_drc_codes` and `introduced_drc_codes`;
- event count changes;
- a `verdict`.

The verdict is decided as follows:

- If the pass result flips, the verdict follows it.
- Otherwise the verdict is `IMPROVED` or `REGRESSED` when the score moves by at least 2 points and the RMS tracking error does not move more than 5% the other way.
- In every other case it is `UNCHANGED`, and `verdict_basis` says why (for example, when the score and the tracking error disagree).

## Wiring

These modules are library functions. The CLI command, the MCP tool, the server route and the publication allowlist entry are added in a separate change, which leaves the existing tool count and the public allowlist unchanged.
