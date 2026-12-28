//! `DdilProfile` — DDIL 接続プロファイル → store-and-forward 挙動 ＋ MARK 写像。
//!
//! 断続・遅延・低帯域の接続状態を扱う **決定論テーブル**。各プロファイルを [`LinkState`] と
//! `ORDER_UNKNOWN` ポリシー・推奨 MARK へ一意に写す。
//!
//! 受入意味論:
//!
//! | プロファイル | 状態 | store-and-forward | MARK |
//! |---|---|---|---|
//! | NOMINAL | 常時接続・低遅延 | 即時転送 | OK/DEGRADED（品質由来） |
//! | DEGRADED | 帯域制限・高遅延 | 滞留キューで順次転送 | DEGRADED（遅延由来 `reason_code`） |
//! | DENIED | 全断 | キュー滞留（no-silent-drop）・復旧まで保持 | DEGRADED（回線断キュー品質） |
//! | INTERMITTENT | 断続接続 | 窓内にキューし窓が開いたら flush | DEGRADED |
//! | LIMITED | 低帯域・部分的 | 差分同期（delta-state CRDT）で最小転送 | DEGRADED |
//!
//! honest scope（over-claim 禁止）: 本 enum は **挙動の分類**であって tc/netem の数値仕様
//! （遅延 ms・損失率）ではない。実ネットワーク注入（tc/netem qdisc）は CI-sim（Linux）で行い、
//! 数値マッピングは Phase A sim の increment で詰める。敵対的 DoS/replay は Phase B red-team。

use crate::QualityNote;
use crate::store_and_forward::LinkState;
use musubi_types::{Mark, MarkStatus};

/// DDIL（Disconnected/Denied/Intermittent/Limited）の接続状態プロファイル。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum DdilProfile {
    /// 完全接続。遅延/損失なし（即時転送）。
    Nominal,
    /// 接続あるが帯域/品質が低下（スロットリング/遅延増大）。
    Degraded,
    /// 完全遮断。store-and-forward モードに入る（全件滞留）。
    Denied,
    /// 断続的接続（短時間 Up が散発）。Up 窓に drain・Down 窓は Denied 扱い。
    Intermittent,
    /// 帯域極度制限（衛星 `LoRa` 相当）。差分同期で最小転送。
    Limited,
}

/// `ORDER_UNKNOWN` を付与するタイミングの方針。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum OrderUnknownPolicy {
    /// Nominal では付与しない（通常フロー＝順序は保てる）。
    Never,
    /// 滞留後 drain するとき、`Concurrent` な envelope にのみ付与（store-and-forward の既定）。
    OnDrainConcurrentOnly,
    /// Intermittent では Up/Down 境界をまたぐ全 buffered に付与
    /// （Up 窓が短すぎて vector clock の継続性が失われ因果確定不能）。
    OnDrainAllBuffered,
}

/// DDIL プロファイルから [`LinkState`]・`ORDER_UNKNOWN` ポリシー・推奨 MARK への写像。
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct DdilBehavior {
    /// 現在の link state（store-and-forward のゲート）。
    pub link_state: LinkState,
    /// この状態での `ORDER_UNKNOWN` 付与ポリシー。
    pub order_unknown_policy: OrderUnknownPolicy,
    /// MARK への推奨変更（`None` = 現行 MARK＝`derive_mark` の結果のまま）。
    pub mark_effect: Option<MarkStatus>,
    /// `mark_effect` を出すときの `reason_code` 含意（`mark_effect=None` のときは空 `&str`）。
    pub mark_reason: &'static str,
}

/// DDIL プロファイル → 挙動マップ（決定論テーブル）。
///
/// 写像根拠:
/// - `Denied` = `Down` + `OnDrainConcurrentOnly`: 回線断後の drain では、断絶前後でも同一ノードの
///   逐次カウントは `HappensBefore` で確定するため、因果不明（`Concurrent`）なものだけ `ORDER_UNKNOWN`。
/// - `Intermittent` = `Down`(基底) + `OnDrainAllBuffered`: Up 窓が短いと前後の窓の buffered を
///   まとめて drain するとき境界前後の全件で vector clock 継続性が失われる → 全件 `ORDER_UNKNOWN`。
/// - `Degraded`/`Limited` = `Up` + `DEGRADED` 推奨: 接続は継続するが品質低下を `"link-degraded"`/
///   `"link-limited"` の `reason_code` で MARK に追記推奨（順序は `Up` のまま保てる）。
#[must_use]
pub const fn ddil_behavior(profile: DdilProfile) -> DdilBehavior {
    match profile {
        DdilProfile::Nominal => DdilBehavior {
            link_state: LinkState::Up,
            order_unknown_policy: OrderUnknownPolicy::Never,
            mark_effect: None, // MARK は derive_mark のまま。
            mark_reason: "",
        },
        DdilProfile::Degraded => DdilBehavior {
            link_state: LinkState::Up,                       // 接続はある（遅延↑）。
            order_unknown_policy: OrderUnknownPolicy::Never, // 順序は保てる。
            mark_effect: Some(MarkStatus::Degraded),
            mark_reason: "link-degraded",
        },
        DdilProfile::Denied => DdilBehavior {
            link_state: LinkState::Down, // 全件バッファ。
            order_unknown_policy: OrderUnknownPolicy::OnDrainConcurrentOnly,
            mark_effect: Some(MarkStatus::Degraded), // 回線断期間のキュー品質。
            mark_reason: "link-denied-queued",
        },
        DdilProfile::Intermittent => DdilBehavior {
            link_state: LinkState::Down, // 基底は Down（Up 窓は外部イベントで set_link(Up)）。
            order_unknown_policy: OrderUnknownPolicy::OnDrainAllBuffered,
            mark_effect: Some(MarkStatus::Degraded),
            mark_reason: "link-intermittent",
        },
        DdilProfile::Limited => DdilBehavior {
            link_state: LinkState::Up, // 接続自体はある。
            order_unknown_policy: OrderUnknownPolicy::Never,
            mark_effect: Some(MarkStatus::Degraded),
            mark_reason: "link-limited",
        },
    }
}

/// drain 後の 1 件について、プロファイルのポリシーと per-item の並行フラグから
/// **`ORDER_UNKNOWN` を最終的に発火させるか**を決める（決定論）。
///
/// - [`OrderUnknownPolicy::Never`] → 常に `false`。
/// - [`OrderUnknownPolicy::OnDrainConcurrentOnly`] → `item_concurrent` のとき `true`
///   （store-and-forward の `DrainedItem.order_unknown` をそのまま採る）。
/// - [`OrderUnknownPolicy::OnDrainAllBuffered`] → drain された全件に `true`
///   （Intermittent の Up 窓境界で因果継続性が失われるため）。
///
/// `MarkStatus::OrderUnknown`（予約値・tag=0x03・`derive_mark` は決して返さない）の
/// 唯一の発火元がこの判定である。呼び出し側（fan-out 層）が `true` の item を MARK レジャへ
/// `OrderUnknown` で計上する（envelope 本体は不変・no-silent-drop）。
#[must_use]
pub const fn order_unknown_fires(policy: OrderUnknownPolicy, item_concurrent: bool) -> bool {
    match policy {
        OrderUnknownPolicy::Never => false,
        OrderUnknownPolicy::OnDrainConcurrentOnly => item_concurrent,
        OrderUnknownPolicy::OnDrainAllBuffered => true,
    }
}

/// DDIL 接続プロファイルを [`crate::ObservationQuality::notes`] に添付できる劣化注釈へ写す。
///
/// - [`DdilProfile::Nominal`] は劣化事由を持たないため `None` を返す。
/// - 非 `Nominal`（`Degraded` / `Denied` / `Intermittent` / `Limited`）は
///   `QualityNote::degraded("ddil-profile:<mark_reason>", "<mark_reason>")` を返し、
///   [`crate::derive_mark`] 経由でも [`apply_ddil_profile_to_mark`] と同一の `link-*` トークンと
///   来歴を生成する。
#[must_use]
pub fn ddil_quality_note(profile: DdilProfile) -> Option<QualityNote> {
    let behavior = ddil_behavior(profile);
    if behavior.mark_reason.is_empty() {
        None
    } else {
        Some(QualityNote::degraded(
            format!("ddil-profile:{}", behavior.mark_reason),
            behavior.mark_reason,
        ))
    }
}

/// 既存の [`Mark`] に対して DDIL 接続プロファイル由来の `link-*` 劣化トークンを決定論的に配線する。
///
/// - [`DdilProfile::Nominal`] では `mark` を一切変更しない。
/// - 非 `Nominal`（`Degraded` / `Denied` / `Intermittent` / `Limited`）では:
///   - `mark.status` が [`MarkStatus::Ok`] のときのみ [`MarkStatus::Degraded`] へ昇格させる
///     （[`MarkStatus::Invalid`] や [`MarkStatus::OrderUnknown`] 等は決して降格させない）。
///   - `mark.reason_code` が空または `"normalized"` の場合は `behavior.mark_reason` で置換し、
///     それ以外で当該トークンが未含の場合は `"|"` 区切りで末尾へ追記する（`";"` は使用しない）。
///   - `mark.provenance` に `"ddil-profile:<mark_reason>"` が未含であれば末尾へ追記する。
pub fn apply_ddil_profile_to_mark(mark: &mut Mark, profile: DdilProfile) {
    let behavior = ddil_behavior(profile);
    if behavior.mark_reason.is_empty() {
        return;
    }

    if mark.status == MarkStatus::Ok {
        mark.status = MarkStatus::Degraded;
    }

    if mark.reason_code.is_empty() || mark.reason_code == "normalized" {
        mark.reason_code = behavior.mark_reason.to_string();
    } else if !mark
        .reason_code
        .split('|')
        .any(|tok| tok == behavior.mark_reason)
    {
        mark.reason_code.push('|');
        mark.reason_code.push_str(behavior.mark_reason);
    }

    let prov_token = format!("ddil-profile:{}", behavior.mark_reason);
    if !mark.provenance.iter().any(|p| p == &prov_token) {
        mark.provenance.push(prov_token);
    }
}

#[cfg(test)]
mod tests {
    //! DDIL プロファイル 5 値 → `LinkState/ORDER_UNKNOWN` ポリシー/MARK の一意写像、
    //! および profile→MARK 反映の決定論検証。

    use super::{DdilProfile, OrderUnknownPolicy, ddil_behavior, order_unknown_fires};
    use crate::store_and_forward::LinkState;
    use musubi_types::MarkStatus;

    #[test]
    fn five_profiles_map_to_link_state_uniquely() {
        // must_prove ④: 5 プロファイルが LinkState へ一意に写る。
        assert_eq!(
            ddil_behavior(DdilProfile::Nominal).link_state,
            LinkState::Up
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Degraded).link_state,
            LinkState::Up
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Denied).link_state,
            LinkState::Down
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Intermittent).link_state,
            LinkState::Down
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Limited).link_state,
            LinkState::Up
        );
    }

    #[test]
    fn degraded_profiles_recommend_degraded_mark_with_nonempty_reason() {
        // must_prove ③: 各 DDIL 劣化プロファイルが DEGRADED MARK＋非空 reason_code を推奨する。
        for p in [
            DdilProfile::Degraded,
            DdilProfile::Denied,
            DdilProfile::Intermittent,
            DdilProfile::Limited,
        ] {
            let b = ddil_behavior(p);
            assert_eq!(
                b.mark_effect,
                Some(MarkStatus::Degraded),
                "{p:?} must recommend DEGRADED"
            );
            assert!(!b.mark_reason.is_empty(), "{p:?} reason must be non-empty");
        }
        // Nominal は MARK を変えない（derive_mark のまま）。
        let nom = ddil_behavior(DdilProfile::Nominal);
        assert_eq!(nom.mark_effect, None);
        assert!(nom.mark_reason.is_empty());
    }

    #[test]
    fn order_unknown_policy_matches_profile_semantics() {
        // Nominal/Degraded/Limited は Never（順序保てる）、Denied は Concurrent のみ、
        // Intermittent は全 buffered。
        assert_eq!(
            ddil_behavior(DdilProfile::Nominal).order_unknown_policy,
            OrderUnknownPolicy::Never
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Degraded).order_unknown_policy,
            OrderUnknownPolicy::Never
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Limited).order_unknown_policy,
            OrderUnknownPolicy::Never
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Denied).order_unknown_policy,
            OrderUnknownPolicy::OnDrainConcurrentOnly
        );
        assert_eq!(
            ddil_behavior(DdilProfile::Intermittent).order_unknown_policy,
            OrderUnknownPolicy::OnDrainAllBuffered
        );
    }

    #[test]
    fn order_unknown_fires_respects_policy() {
        // Never: 並行でも発火しない。
        assert!(!order_unknown_fires(OrderUnknownPolicy::Never, true));
        assert!(!order_unknown_fires(OrderUnknownPolicy::Never, false));
        // OnDrainConcurrentOnly: per-item の並行フラグに従う。
        assert!(order_unknown_fires(
            OrderUnknownPolicy::OnDrainConcurrentOnly,
            true
        ));
        assert!(!order_unknown_fires(
            OrderUnknownPolicy::OnDrainConcurrentOnly,
            false
        ));
        // OnDrainAllBuffered: 並行でなくても発火（Up 窓境界の継続性喪失）。
        assert!(order_unknown_fires(
            OrderUnknownPolicy::OnDrainAllBuffered,
            false
        ));
        assert!(order_unknown_fires(
            OrderUnknownPolicy::OnDrainAllBuffered,
            true
        ));
    }

    #[test]
    fn apply_ddil_profile_to_mark_wires_link_tokens_and_preserves_higher_severity() {
        use super::{apply_ddil_profile_to_mark, ddil_quality_note};
        use crate::{ObservationQuality, QualityNote, derive_mark};
        use musubi_types::Mark;

        // Nominal leaves OK mark completely untouched.
        let base_ok = derive_mark(&ObservationQuality {
            source_id: "uuv-01".to_string(),
            adapter_slug: "node-json/v1".to_string(),
            time_confidence: 1.0,
            notes: vec![QualityNote::neutral("sigma_m:1.5")],
        });
        let mut nominal_mark = base_ok.clone();
        apply_ddil_profile_to_mark(&mut nominal_mark, DdilProfile::Nominal);
        assert_eq!(nominal_mark, base_ok);
        assert_eq!(ddil_quality_note(DdilProfile::Nominal), None);

        // Non-nominal profiles replace "normalized" with link-* and match ddil_quality_note + derive_mark.
        for (profile, expected_reason) in [
            (DdilProfile::Degraded, "link-degraded"),
            (DdilProfile::Denied, "link-denied-queued"),
            (DdilProfile::Intermittent, "link-intermittent"),
            (DdilProfile::Limited, "link-limited"),
        ] {
            let mut m = base_ok.clone();
            apply_ddil_profile_to_mark(&mut m, profile);
            assert_eq!(m.status, MarkStatus::Degraded);
            assert_eq!(m.reason_code, expected_reason);
            assert!(
                m.provenance
                    .contains(&format!("ddil-profile:{expected_reason}"))
            );

            // Commutativity with ddil_quality_note attached before derive_mark.
            let mut notes = vec![QualityNote::neutral("sigma_m:1.5")];
            notes.extend(ddil_quality_note(profile));
            let via_derive = derive_mark(&ObservationQuality {
                source_id: "uuv-01".to_string(),
                adapter_slug: "node-json/v1".to_string(),
                time_confidence: 1.0,
                notes,
            });
            assert_eq!(m, via_derive);

            // Idempotence: applying the same profile twice does not duplicate tokens.
            let once = m.clone();
            apply_ddil_profile_to_mark(&mut m, profile);
            assert_eq!(m, once);
        }

        // Appends with '|' separator when existing degradation reasons exist (never ';').
        let mut compound = Mark {
            status: MarkStatus::Degraded,
            reason_code: "time-suspect".to_string(),
            provenance: vec!["source:uav-01".to_string()],
        };
        apply_ddil_profile_to_mark(&mut compound, DdilProfile::Degraded);
        assert_eq!(compound.status, MarkStatus::Degraded);
        assert_eq!(compound.reason_code, "time-suspect|link-degraded");
        assert!(!compound.reason_code.contains(';'));

        // Never downgrades Invalid or OrderUnknown.
        let mut inv = Mark {
            status: MarkStatus::Invalid,
            reason_code: "decode-failed:crc-mismatch".to_string(),
            provenance: vec!["source:uav-01".to_string()],
        };
        apply_ddil_profile_to_mark(&mut inv, DdilProfile::Denied);
        assert_eq!(inv.status, MarkStatus::Invalid);
        assert_eq!(
            inv.reason_code,
            "decode-failed:crc-mismatch|link-denied-queued"
        );

        let mut ou = Mark {
            status: MarkStatus::OrderUnknown,
            reason_code: "vc-incomparable".to_string(),
            provenance: vec!["source:uav-01".to_string()],
        };
        apply_ddil_profile_to_mark(&mut ou, DdilProfile::Intermittent);
        assert_eq!(ou.status, MarkStatus::OrderUnknown);
        assert_eq!(ou.reason_code, "vc-incomparable|link-intermittent");
    }
}
