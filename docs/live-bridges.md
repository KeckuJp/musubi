# Read-only live ingest bridges

These Python 3.10+ bridges feed civil vehicle, marine and robotics telemetry into a running local `musubi-node`. They use the Python standard library and the repository's `musubi_py` client. Verification uses synthetic telemetry. Hardware compatibility, vendor certification and field performance are unverified.

## Run

From the repository root, start the daemon in one terminal and set the Python import path in the terminal used for the bridge. An installed package also provides the `musubi-bridge` command.

```sh
cargo build -p musubi-node --locked
target/debug/musubi-node --unix /tmp/musubi-node.sock
```

```sh
export PYTHONPATH=python
python3 -m musubi_bridges mavlink-udp --bind 127.0.0.1:14550 --platform-prefix uav --max-frames 100 --node-unix /tmp/musubi-node.sock
python3 -m musubi_bridges nmea0183 --file voyage.nmea --platform-id vessel-1 --node-unix /tmp/musubi-node.sock
python3 -m musubi_bridges nmea0183 --tcp localhost:10110 --node-unix /tmp/musubi-node.sock
python3 -m musubi_bridges nmea0183 --serial /dev/ttyUSB0 --baud 4800 --node-unix /tmp/musubi-node.sock
python3 -m musubi_bridges ros2-ws --ws ws://127.0.0.1:9090 --topic /gps/fix --topic /wheel/odom=nav_msgs/msg/Odometry --node-unix /tmp/musubi-node.sock
python3 -m musubi_bridges ros2-ws --ndjson ros.jsonl --platform-id robot-1 --node-unix /tmp/musubi-node.sock
```

Use `--file -` for NMEA on stdin. For a daemon started with `--listen`, replace `--node-unix` with e.g. `--node-listen 127.0.0.1:7000` or `--node-listen '[::1]:7000'`. The client requires a loopback IP and maps `localhost` to IPv4 loopback.

## Input and egress

| Input | Data sent toward the source | Decoded result |
|---|---|---|
| MAVLink UDP | Zero datagrams. The socket binds and calls `recvfrom`. | Unsigned v1/v2 common HEARTBEAT, GPS_RAW_INT, ATTITUDE, GLOBAL_POSITION_INT and VFR_HUD. The two position messages produce observations. Latest decoded fields are cached per system/component. |
| NMEA-0183 | Zero application bytes. TCP reads with `recv`. POSIX serial opens read-only with `O_NOCTTY`, raw 8N1, echo and software flow control disabled. | GGA/RMC positions, VTG kinematics, MDA/MWV weather, and DBT/DPT depth. Each sentence requires a matching XOR checksum. |
| rosbridge JSON | Loopback HTTP Upgrade, masked typed subscriptions, Pong replies and Close only. | NavSatFix and georeferenced Odometry produce positions. IMU updates the topic's cached quaternion and angular velocity. Offline replay reads one publish envelope per line. |

`egress_packets_sent=0` counts vehicle commands and sensor data sent back to the source. WebSocket protocol traffic, TCP acknowledgments and the local node ingest requests still travel on their respective connections. The rosbridge JSON allowlist contains only `subscribe`.

## Interpretation limits

- **MAVLink** verifies the transmitted header and payload CRC with message-specific CRC_EXTRA before zero-extending short v2 payloads. GPS extensions participate in the CRC. The parser extracts base fields only. Signed frames and unknown incompatibility flags receive explicit refusals. Boot time and ambiguous GPS time stay in the metadata cache. HDOP times an assumed 1 m range error supplies an approximate horizontal sigma. Unknown EPH omits sigma, and fix types below 2 yield confidence 0.2. One listener assumes unique system/component IDs across its feed. [MAVLink serialization](https://mavlink.io/en/guide/serialization.html) · [Common message definitions](https://mavlink.io/en/messages/common.html)
- **NMEA** assumes one vessel per input. GGA retains UTC time of day. RMC provides UTC date and time. No-fix GGA and void RMC invalidate the depth position cache. Depth requires a position received in the preceding 30 monotonic seconds, including during file replay. This checks arrival freshness only. DBT and offset-free DPT assume a transducer at the surface. Use these inputs only when that installation assumption holds. Positive DPT offsets add the transducer-to-surface distance. Negative offsets produce a refusal. The node gets one `sea_surface` level with `depth_m`, `level_qc="good"` and an empty measurement list. This QC records parser acceptance. The depth measurement time is unknown.
- **ROS** accepts standard topic defaults `/gps/fix`, `/fix`, `/odom`, `/imu` and `/imu/data`. Custom live topics use `TOPIC=TYPE`. Custom replay topics carry a top-level `type` in the publish envelope. NavSatFix sigma is the square root of the larger horizontal covariance diagonal when covariance is available. Negative fix status lowers confidence. Odometry accepts explicit `latitude`, `longitude` and optional `altitude` in the message, its `wgs84` object or pose position. Supplying `geo_origin` in the message or Python bridge declares ENU axes in metres at that WGS84 origin. The local linear approximation covers offsets up to 10 km and origin latitudes below 85° in magnitude. A local pose alone yields `local_frame_without_geodetic_origin`. The WebSocket reader supports fragmented UTF-8 text and interleaved control frames, with a 1 MiB message limit. [RFC 6455](https://www.rfc-editor.org/rfc/rfc6455)
- **Accounting** is cumulative per bridge instance. Each examined MAVLink frame or damaged span, NMEA line, or ROS data message increments `frames_seen`. Malformed, unsupported and unusable inputs increment `refused_frames` and a stable key in `refused_reasons`. A WebSocket framing or handshake refusal ends that connection. Metadata-only frames count as seen. Successful node replies increment `observations_ingested` or `profiles_ingested`. Rejections and uncertain delivery increment `node_errors` without automatic retry. The CLI prints JSON statistics at completion and exits with code 1 when refusals or node errors were recorded.

## Verify

```sh
cargo build -p musubi-node --locked
PYTHONPATH=python python3 -m unittest discover -s tests/bridges -v
```

The suite includes synthetic decoder, read-only transport, refusal-accounting and outbound-frame checks. Three additional tests run loopback UDP, TCP and WebSocket peers through the bridges into the actual daemon and read back the stored records. Those three require the debug binary and permission to bind loopback sockets.
