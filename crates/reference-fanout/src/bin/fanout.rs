//! Write offline reference observations to files with per-sink accounting.
//! The optional replay time shift changes presentation timestamps, not source clock trust.

#![allow(
    clippy::cast_possible_truncation,
    clippy::cast_possible_wrap,
    clippy::doc_markdown,
    clippy::format_push_string,
    clippy::too_many_lines
)]

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use clap::Parser;
use musubi_northbound::fanout::SinkOutcome;
use musubi_reference_fanout::{
    build_steps_for_display, concat_by_dialect, csvsink, run, valid_wall_ms,
};
use musubi_reference_pipeline::export::{export_all, export_all_with_declared_domain};
use musubi_reference_pipeline::load::{load_dir, parse_summary};
use musubi_reference_pipeline::{GroundTruthRow, Knowledge, analyze, metrics_from};
use musubi_reference_types::Family;

#[derive(Parser, Debug)]
#[command(name = "musubi-reference-fanout", version, about)]
struct Args {
    /// 入力 folder（`musubi-reference-synth` の出力の形）。
    #[arg(long = "in")]
    input: PathBuf,
    /// 出力 folder（ここにだけ書く）。
    #[arg(long = "out")]
    output: PathBuf,
    /// profile root（`<dir>/public/*.toml`＋任意の `<dir>/partner/*.toml`）。省略時は `./profiles`。
    #[arg(long)]
    profiles: Option<PathBuf>,
    /// file 名から family が決まらないときの明示指定: `ASSET=FAMILY`。
    #[arg(long = "asset-family")]
    asset_family: Vec<String>,
    /// 時刻を「今」へずらして出す（CoT の stale が到着時に切れているのを避ける・contract §3）。
    #[arg(long)]
    near_now: bool,
    /// `--near-now` の基準時刻を固定する（epoch ms・決定論が要るとき）。
    #[arg(long)]
    now_ms: Option<i64>,
    /// Add configured domain/basis/provenance to absence/cause CSV (schema 4).
    /// Configuration is not an observed or authenticated physical domain.
    #[arg(long)]
    include_declared_domain: bool,
}

fn family_hints(specs: &[String]) -> Result<BTreeMap<String, Family>, String> {
    let mut m = BTreeMap::new();
    for s in specs {
        let (a, f) = s
            .split_once('=')
            .ok_or_else(|| format!("bad --asset-family '{s}' (ASSET=FAMILY)"))?;
        m.insert(
            a.to_string(),
            Family::parse(f).ok_or_else(|| format!("unknown family '{f}'"))?,
        );
    }
    Ok(m)
}

fn profiles_root(explicit: Option<&Path>) -> Result<PathBuf, String> {
    let mut cands = Vec::new();
    if let Some(p) = explicit {
        cands.push(p.to_path_buf());
    } else {
        cands.push(PathBuf::from("profiles"));
        if let Ok(exe) = std::env::current_exe()
            && let Some(dir) = exe.parent()
        {
            cands.push(dir.join("profiles"));
            cands.push(dir.join("../../profiles"));
        }
    }
    for c in &cands {
        if c.join("public").is_dir() {
            return Ok(c.clone());
        }
    }
    Err(format!(
        "profiles root not found (tried: {}); pass --profiles <dir>",
        cands
            .iter()
            .map(|c| c.display().to_string())
            .collect::<Vec<_>>()
            .join(", ")
    ))
}

/// marker id を file 名に使える形へ（`#`／`:` を `-` に）。
fn safe_name(s: &str) -> String {
    s.chars()
        .take(128)
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' {
                c
            } else {
                '-'
            }
        })
        .collect()
}

/// 現在時刻（epoch ms）。`--near-now` のときだけ読む＝既定経路は壁時計に触らない。
fn now_ms() -> i64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0, |d| d.as_millis() as i64)
}

fn main() {
    let args = Args::parse();
    if let Err(e) = real_main(&args) {
        eprintln!("musubi-reference-fanout: {e}");
        std::process::exit(2);
    }
}

// The metrics pipeline converts the offsets to signed Unix milliseconds and adds the
// minimum grace period among matching expectations. Check every product it evaluates.
fn valid_incident_times(row: &GroundTruthRow, origin: i64, knowledge: &Knowledge) -> bool {
    let absolute = |offset| {
        i64::try_from(offset)
            .ok()
            .and_then(|v| origin.checked_add(v))
            .filter(|&ms| valid_wall_ms(ms))
    };
    let (Some(start), Some(end)) = (absolute(row.t_start_ms), absolute(row.t_end_ms)) else {
        return false;
    };
    let mut minimum_delay: Option<i64> = None;
    for expectation in knowledge
        .profiles
        .iter()
        .filter(|p| p.family == row.family)
        .flat_map(|p| &p.expectations)
        .filter(|e| row.affected_channels.contains(&e.channel))
    {
        let Some(delay) = expectation
            .cadence_ms
            .checked_mul(u64::from(expectation.grace_k))
            .and_then(|d| i64::try_from(d).ok())
        else {
            return false;
        };
        minimum_delay = Some(minimum_delay.map_or(delay, |d| d.min(delay)));
    }
    start <= end
        && start
            .checked_add(minimum_delay.unwrap_or(3_000))
            .is_some_and(valid_wall_ms)
}

fn real_main(args: &Args) -> Result<(), String> {
    let root = profiles_root(args.profiles.as_deref())?;
    let knowledge = Knowledge::load(&root)?;
    let hints = family_hints(&args.asset_family)?;
    // Validate the declared window before the loader adds the duration to its start.
    let summary = args.input.join("SUMMARY.txt");
    if summary.is_file() {
        let raw = std::fs::read_to_string(&summary).map_err(|e| format!("SUMMARY.txt: {e}"))?;
        let (start, duration, _) = parse_summary(&raw);
        if start.is_some_and(|ms| !valid_wall_ms(ms))
            || duration.is_some_and(|ms| ms < 0)
            || start
                .zip(duration)
                .is_some_and(|(s, d)| !s.checked_add(d).is_some_and(valid_wall_ms))
        {
            return Err("SUMMARY.txt has an invalid recording window".into());
        }
    }
    let loaded = load_dir(&args.input, &knowledge.profiles, &hints)?;
    for (name, why) in &loaded.skipped {
        eprintln!("skipped {name}: {why}");
    }
    let out = analyze(loaded.files.clone(), &knowledge, loaded.window)?;
    let display_offset = if args.near_now {
        let now = args.now_ms.unwrap_or_else(now_ms);
        if !valid_wall_ms(now) {
            return Err("invalid replay display time".into());
        }
        Some(
            now.checked_sub(out.t0_ms)
                .ok_or("replay display offset overflow")?,
        )
    } else {
        None
    };
    let built = build_steps_for_display(&out, display_offset);
    let steps = built.steps;
    let report = run(&steps, out.t0_ms);
    let dir = &args.output;
    std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    let mut io_failures = 0;
    let mut write = |path: &Path, bytes: &[u8]| {
        let error = write_file(path, bytes).err();
        if let Some(message) = &error {
            eprintln!("output failed: {message}");
            io_failures += 1;
        }
        error
    };

    let mut diagnostics = String::from("asset_id,source,observation_index,reason\n");
    for issue in &built.diagnostics {
        diagnostics.push_str(&format!(
            "{},{},{},{}\n",
            csvsink::cell(&issue.asset_id),
            csvsink::cell(&issue.source),
            issue
                .observation_index
                .map(|i| i.to_string())
                .unwrap_or_default(),
            issue.reason
        ));
    }
    for (name, why) in &loaded.skipped {
        diagnostics.push_str(&format!(
            ",{},,{}\n",
            csvsink::cell(name),
            csvsink::cell(why)
        ));
    }
    let origin = loaded.t0_ms.unwrap_or(out.t0_ms);
    let mut ground_truth = Vec::new();
    let mut rejected_incidents = 0;
    for (index, row) in loaded.ground_truth.into_iter().enumerate() {
        if valid_incident_times(&row, origin, &knowledge) {
            ground_truth.push(row);
        } else {
            diagnostics.push_str(&format!(
                "{},ground_truth.csv,{index},invalid-incident-time\n",
                csvsink::cell(&row.asset_id)
            ));
            rejected_incidents += 1;
        }
    }
    write(&dir.join("input_diagnostics.csv"), diagnostics.as_bytes());
    let diagnostic_count = built.diagnostics.len() + rejected_incidents + loaded.skipped.len();
    if diagnostic_count > 0 {
        eprintln!(
            "{} input diagnostics in input_diagnostics.csv",
            diagnostic_count
        );
    }
    // stream 形の sink は golden test と同じ `concat_by_dialect` を通す（docs の例と test が
    // 食い違わないように、書き出しと検証で同じ関数を使う）。
    let streams = concat_by_dialect(&report);
    let take = |d: &str| streams.get(d).cloned().unwrap_or_default();
    // (ii) CoT: event を連結した TAK stream 形。
    let cot = take("cot");
    // (v) 汎用 CSV 2 本。
    let mut csv = format!("{}\n", csvsink::CSV_HEADER).into_bytes();
    csv.extend_from_slice(&take(csvsink::DIALECT_CSV));
    let mut legacy = format!("{}\n", csvsink::LEGACY_HEADER).into_bytes();
    legacy.extend_from_slice(&take(csvsink::DIALECT_LEGACY));
    let mut stream_errors = BTreeMap::new();
    for (dialect, name, bytes) in [
        ("cot", "cot/stream.xml", &cot),
        (csvsink::DIALECT_CSV, "fanout_events.csv", &csv),
        (csvsink::DIALECT_LEGACY, "legacy_position.csv", &legacy),
    ] {
        if let Some(error) = write(&dir.join(name), bytes) {
            stream_errors.insert(dialect, error);
        }
    }
    // (iii) NVG: 1 document 1 file（NVG は連結しても 1 document にならない）。
    let mut ledger = String::from(
        "seq,kind,marker_id,dialect,outcome,mark_status,mark_reason_code,would_drop\n",
    );
    for (sr, step) in report.steps.iter().zip(&steps) {
        for outcome in &sr.report.outcomes {
            let (mut label, mut drop) = match outcome {
                SinkOutcome::Published { .. } => ("published", String::new()),
                SinkOutcome::PublishedWithDowngrade { carried, .. } => (
                    "published-with-visible-downgrade",
                    format!("carried:{}", carried.len()),
                ),
                SinkOutcome::Withheld { would_drop, .. } => (
                    "WITHHELD",
                    would_drop
                        .iter()
                        .map(|f| format!("{f:?}"))
                        .collect::<Vec<_>>()
                        .join("|"),
                ),
                SinkOutcome::Failed { error, .. } => {
                    eprintln!(
                        "failed {} output for {:?}: {}",
                        outcome.dialect(),
                        sr.marker_id,
                        error.reason
                    );
                    ("failed", error.reason.clone())
                }
            };
            let mark = match outcome {
                SinkOutcome::Withheld { mark, .. } => mark.clone(),
                _ => step.mark().clone(),
            };
            if let Some((_, fields)) = sr
                .report
                .dropped_fields
                .iter()
                .find(|(dialect, _)| dialect == outcome.dialect())
            {
                let names = fields
                    .iter()
                    .map(|f| format!("{f:?}"))
                    .collect::<Vec<_>>()
                    .join("|");
                if !drop.is_empty() {
                    drop.push('|');
                }
                drop.push_str(&format!("dropped:{names}"));
            }
            if let Some(bytes) = outcome.bytes() {
                let error = if outcome.dialect() == "nvg" {
                    let name = format!("{:04}_{}.nvg.xml", sr.seq, safe_name(&sr.marker_id));
                    write(&dir.join("nvg").join(name), bytes)
                } else {
                    stream_errors.get(outcome.dialect()).cloned()
                };
                if let Some(error) = error {
                    label = "failed";
                    drop = error;
                }
            }
            ledger.push_str(&ledger_row(
                sr.seq,
                sr.kind.as_str(),
                &sr.marker_id,
                outcome.dialect(),
                label,
                &mark,
                &drop,
            ));
        }
    }
    write(&dir.join("fanout_ledger.csv"), ledger.as_bytes());

    // WITHHELD された raw の行き先。
    let mut lane = String::from("sequence,dialect,owner,marker_id\n");
    for e in report.human_lane.pending() {
        let observation_id = match &e.envelope.observation {
            musubi_types::ComObject::PlatformState(ps) => ps.platform_id.as_str(),
            musubi_types::ComObject::HostStateObservation(host) => host.host_id.as_str(),
            musubi_types::ComObject::VerticalProfile(profile) => profile.platform_id.as_str(),
        };
        lane.push_str(&format!(
            "{},{},{},{}\n",
            e.sequence,
            e.dialect,
            e.owner,
            csvsink::cell(observation_id)
        ));
    }
    write(&dir.join("human_lane.csv"), lane.as_bytes());

    // (v) 既存 export をそのまま再利用（contract §3-8 の列・unknown を落とさない）。
    let metrics = if ground_truth.is_empty() {
        None
    } else {
        Some(metrics_from(
            &ground_truth,
            origin,
            out.assets.len(),
            loaded
                .duration_ms
                .unwrap_or_else(|| out.end_ms.saturating_sub(out.t0_ms)),
            &out,
            &knowledge,
        ))
    };
    let exported = if args.include_declared_domain {
        export_all_with_declared_domain(&out, &knowledge, metrics.as_ref(), dir)
    } else {
        export_all(&out, &knowledge, metrics.as_ref(), dir)
    };
    if let Err(error) = exported {
        io_failures += 1;
        eprintln!("pipeline CSV export failed: {error}");
    }

    eprintln!(
        "fan-out: {} steps x {} sinks -> published {} / withheld {} / failed {} (human lane holds {})",
        steps.len(),
        musubi_reference_fanout::SINK_COUNT,
        report.published,
        report.withheld,
        report.failed,
        report.human_lane.pending_len(),
    );
    if io_failures > 0 || report.failed > 0 {
        return Err(format!(
            "{} serializer failures, {io_failures} file write failures in {}",
            report.failed,
            dir.display()
        ));
    }
    eprintln!("wrote {}", dir.display());
    if let Some(shift) = display_offset {
        eprintln!(
            "CoT and NVG display times shifted by {shift} ms; CSV times use the recording clock"
        );
    }
    Ok(())
}

/// `fanout_ledger.csv` の 1 行（`seq,kind,marker_id,dialect,outcome,mark_status,mark_reason_code,would_drop`）。
///
/// **`mark_status` は `fanout_events.csv`／contract の書き出しと同じ snake_case 語彙**（contract・contract C-2）＝
/// `musubi-reference-fanout` は 3 つの CSV を同じ folder へ書くので、同名の列が file によって別表記だと
/// 受け取った側が 1 つの folder の中で 2 つの語彙を覚えることになる。
///
/// `outcome` 列の `WITHHELD` は **表記統一の対象ではない**: MARK の語彙ではなく、デモで目で拾うための
/// 可視ラベル（`published` との対比が要点で、runbook の grep がこの綴りを引く）。`would_drop` の
/// `MarkStatus|ReasonCode|…` も同様に「消えたはずの trust-field の**名前**」であって status 値ではない。
fn ledger_row(
    seq: usize,
    kind: &str,
    marker_id: &str,
    dialect: &str,
    outcome_label: &str,
    mark: &musubi_types::Mark,
    would_drop: &str,
) -> String {
    format!(
        "{},{},{},{},{},{},{},{}\n",
        seq,
        kind,
        csvsink::cell(marker_id),
        dialect,
        outcome_label,
        musubi_reference_pipeline::export::mark_label(mark.status),
        csvsink::cell(&mark.reason_code),
        csvsink::cell(would_drop),
    )
}

fn write_file(path: &Path, bytes: &[u8]) -> Result<(), String> {
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(|e| format!("{}: {e}", parent.display()))?;
    }
    std::fs::write(path, bytes).map_err(|e| format!("{}: {e}", path.display()))
}

/// step 数を数えるだけの補助（bin の test 用）。
#[cfg(test)]
fn step_kinds(steps: &[musubi_reference_fanout::DemoStep]) -> (usize, usize, usize) {
    use musubi_reference_fanout::StepKind;
    let c = |k: StepKind| steps.iter().filter(|s| s.kind == k).count();
    (
        c(StepKind::Observation),
        c(StepKind::Absence),
        c(StepKind::Cause),
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn family_hints_parse_and_reject_bad_forms() {
        let m = family_hints(&["ugv-01=ugv".into()]).expect("parses");
        assert_eq!(m.get("ugv-01"), Some(&Family::Ugv));
        assert!(family_hints(&["nope".into()]).is_err());
        assert!(family_hints(&["a=rotor".into()]).is_err());
    }

    #[test]
    fn ledger_mark_status_uses_the_shared_snake_case_vocabulary() {
        // contract 回帰ガード: 台帳の `mark_status` が `{:?}` 由来 CamelCase に戻ったら落ちる。
        let mark = musubi_types::Mark {
            status: musubi_types::MarkStatus::Withheld,
            reason_code: "sink-cannot-carry-mark:legacy-position-csv".into(),
            provenance: vec![],
        };
        let row = ledger_row(
            10,
            "absence",
            "ugv-01#absence:heartbeat.gcs@1788166859000",
            "legacy-position-csv",
            "WITHHELD",
            &mark,
            "MarkStatus|ReasonCode|Confidence|Provenance",
        );
        let cols: Vec<&str> = row.trim_end().split(',').collect();
        assert_eq!(cols[5], "withheld", "mark_status must be snake_case: {row}");
        // `outcome` 列の可視ラベルは統一の対象ではない（そのまま残す）。
        assert_eq!(cols[4], "WITHHELD");
        assert!(!row.contains("Withheld"));
    }

    #[test]
    fn marker_ids_become_safe_file_names() {
        assert_eq!(safe_name("fpv-01#absence:rc@123"), "fpv-01-absence-rc-123");
    }

    #[test]
    fn cli_requires_in_and_out() {
        assert!(Args::try_parse_from(["musubi-reference-fanout"]).is_err());
        let a = Args::try_parse_from(["musubi-reference-fanout", "--in", "x", "--out", "y"])
            .expect("parses");
        assert_eq!(a.input, PathBuf::from("x"));
        assert!(!a.near_now);
        assert!(!a.include_declared_domain);
        let opted = Args::try_parse_from([
            "musubi-reference-fanout",
            "--in",
            "x",
            "--out",
            "y",
            "--include-declared-domain",
        ])
        .expect("explicit opt-in");
        assert!(opted.include_declared_domain);
    }

    fn synthetic_cli_args(label: &str) -> Result<(PathBuf, Args), Box<dyn std::error::Error>> {
        let tl =
            musubi_reference_scenario::generate(&musubi_reference_scenario::pre_demo_default(42));
        let out = musubi_reference_pipeline::run_pipeline(&tl);
        let file = out
            .files
            .iter()
            .find(|f| f.format_id == "mavlink_tlog")
            .ok_or("missing synthetic tlog")?;
        let base = std::env::temp_dir().join(format!(
            "musubi-fanout-{label}-{}-{}",
            std::process::id(),
            now_ms()
        ));
        let input = base.join("input");
        let output = base.join("output");
        std::fs::create_dir_all(&input)?;
        std::fs::create_dir_all(&output)?;
        std::fs::write(input.join(&file.file_name), &file.bytes)?;
        let args = Args {
            input,
            output: output.clone(),
            profiles: Some(musubi_reference_pipeline::repo_root().join("profiles")),
            asset_family: vec![format!("{}={}", file.asset_id, file.family.as_str())],
            near_now: true,
            now_ms: Some(out.t0_ms),
            include_declared_domain: false,
        };
        Ok((base, args))
    }

    #[test]
    fn invalid_ground_truth_times_are_reported_and_valid_incidents_still_export()
    -> Result<(), Box<dyn std::error::Error>> {
        let (base, args) = synthetic_cli_args("ground-truth")?;
        let last_date_offset = 253_402_300_799_999 - args.now_ms.ok_or("missing start")?;
        std::fs::write(
            args.input.join("ground_truth.csv"),
            format!(
                "kind,family,asset_id,t_start_ms,t_end_ms,affected_channels\ntelemetry_link_loss,ugv,good,0,1000,heartbeat\ntelemetry_link_loss,ugv,bad-start,18446744073709551615,18446744073709551615,heartbeat\ntelemetry_link_loss,ugv,bad-end,0,9223372036854775807,heartbeat\ntelemetry_link_loss,ugv,bad-grace,{last_date_offset},{last_date_offset},heartbeat\n"
            ),
        )?;
        real_main(&args)?;
        let issues = std::fs::read_to_string(args.output.join("input_diagnostics.csv"))?;
        for (i, asset) in [(1, "bad-start"), (2, "bad-end"), (3, "bad-grace")] {
            assert!(issues.contains(&format!(
                "{asset},ground_truth.csv,{i},invalid-incident-time"
            )));
        }
        assert!(
            std::fs::read_to_string(args.output.join("metrics.txt"))?.starts_with("incidents=1 ")
        );
        assert!(args.output.join("fanout_events.csv").is_file());
        std::fs::remove_dir_all(base)?;
        Ok(())
    }

    #[test]
    fn an_unwritable_nvg_sink_leaves_cot_csv_and_failure_accounting_on_disk()
    -> Result<(), Box<dyn std::error::Error>> {
        let (base, args) = synthetic_cli_args("io")?;
        let output = &args.output;
        std::fs::write(output.join("nvg"), "occupied")?;
        let error = real_main(&args)
            .err()
            .ok_or("NVG write unexpectedly succeeded")?;
        assert!(error.contains("file write failures"), "{error}");
        let ledger = std::fs::read_to_string(output.join("fanout_ledger.csv"))?;
        assert!(ledger.contains(",nvg,failed,"));
        assert!(ledger.contains(",generic-csv,published"));
        assert!(
            ledger
                .lines()
                .any(|line| line.contains(",legacy-position-csv,published,")
                    && line.contains("dropped:")
                    && line.contains("Timestamps"))
        );
        assert!(
            ledger
                .lines()
                .filter(|line| line.contains(",generic-csv,published,"))
                .all(|line| !line.contains("dropped:"))
        );
        let cot = std::fs::read_to_string(output.join("cot/stream.xml"))?;
        assert!(cot.contains(r#"m:synthetic_shift="true""#));
        assert!(cot.contains(r#"m:display_offset_ms="0""#));
        assert!(cot.contains(r#"m:observed_at_us="unknown""#));
        assert!(output.join("human_lane.csv").is_file());
        assert!(cot.contains("received-at-basis:recorded-receipt"));
        std::fs::remove_dir_all(base)?;
        Ok(())
    }

    #[test]
    fn seed_42_pipeline_yields_all_three_step_kinds() {
        let tl =
            musubi_reference_scenario::generate(&musubi_reference_scenario::pre_demo_default(42));
        let out = musubi_reference_pipeline::run_pipeline(&tl);
        let (obs, absence, cause) = step_kinds(&musubi_reference_fanout::build_steps(&out));
        assert!(
            obs > 0 && absence > 0 && cause > 0,
            "{obs}/{absence}/{cause}"
        );
    }
}
