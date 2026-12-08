# Compatibility Atlas and evidence tiers

The compatibility atlas lists the telemetry formats Musubi can read without new code. It works in three ways:

- **Declarative profiles.** Each profile is one row shape taken from a public open specification.
- **Converters already in the checkout.** These are tested converter scripts that the atlas indexes but never runs.
- **Vendor-gated kits.** These are starting points for exports that have no public specification.

Everything runs locally with the Python standard library. Nothing opens a socket, runs a subprocess, executes checkout code or writes a file.

Sources:
- `python/musubi_bridges/atlas.py` (catalogue, decoder, identification, converter discovery)
- `python/musubi_bridges/synthesizer.py` (profile drafts for unknown logs)
- `python/musubi_bridges/profile_catalog/*.json` (profile packs)

You can reach it through the MCP tools `musubi_query_atlas` and `musubi_synthesize_profile` ([MCP server](mcp-server.md)), or directly from Python:

```python
from musubi_bridges.atlas import decode_with_profile, identify_and_decode, query_atlas
query_atlas(domain="subsurface", query="dvl")
decode_with_profile("nmea2000.pgn128267.water_depth", {"sid": 1, "depth": 1245, "offset": -50, "range": 100})
```

## Evidence tiers

The atlas uses three tiers. Each tier says only how a format was checked. None of them amounts to field acceptance, hardware qualification or a release decision.

| Tier | What it does claim | What it does not claim |
|---|---|---|
| `verified_converter` | A converter-shaped script exists under `scripts/` in this checkout, and a test under `tests/` refers to it by name. | That the atlas ran the script. It reads only file names, the first docstring line and test text. |
| `declarative_conformance` | A profile copies field names, units, scale, offset, range and sentinels from a public specification. Its golden sample passes the table-driven pathology checks below on every run. | That a real device, firmware revision or export tool produced that exact row. Run a real capture through `decode_with_profile` and review it before you rely on it. |
| `vendor_gated_kit_ready` | Only a starting kit exists for a format with no public specification (custom CSV, JSON lines, `KEY=value`, undocumented or encrypted binary). | Any decoding. A person drafts the profile with `musubi_synthesize_profile` from the owner's own export, then confirms the units. |

## Packs and domains

There are five profile packs. A profile's `domain` is the domain whose platforms usually produce that row. Rows that any platform type can produce are `multi_domain`, such as GNSS, timing, power and environment feeds.

| Pack | Profiles | Typical sources |
|---|---:|---|
| `uav_flight_stacks` | 105 | MAVLink common and ArduPilot dialect, PX4 uORB topics, ArduPilot DataFlash messages, DroneCAN DSDL |
| `ugv_ground_robotics` | 70 | ROS 2 standard messages, VDA 5050, SAE J1939 / ISO 11783 parameter groups, rover telemetry |
| `usv_surface_maritime` | 70 | NMEA 0183 sentences, NMEA 2000 PGNs, AIS ITU-R M.1371 messages, Signal K paths |
| `uuv_subsurface_ocean` | 69 | DVL PD0/PD6 and JSON reports, ping protocol sonars, LSTS IMC messages, Argo, OceanGliders and other CF NetCDF ocean data |
| `positioning_env_infra` | 71 | RTCM 3, RINEX 3, SP3, u-blox UBX, gpsd JSON, NTP and PTP status, seismic and ADS-B feeds, weather, air quality and power monitoring |

| Domain | Declarative profiles | Meaning |
|---|---:|---|
| `air` | 85 | Rows from aircraft flight stacks |
| `ground` | 34 | Rows from ground robots and vehicles |
| `surface` | 58 | Rows from surface vessels and their marine networks |
| `subsurface` | 50 | Rows from underwater vehicles and ocean instruments |
| `multi_domain` | 158 | Positioning, timing, environment, power and other shared infrastructure rows |

The counts above describe this catalogue. Converter entries are counted per checkout, so `musubi_query_atlas` reports live totals.

## Wire families

Each profile sits in exactly one of 12 wire families. The family describes where the row comes from. A profile maps the fields **after** a standard decoder has turned the transport into named values. It does not parse raw binary frames.

| Wire family | Profiles | Row shape |
|---|---:|---|
| `mavlink` | 44 | One decoded MAVLink message, named by its message definition fields |
| `px4_ulog` | 33 | One uORB topic sample as written to a ULog file, with `timestamp` in microseconds |
| `ardupilot_bin` | 25 | One DataFlash message row, with `TimeUS` in microseconds |
| `ros2_msg` | 47 | One ROS 2 message flattened to dotted field names |
| `nmea0183` | 40 | One NMEA 0183 sentence; positions are mapped by the sentence definition and the checksum is verified |
| `nmea2000_can` | 34 | One decoded NMEA 2000 or J1939 / ISO 11783 parameter group with raw integer fields and resolution |
| `dronecan_dbc` | 33 | One decoded DroneCAN message or CAN signal set |
| `vda5050_json` | 4 | One VDA 5050 JSON message flattened to dotted names |
| `netcdf_cf` | 11 | One profile level or time step from a CF-convention NetCDF variable set |
| `csv_delimited` | 32 | One row of a documented CSV or fixed-column text product |
| `jsonl_telemetry` | 69 | One object from a documented JSON or JSON-lines feed |
| `gnss_rinex_rtcm` | 13 | One decoded RTCM 3 message, RINEX observation or SP3 record |

## Profile anatomy

Every profile carries the following:

- `profile_id`, a dot-separated slug
- `title` and `specification`
- `domain`, `wire_family` and `evidence_tier`
- a clock declaration: `clock_field` and `clock_unit`, which is one of `us`, `ms`, `s`, `iso8601` or `none`
- at least three typed `fields`
- a `golden_sample` row that covers every field

Each field declares the following:

| Key | Meaning |
|---|---|
| `source_field` | Name as written by the decoder or feed |
| `canonical_meaning`, `canonical_unit` | What the value means after mapping, in SI or another declared unit |
| `source_unit`, `scale`, `offset` | Canonical value = raw × `scale` + `offset` |
| `basis` | `reported` (sent by the device), `declared` (configuration or identity) or `calculated` (derived by the sender) |
| `min_valid`, `max_valid` | Optional physical range. A value outside it is kept and flagged. |
| `sentinel_values` | Raw values that the specification defines as "not available"; they become blank, never a number |

The loader enforces the following rules:

- Every `profile_id` is unique.
- No two profiles share a `(title, source field list)` signature.
- Every golden sample covers its fields and its clock.

## Decode report

`decode_with_profile` accepts a single record, a list of records, CSV or TSV text, or JSON-lines text. It returns `musubi.declarative_observation_batch/v1` together with the profile's `profile_sha256` (SHA-256 of its canonical JSON).

| Field disposition | When |
|---|---|
| `present` | The value was parsed, scaled and offset |
| `blank` | The value is missing, empty, unparseable or a declared sentinel. The value is `null`, never `0.0`. |
| `nonfinite-as-text` | A NaN or infinity was supplied. It is written as the text `"NaN"`, `"Infinity"` or `"-Infinity"`, so the JSON stays strict. |

| Mark status | Reasons |
|---|---|
| `OK` | No reasons |
| `DEGRADED` | `missing:`, `sentinel:`, `unparseable:`, `nonfinite:`, `clock_missing`, `clock_unparseable`, `clock_nonfinite`, `no_records` |
| `SUSPECT` | `out_of_range:`, `clock_suspect` (the clock moved backwards against the latest earlier record), `nmea_checksum_mismatch` |

The batch status is the worst record status. Clock ordering is compared in source units before rounding, so a one-microsecond regression is still caught.

## Identifying a sample

`identify_and_decode` ranks every profile against a sample.

- **CSV, TSV and JSON lines.** The score is the F1 overlap between the sample's keys and the profile's field names.
- **NMEA 0183.** A profile matches only when its sentence type is present. The score is the share of mapped positions present in that sentence.

If the best score is 0.6 or more, the sample is decoded with that profile. Otherwise the result recommends `musubi_synthesize_profile`. A file name can add converter hints, but it never changes the ranking.

## Converter discovery

`discover_checkout_converters` looks for observation converter, bridge, reader and replay-verification `scripts/*.py` files whose names start with an observation-pipeline prefix (such as `convert_`, `bind_`, `read_`, `validate_`, `assemble_`, `decode_`, `decrypt_`, `export_`, `normalize_`, `extract_`, `remap_`, `capture_`, `stream_`, `ocean_`, `compose_`, `reconcile_`, `recorded_`, `record_`, `ros2_`, `saved_`, `select_`, `check_saved_`, `check_declared_`, `check_recorded_`, `check_identifier_`, `compare_producer_` or `verify_*_replay`), excluding UI demo exporters.

A script is indexed as `verified_converter` only if a test under `tests/` names it. Each script is read as plain text; none is imported or run. The script name and its first docstring line pass through the public-surface guard, and a script that trips the guard is skipped and counted. If the guard cannot load, discovery fails closed and returns nothing.

An entry's domain comes from file-name keywords, which the entry records as `domain_basis: "filename_keyword"`.

## Synthesizing a profile for an unknown log

`synthesize_profile` drafts a profile from a sample of an unknown log:

- **Input formats:** CSV, TSV, JSON lines or `KEY=value` lines.
- **Limits:** at most 1 MiB and the first 200 rows.
- **Safety:** the parser never evaluates the sample. NMEA input is refused.

The synthesizer must not guess. Each column is inferred as follows:

- **Units:** only from explicit tokens in the column name, such as `_m`, `_dbar`, `_cm`, `_knots`, `_deg`, `_mah` or `_e7`.
- **Latitude and longitude:** only when the observed values are in range.
- **Clock:** only from explicit clock names whose values are all numeric, or all ISO-8601.
- **Untyped columns:** anything else, such as `ch1`, `val_a` or a bare `timestamp` without a unit, gets `inferred_confidence: "untyped_raw"`, `basis: null`, no canonical unit and `requires_human_unit_confirmation: true`.

The draft carries tier `vendor_gated_kit_ready`. It also includes recorded `PROFILE.json` and `MEANINGS.json` text for the recorded-export reader.

A conformance self-test runs five checks:

| Check | Passes when |
|---|---|
| `positive_sample_decode` | The sample decodes with no unexpected reasons |
| `missing_blank_preservation` | A blanked field stays blank and marks the record `DEGRADED` |
| `nonfinite_nan_guard` | A NaN becomes `nonfinite-as-text` and the report serializes as strict JSON |
| `clock_regression_guard` | A backwards clock is marked `clock_suspect`, or the check is `not_applicable` when there is no clock |
| `readonly_no_command_surface` | No column name looks like a setpoint, command or arming input |

The synthesizer never saves or applies anything. A person still confirms every untyped column, then reviews the draft before adding it to a pack.

## Verification

```bash
PYTHONPATH=python python3 -m unittest tests/test_phase10_atlas_and_synthesizer.py -v
PYTHONPATH=python python3 -m unittest discover -s python/musubi_mcp/tests -v
```

The first suite is table-driven over every declarative profile. For each profile it checks:

- the golden sample decodes `OK`;
- each value equals raw × scale + offset;
- blanks and sentinels stay blank;
- NaN and infinity become text;
- out-of-range values are `SUSPECT`;
- clock regressions are caught;
- the uniqueness gates hold.

It also covers converter discovery on the real checkout, the synthesizer and the public-surface scan. These are self-checks of the declarative mappings. They are not field acceptance.
