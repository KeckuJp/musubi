// Thin client for the local studio API (same origin only).
//
// A static export (scripts/export_studio_demo.py) marks index.html with
// <meta name="musubi-static-demo" content="demo-bundle.json">. The same UI then reads
// the bundled runs from that file, precomputed by the real Studio store, and analyses
// anything the visitor drops (.params / .param backups, flight logs, presets) with
// client_reconstruct.js in this page's memory: no server, no stream, no upload.

import * as client from './client_reconstruct.js';
import { buildReflexModel } from './reflex_kernel.js';

const ROOT = '/api/v1/';
const STATIC_SRC = document.querySelector('meta[name="musubi-static-demo"]')?.getAttribute('content') || '';
export const STATIC_DEMO_NOTICE = 'Static browser demo: bundled runs are synthetic; dropped .params / .param backups and flight logs are analysed 100% locally in browser memory with no upload (egress=0).';

async function req(path, opts = {}) {
  const r = await fetch(ROOT + path, { cache: 'no-store', ...opts });
  const text = await r.text();
  let body = null;
  try { body = text ? JSON.parse(text) : null; } catch { body = null; }
  if (!r.ok) {
    const msg = (body && (body.error || body.message)) || `Request failed (${r.status})`;
    throw new Error(msg);
  }
  return body;
}

const json = (obj) => ({ method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(obj) });

const serverApi = {
  staticDemo: false,
  simExport: runId => req('sim-export' + (runId ? '?run_id='+encodeURIComponent(runId) : '')),
  simPresent: options => req('sim-present', json(options)),
  meta: () => req('meta'),
  state: () => req('state'),
  select: (runId, compareId) => req('runs/select', json(compareId === undefined ? { run_id: runId } : { run_id: runId, compare_run_id: compareId })),
  sample: (id) => req('log-sample', json({ id })),
  drop: (file) => req('log-drop', { method: 'POST', headers: { 'Content-Type': 'application/octet-stream', 'X-Filename': file.name.replace(/[^\x20-\x7e]/g, '_') }, body: file }),
  brief: (q) => req('agent-brief?' + new URLSearchParams(Object.entries(q).filter(([, v]) => v)).toString()),
  // Closed loop: FC / URDF config export, builder field notes, FC parameter audit.
  rigExport: (target, runId) => req(`rig-export?target=${encodeURIComponent(target)}${runId ? '&run_id=' + encodeURIComponent(runId) : ''}`),
  addNote: (runId, text, t_s, partId) => req('runs/note', json({ run_id: runId, text, t_s, part_id: partId || null })),
  paramAudit: (paramText, runId) => req('param-audit', json({ param_text: paramText, ...(runId ? { run_id: runId } : {}) })),
  // Zero-authoring import: rebuild a 3D rig from a .params / .param backup as the next revision.
  rigReconstruct: (paramText, filename) => req('rig-reconstruct', json({ param_text: paramText, filename: filename || 'fc.params' })),
  stream(onState, onStatus) {
    let es = null;
    try {
      es = new EventSource(ROOT + 'stream');
    } catch {
      onStatus(false);
      return null;
    }
    es.addEventListener('state', (e) => {
      try { onState(JSON.parse(e.data)); } catch { /* ignore malformed frame */ }
    });
    es.addEventListener('open', () => onStatus(true));
    es.addEventListener('error', () => onStatus(false));
    return es;
  },
};

// Bundled runs come from the precomputed bundle; everything the visitor adds (reconstructions,
// audits, decoded logs, field notes) is computed by client_reconstruct.js and kept in this tab.
// After the one bundle request nothing is fetched, streamed or sent anywhere.
function staticApi(src) {
  let bundle = null;
  let view = null;
  // runs: this tab's runs by id; current: the last composed rig's run (the server's rig.json);
  // floats: per rebuilt rig, which cage limits came from parameters (printed as floats on export).
  const local = { runs: new Map(), current: null, floats: new Map() };
  const load = () => {
    bundle ||= fetch(src, { cache: 'no-cache', credentials: 'same-origin' }).then(async (r) => {
      if (!r.ok) throw new Error(`Demo bundle unavailable (${r.status})`);
      const b = await r.json();
      const s = b.state;
      view = { runs: s.runs, active: s.active_run_id, compare: s.compare_run_id, revision: s.revision };
      local.current = s.active_run;
      return b;
    });
    return bundle;
  };
  const sampleOf = (b, runId) => Object.values(b.sample_runs || {}).find((x) => x.entry.run_id === runId) || null;
  const runOf = (b, runId) => local.runs.get(runId) || b.runs?.[runId] || sampleOf(b, runId)?.run || null;
  const catalogOf = (b) => b.state.asset_catalog;
  const listed = (runId) => view.runs.some((r) => r.run_id === runId);
  const compareOf = (b, runId) => {
    const run = runId ? runOf(b, runId) : null;
    if (!run) return null;
    return { run_id: runId, title: run.title, frames: run.frames.map((f) => ({ t_s: f.t_s, real_xyz_m: f.real_xyz_m, real_rpy_deg: f.real_rpy_deg })) };
  };
  const compose = (b) => {
    const s = b.state;
    const initial = view.active === s.active_run_id && view.compare === s.compare_run_id && !local.runs.has(view.active);
    return structuredClone({
      ...s, revision: view.revision, runs: view.runs, active_run_id: view.active, compare_run_id: view.compare,
      active_run: initial ? s.active_run : runOf(b, view.active),
      compare_run: initial ? s.compare_run : compareOf(b, view.compare),
    });
  };
  // Every rig id this tab knows, so a rebuilt rig never reuses one.
  const knownRig = (b) => (rigId) => view.runs.some((r) => r.rig_id === rigId || runOf(b, r.run_id)?.rig?.rig_id === rigId);
  // The parent revision of a rig and the newest run that carried it (studio_store._get / _parent_rig).
  const lineage = (b, rig) => {
    const parent = rig?.parent_rig_id;
    if (!parent) return { parentRig: null, before: null };
    for (const entry of view.runs) {
      const run = runOf(b, entry.run_id);
      if (run?.rig?.rig_id === parent) return { parentRig: run.rig, before: run };
    }
    return { parentRig: null, before: null };
  };
  const record = (b, run, { composed = false } = {}) => {
    local.runs.set(run.run_id, run);
    if (composed) local.current = run;
    if (run.reconstruction?.cage_source) local.floats.set(run.rig.rig_id, run.reconstruction.cage_source);
    view = { runs: [client.runEntry(run), ...view.runs.filter((r) => r.run_id !== run.run_id)], active: run.run_id, compare: null, revision: view.revision + 1 };
    return compose(b);
  };
  const reconstruct = (b, paramText, filename) => {
    const out = client.reconstructRigClient(paramText, filename || 'fc.params', catalogOf(b), local.current, { knownRig: knownRig(b) });
    return { ...record(b, out.run, { composed: true }), reconstruction: out.reconstruction };
  };
  const audit = (b, paramText, runId) => {
    const run = runOf(b, runId || view.active);
    if (!run || !listed(run.run_id)) throw new Error('unknown run_id');
    const out = client.auditRunClient(paramText, run, catalogOf(b), lineage(b, run.rig));
    return { ...record(b, out.run), ...out.result };
  };
  // A bundled brief with the tab's field notes spliced in where the Studio prints them.
  const withNotes = (found, run) => {
    const notes = run.field_notes || [];
    if (!notes.length) return found;
    const rows = ['## Builder field notes', ...notes.map((n) => `- ${client.pyFixed(n.t_s, 3)} s · ${n.part_id || 'rig'} · ${n.author} · ${n.text}`)];
    return { ...found, markdown: found.markdown.replace('\n\n## Mounted parts', '\n\n' + rows.join('\n\n') + '\n\n## Mounted parts') };
  };
  return {
    staticDemo: true,
    async simExport(runId) {
      const bundle = await load(), catalog = catalogOf(bundle), rig = runOf(bundle,runId || view.active)?.rig;
      if (!rig) throw Error('Unknown run');
      const model = buildReflexModel(rig,catalog);
      return client.simExportClient(rig,catalog,model);
    },
    async simPresent(options) {
      const bundle = await load(), catalog = catalogOf(bundle);
      if (options.rig_json != null && options.run_id != null) throw Error('Choose one rig source');
      const raw = typeof options.rig_json === 'string' ? JSON.parse(options.rig_json) : options.rig_json;
      const rig = raw ? client.normalizeRig(raw,catalog) : runOf(bundle,options.run_id || view.active)?.rig;
      if (!rig) throw Error('Unknown rig');
      const run = client.simPresentClient(options,rig,catalog,buildReflexModel(rig,catalog));
      const save = options.save_in_studio ?? true;
      if (typeof save !== 'boolean') throw Error('Invalid save flag');
      if (save) record(bundle,run);
      return {run_id:save ? run.run_id : null,saved_in_studio:save,physics_audit:run.physics_audit,flip_audit:run.flip_audit,verdict:run.verdict,spatial_scene:run.spatial_scene,advisory_notch_proposal:run.advisory_notch_proposal};
    },
    meta: async () => structuredClone((await load()).meta),
    state: async () => compose(await load()),
    async select(runId, compareId) {
      const b = await load();
      if (!runOf(b, runId) || !listed(runId)) throw new Error('unknown run_id');
      const compare = compareId ?? null;
      if (compare !== null && !runOf(b, compare)) throw new Error('unknown run_id');
      view = { ...view, active: runId, compare, revision: view.revision + 1 };
      return compose(b);
    },
    async sample(id) {
      const b = await load();
      const x = b.sample_runs?.[id];
      if (!x) throw new Error('unknown sample log');
      view = { runs: [x.entry, ...view.runs.filter((r) => r.run_id !== x.entry.run_id)], active: x.entry.run_id, compare: null, revision: view.revision + 1 };
      return compose(b);
    },
    async brief(q) {
      const b = await load();
      const run = runOf(b, q.run_id);
      const key = q.event_id ? 'event:' + q.event_id : q.part_id ? 'part:' + q.part_id : '';
      const found = b.briefs?.[q.run_id]?.[key];
      if (found) return structuredClone(run ? withNotes(found, run) : found);
      if (!run || !local.runs.has(q.run_id)) throw new Error('Brief unavailable in the static demo');
      return client.brief(run, { partId: q.part_id || null, eventId: q.event_id || null, cageFloats: local.floats.get(run.rig.rig_id) || null });
    },
    async rigExport(target, runId) {
      const b = await load();
      const id = runId || view.active;
      const found = b.rig_exports?.[id]?.[target];
      if (found) {
        if (found.error) throw new Error(found.error);
        return structuredClone(found);
      }
      const run = local.runs.get(id);
      if (!run) throw new Error('unknown export target');
      const prevRig = String(target).endsWith('_patch') ? lineage(b, run.rig).parentRig : null;
      return client.exportRigConfig(run.rig, target, catalogOf(b), { prevRig, floats: local.floats.get(run.rig.rig_id) || null });
    },
    // Parameter backups rebuild the bundled / capture rigs and are audited against a builder's own rig;
    // logs are decoded here (embedded parameters rebuild the rig and carry its trajectory).
    async drop(file) {
      const b = await load();
      const name = String(file?.name || '');
      if (/\.(param|params)$/i.test(name)) {
        if (file.size > 1024 * 1024) throw new Error('parameter file exceeds 1 MiB');
        const text = await file.text();
        const active = runOf(b, view.active);
        return ['studio', 'log'].includes(active?.rig?.authored_by) ? reconstruct(b, text, name) : audit(b, text, view.active);
      }
      const out = client.logRunClient(await file.arrayBuffer(), name || 'capture.log', catalogOf(b), local.current, { knownRig: knownRig(b) });
      return record(b, out.run, { composed: !!out.reconstruction });
    },
    async addNote(runId, text, t_s, partId) {
      const b = await load();
      const run = runOf(b, runId);
      if (!run || !listed(runId)) throw new Error('unknown run_id');
      if (typeof text !== 'string' || !text.trim() || text.length > 1024) throw new Error('invalid builder note');
      if (typeof t_s !== 'number' || !Number.isFinite(t_s) || t_s < 0) throw new Error('invalid builder note');
      if (partId != null && !run.rig.parts.some((p) => p.part_id === partId)) throw new Error('unknown note part');
      const copy = local.runs.get(runId) || structuredClone(run);
      copy.field_notes = [...(copy.field_notes || []), {
        note_id: `note-${(copy.field_notes || []).length + 1}`, t_s, part_id: partId ?? null, text, author: 'builder', created_at_ms: Date.now(),
      }];
      local.runs.set(runId, copy);
      view = { ...view, revision: view.revision + 1 };
      return compose(b);
    },
    paramAudit: async (paramText, runId) => audit(await load(), paramText, runId),
    rigReconstruct: async (paramText, filename) => reconstruct(await load(), paramText, filename),
    stream(onState, onStatus) {
      onStatus(true); // nothing to stream: the bundle and this tab's own runs are the whole session
      return null;
    },
  };
}

export const api = STATIC_SRC ? staticApi(STATIC_SRC) : serverApi;
