"""Five deterministic, explicitly simulated survey and orbital runs."""

from math import atan2, cos, degrees, pi, sin
from .provenance import sample_comparison
from .spatial import event, frame, make_run, normalize_rig, part

EPOCH = 1764918000000
TITLES = ["Clean Baseline Before Swap", "Post-Swap GPS + Agent Planner",
          "UGV Rover — IMU Mounted +90° Yaw", "USV Catamaran — 4.8 s Sensor Silence",
          "6U LEO CubeSat — ADCS Target Slew & Solar Wings"]


def mounted(pid, kind, label, xyz, parent, binding, rpy=(0, 0, 0), **kw):
    return part(pid, kind, xyz, rpy, label=label, connected_to=parent, binding=binding,
                metrics=dict(rate_hz=20., latency_ms=3., clock_skew_ms=1.2, drop_pct=0.), **kw)


def sample_id(n):
    return "-".join(("run", f"{n:03}"))


def sample_rig(n):
    fc = mounted("fc-core", "flight_controller", "Flight Controller", [0, 0, .02], None, "serial:///dev/ttyAMA0")
    box = mounted("compute-main", "compute_box", "Companion AI Box", [.01, 0, .078], "fc-core", "local://autonomy-runner")
    cam = mounted("cam-front", "camera", "Front Optical Camera", [.155, 0, -.022], "compute-main",
                  "csi://cam0", [0, -30, 0], fov_deg=68., range_m=.55)
    if n <= 2:
        chassis, name, span = "quadrotor", "Quadrotor · Dual-GNSS + Downward Cam", .65
        left = mounted("gnss-left", "gnss", "Port Mast GNSS", [-.055, .052, .135], "fc-core", "serial:///dev/ttyACM0")
        right = mounted("gnss-right", "gnss", "Starboard Mast GNSS", [-.055, -.052, .135], "compute-main", "serial:///dev/ttyACM1")
        parts = [fc, box, left, right, cam, mounted("battery", "battery", "Battery",
                 [0, 0, -.032], "fc-core", "power://main")]
        if n == 2:
            right.update(status="error", issue_title="Altitude jumped +36.7 m and 14.2% checksum loss",
                         issue_detail="Right receiver changed from sea-level (MSL) to ellipsoid height (HAE).")
            right["metrics"].update(rate_hz=6.2, latency_ms=33.2, clock_skew_ms=3.5, drop_pct=14.2)
            box.update(status="warn", issue_title="Clock +384 ms ahead of Flight Controller",
                       issue_detail="Companion timestamps exceed the 250 ms fusion limit.")
            box["metrics"].update(clock_skew_ms=384., latency_ms=48.6)
    elif n == 3:
        chassis, name, span = "ugv", "Rover · Sideways Navigation IMU", .95
        fc["mount_xyz_m"] = [0, 0, .198]
        box["mount_xyz_m"] = [-.14, 0, .206]
        cam["mount_xyz_m"] = [.41, 0, .145]
        parts = [fc, box, mounted("imu-nav", "imu", "Navigation IMU", [.14, 0, .195], "fc-core",
                 "spi://imu", [0, 0, 90], status="error", issue_title="IMU rotated +90°",
                 issue_detail="IMU forward points toward the left side of the chassis."),
                 mounted("lidar-top", "lidar", "Roof Lidar", [0, 0, .31], "compute-main",
                         "usb://lidar", fov_deg=360., range_m=4.), cam]
    elif n == 4:
        chassis, name, span = "usv", "Catamaran · Bow Survey Sonar", 1.4
        box.update(connected_to=None, mount_xyz_m=[-.07, 0, .27])
        parts = [box, mounted("gnss-mast", "gnss", "Mast GNSS", [-.088, 0, .76], "compute-main",
                 "serial://gnss", status="warn", issue_title="Mid-turn silence",
                 issue_detail="The receiver stopped reporting for 4.8 s."),
                 mounted("sonar-bow", "sonar", "Bow Sonar", [.35, 0, -.09], "compute-main",
                         "serial://sonar", [0, -45, 0], fov_deg=45., range_m=2.8),
                 mounted("radio-link", "radio", "Shore Radio", [-.088, .105, .53], "compute-main", "serial://radio")]
    else:
        chassis, name, span = "cubesat_6u_leo", "6U LEO CubeSat · ADCS + Deployable Solar Wings", .72
        pdb = mounted("pdb", "can_pdb_hub", "28V CAN Power Hub", [.02, 0, -.045], None, "power://bus")
        obc = mounted("obc", "sensor_hub_stm32_can", "ADCS / OBC Flight Computer", [.02, 0, .045], "pdb", "can://can0?node=1")
        parts = [
            pdb, obc,
            mounted("eps-bat", "battery", "LEO Li-Ion Pack", [.02, 0, -.015], "pdb", "power://bus28v"),
            mounted("wing-port", "solar_panel_deployable_6u", "Port 6U Solar Wing", [0, .23, .04], None, None),
            mounted("wing-stbd", "solar_panel_deployable_6u", "Starboard 6U Solar Wing", [0, -.23, .04], None, None),
            mounted("rw-triad", "reaction_wheel_3axis", "3-Axis Reaction Wheel", [-.105, 0, 0], "pdb", "can://can0?node=2"),
            mounted("mtq-rods", "magnetorquer_3axis", "3-Axis Magnetorquer", [.01, .075, 0], "obc", "i2c://0x32"),
            mounted("star-trk", "star_tracker_baffled", "Baffled Star Tracker", [.14, -.05, .02], "obc", "uart://telem1"),
            mounted("sband-tx", "sband_patch_transceiver", "S-Band Patch Transceiver", [.15, .05, -.04], "obc", "uart://telem2", [0, -90, 0]),
        ]
    return normalize_rig(dict(rig_id=f"survey-{n}", name=name, chassis=chassis, chassis_span_m=span,
                              authored_by="studio", updated_at_ms=EPOCH, parts=parts))


def flight(t):
    phase = max(0., t - 2) * .38
    return [9 * sin(phase), 4.5 * sin(2 * phase), min(22., 1.5 + 20.5 * (1-cos(min(t / 9.4, 1.) * pi)) / 2)]


def quad(t, fault, statuses):
    real = flight(t)
    ghost = flight(t + .384 if fault else t)
    ghost[2] = real[2] + (36.7 if fault else .06 * sin(t))
    if fault:
        statuses.update({"gnss-right": "error", "compute-main": "warn"})
    def attitude(at):
        phase = max(0., at - 2) * .38
        return [6 * sin(phase), 2 * sin(2 * phase), degrees(atan2(cos(2 * phase), cos(phase)))]
    return frame(t, real, ghost, real_rpy_deg=attitude(t), ghost_rpy_deg=attitude(t + (.384 if fault else 0)),
                 uncertainty_m=.4, signal_state="degraded" if fault else "ok",
                 part_statuses=statuses, guard_blocked=fault and t == 9.4)


def sample(n):
    rig = sample_rig(n)
    frames, events = [], []
    for i in range(91):
        t = i / 5
        statuses = {p["part_id"]: "ok" for p in rig["parts"]}
        if n <= 2:
            f = quad(t, n == 2 and t >= 4.2, statuses)
            if n == 2 and t >= 4.2:
                if t < 8:
                    f['vib'] = dict(dom_freq_hz=18, rms_mps2=4 + sin(t * 4))
                    f['act'] = dict(u_norm=[.7, .65, .7, .65])
                elif t < 11:
                    f['vib'] = dict(imu_clip_pct=3 + sin(t * 4))
                    f['ekf'] = dict(belief_xyz_m=[f['real_xyz_m'][0] + .5, f['real_xyz_m'][1], f['real_xyz_m'][2] + t - 8],
                                    belief_rpy_deg=f['real_rpy_deg'], cov_xyz_m2=[.008, .002, .022], nis_max=6)
                elif t < 15:
                    f['vib'] = dict(phase_lag_deg=65 + 20 * sin(t * 4))
                    f['act'] = dict(u_norm=[1, .35, .9, .3], sat_pct=25, ceiling_flags=[True, False, False, False])
                else:
                    f['channels'] = dict(jello=1 + .8 * cos(t * 3), occluded=int(t > 17), clock_skew_ms=384)
                    f['vib'] = dict(phase_lag_deg=15 + 25 * (t - 15))
            if n == 2 and t == 4.2:
                event(events, f, "DATUM_SHIFT", "gnss-right", "Altitude jumped +36.7 m (HAE vs MSL)",
                      "The height reference changed at the swap. Checksum loss reached 14.2%.",
                      "Convert HAE to MSL using the receiver's geoid separation.", "error")
                event(events, f, "CLOCK_SKEW", "compute-main", "Planner clock leads by 384 ms",
                      "The planner leads the fused reference track into each turn.", "Align both clock bases.")
            if f["guard_blocked"]:
                event(events, f, "SAFETY_CAGE_BLOCK", "compute-main", "Safety Cage blocked climb above 22.0 m",
                      "At 9.4 s the planner requested a climb using the shifted estimate. The simulated reference altitude was clamped to 22.0 m.",
                      "Correct the altitude reference and replay the climb.", "error", [*f["real_xyz_m"][:2], 22.])
        elif n == 3:
            a = min(t * .14, 1.57)
            ghost = [7 * sin(a), 7 * (1 - cos(a)), .15]
            # Rotate the physical motion left and stop it at the first divergent step.
            b = min(t, 2.) * .14
            real = [-7 * (1 - cos(b)), 7 * sin(b), .15]
            statuses["imu-nav"] = "error"
            f = frame(t, real, ghost, real_rpy_deg=[0, 0, 90 + degrees(b)], ghost_rpy_deg=[0, 0, degrees(a)],
                      guard_blocked=t >= 2, part_statuses=statuses)
            if t == 0:
                event(events, f, "MOUNT_ORIENTATION", "imu-nav", "Navigation IMU points left",
                      "The +90° mount maps forward travel to the left axis.", "Compare mount_rpy_deg with the body axes.", "error")
            if t == 2:
                event(events, f, "SAFETY_CAGE_BLOCK", "imu-nav", "Divergence exceeded 2.5 m",
                      "The simulated rover stopped at the divergence limit.", "Account for the IMU mount before replay.", "error")
        elif n == 4:
            a = t * .18
            real = [8 * sin(a), 5 * (1-cos(a)), .15]
            silent = 6 <= t <= 10.8
            progress = 0.
            if silent:
                progress = (t - 6) / 4.8
            elif t > 10.8:
                progress = max(0., 1. - (t - 10.8) / 1.2)
            statuses["gnss-mast"] = "silent" if silent else "ok"
            yaw = degrees(atan2(5 * sin(a), 8 * cos(a)))
            f = frame(t, real, [real[0] + progress, real[1] - .8 * progress, real[2]],
                      real_rpy_deg=[0, 0, yaw], ghost_rpy_deg=[0, 0, yaw],
                      uncertainty_m=round(.4 + 4.4 * progress, 3), signal_state="silent" if silent else "ok",
                      part_statuses=statuses)
            if t == 6:
                event(events, f, "SILENCE_WINDOW", "gnss-mast", "4.8 s without a GNSS fix",
                      "Uncertainty grew from 0.4 m to 4.8 m during the turn.", "Inspect sensor receipts from 6.0 to 10.8 s.")
        else:
            s = (1. - cos(min(t / 14., 1.) * pi)) / 2.
            real = [round(1.6 * sin(t * .18), 4), round(.8 * (1. - cos(t * .18)), 4), round(.6 + .25 * sin(t * .24), 4)]
            rpy_ref = [round(14. * sin(s * pi), 3), round(-18. * s, 3), round(24. * s, 3)]
            rpy_real = [round(rpy_ref[0] - .35 * sin(t * .7), 3), round(rpy_ref[1] + .28 * cos(t * .6), 3), round(rpy_ref[2] - .22 * sin(t * .5), 3)]
            f = frame(t, real, real, real_rpy_deg=rpy_real, ghost_rpy_deg=rpy_ref,
                      uncertainty_m=.04, signal_state="ok", part_statuses=statuses)
        frames.append(f)
    headlines = ["The two MSL tracks stay within 0.15 m throughout the flight.",
                 "Right GNSS height jumped +36.7 m. The cage blocked a climb at 9.4 s.",
                 "The +90° IMU mount caused sideways travel and a divergence block.",
                 "Mast GNSS fell silent mid-turn. Position uncertainty reached 4.8 m.",
                 "LVLH nadir-to-target slew holds <0.5° pointing error with continuous MTQ desaturation."]
    return make_run(f"Run #{n:02} · {TITLES[n-1]}", rig, frames, events, headline=headlines[n-1],
                    comparison=sample_comparison(n), baseline=sample_id(1) if n == 2 else None, run_id=sample_id(n), created=EPOCH + 5000 * (n-1))
