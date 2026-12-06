"""Shared local Studio state. Publish the index last while holding the writer lock."""

from contextlib import contextmanager
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import shlex
import tempfile

from .catalog_loader import PRIVATE, catalog
from .fc_params import audit_fc_params, export_rig_config
from .pre_arm import pre_arm
from .rig_revisions import iteration_diff, rig_changes
from .studio_replay import log_run
from .provenance import observation_comparison, recording_comparison, sample_comparison
from .log_samples import SAMPLES
from .spatial import ident, inspect_mounts, inspection, new_id, normalize_rig, now_ms, number, recorded
from .studio_samples import sample, sample_id


def atomic_json(path, obj):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            json.dump(obj, stream, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            stream.flush()
            stream.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def load(path):
    if path.is_symlink():
        raise ValueError("expected a local studio file")
    with path.open(encoding="utf-8") as stream:
        return json.load(stream)


def brief(run, directory, part_id=None, event_id=None):
    parts = run["rig"]["parts"]
    events = run["events"]
    if part_id is not None:
        parts = [p for p in parts if p["part_id"] == part_id]
        if not parts:
            raise ValueError("unknown part_id")
    if event_id is not None:
        events = [e for e in events if e["event_id"] == event_id]
        if not events:
            raise ValueError("unknown event_id")
    elif part_id:
        events = [e for e in events if e["part_id"] == part_id]
    command = f"PYTHONPATH=python python3 -m musubi_bench.cli --studio-dir {shlex.quote(str(directory))} --verify-run {ident(run['run_id'])}"
    rig = run["rig"]
    comparison = run["comparison"]
    lines = [f"# {run['title']}", f"{rig['name']} ({rig['chassis']}) · {run['verdict']}",
             run["summary"]["headline"], "## How this is measured",
             comparison["basis_note"], f"Reference: {comparison['reference_label']}."]
    if comparison["has_secondary"]:
        peak = max((f for f in run["frames"] if f.get("comparison_valid", True)), key=lambda f: math.dist(f["ghost_xyz_m"], f["real_xyz_m"]))
        secondary = comparison["secondary_label"]
        reference = comparison["reference_label"]
        xyz = [round(v, 2) for v in peak["ghost_xyz_m"]]
        ref_xyz = [round(v, 2) for v in peak["real_xyz_m"]]
        gap = round(run["summary"]["max_divergence_m"], 2)
        lines += [f"Compared track: {secondary}. Maximum {comparison['delta_label']}: {gap} m.",
                  f"At {peak['t_s']:.2f} s, {reference} was at {ref_xyz} m and {secondary} at {xyz} m."]
    else:
        lines.append("Single observation stream." if run["source"] != "rig_inspection" else "Static inspection pose.")
    lines += ["## Physical budget", json.dumps(rig["budget"], ensure_ascii=False),
              "## Pre-Arm", run["pre_arm"]["status"]]
    lines.extend(f"- {c['label']} · {c['status']} · {c['detail']}" for c in run["pre_arm"]["checks"])
    if run.get("iteration_diff"):
        diff = run["iteration_diff"]
        lines += ["## Iteration diff", f"Rev {diff['from_revision']} → Rev {diff['to_revision']}",
                  *diff["rig_changes"], json.dumps(diff["outcome_changes"])]
    if run.get("field_notes"):
        lines.append("## Builder field notes")
        lines.extend(f"- {n['t_s']:.3f} s · {n['part_id'] or 'rig'} · {n['author']} · {n['text']}"
                     for n in run["field_notes"])
    lines.append("## Mounted parts")
    for p in parts:
        lines.append(f"- {p['part_id']} · {p['kind']} · mount_xyz_m={p['mount_xyz_m']} · "
                     f"mount_rpy_deg={p['mount_rpy_deg']} · binding={p['binding']} · {p['status']}")
        if p["issue_title"]:
            lines.append(f"  {p['issue_title']}. {p['issue_detail'] or ''}")
    for e in events:
        lines.append(f"- {e['t_s']:.3f} s at {e['xyz_m']} m · {e['title']}. {e['detail']} {e['fix_hint']}")
    lines += ["Keep the observation path strictly read-only (egress=0; Studio evaluates pose bounds offline on recorded runs and sends zero device commands).",
              f"Cage settings: {json.dumps(rig['safety_cage'])}", "## Verify from the checkout", command]
    return dict(schema="musubi.studio.brief/1", run_id=run["run_id"], title=run["title"],
                markdown="\n\n".join(lines), verify_command=command)


class StudioStore:
    def __init__(self, directory):
        path = Path(directory).expanduser()
        if path.is_symlink():
            raise ValueError("studio directory symlink refused")
        self.root = path.resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.index = self.root / "index.json"
        self.pending = self.root / ".pending"
        self.run_dir = self.root / "runs"
        self.rig_dir = self.root / "rigs"
        if self.run_dir.is_symlink() or self.rig_dir.is_symlink():
            raise ValueError("invalid studio runs directory")
        self.run_dir.mkdir(exist_ok=True)
        self.rig_dir.mkdir(exist_ok=True)
        with self.lock():
            if not self.index.exists():
                runs = {n: sample(n) for n in (2, 1, 3, 4)}
                seeds = {self.path(r["run_id"]): r for r in runs.values()}
                seeds.update({self.rig_path(r["rig"]["rig_id"]): r["rig"] for r in runs.values()})
                seeds[self.root / "rig.json"] = runs[2]["rig"]
                if set(self.run_dir.glob("*.json")) - seeds.keys():
                    raise ValueError("studio index missing from existing data")
                # Resume an interrupted bootstrap only if every existing record is an exact seed.
                for path, obj in seeds.items():
                    if path.exists() and load(path) != obj:
                        raise ValueError("existing studio data does not match the initial samples")
                for path, obj in seeds.items():
                    if not path.exists():
                        atomic_json(path, obj)
                atomic_json(self.index, dict(revision=4, active_run_id=sample_id(2), compare_run_id=sample_id(1),
                            runs=[self.entry(r) for r in runs.values()]))

    @contextmanager
    def lock(self):
        with (self.root / ".studio.lock").open("a+b") as lock:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX)
            if self.pending.exists():
                self._finish(load(self.pending))
            yield

    def path(self, run_id):
        return self.run_dir / (ident(run_id) + ".json")

    def rig_path(self, rig_id):
        if self.rig_dir.is_symlink():
            raise ValueError("invalid rig archive")
        return self.rig_dir / (ident(rig_id) + ".json")

    @staticmethod
    def entry(run):
        row = {k: run[k] for k in ("run_id", "title", "subtitle", "verdict", "source", "created_at_ms")}
        return row | dict(chassis=run["rig"]["chassis"], rig_id=run["rig"]["rig_id"])

    def _read(self, index, run_id):
        ident(run_id)
        if not any(r["run_id"] == run_id for r in index["runs"]):
            raise ValueError("unknown run_id")
        run = load(self.path(run_id))
        if "comparison" not in run:
            source = run["source"]
            seeds = {sample_id(n): n for n in range(1, 5)}
            if source == "agent_sim" and run_id in seeds:
                run["comparison"] = sample_comparison(seeds[run_id])
            elif source in ("node", "log_drop", "rig_inspection"):
                placeholder = (source == "log_drop" and run["verdict"] == "ADAPTER_NEEDED" or
                               source == "node" and len(run["frames"]) == 1 and
                               run["frames"][0]["real_xyz_m"] == [0, 0, .5] and
                               run["frames"][0]["signal_state"] == "silent")
                run["comparison"] = observation_comparison(source, placeholder=placeholder)
            else:
                run["comparison"] = recording_comparison()
        if "budget" not in run["rig"]:
            run["rig"] = normalize_rig(run["rig"], self.root)
        run.setdefault("field_notes", [])
        if "pre_arm" not in run:
            _, static = inspect_mounts(deepcopy(run["rig"]), catalog(self.root))
            run["pre_arm"] = pre_arm(run["source"], static, run["events"], run["frames"])
        return run

    def _get(self, index, run_id):
        run = self._read(index, run_id)
        run.pop("iteration_diff", None)
        compare = index["compare_run_id"] if run_id == index["active_run_id"] else None
        compare = compare or run.get("compare_run_id") or run.get("baseline_run_id")
        parent = run["rig"].get("parent_rig_id")
        if parent and not compare:
            for entry in index["runs"]:
                if entry["created_at_ms"] > run["created_at_ms"]:
                    continue
                if entry.get("rig_id") == parent or ("rig_id" not in entry and
                    self._read(index, entry["run_id"])["rig"]["rig_id"] == parent):
                    compare = entry["run_id"]
                    break
        if compare:
            run["iteration_diff"] = iteration_diff(self._read(index, compare), run)
        return run

    def get(self, run_id=None):
        with self.lock():
            index = load(self.index)
            return self._get(index, index["active_run_id"] if run_id is None else run_id)

    def state(self):
        with self.lock():
            index = load(self.index)
            compare = index["compare_run_id"]
            if compare:
                run = self._get(index, compare)
                compare = dict(run_id=compare, title=run["title"], frames=[
                    {k: f[k] for k in ("t_s", "real_xyz_m", "real_rpy_deg")} for f in run["frames"]])
            return dict(schema="musubi.studio.state/1", revision=index["revision"], server_time_ms=now_ms(),
                        active_run_id=index["active_run_id"], compare_run_id=index["compare_run_id"],
                        runs=index["runs"], active_run=self._get(index, index["active_run_id"]),
                        compare_run=compare, asset_catalog=catalog(self.root), log_samples=[s for s in SAMPLES if s["id"] != "ocean_argo_cast"])

    def select(self, run_id, compare=None):
        with self.lock():
            index = load(self.index)
            self._get(index, run_id)
            if compare is not None:
                self._get(index, compare)
            index.update(active_run_id=run_id, compare_run_id=compare, revision=index["revision"] + 1)
            atomic_json(self.index, index)

    def _save(self, index, run, *, compose=False, activate=True):
        rid = run["run_id"]
        baseline = run["baseline_run_id"]
        if baseline is not None:
            self._get(index, baseline)
        if self.path(rid).exists():
            # Live refreshes can arrive after a builder pinned a note to the same replay.
            saved = load(self.path(rid))
            run["field_notes"] = saved.get("field_notes", [])
        atomic_json(self.root / ".next-run", run)
        index["runs"] = [self.entry(run)] + [e for e in index["runs"] if e["run_id"] != rid]
        if compose:
            atomic_json(self.root / ".next-rig", run["rig"])
        if activate:
            index.update(active_run_id=rid, compare_run_id=baseline)
        index["revision"] += 1
        # Until this intent appears, readers see the old generation. A later lock holder
        # can finish all remaining renames if this writer exits midway through publication.
        intent = dict(run_id=rid, compose=compose, index=index)
        atomic_json(self.pending, intent)
        self._finish(intent)

    def _finish(self, intent):
        staged = self.root / ".next-run"
        if staged.exists():
            os.replace(staged, self.path(intent["run_id"]))
        staged = self.root / ".next-rig"
        if intent["compose"] and staged.exists():
            os.replace(staged, self.root / "rig.json")
        if intent["compose"]:
            rig = load(self.root / "rig.json")
            atomic_json(self.rig_path(rig["rig_id"]), rig)
        atomic_json(self.index, intent["index"])
        self.pending.unlink()

    def save(self, run, *, activate=True):
        with self.lock():
            self._save(load(self.index), run, activate=activate)

    def compose(self, rig):
        definitions = catalog(self.root)
        rig = normalize_rig(rig, asset_catalog=definitions)
        if rig["authored_by"] in ("studio", "log"):
            rig["authored_by"] = "builder"
        with self.lock():
            index = load(self.index)
            prev = normalize_rig(load(self.root / "rig.json"), asset_catalog=definitions)
            if rig["rig_id"] == prev["rig_id"] or self.rig_path(rig["rig_id"]).exists():
                rig["rig_id"] = new_id("rig")
            rig.update(revision_num=prev["revision_num"] + 1, parent_rig_id=prev["rig_id"])
            run = inspection(rig, asset_catalog=definitions)
            run["rig_diff"] = rig_changes(prev, rig)
            if not self.rig_path(prev["rig_id"]).exists():
                atomic_json(self.rig_path(prev["rig_id"]), prev)
            self._save(index, run, compose=True)
        return dict(rig_id=rig["rig_id"], revision_num=rig["revision_num"], parent_rig_id=rig["parent_rig_id"],
                    run_id=run["run_id"], warnings=[e["detail"] for e in run["events"]])

    def add_note(self, run_id, text, t_s=0., part_id=None):
        if not isinstance(text, str) or not text.strip() or len(text) > 1024 or PRIVATE.search(text):
            raise ValueError("invalid builder note")
        number(t_s, 0)
        with self.lock():
            index = load(self.index)
            run = self._read(index, run_id)
            if part_id is not None and part_id not in [p["part_id"] for p in run["rig"]["parts"]]:
                raise ValueError("unknown note part")
            notes = run["field_notes"]
            notes.append(dict(note_id=f"note-{len(notes)+1}", t_s=t_s, part_id=part_id, text=text,
                              author="builder", created_at_ms=now_ms()))
            atomic_json(self.root / ".next-run", run)
            index["revision"] += 1
            intent = dict(run_id=run_id, compose=False, index=index)
            atomic_json(self.pending, intent)
            self._finish(intent)
        return notes[-1]

    def export(self, target="ardupilot", run_id=None):
        return export_rig_config(self.get(run_id)["rig"], target, asset_catalog=catalog(self.root))

    def audit(self, param_text, run_id=None, record_run=False):
        with self.lock():
            index = load(self.index)
            rig = self._read(index, index["active_run_id"] if run_id is None else run_id)["rig"]
            return self._audit(index, rig, param_text, record_run)

    def _audit(self, index, rig, param_text, record_run):
        definitions = catalog(self.root)
        result = audit_fc_params(rig, param_text, asset_catalog=definitions)
        if record_run:
            for p in rig["parts"]:
                p.update(status="ok", issue_title=None, issue_detail=None)
            run = inspection(rig, asset_catalog=definitions, audit=result)
            run.update(title="FC parameter audit", param_audit=result.copy())
            self._save(index, run)
            result["run_id"] = run["run_id"]
        return result

    def import_log(self, data, filename, bind_rig=None, baseline_run_id=None):
        if bind_rig is not None and type(bind_rig) is not bool:
            raise ValueError("expected a boolean rig binding")
        with self.lock():
            index = load(self.index)
            if Path(filename).suffix.lower() in (".param", ".params"):
                if len(data) > 1024 * 1024:
                    raise ValueError("parameter file exceeds 1 MiB")
                selected = self._read(index, index["active_run_id"])["rig"]
                return self._audit(index, selected, data.decode("utf-8-sig"), True)
            rig = normalize_rig(load(self.root / "rig.json"), self.root)
            bind = rig["authored_by"] not in ("studio", "log") if bind_rig is None else bind_rig
            run = log_run(data, filename, rig if bind else None, studio_dir=self.root)
            run["baseline_run_id"] = baseline_run_id
            self._save(index, run)
            saved = self._get(index, run["run_id"])
            return {k: saved[k] for k in ("run_id", "verdict", "events", "summary", "pre_arm", "iteration_diff")
                    if k in saved}

    def record(self, title, frames, rig, baseline, **comparison):
        with self.lock():
            index = load(self.index)
            if rig is None:
                rig = load(self.root / "rig.json")
            definitions = catalog(self.root)
            run = recorded(title, normalize_rig(rig, asset_catalog=definitions), frames, baseline,
                           asset_catalog=definitions, **comparison)
            self._save(index, run)
        return {k: run[k] for k in ("run_id", "verdict", "comparison", "summary", "events")}

    def inspect(self, run_id=None):
        run = self.get(run_id)
        report = brief(run, self.root)
        return {k: v for k, v in run.items() if k != "frames"} | dict(
            agent_brief=report["markdown"], verify_command=report["verify_command"])
