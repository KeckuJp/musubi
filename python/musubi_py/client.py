"""One request per connection. A lost drain response has an unknown delivery outcome."""
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time


class MusubiNodeClient:
    def __init__(self, unix=None, *, listen=None, timeout=10):
        if listen is not None and unix is not None:
            raise ValueError("choose one endpoint")
        self.listen = listen
        self.timeout = timeout
        if listen is None:
            self.unix = Path(unix or Path(tempfile.gettempdir()) / "musubi-node.sock")
        else:
            host, port = listen
            ip = ipaddress.ip_address(host)
            if not ip.is_loopback:
                raise ValueError("loopback addresses only")
            self.listen = (str(ip), port)
            self.unix = None

    def request(self, op, **fields):
        family = socket.AF_UNIX if self.unix is not None else (
            socket.AF_INET6 if ":" in self.listen[0] else socket.AF_INET)
        with socket.socket(family, socket.SOCK_STREAM) as conn:
            conn.settimeout(self.timeout)
            conn.connect(str(self.unix) if self.unix is not None else self.listen)
            conn.sendall(json.dumps(dict(fields, op=op)).encode() + b"\n")
            with conn.makefile("rb") as reader:
                response = reader.readline()
                if not response.endswith(b"\n"):
                    raise ConnectionError("incomplete response; operation outcome unknown")
                return json.loads(response)

    def health(self):
        return self.request("health")

    def stats(self):
        return self.request("stats")

    def ingest(self, **observation):
        return self.request("ingest", **observation)

    def receive(self, envelope, vc):
        return self.request("receive", envelope=envelope, vc=vc)

    def ingest_profile(self, profile, *, source, received_at_ms, confidence=1.0):
        return self.request("ingest_profile", profile=profile, source=source,
                            received_at_ms=received_at_ms, confidence=confidence)

    def receive_profile(self, envelope, vc):
        return self.request("receive_profile", envelope=envelope, vc=vc)

    def encode_profile_summary(self, envelope):
        return self.request("encode_profile_summary", envelope=envelope)

    def decode_profile_summary(self, summary_hex, *, source, received_at_ms):
        return self.request("decode_profile_summary", summary_hex=summary_hex,
                            source=source, received_at_ms=received_at_ms)

    def link(self, state):
        return self.request("link", state=state)

    def drain(self):
        return self.request("drain")

    def merge(self, vc):
        return self.request("merge", vc=vc)

    def compact(self):
        return self.request("compact")


def sync_drain_to_peer(source_client, target_client) -> dict:
    """Relay one causal drain. Failed results retain the item for reconciliation.

    A transport failure after drain may leave peer acceptance unknown. Only
    explicit peer rejections count toward rejected. A failed source drain raises.
    """
    batch = source_client.drain()
    if not batch["ok"]:
        raise RuntimeError(batch.get("error", "source drain failed"))
    results = []
    accepted = rejected = 0
    for item in batch["items"]:
        envelope = item["envelope"]
        receive = (target_client.receive_profile if "vertical_profile" in envelope["observation"]
                   else target_client.receive)
        try:
            result = receive(envelope, item["vc"])
        except (OSError, ValueError) as exc:
            result = {"ok": False, "outcome": "unknown", "error": str(exc)}
        else:
            if result["ok"]:
                accepted += 1
            else:
                rejected += 1
        if not result["ok"]:
            result = dict(result, item=item)
        results.append(result)
    return dict(drained=len(results), accepted=accepted, rejected=rejected, results=results)


class MusubiNodeProcess:
    """Starts a local child. The context yields its ready-to-use client."""
    def __init__(self, binary=None, *, unix=None, listen=None, state_dir=None,
                 capacity=None, replay_window_cap=None, retention_ms=None):
        self.client = MusubiNodeClient(unix, listen=listen)
        self.command = [os.fspath(binary or os.environ.get("MUSUBI_NODE_BIN", "musubi-node"))]
        if listen is None:
            self.command.extend(["--unix", str(self.client.unix)])
        else:
            host, port = self.client.listen
            addr = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
            self.command.extend(["--listen", addr])
        for flag, value in [("state-dir", state_dir), ("capacity", capacity),
                            ("replay-window-cap", replay_window_cap), ("retention-ms", retention_ms)]:
            if value is not None:
                self.command.extend(["--" + flag, str(value)])
        self.process = None

    def start(self):
        if self.process is not None and self.process.poll() is None:
            raise RuntimeError("child already running")
        self.process = subprocess.Popen(self.command, stdin=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while self.process.poll() is None and time.monotonic() < deadline:
                try:
                    if self.client.health().get("pid") == self.process.pid:
                        return self.client
                except OSError:
                    pass
                time.sleep(0.02)
            raise RuntimeError(f"node failed to start (exit {self.process.poll()})")
        except BaseException:
            self.stop()
            raise

    def stop(self):
        if self.process is None:
            return
        self.process.terminate()
        try:
            self.process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()

    __enter__ = start

    def __exit__(self, *exc):
        self.stop()
