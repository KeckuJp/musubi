// Thin client for the local studio API (same origin only).
//
// A static export (scripts/export_studio_demo.py) marks index.html with
// <meta name="musubi-static-demo" content="demo-bundle.json">. The same UI then reads
// every answer from that bundle, precomputed by the real Studio store, and talks to
// no server at all: no stream, no uploads, nothing leaves the page.

const ROOT = '/api/v1/';
const STATIC_SRC = document.querySelector('meta[name="musubi-static-demo"]')?.getAttribute('content') || '';
export const STATIC_DEMO_NOTICE = 'Static browser demo (synthetic runs). Run locally with musubi_bench.cli to drop logs or connect MCP.';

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

// Answers from the precomputed bundle. Run selection and sample loading are replayed
// client-side over the store's own outputs; nothing here recomputes a verdict.
function staticApi(src) {
  let bundle = null;
  let view = null;
  const load = () => {
    bundle ||= fetch(src, { cache: 'no-cache', credentials: 'same-origin' }).then(async (r) => {
      if (!r.ok) throw new Error(`Demo bundle unavailable (${r.status})`);
      const b = await r.json();
      const s = b.state;
      view = { runs: s.runs, active: s.active_run_id, compare: s.compare_run_id, revision: s.revision };
      return b;
    });
    return bundle;
  };
  const sampleOf = (b, runId) => Object.values(b.sample_runs || {}).find((x) => x.entry.run_id === runId) || null;
  const runOf = (b, runId) => b.runs?.[runId] || sampleOf(b, runId)?.run || null;
  const compareOf = (b, runId) => {
    const run = runId ? runOf(b, runId) : null;
    if (!run) return null;
    return { run_id: runId, title: run.title, frames: run.frames.map((f) => ({ t_s: f.t_s, real_xyz_m: f.real_xyz_m, real_rpy_deg: f.real_rpy_deg })) };
  };
  const compose = (b) => {
    const s = b.state;
    const initial = view.active === s.active_run_id && view.compare === s.compare_run_id;
    return structuredClone({
      ...s, revision: view.revision, runs: view.runs, active_run_id: view.active, compare_run_id: view.compare,
      active_run: initial ? s.active_run : runOf(b, view.active),
      compare_run: initial ? s.compare_run : compareOf(b, view.compare),
    });
  };
  const refuse = async () => { throw new Error(STATIC_DEMO_NOTICE); };
  return {
    staticDemo: true,
    meta: async () => structuredClone((await load()).meta),
    state: async () => compose(await load()),
    async select(runId, compareId) {
      const b = await load();
      if (!runOf(b, runId) || !view.runs.some((r) => r.run_id === runId)) throw new Error('unknown run_id');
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
      const key = q.event_id ? 'event:' + q.event_id : q.part_id ? 'part:' + q.part_id : '';
      const found = b.briefs?.[q.run_id]?.[key];
      if (!found) throw new Error('Brief unavailable in the static demo');
      return structuredClone(found);
    },
    async rigExport(target, runId) {
      const b = await load();
      const found = b.rig_exports?.[runId || view.active]?.[target];
      if (!found) throw new Error('unknown export target');
      if (found.error) throw new Error(found.error);
      return structuredClone(found);
    },
    drop: refuse,
    addNote: refuse,
    paramAudit: refuse,
    rigReconstruct: refuse,
    stream(onState, onStatus) {
      onStatus(true); // nothing to stream: the bundle is the whole session
      return null;
    },
  };
}

export const api = STATIC_SRC ? staticApi(STATIC_SRC) : serverApi;
