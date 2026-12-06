"""Shared manifest templates and diagnostics for CLI and MCP contributors."""

import json
from pathlib import Path
import re

from .catalog_loader import DOMAINS, FOLDERS, PRIVATE, SLUG, catalog, parse_asset, require, validate_manifest
from .spatial import inspection, normalize_rig


def default_folder(root, category):
    package = Path("python/musubi_bench")
    base = package / "catalog" if (root / package).is_dir() else Path("catalog")
    return base / FOLDERS[category]


def scaffold_source(category, slug, domain=None):
    require(category in FOLDERS and re.fullmatch(SLUG, slug), "invalid asset category or slug")
    require(domain is None or domain in DOMAINS, "unknown domain")
    obj = dict(schema=f"musubi.uxv.{category}/1", slug=slug, label=slug.replace("_", " ").replace("-", " ").title(),
               description="Builder example with a rectangular mounting surface.")
    if category == "chassis":
        obj.update(domain=domain or "air", default_span_m=.5,
                   bounds_m=[[-.25, -.15, -.04], [.25, .15, .04]], rotors=[],
                   supports=[dict(box_m=[[-.25, -.15, -.02], [.25, .15, .02]])],
                   default_safety_cage=dict(enabled=True, bounds_m=dict(x=[-15, 15], y=[-15, 15], z=[0, 22]),
                                            max_speed_mps=8, max_tilt_deg=35, max_divergence_m=2.5))
        size = [.5, .3, .04]
    else:
        obj.update(category="perception", half_extents_m=[.03, .02, .01], requires_wiring=True,
                   sensor_volume=dict(kind="frustum", default_fov_deg=60, default_range_m=2), datum_hint=None)
        size = [.06, .04, .02]
    obj["primitives"] = [dict(op="box", pos_m=[0, 0, 0], size_m=size, material="shell")]
    validate_manifest(obj)
    return json.dumps(obj, indent=2) + "\n"


def check_asset(source, path, studio_dir=None):
    try:
        obj = parse_asset(source)
        require(isinstance(obj, dict), "expected a manifest or rig object")
        if "schema" not in obj and "parts" in obj and "chassis" in obj:
            require(not PRIVATE.search(json.dumps(obj, ensure_ascii=False)), "restricted public-surface text")
            definitions = catalog(studio_dir)
            rig = normalize_rig(obj, asset_catalog=definitions)
            findings = inspection(rig, asset_catalog=definitions)["events"]
        else:
            category = next((c for c, directory in FOLDERS.items() if path.parent.name == directory), None)
            validate_manifest(obj, category, path.stem)
            findings = []
    except (ValueError, RecursionError) as exc:
        findings = [str(exc)]
    return {"passed": not findings, "findings": findings}
