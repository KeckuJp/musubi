"""Open the local 3D Studio, verify a saved run, print a headless rig DRC / bench sheet, or rebuild a rig
from saved controller parameters or a flight log's embedded parameters."""

import argparse
import json
import os
from pathlib import Path
import webbrowser

from .bench_sheet import build_bench_sheet
from .catalog_loader import catalog
from .drc import run_drc
from .fc_params import audit_fc_params, build_qgc_diff
from .field_triage import render_field_issue_markdown, triage_field_input
from .log_xray import MAX_LOG, inspect_log
from .mesh_import import analyze_mesh, mesh_to_part_asset
from .rig_reconstruct import reconstruct_rig
from .server import make_server, validate_bind
from .sitl_harness import compare_sitl_revisions, run_sitl_verification
from .spatial import normalize_rig
from .studio import Studio
from .urdf_import import import_urdf


def read_text(path, limit=1024 * 1024):
    data = Path(path).read_bytes()
    if len(data) > limit:
        raise ValueError(f"{path} exceeds 1 MiB")
    return data.decode("utf-8-sig")


def load_rig(args):
    """The rig from --rig, else the selected or active run of the Studio directory."""
    if args.rig is not None:
        if args.run_id is not None:
            raise ValueError("choose --rig or --run-id")
        definitions = catalog(args.studio_dir)
        obj = json.loads(read_text(args.rig))
        if not isinstance(obj, dict):
            raise ValueError("expected a rig JSON object")
        return normalize_rig(obj, asset_catalog=definitions), None, definitions
    engine = Studio(args.studio_dir)
    try:
        run = engine.store.get(args.run_id)
        return run["rig"], run, catalog(engine.store.root)
    finally:
        engine.close()


def drc_text(report):
    lines = [f"UxV ERC/DRC {report['rig_id']} rev {report['revision_num']} ({report['chassis']}): "
             f"{'PASS' if report['passed'] else 'FAIL'}"]
    lines.extend(f"[{r['status'].upper():4}] {r['rule_id']}: {r['detail']}" for r in report["rules"])
    lines.extend(f"  {v['severity']} {v['code']} {v['part_id'] or 'rig'}: {v['title']}. {v['fix_hint']}"
                 for v in report["violations"])
    s = report["summary"]
    lines.append(f"{s['error_count']} errors, {s['warn_count']} warnings, {s['pass_count']}/{s['total_rules']} rules pass")
    return "\n".join(lines) + "\n"


def headless(args):
    rig, run, definitions = load_rig(args)
    if run is not None and args.params is None:
        # The saved run already carries the same report and sheet the Studio shows.
        report, sheet = run["drc_report"], run["bench_sheet"]
    else:
        audit = run.get("param_audit") if run else None
        if args.params is not None:
            audit = audit_fc_params(rig, read_text(args.params), asset_catalog=definitions)
        report = run_drc(rig, asset_catalog=definitions, param_audit=audit)
        stack = (audit or {}).get("detected_stack", "px4")
        sheet = None if args.drc else build_bench_sheet(
            rig, asset_catalog=definitions, drc_report=report,
            qgc_diff=build_qgc_diff(rig, asset_catalog=definitions, active_stack=stack))
    if args.drc:
        text = json.dumps(report) + "\n" if args.json or args.format == "json" else drc_text(report)
        code = report["exit_code"]
    else:
        fmt = "json" if args.json else args.format or "md"
        text = {"json": json.dumps(sheet) + "\n", "html": sheet["html"], "md": sheet["markdown"]}[fmt]
        code = 0
    if args.out is not None:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return code


PARAM_FILES = (".param", ".params")
LOG_FILES = (".ulg", ".bin", ".tlog", ".mavlink")


def reconstruct_source(path):
    """Parameter text, or the parameters a flight log embeds, from one local file."""
    suffix = Path(path).suffix.lower()
    if suffix in PARAM_FILES:
        return read_text(path)
    if suffix not in LOG_FILES:
        raise ValueError("--reconstruct expects a .params, .param, .ulg, .bin, .tlog or .mavlink file")
    data = Path(path).read_bytes()
    if len(data) > MAX_LOG:
        raise ValueError(f"{path} exceeds 32 MiB")
    params = inspect_log(data, Path(path).name, paired=False)["extracted_params"]
    if not params:
        raise ValueError(f"{Path(path).name} carries no embedded controller parameters")
    return params


def reconstruct_text(result, report):
    lines = [f"Reconstructed {result['chassis']} rig ({result['detected_stack']}) from {result['source_name']}: "
             f"{result['parameter_count']} parameters, {len(result['recognized_keys'])} recognized"]
    for p in result["rig"]["parts"]:
        lines.append(f"  {p['part_id']} · {p['kind']} · mount_xyz_m={[round(v, 4) for v in p['mount_xyz_m']]} · "
                     f"mount_rpy_deg={p['mount_rpy_deg']} · binding={p['binding']}")
    lines.extend(f"  note: {n}" for n in result["notes"])
    if result.get("run_id"):
        lines.append(f"  saved: rig {result['rig_id']} rev {result['revision_num']}, run {result['run_id']}")
    return "\n".join(lines) + "\n" + drc_text(report)


def reconstruct(args):
    name = Path(args.reconstruct).name
    source = reconstruct_source(args.reconstruct)
    if args.studio_dir is not None:
        engine = Studio(args.studio_dir)
        try:
            meta = engine.store.reconstruct(source, filename=name)["reconstruction"]
            run = engine.store.get(meta["run_id"])
        finally:
            engine.close()
        result = {k: meta[k] for k in ("schema", "detected_stack", "chassis", "parameter_count", "recognized_keys",
                                       "notes", "provenance", "run_id", "rig_id", "revision_num")}
        result.update(source_name=name, rig=run["rig"], drc_report=run["drc_report"],
                      param_audit=run.get("param_audit"))
    else:
        result = reconstruct_rig(source, source_name=name, asset_catalog=catalog())
    report = result["drc_report"]
    text = json.dumps(result) + "\n" if args.json or args.format == "json" else reconstruct_text(result, report)
    if args.out is not None:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        print(text, end="")
    return report["exit_code"] if args.drc else 0


def _write_or_print(text, out_path):
    if out_path is not None:
        Path(out_path).write_text(text, encoding="utf-8")
    else:
        print(text, end="")


def field_triage_cmd(args):
    target = Path(args.field_triage)
    if not target.exists():
        raise ValueError(f"{args.field_triage} does not exist")
    mode = "redacted" if args.redact else "internal"
    report = triage_field_input(target, source_name=target.name, domain_hint=args.domain,
                                bench_context=args.bench_context or "field_log", privacy_mode=mode)
    text = json.dumps(report) + "\n" if args.json or args.format == "json" else render_field_issue_markdown(report)
    if not text.endswith("\n"):
        text += "\n"
    _write_or_print(text, args.out)
    return 0


def import_urdf_cmd(args):
    target = Path(args.import_urdf)
    if not target.is_file():
        raise ValueError(f"{args.import_urdf} is not a file")
    result = import_urdf(target, mesh_root=args.mesh_root, chassis_override=args.chassis)
    if args.studio_dir is not None:
        parts_dir = Path(args.studio_dir) / "catalog" / "parts"
        custom_parts = (result.get("custom_catalog") or {}).get("parts") or {}
        if custom_parts:
            parts_dir.mkdir(parents=True, exist_ok=True)
            for slug, manifest in custom_parts.items():
                (parts_dir / f"{slug}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        engine = Studio(args.studio_dir)
        try:
            saved = engine.store.compose(result["rig"])
            result["run_id"] = saved["run_id"]
            result["rig_id"] = saved["rig_id"]
            result["revision_num"] = saved["revision_num"]
        finally:
            engine.close()
    report = result["drc_report"]
    if args.json or args.format == "json":
        text = json.dumps(result) + "\n"
    else:
        lines = [f"Imported URDF {result['robot_name']} ({result['chassis']}, {result['domain']}) from {result['source_name']}: "
                 f"{result['link_count']} links, {result['joint_count']} joints, {len(result['rig']['parts'])} parts"]
        lines.extend(f"  note: {n}" for n in result["notes"])
        if result.get("run_id"):
            lines.append(f"  saved: rig {result['rig_id']} rev {result['revision_num']}, run {result['run_id']}")
        text = "\n".join(lines) + "\n" + drc_text(report)
    _write_or_print(text, args.out)
    return report["exit_code"] if args.drc else 0


def import_mesh_cmd(args):
    target = Path(args.import_mesh)
    if not target.is_file():
        raise ValueError(f"{args.import_mesh} is not a file")
    if args.mesh_slug is not None:
        result = mesh_to_part_asset(target, slug=args.mesh_slug,
                                    label=args.mesh_slug.replace("_", " ").title())
    else:
        result = analyze_mesh(target)
    _write_or_print(json.dumps(result, indent=2 if not args.json else None) + "\n", args.out)
    return 0


def _sitl_target(path_str, studio_dir):
    path = Path(path_str)
    if not path.is_file():
        raise ValueError(f"{path_str} is not a file")
    suffix = path.suffix.lower()
    if suffix in PARAM_FILES:
        return read_text(path)
    if suffix == ".json":
        obj = json.loads(read_text(path))
        if not isinstance(obj, dict):
            raise ValueError("expected a rig JSON object")
        return normalize_rig(obj, asset_catalog=catalog(studio_dir))
    raise ValueError("--sitl-verify expects a .json rig or .params / .param file")


def sitl_verify_cmd(args):
    definitions = catalog(args.studio_dir)
    primary = _sitl_target(args.sitl_verify, args.studio_dir)
    duration = args.duration if args.duration is not None else 60.0
    if args.compare_rig is not None:
        secondary = _sitl_target(args.compare_rig, args.studio_dir)
        result = compare_sitl_revisions(primary, secondary, duration_s=duration, asset_catalog=definitions)
        passed = bool(result["after"]["passed"])
        if args.json or args.format == "json":
            text = json.dumps(result) + "\n"
        else:
            text = (f"SITL Revision Comparison ({result['verdict']}): "
                    f"score {result['before']['score_0_100']} -> {result['after']['score_0_100']} "
                    f"(delta {result['score_delta']:+g}), RMS error reduction {result['rms_error_reduction_pct']}%\n")
    else:
        result = run_sitl_verification(primary, duration_s=duration, asset_catalog=definitions)
        passed = bool(result["passed"])
        if args.json or args.format == "json":
            text = json.dumps(result) + "\n"
        else:
            text = (f"SITL Closed-Loop Verification {result['rig_id']} ({result['chassis']}, {result['domain']}): "
                    f"{'PASS' if passed else 'FAIL'} · score={result['score_0_100']}/100 · "
                    f"drc={'PASS' if result['drc_passed'] else 'FAIL'} · "
                    f"closed_loop={'PASS' if result['closed_loop_passed'] else 'FAIL'}\n")
    _write_or_print(text, args.out)
    return 0 if passed else 1


def main(argv=None):
    parser = argparse.ArgumentParser(prog="musubi-bench", description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--sample", action="store_true", help="open the curated runs (default)")
    modes.add_argument("--node", help="local Unix socket path or loopback HTTP URL")
    modes.add_argument("--verify-run", metavar="RUN_ID", help="exit 0 for a nominal result")
    modes.add_argument("--drc", action="store_true", help="run the headless rig DRC; exit 0 when no rule fails")
    modes.add_argument("--bench-sheet", action="store_true", help="print the 1-page bench wiring & caliper sheet")
    parser.add_argument("--studio-dir", default=os.environ.get("MUSUBI_STUDIO_DIR"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allow-remote-bind", "--allow-ssh-bind", action="store_true")
    parser.add_argument("--open-browser", action="store_true")
    parser.add_argument("--json", action="store_true", help="--drc / --bench-sheet: print JSON")
    parser.add_argument("--rig", metavar="PATH", help="--drc / --bench-sheet: rig JSON file instead of a saved run")
    parser.add_argument("--run-id", metavar="RUN_ID", help="--drc / --bench-sheet: saved run (default: active run)")
    parser.add_argument("--params", metavar="PATH", help="--drc / --bench-sheet: saved .param/.params backup to audit")
    parser.add_argument("--format", choices=("md", "html", "json"), help="--drc / --bench-sheet output format")
    parser.add_argument("--out", metavar="PATH", help="--drc / --bench-sheet: write the output to a file")
    parser.add_argument("--reconstruct", metavar="PATH",
                        help="rebuild a 3D rig from a .params/.param backup or a .ulg/.bin/.tlog log's parameters, "
                             "run the DRC (saved into --studio-dir when given); with --drc, exit 1 when it fails")
    parser.add_argument("--field-triage", metavar="PATH",
                        help="triage a field log, directory, .params or CAN dump into a GitHub Issue Markdown report "
                             "(default internal mode masks secrets only; add --redact for full public redaction)")
    parser.add_argument("--redact", action="store_true",
                        help="--field-triage: enable full public OSS zero-leak redaction")
    parser.add_argument("--bench-context", metavar="NAME",
                        help="--field-triage: execution context (e.g. field_log, onboard_bench, jetson, sitl_replay)")
    parser.add_argument("--domain", choices=("air", "ground", "surface", "subsurface"),
                        help="--field-triage: optional domain hint")
    parser.add_argument("--import-urdf", metavar="PATH",
                        help="import a ROS 2 URDF into a 3D rig and run the DRC; with --drc, exit 1 when DRC fails")
    parser.add_argument("--mesh-root", metavar="DIR", help="--import-urdf: root folder for STL/OBJ/glTF meshes")
    parser.add_argument("--chassis", metavar="SLUG", help="--import-urdf: override inferred chassis slug")
    parser.add_argument("--import-mesh", metavar="PATH",
                        help="analyze an STL, OBJ or glTF/GLB mesh (or emit a part JSON manifest with --mesh-slug)")
    parser.add_argument("--mesh-slug", metavar="SLUG",
                        help="--import-mesh: emit a musubi.uxv.part/1 JSON manifest with this slug")
    parser.add_argument("--sitl-verify", metavar="PATH",
                        help="run the 4-domain headless SITL closed-loop fault-injection verification on a rig JSON or .params")
    parser.add_argument("--compare-rig", metavar="PATH",
                        help="--sitl-verify: compare before (--sitl-verify) vs after (--compare-rig) rig revisions")
    parser.add_argument("--duration", type=float, metavar="SECONDS",
                        help="--sitl-verify: closed-loop simulation duration in seconds (default: 60)")
    args = parser.parse_args(argv)
    p11_actions = [flag for flag, val in (
        ("--reconstruct", args.reconstruct),
        ("--field-triage", args.field_triage),
        ("--import-urdf", args.import_urdf),
        ("--import-mesh", args.import_mesh),
        ("--sitl-verify", args.sitl_verify),
    ) if val is not None]
    if len(p11_actions) > 1:
        parser.error(f"choose only one of {', '.join(p11_actions)}")
    if args.field_triage is not None:
        if args.format not in (None, "json", "md"):
            parser.error("--field-triage prints Markdown or JSON")
        try:
            return field_triage_cmd(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.import_urdf is not None:
        if args.format not in (None, "json", "md"):
            parser.error("--import-urdf prints text or JSON")
        try:
            return import_urdf_cmd(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.import_mesh is not None:
        try:
            return import_mesh_cmd(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.sitl_verify is not None:
        if args.format not in (None, "json", "md"):
            parser.error("--sitl-verify prints text or JSON")
        try:
            return sitl_verify_cmd(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    if args.reconstruct is not None:
        others = [flag for flag, value in (("--rig", args.rig), ("--run-id", args.run_id), ("--params", args.params),
                                           ("--node", args.node), ("--verify-run", args.verify_run))
                  if value is not None] + (["--bench-sheet"] if args.bench_sheet else [])
        if others:
            parser.error(f"--reconstruct cannot be combined with {', '.join(others)}")
        if args.format not in (None, "json", "md"):
            parser.error("--reconstruct prints text or JSON")
        try:
            return reconstruct(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    headless_only = args.json or any(v is not None for v in (args.rig, args.run_id, args.params, args.format, args.out))
    if headless_only and not (args.drc or args.bench_sheet):
        parser.error("--json, --rig, --run-id, --params, --format and --out need --drc or --bench-sheet")
    if args.drc or args.bench_sheet:
        try:
            return headless(args)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    try:
        host = validate_bind(args.host, args.allow_remote_bind)
        engine = Studio(args.studio_dir, args.node)
        if args.verify_run is not None:
            try:
                run = engine.store.get(args.verify_run)
                print(json.dumps({k: run[k] for k in ("run_id", "verdict", "summary")}))
                return int(run["verdict"] != "NOMINAL")
            except ValueError as exc:
                print(json.dumps(dict(error=str(exc))))
                return 1
            finally:
                engine.close()
        server = make_server(engine, host, args.port, allow_remote_bind=args.allow_remote_bind)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    with server:
        addr, port = server.server_address[:2]
        url = f"http://{'[' + addr + ']' if ':' in addr else addr}:{port}/"
        print(f"Musubi Studio {url}", flush=True)
        if args.open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
