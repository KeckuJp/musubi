// DOM helpers: icons, safe text, chassis labels, measurement provenance and
// formatting shared by the rail and the contextual card.

import { count } from './m3.js';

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
const CHECK_DOT = { pass: 'ok', warn: 'warn', fail: 'err', pending: 'silent' };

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

// o: { prominent, checksOpen (null = auto), exports, busy (export target in flight) }
export function buildHtml(run, o = {}) {
  const bv = budgetView(run?.rig?.budget);
  const pv = preArmView(run?.pre_arm);
  if (!bv && !pv) return '';
  if (!o.prominent) {
    const bits = bv
      ? [`<b>${esc(bv.mass)}</b>`, `TWR <b class="${bv.twrCls}">${esc(bv.twr)}</b>`, `CoG Δ <b class="${bv.cogCls}">${esc(bv.cog)}</b>`, `<b>${esc(bv.endurance)}</b>`]
      : [`${pv.pass}/${count(pv.checks)} checks pass`];
    return `<button class="bline" data-act="build" title="Open the build budget, pre-arm checks and config export in Inspect Rig">
      ${pv ? `<span class="pill ${pv.cls}">${esc(pv.label)}</span>` : ''}<span class="bl">${bits.join('<i> · </i>')}</span>${ICON.chev}</button>`;
  }
  const checks = pv?.checks || [];
  const open = !!count(checks) && (o.checksOpen ?? (pv.status === 'NO_GO' || run?.source === 'rig_inspection'));
  const metric = (label, v, cls = '', title = '') => `<div class="metric ${cls}"${title ? ` title="${esc(title)}"` : ''}><span>${label}</span><b>${esc(v)}</b></div>`;
  const row = (c) => {
    const st = String(c.status || 'pending');
    return `<li class="ck ${esc(st)}"><i class="vdot ${CHECK_DOT[st] || 'silent'}"></i><div><b>${esc(c.label || c.id || 'Check')}</b>${c.detail ? `<small>${esc(c.detail)}</small>` : ''}</div><em>${esc(st)}</em></li>`;
  };
  return `<section class="build" aria-label="Build budget and pre-arm gate">
    <div class="bhead"><span class="bk">Build · Pre-Arm${count(checks) ? ` <i>${pv.pass}/${count(checks)} pass</i>` : ''}</span>
      ${pv ? `<button class="pill ${pv.cls} prearm" data-act="checks" aria-expanded="${open}" title="Pre-arm bench gate — ${open ? 'hide' : 'show'} checks"${count(checks) ? '' : ' disabled'}>${esc(pv.label)}${count(checks) ? ICON.chev : ''}</button>` : ''}
    </div>
    ${bv ? `<div class="metrics bm">
      ${metric('Mass', bv.mass, '', 'All-up mass')}
      ${metric('TWR', bv.twr, bv.twrCls, 'Thrust-to-weight ratio')}
      ${metric('CoG Δ', bv.cog, bv.cogCls, bv.limit ? `CoG offset from the thrust centre · limit ${bv.limit}` : 'CoG offset from the thrust centre')}
      ${metric('Endurance', bv.endurance, '', 'Estimated hover / cruise endurance')}
    </div>` : ''}
    ${open ? `<ul class="checks">${checks.map(row).join('')}</ul>` : ''}
    ${o.exports ? `<div class="exports" role="group" aria-label="One-click config export">${EXPORTS.map((x) =>
      `<button type="button" data-export="${x.target}" title="${esc(x.title)}"${o.busy === x.target ? ' class="busy" disabled' : ''}>${esc(x.label)}</button>`).join('')}</div>` : ''}
  </section>`;
}

const VRANK = { NOMINAL: 0, WARN: 1, ADAPTER_NEEDED: 2, ISSUES_FOUND: 3 };

export function iterationHtml(diff) {
  if (!diff || typeof diff !== 'object') return '';
  const changes = (Array.isArray(diff.rig_changes) ? diff.rig_changes : []).filter((c) => typeof c === 'string' && c.trim());
  const oc = diff.outcome_changes && typeof diff.outcome_changes === 'object' ? diff.outcome_changes : null;
  const moved = !!oc && (oc.from_verdict !== oc.to_verdict || oc.from_max_divergence_m !== oc.to_max_divergence_m || oc.from_safety_blocks !== oc.to_safety_blocks);
  if (!count(changes) && !moved && diff.from_revision === diff.to_revision) return '';
  const rev = (n) => (num(n) ? String(n) : '?');
  let trend = null;
  if (oc) {
    const a = VRANK[oc.from_verdict], b = VRANK[oc.to_verdict];
    const d = num(a) && num(b) && a !== b ? a - b
      : num(oc.from_max_divergence_m) && num(oc.to_max_divergence_m) && Math.abs(oc.from_max_divergence_m - oc.to_max_divergence_m) > 1e-3 ? oc.from_max_divergence_m - oc.to_max_divergence_m
      : num(oc.from_safety_blocks) && num(oc.to_safety_blocks) ? oc.from_safety_blocks - oc.to_safety_blocks : 0;
    if (d > 0) trend = { cls: 'ok', label: 'IMPROVED' };
    else if (d < 0) trend = { cls: 'err', label: 'REGRESSED' };
  }
  const vp = (v) => { const x = VERDICT[v] || { cls: 'info', label: String(v || '–') }; return `<span class="pill ${x.cls}">${esc(x.label)}</span>`; };
  const rows = [];
  if (oc && (num(oc.from_max_divergence_m) || num(oc.to_max_divergence_m))) {
    const better = num(oc.from_max_divergence_m) && num(oc.to_max_divergence_m) ? (oc.to_max_divergence_m < oc.from_max_divergence_m ? 'ok' : oc.to_max_divergence_m > oc.from_max_divergence_m ? 'bad' : '') : '';
    rows.push(`<div class="irow ${better}"><b>Max Δ ${fmt(oc.from_max_divergence_m, 2)} m → ${fmt(oc.to_max_divergence_m, 2)} m</b></div>`);
  }
  if (oc && (oc.from_verdict || oc.to_verdict)) rows.push(`<div class="irow verdict">${vp(oc.from_verdict)}<i>→</i>${vp(oc.to_verdict)}</div>`);
  if (oc && (oc.from_safety_blocks || oc.to_safety_blocks)) rows.push(`<div class="irow"><span>Guard blocks</span><b>${fmt(oc.from_safety_blocks, 0)} → ${fmt(oc.to_safety_blocks, 0)}</b></div>`);
  const shown = changes.slice(0, 4);
  const more = count(changes) - count(shown);
  return `<section class="iter" aria-label="Iteration diff">
    <div class="bhead"><span class="bk">ITERATION · REV ${esc(rev(diff.from_revision))} → REV ${esc(rev(diff.to_revision))}</span>${trend ? `<span class="mpill ${trend.cls}">${trend.label}</span>` : ''}</div>
    ${count(shown) ? `<ul class="ichanges">${shown.map((c) => `<li>${esc(c.replace(/\s*->\s*/g, ' → '))}</li>`).join('')}${more > 0 ? `<li class="more">+${more} more rig change${more === 1 ? '' : 's'}</li>` : ''}</ul>` : ''}
    ${count(rows) ? `<div class="iout">${rows.join('')}</div>` : ''}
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
