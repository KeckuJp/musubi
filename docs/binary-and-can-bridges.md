# Binary and CAN bridges（宣言的バイナリ／CAN デコーダと合成器）

`musubi_bridges.binary_bus` decodes **saved** binary and CAN captures into reasoned observations, and
`musubi_bridges.binary_synthesizer` drafts a declarative profile from a `.dbc`, a packed C `struct` or a field
list and proves it with five conformance checks. Both are pure Python standard library, local and read-only
(egress = 0): no CAN interface, serial port or socket is opened and there is no transmit path.

保存済みのバイナリ／CAN ログだけを読む、読み取り専用のデコーダです。コマンド・書込みフレームは隔離され、
測定値としては決して出力されません。

## Fail-closed rules

| Situation | Result |
|---|---|
| Checksum mismatch | frame rejected, `rejected_reasons["crc_mismatch"]`; never emitted |
| Frame cut short (tail or mid-stream before the next sync) | `truncated_frame`; never emitted, no exception |
| Length field outside `min_frame_len..max_frame_len` (max 4096) | `invalid_length`, resynchronise |
| `NaN` / `±Inf` float | value `None`, flag `non_finite`, frame `DEGRADED`; output passes `json.dumps(..., allow_nan=False)` |
| Value outside `valid_range` (profile) or DBC `[min|max]` | flag `out_of_valid_range` / `out_of_declared_range`, frame `DEGRADED`; never clipped |
| J1939 / NMEA 2000 error and not-available codes, PD0 `-32768` | value `None`, flag `not_available` |
| Modbus write functions `0x05 0x06 0x0F 0x10 0x16 0x17` | quarantined, `forbidden_command_frame` |
| Command-shaped CAN message or signal (`cmd_vel`, `set_throttle`, `actuator_cmd`, `arm_disarm`, `write_register`, ...) or `command_denylist` PGN / ID / DroneCAN type | quarantined, `forbidden_command_frame`; no signal is decoded |
| DroneCAN service request | quarantined, `forbidden_command_frame` |
| Profile, field or message with `writable: true` | refused (`ProfileRefused`, reason `forbidden_command_frame`); `decode_binary_stream` returns `status: "REFUSED"` |

Command shape is decided on whole name tokens after a camelCase split (`cmd`, `command`, `set`, `setpoint`,
`write`, `disarm`, `request`, ... and the pairs `arm_disarm`, `set_mode`), so `offset`, `reset_count` or
`dataset` are not commands.

## CAN: `.dbc`, J1939, NMEA 2000, DroneCAN

```python
from musubi_bridges.binary_bus import parse_dbc, decode_can_frame, decode_candump

db = parse_dbc(dbc_text)                     # musubi.can-database/1
frame = decode_can_frame(db, 0x18FEF100, bytes.fromhex("0011223344556677"))
result = decode_candump(db, saved_candump_text_or_socketcan_bytes)
```

- `BO_ <id> <name>: <dlc> <sender>`: the `0x80000000` extended flag is masked; ids above `0x7FF` are extended.
- `SG_ <name> [M|m<k>] : <start>|<len>@<0|1><+|-> (<scale>,<offset>) [<min>|<max>] "<unit>" <receivers>`:
  Intel `@1` (start bit = LSB) and Motorola `@0` (start bit = MSB, sawtooth numbering) of any length 1..64,
  two's-complement signed values, `raw * scale + offset`, multiplexing (`M` selector, `m0`, `m1`, ...).
  `[0|0]` means "no declared range". `SIG_VALTYPE_` float32 / float64 signals and `VAL_` tables are read;
  `CM_` comments are skipped. Extended multiplexing (`m<k>M` with `SG_MUL_VAL_`) is read as plain `m<k>`.
- `BA_ "ProtocolType" "J1939";` (or `parse_dbc(text, j1939_pgn_match=True)`) matches extended frames on their
  PGN `(id >> 8) & 0x3FFFF` (destination byte cleared for PDU1), so any priority and source address decodes.
- DroneCAN v0: data type id from bits 8..23, tail byte (start / end / toggle / transfer id), single-frame and
  multi-frame transfers. Multi-frame transfers are reassembled by `decode_candump` and their transfer CRC
  (CRC-16/CCITT-FALSE seeded with the 64-bit data type signature) is verified; without a declared signature the
  result is `DEGRADED` with `transfer_crc_unverified`. `dronecan_signature(full_name, normalized_fields)`
  recomputes a signature from a normalized DSDL definition.
- Input: both `candump` text layouts (`(1700000001.250000) can0 18FEF100#0011223344556677` and
  `can0  123   [8]  01 02 03 04 05 06 07 08`, optional `(timestamp)` prefix, `#R` remote frames, `##` CAN FD) and
  raw Linux SocketCAN `struct can_frame` records (`<IB3x8s`, EFF / RTR / ERR flags). A 3-digit identifier above `0x7FF` or an
  identifier above 29 bits is rejected as `invalid_identifier`.
- Status per frame: `VALID`, `DEGRADED`, `UNKNOWN`, `QUARANTINED`, `REJECTED` or `FRAGMENT`.

## Declarative binary frames: `musubi.binary-frame-profile/1`

```json
{
 "schema": "musubi.binary-frame-profile/1",
 "name": "imu_uart", "domain": "air", "bus": "uart_binary",
 "sync_hex": "AA55", "endian": "little", "frame_len": 10,
 "checksum": {"kind": "crc16_ccitt", "start_offset": 0, "end_offset": -2, "crc_offset": -2, "crc_endian": "little"},
 "fields": [
  {"name": "roll", "offset": 2, "type": "i16", "scale": 0.01, "unit": "deg", "valid_range": [-180, 180]},
  {"name": "pressure", "offset": 4, "type": "u32", "unit": "Pa"}
 ]
}
```

| Key | Values |
|---|---|
| `domain` | `air`, `ground`, `surface`, `subsurface`, `multi` |
| `bus` | `uart_binary`, `rs485_modbus`, `udp_binary`, `can_raw`, `dronecan` |
| `sync_hex` | optional magic header, 1..8 bytes (`"AA55"`, `"7F7F"`) |
| `frame_len` | fixed integer, or `{"length_field": {"offset", "type": u8/u16/u32, "endian", "adjust"}, "min_frame_len", "max_frame_len" <= 4096}` (frame length = field value + adjust) |
| `checksum.kind` | `crc8` (SMBUS, check `0xF4`), `crc16_ccitt` (CCITT-FALSE, check `0x29B1`), `crc16_modbus` (check `0x4B37`), `crc32` (zlib, check `0xCBF43926`), `fletcher16`, `xor8`, `sum16` (byte sum mod 65536, used by Teledyne RDI PD0), `none`. Offsets may be negative (from the frame end); when omitted the checksum is trailing (`start_offset` 0, `end_offset` and `crc_offset` = minus its size). |
| `fields[].type` | `u8 i8 u16 i16 u32 i32 u64 i64 f16 f32 f64 bitfield` (`bit_offset`, `bit_len`, `signed`) |
| `fields[]` options | `scale`, `offset_val`, `unit`, `valid_range`, `endian`, `na_raw` (raw codes meaning "not available"), `anchor` (an `offset_table` lookup: the field offset is relative to the block whose id is found through a header offset table, as in PD0) |
| `modbus` | `slave_id`, `function_code_offset`, `command_function_codes` (always includes the write functions) |
| `can` | a `musubi.can-database/1` object for `can_raw` / `dronecan` profiles |

`decode_binary_stream(profile, data)` locates frames by the sync word (resynchronising one byte at a time
after a bad frame) or back to back without one, and returns `frames`, `frames_valid`, `frames_degraded`,
`rejected_frames`, `rejected_reasons`, `quarantined_frames`, `nonfinite_values`, `resync_bytes_skipped`,
`trailing_bytes` and `egress_packets_sent: 0`.

## Built-in catalog

`load_builtin_binary_profiles()` validates and returns every profile in `binary_catalog/*.json`:

| File | Profiles |
|---|---|
| `j1939_ugv_drivetrain.json` | J1939 EEC1, ETC2, ET1, CCVS1, EFL/P1, VEP1, LFE1 (ground); TSC1, XBR, request, DM3, DM11, DM14 and commanded address are quarantined |
| `nmea2000_marine_nav_env.json` | NMEA 2000 single-frame 127250, 127257, 128267, 129026, 130306, 130310, 130312 (surface); 126208 group function is quarantined |
| `dronecan_esc_gnss_baro.json` | DroneCAN StaticPressure 1028, StaticTemperature 1029, esc.Status 1034, gnss.Auxiliary 1061 with signatures (air); command broadcasts and service requests are quarantined |
| `modbus_rtu_ctd_weather.json` | `modbus_rtu_ctd` (slave 1, function 0x03, subsurface) and `modbus_rtu_weather` (slave 2, function 0x04, surface); the register maps are declared example layouts to confirm against the device manual |
| `dvl_binary_pd0_summary.json` | Teledyne RDI PD0 ensemble summary: header, fixed leader, variable leader (attitude, depth, temperature) and bottom-track range / velocity (subsurface) |

Not covered: NMEA 2000 fast-packet and J1939 transport-protocol reassembly, CAN FD DroneCAN transfers,
dynamic-array DSDL types, PD0 water-profile cell arrays and ensembles longer than 4096 bytes.

## Synthesizer and the five conformance checks

```python
from musubi_bridges.binary_synthesizer import synthesize_binary_profile

draft = synthesize_binary_profile(c_struct_text="""
typedef struct __attribute__((packed)) {
    uint16_t sync;          /* 0xAA55 */
    int16_t  roll_cdeg;
    uint32_t pressure_pa;
    uint16_t crc16;
} imu_frame_t;
""", name="imu_uart", domain="air")
assert draft["conformance"]["passed"]
```

`synthesize_binary_profile(*, dbc_text=None, c_struct_text=None, spec=None, sample_hex_frames=None,
name="custom_binary_sensor", domain="ground", endian="little")` accepts exactly one definition:

- **C struct**: packed layout, fixed-width and C integer types, `float` / `double`, arrays (expanded, `char`
  arrays kept opaque) and bit-fields (GCC packed LSB-first allocation, flagged for confirmation). A first member
  named `sync` / `magic` / `header` / `preamble` becomes `sync_hex` (value from a `0x..` comment or from the
  samples); a last member named `crc*` / `checksum` / `xor` / `fletcher` / `sum` becomes the checksum, and with
  `sample_hex_frames` the algorithm, coverage and byte order are chosen as the candidate that validates every
  sample.
- **Field list** (`spec`): offsets are filled sequentially when omitted; a checksum is appended at the end.
- **DBC**: compiled into a `can_raw` profile (J1939 when the DBC says so).

Units come only from explicit unit tokens in names (`roll_cdeg` → `deg` × 0.01, `pressure_pa` → `Pa`,
`depth_mm` → `m` × 0.001); other fields stay unit-less and are listed in `requires_human_confirmation`.

`run_binary_conformance_self_test(profile)` runs:

1. `valid_frame_roundtrip` — a synthetic frame with a real computed checksum decodes back to the exact scaled
   values (CAN: every message and multiplexer branch; J1939: also with another source address).
2. `corrupt_crc_fail_closed` — one flipped bit is rejected as `crc_mismatch` (DroneCAN: the multi-frame
   transfer CRC). Classic CAN captures carry no payload checksum, so this check is reported `applicable: false`
   for J1939 / NMEA 2000 / plain DBC profiles.
3. `truncated_frame_fail_closed` — a frame cut mid-payload is rejected as `truncated_frame` without a crash.
4. `command_quarantine` — command-shaped fields / messages / signals, `writable` profiles, denylisted
   identifiers, DroneCAN service requests and Modbus write frames are quarantined.
5. `non_finite_sanitization` — `0x7FC00000` (NaN) and both infinities never leak into
   `json.dumps(..., allow_nan=False)`; a profile without a float field is checked with a derived probe that keeps
   its framing.

`passed` is true when every applicable check passes.

## High-bandwidth sidecar index

`index_binary_sidecar(data, *, media_type, chunk_magic=None, timestamps_ns=None)` returns an
ArtifactRef-compatible summary (`sha256`, `byte_length`, `media_type`, `chunk_count`, `duration_ns`,
`max_gap_ns`, `drop_detected`, `artifact_ref = {digest, media_type, role: "raw_input"}`) for raw LiDAR, sonar,
video or MCAP blobs, so observations refer to the blob by digest and never embed its bytes.

## Verification

```bash
PYTHONPATH=python python3 -m unittest tests/test_phase11_field_and_binary.py
```
