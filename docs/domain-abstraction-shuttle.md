# Domain Abstraction Shuttle & Universal 8-Axis Onboarding

Musubi supports autonomous and remotely operated platforms across `air` (UAV), `ground` (UGV), `surface` (USV), `subsurface` (UUV), and `space` (LEO CubeSat / satellite), and is designed so future domains (cislunar, stratospheric HALE, legged manipulation) onboard cleanly without scattering environment-specific constants across modules.

## 1. The 4-Step Abstraction Shuttle (`L0 -> L2 -> L1 -> L0'`)

Whenever a single defect, user request, or new vehicle domain arrives, contributors shuttle across four abstraction levels before writing code:

1. **L0 — Concrete Symptom**: Record the exact vehicle issue (for example, *"a quadrotor prototype oscillates in roll during turns and needs Before/After visual snapshots for human review"*).
2. **L2 — Universal 8-Axis System Principle**: Strip single-domain nouns (`rotor`, `buoyancy foam`, `solar wing`) and classify the underlying physics/system conservation law among the **8 Universal Physical-System Axes**:
   - `rigid_body_control_allocation`: Mass, center of gravity, 3x3 composite inertia tensor, actuator control-allocation mixer rank, trim saturation, `N-1` fault survivability, and closed-loop 6-DoF attitude/rate stability.
   - `energy_power_thermal`: Generation-vs-load duty-cycle balance, peak-current internal-resistance voltage sag (`V_sag` brownout), 5 V logic/BEC rail limits, and medium-coupled thermal dissipation (convection, hull conduction, or vacuum Stefan-Boltzmann radiation).
   - `structural_mechanical_vibration`: Moving-part and mount clearance, ground/pressure/launch Grms structural load envelope, and actuator-to-IMU/optics vibration resonance coupling.
   - `navigation_observability`: Per-axis (`pos_xy`, `pos_z`, `velocity`, `attitude_heading`) estimator observability under nominal and degraded/denied conditions, plus FLU/FRD lever-arm consistency.
   - `comms_link_occlusion`: Body-frame antenna/transducer field-of-view masking, magnetic/RF keep-out, and medium or pass-window downlink capacity versus telemetry generation bitrate.
   - `environmental_regime_envelope`: Pluggable `DomainRegime` field laws (surface gravity vs orbital microgravity, medium density, `enu_local` vs `lvlh_orbital` reference frame, velocity ceiling, disturbance/eclipse field).
   - `safe_degradation_failsafe`: Domain-valid safe-hold termination (preventing multirotor `land_now` on fixed-wing aircraft, negative-buoyancy motor cut on UUVs, or terrestrial failsafes on spacecraft) paired with human sign-off boundaries.
   - `visual_closed_loop_evidence`: Deterministic headless multi-angle 3D & telemetry-waveform snapshots (`musubi_render_snapshot`) and self-contained Before/After Human Review Iteration Reports (`musubi_generate_iteration_report`) carrying explicit model assumptions and `HUMAN_REVIEW_REQUIRED`.
3. **L1 — Cross-Domain Realization & Explicit `N/A` Matrix**: Map the L2 principle onto every supported domain (`air`, `ground`, `surface`, `subsurface`, `space`), recording both active domain phenomena and physically `N/A` sub-checks (with explicit physical justification).
4. **L0' — Pluggable `DomainRegime` Implementation & Mechanical Ratchet**:
   - Declare domain laws in `python/musubi_bench/domain_regime.py` rather than scattering `G = 9.80665`, `MAX_SPEED = 60.0`, or ad-hoc `if domain ==` branches.
   - Record `physics_fidelity` and `model_assumptions` in every verification scorecard and human report (never pass screening approximations off as CFD or flight certification).
   - Enforce completeness across all modules via `scripts/fitness/domain_regime_completeness.sh`.

## 2. Universal 8-Axis x 5-Domain Reference Matrix

| Universal Axis (`axis_id`) | `air` (UAV / VTOL / Fixed-Wing) | `ground` (UGV / AMR / Legged) | `surface` (USV) | `subsurface` (UUV / ROV / AUV) | `space` (LEO CubeSat / Satellite) |
|---|---|---|---|---|---|
| `rigid_body_control_allocation` | Mass, CoG, 3x3 inertia, rotor mixer rank, hover throttle saturation, `N-1` motor margin, angle/rate PID stability | Track-width vs CoG height rollover angle (SSF), slope drive torque margin | Displacement trim, transverse metacentric stability, differential thruster yaw | Center of buoyancy vs CoG righting margin, 6-DoF thruster allocation | Microgravity 3x3 inertia, 3-axis reaction wheel momentum saturation, magnetorquer desaturation, thruster CoG parasitic torque |
| `energy_power_thermal` | Hover/cruise discharge, peak `I * R_int` voltage sag, 5 V BEC load, forced-air convection | Slope acceleration current sag, motor-driver continuous thermal load | Cruise propulsion + payload budget, deck enclosure heat | Sealed pressure-hull conduction limit (no internal airflow), peak thruster voltage sag | Sunlit/eclipse solar generation vs load balance, Li-ion eclipse DOD ceiling, vacuum Stefan-Boltzmann radiative limit |
| `structural_mechanical_vibration` | Rotor disc & mount clearance, arm resonance / IMU clipping | Minimum ground contact clearance, terrain shock vibration | Wave slamming load, mast structural clearance | Mission depth vs part pressure rating, unsealed open-air sensor refusal | Launch random vibration (`Grms`) rating, deployable solar wing clearance, RW micro-vibration jitter |
| `navigation_observability` | GNSS + IMU + baro + mag (optical flow / VIO fallback when GNSS denied) | Wheel odometry + IMU + GNSS / 360° LiDAR SLAM | Dual-RTK GNSS heading + IMU | Submerged GNSS dark -> DVL bottom-lock + depth + IMU + USBL | Baffled star tracker (sun exclusion angle) + sun sensor + gyro 3-axis attitude |
| `comms_link_occlusion` | Telemetry/RC antenna masking, compass x high-current keep-out | Chassis/mast 360° LiDAR & RF ring masking | Marine multipath & AIS/VHF mast clearance | Submerged RF invalid -> acoustic modem / USBL / tether bitrate budget | Ground-station pass-window duration x S-band downlink kbps vs orbit data volume, patch hemisphere masking |
| `environmental_regime_envelope` | Surface `g=9.80665`, atmosphere drag & gusts, `enu_local` | Surface `g`, terrain grade field, `enu_local` | Waterline constraint, wind/current drift, `enu_local` | Seawater `1025 kg/m^3`, hydrostatic pressure, surface/seabed bounds | Orbital microgravity, `lvlh_orbital` frame, `~7.6 km/s` orbital velocity regime, sunlit/eclipse cycle |
| `safe_degradation_failsafe` | Multirotor RTL/descent; fixed-wing loiter glide (never motor-cut drop) | Slope brake-hold stop (never freewheel coast) | Station-keep or drift-safe stop | Positive-buoyancy ascent or drop-weight (never negative-buoyancy motor cut) | Sun-pointing safe-hold + non-essential payload shed |
| `visual_closed_loop_evidence` | Multi-angle 3D rig + trajectory/attitude/voltage PNG & Before/After HTML report | Multi-angle 3D + ground plane/LiDAR ring + slope trace report | Multi-angle 3D + RTK/waterline + survey track report | Multi-angle 3D + CB/CG vector + depth/attitude trace report | Multi-angle 3D + sun vector/baffle/RW + pointing/momentum/SOC trace report |

## 3. Onboarding Checklist for a Future Domain

1. Fill all 8 rows of the Universal Axis matrix for `<new_domain>`, explicitly documenting any physical `N/A` sub-checks.
2. Register a `DomainRegime` entry in `python/musubi_bench/domain_regime.py` and add `<new_domain>` to `catalog_loader.DOMAINS`, `ui/ui.js` (`VEHICLE_DOMAINS`), and `musubi_bridges` (`sidecar`, `atlas`, `synthesizer`, `binary_bus`).
3. Ship at least one reference chassis manifest in `python/musubi_bench/catalog/chassis/` and representative actuator/sensor/power parts in `python/musubi_bench/catalog/parts/`.
4. Verify closed-loop screening in `sitl_harness.py` (`physics_mode="rigid_body_6dof"`) with explicit `physics_fidelity` and `model_assumptions`.
5. Render Before/After `Rev 1 -> Rev 2` snapshots (`musubi_render_snapshot`) and a self-contained Human Iteration Report (`musubi_generate_iteration_report`), confirming `HUMAN_REVIEW_REQUIRED` (`agent_auto_pass_allowed: false`).
6. Run `scripts/fitness/run_all.sh` (including `domain_regime_completeness.sh`) and the bench/MCP/bridge test suites to green.
