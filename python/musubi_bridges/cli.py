"""CLI for the read-only telemetry bridges."""
import argparse
from dataclasses import asdict
import json
from pathlib import Path

from .common import endpoint, make_node_client
from .mavlink_udp import MavlinkUdpBridge
from .nmea0183 import Nmea0183Bridge
from .ros2_ws import DEFAULT_TOPICS, Ros2WsBridge

MAVLINK_BIND = ("127.0.0.1", 14550)
# QGroundControl MAVLink Forwarding target for read-only co-observation next to QGC's own link.
QGC_FORWARDING_BIND = ("127.0.0.1", 14445)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="musubi-bridge")
    commands = parser.add_subparsers(dest="command", required=True)
    mav = commands.add_parser("mavlink-udp")
    mav.add_argument("--bind", type=endpoint, default=None,
                     help="UDP HOST:PORT to receive on (default 127.0.0.1:14550)")
    mav.add_argument("--qgc-forwarding", action="store_true",
                     help="receive QGC MAVLink Forwarding on 127.0.0.1:14445 unless --bind is given; "
                          "receive-only, egress=0")
    mav.add_argument("--platform-prefix", default="uav")
    mav.add_argument("--platform-domain", choices=("air", "ground", "surface", "subsurface"),
                     default=None)
    mav.add_argument("--max-frames", type=int)
    nmea = commands.add_parser("nmea0183")
    source = nmea.add_mutually_exclusive_group(required=True)
    source.add_argument("--file")
    source.add_argument("--tcp", type=endpoint)
    source.add_argument("--serial")
    nmea.add_argument("--baud", type=int, default=4800)
    nmea.add_argument("--platform-id", default="vessel-1")
    nmea.add_argument("--platform-domain", choices=("surface", "subsurface", "ground"),
                      default="surface")
    ros = commands.add_parser("ros2-ws")
    source = ros.add_mutually_exclusive_group(required=True)
    source.add_argument("--ws")
    source.add_argument("--ndjson")
    ros.add_argument("--topic", action="append", default=[], metavar="TOPIC[=TYPE]")
    ros.add_argument("--platform-id", default="robot-1")
    ros.add_argument("--platform-domain", choices=("air", "ground", "surface", "subsurface"),
                     default="ground")
    for cmd in (mav, nmea, ros):
        cmd.add_argument("--sidecar-out", default=None,
                         help="optional path to write detached sidecar NDJSON records")
        node = cmd.add_mutually_exclusive_group(required=True)
        node.add_argument("--node-unix")
        node.add_argument("--node-listen")
    args = parser.parse_args(argv)
    bridge = None
    try:
        client = make_node_client(args.node_unix, args.node_listen)
        if args.command == "mavlink-udp":
            bridge = MavlinkUdpBridge(client, args.platform_prefix, args.platform_domain)
            if args.max_frames is not None and args.max_frames < 0:
                parser.error("--max-frames must be nonnegative")
            bind = args.bind or (QGC_FORWARDING_BIND if args.qgc_forwarding else MAVLINK_BIND)
            bridge.run(*bind, max_frames=args.max_frames)
        elif args.command == "nmea0183":
            bridge = Nmea0183Bridge(client, args.platform_id,
                                    platform_domain=args.platform_domain)
            if args.tcp:
                bridge.run_tcp(*args.tcp)
            elif args.serial:
                bridge.run_serial(args.serial, args.baud)
            else:
                bridge.run_file(args.file)
        else:
            bridge = Ros2WsBridge(client, args.platform_id,
                                  platform_domain=args.platform_domain)
            if args.ws:
                topics = {}
                for entry in args.topic:
                    topic, _, name = entry.partition("=")
                    if not name and topic not in DEFAULT_TOPICS:
                        parser.error("specify --topic TOPIC=TYPE for custom topics")
                    topics[topic] = name or DEFAULT_TOPICS[topic]
                bridge.run_websocket(args.ws, topics)
            else:
                if args.topic:
                    parser.error("--topic requires --ws")
                with open(args.ndjson, "rb") as stream:
                    bridge.ingest_ndjson(stream)
    except KeyboardInterrupt:
        pass
    except (ValueError, OSError) as exc:
        parser.exit(2, f"{parser.prog}: {exc}\n")
    if bridge is not None and args.sidecar_out is not None:
        Path(args.sidecar_out).write_text(bridge.drain_sidecar_ndjson(), encoding="utf-8")
    print(json.dumps(asdict(bridge.stats), sort_keys=True))
    return int(bool(bridge.stats.node_errors or bridge.stats.refused_frames))


if __name__ == "__main__":
    raise SystemExit(main())
