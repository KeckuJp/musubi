"""Meaning of the two legacy pose fields in each Studio replay."""

MODES = ("sensor_cross_check", "command_vs_estimate", "sim_ground_truth", "single_observation")


def comparison(mode, reference_short, secondary_short, delta_label, basis_note,
               *, reference_label=None, secondary_label=None):
    return dict(mode=mode, has_secondary=mode != "single_observation",
                reference_label=reference_label or reference_short, reference_short=reference_short,
                secondary_label=secondary_label or secondary_short, secondary_short=secondary_short,
                delta_label=delta_label, basis_note=basis_note)


def observation_comparison(source, *, placeholder=False):
    if source == "rig_inspection":
        return comparison("single_observation", "Bench Inspection Pose", None, "Inspection",
                          "A stationary display pose locates the assembled parts for the geometry and wiring checks.")
    basis = ("Positions come from one node observation stream, relative to its first valid fix."
             if source == "node" else
             "Decoded positions come from one capture stream. Intermediate poses are interpolated for display.")
    if placeholder:
        basis = ("The node has supplied no usable 3D fix." if source == "node"
                 else "The decoder found no usable 3D position in this capture.")
        basis += " The stationary coordinates are a display-only bench pose."
    return comparison("single_observation", "Reported Observation", None, "Observation", basis)


def recording_comparison(mode="command_vs_estimate", reference_label=None, secondary_label=None, basis_note=None):
    defaults = {
        "command_vs_estimate": ("Guarded Vehicle Estimate", "Agent Proposed Trajectory", "Proposal↔Estimate Δ",
                                "The caller supplied a vehicle estimate and a proposed trajectory for local guard evaluation."),
        "sensor_cross_check": ("Reference Sensor", "Compared Sensor", "Cross-Sensor Δ",
                               "The caller identified the two supplied tracks as sensor observations."),
        "sim_ground_truth": ("Simulation Reference", "Estimator", "Simulation↔Est Δ",
                             "The caller identified the reference track as simulated physics and the second as an estimate."),
        "single_observation": ("Reported Observation", None, "Observation",
                               "The caller supplied one observation stream for evaluation."),
    }
    if mode not in MODES:
        raise ValueError("unknown comparison mode")
    ref, secondary, delta, basis = defaults[mode]
    if secondary_label is not None and secondary is None:
        raise ValueError("a single observation has no secondary label")
    for value in (reference_label, secondary_label, basis_note):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 2048):
            raise ValueError("expected nonempty comparison text up to 2048 characters")
    return comparison(mode, reference_label or ref, secondary_label or secondary, delta, basis_note or basis)


def sample_comparison(n):
    if n == 1:
        return comparison("sensor_cross_check", "FC Fused (MSL)", "Starboard GNSS (MSL)", "Cross-Sensor Δ",
                          "This synthetic baseline compares barometer and port GNSS fusion with a second GNSS receiver. "
                          "Both tracks report height above mean sea level.", reference_label="FC Fused (Baro + Port GNSS · MSL)")
    if n == 2:
        return comparison("sensor_cross_check", "FC Fused (MSL)", "Swapped GNSS + Planner (HAE)", "Datum / Planner Δ",
                          "This simulated outdoor survey cross-checks barometer and port GNSS (MSL) against the "
                          "replacement receiver's raw ellipsoid height (HAE) and the planner clock. The +36.7 m "
                          "step is relative to the fused reference. There is no independent motion-capture measurement.",
                          reference_label="FC Fused (Baro + Port GNSS · MSL)",
                          secondary_label="Starboard GNSS + Planner (Raw HAE)")
    if n == 3:
        return comparison("sim_ground_truth", "SITL Physics Truth", "Estimator (+90° IMU)", "SITL↔Est Δ",
                          "This deterministic fixture models a SITL comparison. Its prescribed physics path "
                          "supplies the reference for an estimator with a sideways IMU.")
    if n == 4:
        return comparison("command_vs_estimate", "Post-Fix GNSS Track", "Dead-Reckoned Hold", "Hold Drift Δ",
                          "This synthetic survey compares the post-fix reference track with a dead-reckoned hold. "
                          "The reference through the 4.8 s outage is reconstructed for replay.")
    return comparison("sim_ground_truth", "LVLH Target Slew Ref", "ADCS Star-Tracker + RW", "Pointing Δ",
                      "This deterministic LEO fixture models a 6U CubeSat attitude slew in the LVLH orbital frame "
                      "with 3-axis reaction wheel tracking and continuous magnetorquer momentum desaturation.")
