// Damped orbit camera with three framing modes (inspect / follow / world).

import { clamp, add, sub, scale, cross, unit, dist, lookAt, perspective, mul, invert, xformPoint } from './m3.js';

const TAU = Math.PI * 2;

export class OrbitCamera {
  constructor() {
    this.fov = 34 * Math.PI / 180;
    this.cur = { target: [0, 0, 0], dist: 40, yaw: -2.2, pitch: 0.5 };
    this.goal = { target: [0, 0, 0], dist: 40, yaw: -2.2, pitch: 0.5 };
    this.offset = [0, 0, 0];
    this.eye = [0, 0, 0];
    this.vp = new Float32Array(16);
    this.inv = new Float32Array(16);
    this.viewW = 1;
    this.viewH = 1;
    this.settled = false;
    this.k = 5.5;
  }

  set(goal, snap = false) {
    Object.assign(this.goal, goal);
    if (goal.yaw !== undefined) {
      // keep the shortest turn
      let d = this.goal.yaw - this.cur.yaw;
      d = ((d + Math.PI) % TAU + TAU) % TAU - Math.PI;
      this.goal.yaw = this.cur.yaw + d;
    }
    if (snap) this.cur = { target: [...this.goal.target], dist: this.goal.dist, yaw: this.goal.yaw, pitch: this.goal.pitch };
  }

  orbit(dx, dy) {
    this.goal.yaw -= dx * 0.0062;
    this.goal.pitch = clamp(this.goal.pitch + dy * 0.0052, -0.12, 1.48);
  }

  zoom(delta) {
    this.goal.dist = clamp(this.goal.dist * Math.exp(delta * 0.0011), 0.35, 900);
  }

  pan(dx, dy) {
    const f = this._dir(this.cur);
    const right = unit(cross(f, [0, 0, 1]));
    const up = cross(right, f);
    const k = (this.cur.dist * 2 * Math.tan(this.fov / 2)) / Math.max(this.viewH, 1);
    const d = add(scale(right, -dx * k), scale(up, dy * k));
    this.offset = add(this.offset, d);
  }

  _dir(s) {
    // forward vector from eye toward target
    return [-Math.cos(s.pitch) * Math.cos(s.yaw), -Math.cos(s.pitch) * Math.sin(s.yaw), -Math.sin(s.pitch)];
  }

  update(dt, view) {
    const a = 1 - Math.exp(-dt * this.k);
    const c = this.cur, g = this.goal;
    const gt = add(g.target, this.offset);
    c.target = add(c.target, scale(sub(gt, c.target), a));
    c.dist += (g.dist - c.dist) * a;
    c.yaw += (g.yaw - c.yaw) * a;
    c.pitch += (g.pitch - c.pitch) * a;
    const err = dist(c.target, gt) / Math.max(c.dist, 0.1) + Math.abs(g.dist - c.dist) / Math.max(c.dist, 0.1) + Math.abs(g.yaw - c.yaw) + Math.abs(g.pitch - c.pitch);
    this.settled = err < 0.004;
    const f = this._dir(c);
    this.eye = sub(c.target, scale(f, c.dist));
    this.viewW = view.w;
    this.viewH = view.h;
    const near = Math.max(0.01, c.dist * 0.02);
    const far = c.dist * 60 + 400;
    const P = perspective(this.fov, view.w / view.h, near, far, view.ox, view.oy);
    const V = lookAt(this.eye, c.target, [0, 0, 1]);
    this.vp = mul(P, V);
    this.inv = invert(this.vp);
    this.right = unit(cross(f, [0, 0, 1]));
    this.up = cross(this.right, f);
    this.forward = f;
  }

  // world -> CSS pixel coords
  project(p) {
    const m = this.vp;
    const x = m[0] * p[0] + m[4] * p[1] + m[8] * p[2] + m[12];
    const y = m[1] * p[0] + m[5] * p[1] + m[9] * p[2] + m[13];
    const w = m[3] * p[0] + m[7] * p[1] + m[11] * p[2] + m[15];
    if (w <= 1e-5) return { x: 0, y: 0, vis: false };
    return { x: (x / w * 0.5 + 0.5) * this.viewW, y: (1 - (y / w * 0.5 + 0.5)) * this.viewH, vis: true, w };
  }

  ray(sx, sy) {
    const nx = (sx / this.viewW) * 2 - 1, ny = 1 - (sy / this.viewH) * 2;
    const a = xformPoint(this.inv, [nx, ny, -1]);
    const b = xformPoint(this.inv, [nx, ny, 1]);
    return { o: a, d: unit(sub(b, a)) };
  }
}
