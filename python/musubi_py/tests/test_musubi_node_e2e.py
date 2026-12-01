from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from musubi_py import MusubiNodeProcess


class NodeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir="target")
        self.addCleanup(tmp.cleanup)
        # Short, relative socket paths also fit sockaddr_un on macOS.
        root = Path(os.path.relpath(tmp.name))
        self.node = MusubiNodeProcess(unix=root / "socket", state_dir=root / "state")
        self.addCleanup(self.node.stop)

    def obs(self, index, **kwargs):
        return dict(platform_id="station", lat_deg=10, lon_deg=5.3,
                    observed_at_us=index, received_at_ms=100, **kwargs)

    def restart(self):
        self.node.process.kill()
        self.node.process.wait()
        return self.node.start()

    def test_crash_recovery_and_replay(self):
        c = self.node.start()
        first = c.ingest(**self.obs(0))
        self.assertEqual(first["outcome"], "accepted")
        c.link("down")
        later = [c.ingest(**self.obs(i)) for i in range(1, 4)]
        expected = [r["content_digest"] for r in [first, *later]]
        self.assertEqual(c.drain()["items"], [])
        c = self.restart()
        self.assertEqual(c.stats()["recovered_pending_digests"], expected)
        self.assertEqual(c.health()["link"], "down")
        c.link("up")
        items = c.drain()["items"]
        self.assertEqual([x["content_digest"] for x in items], expected)
        self.assertEqual([x["vc"]["local"] for x in items], [1, 2, 3, 4])
        self.assertFalse(any(x["order_unknown"] for x in items))
        c.compact()
        c = self.restart()
        self.assertEqual(c.receive(items[0]["envelope"], {})["outcome"], "rejected_duplicate")
        self.assertEqual(c.stats()["drained_total"], 4)
        self.assertEqual(c.stats()["duplicates_rejected"], 1)

    def test_concurrent_and_invalid(self):
        with self.node as c:
            with ThreadPoolExecutor(2) as pool:
                result = list(pool.map(lambda i: c.ingest(**self.obs(i, vc={str(i): 1})), [1, 2]))
            self.assertTrue(all(r["ok"] for r in result), result)
            items = c.drain()["items"]
            self.assertEqual(len(items), 2)
            self.assertTrue(all(x["order_unknown"] for x in items))
            self.assertEqual(c.merge({"other": 5})["vc"], {"other": 5, "1": 1, "2": 1})
            for value in [100, float("nan"), float("inf")]:
                obs = self.obs(3)
                obs["lat_deg"] = value
                self.assertEqual(c.ingest(**obs)["mark"], "INVALID")
            envelope = items[0]["envelope"]
            envelope["observation"]["lat_deg"] = 20
            self.assertEqual(c.receive(envelope, {})["mark"], "INVALID")
            self.assertEqual(c.stats()["pending_len"], 0)

    def test_tcp_and_in_memory(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            endpoint = sock.getsockname()
        with MusubiNodeProcess(listen=endpoint) as c:
            self.assertFalse(c.health()["durable"])
            self.assertTrue(c.ingest(**self.obs(4))["ok"])
