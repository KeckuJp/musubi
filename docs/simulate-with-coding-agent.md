# Simulate a rig with a coding agent

Use Claude Opus, Codex, Gemini or another coding agent as an offline physics author. Studio supplies the rig and reviews the replay. The agent never needs a vehicle connection, write credentials or permission to arm anything.

## 1. Export one revision

Call `musubi_sim_export` with a saved `run_id` (or `rig_path` or `param_text`, not multiple sources). Keep the returned `mjcf_xml`, `ros2_urdf`, `physics_spec` (`musubi.physics_spec/1`) and `spatial_ui_prompt` together. Give the agent that prompt and the exact exported bytes. Match `rig_id`, inertia, mass, actuator order and valid anchors before simulating. The free body and actuator sites do not implement motors, controllers, ground contacts or aerodynamic forces. Record any additions separately.

## 2. Run the external model

Use a compatible MuJoCo installation (including a 4.x target after checking compatibility), SciPy/NumPy ODE integration or your own multibody, contact, flex, aero or orbital model. Record engine version, timestep, initial conditions, seed, constraints and delays. For a 160 Hz vibration, try a 1 kHz integration and check convergence at 2 kHz. Do not infer spectral peaks from downsampled display frames.

Write `trace.ndjson` as one optional header followed by one JSON object per increasing `t_s` (1–100000 samples). Convert coordinates first: local metres, +Z up, body forward/left/up (FLU), roll/pitch/yaw in degrees, positive pitch raises the nose. Joint coordinates use radians for revolute joints. A frame declaration cannot prove the conversion was correct.

```jsonl
{"schema":"musubi.sim_trace/1","coordinate_frame":"FLU","closed_loop":true,"temporal_delay_ms":8}
{"t_s":0,"real_xyz_m":[0,0,1],"real_rpy_deg":[0,0,0],"act":{"u_norm":[1,0.4,0.5,0.3]},"vib":{"dom_freq_hz":160,"rms_mps2":3.5}}
{"t_s":0.001,"real_xyz_m":[0.002,0,1],"real_rpy_deg":[0.1,0,0],"act":{"u_norm":[1,0.4,0.5,0.3]},"vib":{"dom_freq_hz":160,"rms_mps2":3.5}}
```

This example assumes four lift rotors. Use the actual allocation and write 5–12 lines of data-only SpatialUI Lang to `scene.sui`:

```text
lens=StrobeLens(lock_hz=$vib.dom_freq_hz,apparent_hz=1.5,gain=25)
flex=ModalDeform(anchor="body",freq=$vib.dom_freq_hz,rms=$vib.rms_mps2,lens=lens)
thrust=CylinderGauge(anchor="rotor:*",kind="thrust",values=$act.u_norm,ceiling=1,wake=0)
brake=EnvelopeShape(anchor="body",kind="cone",wake=.7)
tracks=RibbonTrack()
stage=Scene([flex,thrust,brake,tracks])
```

## 3. Audit, replay and iterate

Call `musubi_sim_present` with the same `run_id`, a `title`, `sim_engine`, and the **contents** of both files as `trace_json` and `scene_sui`. Set `save_in_studio=false` for a dry run. The Constitutional Physics Referee checks declared coordinates, finite poses, time order, actuator ceilings, kinematic jumps and declared zero closed-loop delay. Inspect warnings even when a replay is saved: clipped commands are not physical validation. Missing latency is unknown. External traces are `M3_AGENT_SIM`; only independent correlation evidence can support `M4_CORRELATED`. A trace cannot grant sign-off or M5.

Open the saved replay in Musubi Studio to scrub the zero-text geometry. Select the earlier revision as baseline for a time-aligned wireframe over the solid revision. For headless review call `musubi_render_snapshot` with the returned `run_id`, `view="iso"` and zero-based `frame_index`. Compare identical frames and cameras. The quad-panel iteration report also draws the isometric overlay. Geometry is illustrative: covariance uses five standard deviations; long stopping cones are shortened in rig-scale PNGs. Keep review notes in the drawer, not on the stage.

The cone uses consecutive positions, constant deceleration and a 10° lateral spread. Supply positive `channels.max_reverse_force_n` for effective braking along the velocity axis; zero disables prediction. Otherwise air replay limits the thrust needed to balance gravity and brake opposite velocity by available lift and cage tilt. A red ripple predicts a wall intersection, not an actual breach. Missing authority is not clearance.

For a bound log, the shadow is a one-step prediction. In a JSONL position observation, add `"twin_sample":{"real_rpy_deg":[0,0,0],"u_norm":[0.5,0.5,0.5,0.5],"thrust_n":[4,4,3,4]}` only when these measurements share that timestamp and actuator order. Without actuator records the model coasts; inferred flow also includes model and sensor error. Rotor deficits require paired commanded and observed thrust. A CoG shift is only a transverse torque hypothesis. `advisory_notch_proposal` is separate from `qgc_diff`; confirm the stack, Nyquist limit and phase margin with a human before considering any change.

For a passive mirror check remove props, isolate propulsion and compare the board arrow with +X. Supply independent hand-reference `reference_rpy_deg` and observed `real_rpy_deg` pairs to `verify_props_off_mirror`; for replay put the reference in `channels.reference_rpy_deg`. Exercise roll, pitch and yaw separately. The red pose marks disagreement (5° tolerance); a stationary check is inconclusive. No controller writes or automatic corrections occur.
