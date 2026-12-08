# Field discovery harness（実機・実ログ気づきの起票ハーネス）

Field operators often meet a log that Musubi cannot fully read: an unmapped CAN identifier, a vendor JSON key, a
clock that jumps backwards, a truncated tail, or a mounting mistake that only shows up in the parameters. This
harness turns a saved capture into a structured GitHub issue draft in one of two explicit privacy modes:

- **`privacy_mode="internal"` (default, for internal private repository trackers)**: preserves real engineering
  context so developers and coding agents can debug immediately — offending frame hex and representative log lines
  (bounded to `<= 20` lines and `<= 48 KiB` total issue Markdown), real message/CAN IDs, real timestamps and clock
  deltas, real sensor field values and real `.params` values — while always masking credentials and secrets
  (Bearer tokens, API keys, passwords, Wi-Fi PSKs, SSH keys, PEM private keys).
- **`privacy_mode="redacted"` (opt-in `--redact`, for public open-source trackers or NDA / upload-restricted
  logs)**: full zero-leak redaction stripping coordinates, IP/MAC/e-mail addresses, personal host paths, restricted
  names and raw field values, emitting only SHA-256 digests, order-of-magnitude buckets and a 100 % synthetic
  reproducer.

実機・実ログで「Musubi が読めなかったもの」を GitHub Issue 下書きに変換する仕組みです。社内 private Issue 向けの既定
`internal` モード（代表サンプル最大 20 行・実値保持・認証情報マスク）と、公開 OSS／NDA アップロード制限ログ向けの
`redacted` モード（機微情報ゼロ・構造情報と合成スニペットのみ）を備えています。

## Read-only boundary

- `musubi_bench.field_triage` is local and read-only (egress = 0). It never opens a network connection, never
  calls a GitHub API and never files an issue. `routing.auto_submit_allowed` is always `False`.
- Owner, observer and reviewer default to `未定` (strings, as the issue form shows them); `assignees` is always empty. A person reviews the draft and files it by
  hand with the **実機・実ログ気づきレポート（Field Discovery）** issue form.
- The decoders it relies on (`musubi_bridges.binary_bus`) quarantine command frames, so a capture that contains
  writes or commands is never decoded into measurements. See [binary-and-can-bridges.md](binary-and-can-bridges.md).

## Python API

```python
from pathlib import Path
from musubi_bench.field_triage import triage_field_input, render_field_issue_markdown

# Default: internal engineering mode (keeps real samples <= 20 lines / <= 48 KiB, masks credentials)
report = triage_field_input(Path("capture_dir"), source_name="bench_run", bench_context="field_log")
assert report["sanitized_clean"] and report["credentials_clean"]

# Opt-in: zero-leak redacted mode for public OSS issues or NDA / upload-restricted logs
redacted = triage_field_input(Path("capture_dir"), source_name="bench_run", privacy_mode="redacted")
assert redacted["sanitized_clean"] and redacted["zero_leak_clean"]
print(report["issue_markdown"])           # paste the sections into the issue form
```

Inputs:

| Argument | Meaning |
|---|---|
| `path_or_bytes` | `pathlib.Path` to a file, `Path` to a directory (sorted walk, up to 16 regular files, 32 MiB total, symlinks and hidden files skipped), `bytes`, or `str`. A `str` is treated as capture **content**, not as a path. |
| `source_name` | Free label, sanitized according to `privacy_mode` and cut to 80 characters. |
| `domain_hint` | `air` / `ground` / `surface` / `subsurface` / `unknown`, or `UAV` / `UGV` / `USV` / `UUV` / `Cross-Domain`. Overrides the evidence vote. |
| `bench_context` | `field_log` (default) routes to `core_bridge_studio_tracker`. Onboard and module-swap bench contexts (`onboard_bench`, `jetson`, `module_swap`, plus one further onboard-board name that is matched by its one-way digest) route to `onboard_bench_tracker`. |
| `privacy_mode` | `"internal"` (default: keeps bounded real samples, values and `.params`, masks credentials) or `"redacted"` (opt-in zero-leak mode for public OSS / NDA-restricted data). |

A command-line flag is not part of this module; integrate it through the existing CLI when the CLI is extended.

## Detected formats

`px4_ulog`, `ardupilot_dataflash`, `mavlink_tlog`, `mavlink_raw`, `netcdf_ocean` (read with the Log X-Ray reader),
`candump` (both `(ts) can0 ID#DATA` and `can0 ID [n] .. ..` layouts) and `socketcan_raw` (16-byte
`struct can_frame` records), `nmea0183`, `ndjson`, `csv`, `tsv`, `key_value`, `fc_params`, `unknown_text`,
`unknown_binary`. Unknown binary input is first tried against the built-in binary profiles (Modbus RTU, PD0).

## Discoveries

Each discovery is a dict with `code`, `subtype`, `severity` (`high` / `medium` / `low`), `category`, `summary`,
`evidence_stats`, `suggested_action` and `input_item` (1-based item number; file names are never emitted).

| Code | Raised for | Evidence (structure only) |
|---|---|---|
| `UNKNOWN_MESSAGE_OR_FRAME_ID` | MAVLink IDs outside the dialect table, CAN identifiers / J1939 PGNs no built-in profile maps, NMEA sentences without a decoder, unknown talkers, proprietary sentences, repeating binary sync headers | IDs, counts, DLC / payload lengths, field counts; proprietary manufacturer codes are withheld |
| `UNMAPPED_VENDOR_FIELDS` | JSON / CSV / TSV / key=value keys without a clock role, explicit unit token or conventional name | sanitized names (`UnknownPreserved`), inferred type, order-of-magnitude buckets such as `1e+02`; never values |
| `CLOCK_PATHOLOGY` | `TIMESTAMP_BACKWARDS`, `BOOT_CLOCK_RESET`, `ZERO_TIMESTAMP_PREAMBLE`, `MULTI_SECOND_GAP` (> 2 s), `TIMESTAMP_JUMP` | counts, longest gap |
| `FRAMING_OR_CRC_ANOMALY` | `LOG_TRUNCATED`, `CRC_MISMATCH`, `MALFORMED_RECORDS`, `MALFORMED_LINES`, `SEQUENCE_GAP`, `COMMAND_FRAMES_QUARANTINED` (low: write / command frames a built-in profile refused), NMEA checksum / field failures | counts by reason |
| `NON_FINITE_NUMERIC` | `NaN` / `±Inf` values | counts by (sanitized) field name |
| `PHYSICAL_OR_DRC_FINDING` | `COMPASS_INTERFERENCE`, `VIBRATION_CLIPPING`, GNSS dropouts seen in the log; headless DRC over embedded or accompanying `.params` (`DRC_UNIT_TYPO`, `DRC_SENSOR_OCCLUSION`, `DRC_MAG_KEEPOUT`, ...) | DRC code, rule id, part id, controller parameter name |

Parameters come from `PARAM_VALUE` / `PARM` records inside the log or from a `.params` / `.param` file in the
same directory. The rig is rebuilt with `rig_reconstruct.reconstruct_rig` and checked with the six-rule DRC; DRC
detail strings (which quote values) are not copied.

## Zero-leak sanitizer

`sanitize_text(s)` replaces:

- personal paths under `/Users/<name>/`, `/home/<name>/`, `/root/` and `C:\Users\<name>\` with `<REDACTED_PATH>`;
- IPv4, IPv6 and MAC addresses, e-mail addresses;
- `token=` / `password:` style secrets, well-known key prefixes, PEM private-key blocks and long mixed-case
  base64-like runs (single-case hex digests are kept);
- decimal latitude/longitude pairs, NMEA `ddmm.mmmm,N,dddmm.mmmm,E` positions and `lat=` / `lon=` values;
- any restricted public-surface name recognised by `catalog_loader.PRIVATE` (one-way digests).

Beyond redaction the report is **structural-only by construction**: identifiers are numbers, names are filtered
to `[A-Za-z0-9_.-]`, and any name that the sanitizer would change becomes `<REDACTED_FIELD_n>`.
`sanitized_clean` is not a constant: it is computed by re-scanning the serialized report and the issue Markdown
with every rule (`leak_rules_hit` lists any rule that still matches).

## Fingerprint and synthetic reproducer

`input_sha256` (`sha256:` over the bytes of every item in order), `input_bytes`, `input_items` (per-item format,
size and digest), `detected_format` (`directory_aggregate` for directories) and `inferred_domain`
(`air` / `ground` / `surface` / `subsurface` / `unknown`, by evidence vote or `domain_hint`).

`synthetic_reproducer.snippets` rebuilds the discovered structure with dummy values (`12.5`, `0x1020`-style
patterns): candump lines with the same identifiers and DLCs, NMEA sentences with the same addresses and field
counts, NDJSON / CSV / key=value rows with the same (sanitized) keys, MAVLink frames with the same message IDs
and payload lengths, binary frames with the same sync header and length, `.params` lines naming the flagged
parameters, or a pointer to the built-in synthetic sample (`musubi_bench.log_samples.sample_bytes`). Feeding a
text reproducer back into `triage_field_input` raises the same discovery codes.

## Issue form

`.github/ISSUE_TEMPLATE/field_finding.yml` mirrors the five Markdown sections of `render_field_issue_markdown`:

1. 発見サマリー (Discovery Summary)
2. 入力フィンガープリント（生ログ貼付禁止） (Input Fingerprint — never paste raw logs)
3. 検出された気づき一覧 (Detected Field Discoveries)
4. 合成再現スニペット（機微情報ゼロ） (Synthetic Reproducer — zero sensitive data)
5. 振り分け先と担当（初期値：未定） (Routing & Ownership — default: 未定)

The form has no default assignees, a warning banner against raw logs, coordinates and partner names, dropdowns
for domain (`UAV` / `UGV` / `USV` / `UUV` / `Cross-Domain`), detected format and routing target, and
`発見者/担当` / `技術確認担当` inputs that default to `未定`.

## Verification

```bash
PYTHONPATH=python python3 -m unittest tests/test_phase11_field_and_binary.py
```
