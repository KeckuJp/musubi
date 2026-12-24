# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/). This project does
not yet follow semantic versioning, because it has not yet made a compatibility promise to
version against.

## [Unreleased]

Source-preview updates. These entries describe available source and authored
regressions, without a device-compatibility or production-readiness promise.

### Source preview 16

- Calm Zero-Text Tier-0 3D stage (`>90%` viewport `safeRect` at `1440×900`, zero nominal DOM callouts) with on-demand Tier-2 Audit Drawer, four-band micro-waveform timeline, offline WebAudio vibration synthesis, and interactive 3D `PokeHandle` disturbance tools backed by a `<20 KiB` pure-JS WebWorker reflex kernel (`ui/reflex_kernel.js`).
- Bounded streaming 3D scene grammar `Musubi SpatialUI` (`musubi.spatial_ui/1`, twelve spatial primitives, zero `eval`, proximity wake and zero prose on the 3D stage) across Python, WebGL2 Studio and headless PNG snapshots.
- Bring-Your-Own-Physics (`musubi.sim_trace/1`) coding-agent co-simulation (`musubi_sim_export` and `musubi_sim_present`, 32 MCP tools total), Constitutional Physics Referee, loss-transparent `MJCF` export (`python/musubi_bench/mjcf_export.py`) and optional MuJoCo F2↔F3 correlation harness, Shadow Sim-to-Real residual twin with 3D dynamic stopping cones, read-only flip-on-takeoff positive-feedback `NO_GO` screening, and separated `advisory_notch_proposal`.

### Source preview 15

- Compose and separate articulated systems, preview poses, and check self-occlusion, joint loads and stability. Fixed rigs retain zero internal degrees of freedom.
- Seal spatial observations, queue telemetry across four priority lanes and decode saved CCSDS telemetry with C2A definitions.
- Trace part substitutions through Open HBOM and inspect blinded supplier evidence locally. Automated evidence grading stops at M4.
- Expanded Studio to 24 chassis and 121 parts and the MCP server to 30 tools.

### Added

- Single-screen WebGL2 **Musubi 3D Studio** (`python/musubi_bench/`, `musubi-bench` / `musubi-studio`) with demand-driven zero-idle rendering, declarative JSON chassis/sensor manifests (7 chassis and 14 parts) and `scripts/musubi_uxv_asset.py` for scaffolding and checking custom OSS assets. Includes rotor keep-out checks, physical mass/3D CoG/thrust/bus-port budgets, a five-check Pre-Arm bench gate, FLU-to-FRD ArduPilot `.param` / PX4 `.params` and ROS 2 `URDF` export and `.param` mismatch auditing, active-rig binding for `.tlog` / `.bin` / `.ulg` / `.jsonl` captures, builder field notes in agent briefs, and `Rev N -> Rev N+1` iteration diffs. See [Musubi 3D Studio](docs/musubi-bench.md) and [Add a chassis or sensor](docs/build-a-uxv-asset.md).
- Expanded `python/musubi_mcp/` from six to fifteen zero-dependency stdio MCP tools covering UxV catalog inspection, asset scaffolding/validation, rig composition, run recording/inspection, controller parameter export/audit, and flight-log analysis ([MCP guide](docs/mcp-server.md)).
- `CLAUDE.md` entrypoint shim referencing `AGENTS.md`, and streamlined `README.md` and `AGENTS.md` routing.

- Tier-1 read-only ingest from MAVLink UDP, NMEA-0183 and ROS 2 WebSocket through `musubi-bridge` in `python/musubi_bridges/`. The bridge reports zero device-command and sensor-data egress. [Bridge inputs and traffic](docs/live-bridges.md).
- Stable node clock names with `--node-id` and bounded forwarding with `--no-relay`, per-receive `relay`, `hops` and `max_hops`. Missing platform `sigma_m` produces a DEGRADED MARK with `field-missing:sigma`.

- Local DDIL buffering and replay with `musubi-node`. Ingest and receive `VerticalProfile` envelopes, encode and decode 168-byte summaries, and relay a drain with the Python client's `sync_drain_to_peer`.
- Editable Python installation with `pip install -e python/` and six local stdio tools in `python/musubi_mcp/` for read-only node queries and adapter development. The server has no external Python runtime dependencies. See the [Musubi MCP Server guide](docs/mcp-server.md).
- Ocean `VerticalProfile` evidence, a 168-byte acoustic summary codec, and single-profile Argo and OceanGliders (CF-1.8) NetCDF-3 projections in `python/musubi_ocean`.
- Agent Adapter Kit for Rust normalizers and civil CTD CSV profiles. Generate a starter with `scripts/musubi_adapter_init.py` and follow [the adapter guide](docs/build-an-adapter-with-ai.md).

- A common recorded-observation API and CLI with explicit meaning, unit, source and
  clock declarations. Native saved readers, converter reuse, local camera poses,
  electrical quantities and record accounting share this connection. It does not
  seal evidence envelopes or infer health, identity or coordinate frames.
- Narrow JSON reader profiles, optional saved-input dependencies and synthetic
  regressions. See `docs/recorded-observations.md` for complete battery and camera
  examples, missing/unknown policy, and input/output bounds.
- Explicit selection of one complete saved Blackbox log, preserving selected and
  unselected byte ranges and hashes without validating unselected logs.


- An opt-in bounded position-CSV batch wrapper. Complete records retain source
  order and fields, with part hashes and record offsets; existing single-file,
  reader and core limits remain unchanged. Includes synthetic boundary tests.

- Two explicit GPS CSV layout profiles, synthetic regressions and a migration/reuse
  recipe. Reuses the existing converter, reader and public adapter without runtime changes.

- An explicit position-CSV converter, with source-field retention, boot-counter and
  coordinate-unit declarations, public common-model replay and a reusable development
  recipe. No core, reader, model or dependency change.
- Optional separate GPS-stream export in the existing offline recording stage, without
  merging held GPS values into main rows. Includes synthetic corruption/accounting tests;
  an external decoder is still required and is not bundled.

- A profile-only GPS schema migration example and synthetic public-adapter
  regressions for renamed boot counters and changed units. No runtime changes.

- An explicit offline JSONL counter remapper and migration recipe. Caller-declared
  boot counters are normalized without changing the reader or core; complete source
  records remain available as unsealed sidecars. Includes synthetic regression tests.

- A recorded JSONL adapter example connecting the existing reader to the public
  common model, core-derived MARK and sealed envelope. Includes an explicit mapping
  profile, retained-record accounting, failure tests and a reusable development recipe.

- Offline whitespace pose-text conversion with comment accounting and named numeric
  extensions. Explicit non-decreasing timestamp parsing preserves equal-time rows
  without changing the strict default. Includes a CSV inspection example and a
  standalone reproduction recipe; no common-model pose mapping is included.

- `musubi-miniseed2`: a standalone recorded-file decoder for the big-endian Steim-1/2 subset,
  an offline inspection example and synthetic tests. No recording, third-party decoder or
  equipment-specific common-model mapping is included.

- `musubi-types`: the Common Object Model subset -- timestamps with observation and reception
  time held apart, position, platform domain and state, track, payload feed, health -- together
  with the MARK envelope and the Evidence envelope. Pure data; no value in the crate carries a
  method.
- `musubi-core`: deterministic normalisation, MARK derivation from quality facts, canonical
  bytes and a content digest over them, verification of that digest on receipt, a quarantine
  boundary for untrusted input, a vector clock for causal comparison, and a bounded
  store-and-forward buffer that holds observations across a broken link and drains them in
  causal order without dropping any.
- `musubi-adapter-spi`: the adapter contract -- a read-only source manifest, a tap trait with no
  send method, and the shared vocabulary for refusing input -- plus one worked adapter over a
  synthetic wire.
- `musubi-conformance`: a harness that runs any adapter against golden and adversarial fixtures
  and checks the structural invariants, plus a static scan for a write surface the adapter has
  not declared.
- `musubi-civil-reference-pack`: seven synthetic sources and six consumer views, generated from
  an integer seed, so the whole pipeline can be exercised offline with no other data.

### Changed

- TLOG readers verify checksums and report the defining XML file for all 307 messages defined in the pinned `minimal.xml`, `standard.xml`, `common.xml` and `ardupilotmega.xml`. They also check each known MAVLink 1 message’s fixed payload length.
- CoT and NVG preserve both source clocks and label synthetic replay shifts. Undeclared domains stay Unknown (`a-u-X` in CoT). Uncorrected MSL height uses the CoT unknown HAE value `9999999.0` with explicit `m:alt_m` and `m:alt_ref`. Exports distinguish missing observations from degraded evidence and isolate malformed inputs.
- Flight log readers retain complete records before a truncated tail, account for ArduPilot `FILE` records and normalize missing-value sentinels, units and clock bases.
- The RCOU and Autoware gear reader profiles are now version 2. For archived RCOU CSVs, keep the version 1 profiles with the original files. To upgrade, run `python3 scripts/convert_ardupilot_rcout.py source-report.json new-export --source-version ardupilot-a64bad1a-rcou` on the retained input. The 14 column names change from `rcout_c<N>_reported_s` to `rcout_channel<N>_reported_s`. Channel numbers, units and values carry over.
- For a defined nonzero Autoware gear, `vehicle_gear_disposition` now reads `DEFINED_GEAR_REPORTED_PHYSICAL_GEAR_UNVERIFIED`. Use `vehicle_gear_code` to compare reports across profile versions. The values for no selection and unknown codes carry over.
- Readers of the corpus report should use `corpus_distinguishable_channel_complete` for the former numbered layer-S count. Rust callers can read `CorpusCounts::distinguishable_channel_complete`. The count still includes incidents that are both distinguishable and channel-complete.

### Known limits

Stated here as well as in the README, because a changelog is where someone looks to find out
what a version does not do yet.

- The content digest is tamper-evident, not tamper-proof: without a signature, an adversary can
  recompute it. Signing and key management are not in this preview.
- Sensors in the civil reference pack report about the platform that carries them.
- No binary is published, and no compatibility with any product, platform or device is claimed
  or tested.
- The API is not stable. Pin an exact revision.
