use musubi_reference_types::{ChannelId, ClockBasis, FamilyProfile};

use crate::flight_log::{FlightLogLimits, TruncatedTail, VersionEntry, describe_measurement};
use crate::{FieldValue, Observation, ProfileReader, ReadError, observation};

/// PX4 `.ulg` reader。
#[derive(Debug, Clone, Copy, Default)]
pub struct Px4UlgReader;

/// Unsupported records are retained byte-for-byte, never promoted to observations.
#[derive(Debug)]
pub struct UnsupportedRecord {
    pub offset: usize,
    pub reason: &'static str,
    pub bytes: Vec<u8>,
}

#[derive(Debug)]
pub struct ReadReport {
    pub truncated_tail: Option<TruncatedTail>,
    pub firmware_versions: Vec<VersionEntry>,
    /// Complete non-observation messages, including I/M/P/C, in file order.
    pub metadata_records: Vec<UnsupportedRecord>,
    /// D observations belong to this explicitly selected uORB instance.
    pub selected_multi_id: u8,
    pub observations: Vec<Observation>,
    pub unsupported_records: Vec<UnsupportedRecord>,
    pub data_records: usize,
    pub decoded_data_records: usize,
}

const MAGIC: [u8; 7] = [0x55, 0x4C, 0x6F, 0x67, 0x01, 0x12, 0x35];

fn info_parts(p: &[u8], offset: usize) -> Result<(&str, &[u8]), ReadError> {
    let (key, value) = p
        .split_first()
        .and_then(|(&n, rest)| rest.split_at_checked(usize::from(n)))
        .ok_or_else(|| ReadError::Malformed {
            offset,
            what: "ULog I: incomplete info key".into(),
        })?;
    Ok((text_field(key, offset, b'I')?, value))
}

fn text_field(bytes: &[u8], offset: usize, kind: u8) -> Result<&str, ReadError> {
    std::str::from_utf8(bytes).map_err(|_| ReadError::Malformed {
        offset,
        what: format!("ULog type {kind:#04x}: invalid UTF-8 before the end of text"),
    })
}

#[derive(Debug, Clone)]
struct Field {
    ty: String,
    name: String,
    count: usize,
    top_level: bool,
}

fn type_len(ty: &str) -> Option<usize> {
    Some(match ty {
        "int8_t" | "uint8_t" | "bool" | "char" => 1,
        "int16_t" | "uint16_t" => 2,
        "int32_t" | "uint32_t" | "float" => 4,
        "int64_t" | "uint64_t" | "double" => 8,
        _ => return None,
    })
}

fn decode_scalar(ty: &str, b: &[u8]) -> FieldValue {
    match ty {
        "int8_t" => FieldValue::I64(i64::from(b[0] as i8)),
        "uint8_t" | "bool" => FieldValue::I64(i64::from(b[0])),
        "int16_t" => FieldValue::I64(i64::from(i16::from_le_bytes([b[0], b[1]]))),
        "uint16_t" => FieldValue::I64(i64::from(u16::from_le_bytes([b[0], b[1]]))),
        "int32_t" => FieldValue::I64(i64::from(i32::from_le_bytes([b[0], b[1], b[2], b[3]]))),
        "uint32_t" => FieldValue::I64(i64::from(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))),
        "float" => FieldValue::float32_bits(b[..4].try_into().expect("checked scalar length")),
        "int64_t" => FieldValue::I64(i64::from_le_bytes(b[..8].try_into().unwrap_or([0; 8]))),
        "uint64_t" => {
            FieldValue::I64(u64::from_le_bytes(b[..8].try_into().unwrap_or([0; 8])) as i64)
        }
        "double" => FieldValue::float64_bits(b[..8].try_into().expect("checked scalar length")),
        _ => FieldValue::Blank,
    }
}

/// PX4 BatteryStatus.msg declares -1 for missing current, 0 for missing voltage,
/// and [0,1] for remaining capacity. Signed current is meaningful otherwise.
fn normalize_battery(
    field: &Field,
    key: &str,
    value: &mut FieldValue,
    fields: &mut Vec<(String, FieldValue)>,
) {
    let (unit, alias) = match (field.name.as_str(), field.ty.as_str()) {
        ("current_a", "float") => ("A", Some("battery_current_a")),
        ("current_average_a", "float") => ("A", None),
        ("remaining", "float") => ("1", Some("battery_remaining_fraction")),
        ("voltage_v", "float") => ("V", Some("battery_voltage_v")),
        ("temperature", "float") => ("degC", Some("battery_temperature_k")),
        ("discharged_mah", "float") => ("mAh", None),
        ("time_remaining_s", "float") => ("s", None),
        ("scale", "float") | ("cell_count", "uint8_t") => ("1", None),
        _ => return,
    };
    let number = value.as_f64().filter(|&n| match field.name.as_str() {
        "current_a" | "current_average_a" => n != -1.0,
        "remaining" => (0.0..=1.0).contains(&n),
        "voltage_v" | "cell_count" => n > 0.0,
        "discharged_mah" | "time_remaining_s" => n >= 0.0,
        "scale" => n >= 1.0,
        _ => true,
    });
    if number.is_none() {
        *value = FieldValue::Blank;
    }
    describe_measurement(fields, key, unit, number.is_some());
    if let Some(alias) = alias {
        let (unit, number) = if alias == "battery_temperature_k" {
            ("K", number.map(|n| n + 273.15))
        } else {
            (unit, number)
        };
        fields.push((
            alias.into(),
            number.map_or(FieldValue::Blank, FieldValue::F64),
        ));
        describe_measurement(fields, alias, unit, number.is_some());
    }
}

fn parse_format(def: &str) -> Option<(String, Vec<Field>)> {
    let (name, rest) = def.split_once(':')?;
    let mut fields = Vec::new();
    for item in rest.split(';').filter(|s| !s.is_empty()) {
        let (ty, fname) = item.trim().split_once(' ')?;
        let (ty, count) = match ty.split_once('[') {
            Some((t, n)) => (t.to_string(), n.strip_suffix(']')?.parse().ok()?),
            None => (ty.to_string(), 1),
        };
        fields.push(Field {
            ty,
            name: fname.to_string(),
            count,
            top_level: true,
        });
    }
    Some((name.to_string(), fields))
}

type Formats = std::collections::BTreeMap<String, Vec<Field>>;

fn flatten_fields(fields: &[Field], formats: &Formats) -> Option<Vec<Field>> {
    fn expand(
        fields: &[Field],
        formats: &Formats,
        prefix: &str,
        depth: usize,
        remaining: &mut usize,
        out: &mut Vec<Field>,
    ) -> Option<()> {
        if depth > 8 || fields.is_empty() {
            return None;
        }
        for field in fields {
            if field.count == 0 || field.count > 4096 {
                return None;
            }
            if prefix.len() + field.name.len() > 1024 {
                return None;
            }
            let name = format!("{prefix}{}", field.name);
            if type_len(&field.ty).is_some() {
                let cost = if field.ty == "char" { 1 } else { field.count };
                *remaining = remaining.checked_sub(cost)?;
                let mut flat = field.clone();
                flat.name = name;
                flat.top_level = depth == 0;
                out.push(flat);
            } else {
                let nested = formats.get(&field.ty)?;
                for index in 0..field.count {
                    let child = if field.count == 1 {
                        format!("{name}.")
                    } else {
                        format!("{name}[{index}].")
                    };
                    expand(nested, formats, &child, depth + 1, remaining, out)?;
                }
            }
        }
        Some(())
    }
    let mut out = Vec::new();
    expand(fields, formats, "", 0, &mut 4096, &mut out)?;
    Some(out)
}

/// topic 名 → channel。
#[must_use]
pub fn channel_for(topic: &str) -> ChannelId {
    match topic {
        "sensor_gps" | "vehicle_gps_position" | "estimator_status" | "estimator_status_flags" => {
            ChannelId::GpsEkf
        }
        "input_rc" => ChannelId::Rc,
        "telemetry_status" => ChannelId::LinkStats,
        "vehicle_status" | "failsafe_flags" | "battery_status" => ChannelId::Event,
        _ => ChannelId::Onboard,
    }
}

impl ProfileReader for Px4UlgReader {
    fn format_id(&self) -> &'static str {
        "px4_ulog"
    }
    fn read(&self, profile: &FamilyProfile, bytes: &[u8]) -> Result<Vec<Observation>, ReadError> {
        let report = self.read_report(profile, bytes)?;
        if let Some(record) = report
            .unsupported_records
            .iter()
            .find(|r| r.reason != "unselected instance")
        {
            return Err(ReadError::UnsupportedFormat {
                format: format!(
                    "ULog D at byte {}: {}; inspect read_report",
                    record.offset, record.reason
                ),
            });
        }
        Ok(report.observations)
    }
}

impl Px4UlgReader {
    /// Includes metadata, skipped subscriptions and any incomplete tail.
    pub fn read_report(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
    ) -> Result<ReadReport, ReadError> {
        self.read_instance_report(profile, bytes, 0)
    }

    /// Read one instance without combining sensors. Other D records remain in the report.
    /// Logging/dropout observations are file-wide, not attributed to the selected sensor.
    pub fn read_instance_report(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        selected_multi_id: u8,
    ) -> Result<ReadReport, ReadError> {
        self.read_instance_report_with_limits(
            profile,
            bytes,
            selected_multi_id,
            FlightLogLimits::default(),
        )
    }

    pub fn read_report_with_limits(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        self.read_instance_report_with_limits(profile, bytes, 0, limits)
    }

    pub fn read_instance_report_with_limits(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        selected_multi_id: u8,
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        limits.check_file(bytes.len(), "ULog")?;
        let mut profile = profile.clone();
        profile.default_clock_basis = ClockBasis::BootRelative;
        let profile = &profile;
        if profile.format != "px4_ulog" {
            return Err(ReadError::Profile("expected px4_ulog profile".into()));
        }
        if bytes.len() < 16 {
            return Err(ReadError::Malformed {
                offset: bytes.len(),
                what: "ULog header: expected 16 bytes before the first message".into(),
            });
        }
        if bytes[..7] != MAGIC {
            return Err(ReadError::Malformed {
                offset: 0,
                what: "not a ULog file (bad magic)".into(),
            });
        }
        if bytes[7] != 1 {
            return Err(ReadError::UnsupportedFormat {
                format: format!(
                    "ULog header at byte 7: unsupported version {}; use a version-compatible reader",
                    bytes[7]
                ),
            });
        }
        let mut formats = Formats::new();
        let mut subs: Vec<Option<String>> = vec![None; 65_536];
        let mut unselected = vec![false; 65_536];
        let mut firmware_versions = Vec::new();
        let mut metadata_records = Vec::new();
        let mut count = 0;
        let mut field_bytes = 0;
        let mut last_timestamp = vec![None; 65_536];
        let mut out = Vec::new();
        let mut unsupported_records = Vec::new();
        let mut data_records = 0;
        let mut decoded_data_records = 0;
        let mut off = 16usize;
        let nonpadding_end = bytes.iter().rposition(|&b| b != 0).map_or(0, |i| i + 1);
        while off + 3 <= bytes.len() {
            if off >= nonpadding_end {
                break;
            }
            let size = usize::from(u16::from_le_bytes([bytes[off], bytes[off + 1]]));
            let ty = bytes[off + 2];
            let start = off + 3;
            let end = start + size;
            if end > bytes.len() {
                break;
            }
            limits.check_record(count, off, ty)?;
            count += 1;
            let p = &bytes[start..end];
            match ty {
                b'B' => {
                    if p.len() < 40 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog B: short flag-bits message".into(),
                        });
                    }
                    if p[8..16].iter().any(|v| *v != 0) || p[16..40].iter().any(|v| *v != 0) {
                        return Err(ReadError::UnsupportedFormat {
                            format: format!(
                                "ULog B at byte {off}: incompatibility flags or appended segments require a compatible reader"
                            ),
                        });
                    }
                }
                b'F' => {
                    let def = text_field(p, off, ty)?;
                    let (name, definition) = parse_format(def)
                        .filter(|(name, fields)| {
                            !name.is_empty() && name.len() <= 255 && !fields.is_empty()
                        })
                        .ok_or_else(|| ReadError::Malformed {
                            offset: off,
                            what:
                                "ULog F: invalid format definition or topic name exceeds 255 bytes"
                                    .into(),
                        })?;
                    formats.entry(name).or_insert(definition);
                }
                b'A' => {
                    if p.len() < 3 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "short A message".into(),
                        });
                    }
                    let multi_id = p[0];
                    let msg_id = usize::from(u16::from_le_bytes([p[1], p[2]]));
                    last_timestamp[msg_id] = None;
                    let name = text_field(&p[3..], off, ty)?.to_owned();
                    unselected[msg_id] = multi_id != selected_multi_id;
                    subs[msg_id] = (multi_id == selected_multi_id && formats.contains_key(&name))
                        .then_some(name);
                }
                b'R' => {
                    if p.len() != 2 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog R: invalid remove-subscription message".into(),
                        });
                    }
                    let msg_id = usize::from(u16::from_le_bytes([p[0], p[1]]));
                    subs[msg_id] = None;
                    unselected[msg_id] = false;
                    last_timestamp[msg_id] = None;
                }
                b'D' => {
                    data_records += 1;
                    if p.len() < 2 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "short D message".into(),
                        });
                    }
                    let msg_id = usize::from(u16::from_le_bytes([p[0], p[1]]));
                    let Some((topic, definition)) = subs[msg_id]
                        .as_ref()
                        .and_then(|name| formats.get_key_value(name))
                    else {
                        unsupported_records.push(UnsupportedRecord {
                            offset: off,
                            reason: if unselected[msg_id] {
                                "unselected instance"
                            } else {
                                "unresolved subscription"
                            },
                            bytes: bytes[off..end].to_vec(),
                        });
                        off = end;
                        continue; // Unselected instances and unknown subscriptions stay accounted.
                    };
                    let Some(fields) = flatten_fields(definition, &formats) else {
                        unsupported_records.push(UnsupportedRecord {
                            offset: off,
                            reason: "unknown, cyclic or oversized nested definition",
                            bytes: bytes[off..end].to_vec(),
                        });
                        off = end;
                        continue;
                    };
                    let body = &p[2..];
                    let mut vals: Vec<(String, FieldValue)> = Vec::with_capacity(fields.len());
                    let mut pos = 0usize;
                    let mut ok = true;
                    for (field_index, f) in fields.iter().enumerate() {
                        let Some(n) = type_len(&f.ty) else {
                            ok = false;
                            break;
                        };
                        // ULog permits only the final padding field to be omitted.
                        if f.name
                            .rsplit('.')
                            .next()
                            .is_some_and(|name| name.starts_with("_padding"))
                        {
                            if f.top_level && field_index + 1 == fields.len() && pos == body.len() {
                                continue;
                            }
                            let Some(end) = n
                                .checked_mul(f.count)
                                .and_then(|size| pos.checked_add(size))
                                .filter(|end| *end <= body.len())
                            else {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog D: truncated padding field".into(),
                                });
                            };
                            pos = end;
                            continue;
                        }
                        if f.ty == "char" {
                            let Some(end) =
                                pos.checked_add(f.count).filter(|end| *end <= body.len())
                            else {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog D: truncated char field".into(),
                                });
                            };
                            vals.push((
                                format!("{topic}.{}", f.name),
                                FieldValue::Text(
                                    text_field(
                                        body[pos..end]
                                            .split(|b| *b == 0)
                                            .next()
                                            .unwrap_or_default(),
                                        off,
                                        ty,
                                    )?
                                    .to_owned(),
                                ),
                            ));
                            pos += f.count;
                            continue;
                        }
                        for i in 0..f.count {
                            if pos + n > body.len() {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog D: truncated scalar field".into(),
                                });
                            }
                            if f.ty == "uint64_t"
                                && u64::from_le_bytes(
                                    body[pos..pos + 8]
                                        .try_into()
                                        .expect("checked scalar length"),
                                ) > i64::MAX as u64
                            {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog D: uint64 exceeds common signed integer range"
                                        .into(),
                                });
                            }
                            if f.ty == "bool" && body[pos] > 1 {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog D: bool must be zero or one".into(),
                                });
                            }
                            let key = if f.count == 1 {
                                format!("{topic}.{}", f.name)
                            } else {
                                format!("{topic}.{}[{i}]", f.name)
                            };
                            let mut value = decode_scalar(&f.ty, &body[pos..pos + n]);
                            if topic == "battery_status" && f.count == 1 {
                                normalize_battery(f, &key, &mut value, &mut vals);
                            }
                            vals.push((key, value));
                            pos += n;
                        }
                    }
                    if !ok {
                        unsupported_records.push(UnsupportedRecord {
                            offset: off,
                            reason: "nested or unknown field type",
                            bytes: bytes[off..end].to_vec(),
                        });
                        off = end;
                        continue; // nested／未知 type は skip（padding 以外は予期しない＝honest skip）。
                    }
                    if pos != body.len()
                        || vals
                            .iter()
                            .map(|(name, _)| name)
                            .collect::<std::collections::BTreeSet<_>>()
                            .len()
                            != vals.len()
                    {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog D: field collision or trailing data".into(),
                        });
                    }
                    if fields.iter().filter(|f| f.name == "timestamp").count() != 1
                        || !fields
                            .iter()
                            .any(|f| f.name == "timestamp" && f.ty == "uint64_t" && f.count == 1)
                    {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog D requires one uint64 timestamp".into(),
                        });
                    }
                    let t_us = vals
                        .iter()
                        .find(|(k, _)| k == &format!("{topic}.timestamp"))
                        .and_then(|(_, v)| match v {
                            FieldValue::I64(i) => Some(*i),
                            _ => None,
                        })
                        .ok_or_else(|| ReadError::Malformed {
                            offset: off,
                            what: "ULog D: missing timestamp value".into(),
                        })?;
                    if last_timestamp[msg_id].is_some_and(|previous| t_us < previous) {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog D: decreasing subscription timestamp".into(),
                        });
                    }
                    last_timestamp[msg_id] = Some(t_us);
                    let get = |k: &str| {
                        vals.iter()
                            .find(|(n, _)| n == &format!("{topic}.{k}"))
                            .and_then(|(_, v)| v.as_f64())
                    };
                    let channel = channel_for(topic);
                    let stale = topic == "input_rc"
                        && (get("rc_lost").is_some_and(|v| v > 0.0)
                            || get("link_quality").is_some_and(|v| v <= 0.0));
                    let anchor = if topic == "sensor_gps" {
                        vals.iter()
                            .find(|(key, _)| key == "sensor_gps.time_utc_usec")
                            .and_then(|(_, value)| match value {
                                FieldValue::I64(v) if *v > 946_684_800_000_000 => Some(*v),
                                _ => None,
                            })
                    } else {
                        None
                    };
                    limits.charge_fields(&mut field_bytes, &vals, off, ty)?;
                    let mut o = observation(profile, t_us / 1000, channel, vals.clone(), stale);
                    o.t_boot_us = Some(t_us.max(0) as u64);
                    o.anchor_unix_us = anchor;
                    out.push(o);
                    decoded_data_records += 1;
                    // input_rc／telemetry_status の link 系 field は link_stats channel にも出す（recorded-input contract CH-LINKSTATS）。
                    if topic == "input_rc" {
                        let link: Vec<(String, FieldValue)> = vals
                            .iter()
                            .filter(|(k, _)| {
                                k.ends_with(".rssi")
                                    || k.ends_with(".rssi_dbm")
                                    || k.ends_with(".link_quality")
                            })
                            .cloned()
                            .collect();
                        limits.charge_fields(&mut field_bytes, &link, off, ty)?;
                        let mut l =
                            observation(profile, t_us / 1000, ChannelId::LinkStats, link, stale);
                        l.t_boot_us = Some(t_us.max(0) as u64);
                        out.push(l);
                    }
                }
                b'L' => {
                    if p.len() < 9 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "short L message".into(),
                        });
                    }
                    // Keep the declared wire field for profiles that label ASCII codes.
                    let level = p[0];
                    let severity = match level {
                        b'0' => "EMERG",
                        b'1' => "ALERT",
                        b'2' => "CRIT",
                        b'3' => "ERR",
                        b'4' => "WARNING",
                        b'5' => "NOTICE",
                        b'6' => "INFO",
                        b'7' => "DEBUG",
                        _ => "UNKNOWN",
                    };
                    let t_us = u64::from_le_bytes(p[1..9].try_into().unwrap_or([0; 8]));
                    let text = text_field(&p[9..], off, ty)?.to_owned();
                    let fields = vec![
                        ("log.level".to_string(), FieldValue::I64(i64::from(level))),
                        ("log.severity".into(), FieldValue::Text(severity.into())),
                        ("log.message".to_string(), FieldValue::Text(text)),
                    ];
                    limits.charge_fields(&mut field_bytes, &fields, off, ty)?;
                    let mut o = observation(
                        profile,
                        (t_us / 1000) as i64,
                        ChannelId::Event,
                        fields,
                        false,
                    );
                    o.t_boot_us = Some(t_us);
                    out.push(o);
                }
                b'O' => {
                    if p.len() != 2 {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: "ULog O: dropout requires exactly two bytes".into(),
                        });
                    }
                    let dur = u16::from_le_bytes([p[0], p[1]]);
                    let last_t = out.last().map_or(0, |o: &Observation| o.t_ms);
                    let fields = vec![(
                        "dropout.duration_ms".to_string(),
                        FieldValue::I64(i64::from(dur)),
                    )];
                    limits.charge_fields(&mut field_bytes, &fields, off, ty)?;
                    out.push(observation(
                        profile,
                        last_t,
                        ChannelId::Onboard,
                        fields,
                        true,
                    ));
                }
                // I／M／P／Q／C／S は構造・metadata（観測にしない）。
                _ => {
                    if ty == b'I' {
                        let (key, value) = info_parts(p, off)?;
                        if let Some((encoding, name)) = key.split_once(' ')
                            && matches!(name, "ver_sw" | "ver_sw_release" | "ver_sw_branch")
                        {
                            let value = if encoding.starts_with("char[")
                                && encoding.ends_with(']')
                                && encoding[5..encoding.len() - 1].parse::<usize>()
                                    == Ok(value.len())
                            {
                                FieldValue::Text(
                                    text_field(
                                        value.split(|b| *b == 0).next().unwrap_or_default(),
                                        off,
                                        ty,
                                    )?
                                    .to_owned(),
                                )
                            } else if encoding == "uint32_t" && value.len() == 4 {
                                decode_scalar(encoding, value)
                            } else {
                                return Err(ReadError::Malformed {
                                    offset: off,
                                    what: "ULog I: inconsistent firmware info encoding or size"
                                        .into(),
                                });
                            };
                            firmware_versions.push(VersionEntry {
                                offset: off,
                                key: name.into(),
                                value,
                            });
                        }
                    }
                    metadata_records.push(UnsupportedRecord {
                        offset: off,
                        reason: "ULog metadata or unhandled message",
                        bytes: bytes[off..end].to_vec(),
                    });
                }
            }
            off = end;
        }
        let truncated_tail = (off < bytes.len()).then(|| TruncatedTail {
            offset: off,
            trailing_bytes: bytes.len() - off,
            record_type: bytes.get(off + 2).copied(),
        });
        Ok(ReadReport {
            truncated_tail,
            firmware_versions,
            metadata_records,
            selected_multi_id,
            observations: out,
            unsupported_records,
            data_records,
            decoded_data_records,
        })
    }
}

/// Profile whose `vehicle_status` layout and `vehicle_type` enum are qualified at upstream PX4
/// `4842c542b80e7dcc433424984aed98907e054052` (`msg/versioned/VehicleStatus.msg`, MESSAGE_VERSION 1).
pub const PX4_4842C542_VEHICLE_STATE_PROFILE: &str = "upstream_px4_4842c542_vehicle_state_v1";
/// Basis carried with an Air result: the producer's own report, never authenticated airframe identity.
pub const REPORTED_AIR_BASIS: &str = "reported_vehicle_status_vehicle_type_rotary_or_fixed_wing_upstream_px4_4842c542_not_authenticated";

/// Session-level domain from the producer's same-file `vehicle_status.vehicle_type` reports.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ReportedDomain {
    pub platform_domain: musubi_types::PlatformDomain,
    /// Why this domain (or Unknown) was returned; Unknown always names its reason.
    pub basis: &'static str,
    /// Number of `vehicle_status` observations examined, and per reported `vehicle_type` code.
    pub status_records: usize,
    pub vehicle_type_counts: std::collections::BTreeMap<i64, usize>,
    /// Boot-relative time of the first and last examined report; the qualification is session-level.
    pub first_status_t_boot_us: Option<u64>,
    pub last_status_t_boot_us: Option<u64>,
}

/// Opt-in: project the producer's reported locomotion to the common Air domain for the pinned
/// upstream profile only. `vehicle_type` 1 (rotary wing) and 2 (fixed wing) are both Air, so a VTOL
/// changing between them stays Air; 0 (unspecified) is no evidence. Anything else refuses Air: no
/// report, an undecoded value, an undefined code, a rover (3) report, or rover mixed with air codes.
/// VTOL capability and transition flags stay separate fields; nothing is read from a file name.
#[must_use]
pub fn qualify_reported_air_domain(profile: &FamilyProfile, report: &ReadReport) -> ReportedDomain {
    use musubi_types::PlatformDomain;
    let mut result = ReportedDomain {
        platform_domain: PlatformDomain::Unknown,
        basis: "profile_is_not_the_qualified_upstream_px4_4842c542_vehicle_state_profile",
        status_records: 0,
        vehicle_type_counts: std::collections::BTreeMap::new(),
        first_status_t_boot_us: None,
        last_status_t_boot_us: None,
    };
    if profile.profile_id != PX4_4842C542_VEHICLE_STATE_PROFILE {
        return result;
    }
    let mut undecoded = false;
    for o in &report.observations {
        let Some((_, value)) = o
            .fields
            .iter()
            .find(|(k, _)| k == "vehicle_status.vehicle_type")
        else {
            continue;
        };
        result.status_records += 1;
        result.first_status_t_boot_us = result.first_status_t_boot_us.or(o.t_boot_us);
        result.last_status_t_boot_us = o.t_boot_us.or(result.last_status_t_boot_us);
        match value {
            FieldValue::I64(code) => *result.vehicle_type_counts.entry(*code).or_default() += 1,
            _ => undecoded = true,
        }
    }
    let codes: Vec<i64> = result.vehicle_type_counts.keys().copied().collect();
    let air = codes.iter().any(|c| matches!(c, 1 | 2));
    result.basis = if result.status_records == 0 {
        "no_vehicle_status_report_in_this_session"
    } else if undecoded {
        "vehicle_type_not_decoded_as_an_integer"
    } else if codes.iter().any(|c| !(0..=3).contains(c)) {
        "undefined_vehicle_type_code_reported"
    } else if codes.contains(&3) && air {
        "conflicting_rover_and_air_locomotion_reports_in_one_session"
    } else if codes.contains(&3) {
        "reported_rover_locomotion_is_not_air"
    } else if air {
        result.platform_domain = PlatformDomain::Air;
        REPORTED_AIR_BASIS
    } else {
        "only_unspecified_vehicle_type_reported"
    };
    result
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_keeps_versions_metadata_clock_unknowns_and_every_partial_data_tail() {
        let mut profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "synthetic",
        )
        .unwrap();
        profile.default_clock_basis = ClockBasis::HostReceived;
        let mut bytes = MAGIC.to_vec();
        bytes.extend([1, 0, 0, 0, 0, 0, 0, 0, 0]);
        fn append(output: &mut Vec<u8>, kind: u8, payload: &[u8]) {
            output.extend((payload.len() as u16).to_le_bytes());
            output.push(kind);
            output.extend(payload);
        }
        let key = b"char[5] ver_sw";
        let mut info = vec![key.len() as u8];
        info.extend(key);
        info.extend(b"1.2.3");
        append(&mut bytes, b'I', &info);
        append(&mut bytes, b'P', b"\x09int32_t X\x01\0\0\0");
        append(&mut bytes, b'M', b"\0\x09char[1] Xx");
        append(&mut bytes, b'C', b"6\0\0\0\0\0\0\0\0\0\0tag");
        append(&mut bytes,b'F',b"battery_status:uint64_t timestamp;float current_a;float remaining;float temperature;char[3] label;");
        append(&mut bytes, b'A', b"\0\0\0battery_status");
        for (i, current, remaining, temp) in [(1, -1.0f32, -1.0f32, f32::NAN), (2, -2.0, 0.0, 25.0)]
        {
            let mut data = vec![0, 0];
            data.extend((i * 1000u64).to_le_bytes());
            for value in [current, remaining, temp] {
                data.extend(value.to_le_bytes());
            }
            data.extend([b'A', 0, 255]);
            append(&mut bytes, b'D', &data);
        }
        let report = Px4UlgReader.read_report(&profile, &bytes).unwrap();
        assert_eq!(
            report
                .metadata_records
                .iter()
                .map(|r| r.bytes[2])
                .collect::<Vec<_>>(),
            b"IPMC"
        );
        assert_eq!(
            report.firmware_versions[0].value,
            FieldValue::Text("1.2.3".into())
        );
        let rows = report.observations;
        for key in ["current_a", "remaining", "temperature"] {
            assert_eq!(
                crate::field(&rows[0], &format!("battery_status.{key}")),
                Some(&FieldValue::Blank)
            );
            assert_eq!(
                crate::field(&rows[0], &format!("battery_status.{key}.validity")),
                Some(&FieldValue::Text("unknown".into()))
            );
        }
        assert_eq!(
            crate::field(&rows[1], "battery_status.current_a"),
            Some(&FieldValue::F64(-2.0))
        );
        assert_eq!(
            crate::field(&rows[1], "battery_status.temperature"),
            Some(&FieldValue::F64(25.0))
        );
        assert_eq!(
            crate::field(&rows[1], "battery_status.temperature.unit"),
            Some(&FieldValue::Text("degC".into()))
        );
        assert_eq!(
            crate::field(&rows[1], "battery_status.label"),
            Some(&FieldValue::Text("A".into()))
        );
        assert!(
            rows.iter()
                .all(|o| o.clock_basis == ClockBasis::BootRelative && o.wall_ms.is_none())
        );
        assert_eq!(
            crate::field(&rows[1], "battery_temperature_k"),
            Some(&FieldValue::F64(298.15))
        );
        let mut out_of_range = bytes.clone();
        let len = out_of_range.len();
        out_of_range[len - 11..len - 7].copy_from_slice(&1.5_f32.to_le_bytes());
        let out = Px4UlgReader.read_report(&profile, &out_of_range).unwrap();
        assert_eq!(
            crate::field(&out.observations[1], "battery_remaining_fraction"),
            Some(&FieldValue::Blank)
        );
        let mut logged = bytes.clone();
        append(&mut logged, b'L', b"6\0\0\0\0\0\0\0\0hello");
        let extra = Px4UlgReader.read(&profile, &logged).unwrap();
        assert_eq!(
            crate::field(extra.last().unwrap(), "log.severity"),
            Some(&FieldValue::Text("INFO".into()))
        );
        for index in (16..bytes.len()).step_by(3) {
            let mut mutated = bytes.clone();
            mutated[index] ^= 0xff;
            if let Ok(report) = Px4UlgReader.read_report(&profile, &mutated) {
                assert!(report.decoded_data_records <= report.data_records);
                assert!(
                    report
                        .truncated_tail
                        .is_none_or(|t| t.offset + t.trailing_bytes == mutated.len())
                );
            }
        }
        let frame = &bytes[bytes.len() - 28..];
        assert_eq!(frame[2], b'D');
        for cut in 1..frame.len() {
            let partial = [&bytes[..], &frame[..cut]].concat();
            let report = Px4UlgReader.read_report(&profile, &partial).unwrap();
            assert_eq!(report.observations, rows);
            assert_eq!(
                report.truncated_tail.unwrap(),
                TruncatedTail {
                    offset: bytes.len(),
                    trailing_bytes: cut,
                    record_type: (cut >= 3).then_some(b'D')
                }
            );
        }
        for limits in [
            FlightLogLimits {
                max_records: 0,
                ..Default::default()
            },
            FlightLogLimits {
                max_file_bytes: 16,
                ..Default::default()
            },
        ] {
            assert!(
                Px4UlgReader
                    .read_report_with_limits(&profile, &bytes, limits)
                    .unwrap_err()
                    .to_string()
                    .contains("byte 16")
            );
        }
        let error = Px4UlgReader
            .read_report_with_limits(
                &profile,
                &bytes,
                FlightLogLimits {
                    max_field_bytes: 1,
                    ..Default::default()
                },
            )
            .unwrap_err()
            .to_string();
        assert!(error.contains("0x44") && error.contains("max_field_bytes"));
    }

    #[test]
    fn nonfinite_bits_boolean_and_dropout_boundaries() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        let base = || {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            bytes
        };
        for (f, d) in [
            (0x7fc01234_u32, 0xfff0000000000000_u64),
            (0xff800000, 0x7ff8000000001234),
        ] {
            let mut bytes = base();
            message(
                &mut bytes,
                b'F',
                b"sample:uint64_t timestamp;float x;double y;bool valid;",
            );
            message(&mut bytes, b'A', b"\0\0\0sample");
            let mut data = vec![0, 0];
            data.extend_from_slice(&1000_u64.to_le_bytes());
            data.extend_from_slice(&f.to_le_bytes());
            data.extend_from_slice(&d.to_le_bytes());
            data.push(1);
            message(&mut bytes, b'D', &data);
            let report = Px4UlgReader.read_report(&profile, &bytes).unwrap();
            let fields = &report.observations[0].fields;
            assert!(fields.contains(&(
                "sample.x".into(),
                FieldValue::Text(format!("nonfinite_float32:0x{f:08x}"))
            )));
            assert!(fields.contains(&(
                "sample.y".into(),
                FieldValue::Text(format!("nonfinite_float64:0x{d:016x}"))
            )));
            assert!(fields.contains(&("sample.valid".into(), FieldValue::I64(1))));
            *bytes.last_mut().unwrap() = 2;
            assert!(Px4UlgReader.read_report(&profile, &bytes).is_err());
        }
        assert_eq!(
            decode_scalar("float", &1.25_f32.to_le_bytes()),
            FieldValue::F64(1.25)
        );
        assert_eq!(
            decode_scalar("double", &(-2.5_f64).to_le_bytes()),
            FieldValue::F64(-2.5)
        );
        for payload in [vec![], vec![1], vec![1, 0], vec![1, 0, 0]] {
            let mut bytes = base();
            message(&mut bytes, b'O', &payload);
            assert_eq!(
                Px4UlgReader.read_report(&profile, &bytes).is_ok(),
                payload.len() == 2
            );
        }
    }

    #[test]
    fn text_is_exact_utf8_or_rejected_never_replaced() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        let base = || {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            bytes
        };
        for kind in [b'F', b'A', b'L'] {
            let mut bytes = base();
            let mut payload = vec![
                0;
                if kind == b'L' {
                    9
                } else if kind == b'A' {
                    3
                } else {
                    0
                }
            ];
            payload.push(255);
            message(&mut bytes, kind, &payload);
            assert!(Px4UlgReader.read_report(&profile, &bytes).is_err());
        }
        for text in ["é".as_bytes(), &[255, 0]] {
            let mut bytes = base();
            message(
                &mut bytes,
                b'F',
                b"sample:uint64_t timestamp;char[2] label;",
            );
            message(&mut bytes, b'A', b"\0\0\0sample");
            let mut data = vec![0, 0];
            data.extend_from_slice(&1000_u64.to_le_bytes());
            data.extend_from_slice(text);
            message(&mut bytes, b'D', &data);
            let result = Px4UlgReader.read_report(&profile, &bytes);
            if text[0] == 255 {
                assert!(result.is_err());
            } else {
                assert!(
                    result.unwrap().observations[0]
                        .fields
                        .contains(&("sample.label".into(), FieldValue::Text("é".into()),))
                );
            }
        }
    }

    #[test]
    fn nested_arrays_preserve_paths_padding_and_only_top_level_clock() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        let log = |definition: &[u8], body: &[u8]| {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            message(
                &mut bytes,
                b'F',
                b"leaf:uint64_t timestamp;int16_t reading;uint8_t[2] _padding0;",
            );
            message(&mut bytes, b'F', definition);
            message(&mut bytes, b'A', b"\0\0\0sample");
            let mut data = vec![0, 0];
            data.extend_from_slice(body);
            message(&mut bytes, b'D', &data);
            bytes
        };
        for count in [1, 2] {
            let definition =
                format!("sample:leaf[{count}] sensors;uint64_t timestamp;uint8_t[2] _padding0;");
            let mut body = Vec::new();
            for index in 0..count {
                body.extend_from_slice(&(9000000_u64 - index as u64).to_le_bytes());
                body.extend_from_slice(&(-12_i16 + index as i16).to_le_bytes());
                body.extend_from_slice(&[0, 0]);
            }
            body.extend_from_slice(&1000_u64.to_le_bytes());
            let rows = Px4UlgReader
                .read(&profile, &log(definition.as_bytes(), &body))
                .unwrap();
            assert_eq!(rows[0].t_boot_us, Some(1000));
            let key = if count == 1 {
                "sample.sensors.reading"
            } else {
                "sample.sensors[0].reading"
            };
            assert!(rows[0].fields.contains(&(key.into(), FieldValue::I64(-12))));
            assert!(
                !rows[0]
                    .fields
                    .iter()
                    .any(|(key, _)| key.contains("_padding"))
            );
            body.push(0); // Partially present outer padding is invalid.
            assert!(
                Px4UlgReader
                    .read(&profile, &log(definition.as_bytes(), &body))
                    .is_err()
            );
        }
        let mut body = 1000_u64.to_le_bytes().to_vec();
        body.extend_from_slice(&2000_u64.to_le_bytes());
        body.extend_from_slice(&1_i16.to_le_bytes());
        assert!(
            Px4UlgReader
                .read(
                    &profile,
                    &log(b"sample:uint64_t timestamp;leaf inner;", &body)
                )
                .is_err()
        );
        for definition in [
            b"sample:uint64_t timestamp;sample cycle;".as_slice(),
            b"sample:uint64_t timestamp;missing unknown;",
            b"sample:uint64_t timestamp;leaf[4097] excessive;",
        ] {
            let bytes = log(definition, &1000_u64.to_le_bytes());
            let report = Px4UlgReader.read_report(&profile, &bytes).unwrap();
            assert_eq!((report.data_records, report.decoded_data_records), (1, 0));
            assert_eq!(report.unsupported_records.len(), 1);
            assert!(Px4UlgReader.read(&profile, &bytes).is_err());
        }
    }

    #[test]
    fn selected_instances_reuse_decoder_without_mixing_values_or_clocks() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        for (first, second) in [(10000_u64, 2000_u64), (32000, 4000)] {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            message(
                &mut bytes,
                b'F',
                b"sample:uint64_t timestamp;int16_t value;",
            );
            message(&mut bytes, b'A', b"\0\0\0sample");
            message(&mut bytes, b'A', b"\x01\x01\0sample");
            for (id, time, value) in [(0_u16, first, 7_i16), (1, second, -12)] {
                let mut data = id.to_le_bytes().to_vec();
                data.extend_from_slice(&time.to_le_bytes());
                data.extend_from_slice(&value.to_le_bytes());
                message(&mut bytes, b'D', &data);
            }
            for (id, time, value) in [(0, first, 7), (1, second, -12)] {
                let report = Px4UlgReader
                    .read_instance_report(&profile, &bytes, id)
                    .unwrap();
                assert_eq!(report.selected_multi_id, id);
                assert_eq!((report.data_records, report.decoded_data_records), (2, 1));
                assert_eq!(report.unsupported_records.len(), 1);
                assert_eq!(report.observations.len(), 1);
                assert_eq!(report.observations[0].t_boot_us, Some(time));
                assert!(
                    report.observations[0]
                        .fields
                        .contains(&("sample.value".into(), FieldValue::I64(value)))
                );
            }
            let absent = Px4UlgReader
                .read_instance_report(&profile, &bytes, 255)
                .unwrap();
            assert!(absent.observations.is_empty());
            assert_eq!(absent.unsupported_records.len(), 2);
            assert_eq!(absent.decoded_data_records, 0);
            assert_eq!(Px4UlgReader.read(&profile, &bytes).unwrap().len(), 1);
        }
    }

    #[test]
    fn clock_and_subscription_contract_is_explicit() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/px4_ulg.toml"),
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        let header = || {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            bytes
        };
        let mut bytes = header();
        message(&mut bytes, b'B', &[0; 40]);
        message(
            &mut bytes,
            b'F',
            b"sensor_gps:uint64_t timestamp;uint64_t time_utc_usec;",
        );
        message(&mut bytes, b'A', b"\0\0\0sensor_gps");
        let mut data = vec![0, 0];
        data.extend_from_slice(&1234_u64.to_le_bytes());
        let anchor = 9_007_199_254_740_993_i64;
        data.extend_from_slice(&anchor.to_le_bytes());
        message(&mut bytes, b'D', &data);
        message(&mut bytes, b'D', &data); // Equal timestamps remain two records.
        let report = Px4UlgReader.read_report(&profile, &bytes).unwrap();
        assert_eq!(report.decoded_data_records, 2);
        assert_eq!(report.observations[0].anchor_unix_us, Some(anchor));
        let mut decreasing = bytes.clone();
        data[2..10].copy_from_slice(&1233_u64.to_le_bytes());
        message(&mut decreasing, b'D', &data);
        assert!(Px4UlgReader.read(&profile, &decreasing).is_err());
        message(&mut bytes, b'R', &[0, 0]);
        message(&mut bytes, b'D', &data);
        let report = Px4UlgReader.read_report(&profile, &bytes).unwrap();
        assert_eq!((report.data_records, report.decoded_data_records), (3, 2));
        assert_eq!(report.unsupported_records.len(), 1);
        assert!(Px4UlgReader.read(&profile, &bytes).is_err());
        bytes[7] = 2;
        assert!(Px4UlgReader.read(&profile, &bytes).is_err());
        for flags in [
            vec![0; 39],
            {
                let mut p = vec![0; 40];
                p[8] = 2;
                p
            },
            {
                let mut p = vec![0; 40];
                p[16] = 1;
                p
            },
        ] {
            let mut invalid = header();
            message(&mut invalid, b'B', &flags);
            assert!(Px4UlgReader.read(&profile, &invalid).is_err());
        }
        for format in [
            b"sample:uint64_t other;".as_slice(),
            b"sample:int64_t timestamp;",
        ] {
            let mut invalid = header();
            message(&mut invalid, b'F', format);
            message(&mut invalid, b'A', b"\0\0\0sample");
            message(&mut invalid, b'D', &data[..10]);
            assert!(Px4UlgReader.read(&profile, &invalid).is_err());
        }
    }

    #[test]
    fn scalar_bounds_fail_without_truncation_wrap_or_panic() {
        let profile = crate::profile::parse_profile(
            r#"
profile_id = "bounds"
version = "1"
family = "fixed_wing"
source_role = "fc"
format = "px4_ulog"
extensions = ["ulg"]
default_clock_basis = "boot_relative_offset_estimated"
[fields]
time = "timestamp"
"#,
            "public",
        )
        .unwrap();
        let message = |bytes: &mut Vec<u8>, kind: u8, payload: &[u8]| {
            bytes.extend_from_slice(&(payload.len() as u16).to_le_bytes());
            bytes.push(kind);
            bytes.extend_from_slice(payload);
        };
        let log = |format: &[u8], body: &[u8]| {
            let mut bytes = MAGIC.to_vec();
            bytes.push(1);
            bytes.extend_from_slice(&0_u64.to_le_bytes());
            message(&mut bytes, b'F', format);
            message(&mut bytes, b'A', b"\0\0\0sample");
            let mut data = vec![0, 0];
            data.extend_from_slice(body);
            message(&mut bytes, b'D', &data);
            bytes
        };
        let format = b"sample:uint64_t timestamp;char[4] first;char[2] second;";
        let mut body = 1234_u64.to_le_bytes().to_vec();
        body.extend_from_slice(b"abcdef");
        let valid = log(format, &body);
        let observations = Px4UlgReader.read(&profile, &valid).unwrap();
        assert_eq!(observations.len(), 1);
        assert_eq!(observations[0].t_boot_us, Some(1234));
        let unknown = log(b"sample:uint64_t timestamp;unknown nested;", &body);
        let report = Px4UlgReader.read_report(&profile, &unknown).unwrap();
        assert_eq!((report.data_records, report.decoded_data_records), (1, 0));
        assert_eq!(report.unsupported_records.len(), 1);
        let skipped = &report.unsupported_records[0];
        assert_eq!(skipped.bytes, unknown[skipped.offset..]);
        assert!(matches!(
            Px4UlgReader.read(&profile, &unknown),
            Err(ReadError::UnsupportedFormat { .. })
        ));
        let mut mixed = valid.clone();
        message(&mut mixed, b'A', b"\x01\0\0sample");
        let mut data = vec![0, 0];
        data.extend_from_slice(&body);
        message(&mut mixed, b'D', &data);
        let report = Px4UlgReader.read_report(&profile, &mixed).unwrap();
        assert_eq!((report.data_records, report.decoded_data_records), (2, 1));
        assert_eq!(report.observations, observations);
        assert_eq!(report.unsupported_records.len(), 1);
        assert_eq!(Px4UlgReader.read(&profile, &mixed).unwrap(), observations);
        let padded_format =
            b"sample:uint64_t timestamp;char[4] first;char[2] second;uint8_t[2] _padding0;";
        assert_eq!(
            Px4UlgReader
                .read(&profile, &log(padded_format, &body))
                .unwrap(),
            observations
        );
        let mut padded_body = body.clone();
        padded_body.extend_from_slice(&[0, 0]);
        assert_eq!(
            Px4UlgReader
                .read(&profile, &log(padded_format, &padded_body))
                .unwrap(),
            observations
        );
        padded_body.pop();
        assert!(
            Px4UlgReader
                .read(&profile, &log(padded_format, &padded_body))
                .is_err()
        );
        for length in [7, 9, 12, 13] {
            assert!(
                Px4UlgReader
                    .read(&profile, &log(format, &body[..length]))
                    .is_err()
            );
        }
        body[..8].copy_from_slice(&u64::MAX.to_le_bytes());
        assert!(Px4UlgReader.read(&profile, &log(format, &body)).is_err());
        for tail in [vec![0], vec![0, 0]] {
            let mut truncated = valid.clone();
            truncated.extend(tail);
            assert_eq!(
                Px4UlgReader.read(&profile, &truncated).unwrap(),
                observations
            );
        }
    }

    #[test]
    fn bad_magic_is_malformed() {
        let p = crate::profile::parse_profile(
            r#"
profile_id = "u"
version = "1"
family = "fixed_wing"
source_role = "fc"
format = "px4_ulog"
extensions = ["ulg"]
default_clock_basis = "boot_relative_offset_estimated"
[fields]
time = "timestamp"
"#,
            "public",
        )
        .expect("profile");
        assert!(matches!(
            Px4UlgReader.read(&p, b"ULOG nope........"),
            Err(ReadError::Malformed { .. })
        ));
    }

    #[test]
    fn logged_string_and_dropout_become_event_and_stale_onboard_observations() {
        let p = crate::profile::parse_profile(
            r#"
profile_id = "u"
version = "1"
family = "fixed_wing"
source_role = "fc"
format = "px4_ulog"
extensions = ["ulg"]
default_clock_basis = "boot_relative_offset_estimated"
[fields]
time = "timestamp"
"#,
            "public",
        )
        .expect("profile");
        let mut b = MAGIC.to_vec();
        b.push(1);
        b.extend_from_slice(&1_000_000_u64.to_le_bytes());
        let msg = |b: &mut Vec<u8>, ty: u8, p: &[u8]| {
            b.extend_from_slice(&(p.len() as u16).to_le_bytes());
            b.push(ty);
            b.extend_from_slice(p);
        };
        msg(&mut b, b'B', &[0u8; 40]);
        let mut l = vec![b'4'];
        l.extend_from_slice(&2_000_000_u64.to_le_bytes());
        l.extend_from_slice(b"hello");
        msg(&mut b, b'L', &l);
        msg(&mut b, b'O', &150_u16.to_le_bytes());
        let obs = Px4UlgReader.read(&p, &b).expect("reads");
        assert_eq!(obs.len(), 2);
        assert_eq!(obs[0].channel, ChannelId::Event);
        assert_eq!(obs[0].t_ms, 2_000);
        assert!(
            obs[0]
                .fields
                .iter()
                .any(|(k, v)| k == "log.message" && *v == FieldValue::Text("hello".into()))
        );
        assert_eq!(obs[1].channel, ChannelId::Onboard);
        assert!(
            obs[1].stale,
            "dropout is a log-side gap, not a good observation"
        );
        b.extend_from_slice(&[9, 0, b'D', 0]);
        let report = Px4UlgReader.read_report(&p, &b).unwrap();
        assert_eq!(report.observations, obs);
        assert_eq!(
            report.truncated_tail.unwrap(),
            TruncatedTail {
                offset: b.len() - 4,
                trailing_bytes: 4,
                record_type: Some(b'D')
            }
        );
    }

    #[test]
    fn format_parser_handles_arrays() {
        let (name, f) =
            parse_format("input_rc:uint64_t timestamp;uint16_t[4] values;bool rc_lost;")
                .expect("parse");
        assert_eq!(name, "input_rc");
        assert_eq!(f.len(), 3);
        assert_eq!((f[1].ty.as_str(), f[1].count), ("uint16_t", 4));
    }
}
