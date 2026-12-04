use crate::config::{ChannelId, ReadProfile};
use crate::flight_log::FlightLogLimits;
use crate::mavlink_header::parse_mavlink2_header;

use crate::{FieldValue, Observation, ProfileReader, ReadError, observation};

#[derive(Debug, Clone, Copy, Default)]
pub struct TlogReader;

const MAVLINK1_MAGIC: u8 = 0xFE;
const MAVLINK2_MAGIC: u8 = 0xFD;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DefiningDialect {
    Minimal,
    Standard,
    Common,
    ArduPilotMega,
}

impl DefiningDialect {
    #[must_use]
    pub const fn file(self) -> &'static str {
        match self {
            Self::Minimal => "minimal.xml",
            Self::Standard => "standard.xml",
            Self::Common => "common.xml",
            Self::ArduPilotMega => "ardupilotmega.xml",
        }
    }

    #[must_use]
    pub const fn inherited_from_common_chain(self) -> bool {
        matches!(self, Self::Minimal | Self::Standard | Self::Common)
    }

    #[must_use]
    pub const fn scope(self) -> &'static str {
        if self.inherited_from_common_chain() {
            "COMMON_INCLUDE_CHAIN_DEFINITION_INHERITED_UNCHANGED_BY_EVERY_DIALECT_THAT_INCLUDES_IT"
        } else {
            "VENDOR_DIALECT_DEFINITION_NOT_PRESENT_IN_THE_COMMON_INCLUDE_CHAIN"
        }
    }
}

pub const DIALECT_DEFINITION_PIN: &str = "mavlink/mavlink@3203f89c510337c0088244735c6a5056c52b5a28";

pub const DIALECT_UNQUALIFIED: &str =
    "UNQUALIFIED_MSGID_NOT_IN_THE_PINNED_TABLE_NO_DIALECT_CLAIMED";

/// Generated from the four XML files at `DIALECT_DEFINITION_PIN`, sorted by message ID.
/// Each row gives the defining file, CRC_EXTRA, and payload length before `<extensions/>`.
#[expect(
    clippy::match_same_arms,
    reason = "One generated row per XML message ID"
)]
const fn pinned_message(msgid: u32) -> Option<(DefiningDialect, u8, u8)> {
    use DefiningDialect::{ArduPilotMega, Common, Minimal, Standard};
    Some(match msgid {
        0 => (Minimal, 50, 9),              // HEARTBEAT
        1 => (Common, 124, 31),             // SYS_STATUS
        2 => (Common, 137, 12),             // SYSTEM_TIME
        4 => (Common, 237, 14),             // PING
        5 => (Common, 217, 28),             // CHANGE_OPERATOR_CONTROL
        6 => (Common, 104, 3),              // CHANGE_OPERATOR_CONTROL_ACK
        7 => (Common, 119, 32),             // AUTH_KEY
        8 => (Common, 117, 36),             // LINK_NODE_STATUS
        11 => (Common, 89, 6),              // SET_MODE
        20 => (Common, 214, 20),            // PARAM_REQUEST_READ
        21 => (Common, 159, 2),             // PARAM_REQUEST_LIST
        22 => (Common, 220, 25),            // PARAM_VALUE
        23 => (Common, 168, 23),            // PARAM_SET
        24 => (Common, 24, 30),             // GPS_RAW_INT
        25 => (Common, 23, 101),            // GPS_STATUS
        26 => (Common, 170, 22),            // SCALED_IMU
        27 => (Common, 144, 26),            // RAW_IMU
        28 => (Common, 67, 16),             // RAW_PRESSURE
        29 => (Common, 115, 14),            // SCALED_PRESSURE
        30 => (Common, 39, 28),             // ATTITUDE
        31 => (Common, 246, 32),            // ATTITUDE_QUATERNION
        32 => (Common, 185, 28),            // LOCAL_POSITION_NED
        33 => (Standard, 104, 28),          // GLOBAL_POSITION_INT
        34 => (Common, 237, 22),            // RC_CHANNELS_SCALED
        35 => (Common, 244, 22),            // RC_CHANNELS_RAW
        36 => (Common, 222, 21),            // SERVO_OUTPUT_RAW
        37 => (Common, 212, 6),             // MISSION_REQUEST_PARTIAL_LIST
        38 => (Common, 9, 6),               // MISSION_WRITE_PARTIAL_LIST
        39 => (Common, 254, 37),            // MISSION_ITEM
        40 => (Common, 230, 4),             // MISSION_REQUEST
        41 => (Common, 28, 4),              // MISSION_SET_CURRENT
        42 => (Common, 28, 2),              // MISSION_CURRENT
        43 => (Common, 132, 2),             // MISSION_REQUEST_LIST
        44 => (Common, 221, 4),             // MISSION_COUNT
        45 => (Common, 232, 2),             // MISSION_CLEAR_ALL
        46 => (Common, 11, 2),              // MISSION_ITEM_REACHED
        47 => (Common, 153, 3),             // MISSION_ACK
        48 => (Common, 41, 13),             // SET_GPS_GLOBAL_ORIGIN
        49 => (Common, 39, 12),             // GPS_GLOBAL_ORIGIN
        50 => (Common, 78, 37),             // PARAM_MAP_RC
        51 => (Common, 196, 4),             // MISSION_REQUEST_INT
        54 => (Common, 15, 27),             // SAFETY_SET_ALLOWED_AREA
        55 => (Common, 3, 25),              // SAFETY_ALLOWED_AREA
        61 => (Common, 167, 72),            // ATTITUDE_QUATERNION_COV
        62 => (Common, 183, 26),            // NAV_CONTROLLER_OUTPUT
        63 => (Common, 119, 181),           // GLOBAL_POSITION_INT_COV
        64 => (Common, 191, 225),           // LOCAL_POSITION_NED_COV
        65 => (Common, 118, 42),            // RC_CHANNELS
        66 => (Common, 148, 6),             // REQUEST_DATA_STREAM
        67 => (Common, 21, 4),              // DATA_STREAM
        69 => (Common, 243, 11),            // MANUAL_CONTROL
        70 => (Common, 124, 18),            // RC_CHANNELS_OVERRIDE
        73 => (Common, 38, 37),             // MISSION_ITEM_INT
        74 => (Common, 20, 20),             // VFR_HUD
        75 => (Common, 158, 35),            // COMMAND_INT
        76 => (Common, 152, 33),            // COMMAND_LONG
        77 => (Common, 143, 3),             // COMMAND_ACK
        80 => (Common, 14, 4),              // COMMAND_CANCEL
        81 => (Common, 106, 22),            // MANUAL_SETPOINT
        82 => (Common, 49, 39),             // SET_ATTITUDE_TARGET
        83 => (Common, 22, 37),             // ATTITUDE_TARGET
        84 => (Common, 143, 53),            // SET_POSITION_TARGET_LOCAL_NED
        85 => (Common, 140, 51),            // POSITION_TARGET_LOCAL_NED
        86 => (Common, 5, 53),              // SET_POSITION_TARGET_GLOBAL_INT
        87 => (Common, 150, 51),            // POSITION_TARGET_GLOBAL_INT
        89 => (Common, 231, 28),            // LOCAL_POSITION_NED_SYSTEM_GLOBAL_OFFSET
        90 => (Common, 183, 56),            // HIL_STATE
        91 => (Common, 63, 42),             // HIL_CONTROLS
        92 => (Common, 54, 33),             // HIL_RC_INPUTS_RAW
        93 => (Common, 47, 81),             // HIL_ACTUATOR_CONTROLS
        100 => (Common, 175, 26),           // OPTICAL_FLOW
        101 => (Common, 102, 32),           // GLOBAL_VISION_POSITION_ESTIMATE
        102 => (Common, 158, 32),           // VISION_POSITION_ESTIMATE
        103 => (Common, 208, 20),           // VISION_SPEED_ESTIMATE
        104 => (Common, 56, 32),            // VICON_POSITION_ESTIMATE
        105 => (Common, 93, 62),            // HIGHRES_IMU
        106 => (Common, 138, 44),           // OPTICAL_FLOW_RAD
        107 => (Common, 108, 64),           // HIL_SENSOR
        108 => (Common, 32, 84),            // SIM_STATE
        109 => (Common, 185, 9),            // RADIO_STATUS
        110 => (Common, 84, 254),           // FILE_TRANSFER_PROTOCOL
        111 => (Common, 34, 16),            // TIMESYNC
        112 => (Common, 174, 12),           // CAMERA_TRIGGER
        113 => (Common, 124, 36),           // HIL_GPS
        114 => (Common, 237, 44),           // HIL_OPTICAL_FLOW
        115 => (Common, 4, 64),             // HIL_STATE_QUATERNION
        116 => (Common, 76, 22),            // SCALED_IMU2
        117 => (Common, 128, 6),            // LOG_REQUEST_LIST
        118 => (Common, 56, 14),            // LOG_ENTRY
        119 => (Common, 116, 12),           // LOG_REQUEST_DATA
        120 => (Common, 134, 97),           // LOG_DATA
        121 => (Common, 237, 2),            // LOG_ERASE
        122 => (Common, 203, 2),            // LOG_REQUEST_END
        123 => (Common, 250, 113),          // GPS_INJECT_DATA
        124 => (Common, 87, 35),            // GPS2_RAW
        125 => (Common, 203, 6),            // POWER_STATUS
        126 => (Common, 220, 79),           // SERIAL_CONTROL
        127 => (Common, 25, 35),            // GPS_RTK
        128 => (Common, 226, 35),           // GPS2_RTK
        129 => (Common, 46, 22),            // SCALED_IMU3
        130 => (Common, 29, 13),            // DATA_TRANSMISSION_HANDSHAKE
        131 => (Common, 223, 255),          // ENCAPSULATED_DATA
        132 => (Common, 85, 14),            // DISTANCE_SENSOR
        133 => (Common, 6, 18),             // TERRAIN_REQUEST
        134 => (Common, 229, 43),           // TERRAIN_DATA
        135 => (Common, 203, 8),            // TERRAIN_CHECK
        136 => (Common, 1, 22),             // TERRAIN_REPORT
        137 => (Common, 195, 14),           // SCALED_PRESSURE2
        138 => (Common, 109, 36),           // ATT_POS_MOCAP
        139 => (Common, 168, 43),           // SET_ACTUATOR_CONTROL_TARGET
        140 => (Common, 181, 41),           // ACTUATOR_CONTROL_TARGET
        141 => (Common, 47, 32),            // ALTITUDE
        142 => (Common, 72, 243),           // RESOURCE_REQUEST
        143 => (Common, 131, 14),           // SCALED_PRESSURE3
        144 => (Common, 127, 93),           // FOLLOW_TARGET
        146 => (Common, 103, 100),          // CONTROL_SYSTEM_STATE
        147 => (Common, 154, 36),           // BATTERY_STATUS
        148 => (Standard, 178, 60),         // AUTOPILOT_VERSION
        149 => (Common, 200, 30),           // LANDING_TARGET
        150 => (ArduPilotMega, 134, 42),    // SENSOR_OFFSETS
        151 => (ArduPilotMega, 219, 8),     // SET_MAG_OFFSETS
        152 => (ArduPilotMega, 208, 4),     // MEMINFO
        153 => (ArduPilotMega, 188, 12),    // AP_ADC
        154 => (ArduPilotMega, 84, 15),     // DIGICAM_CONFIGURE
        155 => (ArduPilotMega, 22, 13),     // DIGICAM_CONTROL
        156 => (ArduPilotMega, 19, 6),      // MOUNT_CONFIGURE
        157 => (ArduPilotMega, 21, 15),     // MOUNT_CONTROL
        158 => (ArduPilotMega, 134, 14),    // MOUNT_STATUS
        160 => (ArduPilotMega, 78, 12),     // FENCE_POINT
        161 => (ArduPilotMega, 68, 3),      // FENCE_FETCH_POINT
        162 => (Common, 189, 8),            // FENCE_STATUS
        163 => (ArduPilotMega, 127, 28),    // AHRS
        164 => (ArduPilotMega, 154, 44),    // SIMSTATE
        165 => (ArduPilotMega, 21, 3),      // HWSTATUS
        166 => (ArduPilotMega, 21, 9),      // RADIO
        167 => (ArduPilotMega, 144, 22),    // LIMITS_STATUS
        168 => (ArduPilotMega, 1, 12),      // WIND
        169 => (ArduPilotMega, 234, 18),    // DATA16
        170 => (ArduPilotMega, 73, 34),     // DATA32
        171 => (ArduPilotMega, 181, 66),    // DATA64
        172 => (ArduPilotMega, 22, 98),     // DATA96
        173 => (ArduPilotMega, 83, 8),      // RANGEFINDER
        174 => (ArduPilotMega, 167, 48),    // AIRSPEED_AUTOCAL
        175 => (ArduPilotMega, 138, 19),    // RALLY_POINT
        176 => (ArduPilotMega, 234, 3),     // RALLY_FETCH_POINT
        177 => (ArduPilotMega, 240, 20),    // COMPASSMOT_STATUS
        178 => (ArduPilotMega, 47, 24),     // AHRS2
        179 => (ArduPilotMega, 189, 29),    // CAMERA_STATUS
        180 => (ArduPilotMega, 52, 45),     // CAMERA_FEEDBACK
        181 => (ArduPilotMega, 174, 4),     // BATTERY2
        182 => (ArduPilotMega, 229, 40),    // AHRS3
        183 => (ArduPilotMega, 85, 2),      // AUTOPILOT_VERSION_REQUEST
        184 => (ArduPilotMega, 159, 206),   // REMOTE_LOG_DATA_BLOCK
        185 => (ArduPilotMega, 186, 7),     // REMOTE_LOG_BLOCK_STATUS
        186 => (ArduPilotMega, 72, 29),     // LED_CONTROL
        191 => (ArduPilotMega, 92, 27),     // MAG_CAL_PROGRESS
        192 => (Common, 36, 44),            // MAG_CAL_REPORT
        193 => (ArduPilotMega, 71, 22),     // EKF_STATUS_REPORT
        194 => (ArduPilotMega, 98, 25),     // PID_TUNING
        195 => (ArduPilotMega, 120, 37),    // DEEPSTALL
        200 => (ArduPilotMega, 134, 42),    // GIMBAL_REPORT
        201 => (ArduPilotMega, 205, 14),    // GIMBAL_CONTROL
        214 => (ArduPilotMega, 69, 8),      // GIMBAL_TORQUE_CMD_REPORT
        215 => (ArduPilotMega, 101, 3),     // GOPRO_HEARTBEAT
        216 => (ArduPilotMega, 50, 3),      // GOPRO_GET_REQUEST
        217 => (ArduPilotMega, 202, 6),     // GOPRO_GET_RESPONSE
        218 => (ArduPilotMega, 17, 7),      // GOPRO_SET_REQUEST
        219 => (ArduPilotMega, 162, 2),     // GOPRO_SET_RESPONSE
        225 => (Common, 208, 65),           // EFI_STATUS
        226 => (ArduPilotMega, 207, 8),     // RPM
        230 => (Common, 163, 42),           // ESTIMATOR_STATUS
        231 => (Common, 105, 40),           // WIND_COV
        232 => (Common, 151, 63),           // GPS_INPUT
        233 => (Common, 35, 182),           // GPS_RTCM_DATA
        234 => (Common, 150, 40),           // HIGH_LATENCY
        235 => (Common, 179, 42),           // HIGH_LATENCY2
        241 => (Common, 90, 32),            // VIBRATION
        242 => (Common, 104, 52),           // HOME_POSITION
        243 => (Common, 85, 53),            // SET_HOME_POSITION
        244 => (Common, 95, 6),             // MESSAGE_INTERVAL
        245 => (Common, 130, 2),            // EXTENDED_SYS_STATE
        246 => (Common, 184, 38),           // ADSB_VEHICLE
        247 => (Common, 81, 19),            // COLLISION
        248 => (Common, 8, 254),            // V2_EXTENSION
        249 => (Common, 204, 36),           // MEMORY_VECT
        250 => (Common, 49, 30),            // DEBUG_VECT
        251 => (Common, 170, 18),           // NAMED_VALUE_FLOAT
        252 => (Common, 44, 18),            // NAMED_VALUE_INT
        253 => (Common, 83, 51),            // STATUSTEXT
        254 => (Common, 46, 9),             // DEBUG
        256 => (Common, 71, 42),            // SETUP_SIGNING
        257 => (Common, 131, 9),            // BUTTON_CHANGE
        258 => (Common, 187, 32),           // PLAY_TUNE
        259 => (Common, 92, 235),           // CAMERA_INFORMATION
        260 => (Common, 146, 5),            // CAMERA_SETTINGS
        261 => (Common, 179, 27),           // STORAGE_INFORMATION
        262 => (Common, 12, 18),            // CAMERA_CAPTURE_STATUS
        263 => (Common, 133, 255),          // CAMERA_IMAGE_CAPTURED
        264 => (Common, 49, 28),            // FLIGHT_INFORMATION
        265 => (Common, 26, 16),            // MOUNT_ORIENTATION
        266 => (Common, 193, 255),          // LOGGING_DATA
        267 => (Common, 35, 255),           // LOGGING_DATA_ACKED
        268 => (Common, 14, 4),             // LOGGING_ACK
        269 => (Common, 109, 213),          // VIDEO_STREAM_INFORMATION
        270 => (Common, 59, 19),            // VIDEO_STREAM_STATUS
        271 => (Common, 22, 52),            // CAMERA_FOV_STATUS
        275 => (Common, 126, 31),           // CAMERA_TRACKING_IMAGE_STATUS
        276 => (Common, 18, 49),            // CAMERA_TRACKING_GEO_STATUS
        277 => (Common, 62, 30),            // CAMERA_THERMAL_RANGE
        280 => (Common, 70, 33),            // GIMBAL_MANAGER_INFORMATION
        281 => (Common, 48, 13),            // GIMBAL_MANAGER_STATUS
        282 => (Common, 123, 35),           // GIMBAL_MANAGER_SET_ATTITUDE
        283 => (Common, 74, 144),           // GIMBAL_DEVICE_INFORMATION
        284 => (Common, 99, 32),            // GIMBAL_DEVICE_SET_ATTITUDE
        285 => (Common, 137, 40),           // GIMBAL_DEVICE_ATTITUDE_STATUS
        286 => (Common, 210, 53),           // AUTOPILOT_STATE_FOR_GIMBAL_DEVICE
        287 => (Common, 1, 23),             // GIMBAL_MANAGER_SET_PITCHYAW
        288 => (Common, 20, 23),            // GIMBAL_MANAGER_SET_MANUAL_CONTROL
        290 => (Common, 251, 46),           // ESC_INFO
        291 => (Common, 10, 57),            // ESC_STATUS
        295 => (Common, 234, 12),           // AIRSPEED
        296 => (Common, 158, 41),           // GLOBAL_POSITION_SENSOR
        299 => (Common, 19, 96),            // WIFI_CONFIG_AP
        300 => (Common, 217, 22),           // PROTOCOL_VERSION
        301 => (Common, 243, 58),           // AIS_VESSEL
        310 => (Common, 28, 17),            // UAVCAN_NODE_STATUS
        311 => (Common, 95, 116),           // UAVCAN_NODE_INFO
        320 => (Common, 243, 20),           // PARAM_EXT_REQUEST_READ
        321 => (Common, 88, 2),             // PARAM_EXT_REQUEST_LIST
        322 => (Common, 243, 149),          // PARAM_EXT_VALUE
        323 => (Common, 78, 147),           // PARAM_EXT_SET
        324 => (Common, 132, 146),          // PARAM_EXT_ACK
        330 => (Common, 23, 158),           // OBSTACLE_DISTANCE
        331 => (Common, 91, 230),           // ODOMETRY
        332 => (Common, 236, 239),          // TRAJECTORY_REPRESENTATION_WAYPOINTS
        333 => (Common, 231, 109),          // TRAJECTORY_REPRESENTATION_BEZIER
        334 => (Common, 72, 10),            // CELLULAR_STATUS
        335 => (Common, 225, 24),           // ISBD_LINK_STATUS
        336 => (Common, 245, 84),           // CELLULAR_CONFIG
        339 => (Common, 199, 5),            // RAW_RPM
        340 => (Common, 99, 70),            // UTM_GLOBAL_POSITION
        345 => (Common, 209, 21),           // PARAM_ERROR
        350 => (Common, 232, 20),           // DEBUG_FLOAT_ARRAY
        360 => (Common, 11, 25),            // ORBIT_EXECUTION_STATUS
        361 => (Common, 93, 33),            // FIGURE_EIGHT_EXECUTION_STATUS
        370 => (Common, 75, 87),            // SMART_BATTERY_INFO
        371 => (Common, 10, 26),            // FUEL_STATUS
        372 => (Common, 26, 140),           // BATTERY_INFO
        373 => (Common, 117, 42),           // GENERATOR_STATUS
        375 => (Common, 251, 140),          // ACTUATOR_OUTPUT_STATUS
        376 => (Common, 199, 8),            // RELAY_STATUS
        380 => (Common, 232, 20),           // TIME_ESTIMATE_TO_TARGET
        385 => (Common, 147, 133),          // TUNNEL
        386 => (Common, 132, 16),           // CAN_FRAME
        387 => (Common, 4, 72),             // CANFD_FRAME
        388 => (Common, 8, 37),             // CAN_FILTER_MODIFY
        390 => (Common, 156, 238),          // ONBOARD_COMPUTER_STATUS
        395 => (Common, 0, 212),            // COMPONENT_INFORMATION
        396 => (Common, 50, 160),           // COMPONENT_INFORMATION_BASIC
        397 => (Common, 182, 108),          // COMPONENT_METADATA
        400 => (Common, 110, 254),          // PLAY_TUNE_V2
        401 => (Common, 183, 6),            // SUPPORTED_TUNES
        410 => (Common, 160, 53),           // EVENT
        411 => (Common, 106, 3),            // CURRENT_EVENT_SEQUENCE
        412 => (Common, 33, 6),             // REQUEST_EVENT
        413 => (Common, 77, 7),             // RESPONSE_EVENT_ERROR
        435 => (Common, 134, 46),           // AVAILABLE_MODES
        436 => (Common, 193, 9),            // CURRENT_MODE
        437 => (Common, 30, 1),             // AVAILABLE_MODES_MONITOR
        440 => (Common, 66, 35),            // ILLUMINATOR_STATUS
        9000 => (Common, 113, 137),         // WHEEL_DISTANCE
        9005 => (Common, 117, 34),          // WINCH_STATUS
        11000 => (ArduPilotMega, 134, 51),  // DEVICE_OP_READ
        11001 => (ArduPilotMega, 15, 135),  // DEVICE_OP_READ_REPLY
        11002 => (ArduPilotMega, 234, 179), // DEVICE_OP_WRITE
        11003 => (ArduPilotMega, 64, 5),    // DEVICE_OP_WRITE_REPLY
        11004 => (ArduPilotMega, 11, 232),  // SECURE_COMMAND
        11005 => (ArduPilotMega, 93, 230),  // SECURE_COMMAND_REPLY
        11010 => (ArduPilotMega, 46, 49),   // ADAP_TUNING
        11011 => (ArduPilotMega, 106, 44),  // VISION_POSITION_DELTA
        11020 => (ArduPilotMega, 205, 16),  // AOA_SSA
        11030 => (ArduPilotMega, 144, 44),  // ESC_TELEMETRY_1_TO_4
        11031 => (ArduPilotMega, 133, 44),  // ESC_TELEMETRY_5_TO_8
        11032 => (ArduPilotMega, 85, 44),   // ESC_TELEMETRY_9_TO_12
        11033 => (ArduPilotMega, 195, 37),  // OSD_PARAM_CONFIG
        11034 => (ArduPilotMega, 79, 5),    // OSD_PARAM_CONFIG_REPLY
        11035 => (ArduPilotMega, 128, 8),   // OSD_PARAM_SHOW_CONFIG
        11036 => (ArduPilotMega, 177, 34),  // OSD_PARAM_SHOW_CONFIG_REPLY
        11037 => (ArduPilotMega, 130, 28),  // OBSTACLE_DISTANCE_3D
        11038 => (ArduPilotMega, 47, 38),   // WATER_DEPTH
        11039 => (ArduPilotMega, 142, 9),   // MCU_STATUS
        11040 => (ArduPilotMega, 132, 44),  // ESC_TELEMETRY_13_TO_16
        11041 => (ArduPilotMega, 208, 44),  // ESC_TELEMETRY_17_TO_20
        11042 => (ArduPilotMega, 201, 44),  // ESC_TELEMETRY_21_TO_24
        11043 => (ArduPilotMega, 193, 44),  // ESC_TELEMETRY_25_TO_28
        11044 => (ArduPilotMega, 189, 44),  // ESC_TELEMETRY_29_TO_32
        11060 => (ArduPilotMega, 162, 78),  // NAMED_VALUE_STRING
        12900 => (Common, 114, 44),         // OPEN_DRONE_ID_BASIC_ID
        12901 => (Common, 254, 59),         // OPEN_DRONE_ID_LOCATION
        12902 => (Common, 140, 53),         // OPEN_DRONE_ID_AUTHENTICATION
        12903 => (Common, 249, 46),         // OPEN_DRONE_ID_SELF_ID
        12904 => (Common, 77, 54),          // OPEN_DRONE_ID_SYSTEM
        12905 => (Common, 49, 43),          // OPEN_DRONE_ID_OPERATOR_ID
        12915 => (Common, 94, 249),         // OPEN_DRONE_ID_MESSAGE_PACK
        12918 => (Common, 139, 51),         // OPEN_DRONE_ID_ARM_STATUS
        12919 => (Common, 7, 18),           // OPEN_DRONE_ID_SYSTEM_UPDATE
        12920 => (Common, 20, 5),           // HYGROMETER_SENSOR
        _ => return None,
    })
}

/// The pinned XML file that defines this message.
#[must_use]
pub const fn defining_dialect(msgid: u32) -> Option<DefiningDialect> {
    match pinned_message(msgid) {
        Some((dialect, _, _)) => Some(dialect),
        None => None,
    }
}

/// MAVLink CRC_EXTRA computed from the pinned message's wire-ordered base fields.
#[must_use]
pub const fn crc_extra(msgid: u32) -> Option<u8> {
    match pinned_message(msgid) {
        Some((_, extra, _)) => Some(extra),
        None => None,
    }
}

fn mavlink1_length(msgid: u32) -> Option<usize> {
    match pinned_message(msgid) {
        Some((_, _, length)) if u8::try_from(msgid).is_ok() => Some(usize::from(length)),
        _ => None,
    }
}

fn crc_x25(bytes: &[u8], init: u16) -> u16 {
    let mut crc = init;
    for &b in bytes {
        let mut tmp = b ^ (crc & 0xFF) as u8;
        tmp ^= tmp << 4;
        crc = (crc >> 8) ^ (u16::from(tmp) << 8) ^ (u16::from(tmp) << 3) ^ (u16::from(tmp) >> 4);
    }
    crc
}

fn bytes_at<const N: usize>(payload: &[u8], off: usize) -> [u8; N] {
    let mut b = [0u8; N];
    for (i, slot) in b.iter_mut().enumerate() {
        *slot = payload.get(off + i).copied().unwrap_or(0);
    }
    b
}
fn u8_at(p: &[u8], off: usize) -> i64 {
    i64::from(bytes_at::<1>(p, off)[0])
}
fn i8_at(p: &[u8], off: usize) -> i64 {
    i64::from(bytes_at::<1>(p, off)[0] as i8)
}
fn u16_at(p: &[u8], off: usize) -> i64 {
    i64::from(u16::from_le_bytes(bytes_at::<2>(p, off)))
}
fn i16_at(p: &[u8], off: usize) -> i64 {
    i64::from(i16::from_le_bytes(bytes_at::<2>(p, off)))
}
fn u32_at(p: &[u8], off: usize) -> i64 {
    i64::from(u32::from_le_bytes(bytes_at::<4>(p, off)))
}
fn i32_at(p: &[u8], off: usize) -> i64 {
    i64::from(i32::from_le_bytes(bytes_at::<4>(p, off)))
}
fn u64_at(p: &[u8], off: usize) -> u64 {
    u64::from_le_bytes(bytes_at::<8>(p, off))
}
fn f32_at(p: &[u8], off: usize) -> f64 {
    f64::from(f32::from_le_bytes(bytes_at::<4>(p, off)))
}

struct Decoded {
    channel: ChannelId,
    fields: Vec<(String, FieldValue)>,
    stale: bool,
    t_boot_us: Option<u64>,
    anchor_unix_us: Option<i64>,
}

fn reported_sensor_status(p: &[u8], wire_v2: bool) -> Vec<(String, FieldValue)> {
    const BASE: &[&str] = &[
        "gyro3d",
        "accel3d",
        "mag3d",
        "absolute_pressure",
        "differential_pressure",
        "gps",
        "optical_flow",
        "vision_position",
        "laser_position",
        "external_ground_truth",
        "angular_rate_control",
        "attitude_stabilization",
        "yaw_position",
        "altitude_control",
        "xy_position_control",
        "motor_outputs",
        "rc_receiver",
        "gyro3d_2",
        "accel3d_2",
        "mag3d_2",
        "geofence",
        "ahrs",
        "terrain",
        "reverse_motor",
        "logging",
        "battery",
        "proximity",
        "satcom",
        "prearm_check",
        "obstacle_avoidance",
        "propulsion",
    ];
    const EXTENDED: &[&str] = &[
        "recovery_system",
        "leak",
        "gyro3d_3",
        "accel3d_3",
        "gyro3d_4",
        "accel3d_4",
        "mag3d_3",
        "mag3d_4",
    ];
    let declared = u32_at(p, 0) & (1_i64 << 31) != 0;
    let available = declared && wire_v2;
    let mut output = vec![
        (
            "SYS_STATUS.extended_declared_reported".into(),
            FieldValue::I64(i64::from(declared)),
        ),
        (
            "SYS_STATUS.extended_interpretation".into(),
            FieldValue::Text(
                if available {
                    "DECLARED_MAVLINK2"
                } else {
                    "NOT_DECLARED_OR_MAVLINK1"
                }
                .into(),
            ),
        ),
        (
            "SYS_STATUS.mainloop_load_fraction_reported".into(),
            FieldValue::F64(u16_at(p, 12) as f64 / 1000.),
        ),
    ];
    for (index, state) in ["present", "enabled", "healthy"].iter().enumerate() {
        let mask = u32_at(p, index * 4);
        for (bit, name) in BASE.iter().enumerate() {
            output.push((
                format!("SYS_STATUS.{name}.{state}_reported"),
                FieldValue::I64(i64::from(mask & (1_i64 << bit) != 0)),
            ));
        }
        let extended = u32_at(p, 31 + index * 4);
        output.push((
            format!("SYS_STATUS.{state}_extended_raw"),
            if wire_v2 {
                FieldValue::I64(extended)
            } else {
                FieldValue::Blank
            },
        ));
        output.push((
            format!("SYS_STATUS.{state}_extended_unknown_bits"),
            if available {
                FieldValue::I64(extended & !255)
            } else {
                FieldValue::Blank
            },
        ));
        for (bit, name) in EXTENDED.iter().enumerate() {
            output.push((
                format!("SYS_STATUS.{name}.{state}_reported"),
                if available {
                    FieldValue::I64(i64::from(extended & (1_i64 << bit) != 0))
                } else {
                    FieldValue::Blank
                },
            ));
        }
    }
    output
}

fn decode(msgid: u32, p: &[u8]) -> Decoded {
    let f = |k: &str, v: i64| (k.to_string(), FieldValue::I64(v));
    let ff = |k: &str, v: f64| (k.to_string(), FieldValue::F64(v));
    let value = |name: &str, raw: i64, missing: i64, scale: f64| {
        (
            name.to_owned(),
            if raw == missing {
                FieldValue::Blank
            } else {
                FieldValue::F64(raw as f64 * scale)
            },
        )
    };
    let mut d = Decoded {
        channel: ChannelId::Tlog,
        fields: Vec::new(),
        stale: false,
        t_boot_us: None,
        anchor_unix_us: None,
    };
    match msgid {
        270 => {
            d.channel = ChannelId::Event;
            let flags = u16_at(p, 8);
            let stream = u8_at(p, 18);
            let camera = u8_at(p, 19);
            d.fields = vec![
                ff("video_stream_framerate_hz_reported", f32_at(p, 0)),
                f("video_stream_bitrate_bits_s_reported", u32_at(p, 4)),
                f("video_stream_flags_raw", flags),
                f("video_stream_unknown_flag_bits", flags & !7),
                f("video_stream_running_reported", i64::from(flags & 1 != 0)),
                f("video_stream_thermal_reported", i64::from(flags & 2 != 0)),
                f(
                    "video_stream_thermal_range_capable_reported",
                    i64::from(flags & 4 != 0),
                ),
                f("video_stream_width_pixels_reported", u16_at(p, 10)),
                f("video_stream_height_pixels_reported", u16_at(p, 12)),
                f(
                    "video_stream_rotation_clockwise_deg_reported",
                    u16_at(p, 14),
                ),
                f("video_stream_hfov_deg_reported", u16_at(p, 16)),
                f("video_stream_id_raw", stream),
                f("video_stream_camera_id_raw", camera),
                (
                    "video_stream_id_basis".into(),
                    FieldValue::Text(
                        if stream == 0 {
                            "UNQUALIFIED_ZERO"
                        } else {
                            "REPORTED_STREAM_INDEX"
                        }
                        .into(),
                    ),
                ),
                (
                    "video_stream_camera_id_basis".into(),
                    FieldValue::Text(
                        match camera {
                            0 => "SENDER_OR_UNAVAILABLE_EXTENSION",
                            1..=6 => "ATTACHED_CAMERA_REPORTED",
                            _ => "UNKNOWN_RETAINED",
                        }
                        .into(),
                    ),
                ),
            ];
        }
        262 => {
            d.channel = ChannelId::Event;
            d.t_boot_us = Some(u32_at(p, 0) as u64 * 1000);
            let image = u8_at(p, 16);
            let video = u8_at(p, 17);
            let count = i32_at(p, 18);
            let device = u8_at(p, 22);
            d.fields = vec![
                f("camera_image_status_raw", image),
                f("camera_video_status_raw", video),
                f("camera_image_count_raw", count),
                f("camera_device_id_raw", device),
                ff("camera_image_interval_s_reported", f32_at(p, 4)),
                ff("camera_available_capacity_mib_raw", f32_at(p, 12)),
            ];
            for (name, value) in [
                (
                    "camera_image_status_reported",
                    match image {
                        0 => "IDLE",
                        1 => "CAPTURING",
                        2 => "INTERVAL_IDLE",
                        3 => "INTERVAL_CAPTURING",
                        _ => "UNKNOWN",
                    },
                ),
                (
                    "camera_video_status_reported",
                    match video {
                        0 => "IDLE",
                        1 => "CAPTURING",
                        _ => "UNKNOWN",
                    },
                ),
                (
                    "camera_id_basis",
                    match device {
                        0 => "SENDER_COMPONENT_OR_EXTENSION_UNAVAILABLE",
                        1..=6 => "ATTACHED_CAMERA_REPORTED",
                        _ => "UNKNOWN",
                    },
                ),
                (
                    "camera_image_count_status",
                    match count {
                        1.. => "REPORTED",
                        0 => "ZERO_OR_EXTENSION_UNAVAILABLE",
                        _ => "UNQUALIFIED_NEGATIVE",
                    },
                ),
                (
                    "camera_recording_time_status",
                    if u32_at(p, 8) == 0 {
                        "NOT_PROVIDED"
                    } else {
                        "REPORTED"
                    },
                ),
                (
                    "camera_capacity_status",
                    if f32_at(p, 12) < 0.0 {
                        "UNQUALIFIED_NEGATIVE"
                    } else {
                        "REPORTED"
                    },
                ),
            ] {
                d.fields.push((name.into(), FieldValue::Text(value.into())));
            }
            if count > 0 {
                d.fields.push(f("camera_image_count_reported", count));
            }
            if u32_at(p, 8) > 0 {
                d.fields.push(ff(
                    "camera_recording_time_s_reported",
                    u32_at(p, 8) as f64 / 1000.,
                ));
            }
            if f32_at(p, 12) >= 0.0 {
                d.fields.push(ff(
                    "camera_available_capacity_bytes_reported",
                    f32_at(p, 12) * 1_048_576.,
                ));
            }
        }
        26 | 116 | 129 => {
            d.channel = ChannelId::Onboard;
            d.t_boot_us = Some(u32_at(p, 0) as u64 * 1000);
            d.fields.push(f(
                "imu_sensor_index_reported",
                match msgid {
                    26 => 1,
                    116 => 2,
                    _ => 3,
                },
            ));
            for (offset, quantity, scale) in [
                (4, "acceleration_m_s2", 9.80665 / 1000.0),
                (10, "angular_velocity_rad_s", 0.001),
                (16, "magnetic_field_t", 1e-7),
            ] {
                for (axis, step) in [("x", 0), ("y", 2), ("z", 4)] {
                    d.fields.push(ff(
                        &format!("scaled_imu_{quantity}_{axis}"),
                        i16_at(p, offset + step) as f64 * scale,
                    ));
                }
            }
            let temperature = i16_at(p, 22);
            d.fields.push(f("imu_temperature_cdeg_raw", temperature));
            d.fields.push((
                "imu_temperature_k".into(),
                if temperature == 0 || temperature == 1 {
                    FieldValue::Blank
                } else {
                    FieldValue::F64(temperature as f64 / 100.0 + 273.15)
                },
            ));
            d.fields.push((
                "imu_temperature_status".into(),
                FieldValue::Text(
                    match temperature {
                        0 => "NOT_AVAILABLE",
                        1 => "ZERO_OR_ONE_CENTIDEGREE",
                        _ => "REPORTED",
                    }
                    .into(),
                ),
            ));
        }
        29 | 137 | 143 => {
            d.channel = ChannelId::Onboard;
            d.t_boot_us = Some(u32_at(p, 0) as u64 * 1000);
            d.fields.push(f(
                "pressure_sensor_index_reported",
                match msgid {
                    29 => 1,
                    137 => 2,
                    _ => 3,
                },
            ));
            d.fields
                .push(ff("pressure_absolute_pa", f32_at(p, 4) * 100.0));
            d.fields
                .push(ff("pressure_differential_pa", f32_at(p, 8) * 100.0));
            d.fields.push(ff(
                "pressure_temperature_k",
                i16_at(p, 12) as f64 / 100.0 + 273.15,
            ));
            let temperature = i16_at(p, 14);
            d.fields
                .push(f("differential_temperature_cdeg_raw", temperature));
            d.fields.push((
                "differential_temperature_k".into(),
                if temperature == 0 || temperature == 1 {
                    FieldValue::Blank
                } else {
                    FieldValue::F64(temperature as f64 / 100.0 + 273.15)
                },
            ));
            d.fields.push((
                "differential_temperature_status".into(),
                FieldValue::Text(
                    match temperature {
                        0 => "NOT_AVAILABLE",
                        1 => "ZERO_OR_ONE_CENTIDEGREE",
                        _ => "REPORTED",
                    }
                    .into(),
                ),
            ));
        }
        132 => {
            d.channel = ChannelId::Onboard;
            let time = u32_at(p, 0);
            d.t_boot_us = Some(time as u64 * 1000);
            d.fields.push(f("DISTANCE_SENSOR.time_boot_ms", time));
            for (name, offset) in [
                ("min_distance_m", 4),
                ("max_distance_m", 6),
                ("reported_distance_m", 8),
            ] {
                d.fields.push(ff(
                    &format!("DISTANCE_SENSOR.{name}"),
                    u16_at(p, offset) as f64 / 100.0,
                ));
            }
            for (name, offset) in [
                ("type_code", 10),
                ("sensor_id", 11),
                ("orientation_code", 12),
                ("variance_cm2_raw", 13),
                ("signal_quality_percent_raw", 38),
            ] {
                d.fields
                    .push(f(&format!("DISTANCE_SENSOR.{name}"), u8_at(p, offset)));
            }
            let covariance = u8_at(p, 13);
            d.fields.push((
                "DISTANCE_SENSOR.variance_m2".into(),
                if covariance == 255 {
                    FieldValue::Blank
                } else {
                    FieldValue::F64(covariance as f64 / 10000.0)
                },
            ));
            for (name, offset) in [("horizontal_fov_rad", 14), ("vertical_fov_rad", 18)] {
                let value = f32_at(p, offset);
                d.fields.push((
                    format!("DISTANCE_SENSOR.{name}"),
                    if value == 0.0 {
                        FieldValue::Blank
                    } else {
                        FieldValue::F64(value)
                    },
                ));
            }
            for (index, axis) in ["w", "x", "y", "z"].iter().enumerate() {
                d.fields.push(ff(
                    &format!("DISTANCE_SENSOR.orientation_quaternion_{axis}_reported"),
                    f32_at(p, 22 + index * 4),
                ));
            }
            let quality = u8_at(p, 38);
            let state = if quality == 1 {
                "INVALID_SIGNAL"
            } else if u16_at(p, 8) < u16_at(p, 4) || u16_at(p, 8) > u16_at(p, 6) {
                "OUTSIDE_DECLARED_RANGE"
            } else {
                "WITHIN_DECLARED_RANGE_NOT_PHYSICAL_VALIDATION"
            };
            d.fields.push((
                "DISTANCE_SENSOR.range_state".into(),
                FieldValue::Text(state.into()),
            ));
            d.fields.push((
                "DISTANCE_SENSOR.signal_quality_state".into(),
                FieldValue::Text(
                    if quality == 0 {
                        "NOT_PROVIDED"
                    } else if quality == 1 {
                        "INVALID_SIGNAL"
                    } else {
                        "REPORTED_PERCENT"
                    }
                    .into(),
                ),
            ));
        }
        147 => {
            d.channel = ChannelId::Event;
            d.fields.extend([
                f("battery_id_reported", u8_at(p, 32)),
                f("battery_function_code_reported", u8_at(p, 33)),
                f("battery_type_code_reported", u8_at(p, 34)),
                f("battery_charge_state_code_reported", u8_at(p, 40)),
                f("battery_mode_code_reported", u8_at(p, 49)),
                f("battery_fault_mask_reported", u32_at(p, 50)),
                value("battery_current_a", i16_at(p, 30), -1, 0.01),
                value("battery_consumed_ah", i32_at(p, 0), -1, 0.001),
                value("battery_consumed_j", i32_at(p, 4), -1, 100.0),
                value("battery_remaining_fraction", i8_at(p, 35), -1, 0.01),
                value("battery_time_remaining_s", i32_at(p, 36), 0, 1.0),
            ]);
            let temperature = i16_at(p, 8);
            d.fields.push((
                "battery_temperature_k".into(),
                if temperature == 32767 {
                    FieldValue::Blank
                } else {
                    FieldValue::F64(temperature as f64 * 0.01 + 273.15)
                },
            ));
            d.fields.push((
                "battery_current_sign_basis".into(),
                FieldValue::Text("SOURCE_REPORTED_SIGN_NOT_INFERRED".into()),
            ));
            d.fields.push((
                "battery_fault_mask_applicability".into(),
                FieldValue::Text(
                    if matches!(u8_at(p, 40), 5 | 6) {
                        "FAILED_OR_UNHEALTHY_REPORTED"
                    } else {
                        "NOT_INTERPRETED_FOR_THIS_CHARGE_STATE"
                    }
                    .into(),
                ),
            ));
            for index in 0..14 {
                let raw = u16_at(
                    p,
                    if index < 10 {
                        10 + index * 2
                    } else {
                        41 + (index - 10) * 2
                    },
                );
                let (missing, status) = if index < 10 {
                    (
                        raw == 65535,
                        if raw == 65535 {
                            "ABSENT_SLOT"
                        } else {
                            "CELL_OR_AGGREGATE_SEGMENT"
                        },
                    )
                } else {
                    (
                        raw <= 1,
                        match raw {
                            0 => "NOT_SUPPORTED_OR_ABSENT",
                            1 => "ZERO_OR_ONE_MV_AMBIGUOUS",
                            _ => "REPORTED_EXTENSION_SLOT",
                        },
                    )
                };
                d.fields.push((
                    format!("battery_voltage_slot_v_{}", index + 1),
                    if missing {
                        FieldValue::Blank
                    } else {
                        FieldValue::F64(raw as f64 * 0.001)
                    },
                ));
                d.fields.push((
                    format!("battery_voltage_slot_status_{}", index + 1),
                    FieldValue::Text(status.into()),
                ));
            }
        }
        148 => {
            let version = u32_at(p, 16);
            let release = version & 255;
            let channel = match release {
                0..=63 => "DEV",
                64..=127 => "ALPHA",
                128..=191 => "BETA",
                192..=254 => "RC",
                _ => "OFFICIAL",
            };
            for (name, value) in [
                ("flight_sw_version", version),
                ("major", version >> 24),
                ("minor", (version >> 16) & 255),
                ("patch", (version >> 8) & 255),
                ("release_type_code", release),
                ("middleware_sw_version", u32_at(p, 20)),
                ("os_sw_version", u32_at(p, 24)),
                ("board_version", u32_at(p, 28)),
                ("vendor_id", u16_at(p, 32)),
                ("product_id", u16_at(p, 34)),
            ] {
                d.fields
                    .push(f(&format!("AUTOPILOT_VERSION.{name}"), value));
            }
            let uid2 = bytes_at::<18>(p, 60);
            let uid_kind = if uid2.iter().any(|&b| b != 0) {
                "UID2"
            } else if u64_at(p, 8) != 0 {
                "UID"
            } else {
                "NOT_PROVIDED"
            };
            for (name, value) in [
                ("release_channel_reported", channel.to_string()),
                ("uid_preference_reported", uid_kind.to_string()),
                ("identity_basis", "SELF_REPORTED_NOT_AUTHENTICATED".into()),
                ("capabilities_hex", format!("{:016x}", u64_at(p, 0))),
                ("uid_hex", format!("{:016x}", u64_at(p, 8))),
                (
                    "uid2_hex",
                    uid2.iter().map(|b| format!("{b:02x}")).collect(),
                ),
            ] {
                d.fields
                    .push((format!("AUTOPILOT_VERSION.{name}"), FieldValue::Text(value)));
            }
            for (name, offset) in [("flight", 36), ("middleware", 44), ("os", 52)] {
                d.fields.push((
                    format!("AUTOPILOT_VERSION.{name}_custom_bytes_hex"),
                    FieldValue::Text(
                        bytes_at::<8>(p, offset)
                            .iter()
                            .map(|b| format!("{b:02x}"))
                            .collect(),
                    ),
                ));
            }
        }
        30 | 32 => {
            let (prefix, names, frame) = if msgid == 30 {
                (
                    "ATTITUDE",
                    [
                        "roll_rad",
                        "pitch_rad",
                        "yaw_rad",
                        "rollspeed_rad_s",
                        "pitchspeed_rad_s",
                        "yawspeed_rad_s",
                    ],
                    "AERONAUTICAL_Z_DOWN_Y_RIGHT_X_FRONT_INTRINSIC_ZYX",
                )
            } else {
                (
                    "LOCAL_POSITION_NED",
                    [
                        "north_m",
                        "east_m",
                        "down_m",
                        "north_velocity_m_s",
                        "east_velocity_m_s",
                        "down_velocity_m_s",
                    ],
                    "LOCAL_NED_ORIGIN_UNSPECIFIED",
                )
            };
            d.t_boot_us = Some(u32_at(p, 0) as u64 * 1000);
            d.fields
                .push(f(&format!("{prefix}.time_boot_ms"), u32_at(p, 0)));
            for (index, name) in names.iter().enumerate() {
                d.fields
                    .push(ff(&format!("{prefix}.{name}"), f32_at(p, 4 + index * 4)));
            }
            d.fields
                .push((format!("{prefix}.frame"), FieldValue::Text(frame.into())));
        }
        0 => {
            d.channel = ChannelId::Heartbeat;
            d.fields = vec![
                f("HEARTBEAT.custom_mode", u32_at(p, 0)),
                f("HEARTBEAT.type", u8_at(p, 4)),
                f("HEARTBEAT.autopilot", u8_at(p, 5)),
                f("HEARTBEAT.base_mode", u8_at(p, 6)),
                f(
                    "HEARTBEAT.reported_armed",
                    i64::from(u8_at(p, 6) & 128 != 0),
                ),
                f("HEARTBEAT.system_status", u8_at(p, 7)),
                f("HEARTBEAT.mavlink_version", u8_at(p, 8)),
            ];
            let state = u8_at(p, 7) as usize;
            let name = [
                "UNINIT",
                "BOOT",
                "CALIBRATING",
                "STANDBY",
                "ACTIVE",
                "CRITICAL",
                "EMERGENCY",
                "POWEROFF",
                "FLIGHT_TERMINATION",
            ]
            .get(state)
            .map_or_else(|| format!("UNKNOWN_{state}"), |name| (*name).to_owned());
            d.fields
                .push(("system_state_reported".into(), FieldValue::Text(name)));
        }
        1 => {
            d.channel = ChannelId::Event;
            d.fields = vec![
                f("SYS_STATUS.onboard_control_sensors_present", u32_at(p, 0)),
                f("SYS_STATUS.onboard_control_sensors_enabled", u32_at(p, 4)),
                f("SYS_STATUS.onboard_control_sensors_health", u32_at(p, 8)),
                f("SYS_STATUS.load", u16_at(p, 12)),
                value("SYS_STATUS.voltage_battery", u16_at(p, 14), 65535, 0.001),
                value("SYS_STATUS.current_battery", i16_at(p, 16), -1, 0.01),
                f("SYS_STATUS.drop_rate_comm", u16_at(p, 18)),
                f("SYS_STATUS.errors_comm", u16_at(p, 20)),
                value("SYS_STATUS.battery_remaining", i8_at(p, 30), -1, 0.01),
            ];
            for index in 0..4 {
                d.fields.push(f(
                    &format!("SYS_STATUS.errors_count{}", index + 1),
                    u16_at(p, 22 + index * 2),
                ));
            }
            d.fields.extend([
                value("battery_voltage_v", u16_at(p, 14), 65535, 0.001),
                value("battery_current_a", i16_at(p, 16), -1, 0.01),
                value("battery_remaining_fraction", i8_at(p, 30), -1, 0.01),
                ff("communication_drop_fraction", u16_at(p, 18) as f64 / 10000.),
            ]);
        }
        42 => {
            d.channel = ChannelId::Event;
            d.fields = vec![
                f("MISSION_CURRENT.seq", u16_at(p, 0)),
                f("MISSION_CURRENT.total", u16_at(p, 2)),
                f("MISSION_CURRENT.mission_state", u8_at(p, 4)),
                f("MISSION_CURRENT.mission_mode", u8_at(p, 5)),
                f("mission_current_sequence", u16_at(p, 0)),
            ];
            let state = u8_at(p, 4) as usize;
            let name = [
                "UNKNOWN",
                "NO_MISSION",
                "NOT_STARTED",
                "ACTIVE",
                "PAUSED",
                "COMPLETE",
            ]
            .get(state)
            .map_or_else(|| format!("UNKNOWN_{state}"), |name| (*name).to_owned());
            d.fields
                .push(("mission_state_reported".into(), FieldValue::Text(name)));
            let total = u16_at(p, 2);
            d.fields.push((
                "mission_total_items".into(),
                if total == 0 || total == 65535 {
                    FieldValue::Blank
                } else {
                    FieldValue::I64(total)
                },
            ));
            d.fields.push((
                "mission_total_disposition".into(),
                FieldValue::Text(
                    match total {
                        0 => "NOT_SUPPORTED",
                        65535 => "NO_MISSION_REPORTED",
                        _ => "REPORTED_EXCLUDING_HOME",
                    }
                    .into(),
                ),
            ));
            let mode = u8_at(p, 5);
            d.fields.push((
                "mission_mode_reported".into(),
                FieldValue::Text(match mode {
                    0 => "UNKNOWN".into(),
                    1 => "MISSION_MODE_REPORTED".into(),
                    2 => "SUSPENDED_REPORTED".into(),
                    _ => format!("UNKNOWN_{mode}"),
                }),
            ));
            for (name, offset) in [
                ("mission_plan_id_reported", 6),
                ("fence_plan_id_reported", 10),
                ("rally_plan_id_reported", 14),
            ] {
                let id = u32_at(p, offset);
                d.fields.push((
                    name.into(),
                    if id == 0 {
                        FieldValue::Blank
                    } else {
                        FieldValue::I64(id)
                    },
                ));
            }
        }
        46 => {
            d.channel = ChannelId::Event;
            d.fields = vec![
                f("MISSION_ITEM_REACHED.seq", u16_at(p, 0)),
                f("mission_item_reached_sequence_reported", u16_at(p, 0)),
                (
                    "mission_reach_disposition".into(),
                    FieldValue::Text("REPORTED_NOT_PHYSICAL_VERIFICATION".into()),
                ),
            ];
        }
        2 => {
            let unix = u64_at(p, 0);
            let boot_ms = u32_at(p, 8);
            d.channel = ChannelId::Tlog;
            d.fields = vec![
                f("SYSTEM_TIME.time_unix_usec", unix as i64),
                f("SYSTEM_TIME.time_boot_ms", boot_ms),
            ];
            d.t_boot_us = Some((boot_ms as u64) * 1000);
            d.anchor_unix_us = (unix > 946_684_800_000_000).then_some(unix as i64);
        }
        24 => {
            d.channel = ChannelId::GpsEkf;
            let t = u64_at(p, 0);
            d.fields = vec![
                f("GPS_RAW_INT.time_usec", t as i64),
                f("GPS_RAW_INT.lat", i32_at(p, 8)),
                f("GPS_RAW_INT.lon", i32_at(p, 12)),
                f("GPS_RAW_INT.eph", u16_at(p, 20)),
                f("GPS_RAW_INT.vel", u16_at(p, 24)),
                f("GPS_RAW_INT.fix_type", u8_at(p, 28)),
                f("GPS_RAW_INT.satellites_visible", u8_at(p, 29)),
                (
                    "gps_fix_type_reported".into(),
                    FieldValue::Text(
                        match u8_at(p, 28) {
                            0 => "NO_GPS",
                            1 => "NO_FIX",
                            2 => "2D_FIX",
                            3 => "3D_FIX",
                            4 => "DGPS",
                            5 => "RTK_FLOAT",
                            6 => "RTK_FIXED",
                            7 => "STATIC",
                            8 => "PPP",
                            _ => "UNKNOWN_RETAINED",
                        }
                        .into(),
                    ),
                ),
                (
                    "gps_satellites_visible_reported".into(),
                    if u8_at(p, 29) == 255 {
                        FieldValue::Blank
                    } else {
                        FieldValue::I64(u8_at(p, 29))
                    },
                ),
                (
                    "gps_ground_speed_m_s_reported".into(),
                    if u16_at(p, 24) == 65535 {
                        FieldValue::Blank
                    } else {
                        FieldValue::F64(u16_at(p, 24) as f64 / 100.0)
                    },
                ),
                (
                    "gps_hdop_reported".into(),
                    if u16_at(p, 20) == 65535 {
                        FieldValue::Blank
                    } else {
                        FieldValue::F64(u16_at(p, 20) as f64 / 100.0)
                    },
                ),
            ];
            for (name, value) in [
                (
                    "gps_rtk_status_basis",
                    "REPORTED_FIX_TYPE_ONLY_CORRECTION_LINK_BASE_STATION_AND_AUTHENTICATION_ABSENT_FROM_THIS_MESSAGE_WHILE_UNCERTAINTY_EXTENSION_FIELDS_EXIST_BUT_ARE_NOT_DECODED_IN_THIS_PATH",
                ),
                (
                    "gps_channel_basis",
                    "SHARED_CHANNEL_NAME_ONLY_NOT_A_FUSED_OR_EKF_SOLUTION",
                ),
            ] {
                d.fields.push((name.into(), FieldValue::Text(value.into())));
            }
            let latitude = i32_at(p, 8) as f64 / 1e7;
            let longitude = i32_at(p, 12) as f64 / 1e7;
            let latitude_in_domain = (-90.0..=90.0).contains(&latitude);
            let longitude_in_domain = (-180.0..=180.0).contains(&longitude);
            for (name, value, in_domain) in [
                ("gps_latitude_deg_reported", latitude, latitude_in_domain),
                ("gps_longitude_deg_reported", longitude, longitude_in_domain),
            ] {
                d.fields.push((
                    name.into(),
                    if in_domain {
                        FieldValue::F64(value)
                    } else {
                        FieldValue::Blank
                    },
                ));
            }
            d.fields.push((
                "gps_coordinate_domain_disposition".into(),
                FieldValue::Text(
                    match (latitude_in_domain, longitude_in_domain) {
                        (true, true) => "WITHIN_DECLARED_DEGREE_DOMAIN",
                        (false, true) => "LATITUDE_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUE_WITHHELD",
                        (true, false) => "LONGITUDE_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUE_WITHHELD",
                        (false, false) => "BOTH_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUES_WITHHELD",
                    }
                    .into(),
                ),
            ));
            if t < 1_000_000_000_000_000 {
                d.t_boot_us = Some(t);
            }
        }
        33 => {
            d.channel = ChannelId::GpsEkf;
            d.fields = vec![
                f("GLOBAL_POSITION_INT.time_boot_ms", u32_at(p, 0)),
                f("GLOBAL_POSITION_INT.lat", i32_at(p, 4)),
                f("GLOBAL_POSITION_INT.lon", i32_at(p, 8)),
                f("GLOBAL_POSITION_INT.alt", i32_at(p, 12)),
            ];
            d.t_boot_us = Some((u32_at(p, 0) as u64) * 1000);
        }
        65 => {
            d.channel = ChannelId::Rc;
            let chancount = u8_at(p, 40);
            let rssi = u8_at(p, 41);
            d.fields = vec![
                f("RC_CHANNELS.time_boot_ms", u32_at(p, 0)),
                f("RC_CHANNELS.chan1_raw", u16_at(p, 4)),
                f("RC_CHANNELS.chan3_raw", u16_at(p, 8)),
                f("RC_CHANNELS.chancount", chancount),
                f("RC_CHANNELS.rssi", rssi),
            ];
            d.t_boot_us = Some((u32_at(p, 0) as u64) * 1000);
            d.stale = chancount == 0;
        }
        109 => {
            d.channel = ChannelId::LinkStats;
            d.fields = vec![
                f("RADIO_STATUS.rxerrors", u16_at(p, 0)),
                f("RADIO_STATUS.fixed", u16_at(p, 2)),
                f("RADIO_STATUS.rssi", u8_at(p, 4)),
                f("RADIO_STATUS.remrssi", u8_at(p, 5)),
                f("RADIO_STATUS.txbuf", u8_at(p, 6)),
                f("RADIO_STATUS.noise", u8_at(p, 7)),
                f("RADIO_STATUS.remnoise", u8_at(p, 8)),
            ];
        }
        193 => {
            d.channel = ChannelId::GpsEkf;
            d.fields = vec![
                ff("EKF_STATUS_REPORT.velocity_variance", f32_at(p, 0)),
                ff("EKF_STATUS_REPORT.pos_horiz_variance", f32_at(p, 4)),
                ff("EKF_STATUS_REPORT.compass_variance", f32_at(p, 12)),
                f("EKF_STATUS_REPORT.flags", u16_at(p, 20)),
            ];
        }
        253 => {
            let text: Vec<u8> = (1..51)
                .map(|i| bytes_at::<1>(p, i)[0])
                .take_while(|&b| b != 0)
                .collect();
            d.channel = ChannelId::Event;
            d.fields = vec![
                f("STATUSTEXT.severity", u8_at(p, 0)),
                (
                    "STATUSTEXT.text".to_string(),
                    FieldValue::Text(String::from_utf8_lossy(&text).into_owned()),
                ),
            ];
        }
        other => {
            d.fields = vec![f("msgid", i64::from(other))];
        }
    }
    if matches!(msgid, 1 | 147) {
        for (key, unit) in [
            ("battery_voltage_v", "V"),
            ("battery_current_a", "A"),
            ("battery_remaining_fraction", "1"),
            ("battery_temperature_k", "K"),
            ("SYS_STATUS.voltage_battery", "V"),
            ("SYS_STATUS.current_battery", "A"),
            ("SYS_STATUS.battery_remaining", "1"),
        ] {
            if let Some((_, v)) = d.fields.iter().find(|(k, _)| k == key) {
                let valid = v.as_f64().is_some();
                crate::flight_log::describe_measurement(&mut d.fields, key, unit, valid);
            }
        }
    }

    d
}

/// A malformed but framed record that was excluded from the observations.
#[derive(Debug, PartialEq, Eq)]
pub struct RejectedFrame {
    pub offset: usize,
    pub bytes: usize,
    pub msgid: u32,
    pub reason: &'static str,
}

#[derive(Debug, Default)]
pub struct ReadReport {
    pub observations: Vec<Observation>,
    pub rejected_frames: Vec<RejectedFrame>,
    pub truncated_tail: Option<crate::flight_log::TruncatedTail>,
}

impl ProfileReader for TlogReader {
    fn format_id(&self) -> &'static str {
        "mavlink_tlog"
    }
    fn read(&self, profile: &ReadProfile, bytes: &[u8]) -> Result<Vec<Observation>, ReadError> {
        self.read_internal(profile, bytes, false, None, FlightLogLimits::default())
    }
}
impl TlogReader {
    /// Preserve valid records across a framed CRC failure or nonfinite motion sample.
    /// Full validation remains available via the strict ProfileReader entry point.
    pub fn read_report(
        &self,
        profile: &ReadProfile,
        bytes: &[u8],
    ) -> Result<ReadReport, ReadError> {
        self.read_report_with_limits(profile, bytes, FlightLogLimits::default())
    }

    pub fn read_report_with_limits(
        &self,
        profile: &ReadProfile,
        bytes: &[u8],
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        let mut report = ReadReport::default();
        report.observations =
            self.read_internal(profile, bytes, true, Some(&mut report), limits)?;
        Ok(report)
    }

    fn read_internal(
        &self,
        profile: &ReadProfile,
        bytes: &[u8],
        reported_rc_channels: bool,
        mut recovery: Option<&mut ReadReport>,
        limits: FlightLogLimits,
    ) -> Result<Vec<Observation>, ReadError> {
        let mavproxy = profile.fields.time == "mavproxy_recorded_us";
        let recorded = profile.fields.time == "host_recorded_us" || mavproxy;
        if profile.format != self.format_id()
            || profile.default_clock_basis
                != if recorded {
                    crate::ClockBasis::Unknown
                } else {
                    crate::ClockBasis::HostReceived
                }
        {
            return Err(ReadError::Profile(
                "TLOG requires host_received, or explicit recorded clock with unknown basis".into(),
            ));
        }
        let mut out = Vec::new();
        limits.check_file(bytes.len(), "TLOG")?;
        let mut field_bytes = 0;
        let mut count = 0;
        let mut off = 0usize;
        let mut sequences = std::collections::BTreeMap::<(u8, u8, u8), (u8, usize)>::new();
        let selected = profile.declared_sender;
        let mut unselected_records = 0usize;
        while off < bytes.len() {
            let rest = &bytes[off..];
            if rest.len() < 8 + 6 || (rest[8] == MAVLINK2_MAGIC && rest.len() < 18) {
                if let Some(report) = recovery.as_mut() {
                    report.truncated_tail = Some(crate::flight_log::TruncatedTail {
                        offset: off,
                        trailing_bytes: rest.len(),
                        record_type: None,
                    });
                    break;
                }
                return Err(ReadError::Malformed {
                    offset: off,
                    what: "truncated tlog record".into(),
                });
            }
            let recorded_word = u64::from_be_bytes(bytes_at::<8>(rest, 0));
            let host_us = if mavproxy {
                recorded_word & !3
            } else {
                recorded_word
            };
            let fr = &rest[8..];
            let (hdr_len, payload_len, msgid, signed) = match fr[0] {
                MAVLINK2_MAGIC => {
                    let h = parse_mavlink2_header(fr).map_err(|e| ReadError::Malformed {
                        offset: off + 8,
                        what: format!("{e:?}"),
                    })?;
                    if h.incompat_flags & !1 != 0 {
                        return Err(ReadError::Malformed {
                            offset: off + 8,
                            what: "unsupported MAVLink incompatibility flag".into(),
                        });
                    }
                    (
                        10usize,
                        usize::from(h.len),
                        h.msgid,
                        h.incompat_flags & 0x01 != 0,
                    )
                }
                MAVLINK1_MAGIC => (6usize, usize::from(fr[1]), u32::from(fr[5]), false),
                other => {
                    return Err(ReadError::Malformed {
                        offset: off + 8,
                        what: format!("unexpected STX 0x{other:02X}"),
                    });
                }
            };
            let total = hdr_len + payload_len + 2 + if signed { 13 } else { 0 };
            if fr.len() < total {
                if let Some(report) = recovery.as_mut() {
                    report.truncated_tail = Some(crate::flight_log::TruncatedTail {
                        offset: off,
                        trailing_bytes: rest.len(),
                        record_type: None,
                    });
                    break;
                }
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "frame exceeds file".into(),
                });
            }
            limits.check_record(count, off, msgid)?;
            count += 1;
            if fr[0] == MAVLINK1_MAGIC
                && mavlink1_length(msgid).is_some_and(|length| length != payload_len)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "MAVLink1 payload has wrong fixed length".into(),
                });
            }
            if let Some(extra) = crc_extra(msgid) {
                let crc = crc_x25(&fr[1..hdr_len + payload_len], 0xFFFF);
                let crc = crc_x25(&[extra], crc);
                let got =
                    u16::from_le_bytes([fr[hdr_len + payload_len], fr[hdr_len + payload_len + 1]]);
                if crc != got {
                    if let Some(report) = recovery.as_mut() {
                        report.rejected_frames.push(RejectedFrame {
                            offset: off,
                            bytes: 8 + total,
                            msgid,
                            reason: "CRC mismatch",
                        });
                        sequences.clear();
                        off += 8 + total;
                        continue;
                    }

                    return Err(ReadError::Malformed {
                        offset: off + 8,
                        what: format!(
                            "CRC mismatch on msgid {msgid}: expected {crc:#06x}, got {got:#06x}"
                        ),
                    });
                }
            }
            let payload = &fr[hdr_len..hdr_len + payload_len];
            if msgid == 270
                && (payload_len > 20 || !f32_at(payload, 0).is_finite() || f32_at(payload, 0) < 0.0)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid video stream status length or framerate".into(),
                });
            }
            if msgid == 262
                && (payload_len > 23
                    || !f32_at(payload, 4).is_finite()
                    || !f32_at(payload, 12).is_finite()
                    || f32_at(payload, 4) < 0.0)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid camera report length or quantity".into(),
                });
            }
            if matches!(msgid, 26 | 116 | 129) && (payload_len > 24 || i16_at(payload, 22) < -27315)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid scaled IMU temperature or length".into(),
                });
            }
            if matches!(msgid, 29 | 137 | 143)
                && (payload_len > 16
                    || !f32_at(payload, 4).is_finite()
                    || !f32_at(payload, 8).is_finite()
                    || f32_at(payload, 4) < 0.0
                    || i16_at(payload, 12) < -27315
                    || i16_at(payload, 14) < -27315)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid pressure report quantity or length".into(),
                });
            }
            if (msgid == 42 && payload_len > 18) || (msgid == 46 && payload_len > 2) {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "overlong mission report payload".into(),
                });
            }
            if msgid == 132
                && (payload_len > 39
                    || u16_at(payload, 4) > u16_at(payload, 6)
                    || u8_at(payload, 38) > 100
                    || (0..6).any(|index| !f32_at(payload, 14 + index * 4).is_finite())
                    || f32_at(payload, 14) < 0.0
                    || f32_at(payload, 18) < 0.0)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid DISTANCE_SENSOR length/range/quality/quantity".into(),
                });
            }
            if msgid == 148 && payload_len > 78 {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "overlong AUTOPILOT_VERSION payload".into(),
                });
            }
            if msgid == 147
                && (payload_len > 54
                    || i32_at(payload, 0) < -1
                    || i32_at(payload, 4) < -1
                    || i32_at(payload, 36) < 0
                    || i16_at(payload, 8) < -27315
                    || !(-1..=100).contains(&i8_at(payload, 35)))
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid BATTERY_STATUS range or length".into(),
                });
            }
            if matches!(msgid, 30 | 32)
                && (payload_len > 28
                    || (0..6).any(|index| !f32_at(payload, 4 + index * 4).is_finite()))
            {
                if let Some(report) = recovery.as_mut() {
                    report.rejected_frames.push(RejectedFrame {
                        offset: off,
                        bytes: 8 + total,
                        msgid,
                        reason: "invalid motion length or nonfinite quantity",
                    });
                    sequences.clear();
                    off += 8 + total;
                    continue;
                }
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid motion payload length or nonfinite quantity".into(),
                });
            }
            if msgid == 1
                && (payload_len > 43
                    || u16_at(payload, 12) > 1000
                    || !(-1..=100).contains(&i8_at(payload, 30))
                    || u16_at(payload, 18) > 10000)
            {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "invalid SYS_STATUS percent range".into(),
                });
            }
            if matches!(msgid, 2 | 24) && u64_at(payload, 0) > i64::MAX as u64 {
                return Err(ReadError::Malformed {
                    offset: off + 8,
                    what: "source microseconds exceed common signed clock range".into(),
                });
            }
            let mut d = decode(msgid, payload);
            if msgid == 65 && reported_rc_channels {
                let count = u8_at(payload, 40);
                for channel in 1..=18 {
                    let raw = u16_at(payload, 4 + (channel - 1) * 2);
                    let basis = if raw == i64::from(u16::MAX) {
                        "UNUSED_UINT16_MAX"
                    } else if count == 0 {
                        "VALUE_PRESENT_BUT_NO_CHANNELS_REPORTED"
                    } else {
                        "REPORTED_DURATION_US_NOT_OPERATOR_INTENT"
                    };
                    d.fields.push((
                        format!("RC_CHANNELS.channel{channel}_raw"),
                        FieldValue::I64(raw),
                    ));
                    d.fields.push((
                        format!("RC_CHANNELS.channel{channel}_basis"),
                        FieldValue::Text(basis.into()),
                    ));
                    if raw != i64::from(u16::MAX) && count != 0 {
                        d.fields.push((
                            format!("RC_CHANNELS.channel{channel}_duration_us"),
                            FieldValue::I64(raw),
                        ));
                    }
                }
                d.fields.push((
                    "RC_CHANNELS.count_basis".into(),
                    FieldValue::Text(
                        if count > 18 {
                            "MORE_CHANNELS_REPORTED_THAN_THIS_MESSAGE_CARRIES"
                        } else if count == 0 {
                            "NO_CHANNELS_AVAILABLE_REPORTED"
                        } else {
                            "REPORTED_CHANNEL_COUNT"
                        }
                        .into(),
                    ),
                ));
                d.fields.push((
                    "RC_CHANNELS.rssi_basis".into(),
                    FieldValue::Text(
                        if u8_at(payload, 41) == i64::from(u8::MAX) {
                            "UNAVAILABLE_UINT8_MAX"
                        } else {
                            "DEVICE_DEPENDENT_RAW_SCALE"
                        }
                        .into(),
                    ),
                ));
            }
            if msgid == 1 {
                d.fields
                    .extend(reported_sensor_status(payload, fr[0] != MAVLINK1_MAGIC));
            }
            let identity_offset = if hdr_len == 10 { 4 } else { 2 };
            let sequence = fr[identity_offset];
            let source_key = (
                fr[identity_offset + 1],
                fr[identity_offset + 2],
                if mavproxy {
                    (recorded_word & 3) as u8
                } else {
                    0
                },
            );
            let relation = if crc_extra(msgid).is_none() || source_key.0 == 0 || source_key.1 == 0 {
                sequences.remove(&source_key);
                "UNQUALIFIED_HEADER"
            } else if let Some((previous, previous_offset)) =
                sequences.insert(source_key, (sequence, off))
            {
                let step = sequence.wrapping_sub(previous);
                d.fields.extend([
                    (
                        "MAVLINK.previous_packet_sequence".into(),
                        FieldValue::I64(i64::from(previous)),
                    ),
                    (
                        "MAVLINK.recorded_sequence_step_mod256".into(),
                        FieldValue::I64(i64::from(step)),
                    ),
                    (
                        "MAVLINK.previous_record_offset_bytes".into(),
                        FieldValue::Text(previous_offset.to_string()),
                    ),
                ]);
                match step {
                    0 => "SAME_COUNTER",
                    1 => "NEXT_MOD256",
                    _ => "DISCONTINUITY_AMBIGUOUS",
                }
            } else {
                "FIRST"
            };
            d.fields.push((
                "MAVLINK.recorded_sequence_relation".into(),
                FieldValue::Text(relation.into()),
            ));
            d.fields.extend([
                (
                    "MAVLINK.wire_version".into(),
                    FieldValue::I64(if hdr_len == 10 { 2 } else { 1 }),
                ),
                (
                    "MAVLINK.packet_sequence".into(),
                    FieldValue::I64(i64::from(fr[identity_offset])),
                ),
                (
                    "MAVLINK.system_id".into(),
                    FieldValue::I64(i64::from(fr[identity_offset + 1])),
                ),
                (
                    "MAVLINK.component_id".into(),
                    FieldValue::I64(i64::from(fr[identity_offset + 2])),
                ),
                (
                    "MAVLINK.message_id".into(),
                    FieldValue::I64(i64::from(msgid)),
                ),
                (
                    if recorded {
                        "MAVLINK.host_recorded_us"
                    } else {
                        "MAVLINK.host_received_us"
                    }
                    .into(),
                    FieldValue::Text(host_us.to_string()),
                ),
                (
                    "MAVLINK.crc_verified".into(),
                    FieldValue::I64(i64::from(crc_extra(msgid).is_some())),
                ),
                (
                    "MAVLINK.defining_dialect".into(),
                    FieldValue::Text(match defining_dialect(msgid) {
                        Some(dialect) => dialect.file().into(),
                        None => DIALECT_UNQUALIFIED.into(),
                    }),
                ),
                (
                    "MAVLINK.defining_dialect_pin".into(),
                    FieldValue::Text(match defining_dialect(msgid) {
                        Some(_) => DIALECT_DEFINITION_PIN.into(),
                        None => DIALECT_UNQUALIFIED.into(),
                    }),
                ),
                (
                    "MAVLINK.defining_dialect_scope".into(),
                    FieldValue::Text(match defining_dialect(msgid) {
                        Some(dialect) => dialect.scope().into(),
                        None => DIALECT_UNQUALIFIED.into(),
                    }),
                ),
                (
                    "MAVLINK.signature".into(),
                    FieldValue::Text(
                        if signed {
                            "present_unverified"
                        } else {
                            "absent"
                        }
                        .into(),
                    ),
                ),
                (
                    "MAVLINK.raw_frame_hex".into(),
                    FieldValue::Text(fr[..total].iter().map(|b| format!("{b:02x}")).collect()),
                ),
            ]);
            if mavproxy {
                d.fields.extend([
                    (
                        "MAVLINK.mavproxy_recorded_word".into(),
                        FieldValue::Text(recorded_word.to_string()),
                    ),
                    (
                        "MAVLINK.mavproxy_link_tag".into(),
                        FieldValue::I64((recorded_word & 3) as i64),
                    ),
                    (
                        "MAVLINK.recorded_clock_quantum_us".into(),
                        FieldValue::I64(4),
                    ),
                ]);
            }
            if recorded {
                d.fields.push((
                    "MAVLINK.direction".into(),
                    FieldValue::Text(
                        if mavproxy {
                            "NOT_INFERRED_FROM_AMBIGUOUS_LINK_TAG"
                        } else {
                            "UNKNOWN_NOT_ENCODED_IN_RECORD"
                        }
                        .into(),
                    ),
                ));
            }
            if let Some(want) = selected {
                if source_key.0 == 0 || source_key.1 == 0 {
                    return Err(ReadError::Malformed {
                        offset: off + 8,
                        what: "record reports no addressable sender while one sender is selected"
                            .into(),
                    });
                }
                if (source_key.0, source_key.1) != (want.system_id, want.component_id) {
                    unselected_records += 1;
                    off += 8 + total;
                    continue;
                }
                d.fields.push((
                    "MAVLINK.declared_sender_selection".into(),
                    FieldValue::Text(format!(
                        "SELECTED_DECLARED_SENDER_{}_{}_REPORTED_NOT_AUTHENTICATED_THIS_READ_IS_A_SUBSET_OF_THE_RECORDING",
                        want.system_id, want.component_id
                    )),
                ));
            }
            let t_ms = i64::try_from(host_us / 1000).unwrap_or(i64::MAX);
            let mut o = observation(profile, t_ms, d.channel, d.fields, d.stale);
            o.t_boot_us = d.t_boot_us;
            o.anchor_unix_us = if recorded { None } else { d.anchor_unix_us };
            limits.charge_fields(&mut field_bytes, &o.fields, off, msgid)?;
            out.push(o);
            off += 8 + total;
        }
        let emitted = out.len();
        if let Some(want) = selected {
            if let Some(first) = out.first_mut() {
                first.fields.extend([
                    (
                        "MAVLINK.selected_sender_records".into(),
                        FieldValue::I64(i64::try_from(emitted).unwrap_or(i64::MAX)),
                    ),
                    (
                        "MAVLINK.unselected_sender_records".into(),
                        FieldValue::I64(i64::try_from(unselected_records).unwrap_or(i64::MAX)),
                    ),
                    (
                        "MAVLINK.selected_sender_record_scope".into(),
                        FieldValue::Text(
                            "WHOLE_RECORDING_COUNTS_ON_THE_FIRST_SELECTED_ROW_EVERY_VALIDATED_RECORD_INCLUDING_UNKNOWN_MESSAGE_TYPES_COUNTED_ONCE_THIS_READ_IS_A_SUBSET_OF_THE_RECORDING"
                                .into(),
                        ),
                    ),
                ]);
                first.digest = crate::observation_digest(first.t_ms, first.channel, &first.fields);
            }
            if out.is_empty() {
                return Err(ReadError::Profile(format!(
                    "selected sender {}/{} reports no record in this recording ({unselected_records} \
                     records report other senders)",
                    want.system_id, want.component_id
                )));
            }
        }
        Ok(out)
    }
}

#[cfg(test)]
mod recovery_tests {
    use super::*;

    fn profile() -> ReadProfile {
        crate::profile::parse_profile(include_str!(
            "../../../profiles/recorded/public/ardupilot_plane_tlog.json"
        ))
        .unwrap()
    }

    fn record(id: u8, payload: &[u8]) -> Vec<u8> {
        let mut frame = vec![0xfe, payload.len() as u8, 0, 1, 1, id];
        frame.extend(payload);
        let crc = crc_x25(
            &[crc_extra(u32::from(id)).unwrap()],
            crc_x25(&frame[1..], 0xffff),
        );
        frame.extend(crc.to_le_bytes());
        let mut result = 1000_u64.to_be_bytes().to_vec();
        result.extend(frame);
        result
    }

    #[test]
    fn every_supported_message_names_the_dialect_that_defines_it() {
        let mut count = 0;
        for msgid in 0..=0xFF_FFFF {
            let known = defining_dialect(msgid).is_some();
            assert_eq!(known, crc_extra(msgid).is_some(), "msgid {msgid}");
            count += usize::from(known);
        }
        assert_eq!(count, 307);

        for (id, dialect, extra) in [
            (0, DefiningDialect::Minimal, 50),
            (27, DefiningDialect::Common, 144),
            (31, DefiningDialect::Common, 246),
            (74, DefiningDialect::Common, 20),
            (193, DefiningDialect::ArduPilotMega, 71),
        ] {
            assert_eq!(defining_dialect(id), Some(dialect));
            assert_eq!(crc_extra(id), Some(extra));
        }
    }

    #[test]
    fn crc_is_checked_beyond_the_legacy_24_ids() {
        let profile = profile();
        // MAVLink 2 frames trimmed to one payload byte, with independently computed CRC bytes.
        for (msgid, checksum) in [(74u8, [0xea, 0x7d]), (31, [0xc0, 0xea])] {
            let mut bytes = 1000_u64.to_be_bytes().to_vec();
            bytes.extend([0xfd, 1, 0, 0, 7, 42, 3, msgid, 0, 0, 1]);
            bytes.extend(checksum);
            let rows = TlogReader.read(&profile, &bytes).unwrap();
            assert_eq!(rows.len(), 1);
            let fields = &rows[0].fields;
            assert!(fields.contains(&("MAVLINK.crc_verified".into(), FieldValue::I64(1))));
            assert!(fields.contains(&(
                "MAVLINK.defining_dialect".into(),
                FieldValue::Text("common.xml".into())
            )));
            if msgid == 74 {
                *bytes.last_mut().unwrap() ^= 1;
                assert!(matches!(
                    TlogReader.read(&profile, &bytes),
                    Err(ReadError::Malformed { what, .. }) if what.contains("CRC mismatch on msgid 74")
                ));
            }
        }
    }

    #[test]
    fn mavlink1_raw_imu_requires_exactly_the_base_fields() {
        let profile = profile();
        // RAW_IMU has 26 base bytes followed by MAVLink 2 extension fields.
        for length in [25, 26, 27] {
            let bytes = record(27, &[1; 27][..length]);
            let result = TlogReader.read(&profile, &bytes);
            if length == 26 {
                assert_eq!(result.unwrap().len(), 1);
            } else {
                assert!(matches!(
                    result,
                    Err(ReadError::Malformed { what, .. }) if what == "MAVLink1 payload has wrong fixed length"
                ));
            }
        }
    }

    #[test]
    fn an_unqualified_message_is_named_nothing_and_stays_unverified() {
        // ID 42000 is outside all four pinned XML files.
        assert_eq!(defining_dialect(42_000), None);
        assert_eq!(crc_extra(42_000), None);
        let profile = profile();
        let mut bytes = 1000_u64.to_be_bytes().to_vec();
        bytes.extend([0xfd, 1, 0, 0, 7, 42, 3, 0x10, 0xa4, 0, 1, 0, 0]);
        let rows = TlogReader.read(&profile, &bytes).unwrap();
        assert_eq!(rows.len(), 1);
        let fields = &rows[0].fields;
        assert!(fields.contains(&("MAVLINK.message_id".into(), FieldValue::I64(42_000))));
        assert!(fields.contains(&("MAVLINK.crc_verified".into(), FieldValue::I64(0))));
        for key in [
            "MAVLINK.defining_dialect",
            "MAVLINK.defining_dialect_pin",
            "MAVLINK.defining_dialect_scope",
        ] {
            assert!(fields.contains(&(key.into(), FieldValue::Text(DIALECT_UNQUALIFIED.into()))));
        }
    }

    #[test]
    fn lost_frames_keep_offsets_neighbors_and_battery_unknowns() {
        let profile = profile();
        let mut sys = [0u8; 31];
        sys[14..16].copy_from_slice(&12400u16.to_le_bytes());
        sys[16..18].copy_from_slice(&250i16.to_le_bytes());
        let valid = record(1, &sys);
        let mut corrupt = valid.clone();
        *corrupt.last_mut().unwrap() ^= 1;
        let mut attitude = [0; 28];
        attitude[4..8].copy_from_slice(&f32::NAN.to_le_bytes());
        let nan = record(30, &attitude);
        let mut unknown = [0u8; 36];
        unknown[8..10].copy_from_slice(&i16::MAX.to_le_bytes());
        unknown[30..32].copy_from_slice(&(-1i16).to_le_bytes());
        unknown[35] = 255;
        let mut sys_unknown = sys;
        sys_unknown[14..16].copy_from_slice(&u16::MAX.to_le_bytes());
        let capture = [
            valid.as_slice(),
            &corrupt,
            &nan,
            &record(147, &unknown),
            &record(1, &sys_unknown),
            &valid[..6],
        ]
        .concat();
        let report = TlogReader.read_report(&profile, &capture).unwrap();
        assert_eq!(report.observations.len(), 3);
        assert_eq!(report.rejected_frames.len(), 2);
        assert_eq!(report.rejected_frames[0].offset, valid.len());
        assert_eq!(report.rejected_frames[0].reason, "CRC mismatch");
        assert_eq!(
            report.rejected_frames[1].offset,
            valid.len() + corrupt.len()
        );
        assert_eq!(report.rejected_frames[1].msgid, 30);
        assert_eq!(report.truncated_tail.unwrap().trailing_bytes, 6);
        assert_eq!(
            crate::field(&report.observations[0], "battery_voltage_v"),
            Some(&FieldValue::F64(12.4))
        );
        assert_eq!(
            crate::field(&report.observations[0], "battery_current_a"),
            Some(&FieldValue::F64(2.5))
        );
        for key in [
            "battery_temperature_k",
            "battery_remaining_fraction",
            "battery_current_a",
        ] {
            assert_eq!(
                crate::field(&report.observations[1], key),
                Some(&FieldValue::Blank)
            );
        }
        assert_eq!(
            crate::field(&report.observations[2], "battery_voltage_v"),
            Some(&FieldValue::Blank)
        );
    }
}
