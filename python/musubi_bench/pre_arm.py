"""Summarize the bench evidence available for one saved replay."""


def pre_arm(source, static, events, frames, audit=None):
    checks = []

    def check(key, label, status, detail, findings=()):
        if findings:
            status = "fail" if status == "fail" or any(e["severity"] == "error" for e in findings) else "warn"
            detail = " ".join(dict.fromkeys(e["detail"] for e in findings))
        checks.append(dict(id=key, label=label, status=status, detail=detail))

    clearance = [e for e in static if e["kind"] == "ROTOR_INTERFERENCE" or
                 (e["kind"] == "MOUNT_WARNING" and "overlaps" in e["detail"])]
    check("clearance", "Rotor & mount clearance", "fail" if clearance else "pass", "Modeled mounts clear.", clearance)
    check("balance", "Thrust margin & CoG balance", "pass", "Mass and lift within modeled limits.",
          [e for e in static if e["kind"] in ("THRUST_SHORTFALL", "COG_IMBALANCE")])
    check("ports", "Wiring & host bus ports", "pass", "Wiring fits host ports.",
          [e for e in static if e["kind"] == "PORT_EXHAUSTED"
           or (e["kind"] == "MOUNT_WARNING" and "wiring destination" in e["detail"])])
    synced = audit and audit["passed"] and audit["complete"]
    check("fc_sync", "FC parameter / frame sync", "pass" if synced else "pending",
          "Saved parameters meet the rig checks." if synced else "Awaiting a complete parameter check.",
          [e for e in events if e["kind"].startswith("PARAM_")])

    stream = [e for e in events if e["kind"] not in ("ROTOR_INTERFERENCE", "MOUNT_WARNING", "THRUST_SHORTFALL",
              "COG_IMBALANCE", "PORT_EXHAUSTED") and not e["kind"].startswith("PARAM_")]
    status, detail = "pass", "Evaluated the supplied replay poses and signal states."
    if source == "rig_inspection":
        status, detail = "pending", "Awaiting bench observations."
    elif all(f["signal_state"] == "silent" for f in frames) or any(e["kind"] == "ADAPTER_NEEDED" for e in stream):
        status, detail = "fail", "No usable position stream."
    elif any("error" in f["part_statuses"].values() for f in frames):
        status, detail = "fail", "A part reported an error in the replay."
    elif any(f["signal_state"] != "ok" or any(v != "ok" for v in f["part_statuses"].values()) for f in frames):
        status, detail = "warn", "Degraded signal or part status in the replay."
    elif source in ("log_drop", "node"):
        status, detail = "pending", "Position stream available. Attitude sign needs an independent observation."
    check("stream", "Sensor stream & attitude sign", status, detail, stream)
    result = "NO_GO" if any(c["status"] == "fail" for c in checks) else (
        "PROPS_OFF_CHECK_NEEDED" if source == "rig_inspection" else "READY")
    return dict(status=result, checks=checks)
