"""Synthetic sensor rigs. All signals are functions of the scenario clock."""

import hashlib
import math

SCENARIOS = [
    dict(
        id="edge_mcu_x3_compute",
        label="Companion + 3× Edge GNSS/IMU Bench",
        summary="3 serial sensor nodes — ttyACM1 baud/CRC fault, MSL→HAE datum shift & module v2 latency spike",
    ),
    dict(
        id="quad_gnss_swap",
        label="Quadrotor GNSS Swap (M9N → F9P)",
        summary="MAVLink + ROS2 bridge — +384ms companion clock skew, missing sigma_m DEGRADED & EKF gate risk",
    ),
    dict(
        id="ocean_ctd_cast",
        label="USV + 168B Ocean VerticalProfile",
        summary="NMEA-0183 + CTD cast over intermittent acoustic link with WAL buffering & burst replay",
    ),
]
STAGES = [
    dict(id=key, key=str(i), label=f"{i} · {label}")
    for i, (key, label) in enumerate(
        (
            ("clean_baseline", "Clean Pre-Swap Rig"),
            ("after_swap_faults", "Post-Swap Faults"),
            ("ddil_link_cut", "Link Cut (WAL Hold)"),
            ("wal_recovery", "Link Restored (Replay)"),
        ),
        1,
    )
]


def digest(value):
    return "sha256:" + hashlib.sha256(value.encode()).hexdigest()


def cast_curve(seconds=0):
    depths = list(range(0, 81, 4))
    fractions = [1 / (1 + math.exp(-(z - 24) / 5)) for z in depths]
    return dict(
        datum="sea_surface",
        cast_id="coastal-017",
        depths_m=depths,
        temp_c=[
            round(22 - 12 * f + 0.1 * math.sin(seconds / 24 + z / 8), 2) for z, f in zip(depths, fractions)
        ],
        salinity_psu=[round(32.6 + 2.15 * f, 2) for f in fractions],
        qc_flags=["probably_bad" if z == 32 else "good" for z in depths],
        summary_bytes=168,
    )


# Each row describes an actual sampling channel in the synthetic rig.
RIGS = {
    "edge_mcu_x3_compute": [
        ("edge-gnss-01", "Sensor #1 · Bow GNSS/IMU", "serial:///dev/ttyACM0 @ 115200", "NMEA-0183", 10),
        ("edge-gnss-02", "Sensor #2 · Starboard GNSS/IMU", "serial:///dev/ttyACM1 @ 115200", "NMEA-0183", 10),
        ("edge-gnss-03", "Sensor #3 · Stern GNSS/IMU", "serial:///dev/ttyACM2 @ 115200", "NMEA-0183", 10),
        ("companion-imu", "Companion · Fused IMU", "local://imu", "ROS2", 22),
    ],
    "quad_gnss_swap": [
        ("quad-gnss", "Quad GNSS", "serial:///dev/ttyS1", "PX4 MAVLink", 10),
        ("quad-vio", "Companion · Visual odometry", "local://vio", "ROS2", 30),
    ],
    "ocean_ctd_cast": [
        ("usv-nav", "USV · Surface navigation", "serial:///dev/ttyS0", "NMEA-0183", 5),
        ("ctd-cast", "CTD · Conductivity, temperature & depth", "local://ctd", "VerticalProfile", 2),
    ],
}


def sample_node(row, i, scenario, faulty, t, now):
    node_id, label, transport, protocol, rate = row
    quad = node_id == "quad-gnss"
    ctd = node_id == "ctd-cast"
    changed = faulty and (node_id == "edge-gnss-02" or quad or ctd)
    skewed = faulty and (node_id == "edge-gnss-03" or quad)
    datum = "HAE" if changed and not ctd else "MSL"
    if ctd:
        datum = "sea_surface"
    crc_fraction = 0.142 if changed and node_id == "edge-gnss-02" else 0
    if crc_fraction:
        rate = 6.2
    jitter = 34.2 if changed else 1.8
    skew = (380 if quad else 384) if skewed else 3.2
    reasons = []
    if changed:
        reasons = ["field-missing:sigma"]
        if crc_fraction:
            reasons += ["serial-crc", "datum-shift"]
        if quad:
            reasons.append("ekf-innovation-warning")
    if skewed:
        reasons.append("clock-skew")
    mark = "DEGRADED" if reasons else "OK"
    if node_id == "edge-gnss-03" and skewed:
        mark = "STALE"
    times = [t - (150 - k) * 0.2 for k in range(151)]
    primary = [
        round(12.4 + i * 0.2 + 0.25 * math.sin(u / 6 + i) + (36.7 if datum == "HAE" else 0), 3) for u in times
    ]
    profile = cast_curve(t) if ctd else None
    fields = dict(
        lat_deg=round(35.628412 + 0.00008 * math.sin(t / 8), 7),
        lon_deg=round(139.774519 + 0.0001 * math.cos(t / 8), 7),
        alt_m=primary[-1],
        speed_mps=round(1.82 + 0.07 * math.sin(t / 4), 2),
        hdop=1.8 if changed else 0.9,
        vbat_v=round(4.98 + 0.012 * math.sin(t), 3),
    )
    units = dict(lat="deg", lon="deg", alt=f"m ({datum})", speed="m/s")
    primary_label = f"alt_m ({datum})"
    if quad:
        fields.update(receiver="F9P" if changed else "M9N", ekf_innovation_ratio=1.42 if changed else 0.31)
    if profile:
        primary = [round(16.0 + 0.1 * math.sin(u / 24 + 3), 2) for u in times]
        fields = dict(depth_m=24, temp_c=primary[-1], salinity_psu=profile["salinity_psu"][6])
        units = dict(depth="m", temperature="deg C", salinity="PSU")
        primary_label = "temp_c at 24 m"
    count = int(1000 + t * rate)
    failed = round(count * crc_fraction)
    rates = [
        round(rate + (0.28 * math.sin(u * 1.4 + i) if crc_fraction else 0.03 * math.sin(u / 3 + i)), 2)
        for u in times
    ]
    jitters = [round(jitter + (3.2 if changed else 0.14) * math.sin(u * 0.9 + i), 2) for u in times]
    skews = [round(skew + (4.5 if skewed else 0.38) * math.sin(u / 2 + i), 2) for u in times]
    return dict(
        node_id=node_id,
        label=label,
        protocol=protocol,
        transport=transport,
        domain="air" if scenario == "quad_gnss_swap" else "subsurface" if ctd else "surface",
        mark=mark,
        mark_reasons=reasons,
        rate_hz=rate,
        jitter_ms=jitters[-1],
        age_ms=int(t * 1000 % (1000 / rate)) + (384 if mark == "STALE" else 0),
        crc_verified=count - failed,
        crc_failed=failed,
        clock_basis="gnss_utc",
        clock_skew_ms=skews[-1],
        alt_datum=datum,
        units=units,
        sigma_m=None if changed else 1.4,
        sequence_gaps=failed,
        last_digest=digest(f"{node_id}/{count}/{changed}"),
        fields=fields,
        vertical_profile=profile,
        series=dict(
            timestamps_ms=[now - (150 - k) * 200 for k in range(151)],
            rate_hz=rates,
            jitter_ms=jitters,
            clock_skew_ms=skews,
            primary_value=primary,
            primary_label=primary_label,
        ),
    )


def module_sample(faulty, t):
    old, new = "1.0.0", "2.0.0"
    version = new if faulty else old
    versions = [
        dict(
            version=old,
            status="standby" if faulty else "active",
            p50_ms=14.2,
            p95_ms=19.8,
            peak_rss_mib=68.4,
            fail_rate=0.0,
            degraded_rate=0.0,
        )
    ]
    if faulty:
        versions.append(
            dict(
                version=new,
                status="active",
                p50_ms=48.6,
                p95_ms=96.3,
                peak_rss_mib=194.2,
                fail_rate=0.04,
                degraded_rate=0.35,
            )
        )
    count = 84 + int(t * 2)
    runs = []
    for n in range(count, count - 8, -1):
        degraded = faulty and n % 3 == 0
        runs.append(
            dict(
                run_id="-".join(("run", f"{n:04}")),
                version=version,
                wall_ms=round((91 if degraded else 49 if faulty else 14) + math.sin(n), 1),
                peak_rss_mib=192 if faulty else 68,
                status="degraded" if degraded else "succeeded",
                reason="field-missing:sigma" if degraded else None,
                input_digest=digest(f"in/{n}"),
                output_digest=digest(f"{version}/{n}"),
            )
        )
    return dict(
        available=True,
        module_id="altitude-estimator",
        active_version=version,
        previous_version=old if faulty else None,
        chain_valid=True,
        records_count=count,
        versions=versions,
        recent_runs=runs,
    )


class SampleRig:
    def __init__(self, scenario, start):
        if scenario not in RIGS:
            raise ValueError("unknown scenario")
        self.scenario = scenario
        self.stage = "after_swap_faults"
        self.since = self.start = start
        self.queued = self.replayed = self.dropped = 0

    def wal(self, at):
        seconds = max(0, at - self.since)
        queued, replayed, dropped = self.queued, self.replayed, self.dropped
        state = "ONLINE"
        if self.stage == "ddil_link_cut":
            state = "BUFFERING_DDIL"
            queued += int(seconds * 30)
            dropped += max(0, queued - 10000)
            queued = min(10000, queued)
        elif self.stage == "wal_recovery":
            drained = min(queued, int(seconds * 75))
            queued -= drained
            replayed += drained
            state = "REPLAYING" if queued else "ONLINE"
        return dict(
            queued_count=queued,
            replayed_total=replayed,
            dropped_total=dropped,
            capacity=10000,
            link_state=state,
        )

    def set_stage(self, stage, at):
        if stage not in {row["id"] for row in STAGES}:
            raise ValueError("unknown stage")
        if stage == self.stage:
            return
        wal = self.wal(at)
        self.queued = wal["queued_count"]
        self.replayed = wal["replayed_total"]
        self.dropped = wal["dropped_total"]
        if stage in ("clean_baseline", "after_swap_faults"):
            self.queued = self.replayed = self.dropped = 0
        elif stage == "wal_recovery" and self.stage != "ddil_link_cut" and not self.queued:
            self.queued = 120
        elif stage == "ddil_link_cut":
            self.queued = max(1, self.queued)
        self.stage, self.since = stage, at

    def read(self, at, now, clean=False):
        t = max(0, at - self.start)
        faulty = not clean and self.stage != "clean_baseline"
        nodes = [
            sample_node(row, i, self.scenario, faulty, t, now) for i, row in enumerate(RIGS[self.scenario])
        ]
        events = []
        for node in nodes:
            for reason in node["mark_reasons"]:
                code, title, hint = {
                    "datum-shift": (
                        "DATUM_SHIFT",
                        "Altitude datum shifted MSL → HAE (+36.7 m)",
                        "Geoid separation unapplied after receiver swap",
                    ),
                    "serial-crc": (
                        "CRC_FAILURE_SPIKE",
                        "14.2% of serial frames failed checksum",
                        f"{node['transport']} framing errors rising",
                    ),
                    "field-missing:sigma": (
                        "SIGMA_LOST",
                        "Sensor no longer supplies uncertainty",
                        "Marked DEGRADED because sigma_m is absent",
                    ),
                    "clock-skew": (
                        "CLOCK_SKEW_GROWTH",
                        f"Clock skew +{node['clock_skew_ms']:.0f} ms exceeds ±250 ms EKF gate",
                        "Check PPS wiring and companion time sync",
                    ),
                    "ekf-innovation-warning": (
                        "EKF_WARNING",
                        "Position innovation ratio exceeds 1.00",
                        "Downstream estimator rejecting GNSS fusion",
                    ),
                }[reason]
                events.append(
                    dict(
                        id=f"{node['node_id']}/{code}",
                        time_ms=now - int((at - self.since) * 1000),
                        severity="error" if reason == "datum-shift" else "warn",
                        node_id=node["node_id"],
                        code=code,
                        title=title,
                        detail=f"{node['label']} · {hint}",
                    )
                )
        return nodes, self.wal(at), events, module_sample(faulty, t)
