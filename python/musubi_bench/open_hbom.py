"""Offline component dependency screening. Synthetic policies require human signoff."""

import argparse
import json
import math
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from pathlib import Path

from .mechanism_graph import I, Z, _bounds, _tree, evaluate_configuration_space_drc


def _report(**data):
    data.update(
        advisory_only=True,
        legal_determination=False,
        human_compliance_signoff_required=True,
    )
    return data


def _canonical(v):
    return json.dumps(
        v, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def _graph(hbom):
    parts = {p["instance_id"]: p for p in hbom["components"]}
    if (
        not parts
        or len(parts) != len(hbom["components"])
        or any(not isinstance(k, str) or not k for k in parts)
    ):
        raise ValueError("missing or duplicate component")
    edges = {k: p.get("depends_on", []) for k, p in parts.items()}
    if any(
        not isinstance(v, list) or len(set(v)) != len(v) or set(v) - parts.keys()
        for v in edges.values()
    ):
        raise ValueError("invalid dependency")
    return parts, edges


def import_cyclonedx(doc):
    """Preserve source extensions and distinguish document references from instances."""
    if doc.get("bomFormat") != "CycloneDX" or doc.get("specVersion") != "1.6":
        raise ValueError("expected CycloneDX 1.6")
    components = []
    refs = {}

    def collect(c, parent=None):
        ref = c["bom-ref"]
        if (
            not isinstance(ref, str)
            or not ref
            or ref in refs
            or c["type"] not in {"device", "firmware"}
        ):
            raise ValueError("invalid component type or duplicate reference")
        p = {
            "instance_id": ref,
            "bom_ref": ref,
            "name": c["name"],
            "type": c["type"],
            "depends_on": [],
            "properties": [],
        }
        seen = set()
        for prop in c.get("properties", []):
            key = prop["name"].removeprefix("musubi:")
            if prop["name"].startswith("musubi:") and key in ATTRIBUTES | {
                "instance_id"
            }:
                if key in seen:
                    raise ValueError("duplicate component property")
                seen.add(key)
                p[key] = (
                    prop["value"] if key == "instance_id" else json.loads(prop["value"])
                )
            else:
                p["properties"].append(deepcopy(prop))
        if "version" in c:
            p["version"] = c["version"]
        if parent is not None:
            p["parent_instance"] = parent
        components.append(p)
        refs[ref] = p
        for child in c.get("components", []):
            collect(child, p["instance_id"])

    for c in doc["components"]:
        collect(c)
    seen = set()
    for d in doc.get("dependencies", []):
        ref = d["ref"]
        if ref in seen or ref not in refs or set(d.get("dependsOn", [])) - refs.keys():
            raise ValueError("duplicate or unresolved dependency")
        seen.add(ref)
        refs[ref]["depends_on"] = [
            refs[v]["instance_id"] for v in d.get("dependsOn", [])
        ]
    result = _report(components=components, source_document=deepcopy(doc))
    _graph(result)
    return result


ATTRIBUTES = {
    "supplier",
    "tags",
    "cost",
    "lead_days",
    "forbidden_uses",
    "UN38.3",
    "ISO_24113",
    "heritage",
    "part_number",
    "battery",
    "orbital",
}


def export_cyclonedx(hbom):
    parts, edges = _graph(hbom)
    doc = deepcopy(hbom.get("source_document", {}))
    original = {}

    def index(c):
        original[c["bom-ref"]] = c
        for child in c.pop("components", []):
            index(child)

    for c in doc.get("components", []):
        index(c)
    deps = {d["ref"]: d for d in doc.get("dependencies", [])}
    refs = {k: p.get("bom_ref", k) for k, p in parts.items()}
    doc.update(bomFormat="CycloneDX", specVersion="1.6", components=[], dependencies=[])
    doc.setdefault("version", 1)
    entries = {}
    for k, p in parts.items():
        ref = refs[k]
        c = original.get(ref, {})
        c.update(
            {"bom-ref": ref, "type": p.get("type", "device"), "name": p.get("name", k)}
        )
        if "version" in p:
            c["version"] = p["version"]
        c["properties"] = (
            deepcopy(p.get("properties", []))
            + [{"name": "musubi:instance_id", "value": k}]
            + [
                {"name": "musubi:" + key, "value": _canonical(p[key]).decode()}
                for key in sorted(ATTRIBUTES & p.keys())
            ]
        )
        entries[k] = c
        doc["dependencies"].append(
            dict(deps.get(ref, {}), ref=ref, dependsOn=[refs[v] for v in edges[k]])
        )
    for k, p in parts.items():
        parent = p.get("parent_instance")
        if parent is None:
            doc["components"].append(entries[k])
        elif parent in entries:
            entries[parent].setdefault("components", []).append(entries[k])
        else:
            raise ValueError("unknown container")
    if len(import_cyclonedx(doc)["components"]) != len(parts):
        raise ValueError("containment cycle")
    return _report(document=doc)


def map_spdx_3_0_1(hbom):
    """Mapping fragments, not a complete JSON-LD document."""
    parts, edges = _graph(hbom)
    elements = []
    loss = []
    for k, p in parts.items():
        elements.append(
            {
                "type": "software_Package"
                if p.get("type") == "firmware"
                else "Element",
                "spdxId": k,
                "name": p.get("name", k),
            }
        )
        mapped = {"name", "instance_id", "depends_on", "type", "parent_instance"}
        if p.get("type") == "firmware":
            elements[-1]["software_primaryPurpose"] = "firmware"
            if "version" in p:
                elements[-1]["software_packageVersion"] = p["version"]
                mapped.add("version")
        lost = sorted(p.keys() - mapped)
        if p.get("type") != "firmware":
            lost.append("device classification")
        if lost:
            loss.append({"instance_id": k, "unmapped": lost})
    return _report(
        version="3.0.1",
        elements=elements,
        relationships=[
            {"from": k, "relationshipType": "dependsOn", "to": v}
            for k, v in edges.items()
            if v
        ]
        + [
            {"from": p["parent_instance"], "relationshipType": "contains", "to": [k]}
            for k, p in parts.items()
            if "parent_instance" in p
        ],
        loss_report=loss,
        complete_document=False,
    )


def rule_templates():
    return _report(
        templates={
            k: {
                "see_through": ["synthetic_restricted", k + "_review"],
                "de_minimis_tag": k + "_fraction",
                "de_minimis_pct": None,
            }
            for k in ("Wassenaar42", "US", "EU", "UK", "JP")
        }
    )


def _number(x):
    if type(x) not in (int, float) or not math.isfinite(x) or x < 0:
        raise ValueError("expected nonnegative quantity")
    return x


def evaluate_open_hbom_drc(hbom, policy=None, *, vault=None):
    parts, edges = _graph(hbom)
    edges = {k: list(v) for k, v in edges.items()}
    for k, p in parts.items():
        parent = p.get("parent_instance")
        if parent is not None:
            if parent not in parts:
                raise ValueError("unknown container")
            if k not in edges[parent]:
                edges[parent].append(k)
    rules = dict(policy or {})
    if vault is not None:
        rules.update(json.loads(Path(vault).read_text(encoding="utf8")))
    if "template" in rules:
        rules = {**rule_templates()["templates"][rules["template"]], **rules}
    roots = sorted(parts.keys() - set().union(*edges.values()))
    findings = []
    closure = {}
    paths = {}
    active = set()

    def issue(code, **values):
        findings.append(dict(code="DRC_HBOM_" + code, **values))

    def visit(k):
        if k in active:
            raise ValueError("cyclic dependency")
        if k in closure:
            return
        active.add(k)
        for d in edges[k]:
            visit(d)
        active.remove(k)
        closure[k] = {k}.union(*(closure[d] for d in edges[k]))
        delay, path = max((paths[d] for d in edges[k]), default=(0, []))
        paths[k] = (_number(parts[k].get("lead_days", 0)) + delay, [k] + path)

    for k in parts:
        visit(k)
    flagged = set(rules.get("see_through", ["synthetic_restricted"]))
    for k, p in parts.items():
        hits = sorted(
            d for d in closure[k] if flagged.intersection(parts[d].get("tags", []))
        )
        if hits:
            issue("SEE_THROUGH", instance_id=k, sources=hits)
        if rules.get("end_use") in p.get("forbidden_uses", []):
            issue("END_USE_CONFLICT", instance_id=k)
        for key, trigger in [("UN38.3", "battery"), ("ISO_24113", "orbital")]:
            if (p.get(trigger) or key in p or rules.get(trigger)) and p.get(
                key
            ) is not True:
                issue(
                    "TRANSPORT" if trigger == "battery" else "ORBITAL",
                    instance_id=k,
                    flag=key,
                )
    suppliers = defaultdict(set)
    tiers = edges[roots[0]] if len(roots) == 1 else roots
    for k in tiers:
        for d in closure[k] - {k}:
            if parts[d].get("supplier"):
                suppliers[parts[d]["supplier"]].add(k)
    for supplier, ids in sorted(suppliers.items()):
        if len(ids) > 1:
            issue("SUBTIER_SPOF", supplier=supplier, branches=sorted(ids))
    delay, path = max(paths[k] for k in roots)
    missing = sorted(k for k, p in parts.items() if "lead_days" not in p)
    if delay > rules.get("max_lead_days", math.inf):
        issue("LEAD_TIME_PATH", days=delay, path=path)
    pct = None
    threshold = rules.get("de_minimis_pct")
    if threshold is not None:
        total = (
            sum(_number(p["cost"]) for p in parts.values())
            if all("cost" in p for p in parts.values())
            else 0
        )
        if not total:
            issue("FRACTION_UNKNOWN")
        else:
            tag = rules.get("de_minimis_tag", "synthetic_fraction")
            pct = (
                100
                * sum(p["cost"] for p in parts.values() if tag in p.get("tags", []))
                / total
            )
            if pct > _number(threshold):
                issue("DE_MINIMIS", pct=pct)
    return _report(
        findings=findings,
        critical_path=path,
        lead_days=delay if not missing else None,
        missing_lead_days=missing,
        de_minimis_pct=pct,
        model_assumptions=[
            "Costs are exclusive per instance. Dependencies run in parallel. Missing lead times contribute zero to lower bound."
        ],
    )


def seal_blinded_hbom(hbom, salt, policy=None):
    if not isinstance(salt, bytes) or len(salt) < 16:
        raise ValueError("provide private random salt of at least 16 bytes")
    report = evaluate_open_hbom_drc(hbom, policy)
    codes = sorted({v["code"] for v in report["findings"]})
    predicates = {
        "review_flags": codes,
        "lead_time_known": not report["missing_lead_days"],
        "tag_coverage_complete": all("tags" in p for p in hbom["components"]),
    }
    leaves = [
        {"policy": policy, "predicates": predicates},
        *sorted(hbom["components"], key=lambda p: p["instance_id"]),
    ]
    layer = [sha256(b"leaf" + salt + _canonical(x)).digest() for x in leaves]
    while len(layer) > 1:
        if len(layer) % 2:
            layer.append(layer[-1])
        layer = [
            sha256(b"node" + a + b).digest() for a, b in zip(layer[::2], layer[1::2])
        ]
    return _report(merkle_root=layer[0].hex(), predicates=predicates)


def verify_blinded_hbom(envelope, hbom, salt, policy=None):
    return _report(verified=envelope == seal_blinded_hbom(hbom, salt, policy))


def export_blackbox_envelope(part):
    boxes = [_bounds((Z, I), b) for b in part["primitives"]]
    if not boxes:
        raise ValueError("keep-out unavailable")
    bounds = [
        [fn(b[i][j] for b in boxes) for j in range(3)]
        for i, fn in enumerate((min, max))
    ]

    def xyz(v):
        if len(v) != 3 or not all(
            type(t) in (float, int) and math.isfinite(t) for t in v
        ):
            raise ValueError("invalid boundary point")
        return list(v)

    return _report(
        schema="musubi.uxv.blackbox_envelope/1",
        keep_out_aabb_m=bounds,
        mount_points=[xyz(p) for p in part.get("mount_points", [])],
        connectors=[
            {"xyz_m": xyz(c["xyz_m"]), "pins": int(c["pins"])}
            for c in part.get("connectors", [])
        ],
        thermal_nodes=[
            {"xyz_m": xyz(t["xyz_m"]), "max_w": _number(t["max_w"])}
            for t in part.get("thermal_nodes", [])
        ],
    )


def _physics(s):
    r = evaluate_configuration_space_drc(s)
    capacity = sum(_number(l.get("capacity_wh", 0)) for l in s["links"])
    dod = (
        s.get("eclipse_load_wh", 0) / capacity
        if capacity and "eclipse_load_wh" in s
        else None
    )
    return {
        "eclipse_dod": dod,
        "findings": r["findings"],
        "samples": [
            {
                k: x[k]
                for k in (
                    "configuration",
                    "com_xyz_m",
                    "support_margin_m",
                    "joint_effort",
                    "regen_margin_j",
                )
            }
            for x in r["samples"]
        ],
    }


def evaluate_part_swap_impact(
    system, hbom, instance_id, replacement_part, mission_requirements
):
    s = deepcopy(system)
    h = deepcopy(hbom)
    parts, _ = _graph(h)
    if (
        instance_id not in parts
        or replacement_part.get("instance_id", instance_id) != instance_id
    ):
        raise ValueError("unknown or changed instance")
    p = parts[instance_id]
    deps = p.get("depends_on", [])
    placement = {k: p[k] for k in ("parent_instance", "bom_ref") if k in p}
    p.clear()
    p.update(placement)
    p.update(replacement_part, instance_id=instance_id)
    p.setdefault("depends_on", deps)
    _, links, joints, paths = _tree(s)
    match = [k for k, l in links.items() if l["instance_id"] == instance_id]
    if len(match) != 1:
        raise ValueError("no physical instance")
    key = match[0]
    l = links[key]
    if "mass_g" in p and "inertia_kg_m2" not in p:
        if l["mass_g"] <= 0:
            raise ValueError("replacement inertia required")
        factor = p["mass_g"] / l["mass_g"]
        l["inertia_kg_m2"] = [[v * factor for v in row] for row in l["inertia_kg_m2"]]
    for field in ("mass_g", "inertia_kg_m2", "com_xyz_m", "primitives", "capacity_wh"):
        if field in p:
            l[field] = p[field]
    for j in joints:
        if j["child"] == key:
            for field in (
                "max_effort_nm",
                "continuous_effort_nm",
                "max_velocity_rad_s",
            ):
                if field in p:
                    j[field] = p[field]
    invalid = sorted(
        sensor.get("calibration_id", sensor["sensor_id"])
        for sensor in s.get("sensors", [])
        if paths[sensor["link_id"]][: len(paths[key])] == paths[key]
        or instance_id in sensor.get("depends_on", [])
    )
    policy = mission_requirements.get("policy", {})
    before = evaluate_open_hbom_drc(hbom, policy)
    after = evaluate_open_hbom_drc(h, policy)
    old = _physics(system)
    new = _physics(s)

    def changes(a, b):
        return [f for f in b["findings"] if f not in a["findings"]]

    def covers(actual, target):
        if isinstance(actual, dict):
            if (
                actual.get("expired")
                or actual.get("revoked")
                or actual.get("passed") is False
            ):
                return False
            if "envelope" in actual:
                return covers(actual["envelope"], target)
            return isinstance(target, dict) and all(
                covers(actual.get(k), v) for k, v in target.items()
            )
        if actual is None:
            return False
        if isinstance(actual, list) and len(actual) == 2:
            if isinstance(target, list) and len(target) != 2:
                return False
            lo, hi = target if isinstance(target, list) else (target, target)
            if not all(type(v) in (float, int) for v in (*actual, lo, hi)):
                return False
            return actual[0] <= lo <= hi <= actual[1]
        if type(actual) in (float, int) and type(target) in (float, int):
            return actual >= target
        return type(actual) is type(target) and actual == target

    requirements = mission_requirements.get(
        "qualification",
        {k: v for k, v in mission_requirements.items() if k != "policy"},
    )
    tests = sorted(
        k
        for k, v in requirements.items()
        if not covers(p.get("heritage", {}).get(k), v)
    )

    def delta(x, y):
        if x is None or y is None:
            return None
        if isinstance(x, dict):
            return {k: delta(x[k], y[k]) for k in x}
        if isinstance(x, list):
            return [delta(a, b) for a, b in zip(x, y, strict=True)]
        if isinstance(x, str):
            return x
        return y - x

    return _report(
        instance_id=instance_id,
        before_digest=sha256(_canonical([system, hbom["components"]])).hexdigest(),
        after_digest=sha256(_canonical([s, h["components"]])).hexdigest(),
        supply={
            "before": before,
            "after": after,
            "added": changes(before, after),
            "removed": changes(after, before),
        },
        physics={
            "before": old,
            "after": new,
            "delta": {
                key: delta(old[key], new[key]) for key in ("eclipse_dod", "samples")
            },
            "added": changes(old, new),
            "removed": changes(new, old),
        },
        invalidated_calibrations=invalid,
        delta_qualification_tests=tests,
        model_assumptions=[
            "Unspecified geometry and placement retained. Inertia scales with mass unless supplied. Scalar heritage values are demonstrated maxima."
        ],
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventory", type=Path)
    parser.add_argument("--vault", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            evaluate_open_hbom_drc(
                json.loads(args.inventory.read_text()), vault=args.vault
            ),
            allow_nan=False,
        )
    )
