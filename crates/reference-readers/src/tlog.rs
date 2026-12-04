//! MAVLink `.tlog` reader: 「8 byte big-endian Unix µs（host 受信時刻）＋MAVLink frame」の反復。
//!
//! - 8 byte timestamp は本 crate が読み、MAVLink2 header は `crate::mavlink_header::parse_mavlink2_header`
//!   （read-only decoder）を再利用する。MAVLink1（`0xFE`）frame も実 tlog には混在するので 6 byte header で読む。
//! - payload は MAVLink2 の trailing-zero truncation を前提に **不足分を 0 で補う**（仕様どおり）。
//! - 既知 msgid（HEARTBEAT／SYS_STATUS／SYSTEM_TIME／GPS_RAW_INT／GLOBAL_POSITION_INT／RC_CHANNELS／RADIO_STATUS／
//!   EKF_STATUS_REPORT／STATUSTEXT）は profile channel に写し、未知 msgid は `tlog` channel（stream 生存の観測）として
//!   **捨てずに**残す。
//! - 時刻軸 = host 受信時刻（`clock_basis = host_received`）。`SYSTEM_TIME.time_unix_usec`（機体 RTC）と `time_boot_ms`
//!   の対を `anchor_unix_us`／`t_boot_us` に載せる＝機体 boot→UTC offset の推定材料（`time_align` 手法 A）。
//!   `time_unix_usec=0` は「不明」（anchor にしない）。
//! - 既知 msgid の frame CRC（CRC-16/MCRF4XX＋CRC_EXTRA）を検証し、不一致は `Malformed`（fail-loud）。未知 msgid は
//!   CRC_EXTRA を知らないので検証しない（記録は残す）。署名付き frame（incompat bit0）は 13 byte 署名を読み飛ばすだけで
//!   検証しない（署名検証は sign crate の領分・honest scope）。
//! - CRC 検証の**可否**だけでなく、その layout を**どの dialect file が定義したか**（`defining_dialect`）と
//!   その定義 pin を観測へ載せる。msgid は wire 上 dialect を伴わないため、common 継承と vendor 定義は
//!   msgid だけでは区別できない。未対応 msgid には dialect 名を与えない（`DIALECT_UNQUALIFIED`）。

use crate::flight_log::FlightLogLimits;
use crate::mavlink_header::parse_mavlink2_header;
use musubi_reference_types::{ChannelId, FamilyProfile};

use crate::{FieldValue, Observation, ProfileReader, ReadError, observation};

/// GCS `.tlog` reader。
#[derive(Debug, Clone, Copy, Default)]
pub struct TlogReader;

const MAVLINK1_MAGIC: u8 = 0xFE;
const MAVLINK2_MAGIC: u8 = 0xFD;

/// 対応 msgid の layout を**定義している** dialect file（`DIALECT_DEFINITION_PIN` の 1 commit が唯一の出典）。
///
/// include 連鎖は `minimal.xml` ← `standard.xml` ← `common.xml` ← `ardupilotmega.xml`。
/// 連鎖の上流で定義された message は、それを include する全 dialect へ**継承**されるだけで、
/// vendor が定義し直したものではない。両者を混同しないためにこの型がある。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DefiningDialect {
    /// `minimal.xml`（HEARTBEAT のみ）。
    Minimal,
    /// `standard.xml`。
    Standard,
    /// `common.xml`。
    Common,
    /// `ardupilotmega.xml`＝vendor 拡張。common 側には存在しない。
    ArduPilotMega,
}

impl DefiningDialect {
    /// 定義 file 名そのもの。vendor 名（"ArduPilot"）ではなく namespace を返す。
    #[must_use]
    pub const fn file(self) -> &'static str {
        match self {
            Self::Minimal => "minimal.xml",
            Self::Standard => "standard.xml",
            Self::Common => "common.xml",
            Self::ArduPilotMega => "ardupilotmega.xml",
        }
    }

    /// common include 連鎖側の定義か（＝include する dialect が継承するだけ）。
    #[must_use]
    pub const fn inherited_from_common_chain(self) -> bool {
        matches!(self, Self::Minimal | Self::Standard | Self::Common)
    }

    /// 出力に載せる scope 文言。継承と vendor 定義を読み手が取り違えないための明示。
    #[must_use]
    pub const fn scope(self) -> &'static str {
        if self.inherited_from_common_chain() {
            "COMMON_INCLUDE_CHAIN_DEFINITION_INHERITED_UNCHANGED_BY_EVERY_DIALECT_THAT_INCLUDES_IT"
        } else {
            "VENDOR_DIALECT_DEFINITION_NOT_PRESENT_IN_THE_COMMON_INCLUDE_CHAIN"
        }
    }
}

/// 下の表の唯一の出典。`message_definitions/v1.0/` をこの 1 commit で読んだ。
pub const DIALECT_DEFINITION_PIN: &str = "mavlink/mavlink@3203f89c510337c0088244735c6a5056c52b5a28";

/// 表に無い msgid。名前を捏造せず、dialect を主張しないことを明示する。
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

/// CRC-16/MCRF4XX（X.25）累積。
fn crc_x25(bytes: &[u8], init: u16) -> u16 {
    let mut crc = init;
    for &b in bytes {
        let mut tmp = b ^ (crc & 0xFF) as u8;
        tmp ^= tmp << 4;
        crc = (crc >> 8) ^ (u16::from(tmp) << 8) ^ (u16::from(tmp) << 3) ^ (u16::from(tmp) >> 4);
    }
    crc
}

/// payload から `n` バイトを読み、不足分は 0（MAVLink2 truncation）。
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

/// decode 結果: channel・field・stale・boot 時刻・絶対 anchor。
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

/// msgid → (channel, field 名→値)。field 名は profile 語彙（`MSG.field`）。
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
        20 | 22 => {
            // common@3203f89c, generated c_library_v2@04fffaab: ASCII ID and
            // integer declarations only. PARAM_VALUE float storage may encode
            // other types; no capability/encoding is established by this record.
            d.channel = ChannelId::Event;
            let (prefix, id_offset) = if msgid == 20 {
                d.fields = vec![
                    f("PARAM_REQUEST_READ.param_index", i16_at(p, 0)),
                    f("PARAM_REQUEST_READ.target_system", u8_at(p, 2)),
                    f("PARAM_REQUEST_READ.target_component", u8_at(p, 3)),
                ];
                ("PARAM_REQUEST_READ", 4)
            } else {
                d.fields = vec![
                    f("PARAM_VALUE.param_count", u16_at(p, 4)),
                    f("PARAM_VALUE.param_index", u16_at(p, 6)),
                    f("PARAM_VALUE.param_type", u8_at(p, 24)),
                    (
                        "PARAM_VALUE.value_raw_hex".into(),
                        FieldValue::Text(
                            bytes_at::<4>(p, 0)
                                .iter()
                                .map(|v| format!("{v:02x}"))
                                .collect(),
                        ),
                    ),
                ];
                ("PARAM_VALUE", 8)
            };
            let id: String = bytes_at::<16>(p, id_offset)
                .iter()
                .take_while(|v| **v != 0)
                .map(|v| format!("{v:02x}"))
                .collect();
            d.fields
                .push((format!("{prefix}.param_id_hex"), FieldValue::Text(id)));
        }
        62 => {
            // NAV_CONTROLLER_OUTPUT at the existing common definition pin and generated
            // c_library_v2@04fffaab. No timestamp, route ID or sign convention is declared.
            d.channel = ChannelId::Event;
            for (name, offset) in [
                ("desired_roll_deg_reported", 0),
                ("desired_pitch_deg_reported", 4),
                ("altitude_error_m_reported", 8),
                ("airspeed_error_m_s_reported", 12),
                ("xtrack_error_m_reported", 16),
            ] {
                d.fields.push(ff(
                    &format!("NAV_CONTROLLER_OUTPUT.{name}"),
                    f32_at(p, offset),
                ));
            }
            d.fields.extend([
                f("NAV_CONTROLLER_OUTPUT.desired_heading_deg_reported", i16_at(p, 20)),
                f("NAV_CONTROLLER_OUTPUT.target_bearing_deg_reported", i16_at(p, 22)),
                f("NAV_CONTROLLER_OUTPUT.waypoint_distance_m_reported", u16_at(p, 24)),
                (
                    "NAV_CONTROLLER_OUTPUT.xtrack_basis".into(),
                    FieldValue::Text("PRODUCER_REPORTED_X_Y_PLANE_CROSSTRACK_ERROR_METRES_SIGN_PRESERVED_POSITIVE_SIDE_AND_ROUTE_REFERENCE_ID_UNSPECIFIED_NOT_VERIFIED_ROUTE_DEVIATION_OR_CAUSE".into()),
                ),
                (
                    "NAV_CONTROLLER_OUTPUT.clock_basis".into(),
                    FieldValue::Text("NO_PRODUCER_TIMESTAMP_IN_THIS_MESSAGE_HOST_RECORD_TIME_IS_NOT_DEVICE_SAMPLE_TIME".into()),
                ),
                (
                    "NAV_CONTROLLER_OUTPUT.controller_basis".into(),
                    FieldValue::Text("REPORTED_DESIRED_ATTITUDE_HEADING_TARGET_BEARING_WAYPOINT_DISTANCE_AND_ERRORS_NOT_MEASURED_TRUTH_NO_ROUTE_JOIN_OR_THRESHOLD_APPLIED".into()),
                ),
            ]);
        }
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
            // 0＝RTC 未取得＝「不明」（recorded-input contract）。2000 年以前・不可能値も anchor にしない。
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
                    // "[cm/s] GPS ground speed. If unknown, set to: UINT16_MAX" (MAVLink common).
                    // The unknown stays blank rather than becoming a stationary 655.35 m/s reading.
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
            // "[degE7] Latitude/Longitude (WGS84, EGM96 ellipsoid)" (MAVLink common): the reported integer
            // scaled by 1e-7, nothing projected, transformed or datum-shifted. The pin declares no invalid
            // sentinel for either field, so no value is gated out here - the fix type is what says whether
            // a position was reported at all.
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
                // Outside the geographic domain the scaled number is not a coordinate, whatever fix the
                // sender claimed, so the derived value is withheld rather than clamped, wrapped or
                // normalised. The raw integer emitted above is untouched.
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
            // "UNIX Epoch time or time since system boot… infer by checking the magnitude"（MAVLink common）。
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
            // chancount=0＝RC 入力無し（値レベルの不在）。rssi=255 は UINT8_MAX=invalid。
            d.stale = chancount == 0;
        }
        109 => {
            d.channel = ChannelId::LinkStats;
            // 全 7 field。pin した dialect（c_library_v2 04fffaab）の
            // common/mavlink_msg_radio_status.h が offset と意味を決める:
            //   rxerrors u16@0 "Count of radio packet receive errors (since boot)"
            //   fixed    u16@2 "Count of error corrected radio packets (since boot)"＝訂正済み数。
            //                  失われた packet ではない。loss 率も導出しない。
            //   rssi     u8@4 / remrssi u8@5 / noise u8@7 / remnoise u8@8
            //                  "device-dependent units/scale", [0-254], UINT8_MAX=invalid/unknown。
            //                  dBm へも percent へも変換しない（SiK の "approx 2x dB" は dialect 自身の
            //                  一機種についての但し書きで、換算式ではない）。sentinel は raw のまま保持し、
            //                  RC_CHANNELS と同じ扱い。stale にはしない＝link 健全性の判断は行わない。
            //   txbuf    u8@6 "[%] Remaining free transmitter buffer space"＝申告された percent。
            //                  throughput/帯域/輻輳ではない。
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
    fn read(&self, profile: &FamilyProfile, bytes: &[u8]) -> Result<Vec<Observation>, ReadError> {
        self.read_internal(profile, bytes, false, None, FlightLogLimits::default())
    }
}

impl TlogReader {
    /// Preserve valid records across a framed CRC failure or nonfinite motion sample.
    /// Full validation remains available via the strict ProfileReader entry point.
    pub fn read_report(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
    ) -> Result<ReadReport, ReadError> {
        self.read_report_with_limits(profile, bytes, FlightLogLimits::default())
    }

    pub fn read_report_with_limits(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        let mut report = ReadReport::default();
        report.observations =
            self.read_internal(profile, bytes, true, Some(&mut report), limits)?;
        Ok(report)
    }

    /// Preserve all 18 received RC channel reports and explicit unavailable values.
    /// Does not infer operator intent, control roles or physical receiver validity.
    pub fn read_with_reported_rc_channels(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
    ) -> Result<Vec<Observation>, ReadError> {
        self.read_internal(profile, bytes, true, None, FlightLogLimits::default())
    }

    fn read_internal(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        reported_rc_channels: bool,
        mut recovery: Option<&mut ReadReport>,
        limits: FlightLogLimits,
    ) -> Result<Vec<Observation>, ReadError> {
        // Bidirectional GCS logs do not encode direction. Do not call their
        // timestamp a receipt, or infer a shared vehicle clock from senders.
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
        // Caller-declared selection of one reported sender. It decides only what is emitted: every
        // record is still parsed and validated exactly as without it, so a selected read refuses
        // precisely what an unselected read refuses and cannot pass a malformed file.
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
            // Qualified MAVProxy writer replaces the low two bits with a tag.
            // Recover only the remaining four-microsecond clock resolution.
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
            // CRC 検証（既知 msgid のみ）。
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
            if matches!(msgid, 20 | 22) {
                let (length, id_offset) = if msgid == 20 { (20, 4) } else { (25, 8) };
                if payload_len == 0
                    || payload_len > length
                    || bytes_at::<16>(payload, id_offset)
                        .iter()
                        .take_while(|v| **v != 0)
                        .any(|v| !v.is_ascii())
                {
                    return Err(ReadError::Malformed {
                        offset: off + 8,
                        what: "invalid parameter report length or non-ASCII identifier".into(),
                    });
                }
            }
            if msgid == 62
                && (payload_len > 26 || (0..5).any(|index| !f32_at(payload, index * 4).is_finite()))
            {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: "invalid NAV_CONTROLLER_OUTPUT length or nonfinite quantity".into(),
                });
            }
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
            // Recorded adjacency only: routing/merged links may omit or interleave
            // counters. Never call the modular difference physical packet loss.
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
                // CRC_EXTRA は layout の不一致を落とすだけで、どの dialect が定義したかは名乗らない。
                // msgid は wire 上 dialect を伴わないので、provenance は decoder 自身の有限表から載せる
                // （caller 宣言ではない＝実 decoder と食い違うラベルが入り得ない）。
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
                    // Such a record belongs to no addressable sender, so no selection can attribute
                    // it. Refuse rather than drop it out of every selected read.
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
            // SYSTEM_TIME remains a reported field, not a clock authority for
            // all senders in a mixed-direction GCS file.
            o.anchor_unix_us = if recorded { None } else { d.anchor_unix_us };
            limits.charge_fields(&mut field_bytes, &o.fields, off, msgid)?;
            out.push(o);
            off += 8 + total;
        }
        let emitted = out.len();
        if let Some(want) = selected {
            // The counts the selected read already knows belong in its output, not only in a
            // refusal message: the first selected row carries them for the whole recording, so a
            // consumer of a subset can see how much of the file this read did not emit. Only one
            // `continue` exists in the loop above, so every record that survived validation was
            // counted exactly once here - unknown message types included.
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
                // The digest fingerprints the fields, so it is recomputed rather than left stale.
                first.digest = crate::observation_digest(first.t_ms, first.channel, &first.fields);
            }
            if out.is_empty() {
                // A selection that matches nothing is a wrong declaration, not an empty recording.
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
mod tests {
    use super::*;
    use crate::profile::parse_profile;

    include!("tlog_rc_tests.rs");

    const PROFILE: &str = r#"
profile_id = "p"
version = "1"
family = "ugv"
source_role = "gcs"
format = "mavlink_tlog"
extensions = ["tlog"]
default_clock_basis = "host_received"
[fields]
time = "host_us"
"#;

    #[test]
    fn navigation_report_keeps_integer_members_and_uncertain_basis() {
        let profile = parse_profile(
            include_str!("../../../profiles/declared/tlog-state/gcs-recorded-profile.toml"),
            "authored",
        )
        .unwrap();
        let mut payload = [0u8; 26];
        payload[16..20].copy_from_slice(&2.5f32.to_le_bytes());
        payload[20..22].copy_from_slice(&(-179i16).to_le_bytes());
        payload[22..24].copy_from_slice(&180i16.to_le_bytes());
        payload[24..26].copy_from_slice(&65535u16.to_le_bytes());
        let rows = TlogReader
            .read(&profile, &framed(62, &payload, true))
            .unwrap();
        let row = &rows[0];
        assert_eq!(row.channel, ChannelId::Event);
        assert_eq!(row.clock_basis, crate::ClockBasis::Unknown);
        assert_eq!(row.t_boot_us, None);
        assert_eq!(row.anchor_unix_us, None);
        for (key, value) in [
            ("desired_heading_deg_reported", -179),
            ("target_bearing_deg_reported", 180),
            ("waypoint_distance_m_reported", 65535),
        ] {
            assert_eq!(
                crate::field(row, &format!("NAV_CONTROLLER_OUTPUT.{key}")),
                Some(&FieldValue::I64(value))
            );
        }
        assert_eq!(
            crate::field(row, "NAV_CONTROLLER_OUTPUT.xtrack_error_m_reported"),
            Some(&FieldValue::F64(2.5))
        );
        assert!(
            matches!(crate::field(row, "NAV_CONTROLLER_OUTPUT.xtrack_basis"), Some(FieldValue::Text(text)) if text.contains("ROUTE_REFERENCE_ID_UNSPECIFIED"))
        );
        assert!(
            matches!(crate::field(row, "NAV_CONTROLLER_OUTPUT.clock_basis"), Some(FieldValue::Text(text)) if text.contains("NO_PRODUCER_TIMESTAMP"))
        );
        assert!(
            TlogReader
                .read(&profile, &framed(62, &[0; 27], true))
                .is_err()
        );
    }

    /// recorded-input contract. The provenance table is a claim about definitions, so it is checked against
    /// the definition set rather than against the msgid's numeric range.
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
        assert_eq!(defining_dialect(33), Some(DefiningDialect::Standard));
        assert_eq!(defining_dialect(148), Some(DefiningDialect::Standard));
        assert_eq!(defining_dialect(1), Some(DefiningDialect::Common));
        assert_eq!(defining_dialect(270), Some(DefiningDialect::Common));
        assert!(!DefiningDialect::ArduPilotMega.inherited_from_common_chain());
        for inherited in [
            DefiningDialect::Minimal,
            DefiningDialect::Standard,
            DefiningDialect::Common,
        ] {
            assert!(inherited.inherited_from_common_chain());
            assert_ne!(inherited.scope(), DefiningDialect::ArduPilotMega.scope());
        }
        // A namespace, never a vendor name.
        assert_eq!(DefiningDialect::ArduPilotMega.file(), "ardupilotmega.xml");
    }

    #[test]
    fn a_common_message_and_the_vendor_message_carry_their_own_defining_namespace() {
        let profile = parse_profile(PROFILE, "public").unwrap();
        // ATTITUDE 30: common.xml, inherited unchanged by every dialect that includes common.
        let attitude = TlogReader
            .read(&profile, &framed(30, &[0u8; 28], true))
            .unwrap();
        let fields = &attitude[0].fields;
        assert!(fields.contains(&("MAVLINK.crc_verified".into(), FieldValue::I64(1))));
        assert!(fields.contains(&(
            "MAVLINK.defining_dialect".into(),
            FieldValue::Text("common.xml".into())
        )));
        assert!(fields.contains(&(
            "MAVLINK.defining_dialect_pin".into(),
            FieldValue::Text(DIALECT_DEFINITION_PIN.into())
        )));
        assert!(fields.contains(&(
            "MAVLINK.defining_dialect_scope".into(),
            FieldValue::Text(DefiningDialect::Common.scope().into())
        )));
        // EKF_STATUS_REPORT 193: ardupilotmega.xml, and it is NOT reported as common.
        let ekf = TlogReader
            .read(&profile, &framed(193, &[0u8; 26], true))
            .unwrap();
        let fields = &ekf[0].fields;
        assert!(fields.contains(&("MAVLINK.crc_verified".into(), FieldValue::I64(1))));
        assert!(fields.contains(&(
            "MAVLINK.defining_dialect".into(),
            FieldValue::Text("ardupilotmega.xml".into())
        )));
        assert!(fields.contains(&(
            "MAVLINK.defining_dialect_scope".into(),
            FieldValue::Text(DefiningDialect::ArduPilotMega.scope().into())
        )));
        assert!(!fields.contains(&(
            "MAVLINK.defining_dialect".into(),
            FieldValue::Text("common.xml".into())
        )));
    }

    #[test]
    fn an_unqualified_message_is_named_nothing_and_stays_unverified() {
        let profile = parse_profile(PROFILE, "public").unwrap();
        // ID 42000 is outside all four pinned XML files.
        assert_eq!(defining_dialect(42_000), None);
        assert_eq!(crc_extra(42_000), None);
        let unknown = TlogReader
            .read(&profile, &framed(42_000, &[1, 2, 3, 4], true))
            .unwrap();
        let fields = &unknown[0].fields;
        assert!(fields.contains(&("MAVLINK.crc_verified".into(), FieldValue::I64(0))));
        for key in [
            "MAVLINK.defining_dialect",
            "MAVLINK.defining_dialect_pin",
            "MAVLINK.defining_dialect_scope",
        ] {
            assert!(
                fields.contains(&(key.into(), FieldValue::Text(DIALECT_UNQUALIFIED.into()))),
                "{key} must claim no dialect for an unsupported msgid"
            );
        }
        // No dialect file name is invented for it: not one of the four the table can name.
        for named in [
            DefiningDialect::Minimal,
            DefiningDialect::Standard,
            DefiningDialect::Common,
            DefiningDialect::ArduPilotMega,
        ] {
            assert!(!fields.contains(&(
                "MAVLINK.defining_dialect".into(),
                FieldValue::Text(named.file().into())
            )));
        }
        assert!(fields.contains(&("MAVLINK.message_id".into(), FieldValue::I64(42_000))));
    }

    #[test]
    fn truncated_record_is_malformed_not_silently_dropped() {
        let p = parse_profile(PROFILE, "public").expect("profile");
        let mut bytes = vec![0u8; 8];
        bytes.extend_from_slice(&[0xFD, 0x09, 0, 0, 0, 1, 1, 0, 0, 0]); // header says 9 B payload, none follows
        assert!(matches!(
            TlogReader.read(&p, &bytes),
            Err(ReadError::Malformed { .. })
        ));
    }

    #[test]
    fn mission_reports_distinguish_reached_current_totals_and_plan_ids() {
        let profile = parse_profile(PROFILE, "public").unwrap();
        for (sequence, total, id) in [(7_u16, 12_u16, 42_u32), (3, 65535, 4294967295)] {
            let mut payload = sequence.to_le_bytes().to_vec();
            payload.extend_from_slice(&total.to_le_bytes());
            payload.extend_from_slice(&[3, 2]);
            payload.extend_from_slice(&id.to_le_bytes());
            payload.extend_from_slice(&0_u32.to_le_bytes());
            payload.extend_from_slice(&9_u32.to_le_bytes());
            let current = TlogReader
                .read(&profile, &framed(42, &payload, true))
                .unwrap();
            let fields = &current[0].fields;
            assert!(fields.contains(&(
                "mission_plan_id_reported".into(),
                FieldValue::I64(i64::from(id))
            )));
            assert!(fields.contains(&("fence_plan_id_reported".into(), FieldValue::Blank)));
            assert!(fields.contains(&(
                "mission_total_items".into(),
                if total == 65535 {
                    FieldValue::Blank
                } else {
                    FieldValue::I64(i64::from(total))
                }
            )));
            assert!(fields.contains(&(
                "mission_mode_reported".into(),
                FieldValue::Text("SUSPENDED_REPORTED".into())
            )));
            let reached = TlogReader
                .read(&profile, &framed(46, &sequence.to_le_bytes(), false))
                .unwrap();
            assert!(reached[0].fields.contains(&(
                "mission_item_reached_sequence_reported".into(),
                FieldValue::I64(i64::from(sequence))
            )));
            assert!(
                !reached[0]
                    .fields
                    .iter()
                    .any(|(key, _)| key == "mission_current_sequence")
            );
            assert!(reached[0].t_boot_us.is_none());
            assert_eq!(reached[0].clock_basis, crate::ClockBasis::HostReceived);
        }
        for (payload, v2) in [(&[1, 0][..], false), (&[1][..], true)] {
            let current = TlogReader.read(&profile, &framed(42, payload, v2)).unwrap();
            assert!(
                current[0]
                    .fields
                    .contains(&("mission_plan_id_reported".into(), FieldValue::Blank))
            );
            assert!(current[0].fields.contains(&(
                "mission_total_disposition".into(),
                FieldValue::Text("NOT_SUPPORTED".into())
            )));
        }
        let unknown = TlogReader
            .read(&profile, &framed(42, &[1, 0, 3, 0, 254, 255], true))
            .unwrap();
        assert!(unknown[0].fields.contains(&(
            "mission_mode_reported".into(),
            FieldValue::Text("UNKNOWN_255".into())
        )));
        for (id, payload) in [(42, vec![0; 19]), (46, vec![0; 3])] {
            assert!(
                TlogReader
                    .read(&profile, &framed(id, &payload, true))
                    .is_err()
            );
        }
        assert!(TlogReader.read(&profile, &framed(46, &[1], false)).is_err());
        let mut bad = framed(46, &[1, 0], true);
        *bad.last_mut().unwrap() ^= 1;
        assert!(TlogReader.read(&profile, &bad).is_err());
    }

    /// The case profile is what an engineer reads these rows with, so it has to carry the meaning of every
    /// mission field the reader can emit; and the values this test pins are the ones a wrong offset or an
    /// invented progress figure would break.
    #[test]
    fn reported_status_and_sensor_masks_carry_declared_meaning_without_a_health_verdict() {
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let profile = parse_profile(CASE_PROFILE, "public").expect("case profile");
        for key in [
            "HEARTBEAT.reported_armed",
            "HEARTBEAT.system_status",
            "HEARTBEAT.type",
            "HEARTBEAT.autopilot",
            "HEARTBEAT.base_mode",
            "HEARTBEAT.custom_mode",
            "HEARTBEAT.mavlink_version",
            "system_state_reported",
            "SYS_STATUS.onboard_control_sensors_present",
            "SYS_STATUS.onboard_control_sensors_enabled",
            "SYS_STATUS.onboard_control_sensors_health",
            "SYS_STATUS.extended_declared_reported",
            "SYS_STATUS.extended_interpretation",
            "SYS_STATUS.present_extended_raw",
            "SYS_STATUS.healthy_extended_unknown_bits",
            "SYS_STATUS.mainloop_load_fraction_reported",
            "MAVLINK.recorded_sequence_relation",
            "MAVLINK.recorded_sequence_step_mod256",
            "MAVLINK.previous_packet_sequence",
            "MAVLINK.previous_record_offset_bytes",
        ] {
            let unit = profile
                .field_units
                .get(key)
                .unwrap_or_else(|| panic!("no declared meaning for {key}"));
            assert!(!unit.is_empty(), "{key}");
        }
        let unit = |key: &str| profile.field_units.get(key).cloned().unwrap_or_default();
        // The four readings this source cannot support must be refused in writing.
        assert!(unit("HEARTBEAT.system_status").contains("not_an_observed_power_state"));
        assert!(unit("HEARTBEAT.base_mode").contains("never_command_authority"));
        assert!(unit("HEARTBEAT.type").contains("never_an_identified_or_verified_platform"));
        assert!(
            unit("SYS_STATUS.onboard_control_sensors_health").contains("never_read_as_all_healthy")
        );
        assert!(unit("SYS_STATUS.extended_interpretation").contains("blank_is_never_zero"));
        assert!(
            unit("MAVLINK.recorded_sequence_relation")
                .contains("never_a_liveness_cadence_or_heartbeat_timeout_finding")
        );
        assert!(unit("MAVLINK.recorded_sequence_step_mod256").contains("not_a_packet_loss_count"));

        // A heartbeat: the state name and the number it came from both travel, with the sender and
        // the receive clock, on the heartbeat channel.
        let mut heartbeat = 7_u32.to_le_bytes().to_vec(); // custom_mode
        heartbeat.extend_from_slice(&[2, 3, 128 | 1, 5, 3]); // type, autopilot, base_mode, state, ver
        let observations = TlogReader
            .read(&profile, &framed(0, &heartbeat, true))
            .unwrap();
        assert_eq!(observations.len(), 1);
        let beat = &observations[0];
        assert_eq!(beat.channel, ChannelId::Heartbeat);
        assert_eq!(beat.clock_basis, crate::ClockBasis::HostReceived);
        for (key, value) in [
            ("HEARTBEAT.system_status", 5_i64),
            ("HEARTBEAT.custom_mode", 7),
            ("HEARTBEAT.type", 2),
            ("HEARTBEAT.autopilot", 3),
            ("HEARTBEAT.reported_armed", 1),
            ("MAVLINK.system_id", 42),
            ("MAVLINK.component_id", 3),
        ] {
            assert!(
                beat.fields.contains(&(key.into(), FieldValue::I64(value))),
                "{key} must reach the row"
            );
        }
        assert!(beat.fields.contains(&(
            "system_state_reported".into(),
            FieldValue::Text("CRITICAL".into())
        )));
        // A state number the pinned dialect does not name stays the number, never a default.
        heartbeat[7] = 200;
        let unknown = TlogReader
            .read(&profile, &framed(0, &heartbeat, true))
            .unwrap();
        assert!(unknown[0].fields.contains(&(
            "system_state_reported".into(),
            FieldValue::Text("UNKNOWN_200".into())
        )));

        // One sensor reported present but not healthy, one never reported at all: the difference has
        // to survive, and a zero health bit on an absent sensor is not a fault.
        let mut status = [0_u8; 31];
        status[..4].copy_from_slice(&0b100_001_u32.to_le_bytes()); // gyro3d and gps present
        status[4..8].copy_from_slice(&0b100_001_u32.to_le_bytes());
        status[8..12].copy_from_slice(&0b000_001_u32.to_le_bytes()); // only gyro3d healthy
        status[12..14].copy_from_slice(&250_u16.to_le_bytes());
        let reported = TlogReader
            .read(&profile, &framed(1, &status, false))
            .unwrap();
        let fields = &reported[0].fields;
        for (key, value) in [
            ("SYS_STATUS.gyro3d.present_reported", 1_i64),
            ("SYS_STATUS.gyro3d.healthy_reported", 1),
            ("SYS_STATUS.gps.present_reported", 1),
            ("SYS_STATUS.gps.healthy_reported", 0),
            ("SYS_STATUS.accel3d.present_reported", 0),
            ("SYS_STATUS.accel3d.healthy_reported", 0),
            ("SYS_STATUS.onboard_control_sensors_health", 0b000_001),
            ("SYS_STATUS.extended_declared_reported", 0),
        ] {
            assert!(
                fields.contains(&(key.into(), FieldValue::I64(value))),
                "{key} must be reported exactly as the mask says"
            );
        }
        // The present mask is what tells the two zeros apart; nothing in the row merges them.
        assert!(fields.contains(&(
            "SYS_STATUS.onboard_control_sensors_present".into(),
            FieldValue::I64(0b100_001)
        )));
        assert!(fields.contains(&(
            "SYS_STATUS.extended_interpretation".into(),
            FieldValue::Text("NOT_DECLARED_OR_MAVLINK1".into())
        )));
        // MAVLink 1 has no extension fields at all: blank, never a reported zero.
        for key in [
            "SYS_STATUS.present_extended_raw",
            "SYS_STATUS.healthy_extended_raw",
            "SYS_STATUS.healthy_extended_unknown_bits",
        ] {
            assert!(
                fields.contains(&(key.into(), FieldValue::Blank)),
                "{key} must be blank on MAVLink 1"
            );
        }
        // Nothing here is a cadence, an interval or a liveness verdict.
        assert!(!fields.iter().any(|(key, _)| key.contains("timeout")
            || key.contains("expected_interval")
            || key.contains("liveness")
            || key.contains("online")));
    }

    #[test]
    fn mission_reports_carry_declared_meaning_identity_and_no_invented_progress() {
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let profile = parse_profile(CASE_PROFILE, "public").expect("case profile");
        assert_eq!(profile.default_clock_basis, crate::ClockBasis::HostReceived);
        for key in [
            "mission_current_sequence",
            "mission_state_reported",
            "mission_item_reached_sequence_reported",
            "mission_reach_disposition",
            "mission_total_items",
            "mission_total_disposition",
            "mission_mode_reported",
            "mission_plan_id_reported",
            "fence_plan_id_reported",
            "rally_plan_id_reported",
            "MISSION_CURRENT.seq",
            "MISSION_CURRENT.total",
            "MISSION_CURRENT.mission_state",
            "MISSION_CURRENT.mission_mode",
            "MISSION_ITEM_REACHED.seq",
        ] {
            let unit = profile
                .field_units
                .get(key)
                .unwrap_or_else(|| panic!("no declared meaning for {key}"));
            assert!(!unit.is_empty(), "{key}");
        }
        let unit = |key: &str| profile.field_units.get(key).cloned().unwrap_or_default();
        assert!(unit("mission_total_items").contains("never_a_completion_percent_denominator"));
        assert!(unit("mission_item_reached_sequence_reported").contains("not_physical_arrival"));
        assert!(unit("mission_reach_disposition").contains("not_physical_verification"));
        assert!(unit("mission_plan_id_reported").contains("not_an_authenticated_task_identity"));
        assert!(unit("MISSION_CURRENT.total").contains("omitted_mav2_extension"));

        // A full report: each plan id at its own offset, the total excluding home, the current index.
        let mut payload = 5_u16.to_le_bytes().to_vec();
        payload.extend_from_slice(&11_u16.to_le_bytes());
        payload.extend_from_slice(&[3, 1]);
        payload.extend_from_slice(&7_u32.to_le_bytes());
        payload.extend_from_slice(&8_u32.to_le_bytes());
        payload.extend_from_slice(&9_u32.to_le_bytes());
        let current = TlogReader
            .read(&profile, &framed(42, &payload, true))
            .unwrap();
        let fields = &current[0].fields;
        for (key, value) in [
            ("mission_current_sequence", 5_i64),
            ("mission_total_items", 11),
            ("mission_plan_id_reported", 7),
            ("fence_plan_id_reported", 8),
            ("rally_plan_id_reported", 9),
        ] {
            assert!(
                fields.contains(&(key.into(), FieldValue::I64(value))),
                "{key} must come from its own offset"
            );
        }
        assert!(fields.contains(&(
            "mission_total_disposition".into(),
            FieldValue::Text("REPORTED_EXCLUDING_HOME".into())
        )));
        assert!(fields.contains(&(
            "mission_mode_reported".into(),
            FieldValue::Text("MISSION_MODE_REPORTED".into())
        )));
        assert!(fields.contains(&(
            "mission_state_reported".into(),
            FieldValue::Text("ACTIVE".into())
        )));
        // No ratio, percentage or completion figure is ever emitted from seq and total.
        assert!(!fields.iter().any(|(key, _)| key.contains("percent")
            || key.contains("progress")
            || key.contains("fraction")
            || key.contains("complete")));

        // The no-mission sentinel keeps its own disposition and no numeric total.
        let no_mission = TlogReader
            .read(&profile, &framed(42, &[0, 0, 255, 255, 1, 0], true))
            .unwrap();
        let sentinel = &no_mission[0].fields;
        assert!(sentinel.contains(&(
            "mission_total_disposition".into(),
            FieldValue::Text("NO_MISSION_REPORTED".into())
        )));
        assert!(sentinel.contains(&("mission_total_items".into(), FieldValue::Blank)));
        // A zero current index is a reported index: it is neither an absence nor progress.
        assert!(sentinel.contains(&("mission_current_sequence".into(), FieldValue::I64(0))));
        // state 1 is the dialect's NO_MISSION: named, and still only a report.
        assert!(sentinel.contains(&(
            "mission_state_reported".into(),
            FieldValue::Text("NO_MISSION".into())
        )));

        // The reached report carries the sender, the host clock and the event channel, like every row.
        let reached = TlogReader
            .read(&profile, &framed(46, &0_u16.to_le_bytes(), true))
            .unwrap();
        let row = &reached[0];
        assert_eq!(row.channel, crate::ChannelId::Event);
        assert_eq!(row.clock_basis, crate::ClockBasis::HostReceived);
        assert!(row.t_ms > 0, "the host receive clock reaches the row");
        assert!(
            row.fields
                .contains(&("MISSION_ITEM_REACHED.seq".into(), FieldValue::I64(0)))
        );
        assert!(row.fields.contains(&(
            "mission_item_reached_sequence_reported".into(),
            FieldValue::I64(0)
        )));
        assert!(row.fields.contains(&(
            "mission_reach_disposition".into(),
            FieldValue::Text("REPORTED_NOT_PHYSICAL_VERIFICATION".into())
        )));
        for key in ["MAVLINK.system_id", "MAVLINK.component_id"] {
            assert!(
                row.fields.iter().any(|(name, _)| name == key),
                "{key} must reach a reached-report row"
            );
        }
        // Refusals keep their named reasons rather than a bare error.
        match TlogReader.read(&profile, &framed(42, &[0; 19], true)) {
            Err(ReadError::Malformed { what, .. }) => {
                assert_eq!(what, "overlong mission report payload");
            }
            other => panic!("expected a named refusal, got {other:?}"),
        }
    }

    #[test]
    fn mavlink1_full_payload_is_read_but_truncation_is_not_zero_filled() {
        let p = parse_profile(PROFILE, "public").expect("profile");
        // MAVLink1 always includes the fixed payload, unlike MAVLink2 truncation.
        let mut bytes = 1_700_000_000_000_000_u64.to_be_bytes().to_vec();
        let mut frame = vec![0xFE, 9, 0, 1, 1, 0];
        frame.extend_from_slice(&[0; 9]);
        let crc = crc_x25(&frame[1..], 0xFFFF);
        let crc = crc_x25(&[50], crc);
        frame.extend_from_slice(&crc.to_le_bytes());
        bytes.extend_from_slice(&frame);
        let obs = TlogReader.read(&p, &bytes).expect("reads");
        assert_eq!(obs.len(), 1);
        assert_eq!(obs[0].channel, ChannelId::Heartbeat);
        assert_eq!(obs[0].t_ms, 1_700_000_000_000);
        assert_eq!(obs[0].clock_basis, crate::ClockBasis::HostReceived);
        let short = framed(0, &[], false);
        assert!(TlogReader.read(&p, &short).is_err());
    }

    #[test]
    fn crc_is_checked_beyond_the_legacy_24_ids() {
        let profile = parse_profile(PROFILE, "public").unwrap();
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
        let profile = parse_profile(PROFILE, "public").unwrap();
        // RAW_IMU has 26 base bytes followed by MAVLink 2 extension fields.
        for length in [25, 26, 27] {
            let bytes = framed(27, &[1; 27][..length], false);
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
    fn crc_mismatch_on_known_msgid_is_malformed() {
        let p = parse_profile(PROFILE, "public").expect("profile");
        let mut bytes = 1_700_000_000_000_000_u64.to_be_bytes().to_vec();
        bytes.extend_from_slice(&[0xFE, 9, 0, 1, 1, 0]);
        bytes.extend_from_slice(&[0; 9]);
        bytes.extend_from_slice(&[0xAB, 0xCD]);
        assert!(matches!(
            TlogReader.read(&p, &bytes),
            Err(ReadError::Malformed { what, .. }) if what.contains("CRC mismatch")
        ));
    }

    fn framed(id: u32, payload: &[u8], v2: bool) -> Vec<u8> {
        framed_from(id, payload, v2, 42, 3)
    }

    /// The same frame builder with the sender stated, so one file can carry two senders.
    fn framed_from(id: u32, payload: &[u8], v2: bool, sysid: u8, compid: u8) -> Vec<u8> {
        let mut record = 1_700_000_000_123_456_u64.to_be_bytes().to_vec();
        let mut frame = if v2 {
            vec![
                0xFD,
                payload.len() as u8,
                0,
                0,
                7,
                sysid,
                compid,
                id as u8,
                (id >> 8) as u8,
                (id >> 16) as u8,
            ]
        } else {
            vec![0xFE, payload.len() as u8, 7, sysid, compid, id as u8]
        };
        frame.extend_from_slice(payload);
        let crc = crc_x25(&[crc_extra(id).unwrap_or(0)], crc_x25(&frame[1..], 0xffff));
        frame.extend_from_slice(&crc.to_le_bytes());
        record.extend_from_slice(&frame);
        record
    }

    #[test]
    fn recorded_sequence_relations_preserve_wrap_sources_and_ambiguity() {
        fn packet(v2: bool, seq: u8, sys: u8, comp: u8, tag: u8, unknown: bool) -> Vec<u8> {
            let id = if unknown {
                // Both IDs are outside the four pinned files. MAVLink 1 needs a one-byte ID.
                if v2 { 999_999 } else { 3 }
            } else {
                0
            };
            if unknown {
                assert!(crc_extra(id).is_none());
            }
            let mut bytes = framed(id, &[0; 9], v2);
            bytes[7] = (bytes[7] & !3) | tag;
            let pos = 8 + if v2 { 4 } else { 2 };
            bytes[pos..pos + 3].copy_from_slice(&[seq, sys, comp]);
            let end = bytes.len() - 2;
            let crc = crc_x25(
                &[crc_extra(id).unwrap_or(0)],
                crc_x25(&bytes[9..end], 0xffff),
            );
            bytes[end..].copy_from_slice(&crc.to_le_bytes());
            bytes
        }
        let relation =
            |o: &Observation| crate::field(o, "MAVLINK.recorded_sequence_relation").cloned();
        for v2 in [false, true] {
            let profile = parse_profile(PROFILE, "test").unwrap();
            let specs = [
                (254, 1, 1, false),
                (20, 2, 1, false),
                (255, 1, 1, false),
                (0, 1, 1, false),
                (0, 1, 1, false),
                (3, 1, 1, false),
                (1, 1, 1, false),
                (21, 2, 1, false),
                (8, 1, 2, false),
                (2, 1, 1, true),
                (3, 1, 1, false),
                (4, 0, 1, false),
            ];
            let bytes: Vec<u8> = specs
                .iter()
                .flat_map(|&(s, y, c, u)| packet(v2, s, y, c, 0, u))
                .collect();
            let obs = TlogReader.read(&profile, &bytes).unwrap();
            assert_eq!(obs.len(), specs.len());
            for (o, expected) in obs.iter().zip([
                "FIRST",
                "FIRST",
                "NEXT_MOD256",
                "NEXT_MOD256",
                "SAME_COUNTER",
                "DISCONTINUITY_AMBIGUOUS",
                "DISCONTINUITY_AMBIGUOUS",
                "NEXT_MOD256",
                "FIRST",
                "UNQUALIFIED_HEADER",
                "FIRST",
                "UNQUALIFIED_HEADER",
            ]) {
                assert_eq!(relation(o), Some(FieldValue::Text(expected.into())));
                assert!(crate::field(o, "MAVLINK.raw_frame_hex").is_some());
            }
            assert_eq!(
                crate::field(&obs[5], "MAVLINK.recorded_sequence_step_mod256"),
                Some(&FieldValue::I64(3))
            );
            assert_eq!(
                crate::field(&obs[6], "MAVLINK.recorded_sequence_step_mod256"),
                Some(&FieldValue::I64(254))
            );
            assert_eq!(
                crate::field(&obs[2], "MAVLINK.previous_record_offset_bytes"),
                Some(&FieldValue::Text("0".into()))
            );
            assert!(crate::field(&obs[10], "MAVLINK.previous_packet_sequence").is_none());
            let mut bad = bytes.clone();
            bad[9] ^= 1; // corrupt known frame/header, no successful partial output
            assert!(TlogReader.read(&profile, &bad).is_err());
        }
        let mut profile = parse_profile(PROFILE, "test").unwrap();
        profile.fields.time = "mavproxy_recorded_us".into();
        profile.default_clock_basis = crate::ClockBasis::Unknown;
        let bytes: Vec<u8> = [(4, 0), (200, 1), (5, 0), (201, 1)]
            .iter()
            .flat_map(|&(seq, tag)| packet(true, seq, 1, 1, tag, false))
            .collect();
        let obs = TlogReader.read(&profile, &bytes).unwrap();
        for (o, expected) in obs
            .iter()
            .zip(["FIRST", "FIRST", "NEXT_MOD256", "NEXT_MOD256"])
        {
            assert_eq!(relation(o), Some(FieldValue::Text(expected.into())));
            assert_eq!(o.clock_basis, crate::ClockBasis::Unknown);
        }
    }

    #[test]
    fn gps_reports_carry_usable_units_unknowns_and_declared_meaning() {
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let profile = parse_profile(CASE_PROFILE, "public").expect("case profile");
        for key in [
            "GPS_RAW_INT.time_usec",
            "GPS_RAW_INT.lat",
            "GPS_RAW_INT.lon",
            "GPS_RAW_INT.vel",
            "GPS_RAW_INT.fix_type",
            "GPS_RAW_INT.satellites_visible",
            "gps_latitude_deg_reported",
            "gps_longitude_deg_reported",
            "gps_ground_speed_m_s_reported",
            "gps_fix_type_reported",
            "gps_satellites_visible_reported",
            "gps_hdop_reported",
            "gps_rtk_status_basis",
            "gps_channel_basis",
            "gps_coordinate_domain_disposition",
        ] {
            let unit = profile
                .field_units
                .get(key)
                .unwrap_or_else(|| panic!("no declared meaning for {key}"));
            assert!(!unit.is_empty(), "{key}");
        }
        let unit = |key: &str| profile.field_units.get(key).cloned().unwrap_or_default();
        assert!(unit("gps_satellites_visible_reported").contains("visible_is_not_satellites_used"));
        assert!(unit("gps_ground_speed_m_s_reported").contains("never_a_3d_air_commanded"));
        assert!(
            unit("gps_latitude_deg_reported")
                .contains("nothing_projected_transformed_or_datum_shifted")
        );
        // The correction link and authentication really are absent from this message; the uncertainty
        // fields are not - they exist in the pinned extension region and are simply not decoded here.
        assert!(
            unit("gps_rtk_status_basis").contains("authentication_are_absent_from_GPS_RAW_INT")
        );
        assert!(unit("gps_rtk_status_basis").contains("not_decoded_or_used_in_this_selected_path"));
        assert!(unit("gps_rtk_status_basis").contains("h_acc_v_acc_vel_acc_hdg_acc"));
        assert!(!unit("gps_rtk_status_basis").contains("no_accuracy_field"));
        assert!(unit("gps_coordinate_domain_disposition").contains("is_not_a_no_fix"));
        assert!(
            unit("gps_latitude_deg_reported").contains("blank_when_the_scaled_value_falls_outside")
        );
        assert!(unit("GPS_RAW_INT.time_usec").contains("never_resolves_it_into_a_utc_claim"));
        assert!(unit("gps_hdop_reported").contains("not_a_measured_error_bound"));

        // A reported RTK float fix with a usable speed: degrees beside the pinned degE7 integers, the
        // cm/s source unit converted once, and the sender's own word for the fix.
        let mut payload = [0u8; 52];
        payload[..8].copy_from_slice(&1_500_000u64.to_le_bytes()); // boot magnitude
        payload[8..12].copy_from_slice(&356_812_345i32.to_le_bytes());
        payload[12..16].copy_from_slice(&(-1_204_567_890i32).to_le_bytes());
        payload[20..22].copy_from_slice(&120u16.to_le_bytes()); // eph hundredths
        payload[24..26].copy_from_slice(&1234u16.to_le_bytes()); // vel cm/s
        payload[28] = 5; // RTK_FLOAT - the value the adopted test does not carry
        payload[29] = 19;
        let rows = TlogReader
            .read(&profile, &framed(24, &payload, true))
            .unwrap();
        let row = &rows[0];
        assert_eq!(row.channel, ChannelId::GpsEkf);
        assert_eq!(row.t_boot_us, Some(1_500_000));
        assert!(row.anchor_unix_us.is_none());
        for (key, value) in [
            ("GPS_RAW_INT.lat", 356_812_345_i64),
            ("GPS_RAW_INT.lon", -1_204_567_890),
            ("GPS_RAW_INT.vel", 1234),
            ("GPS_RAW_INT.fix_type", 5),
            ("GPS_RAW_INT.satellites_visible", 19),
            ("gps_satellites_visible_reported", 19),
            ("MAVLINK.system_id", 42),
            ("MAVLINK.component_id", 3),
        ] {
            assert_eq!(
                crate::field(row, key),
                Some(&FieldValue::I64(value)),
                "{key} must reach the row"
            );
        }
        for (key, value) in [
            ("gps_latitude_deg_reported", 35.681_234_5),
            ("gps_longitude_deg_reported", -120.456_789_0),
            ("gps_ground_speed_m_s_reported", 12.34),
            ("gps_hdop_reported", 1.2),
        ] {
            match crate::field(row, key) {
                Some(FieldValue::F64(seen)) => {
                    assert!((seen - value).abs() < 1e-9, "{key}: {seen} vs {value}");
                }
                other => panic!("{key} must be a number, got {other:?}"),
            }
        }
        assert_eq!(
            crate::field(row, "gps_fix_type_reported"),
            Some(&FieldValue::Text("RTK_FLOAT".into()))
        );
        assert_eq!(
            crate::field(row, "gps_rtk_status_basis"),
            Some(&FieldValue::Text(
                "REPORTED_FIX_TYPE_ONLY_CORRECTION_LINK_BASE_STATION_AND_AUTHENTICATION_ABSENT_FROM_THIS_MESSAGE_WHILE_UNCERTAINTY_EXTENSION_FIELDS_EXIST_BUT_ARE_NOT_DECODED_IN_THIS_PATH"
                    .into()
            ))
        );
        assert_eq!(
            crate::field(row, "gps_coordinate_domain_disposition"),
            Some(&FieldValue::Text("WITHIN_DECLARED_DEGREE_DOMAIN".into()))
        );
        assert_eq!(
            crate::field(row, "gps_channel_basis"),
            Some(&FieldValue::Text(
                "SHARED_CHANNEL_NAME_ONLY_NOT_A_FUSED_OR_EKF_SOLUTION".into()
            ))
        );

        // The pinned unknowns stay blank rather than becoming 655.35 m/s or a 255 satellite count, and
        // an epoch-magnitude timestamp is not offered as a boot time.
        payload[24..26].copy_from_slice(&65535u16.to_le_bytes());
        payload[29] = 255;
        payload[..8].copy_from_slice(&1_700_000_000_000_000u64.to_le_bytes()); // epoch magnitude
        let unknown = TlogReader
            .read(&profile, &framed(24, &payload, true))
            .unwrap();
        let blanked = &unknown[0];
        assert!(blanked.t_boot_us.is_none());
        assert!(blanked.anchor_unix_us.is_none());
        for key in [
            "gps_ground_speed_m_s_reported",
            "gps_satellites_visible_reported",
        ] {
            assert_eq!(
                crate::field(blanked, key),
                Some(&FieldValue::Blank),
                "{key} must stay blank on the pinned unknown"
            );
        }
        // The raw values the sender actually put on the wire are still there.
        assert_eq!(
            crate::field(blanked, "GPS_RAW_INT.vel"),
            Some(&FieldValue::I64(65535))
        );
        assert_eq!(
            crate::field(blanked, "GPS_RAW_INT.satellites_visible"),
            Some(&FieldValue::I64(255))
        );
        // A second authored speed through the same path, with the signed and zero coordinate endpoints
        // that must stay reported values whatever the fix says.
        let mut second = [0u8; 52];
        second[..8].copy_from_slice(&2_000_000u64.to_le_bytes());
        second[8..12].copy_from_slice(&900_000_000i32.to_le_bytes()); // +90 exactly
        second[12..16].copy_from_slice(&(-1_800_000_000i32).to_le_bytes()); // -180 exactly
        second[20..22].copy_from_slice(&65535u16.to_le_bytes()); // eph unknown stays blank
        second[24..26].copy_from_slice(&4567u16.to_le_bytes());
        second[28] = 1; // NO_FIX: a boundary coordinate is still a reported value
        second[29] = 0;
        let endpoints = TlogReader
            .read(&profile, &framed(24, &second, true))
            .unwrap();
        let endpoint = &endpoints[0];
        match crate::field(endpoint, "gps_ground_speed_m_s_reported") {
            Some(FieldValue::F64(seen)) => assert!((seen - 45.67).abs() < 1e-9, "{seen}"),
            other => panic!("second speed must convert, got {other:?}"),
        }
        for (key, value) in [
            ("gps_latitude_deg_reported", 90.0),
            ("gps_longitude_deg_reported", -180.0),
        ] {
            assert_eq!(
                crate::field(endpoint, key),
                Some(&FieldValue::F64(value)),
                "{key} at the domain endpoint must stay a reported value"
            );
        }
        assert_eq!(
            crate::field(endpoint, "gps_coordinate_domain_disposition"),
            Some(&FieldValue::Text("WITHIN_DECLARED_DEGREE_DOMAIN".into()))
        );
        assert_eq!(
            crate::field(endpoint, "gps_fix_type_reported"),
            Some(&FieldValue::Text("NO_FIX".into()))
        );
        assert_eq!(
            crate::field(endpoint, "gps_satellites_visible_reported"),
            Some(&FieldValue::I64(0))
        );
        assert_eq!(
            crate::field(endpoint, "gps_hdop_reported"),
            Some(&FieldValue::Blank)
        );
        // Zero is a reported coordinate like any other, not an absence.
        let mut origin = second;
        origin[8..12].copy_from_slice(&0i32.to_le_bytes());
        origin[12..16].copy_from_slice(&0i32.to_le_bytes());
        let zeroed = TlogReader
            .read(&profile, &framed(24, &origin, true))
            .unwrap();
        for key in ["gps_latitude_deg_reported", "gps_longitude_deg_reported"] {
            assert_eq!(
                crate::field(&zeroed[0], key),
                Some(&FieldValue::F64(0.0)),
                "{key} zero is a reported value"
            );
        }

        // Just outside and extreme: the derived coordinate is withheld with a named disposition, the raw
        // integer is still there, and nothing is clamped or wrapped into a plausible position.
        for (lat, lon, disposition) in [
            (
                900_000_001i32,
                0i32,
                "LATITUDE_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUE_WITHHELD",
            ),
            (
                0,
                -1_800_000_001,
                "LONGITUDE_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUE_WITHHELD",
            ),
            (
                i32::MAX,
                i32::MIN,
                "BOTH_OUTSIDE_DEGREE_DOMAIN_DERIVED_VALUES_WITHHELD",
            ),
        ] {
            let mut outside = second;
            outside[8..12].copy_from_slice(&lat.to_le_bytes());
            outside[12..16].copy_from_slice(&lon.to_le_bytes());
            outside[28] = 6; // an RTK_FIXED claim does not make it a coordinate
            let rows = TlogReader
                .read(&profile, &framed(24, &outside, true))
                .unwrap();
            let refused = &rows[0];
            assert_eq!(
                crate::field(refused, "gps_coordinate_domain_disposition"),
                Some(&FieldValue::Text(disposition.into())),
                "{lat}/{lon}"
            );
            assert_eq!(
                crate::field(refused, "GPS_RAW_INT.lat"),
                Some(&FieldValue::I64(i64::from(lat)))
            );
            assert_eq!(
                crate::field(refused, "GPS_RAW_INT.lon"),
                Some(&FieldValue::I64(i64::from(lon)))
            );
            assert_eq!(
                crate::field(refused, "gps_fix_type_reported"),
                Some(&FieldValue::Text("RTK_FIXED".into()))
            );
            for (key, in_domain) in [
                (
                    "gps_latitude_deg_reported",
                    (-900_000_000..=900_000_000).contains(&lat),
                ),
                (
                    "gps_longitude_deg_reported",
                    (-1_800_000_000..=1_800_000_000).contains(&lon),
                ),
            ] {
                let seen = crate::field(refused, key);
                if in_domain {
                    assert!(matches!(seen, Some(FieldValue::F64(_))), "{key}");
                } else {
                    assert_eq!(seen, Some(&FieldValue::Blank), "{key} must be withheld");
                }
            }
        }

        // Nothing in the row claims accuracy, satellites used, a correction link or an authenticated fix.
        for row in [row, blanked] {
            assert!(!row.fields.iter().any(|(key, _)| key.contains("accuracy")
                || key.contains("satellites_used")
                || key.contains("correction")
                || key.contains("authenticated")
                || key.contains("altitude")));
        }
    }

    #[test]
    fn gps_reported_fix_and_missing_quantities_preserve_raw_values() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        for (fix, satellites, eph, label) in [
            (6u8, 12u8, 150u16, "RTK_FIXED"),
            (8, 0, 0, "PPP"),
            (255, 255, 65535, "UNKNOWN_RETAINED"),
        ] {
            let mut payload = [0u8; 30];
            payload[20..22].copy_from_slice(&eph.to_le_bytes());
            payload[28] = fix;
            payload[29] = satellites;
            let rows = TlogReader
                .read(&profile, &framed(24, &payload, false))
                .unwrap();
            let row = &rows[0];
            assert_eq!(
                crate::field(row, "GPS_RAW_INT.fix_type"),
                Some(&FieldValue::I64(i64::from(fix)))
            );
            assert_eq!(
                crate::field(row, "gps_fix_type_reported"),
                Some(&FieldValue::Text(label.into()))
            );
            assert_eq!(
                crate::field(row, "gps_satellites_visible_reported"),
                Some(&if satellites == 255 {
                    FieldValue::Blank
                } else {
                    FieldValue::I64(i64::from(satellites))
                })
            );
            assert_eq!(
                crate::field(row, "gps_hdop_reported"),
                Some(&if eph == 65535 {
                    FieldValue::Blank
                } else {
                    FieldValue::F64(f64::from(eph) / 100.0)
                })
            );
        }
    }

    #[test]
    fn video_stream_reports_preserve_status_without_inventing_delivery() {
        let mut profile = parse_profile(PROFILE, "test").unwrap();
        profile.fields.time = "host_recorded_us".into();
        profile.default_clock_basis = crate::ClockBasis::Unknown;
        for (rate, bitrate, flags, stream) in [
            (29.97_f32, 4_000_000_u32, 1_u16, 1_u8),
            (60.0, 12_000_000, 0x8006, 2),
        ] {
            let mut payload = [0u8; 20];
            payload[..4].copy_from_slice(&rate.to_le_bytes());
            payload[4..8].copy_from_slice(&bitrate.to_le_bytes());
            payload[8..10].copy_from_slice(&flags.to_le_bytes());
            payload[10..12].copy_from_slice(&1920u16.to_le_bytes());
            payload[12..14].copy_from_slice(&1080u16.to_le_bytes());
            payload[14..16].copy_from_slice(&90u16.to_le_bytes());
            payload[16..18].copy_from_slice(&75u16.to_le_bytes());
            payload[18] = stream;
            payload[19] = 2;
            let bytes = framed(270, &payload, true);
            let rows = TlogReader.read(&profile, &bytes).unwrap();
            assert_eq!(rows.len(), 1);
            let row = &rows[0];
            assert_eq!(row.channel, ChannelId::Event);
            assert_eq!(row.clock_basis, crate::ClockBasis::Unknown);
            assert!(row.t_boot_us.is_none());
            assert!(row.anchor_unix_us.is_none());
            assert_eq!(
                crate::field(row, "video_stream_framerate_hz_reported"),
                Some(&FieldValue::F64(f64::from(rate)))
            );
            assert_eq!(
                crate::field(row, "video_stream_bitrate_bits_s_reported"),
                Some(&FieldValue::I64(i64::from(bitrate)))
            );
            assert_eq!(
                crate::field(row, "video_stream_running_reported"),
                Some(&FieldValue::I64(i64::from(flags & 1 != 0)))
            );
            assert_eq!(
                crate::field(row, "video_stream_unknown_flag_bits"),
                Some(&FieldValue::I64(i64::from(flags & !7)))
            );
            assert_eq!(
                crate::field(row, "video_stream_id_raw"),
                Some(&FieldValue::I64(i64::from(stream)))
            );
            let mut corrupt = bytes.clone();
            corrupt[20] ^= 1;
            assert!(TlogReader.read(&profile, &corrupt).is_err());
            for invalid in [f32::NAN, f32::INFINITY, -1.0] {
                payload[..4].copy_from_slice(&invalid.to_le_bytes());
                assert!(
                    TlogReader
                        .read(&profile, &framed(270, &payload, true))
                        .is_err()
                );
            }
        }
        let zero = TlogReader.read(&profile, &framed(270, &[0], true)).unwrap();
        assert_eq!(
            crate::field(&zero[0], "video_stream_id_basis"),
            Some(&FieldValue::Text("UNQUALIFIED_ZERO".into()))
        );
        assert_eq!(
            crate::field(&zero[0], "video_stream_camera_id_basis"),
            Some(&FieldValue::Text("SENDER_OR_UNAVAILABLE_EXTENSION".into()))
        );
        assert!(
            TlogReader
                .read(&profile, &framed(270, &[0; 21], true))
                .is_err()
        );
    }

    /// 全 7 field が pin した offset 通りに raw で出ること、sentinel を保持すること、
    /// そして MAV1/MAV2 と長さ拒否が既存の guard のまま効くこと。
    #[test]
    fn radio_status_carries_every_pinned_field_with_raw_values_and_named_unknowns() {
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let profile = parse_profile(CASE_PROFILE, "public").expect("case profile");
        // rxerrors=513 u16@0, fixed=1029 u16@2, rssi=190@4, remrssi=185@5, txbuf=93@6,
        // noise=40@7, remnoise=42@8 -- pinned pack() offsets, little endian.
        let payload = [1u8, 2, 5, 4, 190, 185, 93, 40, 42];
        for v2 in [false, true] {
            let observations = TlogReader
                .read(&profile, &framed(109, &payload, v2))
                .expect("RADIO_STATUS decodes under both framings");
            assert_eq!(observations.len(), 1);
            let o = &observations[0];
            assert_eq!(o.channel, ChannelId::LinkStats);
            for (name, expected) in [
                ("RADIO_STATUS.rxerrors", 513),
                ("RADIO_STATUS.fixed", 1029),
                ("RADIO_STATUS.rssi", 190),
                ("RADIO_STATUS.remrssi", 185),
                ("RADIO_STATUS.txbuf", 93),
                ("RADIO_STATUS.noise", 40),
                ("RADIO_STATUS.remnoise", 42),
            ] {
                assert_eq!(
                    crate::field(o, name),
                    Some(&FieldValue::I64(expected)),
                    "{name} must decode at its pinned offset under v2={v2}"
                );
            }
        }
        // UINT8_MAX is the dialect's invalid/unknown value: retained as the reported number,
        // never blanked and never turned into a link-health verdict.
        let unknown = [0u8, 0, 0, 0, 255, 255, 0, 255, 255];
        let observations = TlogReader
            .read(&profile, &framed(109, &unknown, true))
            .expect("a sentinel-bearing report is still a report");
        let o = &observations[0];
        for name in [
            "RADIO_STATUS.rssi",
            "RADIO_STATUS.remrssi",
            "RADIO_STATUS.noise",
            "RADIO_STATUS.remnoise",
        ] {
            assert_eq!(crate::field(o, name), Some(&FieldValue::I64(255)), "{name}");
        }
        assert!(
            !o.stale,
            "a device-dependent sentinel is not a staleness finding"
        );
        // Length: MAVLink1 requires exactly the pinned 9 bytes, so a short payload is refused by
        // the existing rule. Under MAVLink2 a truncated trailing zero is legal wire form, so the
        // same short payload is accepted and the missing last byte reads as the zero it encodes --
        // that is the spec, not a silent loss. Both existing behaviours are reused, not re-written.
        assert!(
            TlogReader
                .read(&profile, &framed(109, &payload[..8], false))
                .is_err(),
            "MAVLink1 must hold the exact pinned length"
        );
        let truncated = TlogReader
            .read(&profile, &framed(109, &payload[..8], true))
            .expect("MAVLink2 trailing-zero truncation is legal");
        assert_eq!(
            crate::field(&truncated[0], "RADIO_STATUS.remnoise"),
            Some(&FieldValue::I64(0)),
            "a truncated trailing byte is the zero it encodes"
        );
        assert_eq!(
            crate::field(&truncated[0], "RADIO_STATUS.noise"),
            Some(&FieldValue::I64(40))
        );
        // Every decoded field declares its meaning, with the refusals this message invites.
        let units = &profile.field_units;
        for key in [
            "RADIO_STATUS.rxerrors",
            "RADIO_STATUS.fixed",
            "RADIO_STATUS.rssi",
            "RADIO_STATUS.remrssi",
            "RADIO_STATUS.txbuf",
            "RADIO_STATUS.noise",
            "RADIO_STATUS.remnoise",
        ] {
            assert!(units.contains_key(key), "{key} must declare its meaning");
        }
        let fixed = &units["RADIO_STATUS.fixed"];
        assert!(
            fixed.contains("ERROR_CORRECTED"),
            "fixed is corrected packets"
        );
        assert!(
            fixed.contains("NOT_a_count_of_lost_dropped_or_failed_packets"),
            "fixed must not be read as loss"
        );
        for key in ["RADIO_STATUS.rssi", "RADIO_STATUS.remrssi"] {
            assert!(
                units[key].contains("DEVICE_DEPENDENT") || units[key].contains("device_dependent")
            );
            assert!(units[key].contains("dBm"), "the dBm refusal must be stated");
        }
        assert!(units["RADIO_STATUS.txbuf"].contains("REMAINING_FREE"));
        assert!(units["RADIO_STATUS.txbuf"].contains("never_a_throughput"));
        assert!(units["RADIO_STATUS.noise"].contains("SIK_RADIOS_ONLY"));
        assert!(units["RADIO_STATUS.noise"].contains("NOT_applied_as_a_conversion"));
    }

    #[test]
    fn camera_and_stream_reports_carry_declared_meaning_and_named_unknowns() {
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let profile = parse_profile(CASE_PROFILE, "public").expect("case profile");
        for key in [
            "camera_image_status_raw",
            "camera_image_status_reported",
            "camera_video_status_reported",
            "camera_recording_time_status",
            "camera_recording_time_s_reported",
            "camera_available_capacity_mib_raw",
            "camera_available_capacity_bytes_reported",
            "camera_capacity_status",
            "camera_image_count_raw",
            "camera_image_count_status",
            "camera_image_interval_s_reported",
            "camera_id_basis",
            "video_stream_flags_raw",
            "video_stream_unknown_flag_bits",
            "video_stream_running_reported",
            "video_stream_thermal_reported",
            "video_stream_thermal_range_capable_reported",
            "video_stream_framerate_hz_reported",
            "video_stream_bitrate_bits_s_reported",
            "video_stream_width_pixels_reported",
            "video_stream_height_pixels_reported",
            "video_stream_rotation_clockwise_deg_reported",
            "video_stream_hfov_deg_reported",
            "video_stream_id_basis",
            "video_stream_camera_id_basis",
        ] {
            let unit = profile
                .field_units
                .get(key)
                .unwrap_or_else(|| panic!("no declared meaning for {key}"));
            assert!(!unit.is_empty(), "{key}");
        }
        let unit = |key: &str| profile.field_units.get(key).cloned().unwrap_or_default();
        // The statements a reader of these numbers has to have.
        assert!(unit("camera_recording_time_s_reported").contains("never_a_timestamp"));
        assert!(unit("camera_image_count_status").contains("truncated_mav2_frame"));
        assert!(
            unit("camera_available_capacity_bytes_reported").contains("never_measured_free_space")
        );
        assert!(unit("camera_id_basis").contains("never_an_authenticated_camera"));
        assert!(unit("video_stream_running_reported").contains("not_an_online_connection"));
        assert!(
            unit("video_stream_framerate_hz_reported").contains("evidence_about_dropped_frames")
        );
        // The pinned enumerator name and its own wording are both kept, because they disagree.
        assert!(
            unit("video_stream_thermal_range_capable_reported")
                .contains("VIDEO_STREAM_STATUS_FLAGS_THERMAL_RANGE_ENABLED")
        );

        // A 262 report: the still-capture status the adopted tests never read, with its raw code, the
        // capacity status text and the camera id basis.
        let mut payload = [0u8; 23];
        payload[..4].copy_from_slice(&7_000u32.to_le_bytes());
        payload[4..8].copy_from_slice(&0.5f32.to_le_bytes());
        payload[8..12].copy_from_slice(&0u32.to_le_bytes()); // the pinned zero sentinel
        payload[12..16].copy_from_slice(&(-3.5f32).to_le_bytes());
        payload[16] = 2; // interval set but idle
        payload[17] = 0; // idle
        payload[18..22].copy_from_slice(&0i32.to_le_bytes());
        payload[22] = 5;
        let rows = TlogReader
            .read(&profile, &framed(262, &payload, true))
            .unwrap();
        let row = &rows[0];
        assert_eq!(row.channel, ChannelId::Event);
        assert_eq!(row.t_boot_us, Some(7_000_000));
        assert!(row.anchor_unix_us.is_none());
        for (key, value) in [
            ("camera_image_status_reported", "INTERVAL_IDLE"),
            ("camera_video_status_reported", "IDLE"),
            ("camera_recording_time_status", "NOT_PROVIDED"),
            ("camera_capacity_status", "UNQUALIFIED_NEGATIVE"),
            ("camera_image_count_status", "ZERO_OR_EXTENSION_UNAVAILABLE"),
            ("camera_id_basis", "ATTACHED_CAMERA_REPORTED"),
        ] {
            assert_eq!(
                crate::field(row, key),
                Some(&FieldValue::Text(value.into())),
                "{key}"
            );
        }
        assert_eq!(
            crate::field(row, "camera_image_status_raw"),
            Some(&FieldValue::I64(2))
        );
        // A negative capacity, the zero sentinel and a zero count yield no quantity at all.
        for key in [
            "camera_available_capacity_bytes_reported",
            "camera_recording_time_s_reported",
            "camera_image_count_reported",
        ] {
            assert!(crate::field(row, key).is_none(), "{key} must stay absent");
        }
        // A status number the pinned dialect does not name stays named UNKNOWN, never folded to idle.
        payload[16] = 9;
        payload[17] = 4;
        let unknown = TlogReader
            .read(&profile, &framed(262, &payload, true))
            .unwrap();
        for key in [
            "camera_image_status_reported",
            "camera_video_status_reported",
        ] {
            assert_eq!(
                crate::field(&unknown[0], key),
                Some(&FieldValue::Text("UNKNOWN".into())),
                "{key}"
            );
        }

        // A 270 report: the declared dimensions, rotation, field of view and thermal bits that the
        // adopted test leaves unasserted, beside the unknown bits it does cover.
        let mut stream = [0u8; 20];
        stream[..4].copy_from_slice(&25.0f32.to_le_bytes());
        stream[4..8].copy_from_slice(&4_000_000u32.to_le_bytes());
        stream[8..10].copy_from_slice(&0x0107u16.to_le_bytes()); // running+thermal+range, bit 8 unknown
        stream[10..12].copy_from_slice(&1920u16.to_le_bytes());
        stream[12..14].copy_from_slice(&1080u16.to_le_bytes());
        stream[14..16].copy_from_slice(&90u16.to_le_bytes());
        stream[16..18].copy_from_slice(&63u16.to_le_bytes());
        stream[18] = 2;
        stream[19] = 4;
        let stream_rows = TlogReader
            .read(&profile, &framed(270, &stream, true))
            .unwrap();
        let stream_row = &stream_rows[0];
        assert_eq!(stream_row.channel, ChannelId::Event);
        assert!(stream_row.t_boot_us.is_none()); // 270 carries no time field at all
        for (key, value) in [
            ("video_stream_width_pixels_reported", 1920_i64),
            ("video_stream_height_pixels_reported", 1080),
            ("video_stream_rotation_clockwise_deg_reported", 90),
            ("video_stream_hfov_deg_reported", 63),
            ("video_stream_running_reported", 1),
            ("video_stream_thermal_reported", 1),
            ("video_stream_thermal_range_capable_reported", 1),
            ("video_stream_unknown_flag_bits", 0x0100),
            ("video_stream_id_raw", 2),
            ("video_stream_camera_id_raw", 4),
        ] {
            assert_eq!(
                crate::field(stream_row, key),
                Some(&FieldValue::I64(value)),
                "{key}"
            );
        }
        // Nothing in either report claims a delivered stream, a stored file or a measured cadence.
        for row in [row, stream_row] {
            assert!(!row.fields.iter().any(|(key, _)| key.contains("dropped")
                || key.contains("delivered")
                || key.contains("stored")
                || key.contains("online")));
        }
    }

    #[test]
    fn camera_reports_reuse_frame_clock_without_claiming_recording_success() {
        let mut profile = parse_profile(PROFILE, "test").unwrap();
        profile.fields.time = "host_recorded_us".into();
        profile.default_clock_basis = crate::ClockBasis::Unknown;
        assert_eq!(crc_extra(262), Some(12));
        for (interval, capacity, count) in [(1.5_f32, 1024.25_f32, 12_i32), (0.0, 0.5, 314)] {
            let mut payload = [0u8; 23];
            payload[..4].copy_from_slice(&1234u32.to_le_bytes());
            payload[4..8].copy_from_slice(&interval.to_le_bytes());
            payload[8..12].copy_from_slice(&2345u32.to_le_bytes());
            payload[12..16].copy_from_slice(&capacity.to_le_bytes());
            payload[16] = 3;
            payload[17] = 1;
            payload[18..22].copy_from_slice(&count.to_le_bytes());
            payload[22] = 2;
            let bytes = framed(262, &payload, true);
            let rows = TlogReader.read(&profile, &bytes).unwrap();
            let row = &rows[0];
            assert_eq!(rows.len(), 1);
            assert_eq!(row.channel, ChannelId::Event);
            assert_eq!(row.t_boot_us, Some(1_234_000));
            assert_eq!(row.clock_basis, crate::ClockBasis::Unknown);
            assert!(row.anchor_unix_us.is_none());
            for (field, value) in [
                ("camera_image_interval_s_reported", f64::from(interval)),
                (
                    "camera_available_capacity_bytes_reported",
                    f64::from(capacity) * 1_048_576.,
                ),
                ("camera_recording_time_s_reported", 2.345),
            ] {
                assert_eq!(crate::field(row, field), Some(&FieldValue::F64(value)));
            }
            assert_eq!(
                crate::field(row, "camera_image_count_reported"),
                Some(&FieldValue::I64(i64::from(count)))
            );
            assert_eq!(
                crate::field(row, "camera_video_status_reported"),
                Some(&FieldValue::Text("CAPTURING".into()))
            );
            assert!(crate::field(row, "MAVLINK.raw_frame_hex").is_some());
            assert!(
                TlogReader
                    .read(&profile, &bytes[..bytes.len() - 1])
                    .is_err()
            );
            let mut corrupt = bytes;
            *corrupt.last_mut().unwrap() ^= 1;
            assert!(TlogReader.read(&profile, &corrupt).is_err());
            payload[16] = 255;
            payload[17] = 99;
            payload[22] = 255;
            payload[18..22].copy_from_slice(&(-1i32).to_le_bytes());
            payload[12..16].copy_from_slice(&(-1f32).to_le_bytes());
            let row = TlogReader
                .read(&profile, &framed(262, &payload, true))
                .unwrap()
                .remove(0);
            assert_eq!(
                crate::field(&row, "camera_video_status_reported"),
                Some(&FieldValue::Text("UNKNOWN".into()))
            );
            assert!(crate::field(&row, "camera_image_count_reported").is_none());
            assert!(crate::field(&row, "camera_available_capacity_bytes_reported").is_none());
            for (offset, value) in [(4, -0.1f32), (4, f32::NAN), (12, f32::INFINITY)] {
                let mut invalid = payload;
                invalid[offset..offset + 4].copy_from_slice(&value.to_le_bytes());
                assert!(
                    TlogReader
                        .read(&profile, &framed(262, &invalid, true))
                        .is_err()
                );
            }
        }
        let row = TlogReader
            .read(&profile, &framed(262, &[0], true))
            .unwrap()
            .remove(0);
        assert_eq!(
            crate::field(&row, "camera_image_count_status"),
            Some(&FieldValue::Text("ZERO_OR_EXTENSION_UNAVAILABLE".into()))
        );
        assert!(crate::field(&row, "camera_recording_time_s_reported").is_none());
        assert!(crate::field(&row, "camera_image_count_reported").is_none());
        assert!(
            TlogReader
                .read(&profile, &framed(262, &[0; 24], true))
                .is_err()
        );
    }

    #[test]
    fn mavproxy_tagged_clock_reuses_frames_without_treating_tag_as_time() {
        let p = parse_profile(
            include_str!("../../../profiles/declared/tlog-state/mavproxy-recorded-profile.toml"),
            "test",
        )
        .unwrap();
        for (v2, voltage) in [(false, 12300_u16), (true, 24600)] {
            let mut payload = [0_u8; 31];
            payload[14..16].copy_from_slice(&voltage.to_le_bytes());
            payload[16..18].copy_from_slice(&(-120_i16).to_le_bytes());
            payload[30] = 50;
            let mut bytes = Vec::new();
            for tag in [3_u64, 0, 2, 1] {
                let mut frame = framed(1, &payload, v2);
                frame[..8].copy_from_slice(&(1_700_000_000_123_456_u64 | tag).to_be_bytes());
                bytes.extend(frame);
            }
            let rows = TlogReader.read(&p, &bytes).unwrap();
            assert_eq!(rows.len(), 4);
            for (row, tag) in rows.iter().zip([3_u64, 0, 2, 1]) {
                assert_eq!(row.t_ms, 1_700_000_000_123);
                assert_eq!(row.clock_basis, crate::ClockBasis::Unknown);
                assert!(row.anchor_unix_us.is_none());
                assert_eq!(
                    crate::field(row, "MAVLINK.host_recorded_us"),
                    Some(&FieldValue::Text("1700000000123456".into()))
                );
                assert_eq!(
                    crate::field(row, "MAVLINK.mavproxy_link_tag"),
                    Some(&FieldValue::I64(tag as i64))
                );
                assert_eq!(
                    crate::field(row, "MAVLINK.mavproxy_recorded_word"),
                    Some(&FieldValue::Text(
                        (1_700_000_000_123_456_u64 | tag).to_string()
                    ))
                );
                assert_eq!(
                    crate::field(row, "battery_voltage_v"),
                    Some(&FieldValue::F64(f64::from(voltage) / 1000.))
                );
                assert!(crate::field(row, "MAVLINK.raw_frame_hex").is_some());
            }
            assert!(TlogReader.read(&p, &bytes[..bytes.len() - 1]).is_err());
        }
        let mut wrong = p;
        wrong.default_clock_basis = crate::ClockBasis::HostReceived;
        assert!(TlogReader.read(&wrong, &[]).is_err());
    }

    #[test]
    fn explicit_gcs_recorded_clock_preserves_units_without_receipt_or_anchor_claim() {
        let mut p = parse_profile(PROFILE, "test").unwrap();
        p.fields.time = "host_recorded_us".into();
        p.default_clock_basis = crate::ClockBasis::Unknown;
        for (v2, millivolts) in [(false, 12_300_u16), (true, 24_600)] {
            let mut payload = [0_u8; 31];
            payload[14..16].copy_from_slice(&millivolts.to_le_bytes());
            payload[16..18].copy_from_slice(&120_i16.to_le_bytes());
            payload[30] = 50;
            let mut bytes = framed(1, &payload, v2);
            let mut time = 1_700_000_000_000_000_u64.to_le_bytes().to_vec();
            time.extend_from_slice(&42_u32.to_le_bytes());
            bytes.extend(framed(2, &time, v2));
            let rows = TlogReader.read(&p, &bytes).unwrap();
            assert_eq!(rows.len(), 2);
            assert_eq!(
                crate::field(&rows[0], "battery_voltage_v"),
                Some(&FieldValue::F64(f64::from(millivolts) / 1000.0))
            );
            for row in &rows {
                assert_eq!(row.clock_basis, crate::ClockBasis::Unknown);
                assert_eq!(row.t_ms, 1_700_000_000_123);
                assert!(row.anchor_unix_us.is_none());
                assert!(crate::field(row, "MAVLINK.host_received_us").is_none());
                assert_eq!(
                    crate::field(row, "MAVLINK.host_recorded_us"),
                    Some(&FieldValue::Text("1700000000123456".into()))
                );
                assert_eq!(
                    crate::field(row, "MAVLINK.direction"),
                    Some(&FieldValue::Text("UNKNOWN_NOT_ENCODED_IN_RECORD".into()))
                );
            }
            assert!(crate::field(&rows[1], "SYSTEM_TIME.time_unix_usec").is_some());
            assert!(TlogReader.read(&p, &bytes[..bytes.len() - 1]).is_err());
        }
        p.default_clock_basis = crate::ClockBasis::HostReceived;
        assert!(TlogReader.read(&p, &[]).is_err());
        p.default_clock_basis = crate::ClockBasis::Unknown;
        p.fields.time = "host_us".into();
        assert!(TlogReader.read(&p, &[]).is_err());
    }

    #[test]
    fn scaled_imu_instances_reuse_units_and_keep_temperature_uncertainty() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        for (id, index, crc) in [(26, 1, 170), (116, 2, 76), (129, 3, 46)] {
            assert_eq!(crc_extra(id), Some(crc));
            for sample in [1000i16, -2000] {
                let mut payload = [0u8; 24];
                payload[..4].copy_from_slice(&1234u32.to_le_bytes());
                for offset in (4..22).step_by(2) {
                    payload[offset..offset + 2].copy_from_slice(&sample.to_le_bytes());
                }
                for v2 in [false, true] {
                    for temperature in [0i16, 1, -500, 2000] {
                        payload[22..].copy_from_slice(&temperature.to_le_bytes());
                        let selected = if v2 { &payload[..] } else { &payload[..22] };
                        let rows = TlogReader
                            .read(&profile, &framed(id, selected, v2))
                            .unwrap();
                        assert_eq!(rows.len(), 1);
                        assert_eq!(rows[0].t_boot_us, Some(1_234_000));
                        assert_eq!(
                            crate::field(&rows[0], "imu_sensor_index_reported"),
                            Some(&FieldValue::I64(index))
                        );
                        for (quantity, scale) in [
                            ("acceleration_m_s2", 9.80665 / 1000.0),
                            ("angular_velocity_rad_s", 0.001),
                            ("magnetic_field_t", 1e-7),
                        ] {
                            for axis in ["x", "y", "z"] {
                                assert_eq!(
                                    crate::field(
                                        &rows[0],
                                        &format!("scaled_imu_{quantity}_{axis}")
                                    ),
                                    Some(&FieldValue::F64(sample as f64 * scale))
                                );
                            }
                        }
                        let expected = if !v2 || temperature == 0 || temperature == 1 {
                            FieldValue::Blank
                        } else {
                            FieldValue::F64(temperature as f64 / 100.0 + 273.15)
                        };
                        assert_eq!(crate::field(&rows[0], "imu_temperature_k"), Some(&expected));
                        assert!(rows[0].anchor_unix_us.is_none());
                    }
                }
                payload[22..].copy_from_slice(&(-27316i16).to_le_bytes());
                assert!(
                    TlogReader
                        .read(&profile, &framed(id, &payload, true))
                        .is_err()
                );
                assert!(
                    TlogReader
                        .read(&profile, &framed(id, &[0; 25], true))
                        .is_err()
                );
                assert!(
                    TlogReader
                        .read(&profile, &framed(id, &[0; 21], false))
                        .is_err()
                );
            }
        }
    }

    #[test]
    fn pressure_instances_share_units_without_inventing_altitude_or_missing_temperature() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        for (id, index, crc) in [(29, 1, 115), (137, 2, 195), (143, 3, 131)] {
            assert_eq!(crc_extra(id), Some(crc));
            for (absolute, differential, temperature) in
                [(1013.25f32, -2.5f32, 2000i16), (900.0, 0.0, -500)]
            {
                let mut payload = [0u8; 16];
                payload[..4].copy_from_slice(&1234u32.to_le_bytes());
                payload[4..8].copy_from_slice(&absolute.to_le_bytes());
                payload[8..12].copy_from_slice(&differential.to_le_bytes());
                payload[12..14].copy_from_slice(&temperature.to_le_bytes());
                for v2 in [false, true] {
                    for extra in [0i16, 1, -100, 2500] {
                        payload[14..].copy_from_slice(&extra.to_le_bytes());
                        let selected = if v2 { &payload[..] } else { &payload[..14] };
                        let rows = TlogReader
                            .read(&profile, &framed(id, selected, v2))
                            .unwrap();
                        assert_eq!(rows.len(), 1);
                        assert_eq!(rows[0].t_boot_us, Some(1_234_000));
                        assert_eq!(
                            crate::field(&rows[0], "pressure_sensor_index_reported"),
                            Some(&FieldValue::I64(index))
                        );
                        assert_eq!(
                            crate::field(&rows[0], "pressure_absolute_pa"),
                            Some(&FieldValue::F64(absolute as f64 * 100.0))
                        );
                        assert_eq!(
                            crate::field(&rows[0], "pressure_differential_pa"),
                            Some(&FieldValue::F64(differential as f64 * 100.0))
                        );
                        assert_eq!(
                            crate::field(&rows[0], "pressure_temperature_k"),
                            Some(&FieldValue::F64(temperature as f64 / 100.0 + 273.15))
                        );
                        let expected = if !v2 || extra == 0 || extra == 1 {
                            FieldValue::Blank
                        } else {
                            FieldValue::F64(extra as f64 / 100.0 + 273.15)
                        };
                        assert_eq!(
                            crate::field(&rows[0], "differential_temperature_k"),
                            Some(&expected)
                        );
                        assert!(rows[0].anchor_unix_us.is_none());
                    }
                }
                for offset in [4, 8] {
                    let mut bad = payload;
                    bad[offset..offset + 4].copy_from_slice(&f32::NAN.to_le_bytes());
                    assert!(TlogReader.read(&profile, &framed(id, &bad, true)).is_err());
                }
                for offset in [12, 14] {
                    let mut bad = payload;
                    bad[offset..offset + 2].copy_from_slice(&(-27316i16).to_le_bytes());
                    assert!(TlogReader.read(&profile, &framed(id, &bad, true)).is_err());
                }
                assert!(
                    TlogReader
                        .read(&profile, &framed(id, &[0; 17], true))
                        .is_err()
                );
                assert!(
                    TlogReader
                        .read(&profile, &framed(id, &[0; 13], false))
                        .is_err()
                );
            }
        }
    }

    #[test]
    fn recorded_distance_preserves_units_quality_and_source_without_world_transform() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = [0u8; 39];
        payload[..4].copy_from_slice(&1234u32.to_le_bytes());
        payload[4..6].copy_from_slice(&20u16.to_le_bytes());
        payload[6..8].copy_from_slice(&1000u16.to_le_bytes());
        payload[8..10].copy_from_slice(&125u16.to_le_bytes());
        payload[11] = 7;
        payload[12] = 250; // Unknown direction code is preserved, not rotated.
        payload[13] = 25;
        payload[14..18].copy_from_slice(&0.5f32.to_le_bytes());
        payload[22..26].copy_from_slice(&1.0f32.to_le_bytes());
        payload[38] = 75;
        for v2 in [false, true] {
            let input = if v2 { &payload[..] } else { &payload[..14] };
            let rows = TlogReader.read(&profile, &framed(132, input, v2)).unwrap();
            assert_eq!(rows[0].t_boot_us, Some(1_234_000));
            for (name, value) in [
                ("reported_distance_m", 1.25),
                ("min_distance_m", 0.2),
                ("variance_m2", 0.0025),
            ] {
                assert_eq!(
                    crate::field(&rows[0], &format!("DISTANCE_SENSOR.{name}")),
                    Some(&FieldValue::F64(value))
                );
            }
            assert_eq!(
                crate::field(&rows[0], "DISTANCE_SENSOR.sensor_id"),
                Some(&FieldValue::I64(7))
            );
            assert_eq!(
                crate::field(&rows[0], "DISTANCE_SENSOR.orientation_code"),
                Some(&FieldValue::I64(250))
            );
            assert_eq!(
                crate::field(&rows[0], "DISTANCE_SENSOR.horizontal_fov_rad"),
                Some(&if v2 {
                    FieldValue::F64(0.5)
                } else {
                    FieldValue::Blank
                })
            );
        }
        payload[13] = 255;
        payload[38] = 1;
        let rows = TlogReader
            .read(&profile, &framed(132, &payload, true))
            .unwrap();
        assert_eq!(
            crate::field(&rows[0], "DISTANCE_SENSOR.variance_m2"),
            Some(&FieldValue::Blank)
        );
        assert_eq!(
            crate::field(&rows[0], "DISTANCE_SENSOR.range_state"),
            Some(&FieldValue::Text("INVALID_SIGNAL".into()))
        );
        payload[38] = 0;
        payload[8..10].copy_from_slice(&1100u16.to_le_bytes());
        let rows = TlogReader
            .read(&profile, &framed(132, &payload, true))
            .unwrap();
        assert_eq!(
            crate::field(&rows[0], "DISTANCE_SENSOR.range_state"),
            Some(&FieldValue::Text("OUTSIDE_DECLARED_RANGE".into()))
        );
        for (offset, value) in [(38, 101), (14, 255)] {
            let mut invalid = payload;
            invalid[offset] = value;
            if offset == 14 {
                invalid[14..18].copy_from_slice(&f32::NAN.to_le_bytes());
            }
            assert!(
                TlogReader
                    .read(&profile, &framed(132, &invalid, true))
                    .is_err()
            );
        }
        assert!(
            TlogReader
                .read(&profile, &framed(132, &[0; 40], true))
                .is_err()
        );
        assert!(TlogReader.read(&profile, &framed(132, &[1], true)).is_ok());
        assert!(
            TlogReader
                .read(&profile, &framed(132, &[1], false))
                .is_err()
        );
        let mut corrupt = framed(132, &payload, true);
        *corrupt.last_mut().unwrap() ^= 1;
        assert!(TlogReader.read(&profile, &corrupt).is_err());
    }

    #[test]
    fn motion_messages_preserve_units_frames_and_boot_time() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = 1234u32.to_le_bytes().to_vec();
        for value in [0.25f32, -0.5, 1.0, 2.0, -3.0, 4.0] {
            payload.extend_from_slice(&value.to_le_bytes());
        }
        for id in [30, 32] {
            for v2 in [false, true] {
                let rows = TlogReader
                    .read(&profile, &framed(id, &payload, v2))
                    .unwrap();
                assert_eq!(rows[0].t_boot_us, Some(1_234_000));
                assert_eq!(rows[0].clock_basis, crate::ClockBasis::HostReceived);
                let key = if id == 30 {
                    "ATTITUDE.roll_rad"
                } else {
                    "LOCAL_POSITION_NED.north_m"
                };
                assert_eq!(crate::field(&rows[0], key), Some(&FieldValue::F64(0.25)));
            }
            assert!(TlogReader.read(&profile, &framed(id, &[1], true)).is_ok());
            assert!(TlogReader.read(&profile, &framed(id, &[1], false)).is_err());
            assert!(
                TlogReader
                    .read(&profile, &framed(id, &[0; 29], true))
                    .is_err()
            );
            let mut invalid = payload.clone();
            invalid[4..8].copy_from_slice(&f32::NAN.to_le_bytes());
            assert!(
                TlogReader
                    .read(&profile, &framed(id, &invalid, true))
                    .is_err()
            );
            let mut corrupt = framed(id, &payload, true);
            *corrupt.last_mut().unwrap() ^= 1;
            assert!(TlogReader.read(&profile, &corrupt).is_err());
        }
    }

    #[test]
    fn battery_status_preserves_units_missing_slots_and_multiple_ids() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = [0u8; 54];
        payload[..4].copy_from_slice(&1250i32.to_le_bytes());
        payload[4..8].copy_from_slice(&36i32.to_le_bytes());
        payload[8..10].copy_from_slice(&2500i16.to_le_bytes());
        for index in 0..10 {
            payload[10 + index * 2..12 + index * 2].copy_from_slice(&65535u16.to_le_bytes());
        }
        payload[10..12].copy_from_slice(&12000u16.to_le_bytes());
        payload[30..32].copy_from_slice(&250i16.to_le_bytes());
        payload[35] = 75;
        payload[36..40].copy_from_slice(&60i32.to_le_bytes());
        payload[40] = 5;
        payload[41..43].copy_from_slice(&1u16.to_le_bytes());
        for (id, v2) in [(1, false), (2, true)] {
            payload[32] = id;
            let bytes = if v2 { &payload[..] } else { &payload[..36] };
            let rows = TlogReader.read(&profile, &framed(147, bytes, v2)).unwrap();
            assert_eq!(
                crate::field(&rows[0], "battery_id_reported"),
                Some(&FieldValue::I64(id.into()))
            );
            for (name, expected) in [
                ("battery_consumed_ah", 1.25),
                ("battery_consumed_j", 3600.0),
                ("battery_current_a", 2.5),
                ("battery_temperature_k", 298.15),
                ("battery_remaining_fraction", 0.75),
                ("battery_voltage_slot_v_1", 12.0),
            ] {
                assert_eq!(
                    crate::field(&rows[0], name),
                    Some(&FieldValue::F64(expected))
                );
            }
            assert_eq!(
                crate::field(&rows[0], "battery_voltage_slot_v_2"),
                Some(&FieldValue::Blank)
            );
            assert_eq!(
                crate::field(&rows[0], "battery_voltage_slot_v_11"),
                Some(&FieldValue::Blank)
            );
            assert_eq!(rows[0].clock_basis, crate::ClockBasis::HostReceived);
        }
        payload[..8].fill(255);
        payload[8..10].copy_from_slice(&32767i16.to_le_bytes());
        payload[30..32].copy_from_slice(&(-1i16).to_le_bytes());
        payload[35] = 255;
        let rows = TlogReader
            .read(&profile, &framed(147, &payload, true))
            .unwrap();
        for name in [
            "battery_current_a",
            "battery_consumed_ah",
            "battery_consumed_j",
            "battery_temperature_k",
            "battery_remaining_fraction",
        ] {
            assert_eq!(crate::field(&rows[0], name), Some(&FieldValue::Blank));
        }
        let mut bad = payload;
        bad[35] = 101;
        assert!(TlogReader.read(&profile, &framed(147, &bad, true)).is_err());
        assert!(
            TlogReader
                .read(&profile, &framed(147, &[0; 55], true))
                .is_err()
        );
        assert!(
            TlogReader
                .read(&profile, &framed(147, &[0; 35], false))
                .is_err()
        );
        let mut corrupt = framed(147, &payload, true);
        *corrupt.last_mut().unwrap() ^= 1;
        assert!(TlogReader.read(&profile, &corrupt).is_err());
    }

    #[test]
    fn wire_version_and_clock_range_do_not_wrap_into_false_time() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        for id in [2, 24] {
            let mut payload = vec![0; if id == 2 { 12 } else { 30 }];
            for v2 in [false, true] {
                for timestamp in [0, 1_700_000_000_000_000, i64::MAX as u64] {
                    payload[..8].copy_from_slice(&timestamp.to_le_bytes());
                    let rows = TlogReader
                        .read(&profile, &framed(id, &payload, v2))
                        .unwrap();
                    assert_eq!(
                        crate::field(&rows[0], "MAVLINK.wire_version"),
                        Some(&FieldValue::I64(if v2 { 2 } else { 1 }))
                    );
                    let key = if id == 2 {
                        "SYSTEM_TIME.time_unix_usec"
                    } else {
                        "GPS_RAW_INT.time_usec"
                    };
                    assert_eq!(
                        crate::field(&rows[0], key),
                        Some(&FieldValue::I64(timestamp as i64))
                    );
                    if id == 2 {
                        assert_eq!(
                            rows[0].anchor_unix_us,
                            if timestamp == 0 {
                                None
                            } else {
                                Some(timestamp as i64)
                            }
                        );
                    }
                }
                for timestamp in [i64::MAX as u64 + 1, u64::MAX] {
                    payload[..8].copy_from_slice(&timestamp.to_le_bytes());
                    assert!(
                        TlogReader
                            .read(&profile, &framed(id, &payload, v2))
                            .is_err()
                    );
                }
            }
        }
    }

    #[test]
    fn reported_firmware_and_uid_do_not_become_authenticated_identity() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = [0u8; 78];
        payload[0..8].copy_from_slice(&u64::MAX.to_le_bytes());
        payload[8..16].copy_from_slice(&u64::MAX.to_le_bytes());
        payload[16..20].copy_from_slice(&0x04050341u32.to_le_bytes());
        payload[32..34].copy_from_slice(&123u16.to_le_bytes());
        payload[36..44].copy_from_slice(&[1, 2, 3, 4, 5, 6, 7, 8]);
        for v2 in [false, true] {
            let data = if v2 { &payload[..] } else { &payload[..60] };
            let rows = TlogReader.read(&profile, &framed(148, data, v2)).unwrap();
            for (key, value) in [
                ("major", 4),
                ("minor", 5),
                ("patch", 3),
                ("release_type_code", 65),
                ("vendor_id", 123),
            ] {
                assert_eq!(
                    crate::field(&rows[0], &format!("AUTOPILOT_VERSION.{key}")),
                    Some(&FieldValue::I64(value))
                );
            }
            for (key, value) in [
                ("release_channel_reported", "ALPHA"),
                ("uid_preference_reported", "UID"),
                ("uid_hex", "ffffffffffffffff"),
                ("flight_custom_bytes_hex", "0102030405060708"),
                ("identity_basis", "SELF_REPORTED_NOT_AUTHENTICATED"),
            ] {
                assert_eq!(
                    crate::field(&rows[0], &format!("AUTOPILOT_VERSION.{key}")),
                    Some(&FieldValue::Text(value.into()))
                );
            }
            assert_eq!(rows[0].t_boot_us, None);
        }
        payload[60] = 1;
        let rows = TlogReader
            .read(&profile, &framed(148, &payload[..61], true))
            .unwrap();
        assert_eq!(
            crate::field(&rows[0], "AUTOPILOT_VERSION.uid_preference_reported"),
            Some(&FieldValue::Text("UID2".into()))
        );
        let rows = TlogReader.read(&profile, &framed(148, &[0], true)).unwrap();
        assert_eq!(
            crate::field(&rows[0], "AUTOPILOT_VERSION.uid_preference_reported"),
            Some(&FieldValue::Text("NOT_PROVIDED".into()))
        );
        assert!(
            TlogReader
                .read(&profile, &framed(148, &[0; 59], false))
                .is_err()
        );
        assert!(
            TlogReader
                .read(&profile, &framed(148, &[0; 79], true))
                .is_err()
        );
        let mut corrupt = framed(148, &payload, true);
        *corrupt.last_mut().unwrap() ^= 1;
        assert!(TlogReader.read(&profile, &corrupt).is_err());
    }

    /// `PROFILE` plus a caller-declared selection of one reported sender.
    fn selecting(system_id: u8, component_id: u8) -> String {
        format!(
            "{PROFILE}[selected_sender]\nsystem_id = {system_id}\ncomponent_id = {component_id}\n"
        )
    }

    /// One HEARTBEAT payload; the sender is what varies between records.
    fn heartbeat_payload() -> [u8; 9] {
        let mut payload = [0; 9];
        payload[6] = 128;
        payload[7] = 4;
        payload[8] = 3;
        payload
    }

    fn senders_of(obs: &[Observation]) -> Vec<(i64, i64)> {
        obs.iter()
            .map(|o| {
                let pick = |name| match crate::field(o, name) {
                    Some(FieldValue::I64(v)) => *v,
                    other => panic!("missing reported sender id: {other:?}"),
                };
                (pick("MAVLINK.system_id"), pick("MAVLINK.component_id"))
            })
            .collect()
    }

    fn frames_of(obs: &[Observation]) -> Vec<String> {
        obs.iter()
            .map(|o| match crate::field(o, "MAVLINK.raw_frame_hex") {
                Some(FieldValue::Text(t)) => t.clone(),
                other => panic!("missing retained frame: {other:?}"),
            })
            .collect()
    }

    #[test]
    fn selected_sender_partitions_the_recording_without_dropping_records() {
        let payload = heartbeat_payload();
        // Three senders in one file: two entirely distinct tuples whose packet sequence numbers
        // and host times collide, plus a same-sysid / different-compid pair.
        let bytes = [
            framed_from(0, &payload, false, 42, 3),
            framed_from(0, &payload, true, 7, 190),
            framed_from(0, &payload, false, 42, 190),
            framed_from(0, &payload, true, 42, 3),
            // An unknown message type from one of the other senders: it is validated and kept as an
            // unknown record, so the accounting has to count it like any other.
            framed_from(511, &payload, true, 7, 190),
        ]
        .concat();
        let unselected = TlogReader
            .read(&parse_profile(PROFILE, "test").unwrap(), &bytes)
            .unwrap();
        assert_eq!(
            senders_of(&unselected),
            [(42, 3), (7, 190), (42, 190), (42, 3), (7, 190)]
        );
        // Every record shares the declared role, and the channel comes from the message rather
        // than the sender, so without a selection a consumer that groups by them sees one source
        // carrying five records from three senders.
        assert_eq!(
            unselected.iter().map(|o| o.channel).collect::<Vec<_>>(),
            [
                ChannelId::Heartbeat,
                ChannelId::Heartbeat,
                ChannelId::Heartbeat,
                ChannelId::Heartbeat,
                ChannelId::Tlog,
            ]
        );
        for o in &unselected {
            assert_eq!(o.source_role, crate::SourceRole::Gcs);
            assert!(crate::field(o, "MAVLINK.declared_sender_selection").is_none());
        }
        let mut attributed: Vec<String> = Vec::new();
        for (want, expected, relations) in [
            (
                (42u8, 3u8),
                vec![(42, 3), (42, 3)],
                vec!["FIRST", "SAME_COUNTER"],
            ),
            // The second record of this sender is the unknown message type, whose CRC extra is
            // unknown, so the adopted reader calls its header unqualified - unchanged here.
            (
                (7, 190),
                vec![(7, 190), (7, 190)],
                vec!["FIRST", "UNQUALIFIED_HEADER"],
            ),
            ((42, 190), vec![(42, 190)], vec!["FIRST"]),
        ] {
            let profile = parse_profile(&selecting(want.0, want.1), "test").unwrap();
            let obs = TlogReader.read(&profile, &bytes).unwrap();
            assert_eq!(senders_of(&obs), expected, "selected {want:?}");
            for o in &obs {
                // Deterministic attribution inside the declared scope, labelled as declared and
                // reported - never as an authenticated device.
                let Some(FieldValue::Text(label)) =
                    crate::field(o, "MAVLINK.declared_sender_selection")
                else {
                    panic!("selected read must state its selection");
                };
                assert_eq!(
                    label,
                    &format!(
                        "SELECTED_DECLARED_SENDER_{}_{}_REPORTED_NOT_AUTHENTICATED_THIS_READ_IS_A_SUBSET_OF_THE_RECORDING",
                        want.0, want.1
                    )
                );
                assert_eq!(o.source_role, crate::SourceRole::Gcs);
            }
            // Same-sender continuity is the reader's existing per-sender relation, unchanged.
            for (o, expected) in obs.iter().zip(&relations) {
                assert_eq!(
                    crate::field(o, "MAVLINK.recorded_sequence_relation"),
                    Some(&FieldValue::Text((*expected).into())),
                    "selected {want:?}"
                );
            }
            // The first selected row carries the whole-recording accounting of this read.
            let count = |name: &str| match crate::field(&obs[0], name) {
                Some(FieldValue::I64(v)) => *v,
                other => panic!("missing selected-read count: {other:?}"),
            };
            assert_eq!(count("MAVLINK.selected_sender_records"), obs.len() as i64);
            assert_eq!(
                count("MAVLINK.selected_sender_records")
                    + count("MAVLINK.unselected_sender_records"),
                unselected.len() as i64,
                "every validated record of the recording is accounted exactly once"
            );
            let Some(FieldValue::Text(scope)) =
                crate::field(&obs[0], "MAVLINK.selected_sender_record_scope")
            else {
                panic!("the counts must state their scope");
            };
            assert!(scope.contains("WHOLE_RECORDING_COUNTS_ON_THE_FIRST_SELECTED_ROW"));
            assert!(scope.contains("INCLUDING_UNKNOWN_MESSAGE_TYPES_COUNTED_ONCE"));
            assert!(scope.contains("THIS_READ_IS_A_SUBSET_OF_THE_RECORDING"));
            // Only the first row carries them, and the recomputed digest covers them.
            for later in &obs[1..] {
                for name in [
                    "MAVLINK.selected_sender_records",
                    "MAVLINK.unselected_sender_records",
                    "MAVLINK.selected_sender_record_scope",
                ] {
                    assert!(crate::field(later, name).is_none(), "{name} on a later row");
                }
            }
            assert_eq!(
                obs[0].digest,
                crate::observation_digest(obs[0].t_ms, obs[0].channel, &obs[0].fields),
                "the digest must cover the added accounting fields"
            );
            attributed.extend(frames_of(&obs));
        }
        // No record is dropped and none is counted twice: the three selections partition the file.
        let mut all = frames_of(&unselected);
        all.sort();
        attributed.sort();
        assert_eq!(attributed, all);
        assert_eq!(attributed.len(), 5);
        // Without a selection no accounting field appears: the default output is unchanged.
        for o in &unselected {
            for name in [
                "MAVLINK.selected_sender_records",
                "MAVLINK.unselected_sender_records",
                "MAVLINK.selected_sender_record_scope",
            ] {
                assert!(
                    crate::field(o, name).is_none(),
                    "{name} without a selection"
                );
            }
        }
    }

    #[test]
    fn selected_sender_declaration_fails_closed() {
        let payload = heartbeat_payload();
        let bytes = [
            framed_from(0, &payload, false, 42, 3),
            framed_from(0, &payload, true, 7, 190),
        ]
        .concat();
        // A selection that matches nothing is a wrong declaration, not an empty recording.
        let profile = parse_profile(&selecting(9, 9), "test").unwrap();
        let err = TlogReader.read(&profile, &bytes).unwrap_err();
        assert!(
            format!("{err}").contains("reports no record in this recording"),
            "{err}"
        );
        // A record that reports no addressable sender cannot be attributed to a selection.
        let zero = [
            framed_from(0, &payload, false, 42, 3),
            framed_from(0, &payload, false, 0, 3),
        ]
        .concat();
        let err = TlogReader
            .read(&parse_profile(&selecting(42, 3), "test").unwrap(), &zero)
            .unwrap_err();
        assert!(
            format!("{err}").contains("reports no addressable sender"),
            "{err}"
        );
        // Without a selection that same file still reads exactly as before.
        assert_eq!(
            TlogReader
                .read(&parse_profile(PROFILE, "test").unwrap(), &zero)
                .unwrap()
                .len(),
            2
        );
        // A selection decides only what is emitted: a malformed record is still refused.
        let mut corrupt = bytes.clone();
        *corrupt.last_mut().unwrap() ^= 1;
        assert!(
            TlogReader
                .read(&parse_profile(&selecting(42, 3), "test").unwrap(), &corrupt)
                .is_err()
        );
        // The declaration itself is fail closed.
        for (why, toml) in [
            ("zero system id", selecting(0, 3)),
            ("zero component id", selecting(42, 0)),
            (
                "half declared",
                format!("{PROFILE}[selected_sender]\nsystem_id = 42\n"),
            ),
            (
                "unknown key",
                format!("{PROFILE}[selected_sender]\nsystem_id = 42\ncomponent_id = 3\nlink = 1\n"),
            ),
            (
                "out of range",
                format!("{PROFILE}[selected_sender]\nsystem_id = 256\ncomponent_id = 3\n"),
            ),
        ] {
            assert!(parse_profile(&toml, "test").is_err(), "{why}");
        }
    }

    #[test]
    fn two_senders_in_one_file_stay_separate_observations() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        // One HEARTBEAT payload, sent twice by two different senders in the same file.
        let mut heartbeat = [0; 9];
        heartbeat[6] = 128;
        heartbeat[7] = 4;
        heartbeat[8] = 3;
        let bytes = [
            framed_from(0, &heartbeat, false, 42, 3),
            framed_from(0, &heartbeat, true, 7, 190),
        ]
        .concat();
        let obs = TlogReader.read(&profile, &bytes).unwrap();
        assert_eq!(obs.len(), 2);
        assert_eq!(
            [
                crate::field(&obs[0], "MAVLINK.system_id"),
                crate::field(&obs[1], "MAVLINK.system_id"),
            ],
            [Some(&FieldValue::I64(42)), Some(&FieldValue::I64(7))]
        );
        assert_eq!(
            [
                crate::field(&obs[0], "MAVLINK.component_id"),
                crate::field(&obs[1], "MAVLINK.component_id"),
            ],
            [Some(&FieldValue::I64(3)), Some(&FieldValue::I64(190))]
        );
        // The declared source role and channel are shared by both, so the senders stay
        // distinguishable only by the reported ids — and they are not merged into one row.
        for o in &obs {
            assert_eq!(o.source_role, crate::SourceRole::Gcs);
            assert_eq!(o.channel, ChannelId::Heartbeat);
        }
    }

    #[test]
    fn leading_zero_identity_bytes_keep_their_width() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = [0u8; 78];
        payload[8..16].copy_from_slice(&0x0000_0000_0000_00ab_u64.to_le_bytes());
        payload[36..44].copy_from_slice(&[0, 0, 0, 0, 0, 0, 0, 9]);
        let rows = TlogReader
            .read(&profile, &framed(148, &payload, true))
            .unwrap();
        // Fixed-width hex, so a high-zero UID and a custom version are not shortened.
        for (key, value) in [
            ("uid_hex", "00000000000000ab"),
            ("flight_custom_bytes_hex", "0000000000000009"),
            ("uid_preference_reported", "UID"),
        ] {
            assert_eq!(
                crate::field(&rows[0], &format!("AUTOPILOT_VERSION.{key}")),
                Some(&FieldValue::Text(value.into()))
            );
        }
    }

    #[test]
    fn state_units_unknown_frames_and_sender_survive_the_same_reader() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut heartbeat = [0; 9];
        heartbeat[6] = 128;
        heartbeat[7] = 4;
        heartbeat[8] = 3;
        let mut sys = [0; 31];
        sys[14..16].copy_from_slice(&24000u16.to_le_bytes());
        sys[16..18].copy_from_slice(&200i16.to_le_bytes());
        sys[18..20].copy_from_slice(&250u16.to_le_bytes());
        sys[30] = 75;
        let unknown = framed(20000, &[0x12, 0x34, 0x56], true);
        let bytes = [
            framed(0, &heartbeat, false),
            framed(1, &sys, false),
            framed(42, &[2, 0, 10, 0, 3, 1], true),
            unknown.clone(),
        ]
        .concat();
        let obs = TlogReader.read(&profile, &bytes).unwrap();
        assert_eq!(obs.len(), 4);
        assert_eq!(
            crate::field(&obs[0], "HEARTBEAT.reported_armed"),
            Some(&FieldValue::I64(1))
        );
        assert_eq!(
            crate::field(&obs[1], "battery_voltage_v").unwrap().as_f64(),
            Some(24.)
        );
        assert_eq!(
            crate::field(&obs[1], "battery_current_a").unwrap().as_f64(),
            Some(2.)
        );
        assert_eq!(
            crate::field(&obs[1], "communication_drop_fraction")
                .unwrap()
                .as_f64(),
            Some(0.025)
        );
        assert_eq!(
            crate::field(&obs[2], "mission_state_reported"),
            Some(&FieldValue::Text("ACTIVE".into()))
        );
        assert_eq!(
            crate::field(&obs[3], "MAVLINK.crc_verified"),
            Some(&FieldValue::I64(0))
        );
        assert_eq!(
            crate::field(&obs[3], "MAVLINK.raw_frame_hex"),
            Some(&FieldValue::Text(
                unknown[8..].iter().map(|b| format!("{b:02x}")).collect()
            ))
        );
        for o in obs {
            assert_eq!(
                crate::field(&o, "MAVLINK.system_id"),
                Some(&FieldValue::I64(42))
            );
            assert_eq!(
                crate::field(&o, "MAVLINK.component_id"),
                Some(&FieldValue::I64(3))
            );
            assert_eq!(o.clock_basis, crate::ClockBasis::HostReceived);
        }
    }

    #[test]
    fn sensor_report_bits_preserve_declared_extensions_without_safety_inference() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        for (present, enabled, healthy) in [
            (0x8000_0001_u32, 2_u32, 4_u32),
            (0xc001_0000, 0x1000_0000, 0x1000_0000),
        ] {
            let mut payload = [0_u8; 43];
            payload[..4].copy_from_slice(&present.to_le_bytes());
            payload[4..8].copy_from_slice(&enabled.to_le_bytes());
            payload[8..12].copy_from_slice(&healthy.to_le_bytes());
            payload[12..14].copy_from_slice(&500_u16.to_le_bytes());
            payload[31..35].copy_from_slice(&0x8000_0081_u32.to_le_bytes());
            payload[35..39].copy_from_slice(&2_u32.to_le_bytes());
            payload[39..43].copy_from_slice(&4_u32.to_le_bytes());
            let rows = TlogReader
                .read(&profile, &framed(1, &payload, true))
                .unwrap();
            for (name, value) in [
                ("gyro3d.present_reported", i64::from(present & 1 != 0)),
                ("accel3d.enabled_reported", i64::from(enabled & 2 != 0)),
                ("mag3d.healthy_reported", i64::from(healthy & 4 != 0)),
                (
                    "prearm_check.healthy_reported",
                    i64::from(healthy & 0x1000_0000 != 0),
                ),
                ("recovery_system.present_reported", 1),
                ("mag3d_4.present_reported", 1),
                ("leak.enabled_reported", 1),
                ("gyro3d_3.healthy_reported", 1),
                ("present_extended_unknown_bits", 0x8000_0000),
            ] {
                assert_eq!(
                    crate::field(&rows[0], &format!("SYS_STATUS.{name}")),
                    Some(&FieldValue::I64(value))
                );
            }
            assert_eq!(
                crate::field(&rows[0], "SYS_STATUS.mainloop_load_fraction_reported"),
                Some(&FieldValue::F64(0.5))
            );
            assert_eq!(rows[0].t_boot_us, None);
            let v1 = TlogReader
                .read(&profile, &framed(1, &payload[..31], false))
                .unwrap();
            assert_eq!(
                crate::field(&v1[0], "SYS_STATUS.leak.present_reported"),
                Some(&FieldValue::Blank)
            );
            payload[3] &= 0x7f;
            let undeclared = TlogReader
                .read(&profile, &framed(1, &payload, true))
                .unwrap();
            assert_eq!(
                crate::field(&undeclared[0], "SYS_STATUS.present_extended_raw"),
                Some(&FieldValue::I64(0x8000_0081))
            );
            assert_eq!(
                crate::field(&undeclared[0], "SYS_STATUS.leak.present_reported"),
                Some(&FieldValue::Blank)
            );
            payload[12..14].copy_from_slice(&1001_u16.to_le_bytes());
            assert!(
                TlogReader
                    .read(&profile, &framed(1, &payload, true))
                    .is_err()
            );
        }
        assert!(
            TlogReader
                .read(&profile, &framed(1, &[0; 44], true))
                .is_err()
        );
        let short = TlogReader.read(&profile, &framed(1, &[0], true)).unwrap();
        assert_eq!(
            crate::field(&short[0], "SYS_STATUS.extended_declared_reported"),
            Some(&FieldValue::I64(0))
        );
    }

    #[test]
    fn unavailable_v2_extension_and_wrong_profile_do_not_become_claims() {
        let mut profile = parse_profile(PROFILE, "test").unwrap();
        let obs = TlogReader.read(&profile, &framed(42, &[2], true)).unwrap();
        assert_eq!(
            crate::field(&obs[0], "mission_state_reported"),
            Some(&FieldValue::Text("UNKNOWN".into()))
        );
        profile.default_clock_basis = crate::ClockBasis::BootRelative;
        assert!(TlogReader.read(&profile, &framed(42, &[2], true)).is_err());
        let mut values = vec![
            ("MAVLINK.packet_sequence".into(), FieldValue::I64(1)),
            ("x".into(), FieldValue::I64(3)),
        ];
        let before = crate::value_digest(&values);
        values[0].1 = FieldValue::I64(2);
        assert_eq!(before, crate::value_digest(&values));
    }

    #[test]
    fn reported_communication_drop_is_a_centipercent_report_not_a_measured_radio_loss() {
        // c% at the pinned dialect: 10000 is 100.00%, so the fraction is raw/10000 exactly once.
        let profile = parse_profile(PROFILE, "test").unwrap();
        for (raw, fraction) in [(250u16, 0.025), (10000u16, 1.0), (0u16, 0.0)] {
            let mut payload = [0; 31];
            payload[14..16].copy_from_slice(&24000u16.to_le_bytes());
            payload[18..20].copy_from_slice(&raw.to_le_bytes());
            payload[30] = 75;
            let obs = TlogReader
                .read(&profile, &framed(1, &payload, true))
                .unwrap();
            assert_eq!(
                crate::field(&obs[0], "SYS_STATUS.drop_rate_comm"),
                Some(&FieldValue::I64(raw as i64))
            );
            // The boundary is the double-conversion guard: 10000 c% is 1.0, never 100.0.
            assert_eq!(
                crate::field(&obs[0], "communication_drop_fraction"),
                Some(&FieldValue::F64(fraction))
            );
            // The sender and the recording clock the report arrived on.
            assert!(crate::field(&obs[0], "MAVLINK.system_id").is_some());
            assert!(crate::field(&obs[0], "MAVLINK.component_id").is_some());
            assert_eq!(obs[0].clock_basis, crate::ClockBasis::HostReceived);
        }
        // The decisive invalid case: a report outside the published domain is refused with a
        // reason rather than passed through or clamped.
        let mut invalid = [0; 31];
        invalid[14..16].copy_from_slice(&24000u16.to_le_bytes());
        invalid[18..20].copy_from_slice(&10001u16.to_le_bytes());
        invalid[30] = 75;
        let refused = TlogReader.read(&profile, &framed(1, &invalid, true));
        assert!(matches!(refused, Err(ReadError::Malformed { .. })));
        // Both columns carry their declared meaning in the case profile, and it names the scope
        // the pinned source gives rather than leaving a bare number.
        const CASE_PROFILE: &str =
            include_str!("../../../profiles/declared/tlog-state/profile.toml");
        let case = parse_profile(CASE_PROFILE, "public").expect("case profile");
        let raw_meaning = case.field_units.get("SYS_STATUS.drop_rate_comm").unwrap();
        assert!(raw_meaning.contains("centipercent"));
        assert!(raw_meaning.contains("all_of_the_senders_links"));
        assert!(raw_meaning.contains("corrupted_on_reception_on_the_MAV"));
        assert!(raw_meaning.contains("not_a_radio_link_figure"));
        let fraction_meaning = case.field_units.get("communication_drop_fraction").unwrap();
        assert!(
            fraction_meaning.contains("divided_by_10000_once_and_never_also_scaled_to_percent")
        );
        assert!(fraction_meaning.contains("not_an_independently_verified_loss_free_link"));
    }

    #[test]
    fn sys_status_missing_and_invalid_percent_are_distinct() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut payload = [0; 31];
        payload[14..18].fill(255);
        payload[30] = 255;
        let obs = TlogReader
            .read(&profile, &framed(1, &payload, true))
            .unwrap();
        for name in [
            "battery_voltage_v",
            "battery_current_a",
            "battery_remaining_fraction",
        ] {
            assert_eq!(crate::field(&obs[0], name), Some(&FieldValue::Blank));
        }
        payload[30] = 101;
        assert!(
            TlogReader
                .read(&profile, &framed(1, &payload, true))
                .is_err()
        );
    }

    #[test]
    fn signature_is_retained_but_never_authenticated_and_unknown_flags_reject() {
        let profile = parse_profile(PROFILE, "test").unwrap();
        let mut bytes = framed(42, &[2], true);
        bytes[10] = 1; // incompatibility flag, after eight-byte receipt timestamp
        let crc = crc_x25(&[28], crc_x25(&bytes[9..19], 0xffff));
        bytes[19..21].copy_from_slice(&crc.to_le_bytes());
        bytes.extend_from_slice(&[7; 13]);
        let obs = TlogReader.read(&profile, &bytes).unwrap();
        assert_eq!(
            crate::field(&obs[0], "MAVLINK.signature"),
            Some(&FieldValue::Text("present_unverified".into()))
        );
        bytes[10] = 2;
        assert!(TlogReader.read(&profile, &bytes).is_err());
    }
}

#[cfg(test)]
mod recovery_tests {
    use super::*;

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
    fn lost_frames_keep_offsets_neighbors_and_battery_unknowns() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/ardupilot_plane_tlog.toml"),
            "synthetic",
        )
        .unwrap();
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
