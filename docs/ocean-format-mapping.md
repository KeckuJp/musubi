# Argo and OceanGliders vertical profile mapping

This is the B4 mapping for one civil oceanographic cast. Its internal types and quality rules follow the ocean observation contract (2026-12-01, requirements revision `b759ac83`), the [Rust profile types](../crates/types/src/ocean.rs) and the [core MARK implementation](../crates/core/src/ocean.rs). The two writers produce CDF-1 profile extracts. Archive submission requires additional metadata, including deployment, instrument and processing history. Conventions attributes describe the field vocabulary and do not establish archive acceptance.

With `python/` on the import path, both readers accept file paths or complete bytes. The return dictionary contains `profile`, `claim`, `mark`, `digest`, `digest_scheme` and nullable `content_digest`. Both writers accept either that result or its `profile` dictionary. They return bytes and optionally write those same bytes to a path.

## Argo profile 3.1

Profile coordinates use `N_PROF` of length one. Quantities and their ASCII quality flags use `(N_PROF, N_LEVELS)`. File order determines level order. The native identity for files without Musubi metadata is the platform string, a literal colon and the decimal cycle number. Leading zeros in the platform identifier survive. The following units are the writer spellings.

| Argo variable | Units or encoding | Musubi field on import and export |
|---|---|---|
| PLATFORM_NUMBER | NC_CHAR on (N_PROF, STRING8), right-padded with spaces | platform_id, ASCII |
| CYCLE_NUMBER | NC_INT | argo.cycle_number, supplied nonnegative cycle |
| DATA_MODE | one NC_CHAR | argo.data_mode, R (real time), A (adjusted real time), D (delayed mode). Export defaults to R |
| LATITUDE | degrees_north | location.lat_deg |
| LONGITUDE | degrees_east | location.lon_deg |
| JULD | days since 1950-01-01T00:00:00Z | timestamps.observed_at, signed Unix microseconds. Add 7,305 days to Unix time on export |
| PRES | decibar | level.pressure_dbar and measurement sea_pressure_dbar |
| TEMP | degree_Celsius | measurement in_situ_temperature_deg_c |
| PSAL | psu | measurement practical_salinity_psu |
| CNDC | S/m | measurement conductivity_s_m, optional |
| Parameter_QC | one NC_CHAR per sample | measurement.qc and qc_reason from the dual QC table below |
| FORMAT_VERSION, REFERENCE_DATE_TIME | fixed text | Writer emits 3.1 and 19500101000000 |

R imports the raw variable and its QC. A and D import the corresponding `_ADJUSTED` variable and `_ADJUSTED_QC`. A/D export writes the selected values there and fills the raw channels. This operation preserves the selected science series. Recovering both original series requires retaining the source file. The reader rejects multi-profile input and BGC per-parameter mode selection. Pressure-only files give no depth datum and import as `unknown` unless one is declared in the extension. Argo export rejects level depths, per-sample positions/times, coordinate QC and unmapped measurement types. [Argo profile variable selection and QC](https://argo.ucsd.edu/data/how-to-use-argo-files/)

## OceanGliders 1.0 / CF-1.8

The writer sets global `Conventions="CF-1.8, OceanGliders-1.0"`. All science and coordinate variables use the single axis `N_MEASUREMENTS`. Native coordinates, units and QC variables carry the observations independently of the Musubi extension. Readers require the stated coordinate meanings and at least one mapped science channel. [OceanGliders format manual](https://oceangliderscommunity.github.io/OG-format-user-manual/OG_Format.html) · [CF standard names](https://cfconventions.org/Data/cf-standard-names/93/build/cf-standard-name-table.html)

| Variable | CF standard_name | Writer units | Musubi field on import and export |
|---|---|---|---|
| LATITUDE | latitude | degrees_north | location.lat_deg at the first sample |
| LONGITUDE | longitude | degrees_east | location.lon_deg at the first sample |
| TIME | time | seconds since 1970-01-01T00:00:00Z | timestamps.observed_at at the first sample, rounded to Unix microseconds |
| DEPTH | depth | m | level.depth_m, positive=down, vertical_datum=sea_surface |
| PRES | sea_water_pressure | dbar | level.pressure_dbar and sea_pressure_dbar measurement |
| TEMP | sea_water_temperature | Celsius | in_situ_temperature_deg_c |
| CT | sea_water_conservative_temperature | Celsius | conservative_temperature_deg_c |
| PSAL | sea_water_practical_salinity | 1 | practical_salinity_psu |
| SA | sea_water_absolute_salinity | g kg-1 | absolute_salinity_g_per_kg |
| CNDC | sea_water_electrical_conductivity | S m-1 | conductivity_s_m |
| SNDV | speed_of_sound_in_sea_water | m s-1 | sound_speed_m_per_s, measured or derived |
| Parameter_QC | linked by ancillary_variables | NC_BYTE | measurement.qc and qc_reason |
| TIME_QC, LATITUDE_QC, LONGITUDE_QC, DEPTH_QC | linked by ancillary_variables when present | NC_BYTE | coordinate_qc, raw code vectors |
| Global id, platform_id | text | — | profile_id, platform_id. Reader also accepts platform_serial_number |

Varying sample coordinates are retained in `profile.sample_coordinates` as parallel `lat_deg`, `lon_deg` and `observed_at` arrays. Export repeats the profile coordinates when those arrays are absent. It rejects disagreement with the first sample. Converting pressure-only Argo to OceanGliders yields a filled DEPTH channel. No equation converts pressure to depth. An actual depth series requires the sea-surface datum.

## Dual measurement QC

Each wire code translates in both directions. The Python strings correspond to the Rust enum variants. The core enum discriminants have a different order from the wire codes.

| Argo NC_CHAR | OceanGliders NC_BYTE | QualityFlag | qc_reason on native input |
|---|---:|---|---|
| '0' | 0 | not_evaluated | null |
| '1' | 1 | good | null |
| '2' | 2 | probably_good | null |
| '3' | 3 | probably_bad | null |
| '4' | 4 | bad | null |
| '5' | 5 | changed | null |
| '6' | 6 | not_evaluated | raw-qc:6 |
| '7' | 7 | not_evaluated | raw-qc:7 |
| '8' | 8 | interpolated | null |
| '9' | 9 | missing | null |

Codes 6 and 7 retain their uninterpreted wire value across formats. Other codes outside this table, including blank QC, fail closed. Missing numeric values and QC are independent. A fill value produces `value=None` while preserving the reported flag. An absent column in a sparse input row exports as fill plus QC 9. A pressure coordinate supplied without a pressure measurement exports with QC 0. The extension records which measurements were present.

## Other profile fields and physical distinctions

| Profile field | Representation and import rule |
|---|---|
| profile_id | Extension preserves arbitrary IDs. Native fallbacks are specified for each format above |
| kind | observed, estimated, forecast or unknown. Native observation files default to observed. Explicit kind survives export independently of per-quantity provenance |
| location.depth_m, location.pressure_dbar, location.vertical_datum | Profile-wide location metadata in the extension. Each level carries its own vertical coordinates |
| timestamps.received_at, timestamps.time_confidence | Extension stores receipt milliseconds and time confidence. Native files without these fields import with null receipt and confidence 0.0 |
| levels[].level_qc, qc_reason_codes | Extension preserves the flag and ordered strings. Native inputs default to not_evaluated and an empty list |
| measurements[].provenance | Either the string measured or an object with formula_id for a derived value. Native pressure, in-situ temperature, practical salinity and conductivity channels default to measured. Native CT, SA and SNDV require explicit provenance for this mapping |
| measurements[].qc_reason, measurement order | Extension retains free-text reasons, original measurement order and sparse row membership |
| argo.cycle_number, argo.data_mode | Native Argo fields. OceanGliders stores them in the optional musubi_argo global attribute |

In-situ and conservative temperature, practical and absolute salinity, and total and sea pressure represent distinct physical quantities. Both adapters reject total pressure and conductivity in mS/cm on export. The caller must supply an explicit conversion to use those values. `level.pressure_dbar` and a supplied sea-pressure measurement must agree.

The global NC_CHAR attribute `musubi_profile_metadata` contains JSON for the profile fields without a native representation. The numeric series and wire QC stay in native variables. OceanGliders also emits `musubi_provenance="measured"` or `musubi_formula_id` when a quantity has a single provenance across the cast. Per-sample origins in the extension can distinguish a sound-speed sensor from sound speed calculated by a named equation at another level. Derived quantities can occur in observed, estimated and forecast profiles.

## MARK, digest and binary representation

MARK uses the core status and sorted reason codes. Nonfinite unmasked inputs fail closed. Bad coordinates and out-of-range finite time confidence produce INVALID. Suspect flags, unknown datum/kind, low time confidence or a missing vertical coordinate produce DEGRADED. The claim uses the profile ID, confidence 0.0, absent confidence basis and empty MARK provenance.

With a known receipt time, `content_digest` and `digest` are the lowercase hex SHA-256 of the [core canonical envelope bytes](../crates/core/src/lib.rs), with absent classification. A caller can provide actual receipt milliseconds through the reader's keyword-only `received_at`. For an archive with no receipt, the reader returns `content_digest=None` and a deterministic `digest` in the `musubi-offline-profile-v1` scheme. That scheme prefixes the canonical sequence with its name and one zero byte, and omits the absent receipt. Both schemes cover the Rust profile and claim fields. Auxiliary sample coordinates, coordinate QC, cycle/mode and the original container bytes lie outside the Rust digest contract.

The [classic codec](../python/musubi_ocean/netcdf3.py) exposes typed attributes, flat row-major numeric vectors and byte strings. It supports all six classic types, fixed and interleaved unlimited dimensions, four-byte alignment and the single-record-variable unpadded-slab exception. Numeric science channels are written as NC_DOUBLE to preserve Musubi f64 values. The adapters mask declared fill and missing-value sentinels, or the classic default fill when no explicit fill is present. Writers reject fill collisions and time precision loss. The codec accepts complete CDF-1 files with explicit record counts. CDF-2, HDF5, streaming counts and packed science variables are outside this mapping. [Unidata classic format specification](https://docs.unidata.ucar.edu/netcdf-c/4.10.0/file_format_specifications.html)
