// DOM callout labels anchored to 3D points, placed with greedy collision
// avoidance against each other and against the floating UI panels. Leader
// lines are drawn on a 2D overlay canvas. Placement is skipped entirely while
// the camera, playhead time, mode, selection, layers and viewport are unchanged.

import { count } from './m3.js';

const ANG = [0, 22, -22, 45, -45, 70, -70, 100, -100, 135, -135, 180];
const NANG = count(ANG);

function overlaps(a, b, pad = 4) {
  return a.x < b.x + b.w + pad && a.x + a.w + pad > b.x && a.y < b.y + b.h + pad && a.y + a.h + pad > b.y;
}

export class Labels {
  constructor(layer, canvas) {
    this.layer = layer;
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');
    this.els = new Map();
    this.prev = new Map();
    this.placed = [];
    this.key = '';
  }

  // Cheap fingerprint of everything that can move or change a label.
  static stateKey(cam, state, dpr, W, H) {
    let vp = '';
    for (let i = 0; i < 16; i++) vp += Math.round(cam.vp[i] * 20000) + ',';
    const sel = state.sel ? state.sel.type + ':' + state.sel.id : '';
    const L = state.layers || {};
    const layers = Object.keys(L).sort().map((k) => (L[k] ? k : '')).join('.');
    return `${vp}|${Math.round((state.t || 0) * 200)}|${state.mode}|${sel}|${layers}|${state.epoch ?? ''}|${W}|${H}|${dpr}`;
  }

  // reqs: array of label requests, or a function producing them (only called when dirty).
  // state: { t, mode, sel, layers, epoch } — returns false when nothing was redrawn.
  update(reqs, cam, avoid, dpr, W, H, state = null) {
    if (state) {
      const key = Labels.stateKey(cam, state, dpr, W, H);
      if (key === this.key) return false;
      this.key = key;
    } else this.key = '';
    this._place(typeof reqs === 'function' ? reqs() : reqs, cam, avoid, dpr, W, H);
    return true;
  }

  _el(req) {
    let e = this.els.get(req.id);
    if (!e) {
      const d = document.createElement('div');
      d.className = 'lbl';
      d.dataset.id = req.id;
      const t = document.createElement('span');
      t.className = 't';
      const s = document.createElement('span');
      s.className = 's';
      d.append(t, s);
      this.layer.append(d);
      e = { d, t, s, key: '', w: 0, h: 0, onClick: null };
      d.addEventListener('pointerdown', (ev) => ev.stopPropagation());
      d.addEventListener('click', (ev) => { ev.stopPropagation(); if (e.onClick) e.onClick(); });
      this.els.set(req.id, e);
    }
    const key = req.cls + '|' + req.text + '|' + (req.sub || '');
    if (key !== e.key) {
      e.key = key;
      e.d.className = 'lbl ' + (req.cls || '');
      e.t.textContent = req.text;
      e.s.textContent = req.sub || '';
      e.s.hidden = !req.sub;
      e.w = 0;
    }
    e.onClick = req.onClick || null;
    e.d.classList.toggle('clickable', !!req.onClick);
    if (!e.w) {
      e.d.style.transform = 'translate3d(-9999px,0,0)';
      e.d.hidden = false;
      e.w = e.d.offsetWidth;
      e.h = e.d.offsetHeight;
    }
    return e;
  }

  _place(reqs, cam, avoid, dpr, W, H) {
    if (!reqs.length && this.els.size) {
      for (const entry of this.els.values()) entry.d.remove();
      this.els.clear();
    }
    const cv = this.canvas;
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) {
      cv.width = Math.round(W * dpr);
      cv.height = Math.round(H * dpr);
    }
    const g = this.ctx;
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    if (document.body.classList.contains('calm-stage') && cam.right && cam.up) {
      g.save();
      g.lineWidth = 2.5;
      g.lineCap = 'round';
      ['#ff6868','#63da93','#5daaff'].forEach((color,axis) => {
        g.strokeStyle = color;
        g.beginPath();
        g.moveTo(42,H-80);
        g.lineTo(42+cam.right[axis]*25,H-80-cam.up[axis]*25);
        g.stroke();
      });
      g.restore();
    }
    const used = new Set();
    const placed = [];
    const margin = 8;
    const order = reqs
      .map((r) => ({ r, s: cam.project(r.p) }))
      .filter(({ s }) => s.vis && s.x > -40 && s.x < W + 40 && s.y > -40 && s.y < H + 40)
      .sort((a, b) => b.r.pri - a.r.pri);
    // anchors of higher-priority labels act as small obstacles too
    for (const { r, s } of order) {
      const e = this._el(r);
      const w = e.w, h = e.h;
      const base = r.dir ? Math.atan2(r.dir[1], r.dir[0]) : -Math.PI / 4;
      const r0 = r.r0 ?? 26;
      let choice = null;
      const tryAt = (ai, ri) => {
        const a = base + (ANG[ai] * Math.PI) / 180;
        const rad = r0 + ri * 24;
        const ex = s.x + Math.cos(a) * rad, ey = s.y + Math.sin(a) * rad;
        const rect = { x: Math.cos(a) >= 0 ? ex : ex - w, y: ey - h / 2, w, h };
        if (rad === 0) { rect.x = ex - w / 2; }
        if (rect.x < margin || rect.y < margin || rect.x + w > W - margin || rect.y + h > H - margin) return null;
        for (const p of placed) if (overlaps(rect, p)) return null;
        for (const p of avoid) if (overlaps(rect, p, 6)) return null;
        return { rect, ex, ey, ai, ri };
      };
      const pv = this.prev.get(r.id);
      if (pv) choice = tryAt(pv.ai, pv.ri);
      if (!choice) {
        outer: for (let ri = 0; ri < (r.r0 === 0 ? 1 : 3); ri++) {
          for (let ai = 0; ai < (r.r0 === 0 ? 1 : NANG); ai++) {
            choice = tryAt(ai, ri);
            if (choice) break outer;
          }
        }
      }
      if (!choice) { e.d.hidden = true; this.prev.delete(r.id); continue; }
      used.add(r.id);
      this.prev.set(r.id, { ai: choice.ai, ri: choice.ri });
      placed.push(choice.rect);
      e.d.hidden = false;
      e.d.style.transform = `translate3d(${Math.round(choice.rect.x)}px, ${Math.round(choice.rect.y)}px, 0)`;
      if (r0 > 0) {
        const col = r.leader || 'rgba(220,228,238,0.55)';
        g.strokeStyle = col;
        g.lineWidth = 1;
        g.beginPath();
        g.moveTo(s.x, s.y);
        const kx = Math.cos(base + (ANG[choice.ai] * Math.PI) / 180) >= 0 ? choice.rect.x : choice.rect.x + w;
        g.lineTo(kx, choice.rect.y + h / 2);
        g.stroke();
        g.fillStyle = col;
        g.beginPath();
        g.arc(s.x, s.y, 2.2, 0, Math.PI * 2);
        g.fill();
      }
    }
    for (const [id, e] of this.els) if (!used.has(id)) e.d.hidden = true;
    this.placed = placed;
  }

  clear() {
    for (const [, e] of this.els) e.d.remove();
    this.els.clear();
    this.prev.clear();
    this.key = '';
  }
}
