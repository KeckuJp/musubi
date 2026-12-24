// Scrubbable timeline: divergence sparkline, silence/guard bands, event pins,
// builder field-note ticks and the playhead, drawn on one crisp 2D canvas. The canvas rect is supplied
// by the host (no per-frame layout reads) and redraws are skipped while the
// visible state is unchanged.

import { count, clamp, dist } from './m3.js';

const SEVC = { error: '#FF5E61', warn: '#FFB342', info: '#9DB6DD' };
const GUARD = '#FF4652';
const NOTE = '#73E0FF';
const hid = (h) => (!h ? '' : h.event_id ? 'e:' + h.event_id : 'n:' + (h.note_id ?? ''));

export class Timeline {
  constructor(canvas, tip, { onScrub, onPin, onHover, onNote }) {
    this.cv = canvas;
    this.g = canvas.getContext('2d');
    this.tip = tip;
    this.onScrub = onScrub;
    this.onPin = onPin;
    this.onHover = onHover || (() => {});
    this.onNote = onNote || (() => {});
    this.data = null;
    this.hover = null;
    this.dragging = false;
    this.rect = null;
    this.epoch = 0;
    this.key = '';
    canvas.addEventListener('pointerdown', (e) => this._down(e));
    canvas.addEventListener('pointermove', (e) => this._move(e));
    canvas.addEventListener('pointerup', (e) => this._up(e));
    canvas.addEventListener('pointerleave', () => { this.tip.hidden = true; this._setHover(null); });
  }

  // Cached client rect of the canvas (left/top/width/height), refreshed by the host.
  setRect(r) { this.rect = r; }

  _setHover(pin) {
    if (pin === this.hover) return;
    this.hover = pin;
    this.onHover(pin);
  }

  setRun(run, frames, limit, hasSec = true) {
    const dur = Math.max(run.duration_s || 0, frames.at(-1)?.t_s || 0);
    const div = frames.map((f) => (hasSec && f.ghost_xyz_m ? dist(f.real_xyz_m, f.ghost_xyz_m) : 0));
    const maxDiv = div.reduce((peak,value)=>Math.max(peak,value),0);
    const bands = [];
    let open = null;
    for (const f of frames) {
      const k = f.signal_state === 'silent' ? 'silent' : f.guard_blocked ? 'guard' : null;
      if (k && (!open || open.k !== k)) { if (open) bands.push(open); open = { k, a: f.t_s, b: f.t_s }; }
      else if (k && open) open.b = f.t_s;
      else if (!k && open) { open.b = f.t_s; bands.push(open); open = null; }
    }
    if (open) bands.push(open);
    const notes = (Array.isArray(run.field_notes) ? run.field_notes : []).filter((n) => n && typeof n.t_s === 'number' && isFinite(n.t_s));
    this.data = { runId: run.run_id || '', dur, frames, div, maxDiv, limit: limit || 0, bands, events: (run.events || []).filter((e) => typeof e.t_s === 'number'), notes, hasGhost: hasSec && frames.some((f) => f.ghost_xyz_m) };
    this.epoch++;
  }

  _geom() {
    const r = this.rect || this.cv.getBoundingClientRect();
    return { W: r.width, H: r.height, x0: 10, x1: r.width - 10, left: r.left, top: r.top };
  }
  _tx(t, G) { const d = this.data; return G.x0 + (d.dur > 0 ? t / d.dur : 0) * (G.x1 - G.x0); }
  _pinAt(x, y, G) {
    if (!this.data) return null;
    let best = null, bd = 9;
    for (const e of this.data.events) {
      const px = this._tx(e.t_s, G);
      const d = Math.hypot(px - x, 11 - y);
      if (d < bd) { bd = d; best = e; }
    }
    return best;
  }
  // Field-note ticks sit just under the track, beside the second ticks.
  _noteAt(x, y, G) {
    if (!this.data || !count(this.data.notes)) return null;
    const yT = G.H - 12;
    // next to the playhead knob, only the tick tips count so the knob stays draggable
    const minY = Math.abs(x - this._tx(clamp(this.tNow || 0, 0, this.data.dur), G)) < 8 ? yT + 7 : yT + 1;
    if (y < minY || y > yT + 13) return null;
    let best = null, bd = 6;
    for (const n of this.data.notes) {
      const d = Math.abs(this._tx(clamp(n.t_s, 0, this.data.dur), G) - x);
      if (d < bd) { bd = d; best = n; }
    }
    return best;
  }
  _down(e) {
    if (!this.data) return;
    const G = this._geom();
    const x = e.clientX - G.left, y = e.clientY - G.top;
    const pin = this._pinAt(x, y, G);
    if (pin) { this.onPin(pin); return; }
    const note = this._noteAt(x, y, G);
    if (note) { this.onNote(note); return; }
    this.dragging = true;
    this.cv.setPointerCapture(e.pointerId);
    this._scrub(x, G);
  }
  _move(e) {
    if (!this.data) return;
    const G = this._geom();
    const x = e.clientX - G.left, y = e.clientY - G.top;
    if (this.dragging) { this._scrub(x, G); return; }
    const pin = this._pinAt(x, y, G) || this._noteAt(x, y, G);
    this._setHover(pin);
    this.cv.style.cursor = pin ? 'pointer' : 'ew-resize';
    if (pin) {
      this.tip.hidden = false;
      const txt = String(pin.text ?? '');
      this.tip.textContent = pin.event_id ? `${pin.t_s.toFixed(1)} s · ${pin.title || pin.kind}` : `${pin.t_s.toFixed(1)} s · field note · ${count([...txt]) > 64 ? [...txt].slice(0, 63).join('') + '…' : txt}`;
      const tw = this.tip.offsetWidth;
      const px = clamp(G.left + this._tx(clamp(pin.t_s, 0, this.data.dur), G) - tw / 2, 8, window.innerWidth - tw - 8);
      this.tip.style.transform = `translate3d(${Math.round(px)}px, ${Math.round(G.top - 34)}px, 0)`;
    } else this.tip.hidden = true;
  }
  _up(e) {
    if (this.dragging) { this.dragging = false; try { this.cv.releasePointerCapture(e.pointerId); } catch { /* released */ } }
  }
  _scrub(x, G) {
    const d = this.data;
    const t = clamp(((x - G.x0) / (G.x1 - G.x0)) * d.dur, 0, d.dur);
    this.onScrub(t);
  }

  ribbon(geometry,tracks,dpr) {
    const data=this.data, {W,H}=geometry;
    const key=[this.epoch,W,H,dpr,...tracks].join('|');
    if(this.ribbonKey!==key) {
      this.ribbonKey=key;
      const canvas=this.strip=document.createElement('canvas');
      canvas.width=Math.round(W*dpr);canvas.height=Math.round(H*dpr);
      const ctx=canvas.getContext('2d'), height=H/4;
      ctx.scale(dpr,dpr);
      const initial=data.frames.find(frame=>frame.act?.bus_v>0)?.act.bus_v;
      tracks.forEach((track,row)=>{
        const top=row*height;
        ctx.fillStyle='#19303b';ctx.fillRect(10,top,W-20,height-1);
        ctx.beginPath();
        data.frames.forEach((frame,index)=>{
          const left=this._tx(frame.t_s,geometry), width=Math.max(1,this._tx(data.frames[index+1]?.t_s??data.dur,geometry)-left);
          if(track==='divergence') {
            const angles=frame.ekf?.belief_rpy_deg??frame.ghost_rpy_deg;
            const angle=angles?Math.max(...angles.map((value,axis)=>Math.abs(Math.sin((value-(frame.real_rpy_deg?.[axis]??0))*Math.PI/360)))):0;
            const gap=frame.ekf?dist(frame.real_xyz_m,frame.ekf.belief_xyz_m):data.div[index];
            ctx.lineTo(left,top+height-1-Math.max(angle,Math.min(1,gap/Math.max(.1,data.maxDiv)))*(height-2));
          } else if(track==='vib_spectrum') {
            const levels=frame.vib?.bands_mps2??[frame.vib?.rms_mps2??0];
            levels.forEach((level,band)=>{
              ctx.fillStyle=`rgba(255,155,40,${Math.min(1,level/4)})`;
              ctx.fillRect(left,top+band*height/levels.length,width,height/levels.length);
            });
          } else if(track==='saturation' && (frame.act?.sat_pct>0 || frame.act?.ceiling_flags?.some(Boolean) || frame.act?.bus_v<initial*.85)) {
            ctx.fillStyle='#ff334e';ctx.fillRect(left,top,Math.min(2,width),height-1);
          } else if(track==='link_state' && frame.signal_state==='silent') {
            ctx.fillStyle='#020408';ctx.fillRect(left,top,width,height);
          }
        });
        ctx.strokeStyle='#93eeff';ctx.stroke();
      });
    }
    this.g.drawImage(this.strip,0,0,W,H);
  }

  draw(t, selId, dpr, nodes=[]) {
    const cv = this.cv, g = this.g;
    const r = this.rect || cv.getBoundingClientRect();
    const W = Math.max(1, r.width), H = Math.max(1, r.height);
    this.tNow = t;
    const tracks=nodes.filter(node=>node.type==='RibbonTrack').flatMap(node=>node.props.bands);
    const key = `${tracks}|${this.epoch}|${this.data?.runId ?? ''}|${Math.round(t * 1000)}|${selId ?? ''}|${hid(this.hover)}|${W}|${H}|${dpr}`;
    if (key === this.key) return false;
    this.key = key;
    if (cv.width !== Math.round(W * dpr) || cv.height !== Math.round(H * dpr)) { cv.width = Math.round(W * dpr); cv.height = Math.round(H * dpr); }
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, W, H);
    const d = this.data;
    if (!d) return;
    const G = { W, H, x0: 10, x1: W - 10 };
    const yTrack = H - 12, top = 22, spH = yTrack - top - 4;
    if(tracks.length) this.ribbon(G,tracks,dpr);
    else {
    // bands
    for (const b of d.bands) {
      const a = this._tx(b.a, G), c = Math.max(this._tx(b.b, G), a + 2);
      if (b.k === 'silent') {
        g.fillStyle = 'rgba(255,179,66,0.10)';
        g.fillRect(a, top, c - a, yTrack - top + 4);
        g.strokeStyle = 'rgba(255,179,66,0.35)';
        g.setLineDash([3, 3]);
        g.beginPath(); g.moveTo(a + 0.5, top); g.lineTo(a + 0.5, yTrack + 4); g.moveTo(c - 0.5, top); g.lineTo(c - 0.5, yTrack + 4); g.stroke();
        g.setLineDash([]);
      } else {
        g.fillStyle = 'rgba(255,70,82,0.22)';
        g.fillRect(a, top, c - a, yTrack - top + 4);
      }
    }
    // sparkline (divergence)
    if (d.hasGhost && count(d.frames) > 1) {
      const scaleMax = Math.max(d.maxDiv, d.limit * 1.25, 0.5);
      const y = (v) => yTrack - 2 - (Math.min(v, scaleMax) / scaleMax) * spH;
      const grad = g.createLinearGradient(0, top, 0, yTrack);
      grad.addColorStop(0, 'rgba(115,224,255,0.30)');
      grad.addColorStop(1, 'rgba(115,224,255,0.02)');
      g.beginPath();
      g.moveTo(this._tx(d.frames[0].t_s, G), yTrack - 2);
      d.frames.forEach((f, i) => g.lineTo(this._tx(f.t_s, G), y(d.div[i])));
      g.lineTo(this._tx(d.frames.at(-1).t_s, G), yTrack - 2);
      g.closePath();
      g.fillStyle = grad;
      g.fill();
      g.beginPath();
      d.frames.forEach((f, i) => (i ? g.lineTo : g.moveTo).call(g, this._tx(f.t_s, G), y(d.div[i])));
      g.strokeStyle = 'rgba(140,230,255,0.85)';
      g.lineWidth = 1.25;
      g.stroke();
      if (d.limit > 0 && d.limit < scaleMax) {
        g.strokeStyle = 'rgba(255,179,66,0.4)';
        g.setLineDash([2, 4]);
        g.beginPath(); g.moveTo(G.x0, y(d.limit) + 0.5); g.lineTo(G.x1, y(d.limit) + 0.5); g.stroke();
        g.setLineDash([]);
      }
    }
    }
    // track
    g.fillStyle = 'rgba(255,255,255,0.08)';
    g.fillRect(G.x0, yTrack, G.x1 - G.x0, 3);
    const px = this._tx(t, G);
    g.fillStyle = 'rgba(69,222,158,0.85)';
    g.fillRect(G.x0, yTrack, px - G.x0, 3);
    // ticks each second
    g.fillStyle = 'rgba(255,255,255,0.16)';
    const step = d.dur > 60 ? 10 : d.dur > 20 ? 5 : 1;
    for (let s = 0; s <= d.dur + 1e-6; s += step) g.fillRect(Math.round(this._tx(s, G)), yTrack + 5, 1, s % (step * 5) === 0 ? 4 : 2);
    // pins
    for (const e of d.events) {
      const x = this._tx(e.t_s, G);
      const c = e.kind === 'SAFETY_CAGE_BLOCK' ? GUARD : SEVC[e.severity] || SEVC.info;
      const sel = selId === e.event_id, hov = this.hover === e;
      g.strokeStyle = c;
      g.globalAlpha = 0.55;
      g.beginPath(); g.moveTo(x + 0.5, 16); g.lineTo(x + 0.5, yTrack); g.stroke();
      g.globalAlpha = 1;
      const s = sel || hov ? 6.5 : 5;
      g.beginPath(); g.moveTo(x, 11 - s); g.lineTo(x + s, 11); g.lineTo(x, 11 + s); g.lineTo(x - s, 11); g.closePath();
      g.fillStyle = c; g.fill();
      if (sel) { g.strokeStyle = '#fff'; g.lineWidth = 1.5; g.stroke(); g.lineWidth = 1; }
    }
    // builder field notes: cyan ticks under the track (white while hovered)
    for (const n of d.notes) {
      const x = this._tx(clamp(n.t_s, 0, d.dur), G);
      const hov = this.hover === n;
      g.strokeStyle = 'rgba(115,224,255,0.28)';
      g.beginPath(); g.moveTo(x + 0.5, top); g.lineTo(x + 0.5, yTrack); g.stroke();
      g.beginPath(); g.moveTo(x, yTrack + 4); g.lineTo(x + 3.6, yTrack + 10.5); g.lineTo(x - 3.6, yTrack + 10.5); g.closePath();
      g.fillStyle = hov ? '#FFFFFF' : NOTE; g.fill();
      if (hov) { g.strokeStyle = NOTE; g.lineWidth = 1; g.stroke(); }
    }
    // playhead
    g.fillStyle = '#F4F7FA';
    g.fillRect(Math.round(px) - 0.5, top - 4, 1.5, yTrack - top + 10);
    g.beginPath(); g.arc(px, yTrack + 1.5, 5, 0, Math.PI * 2); g.fill();
    g.fillStyle = '#0B0E13';
    g.beginPath(); g.arc(px, yTrack + 1.5, 2, 0, Math.PI * 2); g.fill();
    return true;
  }
}
