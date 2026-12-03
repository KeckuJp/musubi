from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from musubi_py import MusubiNodeProcess, sync_drain_to_peer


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
            for value in [-1, float("nan"), float("inf"), float("-inf")]:
                self.assertEqual(c.ingest(**self.obs(3, sigma_m=value))["mark"], "INVALID")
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

    def test_three_node_hop_cap_and_overrides(self):
        path = self.node.client.unix.with_name
        with MusubiNodeProcess(unix=path("a"), node_id="A") as a, \
                MusubiNodeProcess(unix=path("b"), node_id="B", default_relay=False) as b, \
                MusubiNodeProcess(unix=path("c"), node_id="C") as c:
            self.assertFalse(b.health()["default_relay"])
            a.ingest(**self.obs(1))
            first = sync_drain_to_peer(a, b, relay=True, max_hops=1)
            self.assertTrue(first["results"][0]["relayed"])
            second = sync_drain_to_peer(b, c)
            self.assertFalse(second["results"][0]["relayed"])
            self.assertEqual(c.drain()["items"], [])
            self.assertEqual(c.ingest(**self.obs(2))["vc"], {"A": 1, "C": 1})
            third = sync_drain_to_peer(c, b)
            self.assertFalse(third["results"][0]["relayed"])
            self.assertEqual(b.ingest(**self.obs(3))["vc"], {"A": 1, "B": 1, "C": 1})

    def test_profile_summary_and_mixed_peer_sync(self):
        peer_socket = self.node.client.unix.with_name("peer")
        profile = dict(profile_id="cast", platform_id="float", kind="observed",
                       location=dict(vertical_datum="sea_surface"),
                       timestamps=dict(observed_at=123, time_confidence=1.0),
                       levels=[dict(depth_m=10, measurements=[], level_qc="good",
                                    qc_reason_codes=[])])
        with self.node as src, MusubiNodeProcess(unix=peer_socket) as peer:
            src.ingest(**self.obs(1))
            cast = src.ingest_profile(profile, source="ctd", received_at_ms=50)
            self.assertTrue(cast["accepted"])
            frame = src.encode_profile_summary(cast["envelope"])
            self.assertEqual((frame["byte_len"], len(frame["summary_hex"])), (168, 336))
            restored = src.decode_profile_summary(frame["summary_hex"], source="relay",
                                                  received_at_ms=60)["envelope"]
            self.assertEqual(restored["mark"]["reason_code"], "summary-reconstructed")
            self.assertEqual(restored["observation"]["vertical_profile"]["kind"], "estimated")
            result = sync_drain_to_peer(src, peer)
            self.assertEqual((result["drained"], result["accepted"], result["rejected"]), (2, 2, 0))
            batch = peer.drain()["items"]
            self.assertEqual([row["vc"]["local"] for row in batch], [1, 2])
            self.assertEqual(batch[1]["envelope"], cast["envelope"])


class RelayTest(unittest.TestCase):
    def test_propagates_route_fields_and_retains_unsupported_items(self):
        from unittest.mock import Mock
        from musubi_py import MusubiNodeClient

        src = Mock()
        peer = MusubiNodeClient()
        peer.request = Mock(return_value={"ok": True})
        envelope = {"observation": {"vertical_profile": {}}}
        item = {"envelope": envelope, "vc": {"A": 1}, "hops": 1, "max_hops": 2}
        src.drain.return_value = {"ok": True, "items": [item]}
        sync_drain_to_peer(src, peer, relay=False)
        peer.request.assert_called_once_with("receive_profile", envelope=envelope,
                                             vc={"A": 1}, relay=False, hops=1, max_hops=2)
        peer.receive_profile = lambda envelope, vc: {"ok": True}
        result = sync_drain_to_peer(src, peer)
        self.assertEqual(result["results"][0]["item"], item)
        self.assertEqual(result["results"][0]["outcome"], "unknown")
        item.pop("max_hops")
        item["hops"] = 0
        self.assertEqual(sync_drain_to_peer(src, peer)["accepted"], 1)

    def test_rejected_and_uncertain_delivery_preserve_items(self):
        from unittest.mock import Mock

        src, peer = Mock(), Mock()
        platform = dict(envelope=dict(observation=dict(platform_id="float")), vc={"a": 1})
        cast = dict(envelope=dict(observation=dict(vertical_profile={})), vc={"a": 2})
        src.drain.return_value = dict(ok=True, items=[platform, cast, platform])
        peer.receive.side_effect = [dict(ok=False, outcome="rejected_duplicate"), dict(ok=True)]
        peer.receive_profile.side_effect = ConnectionError("lost response")
        result = sync_drain_to_peer(src, peer)
        self.assertEqual((result["drained"], result["accepted"], result["rejected"]), (3, 1, 1))
        peer.receive_profile.assert_called_once_with(cast["envelope"], cast["vc"])
        self.assertEqual(result["results"][0]["item"], platform)
        self.assertEqual(result["results"][1], dict(ok=False, outcome="unknown",
                                                   error="lost response", item=cast))
