#!/usr/bin/env python3
"""Export Musubi Studio as a static, read-only browser demo.

The output directory holds the unmodified Studio UI plus `demo-bundle.json`: the four
bundled synthetic runs, their agent briefs, their FC / URDF exports and the decoded
built-in sample logs, all produced by the real Studio store in a throwaway directory.
`index.html` gains a `musubi-static-demo` marker, which switches the UI to read that
bundle instead of a local server, and a Content-Security-Policy that keeps every fetch
same-origin. Nothing is downloaded, uploaded or timestamped; the same checkout always
produces the same bytes.

    python3 scripts/export_studio_demo.py --out _site
"""

import argparse
import html.parser
import json
from pathlib import Path
import re
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
from musubi_bench.log_samples import SAMPLES, sample_bytes  # noqa: E402
from musubi_bench.server import CSP, UI_DIR  # noqa: E402
from musubi_bench.studio import Studio  # noqa: E402
from musubi_bench.studio_samples import EPOCH  # noqa: E402
from musubi_bench.studio_store import StudioStore, brief  # noqa: E402

BUNDLE = "demo-bundle.json"
SCHEMA = "musubi.studio.static-demo/1"
# What a brief's verify command names; the same directory the README quickstart uses.
STUDIO_DIR = Path("/tmp/musubi-studio")
TARGETS = ("ardupilot", "px4", "ros2_urdf")
UI_SUFFIXES = {".html", ".js", ".css", ".svg"}
CHARSET = '<meta charset="utf-8">'
MARKERS = (f'\n  <meta http-equiv="Content-Security-Policy" content="{CSP}">'
           f'\n  <meta name="musubi-static-demo" content="{BUNDLE}">')
NOTICE = ("Static, read-only browser demo of Musubi Studio. Every run is synthetic and generated "
          "by musubi_bench; no device data, no server, no network beyond this page (egress=0).")
STAMP_KEYS = {"created_at_ms", "updated_at_ms", "server_time_ms"}
GENERATED_ID = re.compile(r"\b(run|rig|note|live)-[0-9a-f]{32}\b")
URL = re.compile(r"https?://[^\s\"'<>)]*")
ALLOWED_URLS = {"http://www.w3.org/2000/svg"}
PERSONAL = ("/private/", "/var/folders/", "C:\\Users", "\\AppData\\")


class ExportError(RuntimeError):
    pass


def canonical(value, ids):
    """Replace a sample import's generated identifiers and wall-clock stamps with fixed values."""
    if isinstance(value, dict):
        return {k: EPOCH if k in STAMP_KEYS and type(v) is int else canonical(v, ids) for k, v in value.items()}
    if isinstance(value, list):
        return [canonical(v, ids) for v in value]
    if isinstance(value, str):
        return GENERATED_ID.sub(lambda m: ids[m.group(0)], value)
    return value


def briefs_for(run):
    keyed = {"": brief(run, STUDIO_DIR)}
    keyed.update({f"event:{e['event_id']}": brief(run, STUDIO_DIR, event_id=e["event_id"]) for e in run["events"]})
    keyed.update({f"part:{p['part_id']}": brief(run, STUDIO_DIR, part_id=p["part_id"]) for p in run["rig"]["parts"]})
    return keyed


def exports_for(store, run_id):
    out = {}
    for target in TARGETS:
        try:
            out[target] = store.export(target, run_id)
        except ValueError as exc:  # the server answers the same request with this message
            out[target] = {"error": str(exc)}
    return out


def seeded(work):
    """The first-open state and each bundled run as the local server returns it once selected."""
    engine = Studio(work)
    try:
        store = engine.store
        meta = {k: v for k, v in engine.meta().items() if k != "asset_catalog"}
        state = store.state()
        runs, briefs, exports = {}, {}, {}
        for entry in state["runs"]:
            run_id = entry["run_id"]
            store.select(run_id)
            runs[run_id] = store.state()["active_run"]
            briefs[run_id] = briefs_for(runs[run_id])
            exports[run_id] = exports_for(store, run_id)
        return meta, state, runs, briefs, exports
    finally:
        engine.close()


def sample_run(work, sample):
    """One built-in sample log decoded into a fresh store, with deterministic identifiers."""
    store = StudioStore(work)
    store.import_log(sample_bytes(sample["id"]), sample["filename"])
    state = store.state()
    run_id = state["active_run_id"]
    slug = sample["id"].replace("_", "-")
    ids = {}
    for match in GENERATED_ID.finditer(json.dumps(state)):
        token, prefix = match.group(0), match.group(1)
        if token not in ids:
            n = sum(v.startswith(f"{prefix}-sample-{slug}") for v in ids.values())
            ids[token] = f"{prefix}-sample-{slug}" + (f"-{n + 1}" if n else "")
    if run_id not in ids:
        raise ExportError(f"sample {sample['id']} did not produce a generated run identifier")
    entry = next(e for e in state["runs"] if e["run_id"] == run_id)
    record = canonical(dict(entry=entry, run=state["active_run"]), ids)
    return record, canonical(exports_for(store, run_id), ids), ids[run_id]


def build_bundle(work):
    meta, state, runs, briefs, exports = seeded(work / "seeded")
    meta = dict(meta, mode="static-demo", static_demo=True, studio_dir="static", node_endpoint=None,
                live_connected=False)
    samples = {}
    for sample in state["log_samples"]:
        record, sample_exports, run_id = sample_run(work / sample["id"], sample)
        samples[sample["id"]] = record
        briefs[run_id] = briefs_for(record["run"])
        exports[run_id] = sample_exports
    known = {s["id"] for s in SAMPLES}
    if set(samples) - known:
        raise ExportError("unexpected sample log identifier")
    state = dict(state, server_time_ms=EPOCH)
    return dict(schema=SCHEMA, notice=NOTICE, meta=meta, state=state, runs=runs,
                sample_runs=samples, briefs=briefs, rig_exports=exports)


def serialize(obj):
    return (json.dumps(obj, ensure_ascii=True, allow_nan=False, sort_keys=True, separators=(",", ":")) + "\n").encode()


def static_index(text):
    if text.count(CHARSET) != 1 or "musubi-static-demo" in text:
        raise ExportError("index.html does not carry exactly one charset declaration to anchor the demo marker")
    return text.replace(CHARSET, CHARSET + MARKERS)


class Tags(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.meta = []

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            self.meta.append(dict(attrs))


def check_index(text):
    parser = Tags()
    parser.feed(text)
    parser.close()
    names = [m.get("content") for m in parser.meta if m.get("name") == "musubi-static-demo"]
    policies = [m.get("content") for m in parser.meta if m.get("http-equiv") == "Content-Security-Policy"]
    if names != [BUNDLE] or policies != [CSP]:
        raise ExportError("index.html must carry one static-demo marker and the Studio CSP")


def scan(name, data, private_roots):
    text = data.decode("utf-8")
    for url in URL.findall(text):
        if url not in ALLOWED_URLS:
            raise ExportError(f"{name} carries an external URL")
    if re.search(r"(?i)/(?:users|home)/", text):
        raise ExportError(f"{name} carries a host path")
    for token in (*PERSONAL, *private_roots):
        if token and token in text:
            raise ExportError(f"{name} carries a host path")
    if GENERATED_ID.search(text):
        raise ExportError(f"{name} carries a nondeterministic identifier")


def export(out):
    out = Path(out)
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        raise ExportError("--out must be a new or empty directory")
    files = {}
    for path in sorted(UI_DIR.iterdir()):
        if path.is_symlink() or not path.is_file() or path.suffix not in UI_SUFFIXES:
            continue
        files[path.name] = path.read_bytes()
    if "index.html" not in files or "main.js" not in files or "api.js" not in files:
        raise ExportError("the Studio UI directory is incomplete")
    index = static_index(files["index.html"].decode("utf-8"))
    check_index(index)
    files["index.html"] = index.encode("utf-8")
    with tempfile.TemporaryDirectory(prefix="musubi-demo-") as tmp:
        work = Path(tmp)
        files[BUNDLE] = serialize(build_bundle(work))
        roots = {tmp, str(work.resolve())}
        for name, data in files.items():
            scan(name, data, roots)
    out.mkdir(parents=True, exist_ok=True)
    for name in sorted(files):
        target = out / name
        target.write_bytes(files[name])
        target.chmod(0o644)
    return sorted(files)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", required=True, type=Path, help="new or empty directory for the static site")
    args = parser.parse_args(argv)
    try:
        names = export(args.out)
    except (ExportError, ValueError, OSError) as exc:
        parser.exit(2, f"static demo export refused: {exc}\n")
    print(f"static demo: {len(names)} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
