"""Field discovery triage: turn a field capture into an actionable GitHub issue draft (read-only, egress=0).

``triage_field_input`` reads a saved capture (file, directory of up to 16 files, bytes or text), detects
its format, and reports *what Musubi could not handle* as structured discoveries:

* ``UNKNOWN_MESSAGE_OR_FRAME_ID``  unmapped MAVLink message IDs, CAN identifiers / J1939 PGNs, NMEA talkers
  and sentences, unrecognized binary sync headers;
* ``UNMAPPED_VENDOR_FIELDS``       JSON / CSV / key=value keys without a known meaning or unit;
* ``CLOCK_PATHOLOGY``              backwards timestamps, boot-clock resets, zero-timestamp preambles, gaps;
* ``FRAMING_OR_CRC_ANOMALY``       truncated tails (``LOG_TRUNCATED``), checksum mismatches, malformed lines;
* ``NON_FINITE_NUMERIC``           NaN / infinity occurrences by field name;
* ``PHYSICAL_OR_DRC_FINDING``      compass interference / vibration clipping seen in the log and the headless
  DRC run over embedded or accompanying flight-controller parameters (unit typos, occlusion, keep-out).

Two privacy modes are supported via ``privacy_mode``:

* ``"internal"`` (default, for internal private repository trackers): keeps real engineering context intact for
  fast debugging — actual offending frame hex and representative log lines (bounded to ``<= 20`` lines and
  ``<= 48 KiB`` total issue Markdown), real message/CAN IDs, real timestamps and clock deltas, real sensor field
  values and real ``.params`` values — while always masking credentials and secrets (Bearer tokens, API keys,
  passwords, Wi-Fi PSKs, SSH keys, PEM private keys).
* ``"redacted"`` (opt-in, for public open-source trackers or NDA / upload-restricted logs): full zero-leak
  redaction stripping coordinates, IP/MAC/e-mail addresses, personal host paths, restricted names and raw field
  values, emitting only SHA-256 digests, order-of-magnitude buckets and a 100 % synthetic dummy reproducer.

The module is read-only (egress=0): it never opens a network connection or submits an issue; ``routing`` always
sets ``auto_submit_allowed: False`` and defaults ``owner``, ``observer`` and ``reviewer`` to ``未定``.

A ``str`` argument is treated as capture *content*; give a ``pathlib.Path`` to read a file or directory.
"""
from collections import Counter
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import stat
import struct

from musubi_bridges import binary_bus
from musubi_bridges.nmea0183 import parse_nmea_sentence
from musubi_bridges.common import Refusal
from musubi_bridges.synthesizer import BARE_TIME, CLOCK_NAMES, ISO_NAMES, PAIRS, QUANTITY, UNITS

from ._mavlink_table import MESSAGES
from .catalog_loader import PRIVATE, catalog
from .log_samples import ULOG_MAGIC, crc16 as mavlink_crc16
from .log_xray import MAX_LOG, inspect_log, mavlink_frame_end, raw_mavlink, tlog_chain
from .rig_reconstruct import can_reconstruct_from_params, load as load_params, reconstruct_rig

SCHEMA = "musubi.field-triage/1"
REPRODUCER_SCHEMA = "musubi.field-triage.reproducer/1"
MAX_FILES = 16
MAX_TOTAL_BYTES = MAX_LOG
MAX_LINES = 200_000
MAX_DISCOVERIES = 64
MAX_LISTED = 32
MAX_SAMPLE_LINES = 20
MAX_SAMPLE_LINE_CHARS = 600
MAX_PARAM_SNAPSHOT = 64
MAX_ISSUE_MARKDOWN_BYTES = 48 * 1024
PRIVACY_MODES = ("internal", "redacted")
GAP_S = 2.0
SNIPPET_LIMIT = 4096
DOMAINS = ("air", "ground", "surface", "subsurface", "space", "unknown")
DOMAIN_ALIASES = {"uav": "air", "ugv": "ground", "usv": "surface", "uuv": "subsurface",
                  "sat": "space", "satellite": "space", "cubesat": "space", "space": "space",
                  "air": "air", "ground": "ground", "surface": "surface", "subsurface": "subsurface",
                  "unknown": "unknown", "cross-domain": "unknown", "cross_domain": "unknown", "multi": "unknown"}
ONBOARD_CONTEXTS = frozenset({"onboard_bench", "jetson", "module_swap"})
# One further onboard-board context name is a restricted public-surface token, so it is matched by its one-way
# SHA-256 digest instead of being spelled out here (the same rule as catalog_loader.PRIVATE).
ONBOARD_CONTEXT_DIGESTS = frozenset({hashlib.sha256(name.encode()).hexdigest() for name in ONBOARD_CONTEXTS}
                                    | {"87536995a3a613f00fbff1f32088a7c7dccd707752c1489d8f587d05e768cfbc"})
ONBOARD_TRACKER = "onboard_bench_tracker"
CORE_TRACKER = "core_bridge_studio_tracker"
UNASSIGNED = "未定"
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}
CODES = ("UNKNOWN_MESSAGE_OR_FRAME_ID", "UNMAPPED_VENDOR_FIELDS", "CLOCK_PATHOLOGY", "FRAMING_OR_CRC_ANOMALY",
         "NON_FINITE_NUMERIC", "PHYSICAL_OR_DRC_FINDING")
CODE_LABELS_JA = {
    "UNKNOWN_MESSAGE_OR_FRAME_ID": "未対応のメッセージ／フレームID",
    "UNMAPPED_VENDOR_FIELDS": "未対応のベンダー項目",
    "CLOCK_PATHOLOGY": "時刻系の異常",
    "FRAMING_OR_CRC_ANOMALY": "フレーミング／CRC 異常",
    "NON_FINITE_NUMERIC": "NaN／無限大の値",
    "PHYSICAL_OR_DRC_FINDING": "物理配置・DRC の指摘",
}
# Issue sections, shared word for word with .github/ISSUE_TEMPLATE/field_finding.yml.
SECTION_HEADINGS = (
    "発見サマリー (Discovery Summary)",
    "入力フィンガープリント（生ログ貼付禁止） (Input Fingerprint — never paste raw logs)",
    "検出された気づき一覧 (Detected Field Discoveries)",
    "合成再現スニペット（機微情報ゼロ） (Synthetic Reproducer — zero sensitive data)",
    "振り分け先と担当（初期値：未定） (Routing & Ownership — default: 未定)",
)
DOMAIN_WORDS = {
    "subsurface": {"dvl", "usbl", "ctd", "salinity", "conductivity", "ballast", "dive", "auv", "rov", "uuv",
                   "thruster", "tether", "svp"},
    "surface": {"sog", "cog", "heel", "hull", "rudder", "wind", "usv", "vessel", "keel", "bilge", "ais", "awa", "tws"},
    "ground": {"wheel", "odom", "odometry", "steer", "steering", "axle", "ugv", "rover", "encoder", "brake", "gear",
               "engine", "track"},
    "air": {"airspeed", "baro", "altitude", "throttle", "rotor", "prop", "uav", "vtol", "aoa", "climb", "airframe"},
}
STRUCTURAL_KEYS = frozenset({"seq", "sequence", "id", "type", "kind", "schema", "version", "msg_type", "topic",
                             "source", "frame_id", "count", "index"})
KNOWN_SENTENCES = frozenset({"GGA", "RMC", "DPT", "DBT", "VTG", "MDA", "MWV", "HDT", "MTW", "GST", "XDR"})
KNOWN_TALKERS = frozenset({"GP", "GN", "GL", "GA", "GB", "GQ", "GI", "BD", "II", "IN", "HE", "HC", "HN", "SD", "WI",
                           "YX", "VD", "VW", "VM", "AG", "AP", "EC", "TI", "AI", "LC", "RA", "SN", "CD"})
TIME_SENTENCES = ("GGA", "RMC", "GST")
EXTENSION_HINTS = {".ulg": "px4_ulog", ".bin": "binary", ".tlog": "mavlink", ".params": "fc_params",
                   ".param": "fc_params", ".parm": "fc_params", ".csv": "csv", ".tsv": "tsv", ".jsonl": "ndjson",
                   ".ndjson": "ndjson", ".nmea": "nmea0183", ".candump": "candump", ".kv": "key_value"}
SIDECAR_RECORD_TYPES = frozenset({
    "observation_extension", "episode_annotation", "cable_interaction_profile", "integration_case_manifest",
    "verification_report", "human_seal", "registry", "saved_report_observation", "saved_report_candidates",
    "timed_cause_claim", "saved_report_identity_relation",
})
_BUILTIN_SIDECAR_SEMANTICS = {
    "subsurface.uuv": (
        "depth_positive_down_m", "sea_pressure_dbar", "vertical_datum", "water_temp_deg_c",
        "dvl_vel_x_mps", "dvl_vel_y_mps", "dvl_vel_z_mps", "dvl_altitude_m", "dvl_bottom_lock",
        "usbl_slant_range_m", "usbl_error_major_m", "usbl_error_minor_m", "sigma_statistic_kind",
        "sound_speed_applied_mps", "sound_speed_basis", "mothership_id", "transponder_beacon_id",
        "acoustic_one_way_delay_ms",
    ),
    "ground.ugv": (
        "wheel_odom_vx_mps", "wheel_odom_wz_radps", "wheel_slip_ratio", "steering_angle_rad",
        "track_left_rpm", "track_right_rpm", "bumper_range_min_m", "terrain_pitch_deg", "terrain_roll_deg",
    ),
    "air.uav": (
        "baro_altitude_m", "agl_laser_m", "airspeed_indicated_mps", "vibration_clip_total",
        "esc_rpm_mean", "gnss_dual_yaw_deg",
    ),
    "surface.usv": (
        "hull_draft_depth_m", "water_speed_knots", "true_heading_deg", "wind_apparent_mps",
    ),
}

# --------------------------------------------------------------------------------------------- sanitizer

_SEP = r"[\\/]"
_PATH = re.compile(r"(?:(?<![\w])[A-Za-z]:)?" + _SEP + r"(?:Users|home|root)" + _SEP + r"[^\s\"'<>|,;]+",
                   re.IGNORECASE)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
_IPV4 = re.compile(r"(?<![\d.])(?:(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)\.){3}(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?![\d.])")
_IPV6_CANDIDATE = re.compile(r"(?<![0-9A-Za-z:])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?:%[\w.]+)?(?![0-9A-Za-z:])")
_PEM = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.S)
_SSH_KEY_BLOB = re.compile(
    r"\b(?:ssh-(?:rsa|ed25519|dss)|ecdsa-sha2-nistp\d+)\s+[A-Za-z0-9+/]{24,}={0,2}(?:\s+[^\s\"',;]+)?")
_SECRET_KEY_NAMES = (
    r"(?:api[_-]?key|access[_-]?key|client[_-]?secret|secret(?:[_-]?key)?|auth[_-]?token|access[_-]?token"
    r"|refresh[_-]?token|token|passwd|password|pwd|auth|authorization|wifi[_-]?psk|wpa[_-]?psk|psk|passphrase"
    r"|ssid[_-]?pass(?:word)?|ssh[_-]?key|private[_-]?key)"
)
_SECRET_KEY_NAME_RE = re.compile(r"(?i)(?:^|[._\-])" + _SECRET_KEY_NAMES + r"(?:$|[._\-])")
_AUTH_BEARER = re.compile(
    r"(?i)\b((?:authorization\s*['\"]?\s*[:=]\s*['\"]?)?(?:bearer|basic)\s+)(?!<REDACTED_)([A-Za-z0-9._~+/=-]{6,})")
_SECRET_KV_QUOTED = re.compile(
    r"(?i)\b(" + _SECRET_KEY_NAMES + r")(['\"]?\s*[:=]\s*)(['\"])(?!<REDACTED_)([^'\"\r\n]+)(\3)")
_SECRET_KV_UNQUOTED = re.compile(
    r"(?i)(?<![\"'])\b(" + _SECRET_KEY_NAMES + r")(\s*[:=]\s*)(?!['\"]|<REDACTED_|(?:bearer|basic)\s)([^\s\"',;{}\[\]]+)")
_TOKEN_PREFIX = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{16,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}|eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,})")
# Long mixed-case alphanumeric runs (base64-like keys). Single-case hex (digests, frame dumps) is left alone.
_TOKEN_GENERIC = re.compile(r"(?<![A-Za-z0-9+/_-])(?=[A-Za-z0-9+/_-]*[a-z])(?=[A-Za-z0-9+/_-]*[A-Z])"
                            r"(?=[A-Za-z0-9+/_-]*\d)[A-Za-z0-9+/_-]{32,}={0,2}")
_LATLON_PAIR = re.compile(r"(?<![\d.])[-+]?\d{1,2}\.\d{4,}\s*[,;/ ]\s*[-+]?\d{1,3}\.\d{4,}(?![\d.])")
_LATLON_NMEA = re.compile(r"\d{4}\.\d+\s*,\s*[NS]\s*,\s*\d{5}\.\d+\s*,\s*[EW]")
_LATLON_KEYED = re.compile(r"(?i)\b(lat|latitude|lon|lng|longitude)(\w*)(\s*[:=]\s*\"?)[-+]?\d+(?:\.\d+)?")
_CREDENTIAL_RULES = (
    ("private_key_block", _PEM, "<REDACTED_KEY>"),
    ("ssh_key", _SSH_KEY_BLOB, "<REDACTED_KEY>"),
    ("token", _AUTH_BEARER, "bearer"),
    ("token", _SECRET_KV_QUOTED, "kv_quoted"),
    ("token", _SECRET_KV_UNQUOTED, "kv_unquoted"),
    ("token", _TOKEN_PREFIX, "<REDACTED_TOKEN>"),
)
_ZERO_LEAK_ONLY_RULES = (
    ("path", _PATH, "<REDACTED_PATH>"),
    ("email", _EMAIL, "<REDACTED_EMAIL>"),
    ("token", _TOKEN_GENERIC, "<REDACTED_TOKEN>"),
    ("mac", _MAC, "<REDACTED_MAC>"),
    ("latlon", _LATLON_NMEA, "<REDACTED_LATLON>"),
    ("latlon", _LATLON_PAIR, "<REDACTED_LATLON>"),
    ("latlon", _LATLON_KEYED, "latlon_keyed"),
    ("ipv4", _IPV4, "<REDACTED_IP>"),
)
_RULES = _CREDENTIAL_RULES + _ZERO_LEAK_ONLY_RULES


def _ipv6_spans(text):
    spans = []
    for m in _IPV6_CANDIDATE.finditer(text):
        token = m.group(0)
        if not re.search(r"[0-9A-Fa-f]", token):
            continue
        try:
            ipaddress.IPv6Address(token.split("%", 1)[0])
        except ValueError:
            continue
        spans.append(m.span())
    return spans


def _redact_private_tokens(text):
    """Replace restricted public-surface tokens (one-way digest seeds) word by word, then line by line."""
    if not PRIVATE.search(text):
        return text, 0
    count = 0
    lines = []
    for line in text.split("\n"):
        if not PRIVATE.search(line):
            lines.append(line)
            continue
        parts = re.split(r"(\s+)", line)
        words = [i for i, p in enumerate(parts) if p and not p.isspace()]
        for i in words:
            if PRIVATE.search(parts[i]):
                parts[i], count = "<REDACTED_NAME>", count + 1
        for width in (2, 3):
            for start in range(len(words) - width + 1):
                window = words[start:start + width]
                if PRIVATE.search(" ".join(parts[i] for i in window)):
                    for i in window:
                        if parts[i] != "<REDACTED_NAME>":
                            parts[i], count = "<REDACTED_NAME>", count + 1
        line = "".join(parts)
        if PRIVATE.search(line):
            line, count = "<REDACTED_LINE>", count + 1
        lines.append(line)
    return "\n".join(lines), count


def _is_secret_key_name(name):
    return bool(_SECRET_KEY_NAME_RE.search(str(name)))


def _apply_rule_table(text, rules, tally):
    for rule, regex, action in rules:
        if action == "bearer":
            def sub_bearer(m, rule=rule):
                tally[rule] = tally.get(rule, 0) + 1
                return m.group(1) + "<REDACTED_TOKEN>"
            text = regex.sub(sub_bearer, text)
        elif action == "kv_quoted":
            def sub_kvq(m, rule=rule):
                tally[rule] = tally.get(rule, 0) + 1
                return m.group(1) + m.group(2) + m.group(3) + "<REDACTED_TOKEN>" + m.group(5)
            text = regex.sub(sub_kvq, text)
        elif action == "kv_unquoted":
            def sub_kvu(m, rule=rule):
                tally[rule] = tally.get(rule, 0) + 1
                return m.group(1) + m.group(2) + "<REDACTED_TOKEN>"
            text = regex.sub(sub_kvu, text)
        elif action == "latlon_keyed":
            def sub_latlon(m, rule=rule):
                tally[rule] = tally.get(rule, 0) + 1
                return m.group(1) + m.group(2) + m.group(3) + "<REDACTED_LATLON>"
            text = regex.sub(sub_latlon, text)
        else:
            text, n = regex.subn(action, text)
            if n:
                tally[rule] = tally.get(rule, 0) + n
    return text


def mask_credentials(s, *, counts=None):
    """Mask actual credentials and secrets (PEM/SSH keys, Bearer tokens, API keys, passwords, Wi-Fi PSKs) while
    keeping coordinates, IPs, host paths, timestamps and sensor values intact for ``privacy_mode='internal'``."""
    if s is None:
        return s
    tally = counts if counts is not None else {}
    return _apply_rule_table(str(s), _CREDENTIAL_RULES, tally)


def credential_rules_hit(text):
    """Credential-only rules that still match ``text`` (used to verify ``privacy_mode='internal'``)."""
    hits = []
    for rule, regex, _ in _CREDENTIAL_RULES:
        for m in regex.finditer(text):
            if "REDACTED" not in m.group(0):
                hits.append(rule)
                break
    return sorted(set(hits))


def sanitize_text(s, *, counts=None):
    """Redact personal paths, IPv4/IPv6/MAC addresses, e-mail addresses, tokens and keys, latitude/longitude
    values and restricted public-surface names from ``s``. ``counts`` (a dict) receives per-rule tallies."""
    if s is None:
        return s
    tally = counts if counts is not None else {}
    text = _apply_rule_table(str(s), _RULES, tally)
    spans = _ipv6_spans(text)
    for start, end in reversed(spans):
        text = text[:start] + "<REDACTED_IP>" + text[end:]
    if spans:
        tally["ipv6"] = tally.get("ipv6", 0) + len(spans)
    text, n = _redact_private_tokens(text)
    if n:
        tally["restricted_name"] = tally.get("restricted_name", 0) + n
    return text


def leak_rules_hit(text):
    """Names of the sanitizer rules (and the restricted-surface guard) that still match ``text``."""
    hits = []
    for rule, regex, _ in _RULES:
        for m in regex.finditer(text):
            if "REDACTED" not in m.group(0):
                hits.append(rule)
                break
    if _ipv6_spans(text):
        hits.append("ipv6")
    if PRIVATE.search(text):
        hits.append("restricted_name")
    return sorted(set(hits))


def _deep_sanitize(obj, counts):
    if isinstance(obj, str):
        return sanitize_text(obj, counts=counts)
    if isinstance(obj, dict):
        return {sanitize_text(k, counts=counts) if isinstance(k, str) else k: _deep_sanitize(v, counts)
                for k, v in obj.items()}
    if isinstance(obj, list):
        return [_deep_sanitize(v, counts) for v in obj]
    return obj


def _deep_mask_credentials(obj, counts):
    if isinstance(obj, str):
        return mask_credentials(obj, counts=counts)
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            clean_k = mask_credentials(k, counts=counts) if isinstance(k, str) else k
            if isinstance(k, str) and _is_secret_key_name(k) and isinstance(v, (str, int, float)):
                counts["token"] = counts.get("token", 0) + 1
                out[clean_k] = "<REDACTED_TOKEN>"
            else:
                out[clean_k] = _deep_mask_credentials(v, counts)
        return out
    if isinstance(obj, list):
        return [_deep_mask_credentials(v, counts) for v in obj]
    return obj


def _internal_name(name, index, counts):
    """Field / key name in internal mode: preserves engineering identifiers while masking embedded secrets."""
    raw = str(name)
    masked = mask_credentials(raw, counts=counts)
    if masked != raw or credential_rules_hit(raw):
        counts["field_name"] = counts.get("field_name", 0) + 1
        return f"<REDACTED_FIELD_{index}>"
    return raw[:128]


def _add_sample(ctx, item, fmt, reason, sample):
    """Record up to ``MAX_SAMPLE_LINES`` representative raw lines / frame hex dumps in ``internal`` mode."""
    if not ctx.get("is_internal") or len(ctx["samples"]) >= MAX_SAMPLE_LINES:
        return
    cleaned = mask_credentials(str(sample).strip("\r\n"), counts=ctx["sanitizer_counts"])
    if not cleaned:
        return
    if len(cleaned) > MAX_SAMPLE_LINE_CHARS:
        cleaned = cleaned[:MAX_SAMPLE_LINE_CHARS] + "..."
    key = (item, reason, cleaned)
    if key in ctx["sample_keys"]:
        return
    ctx["sample_keys"].add(key)
    ctx["samples"].append(dict(input_item=item, format=fmt, reason=reason, sample=cleaned))


def _safe_name(name, index, counts):
    """A field / key name safe to publish, or a numbered placeholder."""
    raw = str(name)
    kept = re.sub(r"[^A-Za-z0-9_.\-\[\]]", "_", raw)[:48]
    # The raw name is scanned before filtering: "user@example.com" must not survive as "user_example.com".
    if (len(raw) > 64 or not kept or kept.strip("_") == "" or sanitize_text(raw, counts=counts) != raw
            or sanitize_text(kept, counts=counts) != kept or leak_rules_hit(raw) or leak_rules_hit(kept)):
        counts["field_name"] = counts.get("field_name", 0) + 1
        return f"<REDACTED_FIELD_{index}>"
    return kept


# ------------------------------------------------------------------------------------------- helpers

def _disc(code, severity, category, summary, evidence, action, item, subtype=None):
    return dict(code=code, subtype=subtype or code, severity=severity, category=category, summary=summary,
                evidence_stats=evidence, suggested_action=action, input_item=item)


def _r3(value):
    return None if value is None else round(float(value), 3)


def _magnitude(value):
    if value == 0:
        return "0"
    exponent = math.floor(math.log10(abs(value)))
    return ("-" if value < 0 else "") + f"1e{exponent:+03d}"


def _tokens(name):
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", str(name))
    return [t for t in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if t]


def _known_key(name):
    """True when a key carries a clock, an explicit unit token, a conventional lat/lon name or envelope role."""
    lowered = str(name).lower()
    leaf = lowered.rsplit(".", 1)[-1]
    if leaf in STRUCTURAL_KEYS or leaf in ISO_NAMES or leaf in BARE_TIME:
        return True
    if any(leaf in names for names in CLOCK_NAMES.values()):
        return True
    tokens = _tokens(leaf)
    if not tokens:
        return False
    if tokens[0] in ("lat", "latitude", "lon", "lng", "longitude") and len(tokens) <= 2:
        return True
    if len(tokens) >= 3 and (tokens[-2], tokens[-1]) in PAIRS:
        return True
    if len(tokens) >= 2 and tokens[-1] in UNITS:
        needs = UNITS[tokens[-1]][4]
        return needs is None or needs in {QUANTITY[t][1] for t in tokens[:-1] if t in QUANTITY}
    return False


def _domain_votes_from_names(names, votes):
    for name in names:
        tokens = set(_tokens(name))
        for domain, words in DOMAIN_WORDS.items():
            if tokens & words:
                votes[domain] = votes.get(domain, 0) + 1


def _clock_findings(times, item, label, *, unit_note, is_internal=False):
    """CLOCK_PATHOLOGY discoveries for a list of record times in seconds (None entries skipped)."""
    values = [t for t in times if t is not None]
    if len(values) < 2:
        return [], {}
    zero_preamble = 0
    for t in values:
        if t != 0:
            break
        zero_preamble += 1
    if zero_preamble == len(values):
        zero_preamble = 0
    backwards = resets = gaps = 0
    max_gap = 0.0
    backwards_samples, reset_samples, gap_samples = [], [], []
    for prev, cur in zip(values, values[1:]):
        if cur < prev:
            if prev > 20 and (cur < 1.0 or cur < 0.05 * prev):
                resets += 1
                if is_internal and len(reset_samples) < 5:
                    reset_samples.append(dict(prev_s=_r3(prev), cur_s=_r3(cur), delta_s=_r3(cur - prev)))
            else:
                backwards += 1
                if is_internal and len(backwards_samples) < 5:
                    backwards_samples.append(dict(prev_s=_r3(prev), cur_s=_r3(cur), delta_s=_r3(cur - prev)))
        elif prev != 0 or zero_preamble == 0:
            gap = cur - prev
            if gap > GAP_S:
                gaps += 1
                if is_internal and len(gap_samples) < 5:
                    gap_samples.append(dict(prev_s=_r3(prev), cur_s=_r3(cur), delta_s=_r3(gap)))
            max_gap = max(max_gap, gap)
    stats = dict(records_with_time=len(values), backwards=backwards, boot_resets=resets,
                 zero_timestamp_preamble=zero_preamble, gaps_over_2s=gaps, max_gap_s=_r3(max_gap))
    if is_internal:
        stats.update(first_timestamp_s=_r3(values[0]), last_timestamp_s=_r3(values[-1]))
    found = []
    base = dict(clock_source=label, time_basis=unit_note)
    if is_internal:
        base.update(first_timestamp_s=_r3(values[0]), last_timestamp_s=_r3(values[-1]))
    if backwards:
        ev = dict(base, backwards_steps=backwards, records_with_time=len(values))
        if is_internal:
            ev["sample_deltas"] = backwards_samples
        found.append(_disc("CLOCK_PATHOLOGY", "high", "timing",
                           f"{backwards} record(s) step backwards in time",
                           ev,
                           "Check the recorder clock source and buffering; reordered records break replay and "
                           "fusion. Add an ORDER_UNKNOWN mark or a monotonic rebase in the adapter.",
                           item, "TIMESTAMP_BACKWARDS"))
    if resets:
        ev = dict(base, boot_resets=resets, records_with_time=len(values))
        if is_internal:
            ev["sample_deltas"] = reset_samples
        found.append(_disc("CLOCK_PATHOLOGY", "medium", "timing",
                           f"{resets} boot-clock reset(s): the time base restarts near zero",
                           ev,
                           "A controller reboot or clock re-initialisation restarted the time base. Rebase each "
                           "segment and record the reset in the adapter output.", item, "BOOT_CLOCK_RESET"))
    if zero_preamble:
        found.append(_disc("CLOCK_PATHOLOGY", "low", "timing",
                           f"{zero_preamble} leading record(s) carry a zero timestamp",
                           dict(base, zero_timestamp_records=zero_preamble),
                           "Records written before the clock was valid should be marked DEGRADED, not treated "
                           "as time 0.", item, "ZERO_TIMESTAMP_PREAMBLE"))
    if gaps:
        ev = dict(base, gaps_over_threshold=gaps, threshold_s=GAP_S, max_gap_s=_r3(max_gap))
        if is_internal:
            ev["sample_deltas"] = gap_samples
        found.append(_disc("CLOCK_PATHOLOGY", "medium", "timing",
                           f"{gaps} gap(s) longer than {GAP_S:g} s (longest {_r3(max_gap)} s)",
                           ev,
                           "Check for link dropouts, acoustic blackouts or recorder stalls during the gap.",
                           item, "MULTI_SECOND_GAP"))
    return found, stats


def _snippet(code, fmt, encoding, content, note=""):
    content = content if len(content) <= SNIPPET_LIMIT else content[:SNIPPET_LIMIT]
    return dict(for_code=code, format=fmt, encoding=encoding, content=content, note=note)


def _dummy_bytes(n):
    return bytes(((0x10 * (i + 1)) & 0xFF) or 0x0F for i in range(n))


# ------------------------------------------------------------------------------------- input reading

def _read_bounded(path, budget):
    with open(path, "rb") as handle:
        data = handle.read(budget + 1)
    return data[:budget], len(data) > budget


def _collect(path_or_bytes):
    """[(data, extension hint, truncated_by_bound)], files_skipped."""
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        data = bytes(path_or_bytes)
        return [(data[:MAX_TOTAL_BYTES], "", len(data) > MAX_TOTAL_BYTES)], 0
    if isinstance(path_or_bytes, str):
        data = path_or_bytes.encode("utf-8")
        return [(data[:MAX_TOTAL_BYTES], "", len(data) > MAX_TOTAL_BYTES)], 0
    if not isinstance(path_or_bytes, os.PathLike):
        raise TypeError("expected a pathlib.Path, bytes or str")
    path = Path(path_or_bytes)
    info = path.stat()
    if stat.S_ISREG(info.st_mode):
        data, cut = _read_bounded(path, MAX_TOTAL_BYTES)
        return [(data, path.suffix.lower(), cut)], 0
    if not stat.S_ISDIR(info.st_mode):
        raise ValueError("input path must be a regular file or a directory")
    items, budget, skipped = [], MAX_TOTAL_BYTES, 0
    for root, dirs, files in os.walk(path, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            full = Path(root) / name
            st = full.lstat()
            if not stat.S_ISREG(st.st_mode):
                skipped += 1
                continue
            if len(items) >= MAX_FILES or budget <= 0:
                skipped += 1
                continue
            data, cut = _read_bounded(full, budget)
            budget -= len(data)
            items.append((data, full.suffix.lower(), cut))
    if not items:
        raise ValueError("directory holds no readable regular files")
    return items, skipped


# ------------------------------------------------------------------------------------ format detection

_CAN_COMPACT = re.compile(r"^\s*(?:\(\s*-?\d+(?:\.\d+)?\s*\)\s+)?[A-Za-z0-9_.-]{1,32}\s+[0-9A-Fa-f]{1,8}##?\S*")
_CAN_SPACED = re.compile(r"^\s*(?:\(\s*-?\d+(?:\.\d+)?\s*\)\s+)?[A-Za-z0-9_.-]{1,32}\s+[0-9A-Fa-f]{1,8}\s+\[\d{1,2}\]")
_NMEA_LINE = re.compile(r"^[$!][A-Z0-9]{3,8},")
_PARAM_ROW = re.compile(r"^(?:\d+\s+\d+\s+)?[A-Z][A-Z0-9_]{1,63}(?:\s*[,=\t ]\s*)[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
                        r"(?:\s+\d+)?\s*(?:[#;].*)?$")
_KV_PAIR = re.compile(r"(?:^|[\s,;])([A-Za-z_][\w.\-]{0,63})=([^\s,;]*)")


def _as_text(data):
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    if not text:
        return text
    control = sum(1 for c in text[:65536] if ord(c) < 32 and c not in "\r\n\t")
    return None if control > len(text[:65536]) // 200 else text


def _sample_lines(text, limit=400):
    out = []
    for line in text.splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            out.append(line)
            if len(out) >= limit:
                break
    return out


def _params_readable(text):
    try:
        values, _, _, _ = load_params(text)
    except ValueError:
        return False
    return bool(values)


def detect_format(data, ext=""):
    """Detected format name for one input item (see module docstring)."""
    if data.startswith(ULOG_MAGIC):
        return "px4_ulog"
    if data.startswith((b"CDF\x01", b"CDF\x02")):
        return "netcdf_ocean"
    if data.startswith(b"\xa3\x95"):
        return "ardupilot_dataflash"
    if len(data) > 9 and data[8:9] in (b"\xfe", b"\xfd") and tlog_chain(data):
        return "mavlink_tlog"
    if data[:1] in (b"\xfe", b"\xfd") and raw_mavlink(data):
        return "mavlink_raw"
    text = _as_text(data)
    if text is not None:
        lines = _sample_lines(text)
        if not lines:
            return "empty"
        n = len(lines)

        def share(pred):
            return sum(1 for line in lines if pred(line)) / n

        if share(lambda l: bool(_CAN_COMPACT.match(l) or _CAN_SPACED.match(l))) >= 0.6:
            return "candump"
        if share(lambda l: bool(_NMEA_LINE.match(l.strip()))) >= 0.6:
            return "nmea0183"
        if share(lambda l: l.lstrip().startswith("{")) >= 0.6:
            return "ndjson"
        if (share(lambda l: bool(_PARAM_ROW.match(l.strip()))) >= 0.6
                or ext in (".params", ".param", ".parm")) and _params_readable(text):
            return "fc_params"
        first = lines[0]
        for delim, name in (("\t", "tsv"), (",", "csv"), (";", "csv")):
            width = first.count(delim) + 1
            if width >= 2 and share(lambda l: l.count(delim) + 1 == width) >= 0.6:
                return name
        if share(lambda l: bool(_KV_PAIR.search(l))) >= 0.6:
            return "key_value"
        return "unknown_text"
    if len(data) % 16 == 0 and len(data) >= 32:
        records = [data[i:i + 16] for i in range(0, min(len(data), 16 * 256), 16)]
        if all(r[4] <= 8 and r[5:8] == b"\x00\x00\x00" for r in records):
            return "socketcan_raw"
    return "unknown_binary"


# ----------------------------------------------------------------------------------- binary log reader

_FRAMING_KINDS = {"CRC_MISMATCH": "CRC_MISMATCH", "INVALID_FRAME": "MALFORMED_RECORDS", "RESYNC": "MALFORMED_RECORDS",
                  "INVALID_RECORD": "MALFORMED_RECORDS", "UNKNOWN_RECORD": "MALFORMED_RECORDS",
                  "INVALID_FMT": "MALFORMED_RECORDS", "SIZE_MISMATCH": "MALFORMED_RECORDS",
                  "UNSUPPORTED_FLAGS": "MALFORMED_RECORDS", "SEQUENCE_DISCONTINUITY": "SEQUENCE_GAP"}
_GAP_KINDS = ("ABSENCE_WINDOW", "SILENCE_WINDOW", "DROPOUT")
_PHYSICAL_EVENTS = {"COMPASS_INTERFERENCE": "high", "VIBRATION_CLIPPING": "high", "GNSS_DROPOUT": "medium",
                    "GNSS_HDOP_GLITCH": "low"}
_PHYSICAL_ACTIONS = {
    "COMPASS_INTERFERENCE": "Move the compass / GNSS mast out of the high-current keep-out, twist power leads and "
                            "repeat the compass-motor calibration; re-run the DRC compass keep-out rule.",
    "VIBRATION_CLIPPING": "Soft-mount the flight controller, balance or replace propellers and tighten frame parts "
                          "before the next flight.",
    "GNSS_DROPOUT": "Inspect the antenna cable, sky view and nearby interference sources.",
    "GNSS_HDOP_GLITCH": "Check the receiver sky view and multipath sources near the antenna.",
}


def _mavlink_unknown(data, stamped, *, keep_samples=False):
    lead = 8 if stamped else 0
    pos, unknown = 0, {}
    while pos + lead < len(data):
        at = pos + lead
        if data[at] not in (0xFD, 0xFE):
            if stamped:
                break
            found = [i for i in (data.find(b"\xfd", pos + 1), data.find(b"\xfe", pos + 1)) if i >= 0]
            if not found:
                break
            pos = min(found)
            continue
        end = mavlink_frame_end(data, at)
        if end is None or end > len(data):
            break
        chained = end == len(data) or (end + lead < len(data) and data[end + lead] in (0xFD, 0xFE))
        v2 = data[at] == 0xFD
        msgid = int.from_bytes(data[at + 7:at + 10], "little") if v2 else data[at + 5]
        if msgid not in MESSAGES and (chained or stamped):
            entry = unknown.setdefault(msgid, dict(count=0, payload_len_min=None, payload_len_max=0,
                                                   mavlink_version=2 if v2 else 1))
            size = data[at + 1]
            entry["count"] += 1
            entry["payload_len_min"] = size if entry["payload_len_min"] is None else min(entry["payload_len_min"], size)
            entry["payload_len_max"] = max(entry["payload_len_max"], size)
            if keep_samples and "sample_frame_hex" not in entry:
                entry["sample_frame_hex"] = data[at:min(end, at + 96)].hex().upper()
        if not chained and not stamped:
            pos = at + 1
            continue
        pos = end
    return unknown


def _mavlink_frame(msgid, payload, seq, *, v2=True, extra=0, corrupt=False):
    if v2:
        header = bytes([len(payload), 0, 0, seq & 0xFF, 1, 1]) + msgid.to_bytes(3, "little")
    else:
        header = bytes([len(payload), seq & 0xFF, 1, 1, msgid])
    crc = mavlink_crc16(header + payload, extra)
    if corrupt:
        crc ^= 0x0101
    return (b"\xfd" if v2 else b"\xfe") + header + payload + struct.pack("<H", crc)


def _analyze_binary_log(data, fmt, item, ctx):
    is_internal = ctx["is_internal"]
    try:
        report = inspect_log(data, "capture.bin")
    except ValueError:
        ctx["discoveries"].append(_disc("FRAMING_OR_CRC_ANOMALY", "high", "integrity",
                                        "The log reader rejected the capture as a whole",
                                        dict(detected_format=fmt, byte_length=len(data)),
                                        "Check that the file is complete and of the detected format.", item,
                                        "UNREADABLE_CAPTURE"))
        if is_internal and data:
            _add_sample(ctx, item, fmt, "UNREADABLE_CAPTURE", data[:64].hex().upper())
        return
    summary = report["summary"]
    kinds = Counter(a["kind"] for a in report["anomalies"])
    events = Counter(e["kind"] for e in report["field_events"])
    found = ctx["discoveries"]
    if is_internal:
        for anomaly in report["anomalies"][:5]:
            off = anomaly.get("offset")
            if isinstance(off, int) and 0 <= off < len(data):
                _add_sample(ctx, item, fmt, anomaly.get("kind", "ANOMALY"),
                            f"offset={off} hex={data[off:min(len(data), off + 48)].hex().upper()}")
    truncated = kinds.get("TRUNCATED_TAIL", 0) or events.get("LOG_TRUNCATED", 0)
    if truncated:
        trailing = next((e.get("metrics", {}).get("trailing_bytes") for e in report["field_events"]
                         if e["kind"] == "LOG_TRUNCATED"), None)
        ev = dict(detected_format=fmt, log_truncated=True, trailing_bytes=trailing,
                  records_total=summary.get("records_total"))
        if is_internal and data:
            tail_hex = data[-min(len(data), 48):].hex().upper()
            ev["tail_hex"] = tail_hex
            _add_sample(ctx, item, fmt, "LOG_TRUNCATED", f"tail_hex={tail_hex}")
        found.append(_disc("FRAMING_OR_CRC_ANOMALY", "high", "integrity",
                           "The recording ends mid-record (LOG_TRUNCATED): power loss or crash while logging",
                           ev,
                           "Records before the cut were recovered. Check the logger power path and the flush "
                           "policy; keep the partial tail marked DEGRADED.", item, "LOG_TRUNCATED"))
        ctx["reproducer"].append(_snippet(
            "FRAMING_OR_CRC_ANOMALY", "python", "python",
            "from musubi_bench.log_samples import sample_bytes\n"
            f"data = sample_bytes({'ardupilot_bin_tail' if fmt == 'ardupilot_dataflash' else 'px4_ulog_ekf'!r})\n"
            "data = data[:-3]  # synthetic capture whose last record is cut mid-way\n",
            "built-in synthetic capture; no field bytes"))
    grouped = Counter()
    for kind, n in kinds.items():
        if kind in _FRAMING_KINDS:
            grouped[_FRAMING_KINDS[kind]] += n
    if summary.get("crc_corrupted"):
        grouped["CRC_MISMATCH"] = max(grouped["CRC_MISMATCH"], summary["crc_corrupted"])
    for subtype, n in sorted(grouped.items()):
        sev = "medium" if subtype != "SEQUENCE_GAP" else "low"
        ev = dict(detected_format=fmt, occurrences=n, records_total=summary.get("records_total"),
                  crc_verified=summary.get("crc_verified"))
        if is_internal:
            ev["sample_anomalies"] = [
                {k: a.get(k) for k in ("kind", "offset", "timestamp_s", "detail") if a.get(k) is not None}
                for a in report["anomalies"] if _FRAMING_KINDS.get(a.get("kind")) == subtype
            ][:5]
        found.append(_disc("FRAMING_OR_CRC_ANOMALY", sev, "integrity",
                           f"{n} record(s) with {subtype.lower().replace('_', ' ')}",
                           ev,
                           "Check cabling, baud rate and logger buffering; corrupted records were not used.",
                           item, subtype))
        if subtype == "CRC_MISMATCH" and fmt.startswith("mavlink"):
            frames = (_mavlink_frame(0, bytes(9), 0, v2=False, extra=MESSAGES[0][2])
                      + _mavlink_frame(0, bytes(9), 1, v2=False, extra=MESSAGES[0][2], corrupt=True))
            ctx["reproducer"].append(_snippet("FRAMING_OR_CRC_ANOMALY", "mavlink_raw", "hex", frames.hex().upper(),
                                              "HEARTBEAT with zero payload, second frame CRC flipped"))
    clock = Counter()
    clock["CLOCK_RESET"] = max(summary.get("clock_resets") or 0, events.get("CLOCK_RESET", 0))
    clock["TIMESTAMP_JUMP"] = kinds.get("CLOCK_JUMP", 0)
    clock["MULTI_SECOND_GAP"] = sum(kinds.get(k, 0) for k in _GAP_KINDS)
    for subtype, n in clock.items():
        if not n:
            continue
        sev = "medium" if subtype != "TIMESTAMP_JUMP" else "high"
        ev = dict(detected_format=fmt, occurrences=n, clock_basis=summary.get("clock_basis"),
                  duration_s=_r3(summary.get("duration_s")))
        if is_internal:
            ev["sample_anomalies"] = [
                {k: a.get(k) for k in ("kind", "offset", "timestamp_s", "detail") if a.get(k) is not None}
                for a in report["anomalies"]
                if (subtype == "TIMESTAMP_JUMP" and a.get("kind") == "CLOCK_JUMP")
                or (subtype == "MULTI_SECOND_GAP" and a.get("kind") in _GAP_KINDS)
            ][:5]
        found.append(_disc("CLOCK_PATHOLOGY", sev, "timing",
                           f"{n} {subtype.lower().replace('_', ' ')} event(s) in the {fmt} time base",
                           ev,
                           "Check for reboots, clock corrections or link silence at these points; the reader "
                           "rebased the timeline to stay monotonic.", item,
                           "BOOT_CLOCK_RESET" if subtype == "CLOCK_RESET" else subtype))
    if any(clock.values()) and fmt == "px4_ulog":
        ctx["reproducer"].append(_snippet("CLOCK_PATHOLOGY", "python", "python",
                                          "from musubi_bench.log_samples import sample_bytes\n"
                                          "data = sample_bytes('px4_ulog_ekf')  # synthetic ULog with a backwards stamp\n",
                                          "built-in synthetic capture; no field bytes"))
    if summary.get("nonfinite_values_dropped"):
        found.append(_disc("NON_FINITE_NUMERIC", "medium", "numeric_quality",
                           f"{summary['nonfinite_values_dropped']} decoded value(s) were NaN or infinite",
                           dict(detected_format=fmt, nonfinite_values=summary["nonfinite_values_dropped"],
                                fields="not attributed by the binary log reader"),
                           "Check the sensor driver and log writer; non-finite values were dropped, not used.",
                           item, "NON_FINITE_VALUES"))
    if fmt.startswith("mavlink"):
        unknown = _mavlink_unknown(data, fmt == "mavlink_tlog", keep_samples=is_internal)
        if unknown:
            listed = sorted(unknown.items(), key=lambda kv: (-kv[1]["count"], kv[0]))[:MAX_LISTED]
            if is_internal:
                for k, v in listed[:6]:
                    if "sample_frame_hex" in v:
                        _add_sample(ctx, item, fmt, f"MAVLINK_MSGID_{k}", v["sample_frame_hex"])
            found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
                               f"{len(unknown)} MAVLink message ID(s) are not in the bundled dialect table",
                               dict(detected_format=fmt, unknown_ids=[dict(msgid=k, **v) for k, v in listed],
                                    unknown_id_count=len(unknown)),
                               "Add the dialect XML (or a custom message definition) for these IDs to the "
                               "MAVLink table, with CRC extra, so the frames can be verified and decoded.",
                               item, "MAVLINK_MSGID"))
            chosen = [(k, v) for k, v in listed[:4] for _ in range(2)]
            frames = b"".join(_mavlink_frame(k, _dummy_bytes(max(1, v["payload_len_max"])), seq)
                              for seq, (k, v) in enumerate(chosen))
            ctx["reproducer"].append(_snippet("UNKNOWN_MESSAGE_OR_FRAME_ID", "mavlink_raw", "hex",
                                              frames.hex().upper(),
                                              "MAVLink v2 frames with the same message IDs and payload lengths; "
                                              "dummy payload bytes, CRC extra 0"))
    for kind, n in sorted(events.items()):
        if kind in _PHYSICAL_EVENTS:
            found.append(_disc("PHYSICAL_OR_DRC_FINDING", _PHYSICAL_EVENTS[kind], "physical_configuration",
                               f"{n} {kind.lower().replace('_', ' ')} episode(s) observed in the log",
                               dict(detected_format=fmt, finding=kind, episodes=n),
                               _PHYSICAL_ACTIONS[kind], item, kind))
    if report.get("extracted_params"):
        ctx["params"].update(report["extracted_params"])
    vote = "subsurface" if fmt == "netcdf_ocean" else "air"
    ctx["votes"][vote] = ctx["votes"].get(vote, 0) + 1
    ctx["stats"].append(dict(input_item=item, detected_format=fmt, records_total=summary.get("records_total"),
                             anomalies_total=summary.get("anomalies_total"),
                             extracted_param_count=report.get("extracted_param_count", 0)))


# ------------------------------------------------------------------------------------------ CAN reader

@lru_cache(maxsize=1)
def _can_databases():
    return tuple((p["name"], p["domain"], binary_bus.prepare_can_database(p))
                 for p in binary_bus.load_builtin_binary_profiles() if p["bus"] in binary_bus.CAN_BUSES)


@lru_cache(maxsize=1)
def _stream_profiles():
    return tuple(p for p in binary_bus.load_builtin_binary_profiles() if p["bus"] not in binary_bus.CAN_BUSES)


def _analyze_can(data, fmt, item, ctx):
    is_internal = ctx["is_internal"]
    raw_lines = _as_text(data).splitlines() if fmt == "candump" and _as_text(data) is not None else []
    dbs = _can_databases()
    unknown, mapped_votes, quarantined = {}, Counter(), 0
    malformed = Counter()
    times, kinds = [], Counter()
    for record in binary_bus.iter_candump_frames(data):
        kinds[record["kind"]] += 1
        line_no = record.get("line", 0)
        raw_line = raw_lines[line_no - 1] if 1 <= line_no <= len(raw_lines) else None
        if record["kind"] == "malformed":
            malformed[record["reason"]] += 1
            if is_internal:
                _add_sample(ctx, item, fmt, f"MALFORMED_{record['reason'].upper()}",
                            raw_line or f"record={line_no} reason={record['reason']}")
            continue
        if record["kind"] != "data":
            continue
        times.append(record["timestamp_s"])
        hit = None
        for name, domain, db in dbs:
            result = binary_bus.decode_prepared_can_frame(db, record["can_id"], record["payload"],
                                                          extended=record["extended"])
            if result["status"] == "QUARANTINED":
                quarantined += 1
                hit = (name, domain)
                break
            if result["status"] != "UNKNOWN":
                hit = (name, domain)
                break
        if hit is not None:
            mapped_votes[hit[1]] += 1
            continue
        ext = record["extended"]
        key = f"0x{record['can_id']:08X}" if ext else f"0x{record['can_id']:03X}"
        entry = unknown.get(key)
        if entry is None:
            entry = unknown[key] = dict(can_id=key, extended=ext, pgn=binary_bus.j1939_pgn(record["can_id"]) if ext else None,
                                        count=0, dlc_max=0)
            if is_internal:
                entry["sample_payload_hex"] = record["payload"].hex().upper()
                _add_sample(ctx, item, fmt, f"UNMAPPED_CAN_{key}",
                            raw_line or binary_bus.candump_line(
                                record["can_id"], record["payload"],
                                timestamp_s=record["timestamp_s"] or 0.0, extended=ext))
        entry["count"] += 1
        entry["dlc_max"] = max(entry["dlc_max"], len(record["payload"]))
    found = ctx["discoveries"]
    lines = []
    if unknown:
        listed = sorted(unknown.values(), key=lambda e: (-e["count"], e["can_id"]))[:MAX_LISTED]
        pgns = sorted({e["pgn"] for e in unknown.values() if e["pgn"] is not None})
        found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
                           f"{len(unknown)} CAN identifier(s) match no built-in J1939 / NMEA 2000 / DroneCAN profile",
                           dict(detected_format=fmt, unknown_ids=listed, unknown_id_count=len(unknown),
                                unknown_pgns=pgns[:MAX_LISTED], frames_unmapped=sum(e["count"] for e in unknown.values())),
                           "Provide a .dbc (or J1939 / DroneCAN definition) for these identifiers and run "
                           "binary_synthesizer.synthesize_binary_profile(dbc_text=...) to draft and self-test a profile.",
                           item, "CAN_ARBITRATION_ID"))
        stamp = 1700000000.0
        for entry in listed[:8]:
            ident = int(entry["can_id"], 16)
            for _ in range(2):
                lines.append(binary_bus.candump_line(ident, _dummy_bytes(entry["dlc_max"]), timestamp_s=stamp,
                                                     extended=entry["extended"]))
                stamp += 0.1
    if malformed:
        found.append(_disc("FRAMING_OR_CRC_ANOMALY", "medium", "integrity",
                           f"{sum(malformed.values())} malformed CAN record(s)",
                           dict(detected_format=fmt, malformed_by_reason=dict(sorted(malformed.items())),
                                records_seen=sum(kinds.values())),
                           "Check the capture tool and line endings; malformed records were skipped.", item,
                           "MALFORMED_LINES"))
        lines.append("can0 123#ABC")
    clock_found, clock_stats = _clock_findings(times, item, "candump timestamp", unit_note="s", is_internal=is_internal)
    found.extend(clock_found)
    if clock_found:
        lines.extend(["(1700000001.000000) can0 123#1020", "(1700000000.500000) can0 123#1020",
                      "(1700000004.000000) can0 123#1020"])
    if lines:
        ctx["reproducer"].append(_snippet("UNKNOWN_MESSAGE_OR_FRAME_ID" if unknown else
                                          ("FRAMING_OR_CRC_ANOMALY" if malformed else "CLOCK_PATHOLOGY"),
                                          "candump", "text", "\n".join(lines) + "\n",
                                          "candump -L layout; identifiers and DLCs as observed, dummy payloads"))
    for domain, n in mapped_votes.items():
        ctx["votes"][domain] = ctx["votes"].get(domain, 0) + n
    ctx["stats"].append(dict(input_item=item, detected_format=fmt, records=dict(sorted(kinds.items())),
                             mapped_frames=sum(mapped_votes.values()), command_frames_quarantined=quarantined,
                             clock=clock_stats))


# ----------------------------------------------------------------------------------------- NMEA reader

def _nmea_seconds(field):
    m = re.fullmatch(r"(\d{2})(\d{2})(\d{2}(?:\.\d+)?)", field or "")
    if not m:
        return None
    return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))


def _nmea_checksum(body):
    value = 0
    for ch in body.encode("ascii"):
        value ^= ch
    return f"{value:02X}"


def _analyze_nmea(text, item, ctx):
    is_internal = ctx["is_internal"]
    unknown_sentences, unknown_talkers, proprietary, proprietary_tags = Counter(), Counter(), Counter(), Counter()
    field_counts = {}
    framing, nonfinite = Counter(), Counter()
    times, seen, day_offset, last = [], Counter(), 0.0, None
    for number, line in enumerate(text.splitlines(), 1):
        if number > MAX_LINES:
            break
        line = line.strip()
        if not line:
            continue
        if not line.startswith(("$", "!")):
            framing["non_sentence_line"] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", "NON_SENTENCE_LINE", line)
            continue
        body, sep, cs = line.rpartition("*")
        if not sep:
            body = line
            framing["missing_checksum"] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", "MISSING_CHECKSUM", line)
        elif not re.fullmatch(r"[0-9A-Fa-f]{2}", cs) or _nmea_checksum(body[1:]) != cs.upper():
            framing["checksum_mismatch"] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", "CHECKSUM_MISMATCH", line)
            continue
        fields = body[1:].split(",")
        tag = fields[0]
        seen[tag] += 1
        if tag.startswith("P"):
            proprietary[len(fields) - 1] += 1
            proprietary_tags[tag] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", f"PROPRIETARY_{tag}", line)
            continue
        if not re.fullmatch(r"[A-Z0-9]{5}", tag):
            framing["malformed_address"] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", "MALFORMED_ADDRESS", line)
            continue
        talker, kind = tag[:2], tag[2:]
        for idx, value in enumerate(fields[1:], 1):
            if value.strip().lower() in ("nan", "inf", "-inf", "+inf", "infinity", "-infinity"):
                nonfinite[f"{kind}.f{idx}"] += 1
                if is_internal:
                    _add_sample(ctx, item, "nmea0183", f"NON_FINITE_{kind}", line)
        if talker not in KNOWN_TALKERS:
            unknown_talkers[talker] += 1
            if is_internal:
                _add_sample(ctx, item, "nmea0183", f"UNKNOWN_TALKER_{talker}", line)
        if kind not in KNOWN_SENTENCES:
            unknown_sentences[(talker, kind)] += 1
            field_counts[(talker, kind)] = max(field_counts.get((talker, kind), 0), len(fields) - 1)
            if is_internal:
                _add_sample(ctx, item, "nmea0183", f"UNKNOWN_SENTENCE_{talker}{kind}", line)
            continue
        if line.startswith("$") and sep:
            try:
                parse_nmea_sentence(line)
            except Refusal as refusal:
                reason = str(refusal)
                if reason not in ("no_fix", "void_fix", "missing_measurements", "unsupported_sentence"):
                    framing[f"refused_{reason}"] += 1
                    if is_internal:
                        _add_sample(ctx, item, "nmea0183", f"REFUSED_{reason.upper()}", line)
        if kind in TIME_SENTENCES and len(fields) > 1:
            t = _nmea_seconds(fields[1])
            if t is not None:
                if last is not None and t + day_offset < last and last - day_offset > 86000 and t < 400:
                    day_offset += 86400.0
                if is_internal and last is not None and (t + day_offset < last or t + day_offset - last > GAP_S):
                    _add_sample(ctx, item, "nmea0183", "CLOCK_ANOMALY", line)
                times.append(t + day_offset)
                last = t + day_offset
    found = ctx["discoveries"]
    snippets = []
    if unknown_sentences or proprietary:
        listed = [dict(talker=t, sentence=k, count=n, field_count=field_counts[(t, k)])
                  for (t, k), n in sorted(unknown_sentences.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_LISTED]]
        prop_codes = sorted(proprietary_tags)[:MAX_LISTED] if is_internal else "withheld"
        found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
                           f"{len(unknown_sentences)} NMEA sentence type(s) and {sum(proprietary.values())} "
                           "proprietary sentence(s) have no Musubi decoder",
                           dict(detected_format="nmea0183", unknown_sentences=listed,
                                proprietary_sentences=sum(proprietary.values()),
                                proprietary_field_counts=sorted(proprietary)[:MAX_LISTED],
                                proprietary_manufacturer_codes=prop_codes),
                           "Describe these sentences (field order, units, validity flags) so a parser can be "
                           "added to the NMEA bridge, or draft a profile from a saved sample.",
                           item, "NMEA_SENTENCE"))
        for entry in listed[:6]:
            body = f"{entry['talker']}{entry['sentence']}," + ",".join(["12.5"] + [""] * max(0, entry["field_count"] - 1))
            snippets.append(f"${body}*{_nmea_checksum(body)}")
        for count in sorted(proprietary)[:2]:
            body = "PXYZ0," + ",".join(["12.5"] + [""] * max(0, count - 1))
            snippets.append(f"${body}*{_nmea_checksum(body)}")
    if unknown_talkers:
        found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "low", "parser_coverage",
                           f"{len(unknown_talkers)} unrecognized NMEA talker ID(s)",
                           dict(detected_format="nmea0183",
                                unknown_talkers=[dict(talker=t, count=n) for t, n in unknown_talkers.most_common(MAX_LISTED)]),
                           "Confirm which device emits these talker IDs and whether they are vendor-specific.",
                           item, "NMEA_TALKER"))
    if framing:
        found.append(_disc("FRAMING_OR_CRC_ANOMALY", "medium", "integrity",
                           f"{sum(framing.values())} NMEA line(s) failed framing, checksum or field checks",
                           dict(detected_format="nmea0183", by_reason=dict(sorted(framing.items())),
                                sentences_seen=sum(seen.values())),
                           "Check the serial settings, the recorder and the talker's output; failed lines were "
                           "not decoded.", item, "CHECKSUM_OR_MALFORMED"))
        body = "GPHDT,12.5,T"
        snippets.append(f"${body}*00" if _nmea_checksum(body) != "00" else f"${body}*01")
    if nonfinite:
        found.append(_disc("NON_FINITE_NUMERIC", "medium", "numeric_quality",
                           f"{sum(nonfinite.values())} NaN / infinity value(s) in NMEA fields",
                           dict(detected_format="nmea0183", by_field=dict(nonfinite.most_common(MAX_LISTED))),
                           "The talker emits non-numeric placeholders; map them to an explicit missing value.",
                           item, "NON_FINITE_VALUES"))
    clock_found, clock_stats = _clock_findings(times, item, "NMEA UTC time of day", unit_note="s of day",
                                               is_internal=is_internal)
    found.extend(clock_found)
    if clock_found:
        for stamp in ("120001.00", "120000.00", "120004.00"):
            body = f"GPGST,{stamp},12.5,1.0,1.0,0.0,1.0,1.0,1.0"
            snippets.append(f"${body}*{_nmea_checksum(body)}")
    if snippets:
        code = ("UNKNOWN_MESSAGE_OR_FRAME_ID" if unknown_sentences or proprietary
                else "FRAMING_OR_CRC_ANOMALY" if framing else "CLOCK_PATHOLOGY")
        ctx["reproducer"].append(_snippet(code, "nmea0183",
                                          "text", "\n".join(snippets) + "\n",
                                          "sentence addresses and field counts as observed; dummy values"))
    kinds = Counter(tag[2:] for tag in seen if len(tag) == 5)
    if kinds.keys() & {"DBT", "DPT", "MTW", "VHW", "HDT", "MWV", "MDA"}:
        ctx["votes"]["surface"] = ctx["votes"].get("surface", 0) + 1
    ctx["stats"].append(dict(input_item=item, detected_format="nmea0183", sentences=sum(seen.values()),
                             clock=clock_stats))


# ---------------------------------------------------------------------------------- record-style readers

def _flatten(obj, prefix="", depth=0, out=None):
    out = {} if out is None else out
    for key, value in obj.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict) and depth < 3:
            _flatten(value, name, depth + 1, out)
        else:
            out[name] = value
    return out


_NUMBER = re.compile(r"\s*[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?\s*")
_NONFINITE_TEXT = ("nan", "+nan", "-nan", "inf", "+inf", "-inf", "infinity", "+infinity", "-infinity")


def _classify(value):
    """(type name, numeric value or None, non-finite?) for a JSON value or a text cell."""
    if value is None:
        return "null", None, False
    if isinstance(value, bool):
        return "bool", None, False
    if isinstance(value, int):
        return "int", float(value), False
    if isinstance(value, float):
        if not math.isfinite(value):
            return "float", None, True
        return "float", value, False
    if isinstance(value, dict):
        return "object", None, False
    if isinstance(value, list):
        return "array", None, False
    text = str(value).strip()
    if text == "":
        return "null", None, False
    if text.lower() in _NONFINITE_TEXT:
        return "float", None, True
    if _NUMBER.fullmatch(text):
        number = float(text)
        if not math.isfinite(number):
            return "float", None, True
        return ("int" if re.fullmatch(r"[+-]?\d+", text) else "float"), number, False
    if text.lower() in ("true", "false"):
        return "bool", None, False
    return "string", None, False


def _clock_seconds(key, value):
    lowered = key.lower().rsplit(".", 1)[-1]
    kind, number, _ = _classify(value)
    for unit, names in CLOCK_NAMES.items():
        if lowered in names and number is not None:
            return number * dict(us=1e-6, ms=1e-3, s=1.0)[unit]
    if lowered in ISO_NAMES and kind == "string":
        text = str(value).strip().replace("Z", "+00:00")
        try:
            moment = datetime.fromisoformat(text)
        except ValueError:
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    return None


def _sample_scalar(key, value, counts):
    if _is_secret_key_name(key):
        counts["token"] = counts.get("token", 0) + 1
        return "<REDACTED_TOKEN>"
    if isinstance(value, float):
        return str(value) if not math.isfinite(value) else round(value, 6)
    if isinstance(value, (int, bool)) or value is None:
        return value
    return mask_credentials(str(value), counts=counts)[:160]


def _analyze_records(rows, malformed, fmt, item, ctx, header=None):
    is_internal = ctx["is_internal"]
    counts = ctx["sanitizer_counts"]
    stats = {}
    clock_key, times = None, []
    order = list(header or [])
    for row in rows:
        for key, value in row.items():
            if key not in stats:
                stats[key] = dict(types=Counter(), lo=None, hi=None, count=0, nonfinite=0, samples=[])
                if header is None:
                    order.append(key)
            entry = stats[key]
            kind, number, bad = _classify(value)
            entry["types"][kind] += 1
            entry["count"] += 1
            if bad:
                entry["nonfinite"] += 1
            if number is not None:
                entry["lo"] = number if entry["lo"] is None else min(entry["lo"], number)
                entry["hi"] = number if entry["hi"] is None else max(entry["hi"], number)
            if is_internal and value is not None and value != "" and len(entry["samples"]) < 3:
                rendered = _sample_scalar(key, value, counts)
                if rendered not in entry["samples"]:
                    entry["samples"].append(rendered)
        if clock_key is None:
            for key in order:
                if _clock_seconds(key, row.get(key)) is not None:
                    clock_key = key
                    break
        if clock_key is not None:
            times.append(_clock_seconds(clock_key, row.get(clock_key)))
    name_fn = _internal_name if is_internal else _safe_name
    names = {key: name_fn(key, i + 1, counts) for i, key in enumerate(order)}
    unmapped = [key for key in order if not _known_key(key)]
    found = ctx["discoveries"]
    if unmapped:
        listed = []
        for key in unmapped[:MAX_LISTED]:
            entry = stats[key]
            types = [t for t in entry["types"] if t != "null"] or ["null"]
            inferred = types[0] if len(types) == 1 else ("float" if set(types) <= {"int", "float"} else "mixed")
            secret_col = _is_secret_key_name(key)
            info = dict(name=names[key], inferred_type=inferred, occurrences=entry["count"],
                        magnitude_min=None if (entry["lo"] is None or secret_col) else _magnitude(entry["lo"]),
                        magnitude_max=None if (entry["hi"] is None or secret_col) else _magnitude(entry["hi"]))
            if is_internal:
                info["min_value"] = None if (entry["lo"] is None or secret_col) else round(entry["lo"], 6)
                info["max_value"] = None if (entry["hi"] is None or secret_col) else round(entry["hi"], 6)
                info["sample_values"] = list(entry["samples"])
            listed.append(info)
        found.append(_disc("UNMAPPED_VENDOR_FIELDS", "medium", "schema_coverage",
                           f"{len(unmapped)} of {len(order)} field(s) have no known meaning or unit "
                           "(kept as UnknownPreserved)",
                           dict(detected_format=fmt, unmapped_count=len(unmapped), mapped_count=len(order) - len(unmapped),
                                fields=listed, preservation="UnknownPreserved", values_included=is_internal),
                           "Confirm each field's meaning and unit (rename with an explicit unit token such as "
                           "_m, _degc, _pa) or draft a profile with musubi_bridges.synthesizer.synthesize_profile.",
                           item, "VENDOR_KEYS"))
    nonfinite = {names[k]: v["nonfinite"] for k, v in stats.items() if v["nonfinite"]}
    if nonfinite:
        found.append(_disc("NON_FINITE_NUMERIC", "medium", "numeric_quality",
                           f"{sum(nonfinite.values())} NaN / infinity value(s) across {len(nonfinite)} field(s)",
                           dict(detected_format=fmt, by_field=dict(sorted(nonfinite.items())[:MAX_LISTED])),
                           "Map non-finite values to an explicit missing marker (DEGRADED / INVALID) at the source.",
                           item, "NON_FINITE_VALUES"))
    if malformed:
        found.append(_disc("FRAMING_OR_CRC_ANOMALY", "medium", "integrity",
                           f"{sum(malformed.values())} malformed line(s)",
                           dict(detected_format=fmt, by_reason=dict(sorted(malformed.items())), rows_parsed=len(rows)),
                           "Check the writer for interleaved output, partial writes or delimiter changes.",
                           item, "MALFORMED_LINES"))
    clock_found, clock_stats = [], {}
    if clock_key is not None:
        clock_found, clock_stats = _clock_findings(times, item, names[clock_key], unit_note="s",
                                                   is_internal=is_internal)
        found.extend(clock_found)
    _domain_votes_from_names(order, ctx["votes"])
    # Synthetic reproducer in the same layout, with dummy values only.
    shown = [k for k in order if k in unmapped or k in nonfinite or k == clock_key][:16]
    if unmapped or nonfinite or clock_found or malformed:
        clock_name = names[clock_key] if clock_key is not None else "time_ms"
        stamps = (2000, 1000, 6000) if clock_found else (1000, 2000)
        rows_out = []
        for n, stamp in enumerate(stamps):
            row = {clock_name: stamp if clock_key is None or not clock_key.lower().endswith(("_s", "epoch", "unix_time"))
                   else stamp / 1000}
            for i, key in enumerate(shown):
                if key == clock_key:
                    continue
                entry = stats[key]
                if entry["nonfinite"] and n == 0:
                    row[names[key]] = "NaN"
                    continue
                if _is_secret_key_name(key):
                    row[names[key]] = "<REDACTED_TOKEN>"
                    continue
                types = [t for t in entry["types"] if t != "null"]
                kind = types[0] if types else "float"
                row[names[key]] = {"int": 0x1020 + i, "float": 12.5 + i, "bool": True, "string": "dummy",
                                   "array": [], "object": {}}.get(kind, 12.5)
            rows_out.append(row)
        if fmt == "ndjson":
            content = "\n".join(json.dumps(r, separators=(",", ":")).replace('"NaN"', "NaN") for r in rows_out)
        elif fmt in ("csv", "tsv"):
            delim = "\t" if fmt == "tsv" else ","
            cols = list(rows_out[0])
            content = delim.join(cols) + "\n" + "\n".join(
                delim.join(str(r.get(c, "")).replace("True", "true") for c in cols) for r in rows_out)
        else:
            content = "\n".join(" ".join(f"{k}={str(v).replace('True', 'true')}" for k, v in r.items()) for r in rows_out)
        if malformed:
            content += "\n" + ("{\"truncated\": " if fmt == "ndjson" else "12.5" + ("\t" if fmt == "tsv" else ",") * 9)
        code = ("UNMAPPED_VENDOR_FIELDS" if unmapped else "NON_FINITE_NUMERIC" if nonfinite
                else "CLOCK_PATHOLOGY" if clock_found else "FRAMING_OR_CRC_ANOMALY")
        ctx["reproducer"].append(_snippet(code, fmt, "text", content + "\n",
                                          "field names as observed (sanitized); dummy values only"))
    ctx["stats"].append(dict(input_item=item, detected_format=fmt, rows=len(rows), fields=len(order),
                             clock=clock_stats))


@lru_cache(maxsize=1)
def _known_sidecar_registry():
    pairs = {(ns, sem) for ns, sems in _BUILTIN_SIDECAR_SEMANTICS.items() for sem in sems}
    reg_path = Path(__file__).resolve().parents[2] / "crates/field-contracts/data/uxv-field-registry-v1.json"
    if not reg_path.is_file():
        return frozenset(pairs)
    try:
        doc = json.loads(reg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return frozenset(pairs)
    for entry in doc.get("entries", []) if isinstance(doc, dict) else []:
        key = entry.get("key") if isinstance(entry, dict) else None
        if isinstance(key, dict) and isinstance(key.get("namespace"), str) and isinstance(key.get("semantic_id"), str):
            pairs.add((key["namespace"], key["semantic_id"]))
    return frozenset(pairs)


def _vote_sidecar_namespace(namespace, votes):
    lowered = str(namespace).strip().lower()
    head = lowered.split(".", 1)[0]
    if head in ("air", "ground", "surface", "subsurface"):
        votes[head] = votes.get(head, 0) + 1


def _is_vendor_sidecar_token(namespace, semantic_id, known_pairs):
    ns_low = str(namespace).strip().lower()
    sem_low = str(semantic_id).strip().lower()
    if any(seg.startswith(("x_", "x-", "vendor")) for seg in ns_low.split(".") if seg):
        return True
    if sem_low.startswith(("x_", "x-", "vendor_", "vendor.")):
        return True
    return (str(namespace), str(semantic_id)) not in known_pairs


def _classify_episode_label(label, taxonomy_ns):
    low = str(label).strip().lower()
    ns_low = str(taxonomy_ns).strip().lower()
    if any(tok in low for tok in ("non_finite", "nonfinite", "infinity")) or low.startswith("nan_") or low.endswith("_nan"):
        return ("NON_FINITE_NUMERIC", "medium", "numeric_quality",
                "Map non-finite values to an explicit missing marker (DEGRADED / INVALID) at the producer.")
    if any(tok in low for tok in ("crc", "checksum", "truncat", "malformed", "framing", "collision",
                                  "ambiguous_transponder", "count_mismatch", "corrupt", "quarantine",
                                  "sequence_gap")):
        sev = "high" if any(tok in low for tok in ("crc", "truncat", "collision", "corrupt")) else "medium"
        return ("FRAMING_OR_CRC_ANOMALY", sev, "integrity",
                "Check channel framing, transponder slot bindings and integrity checks; never merge collided "
                "or corrupted streams.")
    if any(tok in low for tok in ("timestamp", "clock", "skew", "backwards", "gap", "blackout", "dropout",
                                  "silence", "late_")):
        sev = "high" if any(tok in low for tok in ("backwards", "skew", "jump", "untrusted")) else "medium"
        return ("CLOCK_PATHOLOGY", sev, "timing",
                "Inspect the producer clock basis, monotonic ordering and link or acoustic gap windows.")
    if any(tok in low for tok in ("compass", "vibration", "snag", "occlusion", "keepout", "keep_out", "drc_",
                                  "interference", "tether", "clip")):
        sev = "high" if any(tok in low for tok in ("confirmed", "clip", "interference")) else "medium"
        return ("PHYSICAL_OR_DRC_FINDING", sev, "physical_configuration",
                "Inspect physical sensor mounting, tether clearance and DRC rules in Studio.")
    if (low.startswith(("x_", "x-", "vendor_", "vendor."))
            or any(seg.startswith(("x_", "x-", "vendor")) for seg in ns_low.split(".") if seg)):
        return ("UNMAPPED_VENDOR_FIELDS", "medium", "schema_coverage",
                "Register the vendor episode label and taxonomy namespace in a field-contracts overlay.")
    return ("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
            "Document the episode label in the taxonomy registry or map the underlying frame identifier.")


def _synth_sidecar_ident(candidate, fallback):
    text = str(candidate)
    if text.startswith("<REDACTED") or not re.fullmatch(r"[A-Za-z0-9_.\-:]{1,48}", text):
        return fallback
    return text


def _synth_obs_line(namespace, semantic_id, *, status="good", flags=None, nonfinite=False):
    rec = dict(
        schema_version="1",
        namespace=_synth_sidecar_ident(namespace, "subsurface.uuv"),
        semantic_id=_synth_sidecar_ident(semantic_id, "usbl_slant_range_m"),
        semantic_version="1.0.0",
        event_time_ns=1_000_000_000,
        clock_basis="host_received",
        source=dict(source_id="synth_source", sensor_location="synth_mount"),
        observation_kind="raw",
        value_kind="f64",
        value=dict(type="f64", value="NaN" if nonfinite else 12.5),
        missing=None,
        unit="m",
        resolution=None,
        valid_range=None,
        quality=dict(status=status, score=None, flags=list(flags or [])),
        raw_artifacts=[dict(digest="sha256:" + "0" * 64, media_type="application/x-ndjson", role="raw_input")],
        transformer=None,
    )
    dumped = json.dumps(dict(record_type="observation_extension", record=rec), separators=(",", ":"))
    return dumped.replace('"NaN"', "NaN") if nonfinite else dumped


def _synth_episode_line(taxonomy_ns, label):
    rec = dict(
        schema_version="1",
        episode_id="episode_synth_1",
        window_start_ns=1_000_000_000,
        window_end_ns=2_000_000_000,
        taxonomy_namespace=_synth_sidecar_ident(taxonomy_ns, "subsurface.uuv"),
        taxonomy_version="1.0.0",
        label=_synth_sidecar_ident(label, "acoustic_blackout"),
        annotation_kind="observation",
        certainty="suspected",
        label_source=dict(kind="deterministic_injection"),
        annotator_id="synth_fixture",
        evidence=[],
    )
    return json.dumps(dict(record_type="episode_annotation", record=rec), separators=(",", ":"))


def _analyze_sidecar_ndjson(obs_rows, ep_rows, other_types, malformed, item, ctx, *, emit_stats=True):
    is_internal = ctx["is_internal"]
    counts = ctx["sanitizer_counts"]
    name_fn = _internal_name if is_internal else _safe_name
    known_pairs = _known_sidecar_registry()
    found = ctx["discoveries"]
    repro_by_code = {}

    # 1. EpisodeAnnotationV1 findings
    ep_groups = {}
    for idx, rec in enumerate(ep_rows, 1):
        raw_ns = str(rec.get("taxonomy_namespace") or "unknown")
        raw_label = str(rec.get("label") or "unknown_episode")
        _vote_sidecar_namespace(raw_ns, ctx["votes"])
        _domain_votes_from_names([raw_ns, raw_label], ctx["votes"])
        code, sev, category, action = _classify_episode_label(raw_label, raw_ns)
        safe_label = name_fn(raw_label, idx, counts)
        safe_ns = name_fn(raw_ns, idx + 1000, counts)
        slug = re.sub(r"[^A-Z0-9]+", "_", safe_label.upper()).strip("_")[:40] or "UNKNOWN"
        subtype = f"EPISODE_{slug}"
        group = ep_groups.setdefault((code, subtype), dict(
            code=code, subtype=subtype, severity=sev, category=category, action=action,
            label=safe_label, taxonomy_namespace=safe_ns, count=0,
            certainties=Counter(), annotation_kinds=Counter(), samples=[],
        ))
        if SEVERITY_RANK[sev] < SEVERITY_RANK[group["severity"]]:
            group["severity"] = sev
        group["count"] += 1
        cert = str(rec.get("certainty") or "unknown")
        akind = str(rec.get("annotation_kind") or "observation")
        group["certainties"][name_fn(cert, idx + 2000, counts)] += 1
        group["annotation_kinds"][name_fn(akind, idx + 3000, counts)] += 1
        if is_internal and len(group["samples"]) < 5:
            start_ns = rec.get("window_start_ns")
            end_ns = rec.get("window_end_ns")
            group["samples"].append(dict(
                episode_id=mask_credentials(str(rec.get("episode_id", "")), counts=counts)[:80],
                window_start_ns=start_ns if isinstance(start_ns, int) else None,
                window_end_ns=end_ns if isinstance(end_ns, int) else None,
                certainty=mask_credentials(cert, counts=counts)[:32],
                annotation_kind=mask_credentials(akind, counts=counts)[:32],
            ))
        fallback_label = {
            "CLOCK_PATHOLOGY": "acoustic_blackout",
            "FRAMING_OR_CRC_ANOMALY": "transponder_slot_collision",
            "PHYSICAL_OR_DRC_FINDING": "vibration_clipping",
            "UNMAPPED_VENDOR_FIELDS": "x_vendor_episode",
            "NON_FINITE_NUMERIC": "non_finite_episode",
            "UNKNOWN_MESSAGE_OR_FRAME_ID": "unrecognized_frame_episode",
        }[code]
        repro_by_code.setdefault(code, _synth_episode_line(
            safe_ns, safe_label if not safe_label.startswith("<REDACTED") else fallback_label))

    for (_, _), g in sorted(ep_groups.items()):
        ev = dict(
            detected_format="ndjson",
            sidecar_record_type="episode_annotation",
            label=g["label"],
            taxonomy_namespace=g["taxonomy_namespace"],
            occurrences=g["count"],
            certainties=dict(sorted(g["certainties"].items())),
            annotation_kinds=dict(sorted(g["annotation_kinds"].items())),
        )
        if is_internal:
            ev["sample_episodes"] = g["samples"]
        found.append(_disc(
            g["code"], g["severity"], g["category"],
            f"{g['count']} sidecar episode annotation(s) flagged '{g['label']}' ({g['taxonomy_namespace']})",
            ev, g["action"], item, g["subtype"],
        ))

    # 2. ObservationExtensionV1 findings
    unmapped = {}
    nonfinite = Counter()
    clock_bad = dict(count=0, statuses=Counter(), flags=Counter(), semantics=Counter(), samples=[])
    phys_bad = dict(count=0, statuses=Counter(), flags=Counter(), semantics=Counter(), samples=[])
    integ_bad = dict(count=0, statuses=Counter(), flags=Counter(), semantics=Counter(), samples=[])

    for idx, rec in enumerate(obs_rows, 1):
        raw_ns = str(rec.get("namespace") or "unknown")
        raw_sem = str(rec.get("semantic_id") or "unknown")
        _vote_sidecar_namespace(raw_ns, ctx["votes"])
        _domain_votes_from_names([raw_ns, raw_sem], ctx["votes"])
        safe_ns = name_fn(raw_ns, idx + 4000, counts)
        safe_sem = name_fn(raw_sem, idx + 5000, counts)
        qualified = f"{safe_ns}/{safe_sem}"
        val_obj = rec.get("value") if isinstance(rec.get("value"), dict) else None
        raw_val = val_obj.get("value") if val_obj is not None else None
        vkind_raw = str(rec.get("value_kind") or (val_obj.get("type") if val_obj else "unknown"))
        vkind = name_fn(vkind_raw, idx + 6000, counts)
        _, num_val, is_bad_num = _classify(raw_val)
        if is_bad_num:
            nonfinite[qualified] += 1
            repro_by_code.setdefault("NON_FINITE_NUMERIC",
                                     _synth_obs_line("subsurface.uuv", "usbl_slant_range_m", nonfinite=True))

        if _is_vendor_sidecar_token(raw_ns, raw_sem, known_pairs):
            secret_sem = _is_secret_key_name(raw_sem) or _is_secret_key_name(raw_ns)
            entry = unmapped.setdefault(qualified, dict(
                namespace=safe_ns, semantic_id=safe_sem, name=qualified, value_kind=vkind,
                count=0, lo=None, hi=None, samples=[], secret=secret_sem,
            ))
            entry["count"] += 1
            if num_val is not None:
                entry["lo"] = num_val if entry["lo"] is None else min(entry["lo"], num_val)
                entry["hi"] = num_val if entry["hi"] is None else max(entry["hi"], num_val)
            if is_internal and raw_val is not None and raw_val != "" and len(entry["samples"]) < 3:
                rendered = "<REDACTED_TOKEN>" if secret_sem else _sample_scalar(raw_sem, raw_val, counts)
                if secret_sem:
                    counts["token"] = counts.get("token", 0) + 1
                if rendered not in entry["samples"]:
                    entry["samples"].append(rendered)
            repro_by_code.setdefault("UNMAPPED_VENDOR_FIELDS", _synth_obs_line(
                safe_ns if not safe_ns.startswith("<REDACTED") else "vendor.sensor",
                safe_sem if not safe_sem.startswith("<REDACTED") else "x_vendor_metric",
            ))

        quality = rec.get("quality") if isinstance(rec.get("quality"), dict) else {}
        q_status = str(quality.get("status") or "").strip().lower()
        raw_flags = quality.get("flags") if isinstance(quality.get("flags"), list) else []
        q_flags = [str(f).strip().lower() for f in raw_flags if isinstance(f, (str, int, float))]
        missing = rec.get("missing") if isinstance(rec.get("missing"), dict) else {}
        m_reason = str(missing.get("reason") or "").strip().lower()
        m_detail = str(missing.get("detail") or "").strip()

        is_clock_flag = ("clock_skew" in q_flags or m_reason == "clock_untrusted"
                         or any(tok in f for f in q_flags for tok in ("clock", "skew", "time")))
        is_gap_missing = any(tok in m_detail.lower() for tok in ("blackout", "gap_ms=", "clock_skew",
                                                                 "timestamps_backwards"))
        is_phys_flag = any(f in ("saturated", "out_of_declared_range", "calibration_unknown") for f in q_flags)

        target_bucket = None
        if q_status in ("bad", "suspect"):
            if is_clock_flag:
                target_bucket = clock_bad
                repro_by_code.setdefault(
                    "CLOCK_PATHOLOGY",
                    _synth_obs_line("subsurface.uuv", "usbl_slant_range_m", status=q_status, flags=["clock_skew"]),
                )
            elif is_phys_flag:
                target_bucket = phys_bad
                repro_by_code.setdefault(
                    "PHYSICAL_OR_DRC_FINDING",
                    _synth_obs_line("subsurface.uuv", "usbl_slant_range_m", status=q_status, flags=["saturated"]),
                )
            else:
                target_bucket = integ_bad
                repro_by_code.setdefault(
                    "FRAMING_OR_CRC_ANOMALY",
                    _synth_obs_line("subsurface.uuv", "usbl_slant_range_m", status=q_status,
                                    flags=["observer_degraded"]),
                )
        elif is_clock_flag or is_gap_missing:
            target_bucket = clock_bad
            repro_by_code.setdefault(
                "CLOCK_PATHOLOGY",
                _synth_obs_line("subsurface.uuv", "usbl_slant_range_m", status="suspect", flags=["clock_skew"]),
            )

        if target_bucket is not None:
            target_bucket["count"] += 1
            target_bucket["statuses"][q_status or "unknown"] += 1
            for fl in q_flags:
                target_bucket["flags"][name_fn(fl, idx + 7000, counts)] += 1
            if m_reason:
                target_bucket["flags"][f"missing:{name_fn(m_reason, idx + 8000, counts)}"] += 1
            target_bucket["semantics"][qualified] += 1
            if is_internal and len(target_bucket["samples"]) < 5:
                src = rec.get("source") if isinstance(rec.get("source"), dict) else {}
                ev_time = rec.get("event_time_ns")
                sample_rec = dict(
                    semantic=qualified,
                    event_time_ns=ev_time if isinstance(ev_time, int) else None,
                    clock_basis=mask_credentials(str(rec.get("clock_basis", "")), counts=counts)[:40],
                    source_id=mask_credentials(str(src.get("source_id", "")), counts=counts)[:80],
                    quality_status=q_status,
                    quality_flags=q_flags[:8],
                )
                if raw_val is not None and not (_is_secret_key_name(raw_sem) or _is_secret_key_name(raw_ns)):
                    sample_rec["value"] = _sample_scalar(raw_sem, raw_val, counts)
                target_bucket["samples"].append(sample_rec)

    if unmapped:
        listed = []
        for key in sorted(unmapped)[:MAX_LISTED]:
            e = unmapped[key]
            secret = e["secret"]
            info = dict(
                name=e["name"], namespace=e["namespace"], semantic_id=e["semantic_id"],
                inferred_type=e["value_kind"], occurrences=e["count"],
                magnitude_min=None if (e["lo"] is None or secret) else _magnitude(e["lo"]),
                magnitude_max=None if (e["hi"] is None or secret) else _magnitude(e["hi"]),
            )
            if is_internal:
                info["min_value"] = None if (e["lo"] is None or secret) else round(e["lo"], 6)
                info["max_value"] = None if (e["hi"] is None or secret) else round(e["hi"], 6)
                info["sample_values"] = list(e["samples"])
            listed.append(info)
        found.append(_disc(
            "UNMAPPED_VENDOR_FIELDS", "medium", "schema_coverage",
            f"{len(unmapped)} sidecar observation semantic(s) are unmapped or in a vendor/x_* namespace",
            dict(detected_format="ndjson", sidecar_record_type="observation_extension",
                 unmapped_count=len(unmapped), fields=listed, preservation="SidecarPreserved",
                 values_included=is_internal),
            "Register the namespace and semantic_id in uxv-field-registry-v1.json (or a client overlay) with an "
            "explicit primitive value_kind and unit.",
            item, "SIDECAR_VENDOR_EXTENSION",
        ))

    if nonfinite:
        found.append(_disc(
            "NON_FINITE_NUMERIC", "medium", "numeric_quality",
            f"{sum(nonfinite.values())} non-finite value(s) in sidecar observation_extension records",
            dict(detected_format="ndjson", sidecar_record_type="observation_extension",
                 by_field=dict(nonfinite.most_common(MAX_LISTED))),
            "Encode missing or saturated readings via ObservationExtensionV1.missing / quality.flags, never NaN/Inf.",
            item, "NON_FINITE_VALUES",
        ))

    for bucket, code, subtype, category, label_desc, action in (
        (clock_bad, "CLOCK_PATHOLOGY", "SIDECAR_CLOCK_SKEW", "timing",
         "clock skew or timing/blackout degradation",
         "Verify clock synchronization, acoustic travel-time compensation and clock_basis tagging at the bridge."),
        (phys_bad, "PHYSICAL_OR_DRC_FINDING", "SIDECAR_SENSOR_QUALITY", "physical_configuration",
         "sensor saturation, range violation or unknown calibration",
         "Check sensor calibration, physical mounting range limits and sound-speed / barometric reference basis."),
        (integ_bad, "FRAMING_OR_CRC_ANOMALY", "SIDECAR_QUALITY_DEGRADED", "integrity",
         "bad or suspect observation quality",
         "Inspect upstream sensor health, observer degradation flags and transport framing."),
    ):
        if not bucket["count"]:
            continue
        sev = "high" if bucket["statuses"].get("bad", 0) > 0 else "medium"
        ev = dict(
            detected_format="ndjson",
            sidecar_record_type="observation_extension",
            occurrences=bucket["count"],
            quality_statuses=dict(sorted(bucket["statuses"].items())),
            quality_flags=dict(bucket["flags"].most_common(MAX_LISTED)),
            affected_semantics=dict(bucket["semantics"].most_common(MAX_LISTED)),
        )
        if is_internal:
            ev["sample_records"] = bucket["samples"]
        found.append(_disc(
            code, sev, category,
            f"{bucket['count']} sidecar observation_extension record(s) with {label_desc}",
            ev, action, item, subtype,
        ))

    if malformed:
        found.append(_disc(
            "FRAMING_OR_CRC_ANOMALY", "medium", "integrity",
            f"{sum(malformed.values())} malformed line(s)",
            dict(detected_format="ndjson", by_reason=dict(sorted(malformed.items())),
                 sidecar_records_parsed=len(obs_rows) + len(ep_rows) + sum(other_types.values())),
            "Check the writer for partial NDJSON flushes or interleaved text.",
            item, "MALFORMED_LINES",
        ))
        repro_by_code.setdefault("FRAMING_OR_CRC_ANOMALY",
                                 _synth_obs_line("subsurface.uuv", "usbl_slant_range_m") + "\n{\"truncated\": ")

    for code, line in repro_by_code.items():
        ctx["reproducer"].append(_snippet(
            code, "ndjson", "text", line + "\n",
            "synthetic field-contracts sidecar NDJSON structure; dummy identifiers and values only",
        ))

    if emit_stats:
        ctx["stats"].append(dict(
            input_item=item, detected_format="ndjson",
            sidecar_observation_extensions=len(obs_rows),
            sidecar_episode_annotations=len(ep_rows),
            sidecar_other_records=dict(sorted(other_types.items())),
        ))


def _analyze_ndjson(text, item, ctx):
    rows, obs_rows, ep_rows = [], [], []
    other_sidecar, malformed, kept_rows = Counter(), Counter(), 0
    for number, line in enumerate(text.splitlines(), 1):
        if number > MAX_LINES:
            break
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except (ValueError, RecursionError):
            malformed["invalid_json"] += 1
            _add_sample(ctx, item, "ndjson", "INVALID_JSON", line)
            continue
        if not isinstance(obj, dict):
            malformed["not_an_object"] += 1
            _add_sample(ctx, item, "ndjson", "NOT_AN_OBJECT", line)
            continue
        rtype = obj.get("record_type")
        rec = obj.get("record")
        if isinstance(rtype, str) and rtype in SIDECAR_RECORD_TYPES and isinstance(rec, dict):
            if rtype == "observation_extension":
                obs_rows.append(rec)
            elif rtype == "episode_annotation":
                ep_rows.append(rec)
            else:
                other_sidecar[rtype] += 1
            if ctx["is_internal"] and kept_rows < 6:
                kept_rows += 1
                _add_sample(ctx, item, "ndjson", f"SIDECAR_{rtype.upper()}_{kept_rows}", line)
            continue
        flat = _flatten(obj)
        rows.append(flat)
        if ctx["is_internal"] and kept_rows < 6:
            kept_rows += 1
            _add_sample(ctx, item, "ndjson", f"SAMPLE_ROW_{kept_rows}", line)
    has_sidecar = bool(obs_rows or ep_rows or other_sidecar)
    if rows or not has_sidecar:
        _analyze_records(rows, malformed, "ndjson", item, ctx)
    if has_sidecar:
        _analyze_sidecar_ndjson(obs_rows, ep_rows, other_sidecar,
                                Counter() if rows else malformed, item, ctx, emit_stats=not rows)


def _analyze_delimited(text, fmt, item, ctx):
    lines = [l for l in text.splitlines() if l.strip()][:MAX_LINES]
    delim = "\t" if fmt == "tsv" else (";" if lines and lines[0].count(";") > lines[0].count(",") else ",")
    header = [h.strip().strip('"') for h in lines[0].split(delim)]
    secret_cols = {i for i, h in enumerate(header) if _is_secret_key_name(h)}
    if ctx["is_internal"] and lines:
        _add_sample(ctx, item, fmt, "HEADER", lines[0])
    rows, malformed, kept_rows = [], Counter(), 0
    for line in lines[1:]:
        cells = [c.strip().strip('"') for c in line.split(delim)]
        if len(cells) != len(header):
            malformed["column_count_changed"] += 1
            _add_sample(ctx, item, fmt, "COLUMN_COUNT_CHANGED", line)
            continue
        rows.append(dict(zip(header, cells)))
        if ctx["is_internal"] and kept_rows < 5:
            kept_rows += 1
            if secret_cols:
                safe_cells = []
                for i, c in enumerate(cells):
                    if i in secret_cols:
                        ctx["sanitizer_counts"]["token"] = ctx["sanitizer_counts"].get("token", 0) + 1
                        safe_cells.append("<REDACTED_TOKEN>")
                    else:
                        safe_cells.append(c)
                _add_sample(ctx, item, fmt, f"SAMPLE_ROW_{kept_rows}", delim.join(safe_cells))
            else:
                _add_sample(ctx, item, fmt, f"SAMPLE_ROW_{kept_rows}", line)
    _analyze_records(rows, malformed, fmt, item, ctx, header=header)


def _analyze_kv(text, item, ctx):
    rows, malformed, kept_rows = [], Counter(), 0
    for number, line in enumerate(text.splitlines(), 1):
        if number > MAX_LINES:
            break
        if not line.strip():
            continue
        pairs = _KV_PAIR.findall(line)
        if not pairs:
            malformed["no_key_value_pair"] += 1
            _add_sample(ctx, item, "key_value", "NO_KEY_VALUE_PAIR", line)
            continue
        rows.append(dict(pairs))
        if ctx["is_internal"] and kept_rows < 6:
            kept_rows += 1
            _add_sample(ctx, item, "key_value", f"SAMPLE_ROW_{kept_rows}", line)
    _analyze_records(rows, malformed, "key_value", item, ctx)


# -------------------------------------------------------------------------------------- unknown inputs

def _sync_candidate(data):
    window = data[:1024 * 1024]
    counts = Counter(window[i:i + 2] for i in range(len(window) - 1))
    for pair, n in counts.most_common(8):
        if n < 4 or pair in (b"\x00\x00", b"\xff\xff"):
            continue
        offsets, at = [], window.find(pair)
        while at >= 0 and len(offsets) < 4096:
            offsets.append(at)
            at = window.find(pair, at + 2)
        deltas = Counter(b - a for a, b in zip(offsets, offsets[1:]))
        if not deltas:
            continue
        mode, hits = deltas.most_common(1)[0]
        if hits >= max(3, (len(offsets) - 1) // 2) and mode >= 3:
            return dict(sync_header_hex=pair.hex().upper(), occurrences=n, frame_len_mode=mode,
                        frame_len_min=min(deltas), frame_len_max=max(deltas))
    return None


def _analyze_unknown_binary(data, item, ctx):
    is_internal = ctx["is_internal"]
    found = ctx["discoveries"]
    for profile in _stream_profiles():
        result = binary_bus.decode_binary_stream(profile, data)
        decoded = result["frames_valid"] + result["frames_degraded"]
        if decoded and decoded * 4 >= max(1, decoded + result["rejected_frames"]):
            ctx["votes"][profile["domain"] if profile["domain"] in DOMAINS else "unknown"] = \
                ctx["votes"].get(profile["domain"], 0) + decoded
            reasons = dict(result["rejected_reasons"])
            if reasons:
                subtype = ("LOG_TRUNCATED" if "truncated_frame" in reasons else "CRC_MISMATCH" if "crc_mismatch" in reasons
                           else "MALFORMED_RECORDS" if set(reasons) - {binary_bus.FORBIDDEN}
                           else "COMMAND_FRAMES_QUARANTINED")
                ev = dict(detected_format=profile["name"], rejected_reasons=reasons,
                          frames_decoded=decoded, quarantined_frames=result["quarantined_frames"])
                if is_internal and data:
                    head_hex = data[:min(len(data), 64)].hex().upper()
                    ev["sample_head_hex"] = head_hex
                    _add_sample(ctx, item, profile["name"], subtype, head_hex)
                found.append(_disc("FRAMING_OR_CRC_ANOMALY", "high" if subtype == "LOG_TRUNCATED" else
                                   "low" if subtype == "COMMAND_FRAMES_QUARANTINED" else "medium",
                                   "integrity", f"{result['rejected_frames'] + result['quarantined_frames']} "
                                                f"{profile['name']} frame(s) rejected or quarantined",
                                   ev,
                                   "Rejected frames were not used. Check wiring, baud rate and power; quarantined "
                                   "frames were writes or commands and are never decoded.", item, subtype))
            if result["nonfinite_values"]:
                names = Counter(name for frame in result["frames"] for name, f in frame["fields"].items()
                                if "non_finite" in f["flags"])
                found.append(_disc("NON_FINITE_NUMERIC", "medium", "numeric_quality",
                                   f"{result['nonfinite_values']} NaN / infinity field value(s)",
                                   dict(detected_format=profile["name"], by_field=dict(names.most_common(MAX_LISTED))),
                                   "Check the sensor's invalid-value convention.", item, "NON_FINITE_VALUES"))
            ctx["stats"].append(dict(input_item=item, detected_format=profile["name"], frames_decoded=decoded,
                                     rejected_frames=result["rejected_frames"]))
            return profile["name"]
    candidate = _sync_candidate(data)
    if candidate:
        ev = dict(detected_format="unknown_binary", byte_length=len(data), **candidate)
        sync = bytes.fromhex(candidate["sync_header_hex"])
        if is_internal:
            at = data.find(sync)
            sample_hex = data[at:min(len(data), at + min(candidate["frame_len_mode"], 96))].hex().upper()
            ev["sample_frame_hex"] = sample_hex
            _add_sample(ctx, item, "unknown_binary", "BINARY_SYNC_HEADER", sample_hex)
        found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
                           f"Unrecognized binary frames with sync header 0x{candidate['sync_header_hex']} "
                           f"(~{candidate['frame_len_mode']} bytes, {candidate['occurrences']} occurrences)",
                           ev,
                           "Describe the frame (C struct, field list or vendor document) and run "
                           "binary_synthesizer.synthesize_binary_profile to draft and self-test a profile.",
                           item, "BINARY_SYNC_HEADER"))
        frame = sync + _dummy_bytes(max(1, min(candidate["frame_len_mode"], 64) - len(sync)))
        ctx["reproducer"].append(_snippet("UNKNOWN_MESSAGE_OR_FRAME_ID", "binary", "hex", (frame * 4).hex().upper(),
                                          "same sync header and frame length; dummy payload bytes"))
    else:
        ev = dict(detected_format="unknown_binary", byte_length=len(data))
        if is_internal and data:
            head_hex = data[:min(len(data), 64)].hex().upper()
            ev["sample_head_hex"] = head_hex
            _add_sample(ctx, item, "unknown_binary", "UNRECOGNIZED_BINARY", head_hex)
        found.append(_disc("UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage",
                           "Unrecognized binary capture without a repeating sync header",
                           ev,
                           "Share the device's framing description (no raw bytes) so an adapter can be drafted.",
                           item, "UNRECOGNIZED_BINARY"))
    ctx["stats"].append(dict(input_item=item, detected_format="unknown_binary", byte_length=len(data)))
    return "unknown_binary"


def _analyze_unknown_text(text, item, ctx):
    lines = _sample_lines(text, 2000)
    if ctx["is_internal"]:
        for i, line in enumerate(lines[:5], 1):
            _add_sample(ctx, item, "unknown_text", f"SAMPLE_LINE_{i}", line)
    lengths = [len(l) for l in lines]
    ctx["discoveries"].append(_disc(
        "UNKNOWN_MESSAGE_OR_FRAME_ID", "medium", "parser_coverage", "Unrecognized text log layout",
        dict(detected_format="unknown_text", lines_sampled=len(lines),
             mean_line_length=_r3(sum(lengths) / len(lengths)) if lengths else 0),
        "Share the line grammar (field order, separators, units) so a reader can be drafted.", item,
        "UNRECOGNIZED_TEXT"))
    ctx["stats"].append(dict(input_item=item, detected_format="unknown_text", lines=len(lines)))


# ----------------------------------------------------------------------------------------------- DRC

def _run_drc(ctx, item):
    params = ctx["params"]
    if not params or not can_reconstruct_from_params(params):
        return
    try:
        result = reconstruct_rig(dict(params), source_name="field-params")
    except (ValueError, KeyError) as exc:
        ctx["notes"].append(f"DRC skipped: parameters could not be reconstructed ({type(exc).__name__})")
        return
    chassis_def = catalog()["chassis_defs"].get(result.get("chassis"), {})
    chassis_domain = chassis_def.get("domain")
    if chassis_domain in DOMAINS:
        ctx["votes"][chassis_domain] = ctx["votes"].get(chassis_domain, 0) + 2
    lines = []
    stack = result.get("detected_stack")
    base = (["SYS_AUTOSTART 4001", "GPS_1_CONFIG 201"] if stack == "px4" else ["FRAME_CLASS 1", "GPS_TYPE 1"])
    for violation in result["drc_report"]["violations"]:
        code = violation["code"]
        parameter = (violation.get("metrics") or {}).get("parameter")
        valid_param = parameter if isinstance(parameter, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", parameter) else None
        evidence = dict(drc_code=code, rule_id=violation["rule_id"], part_id=violation.get("part_id"),
                        parameter=valid_param, detected_stack=stack, chassis=result.get("chassis"))
        if ctx["is_internal"]:
            if valid_param and valid_param in params:
                evidence["parameter_value"] = params[valid_param]
                ctx["flagged_params"].append(valid_param)
                _add_sample(ctx, item, "fc_params", code, f"{valid_param} {params[valid_param]}")
            if violation.get("detail"):
                evidence["drc_detail"] = mask_credentials(str(violation["detail"]), counts=ctx["sanitizer_counts"])
        summary, action = DRC_TEXT.get(code, (f"Headless DRC rule {violation['rule_id']} flagged {code}",
                                              "Open the reconstructed rig in Studio, fix the flagged mount or "
                                              "parameter and re-run the DRC."))
        ctx["discoveries"].append(_disc(
            "PHYSICAL_OR_DRC_FINDING", "high" if violation["severity"] == "error" else "medium",
            "physical_configuration", "Headless DRC: " + summary, evidence, action, item, code))
        if code == "DRC_UNIT_TYPO" and evidence["parameter"]:
            lines.append(f"{evidence['parameter']} 120.0")
        elif evidence["parameter"]:
            lines.append(f"{evidence['parameter']} 12.5")
    if result["drc_report"]["violations"]:
        ctx["reproducer"].append(_snippet("PHYSICAL_OR_DRC_FINDING", "fc_params", "text",
                                          "\n".join(dict.fromkeys(base + lines)) + "\n",
                                          "generic airframe defaults plus the flagged parameter names; dummy "
                                          "values (120.0 reproduces a millimetre-as-metre lever arm)"))


DRC_TEXT = {
    "DRC_UNIT_TYPO": ("a lever-arm parameter looks like millimetres or centimetres entered as metres",
                      "Re-enter the lever arm in metres (mm / 1000, cm / 100) and re-run the parameter audit."),
    "DRC_MAG_KEEPOUT": ("a magnetometer sits inside the high-current magnetic keep-out",
                        "Move the compass or GNSS mast, or route battery and ESC leads away from it."),
    "DRC_SENSOR_OCCLUSION": ("a GNSS sky cone or sensor field of view is occluded by another part",
                             "Raise or move the sensor, or move the occluding part out of its field of view."),
    "DRC_BOARD_ROTATION": ("the board rotation parameter disagrees with the mounted orientation",
                           "Set the rotation parameter to the actual mounting and compare again."),
    "DRC_BOARD_ROTATION_CODE": ("the board rotation code is unknown or not drawable",
                                "Set the rotation parameter to a documented 45 / 90 degree step."),
    "DRC_MOUNT_OUT_OF_RANGE": ("a mount position lies outside the airframe envelope",
                               "Check the lever-arm parameters and their units."),
    "DRC_PARAM_MISMATCH": ("controller parameters disagree with the rig geometry",
                           "Export the Studio patch and review the differences before applying them."),
    "DRC_PARAM_INCOMPLETE": ("the parameter set is missing values the rig needs",
                             "Save a complete parameter file from the controller and re-run."),
}


# --------------------------------------------------------------------------------------- report & issue

def _validated_domain_hint(domain_hint):
    if domain_hint is None:
        return None
    key = str(domain_hint).strip().lower()
    if key not in DOMAIN_ALIASES:
        raise ValueError(
            "domain_hint must be air, ground, surface, subsurface, space, unknown or UAV/UGV/USV/UUV/SAT/Cross-Domain"
        )
    return DOMAIN_ALIASES[key]


def _routing(bench_context):
    onboard = hashlib.sha256(bench_context.encode()).hexdigest() in ONBOARD_CONTEXT_DIGESTS
    return dict(target=ONBOARD_TRACKER if onboard else CORE_TRACKER,
                reason=("bench context names an onboard / module-swap bench" if onboard
                        else "field log discoveries go to the core bridge / Studio tracker"),
                bench_context=bench_context, owner=UNASSIGNED, observer=UNASSIGNED, reviewer=UNASSIGNED, assignees=[],
                auto_submit_allowed=False, submission="manual review by a person, then manual filing")


def _json_block(obj):
    return "```json\n" + json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n```"


def _param_snapshot(params, flagged, counts):
    if not params:
        return {}
    ordered = list(dict.fromkeys(list(flagged) + sorted(params)))[:MAX_PARAM_SNAPSHOT]
    out = {}
    for key in ordered:
        if key not in params:
            continue
        out[key] = "<REDACTED_TOKEN>" if _is_secret_key_name(key) else params[key]
        if _is_secret_key_name(key):
            counts["token"] = counts.get("token", 0) + 1
    return out


def render_field_issue_markdown(report):
    """Bilingual GitHub issue Markdown for a triage report (sections match field_finding.yml, <= 48 KiB)."""
    mode = report.get("privacy_mode", "internal")
    counts = report.get("discovery_counts", {})
    discoveries = report.get("discoveries", [])
    if mode == "redacted":
        banner = [
            "> ⚠️ **privacy_mode = redacted（公開 OSS / NDA・アップロード制限データ用）**: "
            "生ログ・実座標・取引先名・個人パス・IP・実値は除去済みです。この下書きは構造情報と合成スニペットのみです。",
            "> **privacy_mode = redacted (public OSS / NDA upload-restricted data)**: "
            "Raw logs, real coordinates, partner names, personal paths, IPs and raw values are stripped. "
            "Structure and synthetic snippets only.",
        ]
    else:
        banner = [
            "> ℹ️ **privacy_mode = internal（既定：社内 private リポジトリ用）**: "
            "デバッグ効率のため、実フレーム hex・代表サンプル行（最大 20 行 / 48 KiB 以内）・実時刻差・実センサ値・"
            "`.params` 実値を保持し、認証情報（API キー・トークン・パスワード・Wi-Fi PSK・秘密鍵）を自動マスクしています。"
            "公開 OSS Issue や NDA・防衛等のクラウドアップロード制限ログでは `privacy_mode=\"redacted\"`（`--field-triage --redact`）を使用してください。",
            "> **privacy_mode = internal (default for internal private trackers)**: "
            "Preserves offending frame hex, representative log lines (<= 20 lines / <= 48 KiB), real timestamps, "
            "sensor values and `.params` values while masking credentials/secrets. Switch to "
            "`privacy_mode=\"redacted\"` (`--field-triage --redact`) for public OSS Issues or NDA/defense upload-restricted logs.",
        ]
    head = [f"# [FIELD] {report.get('detected_format', 'unknown')} / {report.get('inferred_domain', 'unknown')}: "
            f"{len(discoveries)} 件の気づき ({len(discoveries)} field discoveries)", "", *banner, "",
            f"## {SECTION_HEADINGS[0]}", "",
            f"- プライバシーモード / Privacy mode: `{mode}`",
            f"- 検出形式 / Detected format: `{report.get('detected_format')}`",
            f"- 推定ドメイン / Inferred domain: `{report.get('inferred_domain')}`",
            f"- 気づき件数 / Discoveries: high {counts.get('high', 0)}, medium {counts.get('medium', 0)}, "
            f"low {counts.get('low', 0)}",
            f"- 衛生チェック / Sanitizer: `sanitized_clean = {str(report.get('sanitized_clean')).lower()}` "
            f"(`credentials_clean = {str(report.get('credentials_clean', True)).lower()}`, "
            f"`zero_leak_clean = {str(report.get('zero_leak_clean', mode == 'redacted')).lower()}`)",
            f"- 送信 / Egress: {report.get('egress_packets_sent', 0)} packets (read-only triage)", "",
            f"## {SECTION_HEADINGS[1]}", "",
            "| 項目 / Item | 値 / Value |", "|---|---|",
            f"| input_sha256 | `{report.get('input_sha256')}` |",
            f"| input_bytes | {report.get('input_bytes')} |",
            f"| detected_format | `{report.get('detected_format')}` |",
            f"| privacy_mode | `{mode}` |",
            f"| input_items | {len(report.get('input_items', []))} |",
            f"| bench_context | `{report.get('bench_context')}` |", ""]
    for entry in report.get("input_items", []):
        head.append(f"- item {entry['index']}: `{entry['detected_format']}`, {entry['bytes']} bytes, "
                    f"`{entry['sha256']}`" + (" (read bound reached)" if entry.get("truncated_by_bound") else ""))
    head += ["", f"## {SECTION_HEADINGS[2]}", ""]
    detail_blocks = []
    if discoveries:
        head += ["| # | 区分 / Code | subtype | severity | 概要 / Summary |", "|---|---|---|---|---|"]
        for i, d in enumerate(discoveries, 1):
            head.append(f"| {i} | {CODE_LABELS_JA.get(d['code'], d['code'])}<br>`{d['code']}` | `{d['subtype']}` | "
                        f"{d['severity']} | {d['summary'].replace('|', '/')} |")
        head.append("")
        for i, d in enumerate(discoveries, 1):
            detail_blocks.append("\n".join([
                f"### {i}. `{d['code']}` / `{d['subtype']}`", "",
                f"- 推奨対応 / Suggested action: {d['suggested_action']}", "",
                _json_block(d["evidence_stats"]), "",
            ]))
    else:
        head += ["気づきなし / No discoveries.", ""]
    samples = report.get("representative_samples") or []
    if mode == "internal" and samples:
        sample_lines = [f"[item {s['input_item']} | {s['format']} | {s['reason']}] {s['sample']}"
                        for s in samples[:MAX_SAMPLE_LINES]]
        detail_blocks.append("\n".join([
            "### 実ログ代表サンプル（社内 private 用・最大 20 行 / 認証情報マスク済） "
            "(Representative Field Samples — <= 20 lines, credentials masked)", "",
            "```text", *sample_lines, "```", "",
        ]))
    param_snap = report.get("parameter_snapshot") or {}
    if mode == "internal" and param_snap:
        detail_blocks.append("\n".join([
            "### パラメータ実値スナップショット (.params Snapshot — internal mode)", "",
            _json_block(param_snap), "",
        ]))

    reproducer = report.get("synthetic_reproducer", {})
    snippets = reproducer.get("snippets", [])
    repro_lines = [f"## {SECTION_HEADINGS[3]}", ""]
    if snippets:
        repro_lines.append(f"- {reproducer.get('dummy_value_policy', '')}")
        for snip in snippets:
            fence = "python" if snip["encoding"] == "python" else "text"
            repro_lines += ["", f"**{snip['for_code']}** — `{snip['format']}` ({snip['encoding']}): {snip['note']}", "",
                            f"```{fence}", snip["content"].rstrip("\n"), "```"]
    else:
        repro_lines.append("合成スニペットなし / No synthetic reproducer was needed.")
    routing = report.get("routing", {})
    routing_lines = ["", f"## {SECTION_HEADINGS[4]}", "",
                     f"- 振り分け先 / Routing target: `{routing.get('target')}`",
                     f"- 発見者/担当 / Owner: {routing.get('owner', UNASSIGNED)}",
                     f"- 技術確認担当 / Reviewer: {routing.get('reviewer', UNASSIGNED)}",
                     f"- オブザーバー / Observer: {routing.get('observer', UNASSIGNED)}",
                     "- Assignees: なし (none)",
                     "- 自動起票 / Auto submit: 不可 (`auto_submit_allowed = false`) — 人がレビューしてから手動で起票してください。",
                     ""]
    tail_text = "\n".join(repro_lines + routing_lines)
    head_text = "\n".join(head)
    full = "\n".join([head_text, *detail_blocks, tail_text])
    if len(full.encode("utf-8")) <= MAX_ISSUE_MARKDOWN_BYTES:
        return full
    # Enforce hard <= 48 KiB Issue Markdown budget without breaking code fences or required section headings.
    omitted_note = "_(Additional detail blocks omitted to stay within the 48 KiB issue Markdown size budget.)_\n"
    budget = MAX_ISSUE_MARKDOWN_BYTES - len(head_text.encode("utf-8")) - len(tail_text.encode("utf-8")) \
        - len(omitted_note.encode("utf-8")) - 16
    kept = []
    for block in detail_blocks:
        cost = len(block.encode("utf-8")) + 1
        if cost <= budget:
            kept.append(block)
            budget -= cost
    if len(kept) < len(detail_blocks):
        kept.append(omitted_note)
    trimmed = "\n".join([head_text, *kept, tail_text])
    if len(trimmed.encode("utf-8")) <= MAX_ISSUE_MARKDOWN_BYTES:
        return trimmed
    # Extreme fallback if snippets themselves pushed tail_text near 48 KiB: trim to first snippet.
    short_repro = [f"## {SECTION_HEADINGS[3]}", "",
                   "_(Snippets condensed to fit within the 48 KiB issue Markdown budget.)_"]
    if snippets:
        snip = snippets[0]
        fence = "python" if snip["encoding"] == "python" else "text"
        short_repro += ["", f"```{fence}", snip["content"][:1024].rstrip("\n"), "```"]
    tail_text = "\n".join(short_repro + routing_lines)
    return "\n".join([head_text, omitted_note, tail_text])


def triage_field_input(path_or_bytes, *, source_name="field_capture", domain_hint=None, bench_context="field_log",
                       privacy_mode="internal"):
    """Triage a saved field capture into discoveries, engineering context or redacted structure, and an issue draft."""
    if privacy_mode not in PRIVACY_MODES:
        raise ValueError("privacy_mode must be 'internal' or 'redacted'")
    if not isinstance(bench_context, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", bench_context):
        raise ValueError("bench_context must be a short lower-case slug")
    is_internal = privacy_mode == "internal"
    hint = _validated_domain_hint(domain_hint)
    items, skipped = _collect(path_or_bytes)
    ctx = dict(discoveries=[], votes={}, reproducer=[], params={}, flagged_params=[], samples=[], sample_keys=set(),
               stats=[], notes=[], sanitizer_counts={}, is_internal=is_internal)
    digest = hashlib.sha256()
    entries = []
    for index, (data, ext, cut) in enumerate(items, 1):
        digest.update(data)
        fmt = detect_format(data, ext)
        text = _as_text(data) if fmt in ("candump", "nmea0183", "ndjson", "csv", "tsv", "key_value", "fc_params",
                                         "unknown_text") else None
        if fmt in ("px4_ulog", "ardupilot_dataflash", "mavlink_tlog", "mavlink_raw", "netcdf_ocean"):
            _analyze_binary_log(data, fmt, index, ctx)
        elif fmt in ("candump", "socketcan_raw"):
            _analyze_can(data, fmt, index, ctx)
        elif fmt == "nmea0183":
            _analyze_nmea(text, index, ctx)
        elif fmt == "ndjson":
            _analyze_ndjson(text, index, ctx)
        elif fmt in ("csv", "tsv"):
            _analyze_delimited(text, fmt, index, ctx)
        elif fmt == "key_value":
            _analyze_kv(text, index, ctx)
        elif fmt == "fc_params":
            values, _, _, _ = load_params(text)
            ctx["params"].update(values)
            if is_internal:
                for line in _sample_lines(text, 6):
                    _add_sample(ctx, index, fmt, "PARAM_LINE", line)
            ctx["stats"].append(dict(input_item=index, detected_format=fmt, parameter_count=len(values)))
        elif fmt == "unknown_text":
            _analyze_unknown_text(text, index, ctx)
        elif fmt == "unknown_binary":
            fmt = _analyze_unknown_binary(data, index, ctx)
        else:
            ctx["stats"].append(dict(input_item=index, detected_format=fmt))
        entries.append(dict(index=index, detected_format=fmt, bytes=len(data),
                            sha256="sha256:" + hashlib.sha256(data).hexdigest(), truncated_by_bound=cut))
    _run_drc(ctx, entries[-1]["index"] if entries else 1)
    if hint is not None:
        domain, basis = hint, [dict(source="domain_hint", value=hint)]
    else:
        ranked = sorted(ctx["votes"].items(), key=lambda kv: (-kv[1], kv[0]))
        if ranked and (len(ranked) == 1 or ranked[0][1] > ranked[1][1]):
            domain = ranked[0][0] if ranked[0][0] in DOMAINS else "unknown"
        else:
            domain = "unknown"
        basis = [dict(source="evidence_votes", value=k, weight=v) for k, v in ranked]
    discoveries = sorted(ctx["discoveries"], key=lambda d: (SEVERITY_RANK[d["severity"]], d["code"], d["subtype"],
                                                            d["input_item"]))
    omitted = max(0, len(discoveries) - MAX_DISCOVERIES)
    discoveries = discoveries[:MAX_DISCOVERIES]
    formats = sorted({e["detected_format"] for e in entries})
    detected = entries[0]["detected_format"] if len(entries) == 1 else "directory_aggregate"
    counts = ctx["sanitizer_counts"]
    clean_source = (mask_credentials(str(source_name), counts=counts) if is_internal
                    else sanitize_text(str(source_name), counts=counts))[:80]
    param_snap = _param_snapshot(ctx["params"], ctx["flagged_params"], counts) if is_internal else {}
    report = dict(
        schema=SCHEMA,
        privacy_mode=privacy_mode,
        source_name=clean_source,
        input_sha256="sha256:" + digest.hexdigest(),
        input_bytes=sum(e["bytes"] for e in entries),
        input_items=entries,
        input_files_skipped=skipped,
        detected_format=detected,
        detected_formats=formats,
        inferred_domain=domain,
        domain_basis=basis,
        bench_context=bench_context,
        discoveries=discoveries,
        discoveries_omitted=omitted,
        discovery_counts={s: sum(d["severity"] == s for d in discoveries) for s in ("high", "medium", "low")},
        discovery_codes=sorted({d["code"] for d in discoveries}),
        representative_samples=ctx["samples"][:MAX_SAMPLE_LINES] if is_internal else [],
        parameter_snapshot=param_snap,
        item_stats=ctx["stats"],
        notes=ctx["notes"],
        synthetic_reproducer=dict(
            schema=REPRODUCER_SCHEMA, synthetic=True, contains_input_values=False,
            dummy_value_policy="Rebuilt from observed structure (identifiers, lengths, field names) with dummy "
                               "values such as 12.5 and 0x1020; no byte or value is copied from the input.",
            snippets=ctx["reproducer"][:8]),
        routing=_routing(bench_context),
        egress_packets_sent=0,
    )
    if is_internal:
        report = _deep_mask_credentials(report, counts)
        active_rules = ["private_key_block", "ssh_key", "token", "field_name"]
    else:
        report = _deep_sanitize(report, counts)
        active_rules = ["path", "ipv4", "ipv6", "mac", "email", "token", "private_key_block", "ssh_key", "latlon",
                        "restricted_name", "field_name"]
    report["sanitizer"] = dict(mode=privacy_mode, redactions=dict(sorted(counts.items())), rules=active_rules)
    preview = render_field_issue_markdown(dict(report, sanitized_clean=True, credentials_clean=True,
                                               zero_leak_clean=(not is_internal)))
    serialized = json.dumps(report, ensure_ascii=False)
    cred_hits = sorted(set(credential_rules_hit(serialized)) | set(credential_rules_hit(preview)))
    full_hits = sorted(set(leak_rules_hit(serialized)) | set(leak_rules_hit(preview)))
    active_hits = cred_hits if is_internal else full_hits
    report["credentials_clean"] = not cred_hits
    report["zero_leak_clean"] = not full_hits
    report["sanitized_clean"] = not active_hits
    report["leak_rules_hit"] = active_hits
    report["unredacted_internal_categories"] = [h for h in full_hits if h not in cred_hits] if is_internal else []
    report["issue_markdown"] = render_field_issue_markdown(report)
    final_check = credential_rules_hit(report["issue_markdown"]) if is_internal else leak_rules_hit(report["issue_markdown"])
    if final_check:
        report["sanitized_clean"] = False
    if credential_rules_hit(report["issue_markdown"]):
        report["credentials_clean"] = False
    if leak_rules_hit(report["issue_markdown"]):
        report["zero_leak_clean"] = False
    return report
