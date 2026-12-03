"""Synthetic input only. Live tests additionally require a local daemon binary and bind permission."""
import ast
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, Mock, patch

from musubi_bridges import (MavlinkUdpBridge, Nmea0183Bridge, Ros2WsBridge, decode_mavlink_frame,
                            parse_nmea_sentence, parse_ros2_message)
from musubi_bridges.common import make_node_client
from musubi_bridges.ros2_ws import ALLOWED_WS_OPS
from musubi_py import MusubiNodeProcess

ROOT = Path(__file__).resolve().parents[2]
BINARY = ROOT / "target/debug/musubi-node"
FIX = {"op": "publish", "topic": "/gps/fix", "msg": {
    "latitude": 35.2, "longitude": 139, "altitude": 12, "status": {"status": 1},
    "position_covariance": [1, 0, 0, 0, 4, 0, 0, 0, 9], "position_covariance_type": 2}}
GGA = "GPGGA,123519,4807.038,N,01131.000,E,1,08,0.9,545.4,M,46.9,M,,"
RMC = "GPRMC,123519.125,A,4807.038,S,01131.000,W,2,3,230394,,"
GLOBAL = struct.pack("<Iiiii3hH", 1234, 352000000, 1390000000, 12000, 0, 0, 0, 0, 0)
GPS = struct.pack("<QiiiHHHHBB", 123, 352000000, 1390000000, 12000, 130, 20, 0, 0, 1, 5)


def mav(msg, payload, v2=False, component=2, trim=True):
    payload = (payload.rstrip(b"\0") or b"\0") if v2 and trim else payload
    if v2:
        header = bytes([len(payload), 0, 0, 1, 7, component]) + msg.to_bytes(3, "little")
    else:
        header = bytes([len(payload), 1, 7, component, msg])
    crc = 0xffff
    for byte in header + payload + bytes([{0: 50, 24: 24, 30: 39, 33: 104, 74: 20}.get(msg, 0)]):
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0x8408 if crc & 1 else 0)
    return bytes([253 if v2 else 254]) + header + payload + struct.pack("<H", crc)


def sentence(body):
    crc = 0
    for value in body.encode("ascii"):
        crc ^= value
    return f"${body}*{crc:02X}\r\n".encode()


def fake():
    return Mock(**{"ingest.return_value": {"ok": True}, "ingest_profile.return_value": {"ok": True}})


def server_frame(opcode, body, final=True):
    length = bytes([len(body)]) if len(body) < 126 else b"\x7e" + struct.pack(">H", len(body))
    return bytes([opcode | (128 if final else 0)]) + length + body


def client_frame(reader):
    flags, n = reader.read(2)
    assert flags & 128 and n & 128
    n &= 127
    if n >= 126:
        n = int.from_bytes(reader.read(2 if n == 126 else 8), "big")
    mask = reader.read(4)
    data = reader.read(n)
    assert len(data) == n
    return flags & 15, bytes(b ^ mask[i % 4] for i, b in enumerate(data))


def upgrade(key):
    digest = hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest()
    return (b"HTTP/1.1 101 Switching Protocols\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n"
            b"Sec-WebSocket-Accept: " + base64.b64encode(digest) + b"\r\n\r\n")


def frames():
    data = json.dumps(FIX).encode()
    return (server_frame(1, data[:8], False) + server_frame(9, b"probe") +
            server_frame(0, data[8:]) + server_frame(8, b"\x03\xe8"))


class DecoderTests(unittest.TestCase):
    def test_mavlink_wire_and_cache(self):
        c = fake()
        bridge = MavlinkUdpBridge(c)
        heartbeat = struct.pack("<IBBBBB", 11, 2, 3, 81, 4, 3)
        attitude = struct.pack("<I6f", 22, 1, 2, 3, 4, 5, 6)
        hud = struct.pack("<4fhH", 7, 8, 9, 1, 90, 30)
        for msg, payload in ((0, heartbeat), (30, attitude), (74, hud), (24, GPS), (33, GLOBAL)):
            for v2 in (False, True):
                bridge.ingest_frame(mav(msg, payload, v2))
        self.assertEqual(bridge.stats.frames_seen, 10)
        self.assertEqual(bridge.stats.observations_ingested, 4)
        gps = c.ingest.call_args_list[0].kwargs
        self.assertEqual((gps["sigma_m"], gps["confidence"], gps["mode"]), (1.3, 0.2, "base=81 custom=11"))
        fields = c.ingest.call_args.kwargs
        self.assertEqual((fields["lat_deg"], fields["lon_deg"], fields["alt_m"]), (35.2, 139, 12))
        cache = bridge.latest[(7, 2)]
        self.assertEqual([cache[0]["system_status"], cache[30]["pitch"], cache[74]["groundspeed"],
                          cache[33]["time_boot_ms"]], [4, 2, 8, 1234])
        bridge.ingest_frame(mav(33, GLOBAL, component=9))
        self.assertNotIn("mode", c.ingest.call_args.kwargs)
        self.assertEqual(decode_mavlink_frame(mav(24, GPS + bytes(21) + b"\x01", True))["eph"], 130)

    def test_mavlink_refusals(self):
        valid = mav(33, GLOBAL)
        cases = [(b"", "bad_magic"), (valid[:3], "truncated_frame"), (valid[:-1], "frame_length"),
                 (valid[:-1] + bytes([valid[-1] ^ 1]), "bad_crc"), (mav(77, b"a"), "unsupported_message"),
                 (mav(33, GLOBAL[:-1]), "payload_length"), (mav(30, struct.pack("<I6f", 0, float("nan"),
                  0, 0, 0, 0, 0)), "nonfinite_payload")]
        bridge = MavlinkUdpBridge(fake())
        for data, reason in cases:
            with self.assertRaisesRegex(ValueError, reason):
                decode_mavlink_frame(data)
            bridge.ingest_frame(data)
        self.assertEqual(bridge.stats.refused_reasons, dict.fromkeys([r for _, r in cases], 1))

    def test_nmea_and_profile(self):
        c = fake()
        bridge = Nmea0183Bridge(c)
        depth = sentence("SDDPT,12,0.5")
        s = bridge.ingest_lines([depth, sentence(GGA), depth, sentence("SDDBT,36,f,11,M,6,F"),
                                 sentence(RMC), sentence("WIMWV,45,R,3,N,A"),
                                 sentence("GPVTG,4,T,2,M,3,N,5.5,K"),
                                 sentence("WIMDA,30,I,1,B,20,C,15,C,50,,10,C,45,T,40,M,5,N,2.5,M")])
        self.assertEqual((s.frames_seen, s.observations_ingested, s.profiles_ingested), (8, 2, 2))
        self.assertEqual(s.refused_reasons, {"missing_position_for_depth": 1})
        p = c.ingest_profile.call_args_list[0].kwargs["profile"]
        self.assertEqual(p["location"]["vertical_datum"], "sea_surface")
        self.assertEqual(p["levels"][0]["depth_m"], 12.5)
        self.assertEqual(p["levels"][0]["level_qc"], "good")
        self.assertAlmostEqual(p["location"]["lat_deg"], 48.1173)
        self.assertLess(c.ingest.call_args.kwargs["lon_deg"], 0)
        self.assertEqual(c.ingest.call_args.kwargs["observed_at_us"], 764426119125000)
        self.assertEqual(bridge.latest["MDA"]["wind_mps"], 2.5)
        self.assertEqual(bridge.latest["MWV"]["angle_deg"], 45)

    def test_nmea_refusals_and_staleness(self):
        b = Nmea0183Bridge(fake(), max_position_age_s=0)
        rows = [sentence(GGA), sentence("SDDPT,1,"), sentence(RMC.replace(",A,", ",V,")),
                sentence("SDDPT,1,"), b"$broken*00", b"", sentence("GPXXX,1"),
                sentence("WIMWV,1"), sentence(GGA.replace("4807.", "4867.")),
                sentence("SDDPT,nan,"), b"\xff"]
        b.ingest_lines(rows)
        self.assertEqual(b.stats.frames_seen, len(rows))
        self.assertEqual(b.stats.refused_frames, len(rows)-1)
        self.assertEqual(b.stats.refused_reasons["missing_position_for_depth"], 2)
        self.assertEqual(b.stats.refused_reasons["void_fix"], 1)
        with self.assertRaisesRegex(ValueError, "bad_checksum"):
            parse_nmea_sentence(b"$GPGGA*01")

    def test_nmea_stream_limits_and_node_errors(self):
        c = fake()
        c.ingest.side_effect = [OSError("lost"), {"ok": False}]
        b = Nmea0183Bridge(c)
        source = io.BytesIO(b"x"*9000 + b"\n" + sentence(GGA)*2)
        b.ingest_lines(b._lines(source.read))
        self.assertEqual((b.stats.frames_seen, b.stats.node_errors, b.stats.observations_ingested), (3, 2, 0))
        self.assertEqual(b.stats.refused_reasons, {"sentence_too_long": 1})

    def test_ros_decoders(self):
        local = {"op": "publish", "topic": "/odom", "msg": {"pose": {"pose": {"position": {
            "x": 10, "y": 20, "z": 3}}}}}
        with self.assertRaisesRegex(ValueError, "local_frame_without_geodetic_origin"):
            parse_ros2_message(local)
        d = parse_ros2_message(local, geo_origin={"latitude": 0, "longitude": 10, "altitude": 5})
        self.assertAlmostEqual(d["lat_deg"], 0.00018087, places=7)
        self.assertAlmostEqual(d["lon_deg"], 10.00008983, places=7)
        self.assertEqual(d["alt_m"], 8)
        imu = dict(op="publish", topic="/imu/data", msg={"orientation": dict(x=0, y=0, z=0, w=1),
                                                       "angular_velocity": dict(x=1, y=2, z=3)})
        direct = dict(local, msg={"wgs84": {"latitude": 1, "longitude": 2}})
        c = fake()
        b = Ros2WsBridge(c)
        b.ingest_ndjson(map(json.dumps, [imu, FIX, direct, local]))
        self.assertEqual(c.ingest.call_args_list[0].kwargs["sigma_m"], 2)
        self.assertEqual(c.ingest.call_args.kwargs["lat_deg"], 1)
        self.assertEqual(b.latest_imu["/imu/data"]["angular_velocity"], [1, 2, 3])
        imu["msg"]["orientation"]["w"] = 0
        b.ingest_ndjson([json.dumps(imu), "{", json.dumps(dict(FIX, type="std_msgs/String")), "null"])
        self.assertEqual(b.stats.observations_ingested, 2)
        self.assertEqual(b.stats.refused_frames, 5)

    def test_limits_and_outbound_gate(self):
        self.assertEqual(make_node_client(node_listen="[::1]:7").listen, ("::1", 7))
        self.assertEqual(make_node_client(node_listen="localhost:7").listen, ("127.0.0.1", 7))
        for host in ("192.0.2.1", "external.example", "0.0.0.0"):
            with self.assertRaises(ValueError):
                make_node_client(node_listen=f"{host}:7")
        self.assertEqual(ALLOWED_WS_OPS, frozenset({"subscribe"}))
        b = Ros2WsBridge(fake())
        for op in ("publish", "advertise", "service_response", "call_service"):
            with self.assertRaises(PermissionError):
                b._send_control_op(op, {})
        with self.assertRaises(PermissionError):
            b._send_control_op("subscribe", dict(op="publish", topic="/x", type="sensor_msgs/Imu"))
        for module in ("mavlink_udp", "nmea0183"):
            tree = ast.parse((ROOT / f"python/musubi_bridges/{module}.py").read_text())
            calls = {n.func.attr for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
            forbidden = {"send", "sendto", "sendall", "write"}
            if module == "mavlink_udp":
                forbidden.update({"connect", "create_connection"})
            self.assertFalse(forbidden & calls)
        with self.assertRaises(ValueError):
            b.run_websocket("ws://192.0.2.1:80/path", ["/fix"])

    def test_ws_wire_without_bind(self):
        for suffix, refused in ((frames(), 0), (b"\x81\x05ab", 1), (b"\x80\x01z", 1),
                                (b"\x09\x00", 1), (b"\x82\x01x", 1)):
            with self.subTest(suffix=suffix[:8]):
                sock = MagicMock()
                sock.__enter__.return_value = sock
                sock.makefile.return_value = io.BytesIO(upgrade(base64.b64encode(bytes(16))) + suffix)
                b = Ros2WsBridge(fake())
                with patch("musubi_bridges.ros2_ws.socket.create_connection", return_value=sock), \
                     patch("musubi_bridges.ros2_ws.os.urandom", side_effect=bytes):
                    stats = b.run_websocket("ws://localhost:9090/", ["/gps/fix"])
                self.assertEqual(stats.refused_frames, refused)
                writes = [c.args[0] for c in sock.sendall.call_args_list]
                self.assertTrue(writes[0].startswith(b"GET / HTTP/1.1\r\n"))
                decoded = [client_frame(io.BytesIO(w)) for w in writes[1:]]
                self.assertEqual(json.loads(decoded[0][1]), dict(op="subscribe", topic="/gps/fix",
                                                                 type="sensor_msgs/msg/NavSatFix"))
                if not refused:
                    self.assertEqual(decoded[1], (10, b"probe"))
                    self.assertEqual(stats.observations_ingested, 1)
                self.assertEqual(decoded[-1][0], 8)

    def test_udp_and_tcp_without_bind(self):
        sock = MagicMock()
        sock.__enter__.return_value = sock
        sock.recvfrom.side_effect = [(mav(24, GPS) + mav(33, GLOBAL, True) + b"?", ("127.0.0.1", 12))]
        with patch("musubi_bridges.mavlink_udp.socket.socket", return_value=sock):
            stats = MavlinkUdpBridge(fake()).run(max_frames=3)
        self.assertEqual((stats.observations_ingested, stats.refused_reasons), (2, {"bad_magic": 1}))
        data = sentence(GGA)
        sock.recv.side_effect = [data[:7], data[7:] + sentence("SDDPT,3,"), b""]
        with patch("musubi_bridges.nmea0183.socket.create_connection", return_value=sock):
            stats = Nmea0183Bridge(fake()).run_tcp("localhost", 123)
        self.assertEqual((stats.observations_ingested, stats.profiles_ingested), (1, 1))

    def test_ws_source_gate(self):
        tree = ast.parse((ROOT / "python/musubi_bridges/ros2_ws.py").read_text())
        allowed = next(n for n in tree.body if isinstance(n, ast.Assign) and
                       isinstance(n.targets[0], ast.Name) and n.targets[0].id == "ALLOWED_WS_OPS")
        self.assertEqual(allowed.value.func.id, "frozenset")
        self.assertEqual(ast.literal_eval(allowed.value.args[0]), {"subscribe"})
        gate = next(n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)
                    and n.name == "_send_control_op")
        self.assertIsInstance(gate.body[0], ast.If)
        self.assertIn("op not in ALLOWED_WS_OPS", ast.unparse(gate.body[0].test))
        self.assertIsInstance(gate.body[0].body[0], ast.Raise)

    def test_cli_files_and_stats(self):
        from musubi_bridges.cli import main
        with tempfile.TemporaryDirectory() as directory:
            for command, flag, data, expected in [
                    ("nmea0183", "--file", sentence(GGA) + b"invalid", 1),
                    ("ros2-ws", "--ndjson", json.dumps(FIX).encode(), 0)]:
                path = Path(directory) / command
                path.write_bytes(data)
                output = io.StringIO()
                with patch("musubi_bridges.cli.make_node_client", return_value=fake()), redirect_stdout(output):
                    result = main([command, flag, str(path), "--node-unix", "synthetic.sock"])
                self.assertEqual(result, expected)
                stats = json.loads(output.getvalue())
                self.assertEqual(stats["refused_frames"], expected)
                self.assertEqual(stats["observations_ingested"], 1)
                self.assertEqual(stats["egress_packets_sent"], 0)

    def test_serial_read_only_configuration(self):
        import os
        import termios
        with tempfile.TemporaryFile() as stream:
            stream.write(sentence(GGA))
            stream.seek(0)
            attrs = [0]*6 + [[0]*32]
            with patch("os.open", return_value=os.dup(stream.fileno())) as opening, \
                 patch("termios.tcgetattr", side_effect=lambda fd: attrs[:6] + [attrs[6][:]]), \
                 patch("termios.tcsetattr") as setting:
                stats = Nmea0183Bridge(fake()).run_serial("/synthetic", 4800, max_lines=1)
            opening.assert_called_once_with("/synthetic", os.O_RDONLY | os.O_NOCTTY)
            config = setting.call_args_list[0].args[2]
            self.assertEqual(config[:2], [0, 0])
            self.assertEqual(config[3:6], [0, termios.B4800, termios.B4800])
            self.assertEqual(setting.call_args.args[2], attrs)
            self.assertEqual(stats.observations_ingested, 1)


class LiveTests(unittest.TestCase):
    def setUp(self):
        if not BINARY.is_file():
            self.skipTest("build target/debug/musubi-node with cargo build -p musubi-node --locked")
        try:
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                endpoint = probe.getsockname()
        except PermissionError as exc:
            self.skipTest(f"sandbox forbids loopback bind: {exc}")
        self.client = self.enter_node(endpoint)

    def enter_node(self, endpoint):
        node = MusubiNodeProcess(binary=BINARY, listen=endpoint)
        self.addCleanup(node.stop)
        return node.start()

    @contextmanager
    def server(self, serve):
        with socket.socket() as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(5)
            server.bind(("127.0.0.1", 0))
            server.listen()

            def run():
                sock, _ = server.accept()
                with sock:
                    sock.settimeout(5)
                    serve(sock)

            future = pool.submit(run)
            yield server.getsockname()
            future.result(6)

    def test_udp_to_node(self):
        with socket.socket(type=socket.SOCK_DGRAM) as sock:
            sock.bind(("127.0.0.1", 0))
            endpoint = sock.getsockname()
        bound, stop = threading.Event(), threading.Event()

        class Stop:
            def is_set(self):
                bound.set()
                return stop.is_set()

        bridge = MavlinkUdpBridge(self.client)
        with ThreadPoolExecutor(1) as pool, socket.socket(type=socket.SOCK_DGRAM) as sender:
            future = pool.submit(bridge.run, *endpoint, max_frames=2, stop_event=Stop())
            try:
                self.assertTrue(bound.wait(3))
                sender.sendto(mav(0, bytes(9)) + mav(33, GLOBAL, True), endpoint)
                self.assertEqual(future.result(5).observations_ingested, 1)
            finally:
                stop.set()
        obs = self.client.drain()["items"][0]["envelope"]["observation"]
        self.assertEqual((obs["lat_deg"], obs["lon_deg"], obs["alt_m"]), (35.2, 139, 12))

    def test_tcp_to_node(self):
        def serve(sock):
            sock.sendall(sentence(GGA) + sentence("SDDPT,6.5,"))
            sock.shutdown(socket.SHUT_WR)
            self.assertEqual(sock.recv(1), b"")
        with self.server(serve) as endpoint:
            stats = Nmea0183Bridge(self.client).run_tcp(*endpoint)
        self.assertEqual((stats.observations_ingested, stats.profiles_ingested), (1, 1))
        profile = self.client.drain()["items"][1]["envelope"]["observation"]["vertical_profile"]
        self.assertEqual(profile["levels"][0]["depth_m"], 6.5)

    def test_ws_to_node(self):
        def serve(sock):
            with sock.makefile("rb") as reader:
                self.assertEqual(reader.readline(), b"GET /ros HTTP/1.1\r\n")
                headers = {}
                for line in iter(reader.readline, b"\r\n"):
                    name, value = line.split(b":", 1)
                    headers[name.lower()] = value.strip()
                sock.sendall(upgrade(headers[b"sec-websocket-key"]))
                opcode, message = client_frame(reader)
                self.assertEqual(opcode, 1)
                self.assertEqual(json.loads(message)["op"], "subscribe")
                sock.sendall(frames())
                self.assertEqual(client_frame(reader), (10, b"probe"))
                self.assertEqual(client_frame(reader), (8, b"\x03\xe8"))
        with self.server(serve) as (host, port):
            stats = Ros2WsBridge(self.client).run_websocket(f"ws://{host}:{port}/ros", ["/gps/fix"])
        self.assertEqual((stats.frames_seen, stats.observations_ingested), (1, 1))
        obs = self.client.drain()["items"][0]["envelope"]["observation"]
        self.assertEqual((obs["lat_deg"], obs["sigma_m"]), (35.2, 2))
