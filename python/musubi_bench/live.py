"""A read-only projection of the local node's bounded observation journal."""

from collections import OrderedDict, deque
import copy
import http.client
import ipaddress
import statistics
import threading
from urllib.parse import quote, urlsplit

from musubi_py import MusubiNodeClient
from .profiles import profile_view


def local_ip(host):
    if host == "localhost":
        return "127.0.0.1"
    ip = ipaddress.ip_address(host)
    if not ip.is_loopback or "%" in host:
        raise ValueError("the node endpoint must be loopback")
    return str(ip)


def connect(endpoint):
    if "://" not in endpoint:
        return MusubiNodeClient(unix=endpoint, timeout=1), False
    url = urlsplit(endpoint)
    if url.query or url.fragment or url.username is not None or url.password is not None:
        raise ValueError("unexpected node endpoint components")
    if url.scheme == "unix" and not url.netloc and url.path:
        return MusubiNodeClient(unix=url.path, timeout=1), False
    if url.scheme != "http" or url.path not in ("", "/") or not url.hostname:
        raise ValueError("use a Unix socket path or a loopback HTTP URL")
    port = 80 if url.port is None else url.port
    if not port:
        raise ValueError("node port must be nonzero")
    return MusubiNodeClient(listen=(local_ip(url.hostname), port), timeout=1), True


def empty_wal():
    return dict(
        queued_count=None, replayed_total=None, dropped_total=None, capacity=None, link_state="UNKNOWN"
    )


class LiveRig:
    def __init__(self, endpoint):
        self.client, self.http = connect(endpoint)
        self.endpoint = endpoint
        self.lock = threading.RLock()
        self.poll_lock = threading.Lock()
        self.nodes = OrderedDict()
        self.events = deque(maxlen=32)
        self.cursor = 0
        self.instance = None
        self.wal = empty_wal()

    def poll(self, now):
        with self.poll_lock:
            try:
                feed = self.client.observations(self.cursor, http=self.http)
                if not feed.get("ok"):
                    raise ValueError("node does not provide read-only observations")
                restarted = self.instance is not None and self.instance != feed["instance"]
                if restarted:
                    feed = self.client.observations(0, http=self.http)
                with self.lock:
                    if restarted:
                        self.nodes.clear()
                        self.events.clear()
                        self.cursor = 0
                    self.merge(feed, now)
            except (
                OSError,
                http.client.HTTPException,
                ValueError,
                TypeError,
                AttributeError,
                KeyError,
                IndexError,
            ):
                with self.lock:
                    if self.wal["link_state"] != "UNAVAILABLE":
                        self.event(
                            now, None, "NODE_UNAVAILABLE", "Cannot read telemetry from the configured node"
                        )
                    self.wal = dict(empty_wal(), link_state="UNAVAILABLE")

    def event(self, now, node, code, detail):
        self.events.appendleft(
            dict(
                id=f"{self.instance}/{self.cursor}/{code}/{now}",
                time_ms=now,
                severity="warn",
                node_id=node,
                code=code,
                title=code.replace("_", " ").title(),
                detail=detail,
            )
        )

    def merge(self, feed, now):
        stats = feed["stats"]
        self.instance = feed["instance"]
        for row in feed["items"]:
            seq = row["seq"]
            if seq <= self.cursor:
                continue
            if seq != self.cursor + 1:
                self.event(
                    now,
                    None,
                    "POLL_WINDOW_GAP",
                    f"{seq - self.cursor - 1} observations aged out of the node window",
                )
            self.accept(row)
            self.cursor = seq
        link = "BUFFERING_DDIL" if stats["link"] == "down" else "ONLINE"
        if link == "ONLINE" and stats["held_count"]:
            link = "REPLAYING"
        self.wal = dict(
            queued_count=stats["pending_len"],
            replayed_total=stats["replayed_total"],
            dropped_total=stats["evicted_total"] + stats["expired_total"],
            capacity=stats["capacity"],
            link_state=link,
        )

    def accept(self, row):
        env = row["envelope"]
        obs = env["observation"]
        profile = obs.get("vertical_profile")
        platform = profile["platform_id"] if profile else obs["platform_id"]
        source = obs.get("source") or platform
        node_id = quote(platform, safe="")
        if source != platform:
            node_id += "/" + quote(source, safe="")
        previous = self.nodes.get(node_id)
        history = previous[1] if previous else deque(maxlen=60)
        arrival = row["arrival_ms"]
        observed = profile["timestamps"].get("observed_at") if profile else obs.get("observed_at_us")
        received = profile["timestamps"].get("received_at") if profile else obs["received_at_ms"]
        basis = obs.get("clock_basis") or "unknown"
        # A boot clock has no UTC epoch. Only compare clocks declared to share one.
        skew = None
        if (
            observed is not None
            and received is not None
            and basis.lower() in ("utc", "gnss_utc", "unix", "unix_utc")
        ):
            skew = round(observed / 1000 - received, 3)
        mark = env["mark"]
        reasons = [s for s in mark["reason_code"].split("|") if s and s != "normalized"]
        fields = {k: obs[k] for k in ("lat_deg", "lon_deg", "alt_m", "mode") if obs.get(k) is not None}
        units = {
            k: unit
            for k, key, unit in (("lat", "lat_deg", "deg"), ("lon", "lon_deg", "deg"), ("alt", "alt_m", "m"))
            if key in fields
        }
        protocol = obs.get("adapter", "VerticalProfile")
        datum = obs.get("alt_datum")
        vertical = None
        if profile:
            vertical = profile_view(profile)
            datum = vertical["datum"]
            fields = {k: v for k, v in profile["location"].items() if v is not None}
            units = {"depth": "m", "temperature": "deg C", "salinity": "PSU"}
        value = fields.get("alt_m")
        label = "alt_m" + (f" ({datum})" if datum else "")
        if vertical:
            values = [v for v in vertical["temp_c"] if v is not None]
            value, label = (values[0] if values else None), "temp_c (first measured level)"
        stamps = [h[0] for h in history] + [arrival]
        intervals = [b - a for a, b in zip(stamps, stamps[1:])]
        hz = jitter = None
        if intervals and min(intervals) >= 0 and sum(intervals):
            hz = round(1000 * len(intervals) / sum(intervals), 3)
            if len(intervals) > 1:
                jitter = round(statistics.pstdev(intervals), 3)
        history.append((arrival, hz, jitter, skew, value))
        seal = env["content_digest"]
        item = dict(
            node_id=node_id,
            label=source if source == platform else f"{source} · {platform}",
            transport=self.endpoint,
            protocol=protocol,
            domain=obs.get("platform_domain", "unknown"),
            mark=mark["status"],
            mark_reasons=reasons,
            rate_hz=hz,
            jitter_ms=jitter,
            age_ms=0,
            crc_verified=None,
            crc_failed=None,
            clock_basis=basis,
            clock_skew_ms=skew,
            alt_datum=datum,
            units=units,
            sigma_m=obs.get("sigma_m"),
            sequence_gaps=None,
            last_digest=seal if seal.startswith("sha256:") else "sha256:" + seal,
            fields=fields,
            vertical_profile=vertical,
            series=dict(primary_label=label),
        )
        if reasons and (not previous or reasons != previous[0]["mark_reasons"]):
            self.event(arrival, node_id, "OBSERVATION_MARK", ", ".join(reasons))
        self.nodes[node_id] = item, history
        self.nodes.move_to_end(node_id)
        if len(self.nodes) > 1024:
            self.nodes.popitem(last=False)

    def read(self, now):
        with self.lock:
            nodes = []
            for item, history in self.nodes.values():
                node = copy.deepcopy(item)
                age = node["age_ms"] = max(0, now - history[-1][0])
                period = 1000 / node["rate_hz"] if node["rate_hz"] else 0
                if age >= max(10000, 10 * period):
                    node["mark"] = "ABSENCE"
                elif age >= max(2000, 3 * period):
                    node["mark"] = "STALE"
                if node["mark"] != item["mark"]:
                    node["mark_reasons"].append("no-recent-arrivals")
                    node["rate_hz"] = 0.0
                for i, key in enumerate(
                    ("timestamps_ms", "rate_hz", "jitter_ms", "clock_skew_ms", "primary_value")
                ):
                    node["series"][key] = [h[i] for h in history]
                nodes.append(node)
            return nodes, dict(self.wal), list(self.events)
