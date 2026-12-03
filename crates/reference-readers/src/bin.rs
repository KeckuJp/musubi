use musubi_reference_types::{ChannelId, ClockBasis, FamilyProfile};

use crate::flight_log::{FlightLogLimits, TruncatedTail, VersionEntry, describe_measurement};
use crate::{FieldValue, Observation, ProfileReader, ReadError, observation};

#[derive(Debug, Clone, Copy, Default)]
pub struct ArduPilotBinReader;

#[derive(Debug)]
pub struct UntimedRecord {
    pub offset: usize,
    pub fields: Vec<(String, FieldValue)>,
    pub bytes: Vec<u8>,
}

#[derive(Debug)]
pub struct ReadReport {
    pub truncated_tail: Option<TruncatedTail>,
    pub firmware_versions: Vec<VersionEntry>,
    /// Source offsets and IDs of records with an unsupported FMT encoding.
    pub unsupported_records: Vec<(usize, u8)>,
    pub observations: Vec<Observation>,
    pub untimed_records: Vec<UntimedRecord>,
    pub data_records: usize,
}

const HEAD: [u8; 2] = [0xA3, 0x95];
const FMT_MSGID: u8 = 128;
const FMT_LEN: usize = 89;

#[derive(Debug, Clone)]
struct Fmt {
    name: String,
    len: usize,
    format: Vec<u8>,
    labels: Vec<String>,
}

struct ReportedUnits {
    labels: Vec<Option<String>>,
    multipliers: Vec<Option<FieldValue>>,
    bindings: Vec<Option<(Vec<u8>, Vec<u8>)>>,
}

impl ReportedUnits {
    fn new() -> Self {
        Self {
            labels: vec![None; 256],
            multipliers: vec![None; 256],
            bindings: vec![None; 256],
        }
    }

    fn apply(
        &mut self,
        id: u8,
        fmt: &Fmt,
        fmts: &[Option<Fmt>],
        fields: &mut Vec<(String, FieldValue)>,
        offset: usize,
    ) -> Result<(), ReadError> {
        let malformed = || ReadError::Malformed {
            offset,
            what: format!("DataFlash type {id}: invalid UNIT/MULT/FMTU metadata binding"),
        };
        let metadata = match fmt.name.as_str() {
            "UNIT" => Some(("QbZ", "TimeUS,Id,Label")),
            "MULT" => Some(("Qbd", "TimeUS,Id,Mult")),
            "FMTU" => Some(("QBNN", "TimeUS,FmtType,UnitIds,MultIds")),
            _ => None,
        };
        if let Some((format, labels)) = metadata {
            if fmt.format != format.as_bytes() || fmt.labels.join(",") != labels {
                return Err(malformed());
            }
            let FieldValue::I64(target) = fields[1].1 else {
                return Err(malformed());
            };
            let target = usize::try_from(target)
                .ok()
                .filter(|n| *n < 256)
                .ok_or_else(malformed)?;
            match fmt.name.as_str() {
                "UNIT" => {
                    let FieldValue::Text(label) = &fields[2].1 else {
                        return Err(malformed());
                    };
                    self.labels[target] = Some(label.clone());
                }
                "MULT" => self.multipliers[target] = Some(fields[2].1.clone()),
                _ => {
                    let (FieldValue::Text(units), FieldValue::Text(mults)) =
                        (&fields[2].1, &fields[3].1)
                    else {
                        return Err(malformed());
                    };
                    let Some(target_fmt) = &fmts[target] else {
                        return Err(malformed());
                    };
                    if !units.is_ascii()
                        || !mults.is_ascii()
                        || units.len() != target_fmt.format.len()
                        || mults.len() != target_fmt.format.len()
                    {
                        return Err(malformed());
                    }
                    self.bindings[target] =
                        Some((units.as_bytes().to_vec(), mults.as_bytes().to_vec()));
                }
            }
            return Ok(());
        }
        for (index, (label, format)) in fmt.labels.iter().zip(&fmt.format).enumerate() {
            if label == "TimeUS" || matches!(format, b'a' | b'n' | b'N' | b'Z' | b'M') {
                continue;
            }
            let key = format!("{}.{label}", fmt.name);
            let raw = fields
                .iter()
                .find(|(name, _)| name == &key)
                .expect("decoded scalar")
                .1
                .clone();
            let binding = self.bindings[usize::from(id)]
                .as_ref()
                .map(|(u, m)| (u[index], m[index]));
            let mut derived = FieldValue::Blank;
            let mut unit = FieldValue::Blank;
            let mut multiplier = FieldValue::Blank;
            let mut status = "FMTU_NOT_AVAILABLE";
            if let Some((unit_id, mult_id)) = binding {
                let expected = match unit_id {
                    b'A' => Some("A"),
                    b'v' => Some("V"),
                    b'm' => Some("m"),
                    b's' => Some("s"),
                    b'E' => Some("rad/s"),
                    b'o' => Some("m/s/s"),
                    _ => None,
                };
                if let Some(label) = &self.labels[usize::from(unit_id)] {
                    unit = FieldValue::Text(label.clone());
                }
                if let Some(factor) = &self.multipliers[usize::from(mult_id)] {
                    multiplier = factor.clone();
                }
                status = "UNIT_UNQUALIFIED";
                if expected.is_some() && self.labels[usize::from(unit_id)].as_deref() == expected {
                    status = "MULTIPLIER_UNQUALIFIED";
                    if !matches!(mult_id, b'-' | b'?')
                        && let FieldValue::F64(factor) = multiplier
                        && factor.is_finite()
                        && factor > 0.0
                    {
                        let number = match raw {
                            FieldValue::I64(n) if n.unsigned_abs() <= (1_u64 << 53) => {
                                Some(n as f64)
                            }
                            FieldValue::F64(n) if n.is_finite() => Some(n),
                            _ => None,
                        };
                        status = "VALUE_NONFINITE_OR_PRECISION_UNQUALIFIED";
                        if let Some(value) = number {
                            let scaled = value * factor;
                            status = "DERIVED_OVERFLOW";
                            if scaled == 0.0 && value != 0.0 {
                                status = "DERIVED_UNDERFLOW";
                            } else if scaled.is_finite() {
                                derived = FieldValue::F64(scaled);
                                status = "REPORTED_RAW_TIMES_MULT_NO_FORMAT_SCALING";
                            }
                        }
                    }
                }
            }
            fields.extend([
                (format!("{key}.reported_unit_value"), derived),
                (format!("{key}.reported_unit"), unit),
                (format!("{key}.reported_multiplier"), multiplier),
                (
                    format!("{key}.reported_unit_disposition"),
                    FieldValue::Text(status.into()),
                ),
            ]);
        }
        Ok(())
    }
}

/// Apply DataFlash wire scales before exposing a physical quantity. Existing position
/// and diagnostic consumers use five native keys in wire units. Keep those keys
/// labeled and expose their decoded quantities alongside them.
fn normalize_fields(fmt: &Fmt, fields: &mut Vec<(String, FieldValue)>) {
    for (label, &code) in fmt.labels.iter().zip(&fmt.format) {
        let key = format!("{}.{label}", fmt.name);
        let centi = matches!(code, b'c' | b'C' | b'e' | b'E');
        let (unit, alias) = match (fmt.name.as_str(), label.as_str(), code) {
            ("BAT", "Temp", b'c') => ("degC", Some("battery_temperature_k")),
            ("BAT", "Volt", b'f') => ("V", Some("battery_voltage_v")),
            ("BAT", "VoltR", b'f') => ("V", None),
            ("BAT", "Curr", b'f') => ("A", Some("battery_current_a")),
            ("BAT", "RemPct", b'B') => ("1", Some("battery_remaining_fraction")),
            ("BAT", "SH", b'B') => ("1", None),
            ("GPS", "Alt", b'e') => ("m", None),
            ("GPS", "HDop", b'c' | b'C') | ("XKF4", "SP", b'c') => ("1", None),
            ("ATT", "Roll" | "Pitch" | "Yaw", _) if centi => ("deg", None),
            (_, _, b'L') => ("deg", None),
            _ if centi => ("unknown", None),
            _ => continue,
        };
        let Some((_, original)) = fields.iter_mut().find(|(name, _)| name == &key) else {
            continue;
        };
        let mut value = original.as_f64();
        if fmt.name == "BAT" {
            value = value.filter(|&n| match label.as_str() {
                "Temp" => n != 0.0, // The writer also emits zero when temperature is unavailable.
                "RemPct" => (0.0..=100.0).contains(&n),
                "SH" => (1.0..=100.0).contains(&n),
                _ => true,
            });
        }
        let divisor = if code == b'L' {
            10_000_000.0
        } else if centi || (fmt.name == "BAT" && matches!(label.as_str(), "RemPct" | "SH")) {
            100.0
        } else {
            1.0
        };
        let physical = value.map(|n| n / divisor);
        let native_unit = match (fmt.name.as_str(), label.as_str(), code) {
            ("GPS", "Lat" | "Lng", b'L') => Some("1e-7 deg"),
            ("GPS", "Alt", b'e') => Some("cm"),
            ("GPS", "HDop", b'c' | b'C') | ("XKF4", "SP", b'c') => Some("0.01"),
            _ => None,
        };
        let quantity = physical.map_or(FieldValue::Blank, FieldValue::F64);
        if let Some(native_unit) = native_unit {
            describe_measurement(fields, &key, native_unit, physical.is_some());
            let decoded_key = format!("{key}.physical_value");
            describe_measurement(fields, &decoded_key, unit, physical.is_some());
            fields.push((decoded_key, quantity));
        } else {
            *original = quantity;
            describe_measurement(fields, &key, unit, physical.is_some());
        }
        if let Some(alias) = alias {
            let (unit, number) = if alias == "battery_temperature_k" {
                ("K", physical.map(|n| n + 273.15))
            } else {
                (unit, physical)
            };
            fields.push((
                alias.into(),
                number.map_or(FieldValue::Blank, FieldValue::F64),
            ));
            describe_measurement(fields, alias, unit, number.is_some());
        }
    }
}

fn cstr(b: &[u8]) -> String {
    let end = b.iter().position(|&c| c == 0).unwrap_or(b.len());
    String::from_utf8_lossy(&b[..end]).into_owned()
}

const fn char_len(c: u8) -> Option<usize> {
    Some(match c {
        b'a' => 64,
        b'b' | b'B' | b'M' => 1,
        b'g' | b'h' | b'H' | b'c' | b'C' => 2,
        b'i' | b'I' | b'f' | b'e' | b'E' | b'L' => 4,
        b'd' | b'q' | b'Q' => 8,
        b'n' => 4,
        b'N' => 16,
        b'Z' => 64,
        _ => return None,
    })
}

fn decode_value(c: u8, b: &[u8]) -> FieldValue {
    match c {
        b'b' => FieldValue::I64(i64::from(b[0] as i8)),
        b'B' | b'M' => FieldValue::I64(i64::from(b[0])),
        b'h' | b'c' => FieldValue::I64(i64::from(i16::from_le_bytes([b[0], b[1]]))),
        b'H' | b'C' => FieldValue::I64(i64::from(u16::from_le_bytes([b[0], b[1]]))),
        b'i' | b'e' | b'L' => {
            FieldValue::I64(i64::from(i32::from_le_bytes([b[0], b[1], b[2], b[3]])))
        }
        b'I' | b'E' => FieldValue::I64(i64::from(u32::from_le_bytes([b[0], b[1], b[2], b[3]]))),
        b'g' => {
            let bits = u16::from_le_bytes([b[0], b[1]]);
            let exponent = (bits >> 10) & 31;
            let fraction = f64::from(bits & 1023);
            if exponent == 31 {
                return FieldValue::Text(format!("nonfinite_float16:0x{bits:04x}"));
            }
            let magnitude = if exponent == 0 {
                fraction * 2_f64.powi(-24)
            } else {
                (1.0 + fraction / 1024.0) * 2_f64.powi(i32::from(exponent) - 15)
            };
            FieldValue::F64(if bits & 0x8000 == 0 {
                magnitude
            } else {
                -magnitude
            })
        }
        b'f' => FieldValue::float32_bits(b[..4].try_into().expect("checked f width")),
        b'd' => FieldValue::float64_bits(b[..8].try_into().expect("checked d width")),
        b'q' => FieldValue::I64(i64::from_le_bytes(b[..8].try_into().unwrap_or([0; 8]))),
        b'Q' => FieldValue::I64(u64::from_le_bytes(b[..8].try_into().unwrap_or([0; 8])) as i64),
        b'n' | b'N' | b'Z' => FieldValue::Text(cstr(b)),
        b'a' => FieldValue::Text(format!("int16[{}]", b.len() / 2)),
        _ => FieldValue::Blank,
    }
}

#[must_use]
pub fn channel_for(name: &str) -> ChannelId {
    match name {
        "GPS" | "GPA" | "GPS2" | "UBX1" | "UBX2" | "XKF1" | "XKF2" | "XKF3" | "XKF4" | "XKF5"
        | "XKFS" | "NKF1" | "NKF2" | "NKF3" | "NKF4" | "NKF5" => ChannelId::GpsEkf,
        "RCIN" | "RCI2" => ChannelId::Rc,
        "RSSI" | "RAD" => ChannelId::LinkStats,
        "MODE" | "ERR" | "EV" | "MSG" | "ARM" | "BAT" | "POWR" | "PM" | "MAV" => ChannelId::Event,
        _ => ChannelId::Onboard,
    }
}

impl ProfileReader for ArduPilotBinReader {
    fn format_id(&self) -> &'static str {
        "ardupilot_dataflash_bin"
    }
    fn read(&self, profile: &FamilyProfile, bytes: &[u8]) -> Result<Vec<Observation>, ReadError> {
        let report = self.read_report(profile, bytes)?;

        Ok(report.observations)
    }
}

impl ArduPilotBinReader {
    pub fn read_report(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
    ) -> Result<ReadReport, ReadError> {
        self.read_report_with_limits(profile, bytes, FlightLogLimits::default())
    }

    pub fn read_report_with_units(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
    ) -> Result<ReadReport, ReadError> {
        self.read_report_with_units_and_limits(profile, bytes, FlightLogLimits::default())
    }

    pub fn read_report_with_units_and_limits(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        self.read_report_impl(profile, bytes, true, limits)
    }

    pub fn read_report_with_limits(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        self.read_report_impl(profile, bytes, false, limits)
    }

    fn read_report_impl(
        &self,
        profile: &FamilyProfile,
        bytes: &[u8],
        reported_units: bool,
        limits: FlightLogLimits,
    ) -> Result<ReadReport, ReadError> {
        limits.check_file(bytes.len(), "DataFlash")?;
        let mut truncated_tail = None;
        let mut firmware_versions = Vec::new();
        let mut unsupported_records = Vec::new();
        let mut count = 0;
        let mut field_bytes = 0;
        if profile.format != "ardupilot_dataflash_bin" {
            return Err(ReadError::Profile("expected DataFlash profile".into()));
        }
        let mut fmts: Vec<Option<Fmt>> = vec![None; 256];
        let mut units = ReportedUnits::new();
        let mut out = Vec::new();
        let mut untimed_records = Vec::new();
        let mut data_records = 0;
        let mut off = 0usize;
        while off < bytes.len() {
            let rest = &bytes[off..];
            if off == 0 && rest.len() < 3 && !HEAD.starts_with(rest) {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: "DataFlash header: missing sync marker; verify file format".into(),
                });
            }
            if rest.len() < 3
                || (off > 0 && !rest.starts_with(&HEAD) && !rest.windows(2).any(|w| w == HEAD))
            {
                truncated_tail = Some(TruncatedTail {
                    offset: off,
                    trailing_bytes: rest.len(),
                    record_type: None,
                });
                break;
            }
            if rest[..2] != HEAD {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: "DataFlash record header lacks sync marker; verify framing".into(),
                });
            }
            let msgid = rest[2];
            if msgid == FMT_MSGID {
                if rest.len() < FMT_LEN {
                    truncated_tail = Some(TruncatedTail {
                        offset: off,
                        trailing_bytes: rest.len(),
                        record_type: Some(msgid),
                    });
                    break;
                }
                limits.check_record(count, off, msgid)?;
                count += 1;
                let ty = rest[3];
                let len = usize::from(rest[4]);
                let name = cstr(&rest[5..9]);
                let format = cstr(&rest[9..25]).into_bytes();
                let labels: Vec<String> =
                    cstr(&rest[25..89]).split(',').map(str::to_string).collect();
                if name.is_empty()
                    || !name.is_ascii()
                    || labels.len() != format.len()
                    || labels
                        .iter()
                        .any(|label| label.is_empty() || !label.is_ascii())
                    || labels
                        .iter()
                        .collect::<std::collections::BTreeSet<_>>()
                        .len()
                        != labels.len()
                {
                    return Err(ReadError::Malformed {
                        offset: off,
                        what: format!(
                            "FMT for type {ty}: missing, duplicate or invalid name/labels; check format declaration"
                        ),
                    });
                }
                let declared: Option<usize> = format.iter().map(|&c| char_len(c)).sum();
                match declared {
                    Some(d) if d + 3 == len => {}
                    None if len >= 3 => {}
                    _ => {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: format!(
                                "FMT for type {ty}: encoded field width does not match length {len}"
                            ),
                        });
                    }
                }
                fmts[usize::from(ty)] = Some(Fmt {
                    name,
                    len,
                    format,
                    labels,
                });
                units.bindings[usize::from(ty)] = None;
                off += FMT_LEN;
                continue;
            }
            let Some(f) = fmts[usize::from(msgid)].as_ref() else {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: format!("msgid {msgid} before its FMT"),
                });
            };
            if rest.len() < f.len {
                truncated_tail = Some(TruncatedTail {
                    offset: off,
                    trailing_bytes: rest.len(),
                    record_type: Some(msgid),
                });
                break;
            }
            limits.check_record(count, off, msgid)?;
            count += 1;
            if f.format.iter().any(|c| char_len(*c).is_none()) {
                data_records += 1;
                unsupported_records.push((off, msgid));
                off += f.len;
                continue;
            }
            let payload = &rest[3..f.len];
            data_records += 1;
            let mut fields: Vec<(String, FieldValue)> = Vec::with_capacity(f.format.len());
            let mut p = 0usize;
            for (i, &c) in f.format.iter().enumerate() {
                let n = char_len(c).unwrap_or(0);
                let label = f.labels.get(i).cloned().unwrap_or_else(|| format!("f{i}"));
                if c == b'a' {
                    for (index, value) in payload[p..p + n].chunks_exact(2).enumerate() {
                        fields.push((
                            format!("{}.{label}[{index}]", f.name),
                            FieldValue::I64(i64::from(i16::from_le_bytes([value[0], value[1]]))),
                        ));
                    }
                    p += n;
                    continue;
                }
                if c == b'Q'
                    && u64::from_le_bytes(payload[p..p + n].try_into().expect("Q width"))
                        > i64::MAX as u64
                {
                    return Err(ReadError::Malformed {
                        offset: off,
                        what: format!("DataFlash type {msgid} Q exceeds signed common range"),
                    });
                }
                if f.name == "FILE" && f.format == b"NIBZ" && i == 3 {
                    // The untimed record retains the complete binary payload.
                    fields.push((format!("FILE.{label}"), FieldValue::Blank));
                    p += n;
                    continue;
                }
                if matches!(c, b'n' | b'N' | b'Z') {
                    let text = &payload[p..p + n];
                    let end = text
                        .iter()
                        .position(|&byte| byte == 0)
                        .unwrap_or(text.len());
                    if std::str::from_utf8(&text[..end]).is_err() {
                        return Err(ReadError::Malformed {
                            offset: off,
                            what: format!(
                                "DataFlash type {msgid}: invalid text encoding before NUL"
                            ),
                        });
                    }
                }
                let value = decode_value(c, &payload[p..p + n]);
                fields.push((format!("{}.{label}", f.name), value));
                p += n;
            }
            if reported_units {
                units.apply(msgid, f, &fmts, &mut fields, off)?;
            }
            normalize_fields(f, &mut fields);
            let get = |key: &str| fields.iter().find(|(k, _)| k == key).map(|(_, v)| v);
            if let Some(FieldValue::Text(msg)) = get("MSG.Message")
                && [
                    "ArduCopter",
                    "ArduPlane",
                    "ArduRover",
                    "Rover",
                    "ArduSub",
                    "AntennaTracker",
                    "Blimp",
                ]
                .iter()
                .any(|prefix| msg.starts_with(&format!("{prefix} V")))
            {
                firmware_versions.push(VersionEntry {
                    offset: off,
                    key: "MSG.Message".into(),
                    value: FieldValue::Text(msg.clone()),
                });
            }
            if let Some(FieldValue::Text(name)) = get("PARM.Name")
                && matches!(name.as_str(), "FORMAT_VERSION" | "SYSID_SW_MREV")
                && let Some(value) = get("PARM.Value")
            {
                firmware_versions.push(VersionEntry {
                    offset: off,
                    key: format!("PARM.{name}"),
                    value: value.clone(),
                });
            }
            if fields
                .iter()
                .map(|(name, _)| name)
                .collect::<std::collections::BTreeSet<_>>()
                .len()
                != fields.len()
            {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: format!(
                        "DataFlash type {msgid}: expanded field names collide; check FMT labels"
                    ),
                });
            }
            limits.charge_fields(&mut field_bytes, &fields, off, msgid)?;
            let Some(time_index) = f.labels.iter().position(|label| label == "TimeUS") else {
                untimed_records.push(UntimedRecord {
                    offset: off,
                    fields,
                    bytes: rest[..f.len].to_vec(),
                });
                off += f.len;
                continue;
            };
            if f.format[time_index] != b'Q' {
                return Err(ReadError::Malformed {
                    offset: off,
                    what: format!("DataFlash type {msgid}: TimeUS must be unsigned64 microseconds"),
                });
            }
            let time_us = fields
                .iter()
                .find(|(k, _)| k == &format!("{}.TimeUS", f.name))
                .and_then(|(_, v)| match v {
                    FieldValue::I64(i) => Some(*i),
                    _ => None,
                })
                .expect("validated TimeUS scalar");
            let channel = channel_for(&f.name);
            let mut o = observation(profile, time_us / 1000, channel, fields, false);
            o.t_boot_us = Some(time_us.max(0) as u64);
            o.clock_basis = ClockBasis::BootRelative;
            o.wall_ms = None;
            o.time_confidence = crate::default_time_confidence(ClockBasis::BootRelative);
            if f.name == "GPS" {
                let get = |k: &str| {
                    o.fields
                        .iter()
                        .find(|(n, _)| n == k)
                        .and_then(|(_, v)| match v {
                            FieldValue::I64(i) => Some(*i),
                            _ => None,
                        })
                };
                if let (Some(st), Some(gms), Some(gwk)) =
                    (get("GPS.Status"), get("GPS.GMS"), get("GPS.GWk"))
                    && st >= 3
                    && (gwk > 0 || gms > 0)
                {
                    o.anchor_unix_us = Some(gps_to_unix_us(gwk as u16, gms as u32));
                }
            }
            out.push(o);
            off += f.len;
        }
        Ok(ReadReport {
            truncated_tail,
            firmware_versions,
            unsupported_records,
            observations: out,
            untimed_records,
            data_records,
        })
    }
}

#[must_use]
pub fn gps_to_unix_us(gwk: u16, gms: u32) -> i64 {
    const GPS_EPOCH_UNIX_S: i64 = 315_964_800;
    const LEAP_S: i64 = 18;
    let ms = i64::from(gwk) * 7 * 86_400 * 1000 + i64::from(gms) + GPS_EPOCH_UNIX_S * 1000
        - LEAP_S * 1000;
    ms * 1000
}

#[cfg(test)]
mod tests {
    use super::*;

    fn definition(id: u8, name: &str, codes: &str, labels: &str, len: u8) -> Vec<u8> {
        let mut bytes = vec![0xa3, 0x95, FMT_MSGID, id, len];
        for (value, width) in [(name, 4), (codes, 16), (labels, 64)] {
            bytes.extend_from_slice(value.as_bytes());
            bytes.resize(bytes.len() + width - value.len(), 0);
        }
        bytes
    }

    #[test]
    fn binary_files_unknown_formats_and_all_tail_cuts_keep_the_complete_prefix() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/ardupilot_plane_bin.toml"),
            "synthetic",
        )
        .unwrap();
        let mut bytes = definition(32, "FILE", "NIBZ", "FileName,Offset,Length,Data", 88);
        bytes.extend(definition(33, "NEXT", "x", "Opaque", 6));
        bytes.extend(definition(34, "BAT", "Qcfg", "TimeUS,Temp,Curr,Half", 19));
        let file_offset = bytes.len();
        bytes.extend([0xa3, 0x95, 32]);
        bytes.extend([0; 20]);
        bytes.push(64);
        bytes.extend([0xff; 64]);
        let opaque_offset = bytes.len();
        bytes.extend([0xa3, 0x95, 33, 0, 0xff, 0]);
        let mut bat = vec![0xa3, 0x95, 34];
        bat.extend(1_000_000u64.to_le_bytes());
        bat.extend(2500i16.to_le_bytes());
        bat.extend((-2.0f32).to_le_bytes());
        bat.extend(0x3800u16.to_le_bytes()); // half-precision 0.5
        bytes.extend(&bat);
        let reader = ArduPilotBinReader;
        for index in (0..bytes.len()).step_by(3) {
            let mut mutated = bytes.clone();
            mutated[index] ^= 0xff;
            if let Ok(report) = reader.read_report(&profile, &mutated) {
                assert_eq!(
                    report.data_records,
                    report.observations.len()
                        + report.untimed_records.len()
                        + report.unsupported_records.len()
                );
                assert!(
                    report
                        .truncated_tail
                        .is_none_or(|t| t.offset + t.trailing_bytes == mutated.len())
                );
            }
        }
        let complete = reader.read(&profile, &bytes).unwrap();
        assert_eq!(complete.len(), 1);
        assert_eq!(
            crate::field(&complete[0], "BAT.Temp"),
            Some(&FieldValue::F64(25.0))
        );
        assert_eq!(
            crate::field(&complete[0], "BAT.Temp.unit"),
            Some(&FieldValue::Text("degC".into()))
        );
        assert_eq!(
            crate::field(&complete[0], "BAT.Half"),
            Some(&FieldValue::F64(0.5))
        );
        assert_eq!(complete[0].clock_basis, ClockBasis::BootRelative);
        for cut in 1..bat.len() {
            let mut partial = bytes.clone();
            partial.extend(&bat[..cut]);
            let report = reader.read_report(&profile, &partial).unwrap();
            assert_eq!(report.data_records, 3);
            assert_eq!(report.observations, complete);
            assert_eq!(report.unsupported_records, [(opaque_offset, 33)]);
            assert_eq!(
                report.untimed_records[0].bytes,
                bytes[file_offset..opaque_offset]
            );
            assert_eq!(
                report.truncated_tail.unwrap(),
                TruncatedTail {
                    offset: bytes.len(),
                    trailing_bytes: cut,
                    record_type: (cut >= 3).then_some(34)
                }
            );
        }
        let limits = FlightLogLimits {
            max_records: 4,
            ..Default::default()
        };
        let error = reader
            .read_report_with_limits(&profile, &bytes, limits)
            .unwrap_err()
            .to_string();
        assert!(
            error.contains(&format!("byte {opaque_offset}"))
                && error.contains("0x21")
                && error.contains("max_records")
        );
        let limits = FlightLogLimits {
            max_file_bytes: 32,
            ..Default::default()
        };
        let error = reader
            .read_report_with_limits(&profile, &bytes, limits)
            .unwrap_err()
            .to_string();
        assert!(error.contains("byte 32") && error.contains("max_file_bytes"));
        let report = reader
            .read_report_with_limits(
                &profile,
                &bytes,
                FlightLogLimits {
                    max_file_bytes: bytes.len(),
                    max_records: 6,
                    ..Default::default()
                },
            )
            .unwrap();
        assert!(report.truncated_tail.is_none());
    }

    #[test]
    fn ambiguous_battery_zero_and_legacy_coordinate_scale() {
        let mut fields = vec![
            ("BAT.Temp".into(), FieldValue::I64(0)),
            ("BAT.RemPct".into(), FieldValue::I64(255)),
        ];
        let bat = Fmt {
            name: "BAT".into(),
            len: 6,
            format: b"cB".to_vec(),
            labels: vec!["Temp".into(), "RemPct".into()],
        };
        normalize_fields(&bat, &mut fields);
        for key in [
            "BAT.Temp",
            "BAT.RemPct",
            "battery_temperature_k",
            "battery_remaining_fraction",
        ] {
            assert!(fields.contains(&(key.into(), FieldValue::Blank)));
        }
        let gps = Fmt {
            name: "GPS".into(),
            len: 7,
            format: vec![b'L'],
            labels: vec!["Lat".into()],
        };
        let mut fields = vec![("GPS.Lat".into(), FieldValue::I64(356812345))];
        normalize_fields(&gps, &mut fields);
        assert_eq!(fields[0].1, FieldValue::I64(356812345));
        assert!(fields.contains(&("GPS.Lat.unit".into(), FieldValue::Text("1e-7 deg".into()))));
        assert!(fields.contains(&("GPS.Lat.physical_value".into(), FieldValue::F64(35.6812345))));
    }

    #[test]
    fn msg_and_parameter_versions_have_separate_source_keys() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/ardupilot_plane_bin.toml"),
            "synthetic",
        )
        .unwrap();
        let mut bytes = definition(32, "MSG", "QZ", "TimeUS,Message", 75);
        bytes.extend(definition(33, "PARM", "QNf", "TimeUS,Name,Value", 31));
        bytes.extend([0xa3, 0x95, 32]);
        bytes.extend([0; 8]);
        let text = b"ArduCopter V4.7.3 (synthetic)";
        bytes.extend(text);
        bytes.resize(bytes.len() + 64 - text.len(), 0);
        bytes.extend([0xa3, 0x95, 33]);
        bytes.extend([0; 8]);
        bytes.extend(b"FORMAT_VERSION");
        bytes.extend([0; 2]);
        bytes.extend(13f32.to_le_bytes());
        let report = ArduPilotBinReader.read_report(&profile, &bytes).unwrap();
        assert_eq!(report.firmware_versions.len(), 2);
        assert_eq!(
            report.firmware_versions[0].value,
            FieldValue::Text(String::from_utf8(text.to_vec()).unwrap())
        );
        assert_eq!(report.firmware_versions[1].key, "PARM.FORMAT_VERSION");
        assert_eq!(report.firmware_versions[1].value, FieldValue::F64(13.0));
    }

    #[test]
    fn nonfinite_records_keep_neighbors_bits_and_untimed_accounting() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/ardupilot_plane_bin.toml"),
            "public",
        )
        .unwrap();
        let mut bytes = vec![0xA3, 0x95, 128, 129, 23];
        bytes.extend_from_slice(b"TEST");
        let mut fmt = [0; 16];
        fmt[..3].copy_from_slice(b"Qfd");
        bytes.extend_from_slice(&fmt);
        let mut labels = [0; 64];
        labels[..10].copy_from_slice(b"TimeUS,F,D");
        bytes.extend_from_slice(&labels);
        let values = [
            (1.25_f32.to_bits(), (-2.5_f64).to_bits()),
            (0x7fc00025, 0x7ff8000000000025),
            (f32::INFINITY.to_bits(), f64::NEG_INFINITY.to_bits()),
            (f32::NEG_INFINITY.to_bits(), f64::INFINITY.to_bits()),
            ((-3.5_f32).to_bits(), 4.25_f64.to_bits()),
        ];
        for (index, (f, d)) in values.iter().enumerate() {
            bytes.extend_from_slice(&[0xA3, 0x95, 129]);
            bytes.extend_from_slice(&(index as u64 * 1000).to_le_bytes());
            bytes.extend_from_slice(&f.to_le_bytes());
            bytes.extend_from_slice(&d.to_le_bytes());
        }
        let reader = crate::reader_for(&profile.format).unwrap();
        let observations = reader.read(&profile, &bytes).unwrap();
        assert_eq!(observations.len(), 5);
        assert_eq!(observations[0].fields[1].1, FieldValue::F64(1.25));
        assert_eq!(observations[4].fields[2].1, FieldValue::F64(4.25));
        for index in 1..4 {
            assert_eq!(observations[index].t_boot_us, Some(index as u64 * 1000));
            assert_eq!(
                observations[index].fields[1].1,
                FieldValue::Text(format!("nonfinite_float32:0x{:08x}", values[index].0))
            );
            assert_eq!(
                observations[index].fields[2].1,
                FieldValue::Text(format!("nonfinite_float64:0x{:016x}", values[index].1))
            );
            assert_eq!(observations[index].fields[1].1.as_f64(), None);
        }
        assert_eq!(
            reader
                .read(&profile, &bytes[..bytes.len() - 1])
                .unwrap()
                .len(),
            4
        );
        let mut untimed = bytes[..89].to_vec();
        untimed[25..35].copy_from_slice(b"OtherQ,F,D");
        untimed.extend_from_slice(&bytes[112..135]);
        let report = ArduPilotBinReader.read_report(&profile, &untimed).unwrap();
        assert_eq!(report.data_records, 1);
        assert!(report.observations.is_empty());
        assert_eq!(report.untimed_records.len(), 1);
        assert_eq!(report.untimed_records[0].bytes, untimed[89..]);
        assert_eq!(
            report.untimed_records[0].fields[1].1,
            FieldValue::Text("nonfinite_float32:0x7fc00025".into())
        );
        assert!(reader.read(&profile, &untimed).unwrap().is_empty());
    }

    #[test]
    fn arrays_and_untimed_records_are_preserved_without_inventing_time() {
        let profile = crate::profile::parse_profile(
            include_str!("../../../profiles/public/ardupilot_plane_bin.toml"),
            "public",
        )
        .unwrap();
        let log = |format: &[u8], labels: &[u8], body: &[u8]| {
            let width: usize = format.iter().map(|&c| char_len(c).unwrap()).sum();
            let mut bytes = vec![0xA3, 0x95, 128, 129, (width + 3) as u8];
            bytes.extend_from_slice(b"TEST");
            let mut fmt = [0; 16];
            fmt[..format.len()].copy_from_slice(format);
            bytes.extend_from_slice(&fmt);
            let mut names = [0; 64];
            names[..labels.len()].copy_from_slice(labels);
            bytes.extend_from_slice(&names);
            bytes.extend_from_slice(&[0xA3, 0x95, 129]);
            bytes.extend_from_slice(body);
            bytes
        };
        let mut body = 0_u64.to_le_bytes().to_vec();
        for index in 0..32_i16 {
            body.extend_from_slice(&(index - 16).to_le_bytes());
        }
        let timed = log(b"Qa", b"TimeUS,Values", &body);
        let report = ArduPilotBinReader.read_report(&profile, &timed).unwrap();
        assert_eq!(report.data_records, 1);
        assert!(report.untimed_records.is_empty());
        assert_eq!(report.observations[0].fields.len(), 33);
        for index in 0..32 {
            assert_eq!(
                report.observations[0].fields[index + 1],
                (
                    format!("TEST.Values[{index}]"),
                    FieldValue::I64(index as i64 - 16)
                )
            );
        }
        assert_eq!(report.observations[0].t_boot_us, Some(0));
        assert_eq!(report.observations[0].clock_basis, ClockBasis::BootRelative);
        let mut distinct = 7_u64.to_le_bytes().to_vec();
        distinct.extend_from_slice(&9000_u64.to_le_bytes());
        let exact = ArduPilotBinReader
            .read_report(&profile, &log(b"QQ", b"Other.TimeUS,TimeUS", &distinct))
            .unwrap();
        assert_eq!(exact.observations[0].t_boot_us, Some(9000));
        assert_eq!(exact.observations[0].fields[0].1, FieldValue::I64(7));
        let mut different_type = 1_f32.to_le_bytes().to_vec();
        different_type.extend_from_slice(&12000_u64.to_le_bytes());
        let exact = ArduPilotBinReader
            .read_report(
                &profile,
                &log(b"fQ", b"Other.TimeUS,TimeUS", &different_type),
            )
            .unwrap();
        assert_eq!(exact.observations[0].t_boot_us, Some(12000));
        let untimed = log(b"B", b"Value", &[7]);
        let report = ArduPilotBinReader.read_report(&profile, &untimed).unwrap();
        assert!(report.observations.is_empty());
        assert_eq!(report.data_records, report.untimed_records.len());
        assert_eq!(report.untimed_records[0].bytes, untimed[89..]);
        assert_eq!(report.untimed_records[0].fields[0].1, FieldValue::I64(7));
        assert!(
            ArduPilotBinReader
                .read(&profile, &untimed)
                .unwrap()
                .is_empty()
        );
        let mut collision = body.clone();
        collision.push(1);
        assert!(
            ArduPilotBinReader
                .read_report(
                    &profile,
                    &log(b"QaB", b"TimeUS,Values,Values[0]", &collision)
                )
                .is_err()
        );
        for bad in [
            log(b"Q", b"TimeUS", &u64::MAX.to_le_bytes()),
            log(b"B", b"TimeUS", &[0]),
            log(b"Q", b"", &[0; 8]),
            log(b"f", b"TimeUS", &f32::NAN.to_le_bytes()),
            log(b"n", b"Text", &[0xff, 0, 0, 0]),
            log(b"BB", b"X,X", &[1, 2]),
        ] {
            assert!(ArduPilotBinReader.read_report(&profile, &bad).is_err());
        }
        let mut wrong = profile.clone();
        wrong.format = "px4_ulog".into();
        assert!(ArduPilotBinReader.read_report(&wrong, &timed).is_err());
    }

    #[test]
    fn gps_week_ms_to_unix_matches_pymavlink_rule() {
        assert_eq!(
            gps_to_unix_us(2434, (86_400 + 9 * 3600 + 18) * 1000),
            1_788_166_800_000_000
        );
    }

    #[test]
    fn invalid_fmt_is_refused_and_incomplete_record_is_accounted() {
        let p = crate::profile::parse_profile(
            r#"
profile_id = "b"
version = "1"
family = "ugv"
source_role = "fc"
format = "ardupilot_dataflash_bin"
extensions = ["bin"]
default_clock_basis = "boot_relative"
[fields]
time = "TimeUS"
"#,
            "public",
        )
        .expect("profile");
        let mut fmt = vec![0xA3, 0x95, 128, 129, 10];
        fmt.extend_from_slice(b"XX\0\0");
        let mut f = [0u8; 16];
        f[..2].copy_from_slice(b"QB");
        fmt.extend_from_slice(&f);
        let mut labels = [0u8; 64];
        labels[..9].copy_from_slice(b"TimeUS,Id");
        fmt.extend_from_slice(&labels);
        assert_eq!(fmt.len(), 89);
        assert!(matches!(
            ArduPilotBinReader.read(&p, &fmt),
            Err(ReadError::Malformed { what, .. }) if what.contains("does not match length")
        ));
        fmt[4] = 12;
        let mut bytes = fmt.clone();
        bytes.extend_from_slice(&[0xA3, 0x95, 129, 1, 2, 3]);
        assert_eq!(
            ArduPilotBinReader
                .read_report(&p, &bytes)
                .unwrap()
                .truncated_tail
                .unwrap()
                .offset,
            89
        );
        let mut ok = fmt;
        ok.extend_from_slice(&[0xA3, 0x95, 129]);
        ok.extend_from_slice(&5_000_000_u64.to_le_bytes());
        ok.push(7);
        let obs = ArduPilotBinReader.read(&p, &ok).expect("reads");
        assert_eq!(obs.len(), 1);
        assert_eq!(obs[0].t_ms, 5_000);
        assert_eq!(obs[0].channel, ChannelId::Onboard);
    }

    #[test]
    fn record_before_fmt_is_malformed() {
        let p = crate::profile::parse_profile(
            r#"
profile_id = "b"
version = "1"
family = "ugv"
source_role = "fc"
format = "ardupilot_dataflash_bin"
extensions = ["bin"]
default_clock_basis = "boot_relative"
[fields]
time = "TimeUS"
"#,
            "public",
        )
        .expect("profile");
        let bytes = [0xA3, 0x95, 129, 0, 0, 0];
        assert!(matches!(
            ArduPilotBinReader.read(&p, &bytes),
            Err(ReadError::Malformed { what, .. }) if what.contains("before its FMT")
        ));
    }
}
