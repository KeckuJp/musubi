"""Studio HTTP session and read-only node journal polling."""

from collections import deque
import http.client
import os
import tempfile
import threading
import time

from .live import connect
from .provenance import observation_comparison
from .spatial import catalog, event, frame, make_run, new_id, now_ms
from .studio_replay import observation_rig, project
from .studio_store import StudioStore


class Studio:
    mode = "studio"

    def __init__(self, directory=None, node=None):
        directory = directory or os.environ.get("MUSUBI_STUDIO_DIR")
        self.temporary = None if directory else tempfile.TemporaryDirectory(prefix="musubi-studio-")
        self.store = StudioStore(directory or self.temporary.name)
        self.node = node
        self.connected = False
        self.stop = threading.Event()
        self.worker = None
        if node is not None:
            self.client, self.http = connect(node)
            self.instance = None
            self.reset_live()

    def reset_live(self):
        self.cursor = 0
        self.last_receipt = None
        self.stale = False
        self.source = self.origin = self.start_ms = None
        self.frames = deque(maxlen=1024)
        self.events = deque(maxlen=64)
        self.rig = observation_rig("Live observation", "node", studio_dir=self.store.root)
        self.run_id = new_id("live")
        self.created = now_ms()
        self.first_poll = True

    def meta(self):
        return dict(schema="musubi.studio.meta/1", version="0.2.0", mode="studio",
                    live_connected=self.connected, node_endpoint=self.node, studio_dir="local",
                    read_only_observation=True, safety_guard_active=not self.connected,
                    asset_catalog=catalog(self.store.root))

    def accept(self, row):
        seq = row["seq"]
        if seq <= self.cursor:
            return False
        gap = seq != self.cursor + 1
        self.cursor = seq
        obs = row["envelope"]["observation"]
        source = (obs.get("platform_id"), obs.get("source"))
        fix = [obs.get(k) for k in ("lat_deg", "lon_deg", "alt_m")]
        if not all(type(v) in (int, float) and -1e9 < v < 1e9 for v in fix):
            return False
        if abs(fix[0]) > 90 or abs(fix[1]) > 180 or self.source not in (None, source):
            return False
        stamp = row["arrival_ms"]
        if self.origin is None:
            self.origin, self.start_ms, self.source = fix, stamp, source
            domain = obs.get("platform_domain")
            chassis = {"surface": "usv", "ground": "ugv", "subsurface": "rov"}.get(domain, "quadrotor")
            self.rig = observation_rig("Live observation", "node", chassis, self.store.root)
        t = max(0., (stamp - self.start_ms) / 1000)
        mark = row["envelope"].get("mark", {})
        status = "ok" if mark.get("status") == "OK" else "warn"
        sigma = obs.get("sigma_m")
        if type(sigma) not in (float, int) or not 0 <= sigma < 1e9:
            sigma = 0.
        pose = frame(t, project(self.origin, fix), uncertainty_m=sigma, part_statuses={"capture": status},
                     signal_state="ok" if status == "ok" else "degraded")
        if self.frames and t <= self.frames[-1]["t_s"]:
            pose["t_s"] = self.frames[-1]["t_s"]
            self.frames.pop()
        self.frames.append(pose)
        self.last_receipt = time.monotonic()
        if gap:
            event(self.events, pose, "SEQUENCE_DISCONTINUITY", "capture", "Node journal gap",
                  "Some observations aged out before the next poll.", "Inspect the receipt timeline.")
            self.events[-1]["event_id"] = f"gap-{seq}"
        if status != "ok":
            event(self.events, pose, "OBSERVATION_WARNING", "capture", "Observation quality warning",
                  str(mark.get("reason_code", "Unknown quality")), "Check the source observation.")
            self.events[-1]["event_id"] = f"quality-{seq}"
        return True

    def poll(self):
        previous = self.connected
        updated = False
        try:
            feed = self.client.observations(self.cursor, http=self.http)
            if not feed.get("ok"):
                raise ValueError("observation feed unavailable")
            if self.instance is not None and feed["instance"] != self.instance:
                self.reset_live()
                feed = self.client.observations(0, http=self.http)
                if not feed.get("ok"):
                    raise ValueError("observation feed unavailable")
            self.instance = feed["instance"]
            for row in feed["items"]:
                updated |= self.accept(row)
            self.connected = True
        except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
            self.connected = False
        stale = self.last_receipt is not None and time.monotonic() - self.last_receipt >= 2.
        if updated or self.first_poll or previous != self.connected or stale != self.stale:
            self.stale = stale
            headline = ("Reported positions relative to the first live fix."
                        if self.frames else "Waiting for a 3D observation. Showing the bench pose.")
            if stale or not self.connected:
                headline = ("No fresh fix for two seconds." if self.connected else "Node unavailable.")
                headline += " Holding the most recent pose." if self.frames else " Showing the bench pose."
                if self.frames and self.frames[-1]["signal_state"] != "silent":
                    pose = self.frames[-1]
                    held = dict(pose, t_s=pose["t_s"] + max(.001, time.monotonic() - self.last_receipt),
                                signal_state="silent", part_statuses={"capture": "silent"})
                    self.frames.append(held)
                    event(self.events, held, "SILENCE_WINDOW", "capture", "Live fixes paused", headline,
                          "Check the source timestamps and node connection.")
                    self.events[-1]["event_id"] = f"silence-{self.cursor}"
            poses = list(self.frames) or [frame(0., [0, 0, .5], signal_state="silent", part_statuses={"capture": "silent"})]
            run = make_run("Live node observations", self.rig, poses, list(self.events), source="node",
                           comparison=observation_comparison("node", placeholder=not self.frames),
                           run_id=self.run_id, created=self.created, headline=headline)
            self.store.save(run, activate=self.first_poll)
            self.first_poll = False

    def start_polling(self):
        if self.node is not None and self.worker is None:
            def observe():
                while not self.stop.is_set():
                    self.poll()
                    self.stop.wait(.25)
            self.worker = threading.Thread(target=observe, name="studio-observations", daemon=True)
            self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join()
        if self.temporary:
            self.temporary.cleanup()
