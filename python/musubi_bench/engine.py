"""Thread-safe in-memory session for sample controls, baseline and live reads."""

import copy
import importlib
import os
import threading
import time
from pathlib import Path

from . import __version__
from .live import LiveRig
from .sample_rig import RIGS, SCENARIOS, STAGES, SampleRig
from .swap_diff import compare, number


class ModeConflict(ValueError):
    pass


def empty_module():
    return dict(
        available=False,
        module_id=None,
        active_version=None,
        previous_version=None,
        chain_valid=None,
        records_count=0,
        versions=[],
        recent_runs=[],
    )


def load_provider(directory):
    if directory is None:
        return None
    spec = os.getenv("MUSUBI_BENCH_MODULE_PROVIDER", "musubi_bench_ext")
    module, _, func = spec.partition(":")
    try:
        return getattr(importlib.import_module(module), func or "module_bench")
    except ModuleNotFoundError as exc:
        if spec == "musubi_bench_ext" and exc.name == spec:
            return None
        raise ValueError("configured module provider cannot be imported") from exc
    except AttributeError as exc:
        raise ValueError("module provider must export module_bench(state_dir)") from exc


def summary(nodes):
    totals = [sum(n[k] for n in nodes if number(n[k])) for k in ("crc_verified", "crc_failed")]
    return dict(
        nodes_total=len(nodes),
        nodes_ok=sum(n["mark"] == "OK" for n in nodes),
        nodes_degraded=sum(n["mark"] in ("DEGRADED", "INVALID") for n in nodes),
        nodes_stale=sum(n["mark"] in ("STALE", "ABSENCE") for n in nodes),
        total_hz=round(sum(n["rate_hz"] for n in nodes if number(n["rate_hz"])), 3),
        crc_pass_ratio=round(totals[0] / sum(totals), 6) if sum(totals) else None,
        max_clock_skew_ms=max(
            (abs(n["clock_skew_ms"]) for n in nodes if number(n["clock_skew_ms"])), default=None
        ),
    )


class BenchEngine:
    def __init__(
        self,
        scenario="edge_mcu_x3_compute",
        node=None,
        module_state_dir=None,
        *,
        clock=time.monotonic,
        wall=time.time,
    ):
        self.clock, self.wall = clock, wall
        self.start = clock()
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        self.mode = "live" if node is not None else "sample"
        self.live = LiveRig(node) if node is not None else None
        self.rig = None
        self.baseline = None
        self.label = self.pinned = None
        self.directory = Path(module_state_dir) if module_state_dir is not None else None
        self.provider = load_provider(self.directory)
        if not self.live:
            self.set_scenario(scenario)

    def start_polling(self):
        with self.lock:
            if self.live and self.worker is None:

                def run():
                    while not self.stop.is_set():
                        self.live.poll(int(self.wall() * 1000))
                        self.stop.wait(0.2)

                self.stop.clear()
                self.worker = threading.Thread(target=run, name="bench-node-reader", daemon=True)
                self.worker.start()

    def close(self):
        with self.lock:
            self.stop.set()
            worker = self.worker
        if worker:
            worker.join()
        with self.lock:
            self.worker = None

    def meta(self):
        with self.lock:
            return dict(
                schema="musubi.bench.meta/1",
                version=__version__,
                mode=self.mode,
                sample_scenario=self.rig.scenario if self.rig else None,
                sample_stage=self.rig.stage if self.rig else None,
                available_scenarios=copy.deepcopy(SCENARIOS) if self.rig else [],
                available_stages=copy.deepcopy(STAGES) if self.rig else [],
                node_endpoint=self.live.endpoint if self.live else "sample://in-memory",
                read_only=True,
                egress_bytes=0,
                capabilities=dict(
                    swap_diff=True,
                    log_xray=True,
                    adapter_handoff=True,
                    module_bench=bool(self.rig or self.provider),
                ),
            )

    def set_scenario(self, scenario):
        with self.lock:
            if self.live:
                raise ModeConflict("sample controls require sample mode")
            if scenario not in RIGS:
                raise ValueError("unknown scenario")
            self.rig = SampleRig(scenario, self.clock())
            self.label, self.pinned = "Pre-swap clean rig", int(self.wall() * 1000)
            self.baseline = self._snapshot(clean=True)
            return self._snapshot()

    def set_stage(self, stage):
        with self.lock:
            if self.live:
                raise ModeConflict("sample controls require sample mode")
            self.rig.set_stage(stage, self.clock())
            return self._snapshot()

    def _snapshot(self, clean=False, refresh=False):
        now, at = int(self.wall() * 1000), self.clock()
        if self.rig:
            nodes, wal, events, module = self.rig.read(at, now, clean)
        else:
            if refresh or not self.worker:
                self.live.poll(now)
            nodes, wal, events = self.live.read(now)
            module = empty_module()
        if self.provider:
            try:
                module = self.provider(self.directory) or empty_module()
            except (OSError, ValueError):
                module = empty_module()
                events = [
                    dict(
                        id="module-unavailable",
                        time_ms=now,
                        severity="warn",
                        node_id=None,
                        code="MODULE_UNAVAILABLE",
                        title="Module telemetry unavailable",
                        detail="Check the state directory and provider diagnostics.",
                    ),
                    *events,
                ]
        return dict(
            schema="musubi.bench.snapshot/1",
            server_time_ms=now,
            uptime_ms=int((at - self.start) * 1000),
            mode=self.mode,
            scenario=self.rig.scenario if self.rig else None,
            stage=("clean_baseline" if clean else self.rig.stage) if self.rig else None,
            wal=wal,
            summary=summary(nodes),
            nodes=nodes,
            recent_events=events,
            topology_edges=[
                {
                    "from": n["node_id"],
                    "to": "musubi-node",
                    "status": n["mark"],
                    "rate_hz": n["rate_hz"],
                    "protocol": n["protocol"],
                }
                for n in nodes
            ],
            baseline=dict(pinned=self.pinned is not None, label=self.label, pinned_at_ms=self.pinned),
            module_bench=module,
        )

    def snapshot(self):
        with self.lock:
            return self._snapshot()

    def pin(self, label="Pinned rig"):
        if not isinstance(label, str) or not label.strip() or len(label) > 256:
            raise ValueError("label must contain 1 to 256 characters")
        with self.lock:
            snap = self._snapshot(refresh=True)
            self.label, self.pinned = label, snap["server_time_ms"]
            snap["baseline"] = dict(pinned=True, label=label, pinned_at_ms=self.pinned)
            self.baseline = copy.deepcopy(snap)
            return compare(self.baseline, snap)

    def clear(self):
        with self.lock:
            self.baseline = self.label = self.pinned = None
            return compare(None, self._snapshot())

    def swap_diff(self):
        with self.lock:
            return compare(self.baseline, self._snapshot(refresh=True))
