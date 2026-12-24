// Musubi Studio — single-screen 3D UxV & spatial run studio.
//
// Rendering is demand-driven: a frame is scheduled only while playing, while
// the camera is settling, during a drag, or for a couple of frames after an
// input or state change (`invalidate`). When paused and settled the loop stops
// entirely (body[data-render-idle="1"]) and nothing is drawn.

import { api, STATIC_DEMO_NOTICE } from './api.js';
import { synthesizeReflexFrames, buildReflexModel, stepReflex } from './reflex_kernel.js';
import { simulationAuditHtml } from './ui.js';
import { SAMPLE_PARAMS, PRESET_DOMAINS, REFERENCE_SYSTEMS_JS, evaluateArticulatedPoseJs, previewHbomSwapJs } from './client_reconstruct.js';
import { Renderer } from './gl.js';
import { Stage, statusAt, SEV } from './scene.js';
import { OrbitCamera } from './camera.js';
import { Labels } from './labels.js';
import { Timeline } from './timeline.js';
import { physicalSynth } from './audio_synth.js';
import { sensorWipes } from './sensor_eye.js';
import { spatialStream } from './spatial_ui.js';
import { count, clamp, add, scale, xformPoint, smoothstep } from './m3.js';
import {
  poseControlsHtml, esc, rich, ICON, iconFor, chassisLabel, VERDICT, STATUS_LABEL, humanKind, fmt, vec, shortTag, detailHtml, comparisonView, clip,
  iterationHtml, notesHtml, budgetView, preArmView, EXPORTS, isStaticRun, drcView, qgcDiffView, revDiffView, benchSheetView,
  signoffView, reviewBarHtml, drcPanelHtml, signoffPanelHtml, benchModalHtml, revTag, revChangeText,
  catalogExplorerHtml, domainBadge, coneName,
} from './ui.js';

const $ = (id) => document.getElementById(id);
const BG = [0.027, 0.035, 0.05];
const FOG = [0.034, 0.044, 0.06];

document.body.classList.add('calm-stage');
const S = {
  calmMode: true, railDrawerOpen: false, auditDrawerOpen: false, xrayHeld: false, reflex: false,
  meta: null, st: null, run: null, rigKey: '', compareKey: '', catalog: null, cmp: comparisonView(null),
  t: 0, playing: false, speed: 1, mode: 'world', focusPart: null, sel: null, hover: null,
  layers: { ghost: true, cage: true, cones: true, baseline: true, keepout: true, revGhost: true },
  briefs: new Map(), briefOpen: false, followYaw: 0.55, first: true, partsKey: '', copied: '', epoch: 0,
  checksOpen: null, exportBusy: '', noteBusy: false, notesKey: '', intro: null,
  // UxV review inspector: Agent ERC/DRC (automated) vs Human Sign-Off (browser-only state).
  review: null, reviewKey: '', runsCollapsed: false, drcPanelOpen: false, qgcStack: null, qgcGuideOpen: false,
  subOpen: { rev: null, qgc: true, bench: true }, rigExports: new Map(), humanChecked: new Map(), copiedKey: '', benchOpen: false,
  // The last .params file read in this tab, so "Reconstruct 3D Rig" is one click after an audit.
  lastParamFile: null,
  // UxV Catalog Explorer drawer (Inspect Rig): collapsed by default, domain filter and the open spec row.
  catalogOpen: false, catalogDomain: 'all', catalogSel: null,
};
const NOTE_MAX = 280;
// 1-click presets with their UAV / UGV / USV / UUV badge.
const PRESETS = SAMPLE_PARAMS.map((x) => ({ ...x, domain: PRESET_DOMAINS[x.id] || null }));

let R = null, stage = null;
const cam = new OrbitCamera();
const sound = physicalSynth($('soundBtn'),invalidate);
const wipes = sensorWipes([$('sensorPip'),$('sensorPip2')],$('eyeBtn'),invalidate);
try {
  R = new Renderer($('stage'));
  stage = new Stage(R);
} catch {
  $('fallback').hidden = false;
}
const labels = new Labels($('labels'), $('leaders'));
const tl = new Timeline($('tl'), $('tip'), {
  onScrub: (t) => { S.t = t; setPlaying(false); invalidate(); },
  onPin: (ev) => selectEvent(ev.event_id),
  onHover: () => invalidate(),
  onNote: (n) => focusNote(n.note_id),
});

// ---------------- demand-driven scheduler ----------------
let rafId = 0, wakeFrames = 0, idle = true, last = 0, clockTime = 0;
let drag = null;
document.body.dataset.renderIdle = '1';

function invalidate(frames = 2) {
  wakeFrames = Math.max(wakeFrames, frames);
  if (rafId) return;
  if (idle) {
    idle = false;
    last = performance.now();
    document.body.dataset.renderIdle = '0';
  }
  rafId = requestAnimationFrame(frame);
}

// ---------------- cached panel rects (no layout reads per frame) ----------------
const PANELS = ['topbar', 'rail', 'card', 'timeline', 'tl', 'samples'];
const rects = {};
function measure() {
  for (const id of PANELS) {
    const el = $(id);
    const r = el.getBoundingClientRect();
    if (S.calmMode && ['rail','card'].includes(id) && !el.classList.contains('drawer-open')) {
      rects[id] = {shown:false, width:0, right:0, left:window.innerWidth};
      continue;
    }
    rects[id] = { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height, shown: !el.hidden && r.width > 0 };
  }
  tl.setRect(rects.tl);
  S.epoch++;
  invalidate();
}
const ro = new ResizeObserver(() => measure());
for (const id of PANELS) ro.observe($(id));
window.addEventListener('resize', () => measure());
function drawers() {
  for (const [panel, button, open] of [['rail','railSpineBtn',S.railDrawerOpen], ['card','auditDrawerBtn',S.auditDrawerOpen || S.xrayHeld]]) {
    $(panel).classList.toggle('drawer-open', open);
    $(panel).inert = !open;
    $(button).setAttribute('aria-expanded', String(open));
  }
  measure();
}
$('railSpineBtn').onclick = () => { S.railDrawerOpen = !S.railDrawerOpen; drawers(); };
$('auditDrawerBtn').onclick = () => { S.auditDrawerOpen = !S.auditDrawerOpen; drawers(); };
for (const id of ['rail','card']) $(id).addEventListener('transitionend', measure);
window.addEventListener('keydown', event => {
  if (event.key === 'Alt' && !event.repeat) { S.xrayHeld = true; drawers(); }
  if (event.key === 'Escape' && !S.benchOpen) { S.auditDrawerOpen = S.railDrawerOpen = false; drawers(); }
});
function releaseXray() { if (S.xrayHeld) { S.xrayHeld = false; drawers(); } }
window.addEventListener('keyup', event => { if (event.key === 'Alt') releaseXray(); });
window.addEventListener('blur', releaseXray);
drawers();

function avoidRects() {
  const out = [];
  for (const id of ['topbar', 'rail', 'card', 'timeline', 'samples']) {
    const r = rects[id];
    if (r && r.shown) out.push({ x: r.left, y: r.top, w: r.width, h: r.height });
  }
  return out;
}

// Avoid redundant DOM writes from the frame loop.
const textCache = new Map();
function setText(id, s) {
  if (textCache.get(id) === s) return;
  textCache.set(id, s);
  $(id).textContent = s;
}

// ---------------- helpers ----------------
const frames = () => stage?.frames || (S.run?.frames || []).filter((f) => Array.isArray(f.real_xyz_m));
const duration = () => stage?.poke?.until??Math.max(S.run?.duration_s || 0, frames().at(-1)?.t_s || 0);
const events = () => (S.run?.events || []).filter((e) => e && typeof e.t_s === 'number');
const partById = (id) => (S.run?.rig?.parts || []).find((p) => p.part_id === id);
const partDef = (kind) => S.catalog?.part_defs?.[kind] || null;
const curFrame = () => (stage ? stage.frameAt(S.t) : frames()[0]);
// Effective layers: the compared-stream, keep-out and Rev ghost layers only exist when the run has them.
const hasKeepouts = () => !!count(S.review?.drc?.keepouts || []);
const hasRevGhost = () => !!S.review?.rev?.hasDiff && S.review.rev.diffs.some((d) => d.ghost || d.arrow);
const viewLayers = () => ({ ...S.layers, ghost: S.layers.ghost && S.cmp.hasSec, keepout: S.layers.keepout && hasKeepouts(), revGhost: S.layers.revGhost && hasRevGhost() });

function headlineEvent(run) {
  const ev = (run?.events || []).filter((e) => e && typeof e.t_s === 'number');
  ev.sort((a, b) => (SEV[a.severity] ?? 3) - (SEV[b.severity] ?? 3) || a.t_s - b.t_s);
  return ev[0] || null;
}

function defaultTime(run) {
  const dur = Math.max(run.duration_s || 0, run.frames?.at(-1)?.t_s || 0);
  if (run.verdict === 'NOMINAL') return dur * 0.55;
  const h = headlineEvent(run);
  return h ? clamp(h.t_s + 0.6, 0, dur) : dur * 0.5;
}

// Responses that carry a full studio state (some routes merge extra keys into it).
const isState = (o) => !!o && typeof o === 'object' && ('active_run' in o || Array.isArray(o.runs));
const stateOf = (res) => (isState(res) ? res : isState(res?.state) ? res.state : null);

function toast(msg, kind = 'ok') {
  const el = $('toast');
  el.className = 'toast ' + kind;
  el.innerHTML = (kind === 'ok' ? ICON.check : '') + `<span>${esc(msg)}</span>`;
  el.hidden = false;
  clearTimeout(toast.h);
  toast.h = setTimeout(() => { el.hidden = true; }, 2600);
}

// Catalog entries this rig depends on (a change rebuilds the vehicle).
function catalogKey(rig) {
  const c = S.catalog;
  if (!c || !rig) return '';
  const kinds = [...new Set((rig.parts || []).map((p) => p.kind))].sort();
  return JSON.stringify([c.chassis_defs?.[rig.chassis] || null, kinds.map((k) => c.part_defs?.[k] || null)]);
}

// ---------------- state ----------------
// Keep the run, inventory and sign-off state immutable during exploration.
const posePanel = $('poseCheck');
let priorMode = null, poseSource;
function mountPose(run) {
  const actual = [run?.system,run?.rig?.system].find(s => s?.joints?.length);
  const systems = actual ? {run:actual,...REFERENCE_SYSTEMS_JS} : REFERENCE_SYSTEMS_JS;
  const picker = $('poseSystem');
  picker.replaceChildren(...Object.keys(systems).map(k => new Option(k === 'run' ? 'Current rig' : k.replaceAll('_',' '), k)));
  const body = $('poseControls');
  function refresh() {
    if(stage?.poke) delete stage.poke.target;
    stage?.setArticulatedPose(null);
    S.epoch++;
    invalidate();
    if (!posePanel.open || !run) {
      body.replaceChildren();
      if (priorMode && run) setMode(priorMode);
      priorMode = null;
      return;
    }
    if (!priorMode) priorMode = S.mode;
    S.focusPart = null;
    setMode('inspect');
    const system = systems[picker.value];
    const inventory = picker.value === 'run' && (run.hbom || run.rig?.hbom || system.hbom);
    const sample = picker.value !== 'run';
    const hbom = inventory || {components:system.links.map((l,i) => ({
      instance_id:l.instance_id, mass_g:l.mass_g, ...(sample ? {cost:100+i*10, lead_days:i+1} : {}),
      depends_on:system.joints.filter(j => j.parent === l.link_id)
        .map(j => system.links.find(c => c.link_id === j.child).instance_id),
    }))};
    let q = {...(Object.values(system.configurations || {})[0] ||
      Object.fromEntries(system.joints.filter(j => j.type !== 'fixed').map(j => [j.joint_id,0])))};
    body.innerHTML = poseControlsHtml(system,hbom,q);
    const sliders = body.querySelectorAll('[data-joint]'), pills = body.querySelectorAll('[data-pose]');
    function draw(name) {
      for (const pill of pills) pill.setAttribute('aria-pressed',String(pill.dataset.pose === name));
      for (const slider of sliders) {
        slider.value = q[slider.dataset.joint];
        const unit = system.joints.find(j => j.joint_id === slider.dataset.joint).type === 'prismatic' ? 'm' : 'rad';
        slider.nextElementSibling.textContent = Number(slider.value).toFixed(2)+' '+unit;
      }
      const out = $('poseResult');
      try {
        const result = evaluateArticulatedPoseJs(system,q);
        if(stage?.poke && stage.articulated?.system===system) stage.poke.target=result;
        else stage?.setArticulatedPose(result);
        const margin = result.support_margin_m;
        const hits = result.visibility.filter(v => v.occlusion_fraction > 0);
        out.dataset.alert = String(margin < 0 || hits.length > 0);
        out.textContent = 'Support margin · '+(margin == null ? 'N/A' : margin.toFixed(3)+' m')+
          (hits.length ? '\nDRC_DYNAMIC_SELF_OCCLUSION\n'+hits.map(v =>
            v.sensor_id+' '+(100*v.occlusion_fraction).toFixed(1)+'% · '+v.blockers.join(', ')).join('\n') : '');
      } catch (error) {
        stage?.setArticulatedPose(null);
        out.textContent = error.message;
      }
      invalidate();
    }
    function animatePose() {
      if(!stage || $('reflexBtn').hidden) return;
      if(!stage.poke) startPoke(null);
      resumePoke();
    }
    for (const pill of pills) pill.onclick = () => {
      animatePose();
      q = {...system.configurations[pill.dataset.pose]};
      draw(pill.dataset.pose);
    };
    for (const slider of sliders) slider.oninput = () => {
      animatePose();
      q[slider.dataset.joint] = slider.valueAsNumber;
      draw(null);
    };
    if (!hbom.components.length) {
      $('swapResult').textContent = 'Inventory unavailable';
      $('swapPart').disabled = true;
    }
    function swap(reset) {
      const part = hbom.components[$('swapTarget').selectedIndex], input = $('swapPart');
      if (reset) input.value = JSON.stringify({mass_g:part?.mass_g,cost:part?.cost,lead_days:part?.lead_days});
      try {
        const patch = JSON.parse(input.value);
        if (!patch || typeof patch !== 'object' || Array.isArray(patch)) throw Error('Expected a JSON object');
        const {before,after} = previewHbomSwapJs(hbom,part.instance_id,patch);
        const summary = s => `${s.mass_g ?? '?'} g · ${s.cost_share_pct[part.instance_id]?.toFixed(1) ?? '?'}% cost · ${s.lead_days ?? '?'} d · SPOF ${s.subtier_spof.join(', ') || '—'}`;
        $('swapResult').textContent = (sample ? 'Example inventory · synthetic cost and lead time\n' : inventory ? '' : 'Link masses only · supply data unknown\n')+
          summary(before)+'\n→ '+summary(after);
      } catch (error) { $('swapResult').textContent = 'Preview unavailable · '+error.message; }
    }
    $('swapTarget').onchange = () => swap(true);
    $('swapPart').oninput = () => swap(false);
    if (hbom.components.length) swap(true);
    draw(Object.keys(system.configurations || {})[0]);
  }
  picker.onchange = refresh;
  posePanel.ontoggle = refresh;
  posePanel.open = !!actual;
  refresh();
}

function applyState(st) {
  if (!st || typeof st !== 'object') return;
  S.st = st;
  S.catalog = st.asset_catalog || S.meta?.asset_catalog || S.catalog || null;
  S.epoch++;
  invalidate();
  renderRuns();
  renderSamples();
  const run = st.active_run;
  $('reflexBtn').hidden = !['rig_inspection','agent_sim'].includes(run?.source) || !S.catalog?.chassis_defs?.[run?.rig?.chassis];
  $('auditDrawerBtn').dataset.status = run?.verdict || '';
  $('auditDrawerBtn').setAttribute('aria-label', `Audit drawer: ${run?.verdict || 'no run'}`);
  if (!run) {
    S.run = null;
    mountPose(null);
    S.review = null;
    S.cmp = comparisonView(null);
    closeBench();
    renderTop(); renderParts(); renderNotes();
    $('cardBody').innerHTML = '<p class="headline">No run loaded yet. Drop a flight log or pick a sample.</p>';
    return;
  }
  const isNew = run.run_id !== S.run?.run_id;
  const rigKey = JSON.stringify(run.rig || {}) + '|' + count(run.frames || []) + '|' + JSON.stringify(run.events || []) + '|' + JSON.stringify(run.comparison || null) + '|' + catalogKey(run.rig);
  S.run = run;
  S.cmp = comparisonView(S.reflex && !isNew ? stage.run : run);
  if (rigKey !== S.rigKey) S.rigExports = new Map(); // FC exports follow the rig
  S.review = { drc: drcView(run, S.catalog), rev: revDiffView(run, st.compare_run) };
  const reviewKey = JSON.stringify([S.review.drc?.cones || [], S.review.drc?.keepouts || [], S.review.rev.diffs, S.review.rev.fromRev, S.review.rev.toRev]);
  const rebuild = !!stage && (isNew || rigKey !== S.rigKey);
  if (!$('reflexBtn').hidden && run.source==='rig_inspection') {
    run.flip_audit ??= rebuild ? buildReflexModel(run.rig,S.catalog).flip_audit : stage?.run?.flip_audit;
    if (run.flip_audit?.passed === false) $('auditDrawerBtn').dataset.status = 'ISSUES_FOUND';
  }
  if (rebuild) {
    S.reflex = false;
    S.cmp = comparisonView(run);
    $('reflexBtn').setAttribute('aria-pressed','false');
    stage.setRun(run, st.compare_run, S.catalog);
    S.compareKey = st.compare_run?.run_id || '';
    S.sceneB = stage.bounds(true);
  } else if (stage && (st.compare_run?.run_id || '') !== S.compareKey) {
    stage.setCompare(st.compare_run);
    S.compareKey = st.compare_run?.run_id || '';
  }
  // Agent DRC cones, magnetic keep-out and the Rev ghost are static per run: rebuilt only on change.
  if (stage && (rebuild || reviewKey !== S.reviewKey)) stage.setReview({ cones: S.review.drc?.cones || [], keepouts: S.review.drc?.keepouts || [], diffs: S.review.rev.diffs });
  S.reviewKey = reviewKey;
  S.rigKey = rigKey;
  if (isNew) {
    S.sel = null;
    S.focusPart = null;
    S.hover = null;
    S.briefOpen = false;
    S.checksOpen = null;
    S.qgcStack = null;
    S.subOpen.rev = null;
    $('card').scrollTop = 0;
    S.intro = null;
    S.t = defaultTime(run);
    // First open lands on the headline event, selected, so the stage pin, the timeline
    // marker and the verdict card name the same moment. Still paused: nothing plays.
    const h = !S.calmMode && S.first && run.verdict !== 'NOMINAL' ? headlineEvent(run) : null;
    if (h) {
      S.sel = { type: 'event', id: h.event_id };
      S.intro = h.event_id;
    }
    setPlaying(false);
    setMode(run.source === 'rig_inspection' ? 'inspect' : 'world', { snap: true });
    S.first = false;
  }
  const poseKey = JSON.stringify([run.system,run.rig?.system,run.hbom,run.rig?.hbom]);
  if (isNew || poseKey !== poseSource) {
    poseSource = poseKey;
    priorMode = null;
    mountPose(run);
  }
  tl.setRun(run, frames(), run.rig?.safety_cage?.max_divergence_m, S.cmp.hasSec);
  S.partsKey = '';
  renderTop();
  renderParts();
  renderCard();
  if (S.benchOpen) renderBench();
  document.body.dataset.run = run.run_id || '';
  document.body.dataset.ready = '1';
}

async function act(promise, okMsg) {
  try {
    const st = await promise;
    applyState(st);
    if (okMsg) toast(okMsg);
  } catch (e) {
    toast(e && e.message ? e.message : 'Request failed', 'err');
  }
}

// ---------------- top bar ----------------
function renderTop() {
  $('pokeTools').hidden=!S.run || $('reflexBtn').hidden || !['inspect','follow'].includes(S.mode);
  const run = S.run, rig = run?.rig || {}, cmp = S.cmp;
  $('vname').textContent = rig.name || run?.title || '—';
  $('vname').title = rig.name || '';
  $('vchassis').textContent = rig.chassis ? chassisLabel(rig.chassis, S.catalog?.chassis_defs?.[rig.chassis]) : '—';
  const rev = typeof rig.revision_num === 'number' && isFinite(rig.revision_num) && rig.revision_num >= 1 ? Math.round(rig.revision_num) : null;
  $('vrev').hidden = rev == null;
  if (rev != null) {
    $('vrev').textContent = `REV ${rev}`;
    $('vrev').title = rig.parent_rig_id ? `Rig revision ${rev} · iterated from ${rig.parent_rig_id}` : `Rig revision ${rev}`;
  }
  const live = !!S.meta?.live_connected;
  const text = stage?.poke ? 'SIM / PREVIEW' : api.staticDemo ? 'DEMO · SYNTHETIC' : run?.mode_badge || (live ? 'GUARDED LIVE' : 'SIM / REPLAY');
  $('badgeText').textContent = text;
  $('badge').title = api.staticDemo ? STATIC_DEMO_NOTICE : '';
  $('badge').classList.toggle('live', /LIVE/.test(text));
  for (const b of $('modes').querySelectorAll('button')) {
    const on = b.dataset.mode === S.mode;
    b.classList.toggle('on', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
  }
  for (const b of $('speed').querySelectorAll('button')) b.classList.toggle('on', Number(b.dataset.speed) === S.speed);
  for (const b of $('layers').querySelectorAll('button')) b.setAttribute('aria-pressed', S.layers[b.dataset.layer] ? 'true' : 'false');
  // Agent DRC magnetic keep-out and Rev N -> Rev N+1 ghost: shown only when the run carries them
  const kb = $('layers').querySelector('[data-layer="keepout"]');
  kb.hidden = kb.disabled = !hasKeepouts();
  const rb = $('layers').querySelector('[data-layer="revGhost"]');
  rb.hidden = rb.disabled = !hasRevGhost();
  rb.title = hasRevGhost() ? `${revTag(S.review.rev)} placement diff: previous pose wireframe and movement vectors` : '';
  // compared-stream layer: named after the run's secondary track, absent for single streams
  const gb = $('layers').querySelector('[data-layer="ghost"]');
  gb.hidden = !cmp.hasSec;
  gb.disabled = !cmp.hasSec;
  $('ghostLabel').textContent = clip(cmp.secShort, 24);
  gb.title = cmp.hasSec ? `Show ${cmp.secLabel}` : '';
  // timeline header
  $('trackTitle').textContent = cmp.hasSec ? `${cmp.refShort} ↔ ${cmp.secShort}` : `${cmp.refShort} · single stream`;
  $('trackTitle').title = cmp.hasSec ? `${cmp.refLabel} ↔ ${cmp.secLabel}` : cmp.refLabel;
  $('divNow').hidden = !cmp.hasSec;
}

// ---------------- rail ----------------
function renderRuns() {
  const runs = S.st?.runs || [];
  const active = S.st?.active_run_id;
  const activeRun = S.st?.active_run;
  $('runCount').textContent = String(count(runs));
  $('runsSec').classList.toggle('collapsed', S.runsCollapsed);
  $('runsToggle').setAttribute('aria-expanded', S.runsCollapsed ? 'false' : 'true');
  $('runList').innerHTML = runs.map((r) => {
    const v = VERDICT[r.verdict] || { cls: 'silent', label: r.verdict };
    // Rail entries carry no frames: the active row is also judged on its full run.
    const still = isStaticRun(r) || (!!activeRun && r.run_id === activeRun.run_id && isStaticRun(activeRun));
    return `<li data-run="${esc(r.run_id)}" class="${r.run_id === active ? 'on' : ''}" title="${esc(v.label)}${still ? ' · bench / static check, no flight drift comparison' : ''}">
      <i class="vdot ${v.cls}"></i><div class="rt"><b>${esc(r.title)}</b><small>${esc(r.subtitle || '')}</small></div>${still ? '<span class="rtag static">STATIC CHECK</span>' : ''}</li>`;
  }).join('');
}

function renderSamples() {
  const s = S.st?.log_samples || [];
  $('samples').innerHTML = `<div class="hint">Load a sample flight log as a 3D run</div>` + s.map((x) =>
    `<button data-sample="${esc(x.id)}"><b>${esc(x.label)}</b><small>${esc(x.filename || '')}</small></button>`).join('')
    + `<div class="hint">1-click FC parameter presets · rebuild a 3D rig + Agent DRC</div>` + PRESETS.map((x) =>
      `<button class="preset ${esc(x.tone)}" data-preset="${esc(x.id)}" title="${esc(x.title)}"><b>${domainBadge(x.domain)}${esc(x.label)}</b><small>${esc(x.filename)} · ${esc(x.expect)}</small></button>`).join('');
}

function renderParts() {
  const parts = S.run?.rig?.parts || [];
  const f = curFrame();
  const key = (S.run?.run_id || '') + parts.map((p) => statusAt(p, f)).join(',') + '|' + (S.sel?.type === 'part' ? S.sel.id : '') + '|' + S.epoch;
  if (key === S.partsKey) return;
  S.partsKey = key;
  $('partsHead').textContent = `UxV Parts (${count(parts)})`;
  $('partList').innerHTML = parts.map((p) => {
    const st = statusAt(p, f);
    const on = S.sel?.type === 'part' && S.sel.id === p.part_id;
    const dot = st === 'error' ? 'err' : st === 'warn' ? 'warn' : st === 'silent' ? 'silent' : 'ok';
    const def = partDef(p.kind);
    return `<li data-part="${esc(p.part_id)}" class="${st}${on ? ' on' : ''}" title="${esc(STATUS_LABEL[st] || st)}">
      <span class="pi">${iconFor(p.kind, def)}</span>
      <div class="rt"><b>${esc(p.label || p.part_id)}</b><small>${esc(p.binding || def?.label || humanKind(p.kind))}</small></div>
      <i class="vdot ${dot}"></i></li>`;
  }).join('');
}

// ---------------- card ----------------
function briefText(b) {
  if (!b) return '';
  const skip = new Set(['schema', 'run_id', 'title', 'verify_command']);
  let best = '';
  for (const [k, v] of Object.entries(b)) {
    if (skip.has(k) || typeof v !== 'string') continue;
    if (count(v.split('\n')) > count(best.split('\n')) || !best) best = v;
  }
  if (b.verify_command && !best.includes(b.verify_command)) best += `\n\n## Verify before claiming done\n${b.verify_command}\n`;
  return best;
}

function briefQuery() {
  const q = { run_id: S.run?.run_id };
  if (S.sel?.type === 'event') q.event_id = S.sel.id;
  else if (S.sel?.type === 'part') q.part_id = S.sel.id;
  else { const h = headlineEvent(S.run); if (h) q.event_id = h.event_id; }
  return q;
}

async function getBrief() {
  const q = briefQuery();
  const k = JSON.stringify(q) + '|' + S.rigKey + '|' + JSON.stringify(S.run?.field_notes || []);
  if (!S.briefs.has(k)) S.briefs.set(k, await api.brief(q));
  return S.briefs.get(k);
}

async function copyText(text) {
  let ok = false;
  try { await navigator.clipboard.writeText(text); ok = true; } catch { ok = false; }
  if (!ok) {
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'fixed';
    ta.style.opacity = '0';
    document.body.append(ta);
    ta.select();
    ok = document.execCommand('copy');
    ta.remove();
  }
  if (!ok) throw new Error('Clipboard is unavailable');
}

async function copyBrief(btn) {
  try {
    const text = briefText(await getBrief());
    if (!text) throw new Error('Brief is empty');
    await copyText(text);
    S.copied = JSON.stringify(briefQuery());
    btn.classList.add('done');
    btn.innerHTML = ICON.check + '<span>Brief Copied — paste into your agent</span>';
    toast('Brief copied for your coding agent');
    setTimeout(() => { S.copied = ''; renderCard(); }, 2200);
  } catch (e) {
    toast(e?.message || 'Could not build the brief', 'err');
  }
}

function whereHtml(p) {
  if (!p) return '';
  const st = statusAt(p, curFrame());
  const m = p.metrics || {};
  const metric = (label, v, unit, bad) => `<div class="metric ${bad || ''}"><span>${label}</span><b>${v}${unit}</b></div>`;
  return `<h3>Where on the vehicle</h3>
    <div class="where"><span class="pi">${iconFor(p.kind, partDef(p.kind))}</span><div class="wt"><b>${esc(p.label || p.part_id)} <span class="pill ${st === 'error' ? 'err' : st === 'warn' ? 'warn' : st === 'silent' ? 'info' : 'ok'}">${esc(STATUS_LABEL[st] || st)}</span></b>
      <div class="mono">mount ${esc(vec(p.mount_xyz_m))} m<br>rpy ${esc(vec(p.mount_rpy_deg, 1))}°<br>${esc(p.binding || '')}</div></div></div>
    <div class="metrics">
      ${metric('Rate', fmt(m.rate_hz, 1), ' Hz', m.rate_hz === 0 ? 'bad' : '')}
      ${metric('Latency', fmt(m.latency_ms, 1), ' ms', m.latency_ms > 40 ? 'meh' : '')}
      ${metric('Skew', fmt(m.clock_skew_ms, 0), ' ms', m.clock_skew_ms > 250 ? 'bad' : m.clock_skew_ms > 50 ? 'meh' : '')}
      ${metric('Drop', fmt(m.drop_pct, 1), '%', m.drop_pct > 5 ? 'bad' : m.drop_pct > 0 ? 'meh' : '')}
    </div>`;
}

// How the run knows its offset: mode, the two tracks it compares, and the basis note.
function basisHtml() {
  const c = S.cmp;
  if (!S.run) return '';
  const track = (cls, role, label) => `<div class="btrack ${cls}"><i aria-hidden="true"></i><span>${role}</span><b title="${esc(label)}">${esc(label)}</b></div>`;
  return `<section class="basis" aria-label="Measurement basis">
    <div class="bhead"><span class="bk">How this is measured</span><span class="mpill ${esc(c.pill.cls)}">${esc(c.pill.label)}</span></div>
    <div class="btracks">${track('ref', 'Reference', c.refLabel)}${c.hasSec ? track('sec', 'Compared', c.secLabel) : ''}</div>
    ${c.basisNote ? `<p class="bnote">${rich(c.basisNote)}</p>` : ''}
  </section>`;
}

function briefButtons(primary = true) {
  const done = S.copied === JSON.stringify(briefQuery());
  return `<button class="${primary ? 'primary' : 'secondary'}${done ? ' done' : ''}" data-act="copy">${done ? ICON.check + '<span>Brief Copied — paste into your agent</span>' : ICON.copy + '<span>Copy Brief for Coding Agent</span>'}</button>
    <button class="preview" data-act="preview" aria-expanded="${S.briefOpen}">${ICON.chev}<span>${S.briefOpen ? 'Hide Brief' : 'Preview Brief'}</span></button>
    ${S.briefOpen ? '<pre class="brief" id="briefPre">Loading brief…</pre>' : ''}`;
}

function evPill(ev) {
  const guard = ev.kind === 'SAFETY_CAGE_BLOCK';
  const cls = guard ? 'guard' : ev.kind === 'ADAPTER_NEEDED' ? 'cyan' : ev.severity === 'error' ? 'err' : ev.severity === 'warn' ? 'warn' : 'info';
  return `<span class="pill ${cls}">${esc(String(ev.kind || '').replace(/_/g, ' '))}</span>`;
}

function alsoHtml(exclude) {
  const others = events().filter((e) => e.event_id !== exclude).sort((a, b) => a.t_s - b.t_s).slice(0, 4);
  if (!count(others)) return '';
  return `<div class="also"><h3>Also in this run</h3>${others.map((e) => {
    const c = e.kind === 'SAFETY_CAGE_BLOCK' ? 'err' : e.severity === 'error' ? 'err' : e.severity === 'warn' ? 'warn' : 'cyan';
    return `<button data-ev="${esc(e.event_id)}"><i class="vdot ${c}"></i><span>${esc(e.title || e.kind)}</span><em>${fmt(e.t_s, 1)}s</em></button>`;
  }).join('')}</div>`;
}

// ---------------- UxV review: Agent ERC/DRC vs Human Sign-Off ----------------
// Prominent in Inspect Rig mode, on bench inspections or when expanded; one summary bar
// otherwise. The iteration diff follows either way.
function closedLoopHtml(run) {
  const iter = iterationHtml(run.iteration_diff, run);
  const drc = S.review?.drc;
  if (!drc) return iter;
  const so = signoffView(run, S.humanChecked.get(run.run_id));
  const bv = budgetView(run.rig?.budget);
  const inspect = S.mode === 'inspect' || run.source === 'rig_inspection';
  if (!inspect && !S.drcPanelOpen) return reviewBarHtml(drc, so, bv) + iter;
  const qgc = qgcView(run);
  const rev = S.review.rev;
  const pv = preArmView(run.pre_arm);
  const checksOpen = S.checksOpen ?? false;
  const open = { rev: S.subOpen.rev ?? rev.hasDiff, qgc: S.subOpen.qgc, bench: S.subOpen.bench };
  return drcPanelHtml(drc, { bv, pv, checksOpen, layers: viewLayers(), collapsible: !inspect, copied: S.copiedKey === 'drc' })
    + signoffPanelHtml(so, rev, qgc, benchSheetView(run, S.catalog, qgc), {
      open, layers: S.layers, inspect: S.mode === 'inspect', guideOpen: S.qgcGuideOpen, busy: S.exportBusy, copiedKey: S.copiedKey, exports: EXPORTS,
      lastParam: S.lastParamFile?.name || '', presets: PRESETS,
    })
    + (S.mode === 'inspect' ? catalogExplorerHtml(S.catalog, { open: S.catalogOpen, domain: S.catalogDomain, sel: S.catalogSel }) : '')
    + iter;
}

// QGC diff for the chosen stack. Bundles without `qgc_diff` read the rig's own FC export once.
function qgcView(run) {
  const exps = { px4: S.rigExports.get(run.run_id + '|px4'), ardupilot: S.rigExports.get(run.run_id + '|ardupilot') };
  const v = qgcDiffView(run, exps, S.qgcStack);
  if (v.source === 'export' && exps[v.stack] === undefined) loadRigExport(run.run_id, v.stack);
  return v;
}

function loadRigExport(runId, stack) {
  const cache = S.rigExports, k = runId + '|' + stack;
  if (cache.has(k)) return;
  cache.set(k, 'loading');
  api.rigExport(stack, runId)
    .then((res) => cache.set(k, res && typeof res.content === 'string' ? res : { error: 'Export returned no file' }))
    .catch((e) => cache.set(k, { error: e?.message || 'Export failed' }))
    .finally(() => {
      if (cache !== S.rigExports || S.run?.run_id !== runId) return;
      renderCard();
      if (S.benchOpen) renderBench();
    });
}

function flashCopied(key) {
  S.copiedKey = key;
  renderCard();
  clearTimeout(flashCopied.h);
  flashCopied.h = setTimeout(() => { S.copiedKey = ''; renderCard(); }, 1800);
}

async function copyCommand(key) {
  const g = S.run ? qgcView(S.run).guide : null;
  const text = key === 'drc' ? S.review?.drc?.cli : key === 'bridge' ? g?.bridge : key === 'studio' ? g?.studio : '';
  if (!text) return;
  try {
    await copyText(text);
    flashCopied(key);
    toast(key === 'drc' ? 'Headless DRC command copied' : 'Read-only co-observe command copied (egress=0)');
  } catch (e) {
    toast(e?.message || 'Could not copy the command', 'err');
  }
}

function setLayer(k, on) {
  if (!(k in S.layers)) return;
  S.layers[k] = on;
  renderTop();
  if (S.run) renderCard();
  invalidate();
}

// Safe patch from the QGC diff when the bundle has one, else the full rig-derived FC file.
function downloadPatch() {
  if (!S.run) return;
  const q = qgcView(S.run);
  if (!q.patch) { exportConfig(q.stack); return; }
  download(q.patch.filename, q.patch.content, 'text/plain');
  toast(`Downloaded ${q.patch.filename}${q.rebootRequired ? ' — reboot the FC in QGC after loading it' : ''}`);
}

function toggleSignoff(box) {
  const run = S.run;
  if (!run) return;
  const key = box.dataset.signoff;
  let m = S.humanChecked.get(run.run_id);
  if (!m) S.humanChecked.set(run.run_id, (m = Object.create(null)));
  if (box.checked) m[key] = true;
  else delete m[key];
  renderCard();
  const again = [...$('cardBody').querySelectorAll('input[data-signoff]')].find((x) => x.dataset.signoff === key);
  again?.focus({ preventScroll: true });
}

// ---------------- 1-page bench wiring & caliper sheet ----------------
function benchView() {
  return S.run ? benchSheetView(S.run, S.catalog, qgcView(S.run)) : null;
}

function renderBench() {
  const v = benchView();
  if (!v) { closeBench(); return; }
  const chassis = v.chassis ? chassisLabel(v.chassis, S.catalog?.chassis_defs?.[v.chassis]) : '';
  $('benchSub').textContent = [v.rigName, chassis, v.rev != null ? `Rev ${v.rev}` : '', v.massG != null ? `${fmt(v.massG, 0)} g` : ''].filter(Boolean).join(' · ');
  $('benchBody').innerHTML = benchModalHtml(v);
}

function openBench() {
  if (!S.run) return;
  S.benchOpen = true;
  renderBench();
  if (!S.benchOpen) return;
  $('benchModal').hidden = false;
  document.body.classList.add('modal-open');
  $('benchClose').focus({ preventScroll: true });
}

function closeBench() {
  if (!S.benchOpen) return;
  S.benchOpen = false;
  $('benchModal').hidden = true;
  document.body.classList.remove('modal-open');
  $('cardBody').querySelector('[data-act="bench"]')?.focus({ preventScroll: true });
}

function renderCard() {
  const run = S.run, card = $('cardBody');
  if (!run) return;
  const v = VERDICT[run.verdict] || { cls: 'info', label: run.verdict || 'Run' };
  const summary = run.summary || {};
  const c = S.cmp;
  const back = S.sel ? `<button class="back" data-act="back">${ICON.back}Run summary</button>` : `<span class="tstamp">${esc(run.title || '')}</span>`;
  let html = '';
  if (S.sel?.type === 'event') {
    const ev = events().find((e) => e.event_id === S.sel.id);
    // The first-open selection keeps the run's verdict and build strip on the card.
    if (ev && ev.event_id === S.intro) html = eventCard(ev, back, summary.headline, closedLoopHtml(run), true);
    else if (ev) html = eventCard(ev, back);
  } else if (S.sel?.type === 'part') {
    const p = partById(S.sel.id);
    if (p) html = partCard(p, back);
  }
  if (!html) {
    if (run.verdict === 'NOMINAL') {
      const drc = S.review?.drc;
      const drcFail = drc?.status === 'fail';
      const topPill = drcFail ? { cls: 'err', label: 'DRC Fail' } : v;
      const parts = run.rig?.parts || [];
      const healthy = parts.filter((p) => (p.status || 'ok') === 'ok').reduce((n) => n + 1, 0);
      const maxErr = typeof summary.max_divergence_m === 'number' ? summary.max_divergence_m : stage?.maxDiv || 0;
      const aligned = drcFail
        ? `<b>Headless DRC Violations Found</b><small>${drc.fail} design rule violation${drc.fail === 1 ? '' : 's'} must be resolved before bench sign-off.</small>`
        : c.hasSec
          ? `<b>All Systems Aligned — Bench Checks Nominal</b><small>${esc(c.secShort)} tracked ${esc(c.refShort)} within ${fmt(maxErr, 2)} m for the whole run.</small>`
          : `<b>No Issues Found</b><small>${esc(c.refShort)} · single stream, no compared track to align against.</small>`;
      const trackStats = c.hasSec
        ? `<div class="stat good"><span title="Max ${esc(c.deltaLabel)}">Max ${esc(c.deltaLabel)}</span><b>${fmt(maxErr, 2)}<small>m</small></b></div>
          <div class="stat"><span title="Mean ${esc(c.deltaLabel)}">Mean ${esc(c.deltaLabel)}</span><b>${fmt(summary.mean_divergence_m, 2)}<small>m</small></b></div>`
        : `<div class="stat"><span>Observed frames</span><b>${fmt(count(run.frames || []), 0)}</b></div>
          <div class="stat"><span>Duration</span><b>${fmt(duration(), 1)}<small>s</small></b></div>`;
      html = `<div class="chead"><span class="pill ${topPill.cls}">${esc(topPill.label)}</span>${back}</div>
        <div class="aligned"><span class="ring">${drcFail ? ICON.alert : ICON.check}</span><div>${aligned}</div></div>
        ${closedLoopHtml(run)}
        <div class="stats">
          ${trackStats}
          <div class="stat good"><span>Guard blocks</span><b>${fmt(summary.safety_blocks_count ?? 0, 0)}</b></div>
          <div class="stat good"><span>Parts healthy</span><b>${healthy}<small>/ ${count(parts)}</small></b></div>
        </div>
        ${basisHtml()}
        ${summary.headline ? `<h3>Summary</h3><p>${rich(summary.headline)}</p>` : ''}
        ${briefButtons(false)}`;
    } else {
      const h = headlineEvent(run);
      if (h) html = eventCard(h, back, summary.headline, closedLoopHtml(run));
      else html = `<div class="chead"><span class="pill ${v.cls}">${esc(v.label)}</span>${back}</div><h1>${esc(run.title || 'Run')}</h1><p>${rich(summary.headline || '')}</p>${closedLoopHtml(run)}${basisHtml()}${briefButtons(true)}`;
    }
  }
  const scene = stage?.previewScene ?? run.spatial_scene;
  const notes = (scene?.drawer ?? []).map(note=>`<p>${esc(note)}</p>`).join('');
  const warnings = [...new Set(scene?.warnings ?? [])].map(code=>`<code>${esc(code)}</code>`).join(' ');
  card.innerHTML = simulationAuditHtml(run) + notes + warnings + html;
  renderNotes();
  if (S.briefOpen) {
    getBrief().then((b) => { const pre = $('briefPre'); if (pre) pre.textContent = briefText(b); })
      .catch(() => { const pre = $('briefPre'); if (pre) pre.textContent = 'Brief unavailable from the local server.'; });
  }
}

// ---------------- builder field notes (static form, re-rendered list) ----------------
function noteAtText() {
  const p = S.sel?.type === 'part' ? partById(S.sel.id) : null;
  return `pins at t = ${S.t.toFixed(1)}s · ${p ? p.label || p.part_id : 'whole rig'}`;
}

function renderNotes() {
  const run = S.run;
  const on = !!run && Array.isArray(run.field_notes);
  $('notes').hidden = !on;
  if (!on) { S.notesKey = ''; return; }
  const selPart = S.sel?.type === 'part' ? S.sel.id : null;
  const parts = (run.rig?.parts || []).map((p) => p.part_id + ':' + (p.label || '')).join(',');
  const key = (run.run_id || '') + '|' + JSON.stringify(run.field_notes) + '|' + (selPart || '') + '|' + parts;
  if (key !== S.notesKey) {
    S.notesKey = key;
    $('noteList').innerHTML = notesHtml(run.field_notes, (id) => partById(id)?.label || id, selPart);
    $('noteCount').textContent = count(run.field_notes) ? String(count(run.field_notes)) : '';
  }
  setText('noteAt', noteAtText());
}

function focusNote(id) {
  const n = (S.run?.field_notes || []).find((x) => x && x.note_id === id);
  if (!n) return;
  if (n.part_id && partById(n.part_id)) selectPart(n.part_id); // may move S.t, so scrub after
  S.t = clamp(typeof n.t_s === 'number' && isFinite(n.t_s) ? n.t_s : 0, 0, duration());
  setPlaying(false);
  renderParts();
  renderCard();
  invalidate();
}

async function pinNote() {
  const input = $('noteInput');
  const text = [...input.value.trim()].slice(0, NOTE_MAX).join('');
  if (!text || !S.run) { input.focus({ preventScroll: true }); return; }
  if (S.noteBusy) return;
  const partId = S.sel?.type === 'part' && partById(S.sel.id) ? S.sel.id : null;
  const t = Math.round(S.t * 100) / 100;
  S.noteBusy = true;
  $('notePin').disabled = true;
  try {
    const st = stateOf(await api.addNote(S.run.run_id, text, t, partId));
    input.value = '';
    S.briefs.clear(); // the next Copy Brief includes the new note
    if (st) applyState(st);
    toast(`Pinned field note at t = ${t.toFixed(1)}s — included in the agent brief`);
  } catch (e) {
    toast(e?.message || 'Could not pin the field note', 'err');
  } finally {
    S.noteBusy = false;
    $('notePin').disabled = false;
    input.blur();
  }
}

// ---------------- one-click FC / URDF config export ----------------
// Local download of text the page already holds (Blob URL; nothing is uploaded).
function download(filename, content, type) {
  const name = String(filename || 'musubi-export.txt').replace(/[^\w.\-]+/g, '_');
  const url = URL.createObjectURL(new Blob([content], { type: type + ';charset=utf-8' }));
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.hidden = true;
  document.body.append(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 4000);
  return name;
}

async function exportConfig(target) {
  if (!S.run || S.exportBusy) return;
  S.exportBusy = target;
  renderCard();
  try {
    const res = await api.rigExport(target, S.run.run_id);
    if (!res || typeof res.content !== 'string') throw new Error('Export returned no file');
    const name = String(res.filename || `rig-${target}.txt`).replace(/[^\w.\-]+/g, '_');
    const type = target === 'ros2_urdf' || /\.urdf$/i.test(name) ? 'application/xml' : 'text/plain';
    download(name, res.content, type);
    try { await navigator.clipboard?.writeText(res.content); } catch { /* clipboard is optional */ }
    toast(`Exported ${res.filename || name} (${res.frame_convention || target})`);
  } catch (e) {
    toast(e?.message || 'Config export failed', 'err');
  } finally {
    S.exportBusy = '';
    renderCard();
  }
}

function eventCard(ev, back, headline, extra = '', intro = false) {
  const p = partById(ev.part_id);
  const runV = VERDICT[S.run?.verdict];
  return `<div class="chead">${evPill(ev)}<span class="tstamp">t = ${fmt(ev.t_s, 1)} s</span></div>
    ${S.sel && !intro ? `<div class="chead">${back}</div>` : headline ? `<p class="headline">${runV ? `<b>${esc(runV.label)}.</b> ` : ''}${rich(headline)}</p>` : ''}
    ${extra}
    <h1>${esc(ev.title || humanKind(ev.kind))}</h1>
    <h3>What happened</h3>${detailHtml(ev.detail)}
    ${basisHtml()}
    ${whereHtml(p)}
    ${ev.fix_hint ? `<h3>Fix hint</h3><div class="fix"><p>${rich(ev.fix_hint)}</p></div>` : ''}
    ${briefButtons(true)}
    ${alsoHtml(ev.event_id)}`;
}

function partCard(p, back) {
  const st = statusAt(p, curFrame());
  const evs = events().filter((e) => e.part_id === p.part_id).sort((a, b) => (SEV[a.severity] ?? 3) - (SEV[b.severity] ?? 3));
  const ev = evs[0];
  const issue = p.issue_title || ev?.title;
  const healthy = !issue && (p.status || 'ok') === 'ok';
  const pill = healthy ? '<span class="pill ok">Healthy</span>' : `<span class="pill ${st === 'error' || p.status === 'error' ? 'err' : st === 'silent' || p.status === 'silent' ? 'info' : 'warn'}">${esc(humanKind(p.kind))}</span>`;
  return `<div class="chead">${pill}${back}</div>
    <h1>${esc(issue || (p.label || p.part_id) + ' is healthy')}</h1>
    ${healthy ? `<p>No issues recorded for this ${esc(humanKind(p.kind).toLowerCase())} during the run.</p>` : `<h3>What happened</h3>${detailHtml(p.issue_detail || ev?.detail || '')}`}
    ${whereHtml(p)}
    ${ev?.fix_hint ? `<h3>Fix hint</h3><div class="fix"><p>${rich(ev.fix_hint)}</p></div>` : ''}
    ${briefButtons(!healthy)}
    ${healthy ? '' : alsoHtml(ev?.event_id)}`;
}

// ---------------- selection & modes ----------------
function selectPart(id) {
  const p = partById(id);
  if (!p) return;
  S.sel = { type: 'part', id };
  S.intro = null;
  S.focusPart = id;
  S.briefOpen = false;
  const f = curFrame();
  if (statusAt(p, f) === 'ok' && (p.status || 'ok') !== 'ok') {
    const ev = events().filter((e) => e.part_id === id).sort((a, b) => (SEV[a.severity] ?? 3) - (SEV[b.severity] ?? 3))[0];
    if (ev) S.t = clamp(ev.t_s + 0.3, 0, duration());
  }
  setPlaying(false);
  setMode('inspect');
  renderParts();
  renderCard();
}

function selectEvent(id) {
  const ev = events().find((e) => e.event_id === id);
  if (!ev) return;
  S.sel = { type: 'event', id };
  S.intro = null;
  S.briefOpen = false;
  S.t = clamp(ev.t_s, 0, duration());
  setPlaying(false);
  if (S.mode === 'inspect' && ev.part_id && partById(ev.part_id)) { S.focusPart = ev.part_id; setMode('inspect'); }
  renderParts();
  renderCard();
  invalidate();
}

function clearSel() {
  S.sel = null;
  S.intro = null;
  S.briefOpen = false;
  renderParts();
  renderCard();
  invalidate();
}

function heading(f) { return ((f?.real_rpy_deg?.[2] || 0) * Math.PI) / 180; }

function safeRect(W, H) {
  const rail = rects.rail, card = rects.card, top = rects.topbar, bot = rects.timeline;
  const l = rail.shown ? rail.right + 12 : 0, r = card.shown ? card.left - 12 : W;
  const t = top.bottom + 4, b = bot.top - 4;
  return { l, r, t, b, w: Math.max(100, r - l), h: Math.max(100, b - t), W, H };
}

function fitDist(radius) {
  const W = innerWidth, H = innerHeight;
  const sr = safeRect(W, H);
  const tv = Math.tan(cam.fov / 2);
  const effV = Math.atan(tv * (sr.h / H)), effH = Math.atan(tv * (sr.w / H));
  return (radius / Math.sin(Math.min(effV, effH))) * 1.0;
}

function setMode(m, o = {}) {
  const changed = S.mode !== m;
  S.mode = m;
  cam.offset = [0, 0, 0];
  if (stage && S.run) {
    const f = stage.frameAt(S.t);
    const span = stage.span;
    if (m === 'world') {
      const bt = stage.bounds(false), bc = stage.bounds(S.layers.cage);
      const b = bc.radius > bt.radius * 1.7 ? { center: bt.center, radius: Math.max(bt.radius * 0.8, stage.span * 4) } : bc;
      cam.set({ target: b.center, dist: fitDist(b.radius), yaw: -2.15, pitch: 0.5 }, o.snap);
    } else if (m === 'follow') {
      S.followYaw = 0.6;
      cam.set({ target: f.real_xyz_m, dist: Math.max(span * 8, 4.5), pitch: 0.34, yaw: heading(f) + Math.PI + S.followYaw }, o.snap);
    } else {
      let yaw = heading(f) - 0.85;
      let d = span * 2.7;
      if (S.focusPart) {
        const p = partById(S.focusPart);
        const mp = p?.mount_xyz_m || [0, 0, 0];
        if (Math.hypot(mp[0], mp[1]) > span * 0.12) yaw = heading(f) + Math.atan2(mp[1], mp[0]);
        d = clamp(span * 1.25, 0.55, 2.4);
      }
      cam.set({ target: f.real_xyz_m, dist: d, pitch: 0.48, yaw }, o.snap);
    }
  }
  renderTop();
  if (changed && S.run) renderCard(); // the build strip depends on the mode
  invalidate();
}

function setPlaying(on) {
  S.playing = on;
  $('playBtn').classList.toggle('on', on);
  $('playBtn').setAttribute('aria-label', on ? 'Pause' : 'Play');
  invalidate();
}

// ---------------- labels ----------------
function vehicleCenter() {
  const b = stage.chassis.bounds;
  return xformPoint(stage.realModel, scale(add(b[0], b[1]), 0.5));
}

function buildLabels(W, H) {
  if (stage?.articulated) return [];
  const out = [];
  if (!stage || !stage.realModel) return out;
  const f = stage.f, c = S.cmp, L = viewLayers();
  if (S.calmMode && !S.xrayHeld && !S.auditDrawerOpen) {
    const target = S.hover || S.sel;
    if (!target || S.run?.verdict === 'NOMINAL') return [];
    const part = target.type === 'part' && partById(target.id);
    const pin = target.type === 'event' && stage.pins?.find(item => item.ev.event_id === target.id);
    const status = part ? statusAt(part,f) : pin?.ev.severity;
    if (!['warn','error','silent','degraded'].includes(status)) return [];
    return [{id:'alert',p:part ? stage.partWorld(target.id) : pin.head, text:String(part ? part.issue_title || part.label : pin.ev.kind).slice(0,18),
      cls:'part '+status,pri:100,dir:[1,-1],r0:22}];
  }
  const vc = cam.project(vehicleCenter());
  const dirFrom = (p) => { const s = cam.project(p); return [s.x - vc.x || 1, s.y - vc.y || -1]; };
  if (S.mode === 'inspect' && stage.detail > 0.5) {
    for (const o of stage.partObjs) {
      const p = o.part, st = statusAt(p, f);
      const sel = S.sel?.type === 'part' && S.sel.id === p.part_id;
      const pw = stage.partWorld(p.part_id);
      const bad = st === 'warn' || st === 'error';
      out.push({
        id: 'part:' + p.part_id, p: pw, text: p.label || p.part_id,
        sub: bad ? shortTag(p.issue_title) : st === 'silent' ? 'no signal' : '',
        cls: 'part ' + (bad || st === 'silent' ? st : '') + (sel ? ' sel' : ''),
        pri: sel ? 100 : st === 'error' ? 90 : st === 'warn' ? 80 : st === 'silent' ? 70 : 40,
        dir: dirFrom(pw), r0: 30, onClick: () => selectPart(p.part_id),
        leader: st === 'error' ? 'rgba(255,94,97,0.8)' : st === 'warn' ? 'rgba(255,179,66,0.8)' : 'rgba(220,228,238,0.45)',
      });
      if (o.imu?.off) {
        const tag = `${o.imu.yaw > 0 ? '+' : ''}${fmt(o.imu.yaw, 0)}° yaw vs chassis`;
        out.push({ id: 'imu:' + p.part_id, p: xformPoint(stage.realModel, add(p.mount_xyz_m, [0.05, 0.05, 0.03])), text: 'IMU axes', sub: tag, cls: 'imu', pri: 85, dir: [1, -1.4], r0: 46, leader: 'rgba(255,94,97,0.6)' });
      }
    }
    stage.rotors.forEach((r, i) => {
      if (!r.violated) return;
      const rp = stage.rotorWorld(i);
      const who = r.strikes.map((s) => partById(s.id)?.label || s.id).join(', ');
      out.push({ id: 'rotor:' + i, p: rp, text: 'Rotor keep-out', sub: clip(who || 'blade strike', 26), cls: 'part error', pri: 88, dir: dirFrom(rp), r0: 34, leader: 'rgba(255,94,97,0.85)' });
    });
    const cog = stage.cog, cp = L.cones && cog ? stage.cogWorld() : null;
    if (cp) {
      const lv = cog.level;
      out.push({
        id: 'cog', p: cp, text: 'Center of Gravity', sub: 'Δ ' + Math.round(cog.off * 1000) + ' mm',
        cls: 'cog' + (lv === 'ok' ? '' : ' ' + lv), pri: lv === 'error' ? 89 : lv === 'warn' ? 84 : 45, dir: [-1, 1.2], r0: 34,
        leader: lv === 'error' ? 'rgba(255,94,97,0.85)' : lv === 'warn' ? 'rgba(255,179,66,0.85)' : 'rgba(69,222,158,0.75)',
      });
    }
    reviewLabels(out, L, true, dirFrom);
    return out;
  }
  const real = f.real_xyz_m;
  const top = (p) => add(p, [0, 0, stage.span * stage.vs * 0.45]);
  const tb = stage.bounds(false);
  const planar = tb.hi[2] - Math.max(tb.lo[2], 0) < stage.span * 4 + 2;
  const tc = cam.project(tb.center);
  const outward = (p, fb) => {
    if (!planar) return fb;
    const s = cam.project(p), dx = s.x - tc.x, dy = s.y - tc.y;
    return Math.hypot(dx, dy) > 12 ? [dx, dy] : fb;
  };
  out.push({ id: 'real', p: top(real), text: c.refShort, sub: Math.abs(real[2]) > 0.3 ? `z ${fmt(real[2], 1)} m` : '', cls: 'real', pri: 70, dir: [1, 0.5], r0: 34, leader: 'rgba(69,222,158,0.7)' });
  if (L.ghost && f.ghost_xyz_m) {
    out.push({ id: 'ghost', p: top(f.ghost_xyz_m), text: c.secShort, sub: Math.abs(f.ghost_xyz_m[2]) > 0.3 ? `z ${fmt(f.ghost_xyz_m[2], 1)} m` : '', cls: 'ghost', pri: 68, dir: outward(f.ghost_xyz_m, [-1, -0.6]), r0: 34, leader: 'rgba(115,224,255,0.7)' });
    if (stage.divNow > Math.max(0.5, stage.span)) {
      out.push({ id: 'delta', p: scale(add(real, f.ghost_xyz_m), 0.5), text: `Δ ${fmt(stage.divNow, 1)} m`, sub: c.deltaLabel.replace(/\s*Δ\s*$/, ''), cls: 'delta', pri: 90, dir: outward(scale(add(real, f.ghost_xyz_m), 0.5), [1, 0]), r0: planar ? 30 : 18, leader: 'rgba(255,255,255,0.5)' });
    }
  }
  for (const b of stage.beacons) {
    if (S.t < b.t - 0.05) continue;
    out.push({ id: 'guard', p: b.p, text: 'BLOCKED BY SAFETY GUARD', sub: `t ${fmt(b.t, 1)} s`, cls: 'guard clickable', pri: 95, dir: [1, -1], r0: 40, leader: 'rgba(255,70,82,0.85)', onClick: b.ev ? () => selectEvent(b.ev.event_id) : null });
    break;
  }
  if (S.mode === 'follow') {
    for (const o of stage.partObjs) {
      const st = statusAt(o.part, f);
      if (st !== 'error' && st !== 'warn') continue;
      out.push({ id: 'part:' + o.part.part_id, p: stage.partWorld(o.part.part_id), text: o.part.label, sub: shortTag(o.part.issue_title), cls: 'part ' + st, pri: 60, dir: [-1, 1], r0: 40, onClick: () => selectPart(o.part.part_id), leader: st === 'error' ? 'rgba(255,94,97,0.8)' : 'rgba(255,179,66,0.8)' });
    }
  }
  if (S.sel?.type === 'event') {
    const pin = (stage.pins || []).find((p) => p.ev.event_id === S.sel.id);
    if (pin && pin.ev.kind !== 'SAFETY_CAGE_BLOCK') out.push({ id: 'pin', p: pin.head, text: String(pin.ev.kind).replace(/_/g, ' '), sub: `${fmt(pin.ev.t_s, 1)} s`, cls: 'pin ' + (pin.ev.severity === 'error' ? 'error' : pin.ev.severity === 'warn' ? 'warn' : ''), pri: 80, dir: [-1, -1], r0: 22 });
  }
  reviewLabels(out, L, false, dirFrom);
  if (S.mode === 'world') {
    const b = S.sceneB || stage.bounds();
    const ext = Math.max(b.hi[0], 4);
    out.push({ id: 'ax', p: [ext + 1.5, 0, 0], text: '+X · EAST / FWD', cls: 'axis x', pri: 10, r0: 0 });
    out.push({ id: 'ay', p: [0, Math.max(b.hi[1], 4) + 1.5, 0], text: '+Y · NORTH / LEFT', cls: 'axis y', pri: 9, r0: 0 });
    if (stage.cage && S.layers.cage) {
      const cb = stage.cage.bounds_m;
      const sr = safeRect(W, H);
      const zc = cb.z[1], mx = (cb.x[0] + cb.x[1]) / 2, my = (cb.y[0] + cb.y[1]) / 2;
      const cands = [[cb.x[0], cb.y[1], zc], [cb.x[0], cb.y[0], zc], [cb.x[1], cb.y[1], zc], [cb.x[1], cb.y[0], zc], [mx, cb.y[1], zc], [cb.x[0], my, zc], [mx, cb.y[0], zc], [cb.x[1], my, zc]];
      const inside = (p) => { const s = cam.project(p); return s.vis && s.x > sr.l + 40 && s.x < sr.r - 40 && s.y > sr.t + 30 && s.y < sr.b - 30; };
      const cp = cands.find(inside) || cands[0];
      out.push({ id: 'cage', p: cp, text: `SAFETY CAGE · ${fmt(cb.z[1], 0)} m CEILING`, cls: 'cagel', pri: 20, dir: [-1, -1], r0: 14, leader: 'rgba(184,196,211,0.4)' });
    }
  }
  return out;
}

// Agent DRC keep-out / occluded cones (Inspect Rig) and Rev N -> Rev N+1 move tags.
const LEADER = { error: 'rgba(255,94,97,0.85)', warn: 'rgba(255,179,66,0.85)', ok: 'rgba(115,224,255,0.75)' };
function reviewLabels(out, L, inspect, dirFrom) {
  const w = (p) => stage.bodyWorld(p);
  const lv = (s) => (s === 'fail' ? 'error' : s === 'warn' ? 'warn' : '');
  if (inspect && stage.detail > 0.5 && L.keepout) {
    for (const k of stage.keepouts) {
      const p = w([k.center[0], k.center[1], k.center[2] + k.radius]), v = lv(k.status);
      out.push({
        id: 'keep:' + k.part_id, p, text: `Mag Keep-Out · ${fmt(k.measuredMm, 0)} / ${fmt(k.limitMm, 0)} mm`,
        sub: k.source ? `${v ? 'too close to' : 'nearest'} ${clip(partById(k.source)?.label || k.source, 18)}` : '',
        cls: 'keep ' + v, pri: v === 'error' ? 87 : v === 'warn' ? 79 : 44, dir: dirFrom(p), r0: 30, leader: LEADER[v || 'ok'],
      });
    }
  }
  if (inspect && stage.detail > 0.5 && L.cones) {
    for (const c of stage.fovCones) {
      if (c.status === 'pass') continue;
      let tip = add(c.origin, scale(c.axis, c.range * 0.8));
      if (c.kind === 'horizon_ring') {
        const blk = c.occluders.length ? partById(c.occluders[0])?.mount_xyz_m : null;
        const dx = blk ? blk[0] - c.origin[0] : 1, dy = blk ? blk[1] - c.origin[1] : 0;
        const h = Math.hypot(dx, dy) || 1;
        tip = [c.origin[0] + (dx / h) * c.range * 0.75, c.origin[1] + (dy / h) * c.range * 0.75, c.origin[2]];
      }
      const p = w(tip), v = lv(c.status) || 'warn';
      out.push({
        id: 'cone:' + c.part_id, p, text: `${c.kind === 'sky_cone' ? 'Sky cone' : coneName(c.kind)} ${fmt(c.occlusion, 1)}% occluded`,
        sub: clip(c.occluders.map((id) => partById(id)?.label || id).join(', '), 26), cls: 'part ' + v, pri: 86, dir: dirFrom(p), r0: 30, leader: LEADER[v],
      });
    }
  }
  if (L.revGhost && (inspect ? stage.detail > 0.35 : S.review?.rev?.hasDiff && stage.detail > 0.35)) {
    const tag = revTag(S.review.rev);
    for (const d of stage.revDiffs) {
      const p = w(d.arrow ? scale(add(d.from, d.to), 0.5) : d.from || d.to);
      out.push({ id: 'rev:' + d.part_id, p, text: `${tag} · ${revChangeText(d)}`, sub: clip(d.label, 22), cls: 'rev', pri: 77, dir: dirFrom(p), r0: 28, leader: 'rgba(115,224,255,0.75)' });
    }
  }
}

// ---------------- events wiring ----------------
// Any click in the chrome may change what the stage shows.
document.addEventListener('click', () => invalidate(), true);
document.addEventListener('visibilitychange', () => { if (!document.hidden) invalidate(); });

$('modes').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-mode]');
  if (!b) return;
  if (b.dataset.mode === 'inspect' && S.sel?.type !== 'part') S.focusPart = null;
  setMode(b.dataset.mode);
});
$('layers').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-layer]');
  if (!b || b.disabled) return;
  setLayer(b.dataset.layer, !S.layers[b.dataset.layer]);
});
$('speed').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-speed]');
  if (!b) return;
  S.speed = Number(b.dataset.speed);
  renderTop();
});
$('playBtn').addEventListener('click', () => togglePlay());
$('reflexBtn').onclick = () => {
  if (!stage || !S.run || $('reflexBtn').hidden) return;
  S.reflex = !S.reflex;
  $('reflexBtn').setAttribute('aria-pressed',String(S.reflex));
  const preview = S.reflex ? {...S.run, frames:synthesizeReflexFrames(S.run.rig,S.catalog), comparison:{has_secondary:true}} : S.run;
  S.cmp = comparisonView(preview);
  stage.setRun(preview,S.st.compare_run,S.catalog);
  renderTop();
  for(const button of $('pokeTools').children) button.setAttribute('aria-pressed','false');
  stage.setReview({cones:S.review.drc?.cones || [],keepouts:S.review.drc?.keepouts || [],diffs:S.review.rev.diffs});
  S.t = 0;
  S.epoch++;
  tl.setRun({...preview,duration_s:duration()},frames(),S.run.rig.safety_cage?.max_divergence_m,S.cmp.hasSec);
  setPlaying(S.reflex);
};
$('stepBack').addEventListener('click', () => step(-1));
$('stepFwd').addEventListener('click', () => step(1));

function togglePlay() {
  if(stage?.poke && !S.playing) return resumePoke();
  if (!S.playing && S.t >= duration() - 1e-3) S.t = 0;
  setPlaying(!S.playing);
}
function step(dir) {
  const F = frames();
  setPlaying(false);
  if (!count(F)) return;
  const i = F.findIndex((f) => f.t_s > S.t + 1e-6);
  if (dir > 0) S.t = i < 0 ? duration() : F[i].t_s;
  else {
    let j = F.findLastIndex((f) => f.t_s < S.t - 1e-6);
    S.t = j < 0 ? 0 : F[j].t_s;
  }
  invalidate();
}

$('runsToggle').addEventListener('click', () => {
  S.runsCollapsed = !S.runsCollapsed;
  renderRuns();
});
$('runList').addEventListener('click', (e) => {
  const li = e.target.closest('li[data-run]');
  if (li && li.dataset.run !== S.st?.active_run_id) act(api.select(li.dataset.run));
});
$('partList').addEventListener('click', (e) => {
  const li = e.target.closest('li[data-part]');
  if (li) selectPart(li.dataset.part);
});
$('samplesBtn').addEventListener('click', (e) => {
  e.stopPropagation();
  const open = $('samples').hidden;
  $('samples').hidden = !open;
  $('samplesBtn').setAttribute('aria-expanded', open ? 'true' : 'false');
});
$('samples').addEventListener('click', (e) => {
  const b = e.target.closest('button[data-sample], button[data-preset]');
  if (!b) return;
  $('samples').hidden = true;
  $('samplesBtn').setAttribute('aria-expanded', 'false');
  if (b.dataset.preset) { reconstructPreset(b.dataset.preset); return; }
  const s = (S.st?.log_samples || []).find((x) => x.id === b.dataset.sample);
  act(api.sample(b.dataset.sample), `Loaded sample · ${s?.filename || b.dataset.sample}`);
});
document.addEventListener('click', (e) => {
  if (!$('samples').hidden && !e.target.closest('#samples') && !e.target.closest('#samplesBtn')) {
    $('samples').hidden = true;
    $('samplesBtn').setAttribute('aria-expanded', 'false');
  }
});
$('card').addEventListener('click', (e) => {
  const b = e.target.closest('button');
  if (!b || b.disabled) return;
  if (b.dataset.act === 'copy') copyBrief(b);
  else if (b.dataset.act === 'preview') { S.briefOpen = !S.briefOpen; renderCard(); }
  else if (b.dataset.act === 'back') clearSel();
  else if (b.dataset.act === 'checks') { S.checksOpen = b.getAttribute('aria-expanded') !== 'true'; renderCard(); }
  else if (b.dataset.act === 'drcOpen') { S.drcPanelOpen = true; renderCard(); }
  else if (b.dataset.act === 'drcClose') { S.drcPanelOpen = false; renderCard(); }
  else if (b.dataset.act === 'copyDrc') copyCommand('drc');
  else if (b.dataset.act === 'revFocus') {
    S.layers.revGhost = true;
    if (S.sel?.type !== 'part') S.focusPart = null;
    setMode('inspect');
    renderTop();
    renderCard();
  }
  else if (b.dataset.act === 'patch') downloadPatch();
  else if (b.dataset.act === 'reconstructPick') pickReconstruct();
  else if (b.dataset.act === 'reconstructLast') reconstructParams(S.lastParamFile);
  else if (b.dataset.preset) reconstructPreset(b.dataset.preset);
  else if (b.dataset.act === 'guide') { S.qgcGuideOpen = !S.qgcGuideOpen; renderCard(); }
  else if (b.dataset.act === 'bench') openBench();
  else if (b.dataset.layerChip) setLayer(b.dataset.layerChip, !S.layers[b.dataset.layerChip]);
  else if (b.dataset.stack) { S.qgcStack = b.dataset.stack; renderCard(); }
  else if (b.dataset.sub) { S.subOpen[b.dataset.sub] = b.getAttribute('aria-expanded') !== 'true'; renderCard(); }
  else if (b.dataset.copy) copyCommand(b.dataset.copy);
  else if (b.dataset.export) exportConfig(b.dataset.export);
  else if (b.dataset.note) focusNote(b.dataset.note);
  else if (b.dataset.ev) selectEvent(b.dataset.ev);
  else if (b.dataset.catOpen) { S.catalogOpen = !S.catalogOpen; renderCard(); }
  else if (b.dataset.catDomain) { S.catalogDomain = b.dataset.catDomain; S.catalogSel = null; renderCard(); }
  else if (b.dataset.catItem) { S.catalogSel = S.catalogSel === b.dataset.catItem ? null : b.dataset.catItem; renderCard(); }
});
// Human sign-off boxes live only in this browser tab; no payload can tick them.
$('card').addEventListener('change', (e) => {
  const box = e.target.closest('input[data-signoff]');
  if (box) toggleSignoff(box);
});
$('benchModal').addEventListener('click', (e) => {
  if (e.target === $('benchModal')) { closeBench(); return; }
  const b = e.target.closest('button[data-bench]');
  if (!b) return;
  const act = b.dataset.bench;
  if (act === 'close') { closeBench(); return; }
  if (act === 'print') { window.print(); return; }
  const v = benchView();
  if (!v) return;
  const name = act === 'md' ? download(v.filenameMd, v.markdown, 'text/markdown') : download(v.filenameHtml, v.html, 'text/html');
  toast(`Downloaded ${name}`);
});
$('noteForm').addEventListener('submit', (e) => { e.preventDefault(); pinNote(); });
$('noteInput').addEventListener('input', (e) => {
  const c = [...e.target.value];
  if (count(c) > NOTE_MAX) e.target.value = c.slice(0, NOTE_MAX).join('');
});

// file drop + picker: flight logs bind onto the active rig, FC parameter files are audited against it.
// In the static demo the same files are decoded in this tab's memory (client_reconstruct.js); nothing is uploaded.
const ACCEPT = /\.(tlog|bin|ulg|nc|jsonl|nmea|raw|param|params)$/i;
const PARAMS = /\.(param|params)$/i;
async function auditParams(file) {
  if (file.size > 4 * 1024 * 1024) { toast('Parameter file is larger than 4 MiB', 'err'); return; }
  toast(`Auditing ${file.name} against the 3D rig…`);
  try {
    const res = await api.paramAudit(await file.text(), S.run?.run_id);
    const st = stateOf(res);
    const audit = Array.isArray(res?.findings) ? res : Array.isArray(res?.audit?.findings) ? res.audit : st?.active_run?.param_audit || null;
    if (st) applyState(st);
    const n = audit && Array.isArray(audit.findings) ? count(audit.findings)
      : count((st?.active_run?.events || []).filter((e) => String(e?.kind || '').startsWith('PARAM_')));
    if (n > 0) toast(`FC .param audited — ${n} mismatch${n === 1 ? '' : 'es'} highlighted`, 'warn');
    else if (audit && audit.complete === false) toast(`FC .param matches 3D rig (FRD verified) · ${fmt(audit.checked_count, 0)} values checked, some rig parameters missing`, 'warn');
    else toast('FC .param matches 3D rig (FRD verified)');
  } catch (e) {
    toast(e?.message || 'Parameter audit failed', 'err');
  }
  rememberParams(file);
}
function rememberParams(file) {
  S.lastParamFile = file;
  if (S.run) renderCard();
}
// Zero-authoring import: chassis, board rotation, GNSS lever arms, ports and geofence are rebuilt
// from the backup (by the local server, or in this tab's memory in the static demo), saved as the
// next rig revision and checked by Agent ERC/DRC.
async function reconstructParams(file) {
  if (!file) return;
  if (!PARAMS.test(file.name)) { toast('Choose a .param or .params file to reconstruct a rig', 'err'); return; }
  if (file.size > 1024 * 1024) { toast('Parameter file is larger than 1 MiB', 'err'); return; }
  await reconstructText(await file.text(), file);
}
async function reconstructText(text, file) {
  toast(`Reconstructing a 3D rig from ${file.name}…`);
  try {
    const res = await api.rigReconstruct(text, file.name);
    const st = stateOf(res);
    if (st) applyState(st);
    S.lastParamFile = file;
    S.sel = null;
    setMode('inspect');
    renderCard();
    const slug = res?.reconstruction?.chassis || st?.active_run?.rig?.chassis || '';
    const chassis = slug ? chassisLabel(slug, S.catalog?.chassis_defs?.[slug]).toLowerCase() : 'UxV';
    toast(`Reconstructed ${chassis} rig from ${file.name} — Agent ERC/DRC updated`);
  } catch (e) {
    toast(e?.message || 'Rig reconstruction failed', 'err');
  }
}
// 1-click presets: the same request a dropped backup makes, so live and static modes match.
function reconstructPreset(id) {
  const preset = SAMPLE_PARAMS.find((x) => x.id === id);
  if (!preset) return;
  reconstructText(preset.content, new File([preset.content], preset.filename, { type: 'text/plain' }));
}
function pickReconstruct() {
  $('reconstructInput').click();
}
// The bundled sample and capture-only rigs are not the builder's own, so a dropped backup rebuilds a rig.
const unauthoredRig = () => ['studio', 'log'].includes(S.run?.rig?.authored_by);
async function previewSpatial(file) {
  if (!stage || !S.run || file.size>65536) return toast('Select a rig and a scene up to 64 KiB','err');
  const run=stage.run, ticket=stage.previewTicket=Symbol();
  stage.previewSource=null;
  const feed=spatialStream(run.rig,stage.frameAt(S.t),stage.catalog);
  const reader=file.stream().pipeThrough(new TextDecoderStream()).getReader();
  let source='';
  try {
    while(true) {
      const {value='',done}=await reader.read();
      if(stage.run!==run || stage.previewTicket!==ticket) return;
      source+=value;
      stage.previewScene=feed(value,done);
      invalidate();
      if(done) break;
    }
    stage.previewSource=source;
    renderCard();
  } finally { await reader.cancel(); }
}
function upload(file) {
  if (!file) return;
  if (/\.sui$/i.test(file.name)) {
    previewSpatial(file).catch(()=>toast('Cannot preview scene','err'));
    return;
  }
  if (!ACCEPT.test(file.name)) { toast('Unsupported file type — use .tlog .bin .ulg .nc .jsonl .nmea .raw .param or .params', 'err'); return; }
  if (PARAMS.test(file.name)) {
    if (unauthoredRig()) reconstructParams(file);
    else auditParams(file);
    return;
  }
  if (file.size > 32 * 1024 * 1024) { toast('Log is larger than 32 MiB', 'err'); return; }
  toast(api.staticDemo ? `Decoding ${file.name} in this tab (no upload)…` : `Parsing ${file.name}…`);
  act(api.drop(file), `Loaded ${file.name}`);
}
if (!$('fileInput').accept.includes('.nmea')) $('fileInput').accept += ',.nmea';
$('dropBtn').addEventListener('click', () => $('fileInput').click());
$('fileInput').addEventListener('change', (e) => { upload(e.target.files?.[0]); e.target.value = ''; });
$('reconstructInput').addEventListener('change', (e) => { reconstructParams(e.target.files?.[0]); e.target.value = ''; });
let dragDepth = 0;
const hasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
window.addEventListener('dragenter', (e) => { if (!hasFiles(e)) return; e.preventDefault(); dragDepth++; $('dropzone').hidden = false; });
window.addEventListener('dragover', (e) => { if (hasFiles(e)) e.preventDefault(); });
window.addEventListener('dragleave', (e) => { if (!hasFiles(e)) return; dragDepth = Math.max(0, dragDepth - 1); if (!dragDepth) $('dropzone').hidden = true; });
window.addEventListener('drop', (e) => {
  if (!hasFiles(e)) return;
  e.preventDefault();
  dragDepth = 0;
  $('dropzone').hidden = true;
  upload(e.dataTransfer.files?.[0]);
});

// keyboard
window.addEventListener('keydown', (e) => {
  if (S.benchOpen) {
    if (e.key === 'Escape') { e.preventDefault(); closeBench(); }
    return;
  }
  if (e.target.closest && e.target.closest('input, textarea')) {
    if (e.key === 'Escape') e.target.blur();
    return;
  }
  if (e.metaKey || e.ctrlKey || e.altKey) return;
  invalidate();
  if (e.code === 'Space') { e.preventDefault(); togglePlay(); }
  else if (e.key === ',') step(-1);
  else if (e.key === '.') step(1);
  else if (e.key === '1') { if (S.sel?.type !== 'part') S.focusPart = null; setMode('inspect'); }
  else if (e.key === '2') setMode('follow');
  else if (e.key === '3') setMode('world');
  else if (e.key === 'Escape') clearSel();
});

// stage pointer: orbit / pan / zoom / pick
const cv = $('stage');
function resumePoke() {
  S.t=stage.live.t_s;
  stage.poke.until=S.t+3;
  setPlaying(true);
}

function startPoke(tool) {
  if(!stage.poke) {
    const pose=stage.articulated, rig=structuredClone(S.run.rig), model=buildReflexModel(rig,S.catalog);
    const live={...stage.frameAt(S.t),t_s:S.t,index:0,reaction:pose?stage.staticReaction:undefined};
    live.act??={u_norm:model.actuators.map(()=>0)};
    stage.setRun({...S.run,rig,frames:[live],comparison:{has_secondary:true}},null,S.catalog);
    stage.setArticulatedPose(pose);
    stage.live=live;
    const channels={};
    for(const key of ['cob_xyz_m','tether_anchor_xyz_m','tether_tension_n','tether_limit_n','cavitation_ratio','clock_skew_ms','sampling_window_ms','sun_xyz','sun_exclusion_deg','seafloor_z_m','range_m','horizon_deg']) {
      if(live.channels[key]!=null) channels[key]=live.channels[key];
    }
    if(stage.water && S.run.drc_report?.metrics?.cb_xyz_m) channels.cob_xyz_m??=S.run.drc_report.metrics.cb_xyz_m;
    stage.poke={model,disturbance:{actuator_fault_mask:[],channels},until:S.t+3};
    S.reflex=true;
    $('reflexBtn').setAttribute('aria-pressed','true');
    renderTop();
  }
  stage.poke.tool=tool;
  stage.poke.anchor=S.sel?.type==='part'?'part:'+S.sel.id:'body';
  if(tool!=='hbom_ring' && stage.swap) {
    stage.swap=null;
    stage.poke.model=buildReflexModel(stage.rig,S.catalog);
    resumePoke();
  }
  for(const button of $('pokeTools').children) button.setAttribute('aria-pressed',String(button.dataset.poke===tool));
  invalidate();
}

function previewRing(id) {
  const rig=stage.rig, part=stage.byId[id].part, defs=S.catalog.part_defs, base=defs[part.kind];
  const choices=Object.keys(defs).filter(kind=>kind!==part.kind && defs[kind].category===base.category && defs[kind].bus_kind===base.bus_kind && defs[kind].sensor_volume?.kind===base.sensor_volume?.kind).slice(0,8);
  if(!choices.length) return toast('No matching catalog alternative','err');
  const index=stage.swap?.id===id?(stage.swap.index+1)%choices.length:0;
  const hbom=S.run.hbom??rig.hbom??{components:rig.parts.map(item=>({instance_id:item.instance_id??item.part_id,mass_g:item.mass_g??defs[item.kind].mass_g}))};
  const replacement=defs[choices[index]];
  let preview;
  try { preview=previewHbomSwapJs(hbom,part.instance_id??id,replacement); }
  catch(error) { return toast(error.message,'err'); }
  stage.swap={id,index,choices,preview};
  const parts=rig.parts.map(item=>item===part?{...item,kind:choices[index],mass_g:replacement.mass_g,half_extents_m:replacement.half_extents_m}:item);
  stage.poke.model=buildReflexModel({...rig,parts},S.catalog);
  resumePoke();
}

$('pokeTools').onclick=event=>{
  const tool=event.target.closest('button')?.dataset.poke;
  if(!tool || !stage || $('pokeTools').hidden) return;
  const repeat=stage.poke?.tool===tool;
  startPoke(repeat && tool!=='hbom_ring'?null:tool);
  if(tool==='hbom_ring' && S.sel?.type==='part') previewRing(S.sel.id);
};

function pokeGesture(event) {
  const poke=stage?.poke;
  if(!poke?.tool || $('pokeTools').hidden || event.button!==0) return;
  const hit=stage.pick(cam.ray(event.clientX,event.clientY),event.clientX,event.clientY,point=>cam.project(point));
  const id=hit?.type==='part'?hit.id:S.sel?.type==='part'?S.sel.id:null;
  const part=stage.byId[id]?.part, disturbance=poke.disturbance;
  if(hit?.type==='link') poke.anchor='link:'+hit.id;
  else if(part) poke.anchor='part:'+id;
  if(poke.tool==='rail_slide' && part) {
    drag.mount={id,origin:part.mount_xyz_m,rotation:part.mount_rpy_deg??[0,0,0],rotate:event.shiftKey};
  } else if(poke.tool==='hbom_ring' && part) previewRing(id);
  else if(poke.tool==='force_drag' && (event.altKey||hit?.type==='link')) {
    disturbance.tip_link=hit?.type==='link'?hit.id:undefined;
    disturbance.tip_payload_kg=disturbance.tip_payload_kg?0:1;
  } else if(poke.tool==='force_drag') drag.force=true;
  else if(poke.tool==='fault_toggle') {
    if(event.shiftKey) disturbance.gnss_denied=!disturbance.gnss_denied;
    else {
      const slots=poke.model.actuators.map((item,index)=>{
        const offset=item.max_momentum_nms?scale(item.torque_axis,stage.span*.15):[0,0,0];
        const point=cam.project(stage.bodyWorld(add(item.pos_m??[0,0,0],offset)));
        return {index,distance:Math.hypot(point.x-event.clientX,point.y-event.clientY)};
      }).sort((left,right)=>left.distance-right.distance);
      if(!slots.length) return;
      const slot=slots[0].index;
      disturbance.actuator_fault_mask[slot]=!disturbance.actuator_fault_mask[slot];
    }
  } else return;
  drag.poke=true;
  resumePoke();
}

function advancePoke(dt) {
  const {model,disturbance,target}=stage.poke;
  if(target && stage.articulated?.system===target.system) {
    const values={...target.q};
    let moving=false;
    for(const joint of target.system.joints) {
      if(joint.type==='fixed') continue;
      const key=joint.joint_id, prior=stage.articulated.q[key], delta=values[key]-prior;
      const limit=(joint.max_velocity_rad_s||joint.max_velocity_m_s||1)*dt;
      if(Math.abs(delta)>limit) { values[key]=prior+Math.sign(delta)*limit; moving=true; }
    }
    stage.setArticulatedPose(moving?evaluateArticulatedPoseJs(target.system,values):target);
    if(moving) stage.poke.until=S.t+3;
    else delete stage.poke.target;
  }
  const next=stepReflex(model,stage.live,dt,{...disturbance,pose:stage.articulated});
  delete disturbance.impulse_nm;
  next.channels.com_xyz_m??=model.cog_xyz_m;
  stage.frames.push(next);
  if(stage.frames.length>240) stage.frames.shift();
  next.index=stage.frames.length-1;
  stage.live=next;
  S.t=next.t_s;
  tl.setRun({...stage.run,duration_s:duration()},stage.frames,stage.rig.safety_cage?.max_divergence_m,true);
}
let hoverQueued = false, lastMove = null, prevHitKey = '';
const hitKeyOf = (hit) => (hit ? hit.type + ':' + hit.id : '');
function setHover(hit) {
  const key = hitKeyOf(hit);
  if (key === prevHitKey) return; // pointer moved over the same thing (or empty space): no redraw
  prevHitKey = key;
  S.hover = hit;
  S.epoch++;
  cv.classList.toggle('hot', !!hit);
  invalidate();
}
cv.addEventListener('contextmenu', (e) => e.preventDefault());
cv.addEventListener('pointerdown', (e) => {
  drag = { x: e.clientX, y: e.clientY, sx: e.clientX, sy: e.clientY, pan: e.button === 2 || e.button === 1 || e.shiftKey, moved: false, btn: e.button };
  cv.setPointerCapture(e.pointerId);
  pokeGesture(e);
  cv.classList.add('dragging');
  invalidate();
});
cv.addEventListener('pointermove', (e) => {
  if (drag) {
    const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
    drag.x = e.clientX;
    drag.y = e.clientY;
    if (Math.hypot(e.clientX - drag.sx, e.clientY - drag.sy) > 4) drag.moved = true;
    if (!drag.moved) return;
    if(drag.poke) {
      const moveX=e.clientX-drag.sx, moveY=e.clientY-drag.sy;
      if(drag.mount) {
        const {id,origin,rotation,rotate}=drag.mount;
        stage.moveMount(id,origin,rotation,moveX,moveY,rotate,cam);
      } else if(drag.force) {
        const disturbance=stage.poke.disturbance;
        if(e.shiftKey) disturbance.impulse_nm=scale([dy,dx,0],.0001);
        else disturbance.wind_xyz_mps=scale([moveX,-moveY,0],.025);
      }
      resumePoke();
      return;
    }
    if (drag.pan) cam.pan(dx, dy);
    else if (S.mode === 'follow') { S.followYaw -= dx * 0.0062; cam.orbit(0, dy); }
    else cam.orbit(dx, dy);
    invalidate();
    return;
  }
  lastMove = e;
  if (!hoverQueued) {
    hoverQueued = true;
    requestAnimationFrame(() => {
      hoverQueued = false;
      if (!stage || !S.run || !stage.realModel || !lastMove) return;
      setHover(stage.pick(cam.ray(lastMove.clientX, lastMove.clientY), lastMove.clientX, lastMove.clientY, (p) => cam.project(p)));
    });
  }
});
cv.addEventListener('pointerleave', () => { lastMove = null; if (!drag) setHover(null); });
cv.addEventListener('pointerup', (e) => {
  if (!drag) return;
  const d = drag;
  drag = null;
  cv.classList.remove('dragging');
  try { cv.releasePointerCapture(e.pointerId); } catch { /* released */ }
  invalidate();
  if (d.poke || d.moved || d.btn !== 0 || !stage || !S.run) return;
  const hit = stage.pick(cam.ray(e.clientX, e.clientY), e.clientX, e.clientY, (p) => cam.project(p));
  if (hit?.type === 'part') selectPart(hit.id);
  else if (hit?.type === 'event') selectEvent(hit.id);
});
cv.addEventListener('pointercancel', () => { drag = null; cv.classList.remove('dragging'); invalidate(); });
cv.addEventListener('wheel', (e) => { e.preventDefault(); cam.zoom(e.deltaY * (e.deltaMode === 1 ? 16 : 1)); invalidate(); }, { passive: false });

// ---------------- loop ----------------
const pad = (t) => (t < 10 ? '0' : '') + t.toFixed(1);

function frame(now) {
  rafId = 0;
  let settled = true;
  try { settled = render(now); } finally { schedule(settled); }
}

// One frame of drawing; returns whether the camera has settled.
function render(now) {
  const dt = Math.min(0.05, Math.max(0, (now - last) / 1000));
  last = now;
  clockTime += dt;
  window.__musubiFrameCount = (window.__musubiFrameCount || 0) + 1;
  const W = innerWidth, H = innerHeight;
  const dpr = Math.min(devicePixelRatio || 1, (S.playing || drag) ? 1.35 : 1.65);
  const dur = duration();
  if (S.playing) {
    if(stage?.poke && dt>0) advancePoke(Math.min(.05,dt*S.speed));
    else S.t += dt * S.speed;
    if (S.t >= dur) { S.t = dur; setPlaying(false); }
  }
  let settled = true;
  if (stage && S.run) {
    const L = viewLayers();
    const sr = safeRect(W, H);
    const ox = ((sr.l + sr.r) / 2 - W / 2) / (W / 2), oy = -(((sr.t + sr.b) / 2 - H / 2) / (H / 2));
    const f = stage.frameAt(S.t);
    if (S.mode === 'follow') {
      cam.goal.target = add(f.real_xyz_m, [0, 0, stage.span * Math.max(stage.vs || 1, 1) * 0.25]);
      cam.set({ yaw: heading(f) + Math.PI + S.followYaw });
    } else if (S.mode === 'inspect' && stage.realModel) {
      cam.goal.target = S.focusPart ? stage.partWorld(S.focusPart) || vehicleCenter() : vehicleCenter();
    }
    cam.update(dt, { w: W, h: H, ox, oy });
    settled = cam.settled;
    R.resize(W, H, dpr);
    const fr = R.frame;
    fr.vp = cam.vp;
    fr.eye = cam.eye;
    fr.time = clockTime;
    fr.tnow = S.t;
    fr.right = cam.right;
    fr.up = cam.up;
    fr.fogColor = FOG;
    fr.fogDens = 1 / ((cam.cur.dist * 1.6 + 12) * 5);
    R.begin(BG);
    stage.update({ t: S.t, cam, layers: L, time: clockTime });
    const b = S.sceneB || stage.bounds();
    const sh = [];
    const real = stage.f.real_xyz_m;
    const rr = stage.span * stage.vs * 0.7;
    sh.push(real[0], real[1], rr, 0.62 * (1 - smoothstep(0, Math.max(rr * 16, 3), real[2])) + 0.12);
    if (L.ghost && stage.f.ghost_xyz_m) {
      const g = stage.f.ghost_xyz_m;
      sh.push(g[0], g[1], rr, 0.22 * (1 - smoothstep(0, Math.max(rr * 16, 3), g[2])) + 0.05);
    } else sh.push(0, 0, 0, 0);
    R.drawGrid({ center: [b.center[0], b.center[1]], extent: Math.max(120, b.radius * 6), fadeR: Math.max(28, b.radius * 2.4), water: stage.water, shadows: new Float32Array(sh) });
    stage.draw(L, S.sel, { inspect: S.mode === 'inspect', hover: S.hover });
    labels.update(() => buildLabels(W, H), cam, avoidRects(), dpr, W, H, { t: S.t, mode: S.mode, sel: S.sel, layers: L, epoch: S.epoch });
    setText('divNow', `${fmt(stage.divNow, 2)} m`);
    renderParts();
  }
  const nodes = stage?.spatial?.nodes || [];
  wipes(nodes,S.t,dpr);
  sound(S.playing ? stage?.f : null, stage?.divNow);
  tl.draw(S.t, S.sel?.type === 'event' ? S.sel.id : null, dpr, nodes);
  setText('tNow', pad(S.t) + 's');
  setText('tDur', pad(dur) + 's');
  if (S.run && !$('notes').hidden) setText('noteAt', noteAtText());
  document.body.dataset.camSettled = settled ? '1' : '0';
  return settled;
}

// Keep the loop alive only while something is changing; otherwise go idle.
// Runs even if a frame throws, so the idle flag never sticks at '0'.
function schedule(settled) {
  if (wakeFrames > 0) wakeFrames--;
  if (rafId) return; // something inside this frame already asked for another one
  if (S.playing || !settled || drag || wakeFrames > 0) rafId = requestAnimationFrame(frame);
  else {
    idle = true;
    document.body.dataset.renderIdle = '1';
  }
}

// ---------------- boot ----------------
async function boot() {
  try {
    const [meta, st] = await Promise.all([api.meta().catch(() => null), api.state()]);
    S.meta = meta;
    applyState(st);
  } catch {
    $('cardBody').innerHTML = api.staticDemo
      ? '<p class="headline">The demo bundle could not be loaded.</p>'
      : '<p class="headline">Waiting for the local studio server…</p>';
  }
  api.stream((st) => applyState(st), (ok) => $('badge').classList.toggle('off', !ok));
  invalidate();
}
boot();
