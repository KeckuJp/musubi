"""Read-only civil telemetry ingest bridges and detached sidecar emitters."""
from .binary_bus import (
    BinaryBusSidecarBridge,
    frames_to_sidecar_ndjson,
    sidecar_index_to_episode_ndjson,
)
from .common import BridgeStats
from .mavlink_udp import MavlinkUdpBridge, decode_mavlink_frame
from .nmea0183 import Nmea0183Bridge, parse_nmea_sentence
from .ros2_ws import Ros2WsBridge, parse_ros2_message
from .sidecar import (
    NAMESPACE_BY_DOMAIN,
    HydrostaticDepthConfig,
    HydrostaticDepthResult,
    SidecarBuffer,
    make_episode_annotation,
    make_observation_extension,
)
from .usbl_replay import UsblReplayEngine

__all__ = [
    "BinaryBusSidecarBridge",
    "BridgeStats",
    "HydrostaticDepthConfig",
    "HydrostaticDepthResult",
    "MavlinkUdpBridge",
    "NAMESPACE_BY_DOMAIN",
    "Nmea0183Bridge",
    "Ros2WsBridge",
    "SidecarBuffer",
    "UsblReplayEngine",
    "decode_mavlink_frame",
    "frames_to_sidecar_ndjson",
    "make_episode_annotation",
    "make_observation_extension",
    "parse_nmea_sentence",
    "parse_ros2_message",
    "sidecar_index_to_episode_ndjson",
]
