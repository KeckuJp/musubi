"""Shared accounting and local observation-node wire boundary."""
from dataclasses import dataclass, field
import ipaddress
import math
import time

from musubi_py import MusubiNodeClient

from .sidecar import SidecarBuffer


class Refusal(ValueError):
    """A stable reason code suitable for BridgeStats."""


@dataclass
class BridgeStats:
    frames_seen: int = 0
    observations_ingested: int = 0
    profiles_ingested: int = 0
    refused_frames: int = 0
    refused_reasons: dict[str, int] = field(default_factory=dict)
    node_errors: int = 0
    egress_packets_sent: int = 0

    def refuse(self, reason):
        self.refused_frames += 1
        self.refused_reasons[reason] = self.refused_reasons.get(reason, 0) + 1


def endpoint(value):
    host, sep, port = value.rpartition(":")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not sep or not host or not port.isdecimal() or not 0 <= int(port) <= 65535:
        raise ValueError("expected HOST:PORT")
    return host, int(port)


def loopback(host):
    address = ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)
    if not address.is_loopback:
        raise ValueError("expected loopback IP or localhost")
    return str(address)


def make_node_client(node_unix=None, node_listen=None, timeout=5.0) -> MusubiNodeClient:
    if node_listen is None:
        return MusubiNodeClient(node_unix, timeout=timeout)
    if node_unix is not None:
        raise ValueError("choose one node endpoint")
    host, port = endpoint(node_listen)
    return MusubiNodeClient(listen=(loopback(host), port), timeout=timeout)


def number(value):
    try:
        if isinstance(value, bool):
            raise ValueError
        n = float(value)
        if math.isfinite(n):
            return n
    except (ValueError, TypeError, OverflowError):
        pass
    raise Refusal("invalid_number")


def position(lat, lon, alt=None):
    lat, lon = number(lat), number(lon)
    if abs(lat) > 90 or abs(lon) > 180:
        raise Refusal("position_out_of_range")
    return dict(lat_deg=lat, lon_deg=lon, alt_m=None if alt is None else number(alt))


class Bridge:
    def __init__(self, client, *, sidecar_sink=None):
        self.client = client
        self.stats = BridgeStats()
        self.sidecar = SidecarBuffer(sink=sidecar_sink)

    @property
    def sidecar_lines(self) -> list[str]:
        return self.sidecar.lines

    def drain_sidecar_ndjson(self) -> str:
        return self.sidecar.drain_ndjson()

    def submit(self, method, **fields):
        try:
            reply = method(**fields, received_at_ms=time.time_ns() // 1_000_000)
            if not isinstance(reply, dict) or reply.get("ok") is not True:
                raise ValueError("node refused request")
        except (OSError, ValueError):
            self.stats.node_errors += 1
            return
        if "profile" in fields:
            self.stats.profiles_ingested += 1
        else:
            self.stats.observations_ingested += 1
