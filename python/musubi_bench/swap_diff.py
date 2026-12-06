"""Compare two immutable bench views using the same rules for every source."""


def number(value):
    return type(value) in (float, int)


def change(before, after, *, percent=False):
    delta = None
    if number(before) and number(after):
        if percent:
            if before:
                delta = round(100 * (after - before) / before, 2)
        else:
            delta = round(after - before, 3)
    return {"before": before, "after": after, "delta_pct" if percent else "delta": delta}


def finding(kind, severity, field, before, after, hint, delta=None):
    return dict(
        kind=kind,
        severity=severity,
        field=field,
        before=before,
        after=after,
        delta=delta if delta is not None else f"{before} → {after}",
        hint=hint,
    )


def status(findings):
    if any(f["severity"] == "error" for f in findings):
        return "REGRESSED"
    return "WARN" if findings else "UNCHANGED"


def crc_pct(node):
    passed, failed = node.get("crc_verified"), node.get("crc_failed")
    if number(passed) and number(failed) and passed + failed:
        return round(failed * 100 / (passed + failed), 3)
    return None


def node_diff(old, new):
    node = new or old
    findings = []
    result = dict(node_id=node["node_id"], label=node["label"], findings=findings, metrics={})
    if old is None or new is None:
        added = old is None
        result["change_status"] = "ADDED" if added else "REMOVED"
        findings.append(
            finding(
                "NODE_" + result["change_status"],
                "warn" if added else "error",
                "node_id",
                None if added else node["node_id"],
                node["node_id"] if added else None,
                "Check the adapter source and platform IDs against the wiring list.",
            )
        )
        return result

    def report(kind, field, hint, severity="error", delta=None):
        findings.append(finding(kind, severity, field, old.get(field), new.get(field), hint, delta))

    metrics = result["metrics"]
    for key in ("rate_hz", "jitter_ms", "clock_skew_ms", "sigma_m"):
        metrics[key] = change(old.get(key), new.get(key), percent=key == "rate_hz")
    metrics["crc_fail_pct"] = change(crc_pct(old), crc_pct(new))
    if old["alt_datum"] != new["alt_datum"]:
        offset = change(old["fields"].get("alt_m"), new["fields"].get("alt_m"))["delta"]
        delta = f"{old['alt_datum']} → {new['alt_datum']}"
        if offset is not None:
            delta += f" ({offset:+.1f}m)"
        report(
            "DATUM_MISMATCH",
            "alt_datum",
            "Check geoid separation and configure the receiver or adapter height datum.",
            delta=delta,
        )
    if old["units"] != new["units"]:
        old_u = old["units"] if isinstance(old["units"], dict) else {"value": old["units"]}
        new_u = new["units"] if isinstance(new["units"], dict) else {"value": new["units"]}
        changed_keys = [k for k in sorted(set(old_u) | set(new_u)) if old_u.get(k) != new_u.get(k)]
        before_u = ", ".join(f"{k}: {old_u.get(k, 'missing')}" for k in changed_keys)
        after_u = ", ".join(f"{k}: {new_u.get(k, 'missing')}" for k in changed_keys)
        delta_u = ", ".join(f"{k}: {old_u.get(k, 'missing')} → {new_u.get(k, 'missing')}" for k in changed_keys)
        findings.append(
            finding(
                "UNIT_MISMATCH",
                "error",
                "units",
                before_u,
                after_u,
                "Compare the sensor datasheet and adapter unit conversions.",
                delta_u,
            )
        )
    if old["clock_basis"] != new["clock_basis"]:
        report(
            "CLOCK_BASIS_CHANGED",
            "clock_basis",
            "Check the timestamp source and GNSS time synchronization.",
            "warn",
        )
    skew, prior = new["clock_skew_ms"], old["clock_skew_ms"]
    if number(skew) and (abs(skew) > 100 or (number(prior) and abs(skew) - abs(prior) > 50)):
        report(
            "CLOCK_SKEW_GROWTH",
            "clock_skew_ms",
            "Check PPS wiring and companion clock synchronization.",
            "warn",
        )
    crc = metrics["crc_fail_pct"]
    if crc["delta"] is not None and crc["delta"] > 0:
        findings.append(
            finding(
                "CRC_FAILURE_SPIKE",
                "error",
                "crc_fail_pct",
                crc["before"],
                crc["after"],
                "Match baud and parity at both ends. Check ground and serial wiring.",
                crc["delta"],
            )
        )
    rate = metrics["rate_hz"]["delta_pct"]
    if rate is not None and rate < -20:
        report("RATE_DROP", "rate_hz", "Check sensor output rate, serial bandwidth and dropped frames.")
    jitter = metrics["jitter_ms"]["delta"]
    if jitter is not None and jitter > 10 and new["jitter_ms"] > 2 * old["jitter_ms"]:
        report(
            "JITTER_SPIKE", "jitter_ms", "Inspect buffering, bus contention and companion scheduling.", "warn"
        )
    if number(old["sigma_m"]) and (new["sigma_m"] is None or "field-missing:sigma" in new["mark_reasons"]):
        metrics["sigma_m"]["delta"] = "missing → DEGRADED"
        report("SIGMA_LOST", "sigma_m", "Enable receiver accuracy output and map uncertainty to sigma_m.")
    ranks = {"OK": 0, "DEGRADED": 1, "STALE": 2, "ABSENCE": 3, "INVALID": 3}
    if ranks.get(new["mark"], 0) > ranks.get(old["mark"], 0):
        report("MARK_DEGRADED", "mark", "Inspect the sensor MARK reasons and the last accepted sample.")
    result["change_status"] = status(findings)
    return result


def module_diff(old, new):
    findings = []
    result = dict(
        available=bool(new.get("available")),
        module_id=new.get("module_id") or old.get("module_id"),
        before_version=old.get("active_version"),
        after_version=new.get("active_version"),
        findings=findings,
        change_status="UNCHANGED",
    )
    if new.get("chain_valid") is False and old.get("chain_valid") is not False:
        findings.append(
            finding(
                "CHAIN_BROKEN",
                "error",
                "chain_valid",
                old.get("chain_valid"),
                False,
                "Inspect the first invalid provenance record before using module output.",
            )
        )
    if old.get("available") != new.get("available") or old.get("module_id") != new.get("module_id"):
        if old.get("available") or new.get("available"):
            findings.append(
                finding(
                    "MODULE_CHANGED",
                    "warn",
                    "module_id",
                    old.get("module_id"),
                    new.get("module_id"),
                    "Check the active module and its configured state directory.",
                )
            )
    else:

        def active(module):
            return next(
                (v for v in module.get("versions", []) if v["version"] == module.get("active_version")), {}
            )

        a, b = active(old), active(new)
        for field, kind, severity, factor, hint in (
            (
                "p95_ms",
                "LATENCY_REGRESSION",
                "error",
                1.5,
                "Compare slow runs with the frame budget and check processor load.",
            ),
            (
                "peak_rss_mib",
                "MEMORY_SPIKE",
                "warn",
                1.5,
                "Check peak resident memory against available companion RAM.",
            ),
            (
                "degraded_rate",
                "PROVENANCE_DEGRADED",
                "warn",
                1,
                "Inspect degraded runs for missing uncertainty or input fields.",
            ),
            ("fail_rate", "FAILURE_RATE_GROWTH", "warn", 1, "Review module errors for the active version."),
        ):
            x, y = a.get(field), b.get(field)
            if number(x) and number(y) and y > factor * x:
                findings.append(finding(kind, severity, field, x, y, hint, change(x, y)["delta"]))
    result["change_status"] = status(findings)
    return result


def compare(baseline, current):
    pinned = current["baseline"]
    old = {n["node_id"]: n for n in baseline["nodes"]} if baseline else {}
    new = {n["node_id"]: n for n in current["nodes"]}
    rows = [node_diff(old.get(k), new.get(k)) for k in sorted(old.keys() | new.keys())] if baseline else []
    module = module_diff((baseline or current)["module_bench"], current["module_bench"])
    findings = [f for row in [*rows, module] for f in row["findings"]]
    errors = sum(f["severity"] == "error" for f in findings)
    warnings = len(findings) - errors
    verdict = (
        "NO_BASELINE"
        if not baseline
        else ("REGRESSION_DETECTED" if errors else "WARNINGS" if warnings else "NOMINAL_MATCH")
    )
    return dict(
        schema="musubi.bench.swap-diff/1",
        has_baseline=bool(baseline),
        baseline_label=pinned["label"],
        baseline_pinned_at_ms=pinned["pinned_at_ms"],
        compared_at_ms=current["server_time_ms"],
        verdict=verdict,
        regressions_count=errors,
        warnings_count=warnings,
        node_diffs=rows,
        module_diff=module,
    )
