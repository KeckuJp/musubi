"""Local developer tools operating on a trusted checkout selected at startup."""
from contextlib import ExitStack
import inspect
import io
import ipaddress
import json
import os
from pathlib import Path
import re
import runpy
import secrets
import socket
import stat
import subprocess
import time

from musubi_bench.asset_files import create_asset, directory, read_bytes, read_source
from musubi_bench.asset_builder import check_asset, default_folder, scaffold_source
from musubi_bench.catalog_loader import DOMAINS, SLUG, catalog, parse_asset
from musubi_bench.drc import run_drc
from musubi_bench.fc_params import audit_fc_params
from musubi_bench.field_triage import PRIVACY_MODES, triage_field_input
from musubi_bench.iteration_report import generate_iteration_report
from musubi_bench.log_xray import MAX_LOG, inspect_log
from musubi_bench.provenance import MODES
from musubi_bench.rig_reconstruct import reconstruct_rig
from musubi_bench.sitl_harness import compare_sitl_revisions, run_sitl_verification
from musubi_bench.snapshot_renderer import VIEWS as SNAPSHOT_VIEWS, render_snapshot
from musubi_bench.spatial import assets, normalize_rig
from musubi_bench.studio_store import StudioStore
from musubi_bench.urdf_import import import_urdf
from musubi_bridges.atlas import (DOMAINS as ATLAS_DOMAINS, EVIDENCE_TIERS, WIRE_FAMILIES, identify_and_decode,
                                  load_declarative_profiles, query_atlas)
from musubi_bridges.binary_bus import (DOMAINS as BINARY_DOMAINS, ENDIANS as BINARY_ENDIANS,
                                       load_builtin_binary_profiles)
from musubi_bridges.binary_synthesizer import synthesize_binary_profile
from musubi_bridges.synthesizer import SYNTH_DOMAINS, synthesize_profile
from musubi_py import MusubiNodeClient

LIMIT = 1024 * 1024
MIN_SIZE = "minLength"
MAX_SIZE = "maxLength"
STRING = {"type": "string", MIN_SIZE: 1, MAX_SIZE: 256}
ENDPOINT = {"unix": STRING, "host": STRING, "port": {"type": "integer", "minimum": 1,
                                                    "maximum": 65535}}


def choice(*values):
    return {"type": "string", "enum": list(values)}


def tool(description, properties, required=()):
    return {"description": description, "inputSchema": {
        "type": "object", "properties": properties, "required": list(required),
        "additionalProperties": False}}


DOCUMENT = {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT}
TOOLS = {
    "musubi_audit_embodied_evidence": tool(
        "Audit saved JSON, NDJSON or local observations for coverage, task references, sensor faults, "
        "4D margins, contact evidence, field conditions, suppression windows, handling profiles, "
        "redaction lineage, retention holds, purge audits and media stream preemption.",
        {**ENDPOINT, "after": {"type": "integer", "minimum": 0, "maximum": 2**64-1},
         "observations_json": {"type": ["string", "array"]},
         "invalidations_json": {"type": ["string", "array"]}}),
    'musubi_sim_export': tool('Export offline physics, MJCF, URDF and feedback screening.',
                              {'run_id': STRING, 'rig_path': STRING, 'param_text': DOCUMENT}),
    'musubi_sim_present': tool('Audit JSON or NDJSON simulation frames and optionally select a local replay.',
                               {'title': STRING, 'trace_json': {'type':['string','object','array']}, 'rig_json': {'type':['string','object']},
                                'run_id':STRING, 'scene_sui':{'type':'string', MAX_SIZE:65536}, 'sim_engine':STRING,
                                'save_in_studio':{'type':'boolean','default':True}}, ('title','trace_json')),
    "musubi_evaluate_system_assembly": tool("Replay offline rigid attachments and screen the final assembly and evidence.",
        {"assembly_json": DOCUMENT, "events_json": DOCUMENT, "state_json": DOCUMENT,
         "evidence_json": DOCUMENT}, ("assembly_json",)),
    "musubi_evaluate_inverse_dynamics": tool("Compute rigid-tree loads, duty budgets and optional saved simulation residuals.",
        {"system_json": DOCUMENT, "state_json": DOCUMENT, "duty_profile_json": DOCUMENT,
         "sim_samples_json": DOCUMENT}, ("system_json", "duty_profile_json")),
    "musubi_evaluate_system_drc": tool("Sample mechanism poses and transitions offline.",
        {"system_json": DOCUMENT, "transition_steps": {"type": "integer", "minimum": 0, "maximum": 100}},
        ("system_json",)),
    "musubi_evaluate_hbom_swap": tool("Compare supply, physics and qualification for one instance.",
        {"system_json": DOCUMENT, "hbom_json": DOCUMENT, "instance_id": STRING,
         "replacement_json": DOCUMENT, "mission_json": DOCUMENT},
        ("system_json", "hbom_json", "instance_id", "replacement_json", "mission_json")),
    "musubi_import_c2a_tlm": tool("Validate a saved C2A telemetry CSV or JSON layout.",
        {"text": DOCUMENT}, ("text",)),
    "musubi_list_uxv_assets": tool("List chassis, parts, coordinates and example mounts.", {}),
    "musubi_compose_uxv": tool("Assemble a rig and open its inspection run.", {
        "name": STRING, "chassis": STRING,
        "chassis_span_m": {"type": "number", "minimum": 0.05, "maximum": 100.0}, "parts_json": {"type": "string", MAX_SIZE: LIMIT},
        "safety_cage_json": {"type": "string", MAX_SIZE: LIMIT},
        "rig_options_json": {"type": "string", MAX_SIZE: LIMIT}}, ["name", "chassis", "parts_json"]),
    "musubi_record_run": tool("Evaluate and save a spatial replay.", {
        "title": STRING, "frames_json": {"type": "string", MAX_SIZE: LIMIT},
        "rig_json": {"type": "string", MAX_SIZE: LIMIT}, "baseline_run_id": STRING,
        "comparison_mode": choice(*MODES), "reference_label": STRING, "secondary_label": STRING,
        "basis_note": STRING}, ["title", "frames_json"]),
    "musubi_export_rig_config": tool("Export the selected rig in controller or ROS body coordinates.", {
        "target": choice("ardupilot", "px4", "ros2_urdf", "px4_patch", "ardupilot_patch"), "run_id": STRING},
        ["target"]),
    "musubi_audit_fc_params": tool("Compare saved flight controller parameters with the rig.", {
        "param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT}, "run_id": STRING,
        "record_run": {"type": "boolean"}, "record_in_studio": {"type": "boolean"}}, ["param_text"]),
    "musubi_analyze_flight_log": tool("Import a local capture and inspect its replay and baseline.", {
        "path": STRING, "bind_current_rig": {"type": "boolean"}, "baseline_run_id": STRING}, ["path"]),
    "musubi_inspect_run": tool("Read a diagnosis and brief. Optionally pin a builder field note.", {
        "run_id": STRING, "field_note": {"type": "string", MIN_SIZE: 1, MAX_SIZE: 4096},
        "part_id": STRING, "t_s": {"type": "number", "minimum": 0, "maximum": 1e15}}),
    "musubi_scaffold_uxv_asset": tool("Create a declarative chassis or part manifest in the checkout.", {
        "category": choice("chassis", "part"), "slug": {"type": "string", "pattern": "^" + SLUG + "$"},
        "domain": choice(*DOMAINS), "target_dir": STRING}, ["category", "slug"]),
    "musubi_check_uxv_asset": tool("Check an asset manifest or inspect an assembled rig JSON file.",
                                  {"path": STRING}, ["path"]),
    "musubi_list_capabilities": tool("List observation formats, adapters and kit paths.", {}),
    "musubi_node_health": tool("Read local node health.", ENDPOINT),
    "musubi_node_stats": tool("Read local node statistics.", ENDPOINT),
    "musubi_bridge_ocean_csv": tool("Seal one saved civil CTD or decoded IMC cast.", {
        "csv": {"type": "string", MAX_SIZE: LIMIT}, "format": choice("civil", "imc"),
        "platform_id": STRING, "profile_id": STRING,
        "vertical_datum": choice("wgs84_ellipsoid", "mean_sea_level", "sea_surface",
                                 "seafloor", "unknown"),
        "received_at_ms": {"type": "integer", "minimum": -(2**63), "maximum": 2**63 - 1},
    }, ["csv", "profile_id", "platform_id"]),
    "musubi_scaffold_adapter": tool("Create a fresh adapter directory under adapters/.", {
        "name": {"type": "string", "pattern": "^" + SLUG + "$"},
        "kind": choice("rust", "ocean-csv"),
        "domain": choice(*DOMAINS, "unknown"),
        "target_dir": STRING,
    }, ["name"]),
    "musubi_check_adapter_surface": tool("Scan a src/lib.rs. Optionally run the checkout's "
                                         "built-in conformance suite.", {
        "path": STRING, "run_conformance": {"type": "boolean"},
    }, ["path"]),
    "musubi_run_drc": tool("Run the headless UxV ERC/DRC on a saved run or a checkout rig JSON file. "
                           "Set include_8axis to attach the universal 8-axis DomainRegime screening audit. "
                           "Advisory only; a person signs off parameter writes and bench checks.", {
        "run_id": STRING, "rig_path": STRING, "param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "include_8axis": {"type": "boolean"}}),
    "musubi_reconstruct_rig": tool("Reconstruct a 3D UxV rig from PX4 .params, ArduPilot .param, or an embedded "
                                   "flight log and run headless ERC/DRC.", {
        "param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT}, "path": STRING,
        "save_in_studio": {"type": "boolean"}}),
    "musubi_query_atlas": tool("Query the local compatibility atlas of declarative open-specification profiles, "
                               "vendor-gated kits and tested checkout converters. With sample_text, also rank "
                               "matching profiles and decode the sample when the best match scores 0.6 or more.", {
        "domain": choice(*ATLAS_DOMAINS), "wire_family": choice(*WIRE_FAMILIES),
        "evidence_tier": choice(*EVIDENCE_TIERS), "query": STRING,
        "sample_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT}, "filename": STRING,
        "limit": {"type": "integer", "minimum": 1, "maximum": 1000}}),
    "musubi_synthesize_profile": tool("Draft a declarative profile, recorded PROFILE.json and MEANINGS.json, and a "
                                      "five-check conformance report from a CSV, TSV, JSONL or KEY=value sample. "
                                      "Columns without an explicit unit token stay untyped for a person to confirm.", {
        "sample_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "name": {"type": "string", "pattern": "^" + SLUG + "$"}, "domain": choice(*SYNTH_DOMAINS)}, ["sample_text"]),
    "musubi_triage_field_log": tool("Triage a local field capture, controller parameter file, CAN dump or inline "
                                    "telemetry snippet into structured Field Discoveries and ready-to-file GitHub "
                                    "Issue Markdown. Defaults to internal privacy mode (secrets masked, diagnostic "
                                    "hex/IDs/values preserved); set privacy_mode to redacted for public OSS issues.", {
        "path": STRING, "sample_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "source_name": STRING, "privacy_mode": choice(*PRIVACY_MODES),
        "domain_hint": choice(*DOMAINS),
        "bench_context": STRING}),
    "musubi_synthesize_binary_profile": tool("Draft a read-only declarative binary-frame or CAN .dbc profile "
                                             "(musubi.binary-frame-profile/1) from a Vector .dbc file, a C struct "
                                             "definition, or a JSON layout spec, optionally verified against sample "
                                             "hex frames, with a five-check binary conformance self-test.", {
        "dbc_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "c_struct_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "spec_json": {"type": "string", MIN_SIZE: 2, MAX_SIZE: LIMIT},
        "sample_hex_frames_json": {"type": "string", MIN_SIZE: 2, MAX_SIZE: LIMIT},
        "name": {"type": "string", "pattern": "^" + SLUG + "$"},
        "domain": choice(*BINARY_DOMAINS), "endian": choice(*BINARY_ENDIANS)}),
    "musubi_import_urdf": tool("Import a ROS 2 URDF XML (inline or checkout-relative .urdf/.xml) and optional "
                               "checkout-relative STL/OBJ/glTF meshes into a normalized 3D UxV rig, run the "
                               "six-rule ERC/DRC, check URDF export round-trip consistency, and optionally save "
                               "the run in Studio.", {
        "urdf_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT}, "path": STRING,
        "mesh_root": STRING, "chassis_override": STRING, "save_in_studio": {"type": "boolean"}}),
    "musubi_run_sitl_check": tool("Run the deterministic 5-domain headless SITL closed-loop trajectory, "
                                  "6-DoF rigid-body attitude/control-allocation screening, and fault-injection "
                                  "verification harness (egress=0) on a saved Studio run, a checkout-relative "
                                  "rig JSON file, or inline controller param_text, or compare two rig revisions "
                                  "quantitatively.", {
        "run_id": STRING, "rig_path": STRING, "param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "compare_run_id": STRING, "compare_rig_path": STRING,
        "duration_s": {"type": "number", "minimum": 1.0, "maximum": 300.0},
        "faults_json": {"type": "string", MIN_SIZE: 2, MAX_SIZE: 65536},
        "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
        "physics_mode": choice("auto", "rigid_body_6dof", "point_mass_legacy")}),
    "musubi_render_snapshot": tool("Render a deterministic pure-stdlib headless engineering PNG snapshot "
                                   "(3D isometric/top/side rig geometry, FOV/keep-out/CoG/sun overlays, and "
                                   "closed-loop trajectory/attitude/energy waveforms, egress=0) for a saved "
                                   "Studio run, a checkout-relative rig JSON file, or inline param_text.", {
        "run_id": STRING, "rig_path": STRING, "param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "view": choice(*SNAPSHOT_VIEWS),
        "frame_index": {"type": "integer", "minimum": 0, "maximum": 99999},
        "width": {"type": "integer", "minimum": 128, "maximum": 2560},
        "height": {"type": "integer", "minimum": 128, "maximum": 1920},
        "run_sitl": {"type": "boolean"},
        "physics_mode": choice("auto", "rigid_body_6dof", "point_mass_legacy"),
        "duration_s": {"type": "number", "minimum": 1.0, "maximum": 300.0},
        "out_path": STRING}),
    "musubi_generate_iteration_report": tool("Generate a self-contained offline Before/After Human Review "
                                             "Iteration Report (HTML with embedded multi-angle & waveform PNG "
                                             "snapshots + Markdown + universal 8-axis scorecard + safe QGC "
                                             "parameter patch + locked HUMAN_REVIEW_REQUIRED sign-off with "
                                             "agent_auto_pass_allowed=false and owners set to 未定, egress=0).", {
        "before_run_id": STRING, "before_rig_path": STRING,
        "before_param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "after_run_id": STRING, "after_rig_path": STRING,
        "after_param_text": {"type": "string", MIN_SIZE: 1, MAX_SIZE: LIMIT},
        "title": STRING,
        "duration_s": {"type": "number", "minimum": 1.0, "maximum": 300.0},
        "faults_json": {"type": "string", MIN_SIZE: 2, MAX_SIZE: 65536},
        "seed": {"type": "integer", "minimum": 0, "maximum": 2147483647},
        "physics_mode": choice("auto", "rigid_body_6dof", "point_mass_legacy"),
        "output_dir": STRING}),
}
CAPTURES = (".bin", ".ulg", ".tlog", ".jsonl", ".csv", ".nc")
TRIAGE_FILES = (".bin", ".ulg", ".tlog", ".mavlink", ".param", ".params", ".parm", ".jsonl", ".ndjson",
                ".csv", ".tsv", ".log", ".txt", ".candump", ".nmea", ".kv")
PARAM_FILES = (".param", ".params")
PARAM_LOGS = (".ulg", ".bin", ".tlog", ".mavlink")
RECONSTRUCTED = ("detected_stack", "chassis", "parameter_count", "recognized_keys", "notes", "provenance")


def validate(name, args):
    schema = TOOLS[name]["inputSchema"]
    fields = schema["properties"]
    if not isinstance(args, dict) or args.keys() - fields.keys() or set(schema["required"]) - args.keys():
        raise ValueError("unknown or missing tool argument")
    for key, value in args.items():
        rule = fields[key]
        kind = rule["type"]
        types = {"string": (str,), "integer": (int,), "number": (int, float), "boolean": (bool,)}
        if isinstance(kind,list):
            encoded = value if isinstance(value, str) else json.dumps(value, allow_nan=False, ensure_ascii=False)
            if {str:'string', dict:'object', list:'array'}.get(type(value)) not in kind or len(encoded.encode()) > LIMIT:
                raise ValueError(f'invalid {key}')
            continue
        if type(value) not in types[kind]:
            raise ValueError(f"invalid type for {key}")
        if kind == "string":
            size = len(value.encode("utf-8"))
            if not rule.get(MIN_SIZE, 0) <= size <= rule.get(MAX_SIZE, LIMIT):
                raise ValueError(f"invalid size for {key}")
            if "enum" in rule and value not in rule["enum"]:
                raise ValueError(f"invalid choice for {key}")
            if "pattern" in rule and not re.fullmatch(rule["pattern"], value):
                raise ValueError(f"invalid {key}")
        if kind in ("number", "integer") and not rule["minimum"] <= value <= rule["maximum"]:
            raise ValueError(f"{key} out of range")


def relative(root, value):
    path = Path(value)
    if path.is_absolute():
        path = path.relative_to(root)
    if not path.parts or ".." in path.parts or "\x00" in value:
        raise ValueError("expected a path inside the checkout")
    return path


def capture_bytes(root, studio, value, suffixes=CAPTURES):
    path = relative(root, value)
    if Path(value).is_absolute() or path.suffix.lower() not in suffixes:
        raise ValueError("expected a relative capture filename")
    for base in dict.fromkeys((root, studio)):
        try:
            with ExitStack() as stack:
                parent = stack.enter_context(directory(None, base))
                for part in path.parts[:-1]:
                    parent = stack.enter_context(directory(parent, part))
                return read_bytes(parent, path.name, MAX_LOG)
        except FileNotFoundError:
            continue
    raise ValueError("capture file missing")


def kit(root, script):
    # Only server-owned names select executable code from the trusted checkout.
    path = root / "scripts" / script
    if path.resolve(strict=True) != path or not path.is_file() or path.stat().st_size > LIMIT:
        raise ValueError("invalid checkout helper")
    return runpy.run_path(str(path))


def _declarative_profile_count():
    """Profile count, or None when the packs are not installed, so capabilities still answer."""
    try:
        return len(load_declarative_profiles())
    except ValueError:
        return None


def _binary_profile_count():
    try:
        return len(load_builtin_binary_profiles())
    except ValueError:
        return None


def capabilities():
    return {"tier_1": ["crates/adapter-mavlink", "crates/adapter-usv-json"],
            "observation": "VerticalProfile",
            "formats": ["civil CTD CSV", "decoded IMC CSV", "Argo", "OceanGliders"],
            "ocean": "python/musubi_ocean", "musubi-node": "crates/musubi-node",
            "agent_adapter_kit": ["docs/build-an-adapter-with-ai.md",
                                  "scripts/musubi_adapter_init.py", "crates/conformance"],
            "declarative_profile_count": _declarative_profile_count(),
            "binary_profile_count": _binary_profile_count(),
            "atlas": "python/musubi_bridges/atlas.py", "synthesizer": "python/musubi_bridges/synthesizer.py",
            "binary_bus": "python/musubi_bridges/binary_bus.py",
            "binary_synthesizer": "python/musubi_bridges/binary_synthesizer.py",
            "field_triage": "python/musubi_bench/field_triage.py",
            "urdf_import": "python/musubi_bench/urdf_import.py",
            "sitl_harness": "python/musubi_bench/sitl_harness.py",
            "domain_regime": "python/musubi_bench/domain_regime.py",
            "snapshot_renderer": "python/musubi_bench/snapshot_renderer.py",
            "iteration_report": "python/musubi_bench/iteration_report.py"}


class LocalClient(MusubiNodeClient):
    """Use the client's health/stats interface with a bounded response transport."""

    def request(self, op, **fields):
        if op == "observations":
            if set(fields) != {"after"} or type(fields["after"]) is not int or not 0 <= fields["after"] < 2**64:
                raise ValueError("invalid observation cursor")
        elif fields or op not in ("health", "stats"):
            raise ValueError("unsupported node operation")
        if self.unix is not None:
            family, address = socket.AF_UNIX, str(self.unix)
        else:
            family = socket.AF_INET6 if ":" in self.listen[0] else socket.AF_INET
            address = self.listen
        deadline = time.monotonic() + self.timeout
        with socket.socket(family, socket.SOCK_STREAM) as conn:
            conn.settimeout(self.timeout)
            conn.connect(address)
            conn.sendall(json.dumps({"op": op, **fields}).encode() + b"\n")
            data = bytearray()
            while len(data) <= LIMIT:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("node response timed out")
                conn.settimeout(remaining)
                chunk = conn.recv(min(65536, LIMIT + 1 - len(data)))
                if not chunk:
                    raise ValueError("incomplete node response")
                line, sep, _ = chunk.partition(b"\n")
                data.extend(line)
                if sep:
                    return json.loads(data.decode("utf-8"))
            raise ValueError("node response exceeds 1 MiB")


def socket_path(root, value):
    path = relative(root, value)
    # The server trusts the launching account. Refuse directories where
    # another account could replace a validated socket before connect().
    parent = root
    for part in (Path("."), *path.parts[:-1]):
        parent = parent / part
        info = parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, os.getuid())
                or info.st_mode & 0o022):
            raise ValueError("socket directory must be owned and writable only by a trusted account")
    endpoint = root / path
    if not stat.S_ISSOCK(endpoint.lstat().st_mode):
        raise ValueError("expected a Unix socket inside the checkout")
    return endpoint


def node(root, args, name):
    if "host" in args or "port" in args:
        if "unix" in args or "port" not in args:
            raise ValueError("provide a TCP port or a Unix socket")
        host = args.get("host", "127.0.0.1")
        ip = ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)
        if not ip.is_loopback:
            raise ValueError("loopback addresses only")
        client = LocalClient(listen=(str(ip), args["port"]), timeout=2)
    else:
        path = socket_path(root, args.get("unix", "musubi-node.sock"))
        client = LocalClient(unix=path, timeout=2)
    if name == "musubi_audit_embodied_evidence":
        result = client.request("observations", after=args.get("after", 0))
    else:
        result = client.health() if name == "musubi_node_health" else client.stats()
    if not isinstance(result, dict) or result.get("ok") is not True:
        raise ValueError("node did not return a successful response")
    return result


def bridge(root, csv, profile_id, platform_id, format="civil", **metadata):
    convert = kit(root, "ocean_profile_bridge.py")["convert"]
    envelope = convert(io.StringIO(csv.removeprefix("\ufeff"), newline=""), format,
                       profile_id=profile_id, platform_id=platform_id, **metadata)
    return {"envelope": envelope, "mark_status": envelope["claim"]["mark"]["status"]}


def scaffold(root, name, kind="rust", domain="unknown", target_dir=None):
    dest = relative(root, target_dir or f"adapters/{name}")
    if dest.parent != Path("adapters") or not re.fullmatch(SLUG, dest.name):
        raise ValueError("target_dir must be adapters/<slug>")
    generator = kit(root, "musubi_adapter_init.py")
    base = Path("../..")
    if kind == "rust":
        files = generator["rust_files"](name, domain, base)
        commands = ["cargo test --lib", "cargo test --test conformance"]
    else:
        files = generator["ocean_files"](name, base)
        commands = ["python3 test_profile_bridge.py"]
    with directory(None, root) as repo, directory(repo, "adapters", create=True) as output:
        try:
            os.stat(dest.name, dir_fd=output, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError("target directory already exists")
        stage = ".scaffold-" + secrets.token_hex(16)
        with ExitStack() as handles, ExitStack() as rollback:
            os.mkdir(stage, mode=0o700, dir_fd=output)
            rollback.callback(os.rmdir, stage, dir_fd=output)
            target = handles.enter_context(directory(output, stage))
            parents = {Path("."): target}
            for filename, content in files.items():
                path = Path(filename)
                if path.parent not in parents:
                    os.mkdir(path.parent, dir_fd=target)
                    rollback.callback(os.rmdir, path.parent, dir_fd=target)
                    parents[path.parent] = handles.enter_context(directory(target, path.parent))
                parent = parents[path.parent]
                fd = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                             0o600, dir_fd=parent)
                rollback.callback(os.unlink, path.name, dir_fd=parent)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(content)
            os.rename(stage, dest.name, src_dir_fd=output, dst_dir_fd=output)
            rollback.pop_all()
    return {"directory": dest.as_posix(), "files": sorted(str(dest / f) for f in files),
            "next_steps": commands}


FORBIDDEN = set("""
execute dispatch arm disarm send connect ack land send_command put_object delete_object actuate takeoff goto
command set_mode write tasking assign upload_mission fire launch release engage jam
deploy_payload override_control inject_command transmit_command broadcast_command terminate
kill_switch
""".split())


def scan(root, path, run_conformance=False):
    path = relative(root, path)
    if path.parts[-2:] != ("src", "lib.rs"):
        raise ValueError("expected an adapter src/lib.rs")
    source = read_source(root, path)
    findings = []
    offset, line_number = 0, 1
    for match in re.finditer(r"\bunsafe\b|\b(?:r#)?(\w+)\s*(?:::\s*<|[<(])", source):
        if match.group() == "unsafe" or match[1] in FORBIDDEN:
            line_number += source.count("\n", offset, match.start())
            offset = match.start()
            findings.append({"token": match[1] or "unsafe", "line": line_number})
    for required in ("derive_mark", "quarantine_payload_size"):
        if not re.search(r"\b" + required + r"\s*\(", source):
            findings.append({"missing": required})
    report = {"passed": not findings, "findings": findings}
    if run_conformance:
        # Caller-selected source is data only. Never run Cargo in its directory.
        result = subprocess.run(["cargo", "test", "--manifest-path", "Cargo.toml", "--frozen",
                                 "-p", "musubi-conformance"],
                                cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, timeout=180, check=False)
        report["checkout_conformance"] = {"passed": result.returncode == 0,
                                         "exit_code": result.returncode}
    return report


def reconstruct_source(root, studio, args):
    """Parameter text, or a log's embedded parameters, and the source name for one reconstruction."""
    if ("param_text" in args) == ("path" in args):
        raise ValueError("provide param_text or path")
    if "param_text" in args:
        return args["param_text"], "fc.params"
    name = Path(args["path"]).name
    data = capture_bytes(root, studio, args["path"], PARAM_FILES + PARAM_LOGS)
    if Path(name).suffix.lower() in PARAM_FILES:
        if len(data) > LIMIT:
            raise ValueError("parameter file exceeds 1 MiB")
        return data.decode("utf-8-sig"), name
    params = inspect_log(data, name, paired=False)["extracted_params"]
    if not params:
        raise ValueError("the log carries no embedded controller parameters")
    return params, name


def _strict_json(text, label):
    try:
        return json.loads(text, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(f"non-finite {label}")))
    except RecursionError as exc:
        raise ValueError(f"{label} nested too deeply") from exc


def _checked_checkout_dir(root, value):
    if Path(value).is_absolute():
        raise ValueError("expected a checkout-relative directory")
    rel = relative(root, value)
    with ExitStack() as stack:
        parent = stack.enter_context(directory(None, root))
        for part in rel.parts:
            parent = stack.enter_context(directory(parent, part))
    resolved = (root / rel).resolve(strict=True)
    base = root.resolve(strict=True)
    if base not in (resolved, *resolved.parents):
        raise ValueError("directory escapes checkout")
    return resolved


def _checked_checkout_output_file(root, value, suffix=".png"):
    if Path(value).is_absolute():
        raise ValueError("expected a checkout-relative output path")
    rel = relative(root, value)
    if rel.suffix.lower() != suffix:
        raise ValueError(f"expected a {suffix} output path")
    base = root.resolve(strict=True)
    target = base / rel
    cur = base
    for part in rel.parts[:-1]:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("refusing symlink parent directory")
    if target.is_symlink():
        raise ValueError("refusing symlink output file")
    return target


def _checked_checkout_output_dir(root, value):
    if Path(value).is_absolute():
        raise ValueError("expected a checkout-relative output directory")
    rel = relative(root, value)
    base = root.resolve(strict=True)
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError("refusing symlink output directory")
    return base / rel


def _sitl_kwargs(fn, physics_mode):
    if physics_mode is not None and "physics_mode" in inspect.signature(fn).parameters:
        return {"physics_mode": physics_mode}
    return {}


def _load_checkout_rig(root, rel_value, definitions):
    if Path(rel_value).is_absolute():
        raise ValueError("expected a checkout-relative JSON rig file")
    path = relative(root, rel_value)
    if path.suffix != ".json":
        raise ValueError("expected a checkout-relative JSON rig file")
    obj = parse_asset(read_source(root, path))
    if not isinstance(obj, dict) or "parts" not in obj or "chassis" not in obj:
        raise ValueError("expected a rig object with chassis and parts")
    return normalize_rig(obj, asset_catalog=definitions)


def _evidence_rows(value):
    if isinstance(value, str):
        try:
            value = _strict_json(value, "evidence")
        except json.JSONDecodeError:
            value = [_strict_json(line, "evidence") for line in value.splitlines() if line.strip()]
            if not value:
                raise ValueError("empty evidence")
        if isinstance(value, dict):
            value = value.get("items", [value])
    if not isinstance(value, list) or not all(isinstance(row, dict) for row in value):
        raise ValueError("expected evidence objects")
    json.dumps(value, allow_nan=False)
    return value


def call(root, name, args, studio_dir=None):
    validate(name, args)
    if name == "musubi_audit_embodied_evidence":
        from musubi_bench.embodied_view import build_embodied_spatial_ui
        from musubi_py import summarize_embodied_observations
        if "observations_json" in args:
            if args.keys() & (ENDPOINT.keys() | {"after"}):
                raise ValueError("choose saved evidence or a local endpoint")
            items = args["observations_json"]
        else:
            items = node(root, args, name).get("items")
        report = summarize_embodied_observations(
            _evidence_rows(items), invalidations=_evidence_rows(args.get("invalidations_json", [])))
        return dict(report, scene_sui=build_embodied_spatial_ui(report))
    if name in ("musubi_evaluate_system_assembly", "musubi_evaluate_inverse_dynamics", "musubi_evaluate_system_drc", "musubi_evaluate_hbom_swap", "musubi_import_c2a_tlm"):
        from musubi_bench.mechanism_graph import evaluate_configuration_space_drc
        from musubi_bench.open_hbom import evaluate_part_swap_impact
        from musubi_bridges.space_ccsds_c2a import import_c2a_tlm
        try:
            if name == "musubi_evaluate_system_assembly":
                from musubi_bench.system_assembly import evaluate_system_assembly
                return evaluate_system_assembly(
                    json.loads(args["assembly_json"]), json.loads(args.get("events_json", "[]")),
                    json.loads(args.get("state_json", "{}")), json.loads(args.get("evidence_json", "{}")))
            if name == "musubi_import_c2a_tlm":
                return import_c2a_tlm(args["text"])
            system = json.loads(args["system_json"])
            if name == "musubi_evaluate_inverse_dynamics":
                from musubi_bench.multibody_dynamics import (
                    compute_rnea_inverse_dynamics, evaluate_duty_coupled_mission_erc,
                    compare_external_simulation_evidence,
                )
                state = json.loads(args.get("state_json", "{}"))
                result = {
                    "rnea": compute_rnea_inverse_dynamics(system, **state),
                    "mission_erc": evaluate_duty_coupled_mission_erc(system, json.loads(args["duty_profile_json"])),
                    "human_review_required": True,
                }
                if "sim_samples_json" in args:
                    result["external_simulation"] = compare_external_simulation_evidence(
                        system, json.loads(args["sim_samples_json"]))
                return result
            if name == "musubi_evaluate_system_drc":
                return evaluate_configuration_space_drc(system, args.get("transition_steps", 4))
            return evaluate_part_swap_impact(system, json.loads(args["hbom_json"]), args["instance_id"],
                                             json.loads(args["replacement_json"]), json.loads(args["mission_json"]))
        except (KeyError, AttributeError, TypeError, IndexError, ArithmeticError, RecursionError) as exc:
            raise ValueError("Invalid mechanism, inventory or telemetry document") from exc
    if name == "musubi_list_capabilities":
        return capabilities()
    if name in ("musubi_node_health", "musubi_node_stats"):
        return node(root, args, name)
    if name == "musubi_bridge_ocean_csv":
        return bridge(root, **args)
    if name == "musubi_scaffold_adapter":
        return scaffold(root, **args)
    if name == "musubi_check_adapter_surface":
        return scan(root, **args)
    if name == "musubi_query_atlas":
        filters = {k: args[k] for k in ("domain", "wire_family", "evidence_tier", "query", "limit") if k in args}
        result = query_atlas(repo_root=root, **filters)
        if "sample_text" in args:
            result["identification"] = identify_and_decode(args["sample_text"], filename=args.get("filename", ""),
                                                           repo_root=root)
        elif "filename" in args:
            raise ValueError("filename needs sample_text")
        return result
    if name == "musubi_synthesize_profile":
        return synthesize_profile(args["sample_text"], name=args.get("name", "custom_sensor"),
                                  domain=args.get("domain", "unknown"))
    if name == "musubi_synthesize_binary_profile":
        sources = [k for k in ("dbc_text", "c_struct_text", "spec_json") if k in args]
        if len(sources) != 1:
            raise ValueError("provide exactly one of dbc_text, c_struct_text or spec_json")
        spec = None
        if "spec_json" in args:
            spec = _strict_json(args["spec_json"], "spec_json")
            if not isinstance(spec, dict):
                raise ValueError("spec_json must be a JSON object")
        samples = None
        if "sample_hex_frames_json" in args:
            samples = _strict_json(args["sample_hex_frames_json"], "sample_hex_frames_json")
            if not isinstance(samples, list) or not all(isinstance(s, str) for s in samples):
                raise ValueError("sample_hex_frames_json must be a JSON array of hex strings")
        return synthesize_binary_profile(dbc_text=args.get("dbc_text"), c_struct_text=args.get("c_struct_text"),
                                         spec=spec, sample_hex_frames=samples,
                                         name=args.get("name", "custom_binary_sensor"),
                                         domain=args.get("domain", "ground"),
                                         endian=args.get("endian", "little"))
    studio_dir = studio_dir or os.environ.get("MUSUBI_STUDIO_DIR") or root / ".musubi-studio"
    if name == 'musubi_sim_export':
        options = dict(args)
        if 'rig_path' in options:
            options['rig'] = _load_checkout_rig(root, options.pop('rig_path'), catalog(studio_dir))
        return StudioStore(studio_dir).sim_export(**options)
    if name == 'musubi_sim_present':
        return StudioStore(studio_dir).sim_present(**args)
    if name == "musubi_triage_field_log":
        if ("path" in args) == ("sample_text" in args):
            raise ValueError("provide path or sample_text")
        if "path" in args:
            payload = capture_bytes(root, studio_dir, args["path"], TRIAGE_FILES)
            src_name = args.get("source_name") or Path(args["path"]).name
        else:
            payload = args["sample_text"].encode("utf-8")
            src_name = args.get("source_name", "field_sample")
        return triage_field_input(payload, source_name=src_name, domain_hint=args.get("domain_hint"),
                                  bench_context=args.get("bench_context", "field_log"),
                                  privacy_mode=args.get("privacy_mode", "internal"))
    if name == "musubi_import_urdf":
        if ("urdf_text" in args) == ("path" in args):
            raise ValueError("provide urdf_text or path")
        if "path" in args:
            if Path(args["path"]).is_absolute():
                raise ValueError("expected a checkout-relative URDF file")
            rel = relative(root, args["path"])
            if rel.suffix.lower() not in (".urdf", ".xml"):
                raise ValueError("expected a .urdf or .xml file")
            xml_text = read_source(root, rel)
            src_name = rel.name
        else:
            xml_text = args["urdf_text"]
            src_name = "inline.urdf"
        mesh_root = _checked_checkout_dir(root, args["mesh_root"]) if "mesh_root" in args else None
        result = import_urdf(xml_text, mesh_root=mesh_root, chassis_override=args.get("chassis_override"))
        result["source_name"] = src_name
        if not args.get("save_in_studio", False):
            result.update(saved_in_studio=False, run_id=None)
            return result
        custom_parts = (result.get("custom_catalog") or {}).get("parts") or {}
        if custom_parts:
            parts_dir = Path(studio_dir) / "catalog" / "parts"
            parts_dir.mkdir(parents=True, exist_ok=True)
            for slug, manifest in custom_parts.items():
                (parts_dir / f"{slug}.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        store = StudioStore(studio_dir)
        saved = store.compose(result["rig"])
        result.update(saved_in_studio=True, run_id=saved["run_id"], rig_id=saved["rig_id"],
                      revision_num=saved["revision_num"])
        return result
    if name == "musubi_run_sitl_check":
        primary_flags = [k for k in ("run_id", "rig_path", "param_text") if k in args]
        if len(primary_flags) > 1:
            raise ValueError("choose at most one of run_id, rig_path or param_text")
        compare_flags = [k for k in ("compare_run_id", "compare_rig_path") if k in args]
        if len(compare_flags) > 1:
            raise ValueError("choose at most one of compare_run_id or compare_rig_path")
        faults = None
        if "faults_json" in args:
            faults = _strict_json(args["faults_json"], "faults_json")
            if not isinstance(faults, list) or not all(isinstance(f, dict) for f in faults):
                raise ValueError("faults_json must be a JSON array of fault objects")
        duration = args.get("duration_s", 60.0)
        seed = args.get("seed", 42)
        pmode = args.get("physics_mode")
        definitions = catalog(studio_dir)
        store = None
        if "rig_path" in args:
            primary = _load_checkout_rig(root, args["rig_path"], definitions)
        elif "param_text" in args:
            primary = args["param_text"]
        else:
            store = StudioStore(studio_dir)
            primary = store.get(args.get("run_id"))["rig"]
        if not compare_flags:
            return run_sitl_verification(primary, duration_s=duration, faults=faults, seed=seed,
                                         asset_catalog=definitions, **_sitl_kwargs(run_sitl_verification, pmode))
        if "compare_rig_path" in args:
            secondary = _load_checkout_rig(root, args["compare_rig_path"], definitions)
        else:
            store = store or StudioStore(studio_dir)
            secondary = store.get(args["compare_run_id"])["rig"]
        return compare_sitl_revisions(primary, secondary, duration_s=duration, faults=faults, seed=seed,
                                      asset_catalog=definitions, **_sitl_kwargs(compare_sitl_revisions, pmode))
    if name == "musubi_render_snapshot":
        primary_flags = [k for k in ("run_id", "rig_path", "param_text") if k in args]
        if len(primary_flags) > 1:
            raise ValueError("choose at most one of run_id, rig_path or param_text")
        definitions = catalog(studio_dir)
        sitl_card = None
        if "rig_path" in args:
            target = _load_checkout_rig(root, args["rig_path"], definitions)
        elif "param_text" in args:
            rebuilt = reconstruct_rig(args["param_text"], source_name="snapshot.params", asset_catalog=definitions)
            target = rebuilt["rig"]
        else:
            store = StudioStore(studio_dir)
            target = store.get(args.get("run_id"))
        if args.get("run_sitl", False):
            rig_for_sitl = target["rig"] if isinstance(target, dict) and "frames" in target and "rig" in target else target
            pmode = args.get("physics_mode")
            sitl_card = run_sitl_verification(rig_for_sitl, duration_s=args.get("duration_s", 60.0),
                                              asset_catalog=definitions, **_sitl_kwargs(run_sitl_verification, pmode))
            target = sitl_card
        out_file = _checked_checkout_output_file(root, args["out_path"]) if "out_path" in args else None
        res = render_snapshot(target, view=args.get("view", "quad_panel"), width=args.get("width", 1280),
                              frame_index=args.get('frame_index', 0),
                              height=args.get("height", 800), sitl_card=sitl_card, asset_catalog=definitions,
                              out_path=out_file)
        if out_file is not None:
            res["out_path"] = relative(root, args["out_path"]).as_posix()
        return res
    if name == "musubi_generate_iteration_report":
        b_flags = [k for k in ("before_run_id", "before_rig_path", "before_param_text") if k in args]
        a_flags = [k for k in ("after_run_id", "after_rig_path", "after_param_text") if k in args]
        if len(b_flags) != 1 or len(a_flags) != 1:
            raise ValueError("provide exactly one before_* and one after_* source")
        faults = None
        if "faults_json" in args:
            faults = _strict_json(args["faults_json"], "faults_json")
            if not isinstance(faults, list) or not all(isinstance(f, dict) for f in faults):
                raise ValueError("faults_json must be a JSON array of fault objects")
        definitions = catalog(studio_dir)
        store = None

        def _resolve_side(prefix):
            nonlocal store
            if f"{prefix}_rig_path" in args:
                return _load_checkout_rig(root, args[f"{prefix}_rig_path"], definitions)
            if f"{prefix}_param_text" in args:
                return reconstruct_rig(args[f"{prefix}_param_text"], source_name=f"{prefix}.params",
                                       asset_catalog=definitions)["rig"]
            store = store or StudioStore(studio_dir)
            run_obj = store.get(args[f"{prefix}_run_id"])
            return run_obj if len(run_obj.get("frames") or ()) > 1 else run_obj["rig"]

        before_in = _resolve_side("before")
        after_in = _resolve_side("after")
        out_dir = _checked_checkout_output_dir(root, args["output_dir"]) if "output_dir" in args else None
        rep = generate_iteration_report(
            before_in, after_in, title=args.get("title"), duration_s=args.get("duration_s", 60.0),
            faults=faults, seed=args.get("seed", 42), physics_mode=args.get("physics_mode", "auto"),
            asset_catalog=definitions, output_dir=out_dir,
        )
        if out_dir is not None:
            rel_dir = relative(root, args["output_dir"]).as_posix()
            rep["written_files"] = [f"{rel_dir}/{Path(p).name}" for p in rep["written_files"]]
        return rep
    if name == "musubi_list_uxv_assets":
        return assets(studio_dir)
    if name == "musubi_scaffold_uxv_asset":
        folder = args.get("target_dir", str(default_folder(root, args["category"])))
        if Path(folder).is_absolute():
            raise ValueError("target_dir must be checkout-relative")
        dest = relative(root, str(Path(folder) / (args["slug"] + ".json")))
        source = scaffold_source(args["category"], args["slug"], args.get("domain"))
        create_asset(root, dest, source)
        return {"path": dest.as_posix()}
    if name == "musubi_check_uxv_asset":
        path = relative(root, args["path"])
        if Path(args["path"]).is_absolute() or path.suffix != ".json":
            raise ValueError("expected a checkout-relative JSON file")
        return check_asset(read_source(root, path), path, studio_dir)
    if name == "musubi_run_drc" and "rig_path" in args:
        if "run_id" in args:
            raise ValueError("choose run_id or rig_path")
        path = relative(root, args["rig_path"])
        if Path(args["rig_path"]).is_absolute() or path.suffix != ".json":
            raise ValueError("expected a checkout-relative JSON rig file")
        obj = parse_asset(read_source(root, path))
        if not isinstance(obj, dict) or "parts" not in obj or "chassis" not in obj:
            raise ValueError("expected a rig object with chassis and parts")
        definitions = catalog(studio_dir)
        rig = normalize_rig(obj, asset_catalog=definitions)
        audit = audit_fc_params(rig, args["param_text"], asset_catalog=definitions) if "param_text" in args else None
        return run_drc(rig, asset_catalog=definitions, param_audit=audit,
                       include_8axis=args.get("include_8axis", False))
    if name == "musubi_reconstruct_rig":
        source, filename = reconstruct_source(root, studio_dir, args)
        if not args.get("save_in_studio", True):
            # Preview only: nothing is written, so no Studio index is created either.
            result = reconstruct_rig(source, source_name=filename, asset_catalog=catalog(studio_dir))
            return {k: result[k] for k in RECONSTRUCTED} | dict(
                rig_id=result["rig"]["rig_id"], run_id=None, saved_in_studio=False, rig=result["rig"],
                drc_report=result["drc_report"], param_audit=result["param_audit"])
    store = StudioStore(studio_dir)
    try:
        if name == "musubi_reconstruct_rig":
            meta = store.reconstruct(source, filename=filename)["reconstruction"]
            run = store.get(meta["run_id"])
            return {k: meta[k] for k in RECONSTRUCTED} | dict(
                rig_id=meta["rig_id"], run_id=meta["run_id"], revision_num=meta["revision_num"], saved_in_studio=True,
                rig=run["rig"], drc_report=run["drc_report"], param_audit=run.get("param_audit"))
        if name == "musubi_run_drc":
            run = store.get(args.get("run_id"))
            inc8 = args.get("include_8axis", False)
            if "param_text" not in args and not inc8:
                return run["drc_report"]
            definitions = catalog(store.root)
            audit = audit_fc_params(run["rig"], args["param_text"], asset_catalog=definitions) if "param_text" in args else run.get("param_audit")
            return run_drc(run["rig"], asset_catalog=definitions, param_audit=audit, include_8axis=inc8)
        if name == "musubi_export_rig_config":
            return store.export(**args)
        if name == "musubi_audit_fc_params":
            record = args.get("record_run", args.get("record_in_studio", False))
            if "record_in_studio" in args and record != args["record_in_studio"]:
                raise ValueError("conflicting record flags")
            return store.audit(args["param_text"], args.get("run_id"), record)
        if name == "musubi_analyze_flight_log":
            data = capture_bytes(root, store.root, args["path"])
            return store.import_log(data, Path(args["path"]).name, args.get("bind_current_rig", True),
                                    args.get("baseline_run_id"))
        if name == "musubi_compose_uxv":
            rig = dict(name=args["name"], chassis=args["chassis"], parts=_strict_json(args["parts_json"], "parts_json"),
                       safety_cage=_strict_json(args.get("safety_cage_json", "{}"), "safety_cage_json"))
            if "chassis_span_m" in args:
                rig["chassis_span_m"] = args["chassis_span_m"]
            if "rig_options_json" in args:
                opts = _strict_json(args["rig_options_json"], "rig_options_json")
                if not isinstance(opts, dict):
                    raise ValueError("rig_options_json must be a JSON object")
                rig.update(opts)
            return store.compose(rig)
        if name == "musubi_record_run":
            rig = json.loads(args["rig_json"]) if "rig_json" in args else None
            if "rig_json" in args and not isinstance(rig, dict):
                raise ValueError("expected a rig object")
            comparison = {k: args[k] for k in ("comparison_mode", "reference_label", "secondary_label", "basis_note")
                          if k in args}
            return store.record(args["title"], json.loads(args["frames_json"]), rig, args.get("baseline_run_id"),
                                **comparison)
        if "field_note" in args:
            rid = args.get("run_id") or store.get()["run_id"]
            store.add_note(rid, args["field_note"], args.get("t_s", 0.), args.get("part_id"))
            return store.inspect(rid)
        if "t_s" in args or "part_id" in args:
            raise ValueError("note time and part require a field note")
        return store.inspect(args.get("run_id"))
    except RecursionError as exc:
        raise ValueError("JSON input nested too deeply") from exc
