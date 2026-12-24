"""Shared local Studio state. Publish the index last while holding the writer lock."""

from contextlib import contextmanager
from copy import deepcopy
import json
import math
import os
from pathlib import Path
import shlex
import tempfile

from .bench_sheet import build_bench_sheet
from .byop_trace import audit_flip_on_takeoff, audit_sim_trace, build_physics_spec, sim_export
from .spatial_ui import compile_auto_director_scene
from .spatial import cage_reasons, event, make_run
from .shadow_twin import advisory_notch_proposal
from .catalog_loader import PRIVATE, catalog
from .drc import build_human_signoff, run_drc
from .fc_params import audit_fc_params, build_qgc_diff, export_rig_config
from .pre_arm import pre_arm
from .rig_reconstruct import reconstruct_rig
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


# Computed on every read and never trusted from a saved file.
ATTACHED = ("drc_report", "qgc_diff", "rev_diff", "bench_sheet", "run_comparison", "human_signoff_checklist")
STATIC_TRAVEL_M = .05
UNCHANGED_DRIFT_M = .01


def travel_distance(frames):
    return sum(math.dist(a["real_xyz_m"], b["real_xyz_m"]) for a, b in zip(frames, frames[1:]))


def is_static_check(run):
    """Bench inspections and runs that never moved are not flight trajectories."""
    frames = run["frames"]
    return run["source"] == "rig_inspection" or len(frames) <= 1 or travel_distance(frames) < STATIC_TRAVEL_M


def run_kind(run):
    return "static_check" if is_static_check(run) else "flight"


def r4(value):
    return round(value, 4) + 0.


def build_rev_diff(before, after, *, asset_catalog=None):
    """Per-part placement deltas from the previous rig revision to this one."""
    definitions = asset_catalog if asset_catalog is not None else catalog()
    if before is None:
        cog = [r4(v) for v in after["budget"]["cog_xyz_m"]]
        return dict(schema="musubi.studio.rev-diff/1", has_diff=False, from_rig_id=None, to_rig_id=after["rig_id"],
                    from_revision=None, to_revision=after.get("revision_num", 1), part_diffs=[],
                    cog_diff=dict(from_xyz_m=cog, to_xyz_m=list(cog), delta_mm=0.))
    old = {p["part_id"]: p for p in before["parts"]}
    new = {p["part_id"]: p for p in after["parts"]}
    order = [p["part_id"] for p in after["parts"]] + [p["part_id"] for p in before["parts"] if p["part_id"] not in new]
    diffs = []
    for pid in order:
        a, b = old.get(pid), new.get(pid)
        moved = rotated = False
        if a and b:
            moved = any(abs(x - y) > 1e-9 for x, y in zip(a["mount_xyz_m"], b["mount_xyz_m"]))
            rotated = any(abs(x - y) > 1e-9 for x, y in zip(a["mount_rpy_deg"], b["mount_rpy_deg"]))
            if not moved and not rotated:
                continue
            change = "moved_and_rotated" if moved and rotated else "moved" if moved else "rotated"
        else:
            change = "added" if b else "removed"
        part = b or a
        defs = definitions["part_defs"].get(part["kind"])
        row = dict(part_id=pid, kind=part["kind"], label=part["label"], change=change,
                   from_xyz_m=[r4(v) for v in a["mount_xyz_m"]] if a else None,
                   to_xyz_m=[r4(v) for v in b["mount_xyz_m"]] if b else None,
                   delta_xyz_m=None, delta_xyz_mm=None, distance_mm=None,
                   from_rpy_deg=[r4(v) for v in a["mount_rpy_deg"]] if a else None,
                   to_rpy_deg=[r4(v) for v in b["mount_rpy_deg"]] if b else None, delta_rpy_deg=None,
                   half_extents_m=list(defs["half_extents_m"]) if defs else None)
        if a and b:
            delta = [y - x for x, y in zip(a["mount_xyz_m"], b["mount_xyz_m"])]
            row.update(delta_xyz_m=[r4(v) for v in delta], delta_xyz_mm=[round(v * 1000, 1) + 0. for v in delta],
                       distance_mm=round(math.hypot(*delta) * 1000, 1) + 0.,
                       delta_rpy_deg=[r4(y - x) for x, y in zip(a["mount_rpy_deg"], b["mount_rpy_deg"])])
        diffs.append(row)
    cog_a, cog_b = before["budget"]["cog_xyz_m"], after["budget"]["cog_xyz_m"]
    shift = round(math.dist(cog_a, cog_b) * 1000, 1) + 0.
    return dict(schema="musubi.studio.rev-diff/1", has_diff=bool(diffs) or shift > 0, from_rig_id=before["rig_id"],
                to_rig_id=after["rig_id"], from_revision=before.get("revision_num", 1),
                to_revision=after.get("revision_num", 1), part_diffs=diffs,
                cog_diff=dict(from_xyz_m=[r4(v) for v in cog_a], to_xyz_m=[r4(v) for v in cog_b], delta_mm=shift))


def build_run_comparison(run, before):
    """Drift verdicts only between two flights. Static checks never count as better or worse."""
    static = is_static_check(run)
    travel = travel_distance(run["frames"])
    before_kind = None if before is None else run_kind(before)
    to_gap = run["summary"]["max_divergence_m"]
    row = dict(schema="musubi.studio.run-comparison/1", run_kind="static_check" if static else "flight",
               is_static_check=static, travel_distance_m=r4(travel),
               compared_run_id=None if before is None else before["run_id"], compared_run_kind=before_kind,
               comparable_drift=False, from_max_divergence_m=None, to_max_divergence_m=None, delta_divergence_m=None)
    if static:
        return row | dict(status="STATIC_CHECK", badge_label="STATIC CHECK",
                          reason=f"Static inspection / bench run ({travel:.2f} m travel) is excluded from flight "
                                 "trajectory drift comparison.")
    row["to_max_divergence_m"] = to_gap
    if before is None:
        return row | dict(status="FLIGHT_SINGLE", badge_label="FLIGHT · NO BASELINE",
                          reason="No earlier flight run to compare trajectory drift against.")
    if before_kind == "static_check":
        return row | dict(status="BASELINE_STATIC", badge_label="BASELINE STATIC",
                          reason="The selected baseline is a static check, so trajectory drift is not comparable.")
    from_gap = before["summary"]["max_divergence_m"]
    delta = to_gap - from_gap
    status = "UNCHANGED" if abs(delta) <= UNCHANGED_DRIFT_M else "IMPROVED" if delta < 0 else "REGRESSED"
    return row | dict(status=status, badge_label=status, comparable_drift=True, from_max_divergence_m=from_gap,
                      delta_divergence_m=r4(delta),
                      reason=f"Maximum divergence {from_gap:g} m -> {to_gap:g} m between two flight runs.")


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
                runs = {n: sample(n) for n in (2, 1, 3, 4, 5)}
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
        static = is_static_check(run)
        return row | dict(chassis=run["rig"]["chassis"], rig_id=run["rig"]["rig_id"],
                          run_kind="static_check" if static else "flight", is_static_check=static)

    def _read(self, index, run_id):
        ident(run_id)
        if not any(r["run_id"] == run_id for r in index["runs"]):
            raise ValueError("unknown run_id")
        run = load(self.path(run_id))
        if "comparison" not in run:
            source = run["source"]
            seeds = {sample_id(n): n for n in range(1, 6)}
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

    def _static_entry(self, index, entry):
        if "is_static_check" in entry:
            return entry["is_static_check"]
        return is_static_check(self._read(index, entry["run_id"]))

    def _parent_rig(self, rig_id, definitions):
        if not rig_id:
            return None
        try:
            path = self.rig_path(rig_id)
            if not path.exists():
                return None
            rig = load(path)
            return rig if "budget" in rig else normalize_rig(rig, asset_catalog=definitions)
        except (ValueError, OSError, KeyError):
            return None

    def _get(self, index, run_id):
        run = self._read(index, run_id)
        run.pop("iteration_diff", None)
        for key in ATTACHED:
            run.pop(key, None)
        static = is_static_check(run)
        compare = index["compare_run_id"] if run_id == index["active_run_id"] else None
        compare = compare or run.get("compare_run_id") or run.get("baseline_run_id")
        parent = run["rig"].get("parent_rig_id")
        if parent and not compare:
            for entry in index["runs"]:
                if entry["created_at_ms"] > run["created_at_ms"]:
                    continue
                if entry.get("rig_id") == parent or ("rig_id" not in entry and
                    self._read(index, entry["run_id"])["rig"]["rig_id"] == parent):
                    # A flight on a new revision compares against earlier flights, never a bench check.
                    if not static and self._static_entry(index, entry):
                        continue
                    compare = entry["run_id"]
                    break
        before = self._read(index, compare) if compare else None
        if before is not None:
            run["iteration_diff"] = iteration_diff(before, run)
        self._attach(run, before)
        return run

    def _attach(self, run, before):
        definitions = catalog(self.root)
        rig = run["rig"]
        parent = self._parent_rig(rig.get("parent_rig_id"), definitions)
        audit = run.get("param_audit")
        drc = run_drc(rig, asset_catalog=definitions, param_audit=audit)
        qgc = build_qgc_diff(rig, asset_catalog=definitions, prev_rig=parent,
                             active_stack=(audit or {}).get("detected_stack", "px4"))
        rev = build_rev_diff(parent or (before["rig"] if before is not None else None), rig, asset_catalog=definitions)
        comparison = build_run_comparison(run, before)
        run.update(drc_report=drc, qgc_diff=qgc, rev_diff=rev, advisory_notch_proposal=advisory_notch_proposal(run['frames']),
                   bench_sheet=build_bench_sheet(rig, asset_catalog=definitions, qgc_diff=qgc, drc_report=drc),
                   run_comparison=comparison, human_signoff_checklist=build_human_signoff(rig, qgc, rev))
        run['spatial_scene'] = compile_auto_director_scene(run, (run.get('frames') or [{}])[0], definitions)
        if run.get("iteration_diff"):
            run["iteration_diff"].update(comparison_status=comparison["status"],
                                         comparable_drift=comparison["comparable_drift"])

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

    def reconstruct(self, param_text, *, filename="fc.params"):
        """Rebuild a rig from saved parameters (text, or a log's decoded mapping) as the next revision."""
        if isinstance(param_text, str):
            if not param_text.strip():
                raise ValueError("expected parameter text")
        elif not isinstance(param_text, dict):
            raise ValueError("expected parameter text or a parameter mapping")
        if not isinstance(filename, str) or not filename.strip() or len(filename) > 1024:
            raise ValueError("expected a parameter filename")
        name = Path(filename.replace("\\", "/")).name or "fc.params"
        if PRIVATE.search(name):
            raise ValueError("restricted public-surface text")
        definitions = catalog(self.root)
        result = reconstruct_rig(param_text, source_name=name, asset_catalog=definitions)
        rig = deepcopy(result["rig"])
        with self.lock():
            index = load(self.index)
            prev = normalize_rig(load(self.root / "rig.json"), asset_catalog=definitions)
            if rig["rig_id"] == prev["rig_id"] or self.rig_path(rig["rig_id"]).exists():
                rig["rig_id"] = new_id("rig")
            same_lineage = prev.get("authored_by") != "studio" and prev.get("chassis") == rig["chassis"]
            if same_lineage:
                rig.update(revision_num=prev["revision_num"] + 1, parent_rig_id=prev["rig_id"], updated_at_ms=now_ms())
            else:
                rig.update(revision_num=1, parent_rig_id=None, updated_at_ms=now_ms())
            rig = normalize_rig(rig, asset_catalog=definitions)
            audit = result["param_audit"]
            run = inspection(rig, asset_catalog=definitions, audit=audit)
            run.update(title=f"Reconstructed Rig · {result['source_name']}", param_audit=deepcopy(audit))
            if same_lineage:
                run["rig_diff"] = rig_changes(prev, rig)
                if not self.rig_path(prev["rig_id"]).exists():
                    atomic_json(self.rig_path(prev["rig_id"]), prev)
            meta = {k: result[k] for k in ("schema", "detected_stack", "chassis", "parameter_count",
                                           "recognized_keys", "notes", "provenance")}
            run["reconstruction"] = meta
            self._save(index, run, compose=True)
        return self.state() | dict(reconstruction=meta | dict(run_id=run["run_id"], rig_id=rig["rig_id"],
                                                              revision_num=rig["revision_num"]))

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

    def sim_export(self, run_id=None, *, rig=None, param_text=None):
        definitions = catalog(self.root)
        if sum(value is not None for value in (run_id, rig, param_text)) > 1:
            raise ValueError('choose one rig source')
        if param_text is not None:
            rig = reconstruct_rig(param_text, asset_catalog=definitions)['rig']
        elif rig is None:
            rig = self.get(run_id)['rig']
        return sim_export(normalize_rig(rig, asset_catalog=definitions), definitions, param_text)

    def sim_present(self, title, trace_json, *, rig_json=None, run_id=None, scene_sui='',
                    sim_engine='external_agent', save_in_studio=True):
        if not isinstance(scene_sui,str) or len(scene_sui.encode()) > 65536 or type(save_in_studio) is not bool:
            raise ValueError('invalid scene or save flag')
        definitions = catalog(self.root)
        if rig_json is not None:
            if run_id is not None:
                raise ValueError('choose one rig source')
            rig = normalize_rig(json.loads(rig_json) if isinstance(rig_json,str) else rig_json, asset_catalog=definitions)
        else:
            rig = self.get(run_id)['rig']
        audit = audit_sim_trace(rig, trace_json, physics_spec=build_physics_spec(rig, definitions), sim_engine=sim_engine)
        flip = audit_flip_on_takeoff(rig, asset_catalog=definitions)
        frames = audit.pop('frames')
        events = []
        by_time = {pose['t_s']:pose for pose in frames}
        for warning in audit['warnings']:
            event(events, by_time[warning['t_s']], warning['code'], None, warning['code'],
                  'Simulation envelope check', 'Review the source simulation.')
        if flip['passed'] is False:
            event(events, frames[0], flip['code'], None, 'NO_GO: positive feedback', ', '.join(flip['inverted_axes']),
                  'Verify board orientation and rotor order with propulsion disabled.', 'error')
        previous = None
        for pose in frames:
            reasons, contact = cage_reasons(pose, previous, rig['safety_cage'])
            pose['guard_blocked'] = bool(reasons)
            if reasons and not (previous and previous['guard_blocked']):
                event(events, pose, 'SAFETY_CAGE_BLOCK', None, 'Simulation cage breach', ', '.join(reasons),
                      'Review the source trace.', 'error', contact)
            previous = pose
        run = make_run(title, rig, frames, events, headline='External simulation · human review required', asset_catalog=definitions)
        run.update(physics_audit=audit, flip_audit=flip, spatial_scene_sui=scene_sui)
        if 'system' in audit:
            run['system'] = audit.pop('system')
        scene = compile_auto_director_scene(dict(run, drc_report=run_drc(rig, asset_catalog=definitions)), frames[0], definitions)
        if save_in_studio:
            self.save(run)
        return dict(run_id=run['run_id'] if save_in_studio else None, saved_in_studio=save_in_studio,
                    physics_audit=audit, flip_audit=flip, verdict=run['verdict'], spatial_scene=scene,
                    advisory_notch_proposal=advisory_notch_proposal(frames))

    def export(self, target="ardupilot", run_id=None):
        definitions = catalog(self.root)
        rig = self.get(run_id)["rig"]
        # Safe patches diff against the previous rig revision, as in run["qgc_diff"].
        prev = (self._parent_rig(rig.get("parent_rig_id"), definitions)
                if isinstance(target, str) and target.endswith("_patch") else None)
        return export_rig_config(rig, target, asset_catalog=definitions, prev_rig=prev)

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
