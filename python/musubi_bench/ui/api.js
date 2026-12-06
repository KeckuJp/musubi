// Thin client for the local studio API (same origin only).

const ROOT = '/api/v1/';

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

export const api = {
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
