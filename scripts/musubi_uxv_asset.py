#!/usr/bin/env python3
"""List, scaffold and check declarative Studio assets from a checkout."""

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from musubi_bench.asset_builder import check_asset, default_folder, scaffold_source
from musubi_bench.asset_files import create_asset, read_source
from musubi_bench.catalog_loader import DOMAINS, catalog


def anchored(path):
    if ".." in path.parts:
        raise ValueError("parent traversal refused")
    full = path.absolute()
    # The OS temporary directory can itself be a platform alias.
    tmp = Path(tempfile.gettempdir())
    for base in (Path.cwd(), tmp, tmp.resolve(), Path(full.anchor)):
        if full.is_relative_to(base):
            return base.resolve(strict=True), full.relative_to(base)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    listing = commands.add_parser("list")
    listing.add_argument("--studio-dir", type=Path)
    init = commands.add_parser("init")
    init.add_argument("--category", required=True, choices=("chassis", "part"))
    init.add_argument("--slug", required=True)
    init.add_argument("--domain", choices=DOMAINS)
    init.add_argument("--target-dir", type=Path)
    check = commands.add_parser("check")
    check.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    studio_dir = os.environ.get("MUSUBI_STUDIO_DIR")
    try:
        if args.command == "list":
            result = catalog(args.studio_dir or studio_dir)
        elif args.command == "init":
            source = scaffold_source(args.category, args.slug, args.domain)
            folder = args.target_dir or ROOT / default_folder(ROOT, args.category)
            dest = folder / (args.slug + ".json")
            root, path = anchored(dest)
            create_asset(root, path, source)
            result = {"path": str(dest)}
        else:
            if args.path.suffix != ".json":
                raise ValueError("expected a JSON file")
            root, path = anchored(args.path)
            result = check_asset(read_source(root, path), path, studio_dir)
    except (OSError, ValueError) as exc:
        if args.command != "check":
            parser.exit(1, f"{exc}\n")
        result = {"passed": False, "findings": [exc.strerror if isinstance(exc, OSError) else str(exc)]}
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result.get("passed") is False)


if __name__ == "__main__":
    raise SystemExit(main())
