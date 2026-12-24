// DOM helpers: icons, safe text, chassis labels, measurement provenance and
// formatting shared by the rail and the contextual card, plus the pure views
// behind the UxV review inspector (Agent ERC/DRC vs Human Sign-Off).

import { count, add, dist, unit, cross, rpyMatrix, xformDir } from './m3.js';

export const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

// Escaped text with `inline code` spans.
export const rich = (s) => esc(s).replace(/`([^`]+)`/g, '<code>$1</code>');

const svg = (body) => `<svg viewBox="0 0 16 16" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.35" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${body}</svg>`;

export const ICON = {
  compute_box: svg('<rect x="2" y="6" width="12" height="7" rx="1.2"/><path d="M4 6V3.5M6.5 6V3M9 6V3M11.5 6V3.5"/>'),
  flight_controller: svg('<rect x="2.5" y="2.5" width="11" height="11" rx="2"/><path d="M6 8h4M8.6 6.4 10 8l-1.4 1.6"/>'),
  gnss: svg('<ellipse cx="8" cy="5.5" rx="5" ry="2.2"/><path d="M8 7.7V14M5.5 14h5"/>'),
  mcu_node: svg('<rect x="4" y="4" width="8" height="8" rx="1"/><path d="M6 2v2M8 2v2M10 2v2M6 12v2M8 12v2M10 12v2M2 6h2M2 10h2M12 6h2M12 10h2"/>'),
  camera: svg('<rect x="1.8" y="4.5" width="9" height="7" rx="1.4"/><path d="M10.8 7 14.2 5v6l-3.4-2"/>'),
  lidar: svg('<rect x="4.5" y="6" width="7" height="6" rx="1.5"/><path d="M8 6V4M3 3.5l1.6 1.6M13 3.5l-1.6 1.6M1.5 8.5h2M12.5 8.5h2"/>'),
  sonar: svg('<path d="M3 8h2M6.5 5.2a4 4 0 0 1 0 5.6M9 3.4a6.5 6.5 0 0 1 0 9.2M11.6 1.8a9 9 0 0 1 0 12.4"/>'),
  imu: svg('<path d="M3 13V3M3 13h10M3 13l6.5-6.5"/><path d="M1.6 4.4 3 3l1.4 1.4M11.6 11.6 13 13l-1.4 1.4"/>'),
  radio: svg('<path d="M8 6v8M5.5 14h5"/><circle cx="8" cy="5" r="1.2"/><path d="M5.2 2.6a4 4 0 0 0 0 4.8M10.8 2.6a4 4 0 0 1 0 4.8"/>'),
  battery: svg('<rect x="1.8" y="4.5" width="11" height="7" rx="1.3"/><path d="M14.2 7v2M4.5 8h2.2M5.6 6.9v2.2M9 8h2"/>'),
  rtk_antenna: svg('<rect x="5.6" y="1.8" width="4.8" height="7.4" rx="2.2"/><path d="M5.8 4.4 10.2 5.6M5.8 6.6l4.4 1.2M3.2 10.4h9.6M8 10.4v4M6 14.4h4"/>'),
  lidar_dome: svg('<path d="M3.4 10.6a4.6 4.6 0 0 1 9.2 0"/><rect x="2.6" y="10.6" width="10.8" height="2.8" rx="0.9"/><path d="M8 6v-.01M1.6 5.4l1.3.8M14.4 5.4l-1.3.8M8 2.2v1.3"/>'),
  optical_flow: svg('<rect x="2.2" y="2.2" width="11.6" height="4" rx="1"/><circle cx="6" cy="4.2" r="1"/><path d="M6 6.2 3.6 13.8M6 6.2l2.4 7.6M3.6 13.8h4.8M10.8 6.2v7.6"/>'),
  thermal_gimbal: svg('<path d="M4.6 2.2h6.8M8 2.2v1.6M4 3.8h8v3.4M4 3.8v3.4"/><circle cx="8" cy="10" r="4.2"/><circle cx="9.7" cy="10" r="1.5"/><path d="M5.6 10h.01"/>'),
  generic: svg('<rect x="3" y="3" width="10" height="10" rx="2"/>'),
  copy: svg('<rect x="5" y="5" width="8.5" height="8.5" rx="1.6"/><path d="M10.5 5V3.6A1.1 1.1 0 0 0 9.4 2.5H3.6a1.1 1.1 0 0 0-1.1 1.1v5.8a1.1 1.1 0 0 0 1.1 1.1H5"/>'),
  check: svg('<path d="m3.5 8.4 2.8 2.8 6.2-6.4"/>'),
  back: svg('<path d="M9.5 3.5 5 8l4.5 4.5"/>'),
  chev: svg('<path d="m6 4 4 4-4 4"/>'),
  sheet: svg('<rect x="3" y="1.8" width="10" height="12.4" rx="1.4"/><path d="M5.6 5h4.8M5.6 7.6h4.8M5.6 10.2h2.6"/>'),
  download: svg('<path d="M8 2.5v8M4.8 7.4 8 10.6l3.2-3.2M2.5 12.5v1h11v-1"/>'),
  ghost: svg('<rect x="2" y="7" width="6" height="6" rx="1" stroke-dasharray="1.6 1.4"/><rect x="8" y="3" width="6" height="6" rx="1"/><path d="M6.2 8.8 9.4 6.6"/>'),
  alert: svg('<path d="M8 2.2 14.2 13H1.8z"/><path d="M8 6.4v3.2M8 11.4v.01"/>'),
};

// Custom catalog parts fall back to an icon for their declared category.
const CATEGORY_ICON = { navigation: 'gnss', perception: 'lidar', compute: 'compute_box', avionics: 'flight_controller', power: 'battery', communications: 'radio' };
export const iconFor = (kind, def = null) => ICON[kind] || ICON[CATEGORY_ICON[def?.category]] || ICON.generic;

export const CHASSIS_LABEL = {
  quadrotor: 'QUADROTOR', hexacopter: 'HEXACOPTER', vtol: 'QUADPLANE VTOL', fixed_wing: 'FIXED-WING',
  usv: 'USV', ugv: 'UGV', rov: 'SUBSEA ROV',
};
export const chassisLabel = (slug, def = null) =>
  CHASSIS_LABEL[slug] || (typeof def?.label === 'string' && def.label.trim() ? def.label.trim().toUpperCase() : String(slug || '—').toUpperCase());

// Trim to n characters with a clean ellipsis.
export const clip = (s, n = 22) => { const c = [...String(s ?? '').trim()]; return count(c) > n ? c.slice(0, n - 1).join('').trimEnd() + '…' : c.join(''); };

// ---------- measurement provenance ----------
// Each run states what its two pose tracks are (`run.comparison`). Legacy runs
// without it get a neutral description rather than an implied ground truth.
export const MODE_PILL = {
  sensor_cross_check: { label: 'Cross-Sensor Check', cls: 'cyan' },
  command_vs_estimate: { label: 'Command vs Estimate', cls: 'info' },
  sim_ground_truth: { label: 'SITL Physics Truth', cls: 'ok' },
  single_observation: { label: 'Single Stream', cls: 'mute' },
  undeclared: { label: 'Basis Not Declared', cls: 'warn' },
};
const SINGLE_SOURCES = new Set(['log_drop', 'node', 'rig_inspection']);

export function simulationAuditHtml(run) {
  const flip = run.flip_audit, audit = run.physics_audit;
  const warning = flip?.passed === false ? `<p class="headline">NO_GO · ${esc(flip.inverted_axes.join(', '))} · Check board and motor orientation</p>` : '';
  return warning + (audit ? `<p class="headline">${esc(audit.maturity_tier)} · ${esc(audit.sim_engine)} · ${audit.warnings.length} warnings · Human review required</p>` : '');
}

export function defaultComparison(run) {
  const two = (run?.frames || []).some((f) => Array.isArray(f?.ghost_xyz_m));
  if (SINGLE_SOURCES.has(run?.source) || !two) {
    const ref = run?.source === 'rig_inspection' ? 'Bench Inspection Pose' : 'Reported Observation';
    return {
      mode: 'single_observation', has_secondary: false, reference_short: ref, reference_label: ref, secondary_short: null,
      delta_label: run?.source === 'rig_inspection' ? 'Inspection' : 'Observation',
      basis_note: 'This run carries one position stream. There is no second track to compare against.',
    };
  }
  return {
    mode: 'undeclared', has_secondary: true,
    basis_note: 'This recording does not state how its two tracks were measured. Read the offset as a difference between two streams, not as error against ground truth.',
  };
}

export function comparisonView(run) {
  const cmp = (run && typeof run.comparison === 'object' && run.comparison) || defaultComparison(run);
  const hasSec = cmp.has_secondary !== false;
  const refShort = cmp.reference_short || 'Reference Track';
  const secShort = cmp.secondary_short || 'Compared Stream';
  const mode = typeof cmp.mode === 'string' ? cmp.mode : 'undeclared';
  return {
    mode, hasSec, refShort, secShort,
    refLabel: cmp.reference_label || refShort,
    secLabel: cmp.secondary_label || secShort,
    deltaLabel: cmp.delta_label || `${secShort}↔${refShort}`,
    basisNote: cmp.basis_note || '',
    pill: MODE_PILL[mode] || { label: mode.replace(/_/g, ' '), cls: 'info' },
  };
}
export const VERDICT = {
  NOMINAL: { cls: 'ok', label: 'Nominal' },
  WARN: { cls: 'warn', label: 'Warning' },
  ISSUES_FOUND: { cls: 'err', label: 'Issues found' },
  ADAPTER_NEEDED: { cls: 'cyan', label: 'Adapter needed' },
};
export const STATUS_LABEL = { ok: 'Healthy', warn: 'Warning', error: 'Fault', silent: 'Silent' };
export const humanKind = (k) => String(k || '').replace(/_/g, ' ').toLowerCase().replace(/^\w/, (c) => c.toUpperCase());
export const fmt = (n, d = 2) => (typeof n === 'number' && isFinite(n) ? (Math.round(n * 10 ** d) / 10 ** d).toString() : '–');
export const vec = (v, d = 2) => (Array.isArray(v) ? '[' + v.map((x) => fmt(x, d)).join(', ') + ']' : '–');

// Short numeric tag from an issue title, e.g. "+36.7 m", "+384 ms", "+90°".
export function shortTag(s) {
  if (!s) return '';
  const m = String(s).match(/[+\-−]?\d+(?:\.\d+)?\s?(?:ms|m|s|%|°|Hz)/);
  return m ? m[0].replace(/\s/, ' ') : '';
}

const HEX_RE = /((?:[0-9A-F]{2}\s{1,2}){5,}[0-9A-F]{2})/;

export function detailHtml(s) {
  const t = String(s || '');
  const m = t.match(HEX_RE);
  if (!m) return `<p>${rich(t)}</p>`;
  const before = t.slice(0, m.index).replace(/[:\s]+$/, '');
  const after = t.slice(m.index).replace(m[0], '');
  return `<p>${rich(before)}</p><pre class="hex">${esc(m[0])}</pre>${after.trim() ? `<p>${rich(after)}</p>` : ''}`;
}

// ---------- closed loop: build budget, pre-arm gate, config export, iteration, notes ----------
// Pure HTML builders for the contextual card; every server or builder string is escaped.

const num = (v) => typeof v === 'number' && isFinite(v);

export const PRE_ARM = {
  READY: { cls: 'ok', label: 'READY' },
  PROPS_OFF_CHECK_NEEDED: { cls: 'cyan', label: 'PROPS-OFF CHECK' },
  NO_GO: { cls: 'err', label: 'NO-GO' },
};

export const EXPORTS = [
  { target: 'ardupilot', label: 'ArduPilot .param', title: 'Download and copy an ArduPilot .param (FLU → FRD body frame)' },
  { target: 'px4', label: 'PX4 .params', title: 'Download and copy a PX4 .params (FLU → FRD body frame)' },
  { target: 'ros2_urdf', label: 'ROS2 URDF', title: 'Download and copy a ROS 2 URDF (FLU body frame, REP 103)' },
];

// CoG offset against the chassis limit: 'ok' | 'warn' | 'error' (same rule as the 3D marker).
export function cogLevel(offset, limit) {
  if (!num(offset) || !num(limit) || limit <= 0) return 'ok';
  return offset > limit * 1.8 ? 'error' : offset > limit ? 'warn' : 'ok';
}

export function budgetView(b) {
  if (!b || typeof b !== 'object') return null;
  const twr = num(b.thrust_to_weight) ? b.thrust_to_weight : null;
  const off = num(b.cog_offset_xy_m) ? b.cog_offset_xy_m : 0;
  const lvl = cogLevel(off, b.cog_limit_m);
  return {
    mass: `${fmt(num(b.total_mass_g) ? b.total_mass_g / 1000 : null, 2)} kg`,
    twr: twr != null ? fmt(twr, 1) + '×' : 'Surface',
    twrCls: twr == null ? '' : twr < 1.3 ? 'bad' : twr < 1.8 ? 'meh' : '',
    cog: `${Math.round(off * 1000)} mm`,
    cogCls: lvl === 'error' ? 'bad' : lvl === 'warn' ? 'meh' : '',
    limit: num(b.cog_limit_m) ? `${Math.round(b.cog_limit_m * 1000)} mm` : '',
    endurance: num(b.est_endurance_min) ? '~' + Math.round(b.est_endurance_min) + ' min' : '–',
  };
}

export function preArmView(pa) {
  if (!pa || typeof pa !== 'object') return null;
  const v = PRE_ARM[pa.status] || { cls: 'info', label: String(pa.status || 'PRE-ARM').replace(/_/g, ' ').toUpperCase() };
  const checks = (Array.isArray(pa.checks) ? pa.checks : []).filter((c) => c && typeof c === 'object');
  const pass = checks.filter((c) => c.status === 'pass').reduce((n) => n + 1, 0);
  return { ...v, status: pa.status, checks, pass };
}

const VRANK = { NOMINAL: 0, WARN: 1, ADAPTER_NEEDED: 2, ISSUES_FOUND: 3 };
const TREND = { IMPROVED: { cls: 'ok', label: 'IMPROVED' }, REGRESSED: { cls: 'err', label: 'REGRESSED' }, UNCHANGED: { cls: 'mute', label: 'UNCHANGED' } };

// ---------- static check vs flight run ----------
const finite3 = (v) => Array.isArray(v) && count(v) >= 3 && num(v[0]) && num(v[1]) && num(v[2]);
const v3 = (v) => (finite3(v) ? [v[0], v[1], v[2]] : null);
const tally = (list, pred) => list.reduce((n, x) => n + (pred(x) ? 1 : 0), 0);

// 3D travel along the reported pose track, in metres.
export function pathLength(frames) {
  let d = 0, prev = null;
  for (const f of Array.isArray(frames) ? frames : []) {
    const p = v3(f?.real_xyz_m);
    if (!p) continue;
    if (prev) d += dist(prev, p);
    prev = p;
  }
  return d;
}

// A bench / static inspection run. Its drift is never compared against a flight run.
export function isStaticRun(r) {
  if (!r || typeof r !== 'object') return false;
  if (r.is_static_check === true || r.run_kind === 'static_check' || r.run_comparison?.is_static_check === true || r.source === 'rig_inspection') return true;
  if (!Array.isArray(r.frames)) return false;
  const F = r.frames.filter((f) => finite3(f?.real_xyz_m));
  return count(F) <= 1 || pathLength(F) < 0.05;
}

export function iterationHtml(diff, run = null) {
  if (!diff || typeof diff !== 'object') return '';
  const changes = (Array.isArray(diff.rig_changes) ? diff.rig_changes : []).filter((c) => typeof c === 'string' && c.trim());
  const oc = diff.outcome_changes && typeof diff.outcome_changes === 'object' ? diff.outcome_changes : null;
  const rev = (n) => (num(n) ? String(n) : '?');
  const shown = changes.slice(0, 4);
  const more = count(changes) - count(shown);
  const list = count(shown) ? `<ul class="ichanges">${shown.map((c) => `<li>${esc(c.replace(/\s*->\s*/g, ' → '))}</li>`).join('')}${more > 0 ? `<li class="more">+${more} more rig change${more === 1 ? '' : 's'}</li>` : ''}</ul>` : '';
  const head = (pill) => `<div class="bhead"><span class="bk">ITERATION · REV ${esc(rev(diff.from_revision))} → REV ${esc(rev(diff.to_revision))}</span>${pill}</div>`;
  // A bench / static run has no flight trajectory: never show IMPROVED / REGRESSED or a drift delta.
  if (diff.comparison_status === 'STATIC_CHECK' || diff.comparison_status === 'BASELINE_STATIC' || diff.comparable_drift === false || isStaticRun(run)) {
    const why = run?.run_comparison?.reason || 'A static inspection or bench run is excluded from flight trajectory drift comparison.';
    return `<section class="iter static" aria-label="Iteration diff">
    ${head('<span class="mpill cyan">STATIC CHECK</span>')}
    ${list}
    <div class="iout"><div class="irow muted" title="${esc(why)}"><span>Bench / static run — flight drift comparison N/A</span></div></div>
  </section>`;
  }
  const moved = !!oc && (oc.from_verdict !== oc.to_verdict || oc.from_max_divergence_m !== oc.to_max_divergence_m || oc.from_safety_blocks !== oc.to_safety_blocks);
  if (!count(changes) && !moved && diff.from_revision === diff.to_revision) return '';
  let trend = TREND[diff.comparison_status] || null;
  if (!trend && oc) {
    const a = VRANK[oc.from_verdict], b = VRANK[oc.to_verdict];
    const d = num(a) && num(b) && a !== b ? a - b
      : num(oc.from_max_divergence_m) && num(oc.to_max_divergence_m) && Math.abs(oc.from_max_divergence_m - oc.to_max_divergence_m) > 1e-3 ? oc.from_max_divergence_m - oc.to_max_divergence_m
      : num(oc.from_safety_blocks) && num(oc.to_safety_blocks) ? oc.from_safety_blocks - oc.to_safety_blocks : 0;
    if (d > 0) trend = TREND.IMPROVED;
    else if (d < 0) trend = TREND.REGRESSED;
  }
  const vp = (v) => { const x = VERDICT[v] || { cls: 'info', label: String(v || '–') }; return `<span class="pill ${x.cls}">${esc(x.label)}</span>`; };
  const rows = [];
  if (oc && (num(oc.from_max_divergence_m) || num(oc.to_max_divergence_m))) {
    const better = num(oc.from_max_divergence_m) && num(oc.to_max_divergence_m) ? (oc.to_max_divergence_m < oc.from_max_divergence_m ? 'ok' : oc.to_max_divergence_m > oc.from_max_divergence_m ? 'bad' : '') : '';
    rows.push(`<div class="irow ${better}"><b>Max Δ ${fmt(oc.from_max_divergence_m, 2)} m → ${fmt(oc.to_max_divergence_m, 2)} m</b></div>`);
  }
  if (oc && (oc.from_verdict || oc.to_verdict)) rows.push(`<div class="irow verdict">${vp(oc.from_verdict)}<i>→</i>${vp(oc.to_verdict)}</div>`);
  if (oc && (oc.from_safety_blocks || oc.to_safety_blocks)) rows.push(`<div class="irow"><span>Guard blocks</span><b>${fmt(oc.from_safety_blocks, 0)} → ${fmt(oc.to_safety_blocks, 0)}</b></div>`);
  return `<section class="iter" aria-label="Iteration diff">
    ${head(trend ? `<span class="mpill ${trend.cls}">${trend.label}</span>` : '')}
    ${list}
    ${count(rows) ? `<div class="iout">${rows.join('')}</div>` : ''}
  </section>`;
}

// ---------- UxV review: Agent ERC/DRC (automated) vs Human Sign-Off ----------
// The headless reports (`drc_report`, `qgc_diff`, `rev_diff`, `bench_sheet`,
// `human_signoff_checklist`) are used as-is when the run carries them. Older bundles get a
// deterministic fallback from the rig, its pre-arm checks, catalog geometry and the FC
// export; a fallback never reports a pass it could not measure (it stays `pending`).

export const DRC_CLI = 'PYTHONPATH=python python3 -m musubi_bench.cli --drc --json';
export const DRC_RULES = [
  { id: 'rotor_mount_clearance', label: 'Rotor & mount clearance', pre: 'clearance' },
  { id: 'mass_cog_thrust', label: 'Mass, CoG & thrust', pre: 'balance' },
  { id: 'bus_port_conflict', label: 'UART / I2C / CAN ports', pre: 'ports' },
  { id: 'frame_param_completeness', label: 'FLU ↔ FRD sync', pre: 'fc_sync' },
  { id: 'sensor_fov_occlusion', label: 'GNSS sky cone & FOV occlusion' },
  { id: 'compass_magnetic_keepout', label: 'Compass magnetic keep-out' },
];
export const DRC_PILL = {
  pass: { cls: 'ok', label: 'DRC PASS' },
  warn: { cls: 'warn', label: 'DRC WARN' },
  fail: { cls: 'err', label: 'DRC FAIL' },
  pending: { cls: 'info', label: 'DRC PENDING' },
};
const RULE_DOT = { pass: 'ok', warn: 'warn', fail: 'err', pending: 'silent' };
const ruleStatus = (s) => (s === 'pass' || s === 'warn' || s === 'fail' ? s : s === 'error' ? 'fail' : 'pending');
const worst = (list) => (list.includes('fail') ? 'fail' : list.includes('warn') ? 'warn' : list.includes('pending') ? 'pending' : 'pass');
const mm = (m) => Math.round(m * 10000) / 10;

function normCone(c) {
  const origin = v3(c?.origin_xyz_m), axis = v3(c?.axis_xyz);
  if (!origin || !axis || !num(c.half_angle_deg) || !num(c.range_m) || c.range_m <= 0 || Math.hypot(axis[0], axis[1], axis[2]) < 1e-9) return null;
  return {
    part_id: String(c.part_id || ''), kind: String(c.kind || 'sky_cone'), origin, axis: unit(axis),
    half: Math.min(Math.max(c.half_angle_deg, 1), 89), range: c.range_m, status: ruleStatus(c.status),
    occlusion: num(c.occlusion_pct) ? c.occlusion_pct : 0,
    occluders: (Array.isArray(c.occluding_parts) ? c.occluding_parts : []).map(String),
  };
}

function normKeepout(k) {
  const center = v3(k?.center_xyz_m);
  const r = num(k?.keepout_radius_m) ? k.keepout_radius_m : num(k?.keepout_radius_mm) ? k.keepout_radius_mm / 1000 : null;
  if (!center || !r || r <= 0) return null;
  const measured = num(k.measured_distance_mm) ? k.measured_distance_mm : num(k.measured_distance_m) ? mm(k.measured_distance_m) : null;
  return {
    part_id: String(k.compass_part_id || ''), role: String(k.compass_role || ''), center, radius: r, limitMm: mm(r),
    measuredMm: measured, source: k.nearest_source_id ? String(k.nearest_source_id) : null, status: ruleStatus(k.status),
  };
}

// Axis-aligned part boxes (mount ± catalog half extents) for the Studio estimate.
function partBoxes(rig, catalog) {
  const out = [];
  for (const p of Array.isArray(rig?.parts) ? rig.parts : []) {
    const def = catalog?.part_defs?.[p?.kind] || null;
    const h = v3(def?.half_extents_m), m = v3(p?.mount_xyz_m);
    if (!h || !m || !p.part_id) continue;
    out.push({ p, def, half: h, m, lo: [m[0] - h[0], m[1] - h[1], m[2] - h[2]], hi: [m[0] + h[0], m[1] + h[1], m[2] + h[2]] });
  }
  return out;
}

function rayHitsBox(o, d, lo, hi, tmax) {
  let t0 = 1e-6, t1 = tmax;
  for (let k = 0; k < 3; k++) {
    if (Math.abs(d[k]) < 1e-12) {
      if (o[k] < lo[k] || o[k] > hi[k]) return false;
      continue;
    }
    let a = (lo[k] - o[k]) / d[k], b = (hi[k] - o[k]) / d[k];
    if (a > b) [a, b] = [b, a];
    t0 = Math.max(t0, a);
    t1 = Math.min(t1, b);
    if (t0 > t1) return false;
  }
  return true;
}

// Catalog part families (the Agent DRC classifies by the same prefixes).
const hasPrefix = (kind, list) => list.some((x) => String(kind || '').startsWith(x));
const SKY_KINDS = ['gnss', 'rtk_antenna', 'gnss_rtk_dualband'];
const isSkySensor = (kind) => SKY_KINDS.includes(kind) || hasPrefix(kind, ['gnss_', 'rtk_', 'usbl_transponder']);
const isExternalMag = (kind) => SKY_KINDS.includes(kind) || hasPrefix(kind, ['gnss_', 'rtk_', 'compass_']);
const isScanner360 = (kind) => String(kind || '').startsWith('proximity') || String(kind || '').endsWith('_360');
const isBoardMag = (kind) => ['flight_controller', 'fc_h7_redundant', 'imu'].includes(kind) || hasPrefix(kind, ['fc_', 'imu_', 'ins_', 'ahrs_', 'rov_navigator']);
// 360-degree LiDAR scan band (degrees of elevation) and reach of the horizon ring.
const RING_BAND = [-10, 25], RING_RANGE = 0.45;
const CONE_NAME = { sky_cone: 'sky cone', horizon_ring: '360° ring' };
export const coneName = (kind) => CONE_NAME[kind] || 'FOV';

// Fixed ray bundle (axis + 3 rings x 16) through a cone, or an azimuth x elevation grid around a
// 360-degree LiDAR's scan band; returns blocked % and the blockers.
function coneOcclusion(origin, axis, halfDeg, range, boxes, selfId, ringBand = null) {
  const ref = Math.abs(axis[2]) < 0.9 ? [0, 0, 1] : [1, 0, 0];
  const u = unit(cross(ref, axis)), w = cross(axis, u);
  const rays = ringBand ? [] : [axis];
  if (ringBand) {
    for (let j = 0; j < 4; j++) {
      const el = ((ringBand[0] + ((ringBand[1] - ringBand[0]) * (j + 0.5)) / 4) * Math.PI) / 180;
      for (let i = 0; i < 32; i++) {
        const a = (i / 32) * Math.PI * 2, c = Math.cos(el);
        rays.push(unit([0, 1, 2].map((k) => axis[k] * Math.sin(el) + u[k] * Math.cos(a) * c + w[k] * Math.sin(a) * c)));
      }
    }
  }
  for (let ring = 1; ring <= (ringBand ? 0 : 3); ring++) {
    const th = (halfDeg * ring * Math.PI) / (3 * 180);
    for (let i = 0; i < 16; i++) {
      const a = (i / 16) * Math.PI * 2;
      rays.push(unit(add(add([axis[0] * Math.cos(th), axis[1] * Math.cos(th), axis[2] * Math.cos(th)], [u[0] * Math.cos(a) * Math.sin(th), u[1] * Math.cos(a) * Math.sin(th), u[2] * Math.cos(a) * Math.sin(th)]), [w[0] * Math.sin(a) * Math.sin(th), w[1] * Math.sin(a) * Math.sin(th), w[2] * Math.sin(a) * Math.sin(th)])));
    }
  }
  const who = new Set();
  let blocked = 0;
  for (const d of rays) {
    let hit = false;
    for (const b of boxes) {
      if (b.p.part_id === selfId || !rayHitsBox(origin, d, b.lo, b.hi, range)) continue;
      hit = true;
      who.add(b.p.part_id);
    }
    if (hit) blocked++;
  }
  return { pct: Math.round((blocked / count(rays)) * 1000) / 10, who: [...who].sort() };
}

function estimateCones(boxes) {
  const out = [];
  for (const b of boxes) {
    const { p, def, half, m } = b;
    const sv = def?.sensor_volume?.kind || null;
    const fov = num(p.fov_deg) ? p.fov_deg : num(def?.sensor_volume?.default_fov_deg) ? def.sensor_volume.default_fov_deg : null;
    let spec = null;
    if (isSkySensor(p.kind)) spec = { kind: 'sky_cone', off: [0, 0, half[2]], ax: [0, 0, 1], half: 65, range: 0.35 };
    else if (p.kind === 'optical_flow' || sv === 'downward_beam') spec = { kind: 'downward_cone', off: [0, 0, -half[2]], ax: [0, 0, -1], half: (fov ?? 42) / 2, range: 0.3 };
    else if (isScanner360(p.kind) || (def?.category === 'perception' && (sv === 'dome' || sv === 'disc' || (fov ?? 0) >= 180))) spec = { kind: 'horizon_ring', off: [0, 0, half[2] * 0.5], ax: [0, 0, 1], half: 90 - RING_BAND[0], range: RING_RANGE, band: RING_BAND };
    else if (sv === 'frustum' || sv === 'cone') spec = { kind: 'frustum', off: [half[0], 0, 0], ax: [1, 0, 0], half: Math.min((fov ?? 60) / 2, 45), range: 0.35 };
    if (!spec) continue;
    const R = rpyMatrix(p.mount_rpy_deg || [0, 0, 0]);
    const origin = add(m, xformDir(R, spec.off)), axis = unit(xformDir(R, spec.ax));
    const occ = coneOcclusion(origin, axis, spec.half, spec.range, boxes, p.part_id, spec.band || null);
    out.push({
      part_id: p.part_id, kind: spec.kind, origin, axis, half: spec.half, range: spec.range,
      status: occ.pct > 15 ? 'fail' : occ.pct > 0 ? 'warn' : 'pass', occlusion: occ.pct, occluders: occ.who,
    });
  }
  return out;
}

const isHighCurrent = (b) => {
  const bind = String(b.p.binding || '');
  return b.p.kind === 'battery' || b.def?.bus_kind === 'power' || bind.startsWith('power:') || bind.startsWith('smbus:') || (num(b.def?.power_w) && b.def.power_w >= 25);
};

// Active magnetometers (external GNSS mags, else the FC / IMU) vs the nearest high-current box.
function estimateKeepouts(boxes) {
  const ext = boxes.filter((b) => isExternalMag(b.p.kind));
  const mags = count(ext) ? ext : boxes.filter((b) => isBoardMag(b.p.kind));
  const src = boxes.filter(isHighCurrent);
  const out = [];
  for (const g of mags) {
    let best = null;
    for (const s of src) {
      if (s.p.part_id === g.p.part_id) continue;
      const q = [0, 1, 2].map((k) => Math.min(Math.max(g.m[k], s.lo[k]), s.hi[k]));
      const d = dist(g.m, q);
      if (!best || d < best.d || (d === best.d && s.p.part_id < best.id)) best = { d, id: s.p.part_id };
    }
    if (!best) continue;
    const measured = mm(best.d);
    out.push({
      part_id: g.p.part_id, role: count(ext) ? 'external_gnss_mag' : 'internal_fc_mag', center: g.m, radius: 0.1, limitMm: 100,
      measuredMm: measured, source: best.id, status: measured < 100 ? 'fail' : measured < 125 ? 'warn' : 'pass',
    });
  }
  return out;
}

function estimateRule(d, cones, keepouts, label) {
  if (d.id === 'sensor_fov_occlusion') {
    if (!count(cones)) return { status: 'pass', detail: 'No GNSS antenna or FOV sensor on this rig to occlude.' };
    const bad = cones.filter((c) => c.status !== 'pass').sort((a, b) => b.occlusion - a.occlusion);
    if (!count(bad)) return { status: 'pass', detail: `${count(cones)} sky / FOV cone${count(cones) === 1 ? '' : 's'} clear of every mounted part.` };
    const c = bad[0];
    return { status: worst(bad.map((x) => x.status)), detail: `${label(c.part_id)} ${coneName(c.kind)} ${fmt(c.occlusion, 1)}% occluded by ${c.occluders.map(label).join(', ')}.` };
  }
  if (!count(keepouts)) return { status: 'pass', detail: 'No magnetometer near a modeled high-current part.' };
  const k = keepouts.slice().sort((a, b) => a.measuredMm - b.measuredMm)[0];
  return { status: worst(keepouts.map((x) => x.status)), detail: `${label(k.part_id)} is ${fmt(k.measuredMm, 1)} mm from ${label(k.source)} (keep-out ${fmt(k.limitMm, 0)} mm).` };
}

export function drcView(run, catalog = null) {
  const rep = run?.drc_report && typeof run.drc_report === 'object' && Array.isArray(run.drc_report.rules) ? run.drc_report : null;
  const parts = Array.isArray(run?.rig?.parts) ? run.rig.parts : null;
  if (!rep && !parts) return null;
  const label = (id) => (parts || []).find((p) => p?.part_id === id)?.label || id || '–';
  let rules, cones, keepouts;
  if (rep) {
    const byId = new Map(rep.rules.filter((r) => r && typeof r === 'object' && r.rule_id).map((r) => [String(r.rule_id), r]));
    const row = (id, short, r) => ({ id, label: short, full: String(r?.label || short), status: r ? ruleStatus(r.status) : 'pending', detail: r ? String(r.detail || '') : 'Not in this DRC report.' });
    rules = DRC_RULES.map((d) => row(d.id, d.label, byId.get(d.id)));
    for (const [id, r] of byId) if (!DRC_RULES.some((d) => d.id === id)) rules.push(row(id, String(r.label || id), r));
    const ov = rep.overlays && typeof rep.overlays === 'object' ? rep.overlays : {};
    cones = (Array.isArray(ov.fov_cones) ? ov.fov_cones : []).map(normCone).filter(Boolean);
    keepouts = (Array.isArray(ov.magnetic_keepouts) ? ov.magnetic_keepouts : []).map(normKeepout).filter(Boolean);
  } else {
    const checks = new Map((Array.isArray(run?.pre_arm?.checks) ? run.pre_arm.checks : []).filter((c) => c && typeof c === 'object').map((c) => [c.id, c]));
    const boxes = partBoxes(run.rig, catalog);
    const geo = count(boxes) > 0;
    cones = geo ? estimateCones(boxes) : [];
    keepouts = geo ? estimateKeepouts(boxes) : [];
    rules = DRC_RULES.map((d) => {
      if (d.pre) {
        const c = checks.get(d.pre);
        return { id: d.id, label: d.label, full: String(c?.label || d.label), status: c ? ruleStatus(c.status) : 'pending', detail: c ? String(c.detail || '') : 'No pre-arm evaluation in this bundle.' };
      }
      if (!geo) return { id: d.id, label: d.label, full: d.label, status: 'pending', detail: 'Part geometry unavailable — run the headless DRC.' };
      return { id: d.id, label: d.label, full: d.label, ...estimateRule(d, cones, keepouts, label) };
    });
  }
  const st = rules.map((r) => r.status);
  let status = worst(st);
  if (rep && rep.passed === false) status = 'fail';
  return {
    estimate: !rep, status, pill: DRC_PILL[status], rules,
    pass: tally(st, (s) => s === 'pass'), fail: tally(st, (s) => s === 'fail'), warn: tally(st, (s) => s === 'warn'), pending: tally(st, (s) => s === 'pending'),
    total: count(rules), cli: typeof rep?.cli_command === 'string' && rep.cli_command.trim() ? rep.cli_command.trim() : DRC_CLI,
    cones, keepouts, label,
  };
}

// ---------- QGC parameter diff & [REBOOT] gate ----------
export const QGC_STACKS = [{ id: 'px4', label: 'PX4 .params' }, { id: 'ardupilot', label: 'ArduPilot .param' }];
const REBOOT_PARAMS = new Set(['SENS_BOARD_ROT', 'AHRS_ORIENTATION', 'SYS_AUTOSTART', 'GPS_1_CONFIG', 'GPS_2_CONFIG', 'FRAME_CLASS', 'Q_ENABLE', 'EKF2_GPS_CTRL', 'CAN_P1_DRIVER', 'CAN_P2_DRIVER']);
export const rebootParam = (name) => REBOOT_PARAMS.has(name) || /^SERIAL\d_PROTOCOL$/.test(name);
const PARAM_MEANING = [
  [/^(SENS_BOARD_ROT|AHRS_ORIENTATION)$/, 'Board orientation in the FRD body frame'],
  [/^(EKF2_IMU_POS_|INS_POS\d_)/, 'IMU lever arm (FRD, m)'],
  [/^(EKF2_GPS_POS_|GPS_POS\d_)/, 'GNSS antenna lever arm (FRD, m)'],
  [/^(EKF2_OF_POS_|FLOW_POS_)/, 'Optical-flow lever arm (FRD, m)'],
  [/^RNGFND\d_POS_/, 'Rangefinder lever arm (FRD, m)'],
  [/^(GF_|FENCE_)/, 'Geofence from the Safety Cage'],
  [/^(GPS\d_TYPE|GPS_\d_CONFIG|SER_GPS\d_BAUD|EKF2_GPS_CTRL)$/, 'GNSS receiver port / fusion'],
  [/^SERIAL\d_/, 'UART protocol / baud'],
  [/^(FRAME_CLASS|SYS_AUTOSTART|Q_ENABLE)$/, 'Airframe / vehicle class'],
];
const meaningOf = (name) => PARAM_MEANING.find(([re]) => re.test(name))?.[1] || '';
export const QGC_GUIDE = {
  target: '127.0.0.1:14445',
  links: ['USB CDC', 'SiK Radio', 'UDP 14550'],
  bridge: 'PYTHONPATH=python python3 -m musubi_bridges.cli mavlink-udp --bind 127.0.0.1:14445 --node-unix /tmp/musubi-node.sock',
  studio: 'PYTHONPATH=python python3 -m musubi_bench.cli --node /tmp/musubi-node.sock',
  steps: [
    'Keep QGroundControl connected as the primary GCS (USB, SiK telemetry or UDP 14550).',
    'In QGC Application Settings → MAVLink, enable MAVLink Forwarding to 127.0.0.1:14445.',
    'Start the receive-only bridge on 127.0.0.1:14445 (egress=0), then open Studio on the node socket.',
  ],
};
export const ATTITUDE_CHECKS = [
  { id: 'pitch_sign', pose: 'Nose UP (+15°)', frd: 'Pitch + (positive)', flu: 'Pitch + (nose up)' },
  { id: 'roll_sign', pose: 'Right wing DOWN (+15°)', frd: 'Roll + (positive)', flu: 'Roll + (right bank)' },
  { id: 'heading_align', pose: 'Rotate nose North → East (90° CW)', frd: 'NED yaw 0° → +90°', flu: 'ENU yaw +90° → 0°' },
];

function attitudeOf(spec) {
  const list = (Array.isArray(spec?.checks) ? spec.checks : []).filter((c) => c && typeof c === 'object' && c.pose);
  return count(list) ? list.map((c) => ({ id: String(c.id || ''), pose: String(c.pose), frd: String(c.expected_frd || ''), flu: String(c.expected_flu || '') })) : ATTITUDE_CHECKS;
}

// Rows from a full FC export (`# comments`, PX4 tab rows or ArduPilot NAME,VALUE rows).
function exportRows(exp, stack) {
  const rows = [];
  for (const line of String(exp?.content || '').split('\n')) {
    const s = line.trim();
    if (!s || s.startsWith('#')) continue;
    const f = stack === 'px4' ? s.split('\t') : s.split(',');
    const name = String((stack === 'px4' ? f[2] : f[0]) || '').trim(), value = String((stack === 'px4' ? f[3] : f[1]) ?? '').trim();
    if (!name || !value) continue;
    rows.push({ parameter: name, old: 'baseline', next: value, reboot: rebootParam(name), meaning: meaningOf(name), part: '' });
  }
  return rows;
}

const BUS_SCHEMES = { serial: 'uart', uart: 'uart', i2c: 'i2c', can: 'can' };

// Serial / I2C / CAN bindings per host; the same binding twice on one host is a conflict.
function uartFallback(rig) {
  const parts = Array.isArray(rig?.parts) ? rig.parts : [];
  const name = (id) => parts.find((p) => p?.part_id === id)?.label || id;
  const out = [];
  for (const p of parts) {
    const bind = String(p?.binding || '');
    const scheme = bind.split(':')[0];
    if (!BUS_SCHEMES[scheme] || !p.connected_to) continue;
    const q = /[?&]baud=(\d+)/.exec(bind);
    out.push({ part: String(p.label || p.part_id), host: String(name(p.connected_to)), bus: BUS_SCHEMES[scheme], port: bind.slice(scheme.length + 1).replace(/^\/\//, '').replace(/\?.*$/, '') || bind, baud: q ? Number(q[1]) : null, conflict: false, detail: '', key: p.connected_to + '|' + bind });
  }
  const conflicts = [];
  for (const a of out) {
    const twin = out.find((b) => b !== a && b.key === a.key);
    if (!twin) continue;
    a.conflict = true;
    a.detail = `${a.port} is also bound by ${twin.part} on ${a.host}`;
    if (out.indexOf(a) < out.indexOf(twin)) conflicts.push(`${a.part} and ${twin.part} share ${a.port} on ${a.host}`);
  }
  return { uart: out, conflicts };
}

// rigExports: { px4, ardupilot } -> FC export response, 'loading', or { error }.
export function qgcDiffView(run, rigExports = {}, stackPref = null) {
  const qd = run?.qgc_diff && typeof run.qgc_diff === 'object' ? run.qgc_diff : null;
  const isStack = (s) => QGC_STACKS.some((x) => x.id === s);
  const stack = isStack(stackPref) ? stackPref : isStack(qd?.active_stack) ? qd.active_stack : 'px4';
  if (qd) {
    const st = qd.stacks?.[stack] && typeof qd.stacks[stack] === 'object' ? qd.stacks[stack] : null;
    const reboots = new Set((Array.isArray(qd.reboot_params) ? qd.reboot_params : []).map(String));
    const src = Array.isArray(st?.rows) && count(st.rows) ? st.rows : (Array.isArray(qd.rows) ? qd.rows : []).filter((r) => r?.stack === stack);
    const rows = src.filter((r) => r && typeof r === 'object' && r.parameter).map((r) => ({
      parameter: String(r.parameter),
      old: String(r.old_display ?? (r.old_value == null ? 'stock / rev-base' : r.old_value)),
      next: String(r.new_display ?? r.new_value ?? ''),
      reboot: r.reboot_required === true || reboots.has(String(r.parameter)),
      meaning: String(r.meaning || ''), part: String(r.part_id || ''),
    }));
    const uart = (Array.isArray(qd.uart_allocations) ? qd.uart_allocations : []).filter((a) => a && typeof a === 'object').map((a) => ({
      part: String(a.part_label || a.part_id || ''), host: String(a.host_id || ''), bus: String(a.bus || ''), port: String(a.port_label || a.binding || ''),
      baud: num(a.baud) ? a.baud : null, conflict: a.conflict === true, detail: a.conflict_detail ? String(a.conflict_detail) : '',
    }));
    const conflicts = (Array.isArray(qd.port_conflicts) ? qd.port_conflicts : []).map((c) => (typeof c === 'string' ? c : String(c?.detail || c?.title || c?.message || 'Port / bus conflict')));
    const fg = qd.forwarding_guide && typeof qd.forwarding_guide === 'object' ? qd.forwarding_guide : {};
    const strs = (v, d) => (Array.isArray(v) && count(v) ? v.map(String) : d);
    const rebootCount = num(st?.reboot_count) ? st.reboot_count : tally(rows, (r) => r.reboot);
    return {
      source: 'report', stack, rows, uart, conflicts, loading: false, error: '',
      rebootCount, changedCount: num(st?.changed_count) ? st.changed_count : count(rows),
      rebootRequired: st?.reboot_required === true || (st == null && qd.reboot_required === true) || rebootCount > 0,
      patch: typeof st?.patch_content === 'string' && st.patch_content.trim() ? { content: st.patch_content, filename: String(st.filename || `qgc-diff-${stack}.txt`) } : null,
      guide: {
        target: String(fg.qgc_forwarding_target || QGC_GUIDE.target), links: strs(fg.qgc_primary_links, QGC_GUIDE.links),
        bridge: String(fg.bridge_command || QGC_GUIDE.bridge), studio: String(fg.studio_command || QGC_GUIDE.studio), steps: strs(fg.steps, QGC_GUIDE.steps),
      },
      attitude: attitudeOf(qd.props_off_attitude_spec),
    };
  }
  const exp = rigExports?.[stack];
  const ready = exp && typeof exp === 'object' && typeof exp.content === 'string';
  const rows = ready ? exportRows(exp, stack) : [];
  const { uart, conflicts } = uartFallback(run?.rig);
  const rebootCount = tally(rows, (r) => r.reboot);
  return {
    source: 'export', stack, rows, uart, conflicts, loading: !ready && !exp?.error, error: exp?.error ? String(exp.error) : '',
    rebootCount, changedCount: count(rows), rebootRequired: rebootCount > 0, patch: null, guide: QGC_GUIDE, attitude: ATTITUDE_CHECKS,
  };
}

// ---------- Rev N -> Rev N+1 placement diff ----------
const GHOST_CHANGES = new Set(['moved', 'rotated', 'moved_and_rotated', 'removed']);
const angDelta = (a, b) => (a && b ? [0, 1, 2].map((k) => ((((b[k] - a[k]) % 360) + 540) % 360) - 180) : [0, 0, 0]);

function normPartDiff(d) {
  if (!d || typeof d !== 'object' || !d.part_id || typeof d.change !== 'string') return null;
  const from = v3(d.from_xyz_m), to = v3(d.to_xyz_m);
  const fromRpy = v3(d.from_rpy_deg) || [0, 0, 0], toRpy = v3(d.to_rpy_deg) || [0, 0, 0];
  const distMm = num(d.distance_mm) ? d.distance_mm : from && to ? mm(dist(from, to)) : 0;
  const dRpy = v3(d.delta_rpy_deg) || angDelta(fromRpy, toRpy);
  return {
    part_id: String(d.part_id), kind: String(d.kind || 'generic'), label: String(d.label || d.part_id), change: d.change,
    from, to, fromRpy, toRpy, distMm, dRpy, rotDeg: Math.max(Math.abs(dRpy[0]), Math.abs(dRpy[1]), Math.abs(dRpy[2])),
    ghost: !!from && GHOST_CHANGES.has(d.change), arrow: !!from && !!to && d.change !== 'removed' && d.change !== 'rotated' && distMm > 0.5,
  };
}

// Part-by-part diff of two rigs (body frame, metres) for bundles without `rev_diff`.
function rigDiff(a, b) {
  const pa = new Map((a?.parts || []).filter((p) => p?.part_id).map((p) => [p.part_id, p]));
  const pb = new Map((b?.parts || []).filter((p) => p?.part_id).map((p) => [p.part_id, p]));
  const out = [];
  for (const [id, p] of pa) {
    const q = pb.get(id);
    const from = v3(p.mount_xyz_m), fromRpy = v3(p.mount_rpy_deg) || [0, 0, 0];
    if (!q) { out.push({ part_id: id, kind: p.kind, label: p.label, change: 'removed', from_xyz_m: from, from_rpy_deg: fromRpy }); continue; }
    const to = v3(q.mount_xyz_m), toRpy = v3(q.mount_rpy_deg) || [0, 0, 0];
    const moved = !!from && !!to && dist(from, to) > 0.0005;
    const rotated = angDelta(fromRpy, toRpy).some((x) => Math.abs(x) > 0.1);
    if (moved || rotated) out.push({ part_id: id, kind: q.kind, label: q.label, change: moved && rotated ? 'moved_and_rotated' : moved ? 'moved' : 'rotated', from_xyz_m: from, to_xyz_m: to, from_rpy_deg: fromRpy, to_rpy_deg: toRpy });
  }
  for (const [id, q] of pb) if (!pa.has(id)) out.push({ part_id: id, kind: q.kind, label: q.label, change: 'added', to_xyz_m: v3(q.mount_xyz_m), to_rpy_deg: v3(q.mount_rpy_deg) || [0, 0, 0] });
  return out;
}

export function revDiffView(run, compareRun = null) {
  const rd = run?.rev_diff && typeof run.rev_diff === 'object' ? run.rev_diff : null;
  const rig = run?.rig || null;
  const toRev = num(rd?.to_revision) ? rd.to_revision : num(rig?.revision_num) ? rig.revision_num : null;
  let raw = [], fromRev = num(rd?.from_revision) ? rd.from_revision : null, source = 'none', cog = null;
  if (rd) {
    raw = Array.isArray(rd.part_diffs) ? rd.part_diffs : [];
    source = 'report';
    const cd = rd.cog_diff && typeof rd.cog_diff === 'object' ? rd.cog_diff : null;
    if (cd && num(cd.delta_mm)) cog = { deltaMm: cd.delta_mm, from: v3(cd.from_xyz_m), to: v3(cd.to_xyz_m) };
  } else if (Array.isArray(compareRun?.rig?.parts) && rig && (compareRun.rig.rig_id !== rig.rig_id || compareRun.rig.revision_num !== rig.revision_num)) {
    raw = rigDiff(compareRun.rig, rig);
    fromRev = num(compareRun.rig.revision_num) ? compareRun.rig.revision_num : null;
    source = 'compare';
  }
  const diffs = raw.map(normPartDiff).filter(Boolean);
  const hasDiff = (rd ? rd.has_diff !== false : true) && count(diffs) > 0;
  return {
    source, hasDiff, fromRev: fromRev ?? (num(toRev) && toRev > 1 ? toRev - 1 : null), toRev, diffs, cog,
    ghosts: diffs.filter((d) => d.ghost), moved: tally(diffs, (d) => d.change !== 'added' && d.change !== 'removed'),
  };
}

export const revTag = (rv) => `Rev ${num(rv?.fromRev) ? rv.fromRev : 'N'}→${num(rv?.toRev) ? rv.toRev : 'N+1'}`;

export function revChangeText(d) {
  const rot = d.rotDeg > 0.05 ? `${fmt(d.rotDeg, 1)}°` : '';
  if (d.change === 'removed') return 'removed';
  if (d.change === 'added') return 'added';
  if (d.change === 'rotated') return `Δ ${rot}`;
  return `Δ ${Math.round(d.distMm)} mm${d.change === 'moved_and_rotated' && rot ? ` · ${rot}` : ''}`;
}

// ---------- 1-page bench wiring & caliper sheet ----------
const PROPS_OFF = [
  { id: 'caliper_offsets', label: 'Caliper offsets (±5 mm vs sheet) & fasteners torqued' },
  { id: 'harness_strain', label: 'Harness slack, connector locks & FC anti-vibration pad clearance' },
  { id: 'compass_keepout', label: 'High-current battery / ESC leads clear the compass keep-out zone' },
  { id: 'attitude_pitch_roll', label: 'Props OFF: Nose up = Pitch +, Right bank = Roll + in QGC' },
  { id: 'heading_ned_enu', label: 'Props OFF: North / East 90° heading matches the QGC compass & GNSS' },
];
const r1 = (x) => Math.round(x * 10) / 10;
const slug = (s) => String(s || 'rig').toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '') || 'rig';

function orientationText(rpy) {
  const [r, p, y] = rpy.map((x) => Math.round(x));
  const dir = Math.abs(p) >= 60 ? (p > 0 ? 'Up +Z' : 'Down −Z') : Math.abs(y) < 45 ? 'Fwd +X' : Math.abs(y) > 135 ? 'Aft −X' : y > 0 ? 'Left +Y' : 'Right −Y';
  return `${dir} (${r}, ${p}, ${y}°)`;
}

function sheetFallback(run, catalog, qgc) {
  const rig = run?.rig;
  const parts = (Array.isArray(rig?.parts) ? rig.parts : []).filter((p) => p?.part_id);
  const fc = parts.find((p) => (p.kind === 'flight_controller' || p.kind === 'fc_h7_redundant') && v3(p.mount_xyz_m));
  const ref = fc ? v3(fc.mount_xyz_m) : [0, 0, 0];
  const def = (k) => catalog?.part_defs?.[k] || null;
  const name = (id) => parts.find((p) => p.part_id === id)?.label || id;
  const caliper = parts.map((p) => {
    const m = v3(p.mount_xyz_m) || [0, 0, 0], rpy = v3(p.mount_rpy_deg) || [0, 0, 0];
    const mg = def(p.kind)?.mass_g;
    return { part_id: p.part_id, label: String(p.label || p.part_id), kind: String(p.kind || ''), x: r1((m[0] - ref[0]) * 1000), y: r1((m[1] - ref[1]) * 1000), z: r1((m[2] - ref[2]) * 1000), orientation: orientationText(rpy), mass: num(mg) ? mg : null };
  });
  // Only GNSS receivers wired to the FC map to GPS{n} port parameters; nothing else is guessed.
  const fcGnss = parts.filter((p) => (p.kind === 'gnss' || p.kind === 'rtk_antenna' || p.kind === 'gnss_rtk_dualband') && fc && p.connected_to === fc.part_id).map((p) => p.part_id);
  const wiring = parts.filter((p) => p.connected_to).map((p) => {
    const bind = String(p.binding || '');
    const scheme = bind.split(':')[0];
    const q = /[?&]baud=(\d+)/.exec(bind);
    const bus = BUS_SCHEMES[scheme] || scheme || String(def(p.kind)?.bus_kind || '');
    const n = fcGnss.indexOf(p.part_id) + 1;
    const re = n ? new RegExp(`^(GPS${n}_TYPE|GPS_${n}_CONFIG|SER_GPS${n}_BAUD)$`) : null;
    const ps = re ? qgc.rows.filter((r) => re.test(r.parameter)).map((r) => `${r.parameter}=${r.next}`) : [];
    return { host: `${name(p.connected_to)} : ${bus.toUpperCase() || '—'}`, device: String(p.label || p.part_id), bus, binding: bind, addr: q ? `${q[1]} bps` : scheme === 'i2c' ? bind.slice(6) : '—', params: count(ps) ? ps.join(', ') : '—' };
  });
  const b = rig?.budget || {};
  const cog = v3(b.cog_xyz_m);
  return {
    source: 'estimate', rigName: String(rig?.name || run?.title || 'Rig'), chassis: String(rig?.chassis || ''), rev: num(rig?.revision_num) ? rig.revision_num : null,
    originNote: 'FC center reference [0, 0, 0] FLU (+X Forward, +Y Left, +Z Up)', caliper, wiring,
    cog: cog ? { x: r1((cog[0] - ref[0]) * 1000), y: r1((cog[1] - ref[1]) * 1000), z: r1((cog[2] - ref[2]) * 1000), off: num(b.cog_offset_xy_m) ? r1(b.cog_offset_xy_m * 1000) : null, limit: num(b.cog_limit_m) ? r1(b.cog_limit_m * 1000) : null } : null,
    massG: num(b.total_mass_g) ? b.total_mass_g : null, checks: PROPS_OFF, attitude: qgc.attitude,
    filenameMd: `${slug(rig?.chassis)}-rev${num(rig?.revision_num) ? rig.revision_num : 1}-bench-sheet.md`,
    filenameHtml: `${slug(rig?.chassis)}-rev${num(rig?.revision_num) ? rig.revision_num : 1}-bench-sheet.html`,
    markdown: null, html: null,
  };
}

export function benchSheetView(run, catalog = null, qgc = null) {
  const q = qgc || qgcDiffView(run);
  const bs = run?.bench_sheet && typeof run.bench_sheet === 'object' ? run.bench_sheet : null;
  if (!bs) {
    if (!Array.isArray(run?.rig?.parts)) return null;
    const v = sheetFallback(run, catalog, q);
    return { ...v, markdown: benchSheetMarkdown(v), html: benchSheetHtmlDoc(v) };
  }
  const t = bs.target_cog_mm && typeof bs.target_cog_mm === 'object' ? bs.target_cog_mm : null;
  const nb = (x) => (num(x) ? x : null);
  const v = {
    source: 'report', rigName: String(bs.rig_name || run?.rig?.name || 'Rig'), chassis: String(bs.chassis || ''), rev: nb(bs.revision_num),
    originNote: String(bs.origin_note || 'FC center reference [0, 0, 0] FLU'),
    caliper: (Array.isArray(bs.caliper_rows) ? bs.caliper_rows : []).filter((r) => r && typeof r === 'object').map((r) => ({
      part_id: String(r.part_id || ''), label: String(r.label || r.part_id || ''), kind: String(r.kind || ''), x: nb(r.fwd_x_mm), y: nb(r.left_y_mm), z: nb(r.up_z_mm),
      orientation: String(r.orientation_arrow || ''), mass: nb(r.mass_g),
    })),
    wiring: (Array.isArray(bs.wiring_matrix) ? bs.wiring_matrix : []).filter((r) => r && typeof r === 'object').map((r) => ({
      host: String(r.host_port || ''), device: String(r.device_label || r.device_id || ''), bus: String(r.bus || ''), binding: String(r.binding || ''), addr: String(r.address_or_baud || '—'), params: String(r.qgc_params || '—'),
    })),
    cog: t ? { x: nb(t.x_mm), y: nb(t.y_mm), z: nb(t.z_mm), off: nb(t.xy_offset_mm), limit: nb(t.xy_limit_mm) } : null,
    massG: nb(bs.total_mass_g),
    checks: (Array.isArray(bs.props_off_checks) && count(bs.props_off_checks) ? bs.props_off_checks : PROPS_OFF).filter((c) => c && c.label).map((c) => ({ id: String(c.id || ''), label: String(c.label) })),
    attitude: q.attitude,
    filenameMd: String(bs.filename_md || 'bench-sheet.md'), filenameHtml: String(bs.filename_html || 'bench-sheet.html'),
  };
  return {
    ...v,
    markdown: typeof bs.markdown === 'string' && bs.markdown.trim() ? bs.markdown : benchSheetMarkdown(v),
    html: typeof bs.html === 'string' && bs.html.trim() ? bs.html : benchSheetHtmlDoc(v),
  };
}

const cell = (x, d = 1) => (num(x) ? fmt(x, d) : '—');
const mdc = (s) => String(s ?? '').replace(/\|/g, '\\|').replace(/\n/g, ' ');

export function benchSheetMarkdown(v) {
  const L = [`# 1-Page Bench Wiring & Caliper Sheet`, '', `**${mdc(v.rigName)}** · ${mdc(v.chassis)}${num(v.rev) ? ` · Rev ${v.rev}` : ''}${num(v.massG) ? ` · ${cell(v.massG, 0)} g` : ''}`, '', `> ${v.originNote}`, '',
    '## FC [0, 0, 0] FLU Caliper Offset Table', '', '| Part | Fwd +X mm | Left +Y mm | Up +Z mm | Orientation | Mass g |', '|---|---:|---:|---:|---|---:|'];
  for (const r of v.caliper) L.push(`| ${mdc(r.label)} | ${cell(r.x)} | ${cell(r.y)} | ${cell(r.z)} | ${mdc(r.orientation)} | ${cell(r.mass, 0)} |`);
  L.push('', '## Port / Bus Wiring Matrix', '', '| Host Port | Device | Baud / Addr | QGC Params |', '|---|---|---|---|');
  for (const w of v.wiring) L.push(`| ${mdc(w.host)} | ${mdc(w.device)} | ${mdc(w.addr)} | ${mdc(w.params)} |`);
  L.push('', '## Target CoG [mm]', '');
  L.push(v.cog ? `X ${cell(v.cog.x)} · Y ${cell(v.cog.y)} · Z ${cell(v.cog.z)} · XY offset ${cell(v.cog.off)} / limit ${cell(v.cog.limit)}` : 'No build budget in this bundle.');
  L.push('', '## Props-Off Attitude Sign Table', '', '| Pose | FRD (FC) | FLU (Studio) |', '|---|---|---|');
  for (const a of v.attitude) L.push(`| ${mdc(a.pose)} | ${mdc(a.frd)} | ${mdc(a.flu)} |`);
  L.push('', '## Props-Off Final Checks', '');
  for (const c of v.checks) L.push(`- [ ] ${mdc(c.label)}`);
  L.push('', 'Human sign-off only. Agents may not auto-approve QGC parameter writes, reboots or bench checks.', '');
  return L.join('\n');
}

export function benchSheetHtmlDoc(v) {
  const row = (cells, tag = 'td') => `<tr>${cells.map((c) => `<${tag}>${esc(c)}</${tag}>`).join('')}</tr>`;
  const table = (head, rows) => `<table><thead>${row(head, 'th')}</thead><tbody>${rows.map((r) => row(r)).join('')}</tbody></table>`;
  return `<!doctype html><html lang="en"><head><meta charset="utf-8"><title>${esc(v.rigName)} · Bench Sheet</title><style>
body{font:11px/1.4 system-ui,sans-serif;margin:14mm;color:#111}h1{font-size:16px;margin:0 0 2px}h2{font-size:12px;margin:12px 0 4px}p{margin:0 0 6px}
table{width:100%;border-collapse:collapse;margin-bottom:4px}th,td{border:1px solid #999;padding:3px 5px;text-align:left}th{background:#eee}ul{margin:0;padding-left:16px}
@page{size:A4;margin:10mm}</style></head><body>
<h1>1-Page Bench Wiring &amp; Caliper Sheet</h1><p><b>${esc(v.rigName)}</b> · ${esc(v.chassis)}${num(v.rev) ? ` · Rev ${v.rev}` : ''}${num(v.massG) ? ` · ${esc(cell(v.massG, 0))} g` : ''}</p><p>${esc(v.originNote)}</p>
<h2>FC [0, 0, 0] FLU Caliper Offset Table</h2>${table(['Part', 'Fwd +X mm', 'Left +Y mm', 'Up +Z mm', 'Orientation', 'Mass g'], v.caliper.map((r) => [r.label, cell(r.x), cell(r.y), cell(r.z), r.orientation, cell(r.mass, 0)]))}
<h2>Port / Bus Wiring Matrix</h2>${table(['Host Port', 'Device', 'Baud / Addr', 'QGC Params'], v.wiring.map((w) => [w.host, w.device, w.addr, w.params]))}
<h2>Target CoG [mm]</h2><p>${v.cog ? esc(`X ${cell(v.cog.x)} · Y ${cell(v.cog.y)} · Z ${cell(v.cog.z)} · XY offset ${cell(v.cog.off)} / limit ${cell(v.cog.limit)}`) : 'No build budget in this bundle.'}</p>
<h2>Props-Off Attitude Sign Table</h2>${table(['Pose', 'FRD (FC)', 'FLU (Studio)'], v.attitude.map((a) => [a.pose, a.frd, a.flu]))}
<h2>Props-Off Final Checks</h2><ul>${v.checks.map((c) => `<li>☐ ${esc(c.label)}</li>`).join('')}</ul>
<p>Human sign-off only. Agents may not auto-approve QGC parameter writes, reboots or bench checks.</p></body></html>
`;
}

// Modal body: four blocks, every value escaped.
export function benchModalHtml(v) {
  if (!v) return '<p class="muted">No rig in this run.</p>';
  const tr = (cells, cls = '') => `<tr${cls ? ` class="${cls}"` : ''}>${cells.map((c) => `<td>${c}</td>`).join('')}</tr>`;
  const n = (x, d = 1) => `<span class="num">${esc(cell(x, d))}</span>`;
  return `<div class="sgrid">
    <section class="sblock wide"><h3>FC [0, 0, 0] FLU Caliper Offset Table</h3><p class="snote">${esc(v.originNote)}${v.source === 'estimate' ? ' · Studio estimate from the rig' : ''}</p>
      <table class="stab"><thead><tr><th>Part</th><th>Fwd +X mm</th><th>Left +Y mm</th><th>Up +Z mm</th><th>Orientation</th><th>Mass g</th></tr></thead>
      <tbody>${v.caliper.map((r) => tr([esc(r.label), n(r.x), n(r.y), n(r.z), esc(r.orientation), n(r.mass, 0)])).join('')}</tbody></table></section>
    <section class="sblock wide"><h3>Port / Bus Wiring Matrix</h3>
      <table class="stab"><thead><tr><th>Host Port</th><th>Device</th><th>Baud / Addr</th><th>QGC Params</th></tr></thead>
      <tbody>${count(v.wiring) ? v.wiring.map((w) => tr([esc(w.host), esc(w.device), `<code>${esc(w.addr)}</code>`, `<code>${esc(w.params)}</code>`])).join('') : tr(['<span class="muted">No wired peripherals</span>', '', '', ''])}</tbody></table></section>
    <section class="sblock"><h3>Target CoG [mm]</h3>
      ${v.cog ? `<div class="cogrid"><div><span>X fwd</span><b>${esc(cell(v.cog.x))}</b></div><div><span>Y left</span><b>${esc(cell(v.cog.y))}</b></div><div><span>Z up</span><b>${esc(cell(v.cog.z))}</b></div><div><span>XY offset / limit</span><b>${esc(cell(v.cog.off))} / ${esc(cell(v.cog.limit))}</b></div></div>` : '<p class="muted">No build budget in this bundle.</p>'}
      ${num(v.massG) ? `<p class="snote">All-up mass ${esc(cell(v.massG, 0))} g</p>` : ''}</section>
    <section class="sblock"><h3>Props-Off Attitude Sign Table</h3>
      <table class="stab"><thead><tr><th>Pose (props off)</th><th>FRD (FC / QGC)</th><th>FLU (Studio)</th></tr></thead>
      <tbody>${v.attitude.map((a) => tr([esc(a.pose), `<b>${esc(a.frd)}</b>`, esc(a.flu)])).join('')}</tbody></table></section>
    <section class="sblock wide"><h3>Props-Off Final Checks</h3><ul class="pchk">${v.checks.map((c) => `<li><i aria-hidden="true"></i>${esc(c.label)}</li>`).join('')}</ul></section>
  </div>`;
}

// ---------- human sign-off checklist (client-only state) ----------
export const SIGNOFF_DEFAULT = [
  { id: 'rev_geometry_intent', title: 'Rev N → Rev N+1 3D Placement Intent', requires_reboot: false, summary: 'Inspect the 3D ghost wireframe and movement delta vectors.', items: [{ id: 'confirm_3d_moves', label: '3D placement & rotation deltas match the mechanical design intent' }] },
  { id: 'qgc_param_reboot', title: 'QGC Safe Patch & Reboot Approval', requires_reboot: true, summary: 'Verify the parameter diff table, UART mapping and [REBOOT] flags.', items: [{ id: 'confirm_qgc_diff', label: 'Approve the QGC diff patch (existing calibration / RC / PID preserved)' }, { id: 'confirm_fc_reboot', label: 'Acknowledge [REBOOT] parameters and the FC reboot in QGC' }] },
  { id: 'physical_bench_props_off', title: 'Physical Bench & Props-Off Check', requires_reboot: false, summary: 'Verify caliper offsets, wiring slack, anti-vibration mount and attitude signs.', items: [{ id: 'caliper_dims', label: 'Caliper X / Y / Z offsets match the 1-Page Bench Sheet (±5 mm)' }, { id: 'wiring_antivib', label: 'Wiring slack, connector locks & FC anti-vibration pad checked' }, { id: 'props_off_tilt_heading', label: 'Props OFF: Nose up = Pitch +, Right bank = Roll +, NED / ENU heading aligned' }] },
];
export const SIGNOFF_NOTE = 'Exclusive human sign-off. Agents resolve the Agent ERC/DRC items above and must never auto-approve QGC parameter writes, reboots or physical bench checks.';

// `checked` is the browser's own map (key -> true). A payload's `checked` is never read:
// no server or agent can tick a human sign-off box.
export function signoffView(run, checked = {}) {
  const hs = run?.human_signoff_checklist && typeof run.human_signoff_checklist === 'object' ? run.human_signoff_checklist : null;
  const raw = Array.isArray(hs?.sections) && count(hs.sections) ? hs.sections : SIGNOFF_DEFAULT;
  const sections = raw.filter((s) => s && typeof s === 'object' && s.id && Array.isArray(s.items)).map((s) => ({
    id: String(s.id), title: String(s.title || s.id), summary: String(s.summary || ''), reboot: s.requires_reboot === true,
    items: s.items.filter((it) => it && it.id).map((it) => {
      const key = `${s.id}/${it.id}`;
      return { key, label: String(it.label || it.id), checked: checked?.[key] === true };
    }),
  }));
  const items = sections.flatMap((s) => s.items);
  const done = tally(items, (it) => it.checked);
  return {
    source: hs ? 'report' : 'default', sections, total: count(items), done, complete: count(items) > 0 && done === count(items),
    note: String(hs?.authority_note || SIGNOFF_NOTE),
  };
}

// ---------- review inspector HTML ----------
const signPill = (so) => (so.complete ? { cls: 'ok', label: `${so.done}/${so.total} VERIFIED` } : { cls: 'warn', label: `${so.done}/${so.total} PENDING` });

// Collapsed (World Stage / Follow Run): one bar, expands in place.
export function reviewBarHtml(drc, so, bv = null) {
  const sp = signPill(so);
  const bits = bv ? [`<b>${esc(bv.mass)}</b>`, `TWR <b class="${bv.twrCls}">${esc(bv.twr)}</b>`, `CoG Δ <b class="${bv.cogCls}">${esc(bv.cog)}</b>`, `<b>${esc(bv.endurance)}</b>`] : [];
  return `<button type="button" class="rvbar" data-act="drcOpen" aria-expanded="false" title="Expand Agent ERC/DRC and Human Sign-Off">
    <span class="rvrow">
      <span class="rvside"><em>Agent DRC</em><span class="rvst"><span class="pill ${drc.pill.cls}">${esc(drc.pill.label)}</span><b>${drc.pass}/${drc.total}</b></span></span>
      <span class="rvside human"><em>Human Sign-Off</em><span class="rvst"><span class="pill ${sp.cls}">${esc(sp.label)}</span></span></span>
      ${ICON.chev}
    </span>
    ${count(bits) ? `<span class="bl">${bits.join('<i> · </i>')}</span>` : ''}
  </button>`;
}

const metricHtml = (label, v, cls = '', title = '') => `<div class="metric ${cls}"${title ? ` title="${esc(title)}"` : ''}><span>${label}</span><b>${esc(v)}</b></div>`;

const DRC_MIRRORED = new Set(DRC_RULES.map((d) => d.pre).filter(Boolean));

// o: { bv, pv, checksOpen, layers, collapsible, copied }
// The pre-arm gate keeps its own status; checks the DRC rows already mirror stay folded.
export function drcPanelHtml(drc, o = {}) {
  const bv = o.bv, pv = o.pv, L = o.layers || {};
  const checks = pv?.checks || [];
  const open = !!count(checks) && !!o.checksOpen;
  const extra = open ? checks : checks.filter((c) => !DRC_MIRRORED.has(c.id));
  const counts = [`<b>${drc.pass}/${drc.total} pass</b>`, drc.fail ? `<em class="bad">${drc.fail} fail</em>` : '', drc.warn ? `<em class="meh">${drc.warn} warn</em>` : '', drc.pending ? `<em>${drc.pending} pending</em>` : ''].filter(Boolean);
  const rule = (r) => `<li class="dr ${r.status}"><i class="vdot ${RULE_DOT[r.status]}"></i><div><b title="${esc(r.full)}">${esc(r.label)}</b>${r.detail ? `<small>${esc(r.detail)}</small>` : ''}</div><em>${esc(r.status)}</em></li>`;
  const ck = (c) => { const s = String(c.status || 'pending'); return `<li class="ck ${esc(s)}"><i class="vdot ${RULE_DOT[ruleStatus(s)]}"></i><div><b>${esc(c.label || c.id || 'Check')}</b>${c.detail ? `<small>${esc(c.detail)}</small>` : ''}</div><em>${esc(s)}</em></li>`; };
  return `<section class="rpanel drc" aria-label="Agent ERC/DRC (Automated)">
    <div class="phead"><span class="ptitle"><i class="ptag agent">AGENT</i><span class="ptx"><b>Agent ERC/DRC</b><small>(Automated)</small></span></span><span class="pill ${drc.pill.cls}">${esc(drc.pill.label)}</span></div>
    <div class="psub">${counts.join('<i> · </i>')}${o.collapsible ? '<button type="button" class="plink" data-act="drcClose">Collapse</button>' : ''}</div>
    ${drc.estimate ? '<p class="pnote">Studio estimate — this bundle has no headless DRC report yet.</p>' : ''}
    ${bv ? `<div class="metrics bm">${metricHtml('Mass', bv.mass, '', 'All-up mass')}${metricHtml('TWR', bv.twr, bv.twrCls, 'Thrust-to-weight ratio')}${metricHtml('CoG Δ', bv.cog, bv.cogCls, bv.limit ? `CoG offset from the thrust centre · limit ${bv.limit}` : 'CoG offset from the thrust centre')}${metricHtml('Endurance', bv.endurance, '', 'Estimated hover / cruise endurance')}</div>` : ''}
    <ul class="drules">${drc.rules.map(rule).join('')}</ul>
    ${pv ? `<div class="pagate"><span>Pre-arm gate${count(checks) ? ` · ${pv.pass}/${count(checks)} pass` : ''}</span><button type="button" class="pill ${pv.cls} prearm" data-act="checks" aria-expanded="${open}" title="Pre-arm bench gate — ${open ? 'show only checks outside the DRC rules' : 'show all pre-arm checks'}"${count(checks) ? '' : ' disabled'}>${esc(pv.label)}${count(checks) ? ICON.chev : ''}</button></div>` : ''}
    ${count(extra) ? `<ul class="checks">${extra.map(ck).join('')}</ul>` : ''}
    <div class="pactions">
      <button type="button" class="chip2" data-layer-chip="cones" aria-pressed="${L.cones ? 'true' : 'false'}" title="Show GNSS sky cones and sensor FOV volumes in 3D"><i class="dot cones"></i>Sky/FOV Cones</button>
      <button type="button" class="chip2" data-layer-chip="keepout" aria-pressed="${L.keepout ? 'true' : 'false'}" title="Show compass magnetic keep-out spheres in 3D"${count(drc.keepouts) ? '' : ' disabled'}><i class="dot keepout"></i>Mag Keep-Out</button>
      <button type="button" class="cli${o.copied ? ' done' : ''}" data-act="copyDrc" title="${esc(drc.cli)}">${o.copied ? ICON.check : ICON.copy}<span>Copy --drc --json</span></button>
    </div>
  </section>`;
}

// ---------- UxV domains & catalog explorer ----------
// Vehicle domains as catalog `domain` values, with the badge a preset chip or catalog row shows.
export const VEHICLE_DOMAINS = [
  { id: 'air', badge: 'UAV', label: 'Air UAV' }, { id: 'ground', badge: 'UGV', label: 'Ground UGV' },
  { id: 'surface', badge: 'USV', label: 'Surface USV' }, { id: 'subsurface', badge: 'UUV', label: 'Subsurface UUV' },
  { id: 'space', badge: 'SAT', label: 'Space SAT' },
];
const DOMAIN_IDS = VEHICLE_DOMAINS.map((d) => d.id);
// A crisp UAV / UGV / USV / UUV / SAT badge (unknown badges render nothing).
export function domainBadge(badge) {
  const d = VEHICLE_DOMAINS.find((x) => x.badge === badge || x.id === badge);
  return d ? `<span class="dbadge ${d.id}" title="${esc(d.label)}">${d.badge}</span>` : '';
}

// Domains a part serves: its declared `domains` / `domain`, else the family it belongs to.
export function partDomains(slug, def = null) {
  const declared = Array.isArray(def?.domains) ? def.domains : typeof def?.domain === 'string' ? [def.domain] : null;
  if (declared) {
    const kept = declared.filter((d) => DOMAIN_IDS.includes(d));
    if (count(kept)) return kept;
  }
  const k = String(slug || '');
  if (/^(eps_mppt|space_battery|xband_|optical_isl|obc_radtol|sun_sensor|fiber_optic_gyro_space|control_moment_gyro|hall_thruster|cold_gas|cryocooler|deployable_radiator|motorized_lightband|payload_(eo|swir|mwir|xband))/.test(k)) return ['space'];
  if (/(^|_)(reaction_wheel|star_tracker|solar_panel|sband|magnetorquer|cubesat)(_|$)/.test(k)) return ['space'];
  if (/(^|_)(subsea|rov|auv|tether|depth_pressure)(_|$)/.test(k)) return ['subsurface'];
  if (/^(sonar|dvl|usbl|echosounder|hydrophone|thruster|ctd_|svp_|do_dissolved|turbidity_|acoustic_modem)/.test(k)) return ['surface', 'subsurface'];
  if (/(^|_)(ais|usv)(_|$)/.test(k)) return ['surface'];
  if (/(^|_)(gnss|rtk)(_|$)/.test(k)) return ['air', 'ground', 'surface'];
  if (/(^|_)(rotor|prop|esc|airspeed|pitot|wing|optical_flow)(_|$)/.test(k)) return ['air'];
  if (/(^|_)(ugv|wheel|track|bumper)(_|$)/.test(k)) return ['ground'];
  return DOMAIN_IDS.slice();
}

// Catalog rows grouped for the explorer: chassis by their `domain`, parts by `partDomains`.
export function catalogView(catalog, domain = 'all') {
  const want = DOMAIN_IDS.includes(domain) ? domain : 'all';
  const cdefs = catalog?.chassis_defs && typeof catalog.chassis_defs === 'object' ? catalog.chassis_defs : {};
  const pdefs = catalog?.part_defs && typeof catalog.part_defs === 'object' ? catalog.part_defs : {};
  const chassis = Object.keys(cdefs).sort().map((slug) => {
    const d = cdefs[slug] || {};
    return { type: 'chassis', slug, label: String(d.label || slug), domains: DOMAIN_IDS.includes(d.domain) ? [d.domain] : [], def: d };
  });
  const parts = Object.keys(pdefs).sort().map((slug) => {
    const d = pdefs[slug] || {};
    return { type: 'part', slug, label: String(d.label || slug), domains: partDomains(slug, d), def: d };
  });
  const keep = (r) => want === 'all' || r.domains.includes(want);
  const tally = (id) => ({ chassis: count(chassis.filter((r) => id === 'all' || r.domains.includes(id))), parts: count(parts.filter((r) => id === 'all' || r.domains.includes(id))) });
  return {
    domain: want, chassis: chassis.filter(keep), parts: parts.filter(keep),
    pills: [{ id: 'all', label: 'All', ...tally('all') }, ...VEHICLE_DOMAINS.map((d) => ({ id: d.id, label: d.label, badge: d.badge, ...tally(d.id) }))],
  };
}

// Spec lines for one catalog row: mass, bus, power, sensor FOV / range, ports, span and lift.
export function catalogSpecs(row) {
  const d = row?.def || {};
  const out = [];
  const add = (k, v) => { if (v !== null && v !== undefined && v !== '') out.push([k, String(v)]); };
  add('Domain', row?.domains?.map((x) => VEHICLE_DOMAINS.find((u) => u.id === x)?.badge || x).join(' · '));
  if (row?.type === 'chassis') {
    add('Span', num(d.default_span_m) ? `${fmt(d.default_span_m, 2)} m` : null);
    add('Empty mass', num(d.empty_mass_g) ? `${fmt(d.empty_mass_g, 0)} g` : null);
    add('Max thrust', num(d.max_thrust_g) && d.max_thrust_g > 0 ? `${fmt(d.max_thrust_g, 0)} g` : 'no vertical lift');
    add('Rotors', Array.isArray(d.rotors) ? count(d.rotors) : null);
  } else {
    add('Mass', num(d.mass_g) ? `${fmt(d.mass_g, 0)} g` : null);
    add('Bus', d.bus_kind || 'none');
    add('Power', num(d.power_w) ? `${fmt(d.power_w, 1)} W` : null);
    const sv = d.sensor_volume;
    if (sv && typeof sv === 'object') add('Sensor', `${String(sv.kind || '')}${num(sv.default_fov_deg) ? ` · FOV ${fmt(sv.default_fov_deg, 0)}°` : ''}${num(sv.default_range_m) ? ` · ${fmt(sv.default_range_m, 2)} m` : ''}`);
    const ports = d.ports_provided && typeof d.ports_provided === 'object' ? Object.entries(d.ports_provided).filter(([, n]) => num(n) && n > 0) : [];
    if (count(ports)) add('Ports', ports.map(([b, n]) => `${b}×${n}`).join(' '));
    add('Category', d.category);
  }
  return out;
}

// o: { open, domain, sel } — sel is 'chassis:<slug>' or 'part:<slug>'. A collapsed drawer is one row.
export function catalogExplorerHtml(catalog, o = {}) {
  const v = catalogView(catalog, o.domain);
  const all = v.pills[0];
  const head = `<button type="button" class="cxh" data-cat-open="1" aria-expanded="${o.open ? 'true' : 'false'}">${ICON.chev}<span><b>UxV Catalog Explorer</b><em>${all.chassis} chassis · ${all.parts} parts · ${VEHICLE_DOMAINS.length} domains</em></span></button>`;
  if (!o.open) return `<section class="rpanel cx" aria-label="UxV Catalog Explorer">${head}</section>`;
  const pills = `<div class="cxpills" role="group" aria-label="Filter catalog by domain">${v.pills.map((x) =>
    `<button type="button" class="cxpill" data-cat-domain="${esc(x.id)}" aria-pressed="${v.domain === x.id ? 'true' : 'false'}" title="${x.chassis} chassis · ${x.parts} parts">${esc(x.label)}<i>${x.chassis}/${x.parts}</i></button>`).join('')}</div>`;
  const row = (r) => {
    const key = `${r.type}:${r.slug}`;
    const on = o.sel === key;
    const badges = r.domains.length === DOMAIN_IDS.length ? '<span class="dbadge any">ANY</span>' : r.domains.map((d) => domainBadge(d)).join('');
    const spec = on ? `<dl class="cxspec">${catalogSpecs(r).map(([k, val]) => `<dt>${esc(k)}</dt><dd>${esc(val)}</dd>`).join('')}</dl>` : '';
    return `<li class="${on ? 'on' : ''}"><button type="button" class="cxrow" data-cat-item="${esc(key)}" aria-expanded="${on ? 'true' : 'false'}"><span class="cxn">${esc(r.label)}<code>${esc(r.slug)}</code></span><span class="cxb">${badges}</span></button>${spec}</li>`;
  };
  const group = (title, rows) => `<div class="cxg"><div class="cxgh">${title} <i>${count(rows)}</i></div>${count(rows) ? `<ul class="cxl">${rows.map(row).join('')}</ul>` : '<p class="muted">None for this domain.</p>'}</div>`;
  return `<section class="rpanel cx open" aria-label="UxV Catalog Explorer">${head}${pills}<div class="cxbody">${group('Chassis', v.chassis)}${group('Parts', v.parts)}</div></section>`;
}

// Zero-authoring import: rebuild the 3D rig from a .params backup, or from the file just audited.
// `presets` ({id, label, filename, tone, expect, title, domain}) add 1-click sample backups below it.
export function reconstructHtml(lastParam = '', presets = []) {
  const last = typeof lastParam === 'string' && lastParam.trim() ? lastParam.trim() : '';
  const rows = Array.isArray(presets) ? presets.filter((x) => x && typeof x.id === 'string' && typeof x.label === 'string') : [];
  const tone = (x) => (['pass', 'warn', 'fail'].includes(x.tone) ? x.tone : 'warn');
  return `<div class="qrecon" role="group" aria-label="Reconstruct 3D rig from FC parameters">
      <button type="button" class="hbtn" data-act="reconstructPick" title="Rebuild chassis, board rotation, GNSS lever arms, UART ports and geofence from a QGC .params or Mission Planner .param backup">${ICON.ghost}<span>Reconstruct 3D Rig from .params</span></button>
      ${last ? `<button type="button" class="hbtn" data-act="reconstructLast" title="Rebuild the 3D rig from ${esc(last)}">${ICON.ghost}<span>Reconstruct 3D Rig from ${esc(clip(last, 26))}</span></button>` : ''}
      ${rows.length ? `<div class="qpresets" role="group" aria-label="1-click parameter presets"><span class="qph">1-click presets</span>${rows.map((x) =>
        `<button type="button" class="qpreset ${tone(x)}" data-preset="${esc(x.id)}" title="${esc(x.title || x.label)}"><b>${domainBadge(x.domain)}${esc(x.label)}</b><small>${esc(x.filename || '')}${x.expect ? ' · ' + esc(x.expect) : ''}</small></button>`).join('')}</div>` : ''}
    </div>`;
}

// o: { open: {rev, qgc, bench}, layers, inspect, guideOpen, busy, copiedKey, exports, lastParam, presets }
export function signoffPanelHtml(so, rev, qgc, bench, o = {}) {
  const open = o.open || {};
  const L = o.layers || {};
  const sp = signPill(so);
  const sub = (id, n, title, summary, body) => `<div class="hsub${open[id] ? ' open' : ''}">
      <button type="button" class="hsubh" data-sub="${id}" aria-expanded="${open[id] ? 'true' : 'false'}"><span class="hn">${n}</span><span class="ht"><b>${title}</b><em>${summary}</em></span>${ICON.chev}</button>
      ${open[id] ? `<div class="hsubb">${body}</div>` : ''}
    </div>`;
  // 1 — Rev N -> Rev N+1 placement diff
  const revSummary = rev.hasDiff ? `${esc(revTag(rev))} · ${count(rev.diffs)} part${count(rev.diffs) === 1 ? '' : 's'}` : 'Baseline';
  const revBody = rev.hasDiff
    ? `<ul class="rdiff">${rev.diffs.slice(0, 6).map((d) => `<li class="${esc(d.change)}"><b>${esc(d.label)}</b><span>${esc(d.change.replace(/_/g, ' '))}</span><code>${esc(revChangeText(d))}</code></li>`).join('')}${count(rev.diffs) > 6 ? `<li class="more">+${count(rev.diffs) - 6} more</li>` : ''}</ul>
      ${rev.cog ? `<div class="rcog"><span>CoG shift</span><b>${esc(fmt(rev.cog.deltaMm, 1))} mm</b></div>` : ''}
      <p class="legend"><i class="lg amber"></i>Rev ${esc(String(rev.fromRev ?? 'N'))} pose wireframe<i class="lg cyan"></i>move vector → Rev ${esc(String(rev.toRev ?? 'N+1'))}</p>
      <button type="button" class="hbtn${o.inspect && L.revGhost ? ' on' : ''}" data-act="revFocus" aria-pressed="${o.inspect && L.revGhost ? 'true' : 'false'}">${ICON.ghost}<span>Inspect Rig · Rev Δ Ghost</span></button>`
    : `<p class="muted">Baseline revision — no prior part moves${num(rev.toRev) ? ` (Rev ${esc(String(rev.toRev))})` : ''}.</p>`;
  // 2 — QGC parameter diff & [REBOOT] gate
  const stackSeg = `<div class="seg2" role="group" aria-label="Parameter stack">${QGC_STACKS.map((s) => `<button type="button" data-stack="${s.id}" aria-pressed="${qgc.stack === s.id ? 'true' : 'false'}">${esc(s.label)}</button>`).join('')}</div>`;
  const qrows = qgc.rows.map((r) => `<tr class="${r.reboot ? 'rb' : ''}"><td><code>${esc(r.parameter)}</code>${r.reboot ? '<span class="rbt">[REBOOT]</span>' : ''}</td><td><span class="qold">${esc(r.old)}</span><i>→</i><b>${esc(r.next)}</b></td><td>${esc(r.meaning)}${r.part ? `<small>${esc(r.part)}</small>` : ''}</td></tr>`).join('');
  const table = qgc.loading ? '<p class="muted">Loading rig-derived parameters…</p>'
    : qgc.error ? `<p class="muted">Parameter export unavailable: ${esc(qgc.error)}</p>`
    : count(qgc.rows) ? `<div class="qwrap"><table class="qtab"><colgroup><col class="qcp"><col class="qcv"><col class="qcm"></colgroup><thead><tr><th>Param</th><th>Old → New</th><th>UART / Meaning</th></tr></thead><tbody>${qrows}</tbody></table></div>`
    : '<p class="muted">No parameter changes for this stack.</p>';
  const uart = count(qgc.uart) ? `<div class="uarts" aria-label="UART / bus port mapping">${qgc.uart.map((a) => `<span class="upill${a.conflict ? ' bad' : ''}"${a.detail ? ` title="${esc(a.detail)}"` : ''}><b>${esc(a.port)}</b>${esc(a.part)}${a.baud ? `<i>${esc(String(a.baud))}</i>` : ''}</span>`).join('')}</div>` : '';
  const alert = count(qgc.conflicts) ? `<div class="qalert" role="alert">${ICON.alert}<div><b>Port conflict</b>${qgc.conflicts.map((c) => `<small>${esc(c)}</small>`).join('')}</div></div>` : '';
  const exportsRow = `<div class="exports" role="group" aria-label="Full config export">${(o.exports || []).map((x) => `<button type="button" data-export="${x.target}" title="${esc(x.title)}"${o.busy === x.target ? ' class="busy" disabled' : ''}>${esc(x.label)}</button>`).join('')}</div>`;
  const g = qgc.guide;
  const copyBtn = (k, text) => `<button type="button" class="ccopy${o.copiedKey === k ? ' done' : ''}" data-copy="${k}" title="Copy command">${o.copiedKey === k ? ICON.check : ICON.copy}</button><code class="cmd">${esc(text)}</code>`;
  const guide = `<button type="button" class="qguide" data-act="guide" aria-expanded="${o.guideOpen ? 'true' : 'false'}">${ICON.chev}<span>QGC ${esc(g.target)} Live Co-Observe (egress=0)</span></button>
      ${o.guideOpen ? `<div class="gbody"><ol>${g.steps.map((s) => `<li>${esc(s)}</li>`).join('')}</ol><div class="gcmd">${copyBtn('bridge', g.bridge)}</div><div class="gcmd">${copyBtn('studio', g.studio)}</div><p class="pnote">Primary QGC link stays on ${esc(g.links.join(' / '))}. Musubi only listens: 0 bytes go back to the flight controller.</p></div>` : ''}`;
  const qgcSummary = `${qgc.changedCount} change${qgc.changedCount === 1 ? '' : 's'}${qgc.rebootCount ? ` · ${qgc.rebootCount} [REBOOT]` : ''}`;
  const qgcBody = `${stackSeg}
      ${qgc.rebootRequired ? `<div class="qsum"><span class="rbt">[REBOOT]</span><span>${qgc.rebootCount} parameter${qgc.rebootCount === 1 ? '' : 's'} take effect only after an FC reboot in QGC.</span></div>` : ''}
      ${table}${uart}${alert}
      <button type="button" class="qsafe" data-act="patch" title="${qgc.patch ? `Download ${esc(qgc.patch.filename)}` : 'Download the rig-derived parameter file for this stack'}">${ICON.download}<span>Safe Patch (.params/.param)</span></button>
      ${reconstructHtml(o.lastParam, o.presets)}
      ${exportsRow}
      ${guide}`;
  // 3 — bench sheet + client-only checkboxes
  const sections = so.sections.map((s) => `<fieldset class="soff"><legend>${esc(s.title)}${s.reboot ? ' <span class="rbt">[REBOOT]</span>' : ''}</legend>${s.summary ? `<small>${esc(s.summary)}</small>` : ''}
      ${s.items.map((it) => `<label class="sitem${it.checked ? ' on' : ''}"><input type="checkbox" data-signoff="${esc(it.key)}"${it.checked ? ' checked' : ''}><span>${esc(it.label)}</span></label>`).join('')}</fieldset>`).join('');
  const benchBody = `<button type="button" class="benchbtn" data-act="bench"${bench ? '' : ' disabled'}>${ICON.sheet}<span><b>1-Page Bench Wiring &amp; Caliper Sheet</b><small>Caliper offsets · wiring matrix · target CoG · props-off signs</small></span></button>
      <div class="sohead"><b>Human Sign-Off: ${so.done} / ${so.total} verified</b><span class="pill ${sp.cls}">${esc(sp.label)}</span></div>
      ${sections}`;
  return `<section class="rpanel human" aria-label="Human Sign-Off (QGC &amp; Physical Bench)">
    <div class="phead"><span class="ptitle"><i class="ptag human">HUMAN</i><span class="ptx"><b>Human Sign-Off</b><small>(QGC &amp; Physical Bench)</small></span></span><span class="hbadge" title="${esc(so.note)}">HUMAN ONLY</span></div>
    <div class="psub"><b>${so.done} / ${so.total} verified</b><i> · </i><em>Agent auto-pass prohibited</em></div>
    ${sub('rev', 1, 'Rev N → Rev N+1 3D Placement Diff', revSummary, revBody)}
    ${sub('qgc', 2, 'QGC Parameter Diff &amp; [REBOOT] Gate', esc(qgcSummary), qgcBody)}
    ${sub('bench', 3, '1-Page Bench Sheet &amp; Props-Off Checklist', `${so.done}/${so.total} verified`, benchBody)}
  </section>`;
}

const noteTime = (t) => (num(t) ? t.toFixed(1) : '0.0');

// Builder field notes as clickable rows: "t = 4.2s · part · text".
export function notesHtml(notes, partLabel = (id) => id, selPart = null) {
  const list = (Array.isArray(notes) ? notes : []).filter((n) => n && typeof n.text === 'string').slice().sort((a, b) => (num(a.t_s) ? a.t_s : 0) - (num(b.t_s) ? b.t_s : 0));
  return list.map((n) => {
    const on = selPart && n.part_id === selPart ? ' on' : '';
    return `<button type="button" class="note${on}" data-note="${esc(n.note_id)}" title="${esc(n.text)}"><em>t = ${noteTime(n.t_s)}s</em>${n.part_id ? `<i> · </i><b>${esc(partLabel(n.part_id))}</b>` : ''}<i> · </i><span>${esc(n.text)}</span></button>`;
  }).join('');
}

export function poseControlsHtml(system, inventory, q) {
  const pills = Object.keys(system.configurations || {}).map(name =>
    `<button type="button" data-pose="${esc(name)}">${esc(name)}</button>`).join('');
  const sliders = system.joints.filter(j => j.type !== 'fixed').map(j => {
    const k = j.joint_id, limit = j.type === 'prismatic' ? 1 : Math.PI;
    return `<label>${esc(k)} <input type="range" data-joint="${esc(k)}" min="${esc(j.lower ?? -limit)}"
      max="${esc(j.upper ?? limit)}" step="any" value="${esc(q[k])}"><output></output></label>`;
  }).join('');
  const options = inventory.components.map((p,i) =>
    `<option value="${i}">${esc(p.instance_id)}</option>`).join('');
  return `<div class="posePills">${pills}</div>${sliders}<output id="poseResult" aria-live="polite"></output>
    <h3>Open HBOM · swap preview</h3><span class="poseBadge">Advisory Only · Human Sign-Off Required</span>
    <select id="swapTarget" aria-label="Component">${options}</select>
    <label>Replacement JSON<input id="swapPart" type="text" autocomplete="off"></label>
    <output id="swapResult" aria-live="polite"></output>`;
}
