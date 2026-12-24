// Per-run 3D scene: vehicle (reference + compared stream), parts, wiring,
// sensor volumes, rotor keep-out shells, centre of gravity vs thrust centre,
// trajectories, divergence ladder, safety cage, guard beacons and event pins. Chassis and part geometry come
// from the asset catalog when the server provides it. UxV review overlays (Agent DRC cones,
// compass magnetic keep-out, Rev N -> Rev N+1 ghost diff) are static per run.

import {
  count, clamp, mix, smoothstep, add, sub, scale, norm, dist, unit, cross, lerp3, dot,
  ident, mul, translation, scaling, rotZ, rotX, rotY, rpyMatrix, poseMatrix, xformPoint, xformDir, mixAngle, DEG,
} from './m3.js';
import { LineBatch, FillBatch, SpriteBatch } from './gl.js';
import { compileAutoDirectorScene } from './spatial_ui.js';
import { stoppingCone, verifyPropsOffMirror } from './director.js';
import { drawSpatial, shadowSectors } from './spatial_draw.js';
import { buildReflexModel, articulatedReaction } from './reflex_kernel.js';
import { evaluateArticulatedPoseJs } from './client_reconstruct.js';
import {
  Geo, buildChassis, buildPart, buildSensor, sensorSpec, buildMounts, buildProp, buildDisc, buildDiscFill, buildKeepout, rotorStrike, attachPoint, Z2X,
  buildConeVolume, buildMeasure, buildArrow,
} from './geo.js';

// clip-space depth bias so ground-level tracks never sink into the grid / water plane
const ZB = 0.0008;

export const COL = {
  ok: [0.27, 0.87, 0.62],
  warn: [1.0, 0.7, 0.26],
  error: [1.0, 0.37, 0.38],
  silent: [0.56, 0.61, 0.68],
  info: [0.62, 0.74, 0.92],
  real: [0.27, 0.9, 0.62],
  ghost: [0.45, 0.88, 1.0],
  guard: [1.0, 0.26, 0.32],
  baseline: [0.72, 0.86, 0.8],
  cage: [0.72, 0.78, 0.86],
  sensor: [0.78, 0.86, 0.96],
  thermal: [1.0, 0.7, 0.42],
  edge: [0.86, 0.9, 0.96],
  revGhost: [1.0, 0.76, 0.36],
};
// Agent DRC status -> overlay colour.
const DRC_COL = { pass: COL.sensor, warn: COL.warn, fail: COL.error, pending: COL.silent };
// Domain for servers that predate the asset catalog.
const LEGACY_DOMAIN = { usv: 'surface', ugv: 'ground', rov: 'subsurface' };
const A = (c, a) => [c[0], c[1], c[2], a];
const SEV = { error: 0, warn: 1, info: 2 };

export function statusAt(part, frame) {
  return frame?.part_statuses?.[part.part_id] || part.status || 'ok';
}

function edgesToLines(edges, rgba, w) {
  const L = new LineBatch();
  for (const [a, b] of edges) L.seg(a, b, rgba, rgba, w);
  return L;
}

function frameIndex(frames, t) {
  let lo = 0, hi = count(frames) - 1;
  if (hi < 0) return -1;
  if (t <= frames[0].t_s) return 0;
  if (t >= frames[hi].t_s) return hi;
  while (hi - lo > 1) {
    const m = (lo + hi) >> 1;
    if (frames[m].t_s <= t) lo = m; else hi = m;
  }
  return lo;
}

export class Stage {
  constructor(R) {
    this.R = R;
    this.run = null;
    this.spatialLines = R.linesHandle();
    this.spatialFaces = R.fillHandle();
    this.h = {};
    this.dyn = { lines: R.linesHandle(), lines2: R.linesHandle(), sprites: R.spritesHandle(), fills: R.fillHandle() };
    const sph = new Geo().sphere(1, [1, 1, 1], [0.2, 0], 14);
    this.sphere = R.meshFrom(sph);
    const dia = new Geo().loft(() => [[1, 0], [0, 1], [-1, 0], [0, -1]], [{ z: -1.4, s: 0 }, { z: 0, s: 1 }, { z: 1.4, s: 0 }], [1, 1, 1], [0.5, 0.2], { caps: false, sharp: true });
    this.diamond = R.meshFrom(dia);
    this.diamondEdges = R.upload(R.linesHandle(), edgesToLines(dia.edges, [1, 1, 1, 0.9], 1));
    const ring = new LineBatch();
    const pts = [];
    for (let i = 0; i <= 64; i++) pts.push([Math.cos((i / 64) * Math.PI * 2), Math.sin((i / 64) * Math.PI * 2), 0]);
    ring.poly(pts, [1, 1, 1, 1], 1.4);
    this.unitRing = R.upload(R.linesHandle(), ring);
    this.state = {};
    this.fovCones = [];
    this.keepouts = [];
    this.revDiffs = [];
  }

  // ---------------- build ----------------
  setRun(run, compare, catalog = null) {
    this.articulated = this.live = this.swap = this.lastJoints = this.poke = null;
    this.run = run;
    this.previewScene = this.previewSource = this.previewTicket = null;
    this.rotorTime = null;
    this.catalog = catalog && typeof catalog === 'object' ? catalog : null;
    this.frames = (run.frames || []).filter((f) => Array.isArray(f.real_xyz_m));
    if (!count(this.frames)) this.frames = [{ t_s: 0, real_xyz_m: [0, 0, 0.5], real_rpy_deg: [0, 0, 0], signal_state: 'ok', part_statuses: {} }];
    // A single-observation run never draws a second (compared) track or vehicle.
    this.hasSec = run.comparison?.has_secondary !== false && this.frames.some((f) => Array.isArray(f.ghost_xyz_m));
    this.hasGhost = this.hasSec;
    this.duration = Math.max(run.duration_s || 0, this.frames.at(-1).t_s || 0);
    this.rig = run.rig || { chassis: 'generic', chassis_span_m: 0.6, parts: [] };
    this.parts = (this.rig.parts || []).filter((p) => p && p.part_id);
    this.span = this.rig.chassis_span_m > 0 ? this.rig.chassis_span_m : 0.6;
    this.events = (run.events || []).filter((e) => e && typeof e.t_s === 'number');
    this.cage = this.rig.safety_cage && this.rig.safety_cage.enabled && this.rig.safety_cage.bounds_m ? this.rig.safety_cage : null;
    this._buildVehicle();
    this.gauges=this.rotors;
    this.gaugeUnavailable=false;
    if(this.chassisDef && this.domain!=='air' && this.frames.some(frame=>frame.act?.u_norm)) {
      try {
        this.gauges=buildReflexModel(this.rig,this.catalog).actuators.map(item=>({
          pos:item.pos_m, direction:item.max_thrust_n?item.thrust_axis:item.torque_axis, r:this.span*.1,
        }));
      } catch { this.gauges=[]; this.gaugeUnavailable=true; }
    }
    this._buildCog();
    this._buildTracks();
    this.setCompare(compare);
    this._buildCage();
    this._buildEvents();
    this.wireKey = '';
  }

  _buildVehicle() {
    const R = this.R, cat = this.catalog;
    const cdef = cat?.chassis_defs?.[this.rig.chassis] || null;
    this.chassisDef = cdef;
    this.domain = cdef?.domain || LEGACY_DOMAIN[this.rig.chassis] || 'air';
    this.water = this.domain === 'surface' || this.domain === 'subsurface';
    const ch = buildChassis(this.rig.chassis, this.span, cdef);
    this.chassis = ch;
    this.h.chassis = R.meshFrom(ch.geo);
    this.h.edges = R.upload(R.linesHandle(), edgesToLines(ch.geo.edges, A(COL.edge, 0.2), 0.9));
    this.h.ghostEdges = R.upload(R.linesHandle(), edgesToLines(ch.geo.edges, A(COL.ghost, 0.75), 1.1));
    const halves = {};
    const kinds = {};
    this.kinds = kinds;
    this.partObjs = this.parts.map((p) => {
      const pdef = cat?.part_defs?.[p.kind] || null;
      if (!kinds[p.kind]) {
        const b = buildPart(p.kind, pdef);
        kinds[p.kind] = { ...b, mesh: R.meshFrom(b.geo), edges: R.upload(R.linesHandle(), edgesToLines(b.geo.edges, A(COL.edge, 0.32), 0.8)) };
      }
      const k = kinds[p.kind];
      halves[p.part_id] = k.half;
      const local = mul(translation(...(p.mount_xyz_m || [0, 0, 0])), rpyMatrix(p.mount_rpy_deg || [0, 0, 0]));
      const o = { part: p, k, local, sensor: null, imu: null, def: pdef };
      const spec = sensorSpec(p, pdef);
      if (spec && spec.kind !== 'axes') {
        const s = buildSensor(p, p.kind === 'thermal_gimbal' ? COL.thermal : COL.sensor, spec, k.half);
        if (s) o.sensor = { ...s, fillH: R.upload(R.fillHandle(), s.fill), linesH: R.upload(R.linesHandle(), s.lines), sweepH: s.sweep ? R.upload(R.fillHandle(), s.sweep) : null, ringH: s.ring ? R.upload(R.linesHandle(), s.ring) : null };
      }
      if (spec?.kind === 'axes') o.imu = this._buildImu(p);
      return o;
    });
    this.h.mounts = R.meshFrom(buildMounts(this.parts, ch.supports, halves));
    this.halves = halves;
    this.byId = Object.fromEntries(this.partObjs.map((o) => [o.part.part_id, o]));
    this._buildRotors(ch);
  }

  // Rotor discs + keep-out shells. A rotor is flagged when a part body or its
  // mast cuts the disc (same rule as the server checker), or when the run
  // reports ROTOR_INTERFERENCE for a part near it.
  _buildRotors(ch) {
    const R = this.R;
    const hits = new Map();
    this.partStrike = {};
    const flag = (i, id, how) => {
      if (!hits.has(i)) hits.set(i, []);
      hits.get(i).push({ id, how });
      if (!(id in this.partStrike)) this.partStrike[id] = i;
    };
    for (const o of this.partObjs) {
      const pos = o.part.mount_xyz_m || [0, 0, 0];
      const at = attachPoint(pos, ch.supports)?.point || null;
      ch.rotors.forEach((r, i) => { const how = rotorStrike(pos, o.k.phys, at, r); if (how) flag(i, o.part.part_id, how); });
    }
    for (const ev of this.events) {
      if (ev.kind !== 'ROTOR_INTERFERENCE' || !ev.part_id || ev.part_id in this.partStrike || !count(ch.rotors)) continue;
      const pos = this.byId[ev.part_id]?.part.mount_xyz_m;
      if (!pos) continue;
      let best = 0, bd = Infinity;
      ch.rotors.forEach((r, i) => { const d = dist(pos, r.pos) - r.r; if (d < bd) { bd = d; best = i; } });
      flag(best, ev.part_id, 'reported');
    }
    this.rotors = ch.rotors.map((r, i) => {
      const d = buildDisc(r.r, r.axis);
      const violated = hits.has(i);
      const ko = buildKeepout(r.r, r.axis, r.keepout, violated ? COL.error : COL.cage, violated);
      return {
        ...r, violated, strikes: hits.get(i) || [],
        prop: R.meshFrom(buildProp(r.r, r.axis)), disc: R.upload(R.fillHandle(), d.fill), arcs: R.upload(R.linesHandle(), d.lines),
        koLines: R.upload(R.linesHandle(), ko.lines), koFill: violated ? R.upload(R.fillHandle(), ko.fill) : null,
        discRed: violated ? R.upload(R.fillHandle(), buildDiscFill(r.r, r.axis, COL.error)) : null,
      };
    });
    this.anyStrike = this.rotors.some((r) => r.violated);
  }

  // Centre of gravity vs thrust centre from the server's build budget, in the
  // body frame: CoG ball with gyro rings, dashed drop line to the deck plane,
  // thrust-centre crosshair + thrust axis, and a dashed offset vector between
  // them once the offset exceeds 8 mm. Built once per run, drawn x-ray.
  _buildCog() {
    const R = this.R, b = this.rig.budget;
    this.cog = null;
    const L = new LineBatch();
    const v = Array.isArray(b?.cog_xyz_m) && count(b.cog_xyz_m) >= 3 ? b.cog_xyz_m.slice(0, 3).map(Number) : null;
    if (v && v.every((x) => isFinite(x))) {
      const t = Array.isArray(b.thrust_center_xy_m) ? b.thrust_center_xy_m.map(Number) : [0, 0];
      const tc = [isFinite(t[0]) ? t[0] : 0, isFinite(t[1]) ? t[1] : 0, v[2]];
      const off = typeof b.cog_offset_xy_m === 'number' && isFinite(b.cog_offset_xy_m) ? b.cog_offset_xy_m : Math.hypot(v[0] - tc[0], v[1] - tc[1]);
      const lim = typeof b.cog_limit_m === 'number' && b.cog_limit_m > 0 ? b.cog_limit_m : null;
      const level = lim == null ? 'ok' : off > lim * 1.8 ? 'error' : off > lim ? 'warn' : 'ok';
      const c = COL[level], s = this.span;
      const deck = Math.min(this.chassis.bounds?.[0]?.[2] ?? 0, v[2] - s * 0.05);
      const ring = (ctr, r, col, w, axis = 'z') => {
        const pts = [];
        for (let i = 0; i <= 40; i++) {
          const a = (i / 40) * Math.PI * 2, u = Math.cos(a) * r, q = Math.sin(a) * r;
          pts.push(axis === 'x' ? [ctr[0], ctr[1] + u, ctr[2] + q] : axis === 'y' ? [ctr[0] + u, ctr[1], ctr[2] + q] : [ctr[0] + u, ctr[1] + q, ctr[2]]);
        }
        L.poly(pts, col, w);
      };
      // thrust centre: crosshair, ring and a faint vertical thrust axis
      const arm = s * 0.085, gap = s * 0.022;
      for (const [dx, dy] of [[1, 0], [-1, 0], [0, 1], [0, -1]]) {
        L.seg([tc[0] + dx * gap, tc[1] + dy * gap, tc[2]], [tc[0] + dx * arm, tc[1] + dy * arm, tc[2]], A(COL.edge, 0.9), A(COL.edge, 0.3), 1.6);
      }
      ring(tc, s * 0.04, A(COL.edge, 0.7), 1.3);
      L.seg([tc[0], tc[1], deck], [tc[0], tc[1], v[2] + s * 0.14], A(COL.edge, 0.12), A(COL.edge, 0.5), 1.1);
      // CoG: gyro rings, dashed drop line and foot ring on the deck plane
      const gr = s * 0.042;
      ring(v, gr, A(c, 0.95), 1.7);
      ring(v, gr, A(c, 0.55), 1.2, 'x');
      ring(v, gr, A(c, 0.55), 1.2, 'y');
      L.seg(v, [v[0], v[1], deck], A(c, 0.9), A(c, 0.35), 1.4, 1, 0, 6);
      ring([v[0], v[1], deck], s * 0.03, A(c, 0.55), 1.1);
      // offset vector thrust centre -> CoG (five dashes at any size)
      if (off > 0.008) {
        L.seg(tc, v, A(c, 0.95), A(c, 0.95), 2, 1, 0, 5);
        const dxy = Math.hypot(v[0] - tc[0], v[1] - tc[1]);
        if (dxy > gr * 1.3) {
          const d = [(v[0] - tc[0]) / dxy, (v[1] - tc[1]) / dxy, 0], n = [-d[1], d[0], 0];
          const tip = sub(v, scale(d, gr)), h = Math.min(s * 0.03, dxy * 0.35);
          L.seg(tip, add(sub(tip, scale(d, h)), scale(n, h * 0.55)), A(c, 1), A(c, 1), 2);
          L.seg(tip, sub(sub(tip, scale(d, h)), scale(n, h * 0.55)), A(c, 1), A(c, 1), 2);
        }
      }
      this.cog = { p: v, tc, off, lim, level, col: c, ball: mul(translation(...v), scaling(s * 0.022)) };
    }
    this.h.cog = R.upload(this.h.cog || R.linesHandle(), L);
  }

  _buildImu(p) {
    const R = this.R;
    const L = Math.max(0.12, this.span * 0.15);
    const axes = new LineBatch();
    const heads = new Geo();
    const cols = [[1, 0.33, 0.33], [0.36, 0.95, 0.45], [0.38, 0.6, 1]];
    const dirs = [[1, 0, 0], [0, 1, 0], [0, 0, 1]];
    dirs.forEach((d, i) => {
      axes.seg([0, 0, 0], scale(d, L), A(cols[i], 1), A(cols[i], 1), 3.2);
      const m = i === 0 ? Z2X : i === 1 ? rotX(-90 * DEG) : ident();
      heads.push(mul(translation(...scale(d, L)), m)).cone(L * 0.09, 0, L * 0.24, cols[i], [0.3, 0.7], { n: 14 }).pop();
    });
    const rot = p.mount_rpy_deg || [0, 0, 0];
    const off = Math.abs(rot[0]) + Math.abs(rot[1]) + Math.abs(rot[2]) > 0.5;
    const ref = new LineBatch();
    if (off) {
      for (const d of dirs) ref.seg([0, 0, 0], scale(d, L * 0.95), [0.75, 0.8, 0.88, 0.55], [0.75, 0.8, 0.88, 0.25], 1.2, 1, 0, L);
      const fv = xformDir(rpyMatrix(rot), [1, 0, 0]);
      const a1 = Math.atan2(fv[1], fv[0]);
      const arc = [];
      for (let i = 0; i <= 24; i++) { const a = (a1 * i) / 24; arc.push([Math.cos(a) * L * 0.62, Math.sin(a) * L * 0.62, 0.002]); }
      ref.poly(arc, A(COL.error, 0.95), 1.8);
    }
    return { axes: R.upload(R.linesHandle(), axes), heads: R.meshFrom(heads), ref: off ? R.upload(R.linesHandle(), ref) : null, off, yaw: rot[2] || 0 };
  }

  _buildTracks() {
    const R = this.R, F = this.frames;
    const real = new LineBatch(), glow = new LineBatch(), ghost = new LineBatch(), ground = new LineBatch(), rungs = new LineBatch(), corridor = new LineBatch();
    const curtain = new FillBatch();
    let d = 0, dg = 0;
    const maxZ = Math.max(...F.map((f) => f.real_xyz_m[2]));
    this.maxDiv = 0;
    this.maxDivFrame = null;
    let lastRung = -1e9, lastRing = -1e9;
    const rungMin = Math.max(0.3, this.span * 0.6);
    for (let i = 0; i < count(F); i++) {
      const f = F[i];
      if (this.hasSec && f.ghost_xyz_m) {
        const dv = dist(f.real_xyz_m, f.ghost_xyz_m);
        if (dv > this.maxDiv) { this.maxDiv = dv; this.maxDivFrame = f; }
        if (dv > rungMin && f.t_s - lastRung >= 0.5) {
          rungs.seg(f.ghost_xyz_m, f.real_xyz_m, A(COL.ghost, 0.42), A(COL.real, 0.42), 1.1, 0, 0, dv, f.t_s, f.t_s);
          lastRung = f.t_s;
        }
      }
      if (f.signal_state === 'silent' && (f.uncertainty_m || 0) > 0 && f.t_s - lastRing >= 0.6) {
        const pts = [];
        for (let k = 0; k <= 48; k++) { const a = (k / 48) * Math.PI * 2; pts.push(add(f.real_xyz_m, [Math.cos(a) * f.uncertainty_m, Math.sin(a) * f.uncertainty_m, 0.02])); }
        corridor.poly(pts, A(COL.warn, 0.2), 1, 0, pts.map(() => f.t_s));
        lastRing = f.t_s;
      }
      if (i === 0) continue;
      const p = F[i - 1];
      const sd = dist(p.real_xyz_m, f.real_xyz_m);
      const st = f.signal_state === 'silent' || p.signal_state === 'silent' ? 'silent' : f.guard_blocked ? 'guard' : f.signal_state === 'degraded' ? 'degraded' : 'ok';
      const c = st === 'guard' ? COL.guard : st === 'degraded' ? COL.warn : st === 'silent' ? COL.warn : COL.real;
      real.seg(p.real_xyz_m, f.real_xyz_m, A(c, 1), A(c, 1), 3, st === 'silent' ? 1 : 0, d, d + sd, p.t_s, f.t_s);
      if (st !== 'silent') glow.seg(p.real_xyz_m, f.real_xyz_m, A(c, 0.13), A(c, 0.13), 10, 0, d, d + sd, p.t_s, f.t_s);
      d += sd;
      const g0 = [p.real_xyz_m[0], p.real_xyz_m[1], 0.01], g1 = [f.real_xyz_m[0], f.real_xyz_m[1], 0.01];
      ground.seg(g0, g1, A(COL.real, 0.2), A(COL.real, 0.2), 1.2, 0, 0, 1, p.t_s, f.t_s);
      if (maxZ > 1.0) {
        curtain.quad(p.real_xyz_m, f.real_xyz_m, g1, g0, A(COL.real, 0.075), A(COL.real, 0.075), A(COL.real, 0), A(COL.real, 0));
      }
      if (this.hasSec && p.ghost_xyz_m && f.ghost_xyz_m) {
        const gd = dist(p.ghost_xyz_m, f.ghost_xyz_m);
        ghost.seg(p.ghost_xyz_m, f.ghost_xyz_m, A(COL.ghost, 0.95), A(COL.ghost, 0.95), 2.2, 0, dg, dg + gd, p.t_s, f.t_s);
        dg += gd;
      }
    }
    this.h.real = R.upload(R.linesHandle(), real);
    this.h.realGlow = R.upload(R.linesHandle(), glow);
    this.h.ghost = R.upload(R.linesHandle(), ghost);
    this.h.ground = R.upload(R.linesHandle(), ground);
    this.h.rungs = R.upload(R.linesHandle(), rungs);
    this.h.corridor = R.upload(R.linesHandle(), corridor);
    this.h.curtain = R.upload(R.fillHandle(), curtain);
    this.trackLen = d;
  }

  // ---------------- UxV review overlays ----------------
  // rv: { cones, keepouts, diffs } from the Agent DRC report and the Rev diff (body frame).
  // Pass cones draw only for GNSS sky cones (FOV frusta already have sensor volumes);
  // occluded cones of any kind draw amber / red.
  setReview(rv = {}) {
    const R = this.R;
    const okF = new FillBatch(), okL = new LineBatch(), badF = new FillBatch(), badL = new LineBatch();
    this.fovCones = (rv.cones || []).filter((c) => c.status !== 'pass' || c.kind === 'sky_cone');
    for (const c of this.fovCones) {
      const bad = c.status === 'warn' || c.status === 'fail';
      buildConeVolume(bad ? badF : okF, bad ? badL : okL, c.origin, c.axis, c.half, c.range, DRC_COL[c.status] || COL.sensor, bad);
    }
    this.h.conesOkF = R.upload(this.h.conesOkF || R.fillHandle(), okF);
    this.h.conesOkL = R.upload(this.h.conesOkL || R.linesHandle(), okL);
    this.h.conesBadF = R.upload(this.h.conesBadF || R.fillHandle(), badF);
    this.h.conesBadL = R.upload(this.h.conesBadL || R.linesHandle(), badL);
    // magnetic keep-out: sphere around the compass + dashed line to the nearest high-current box
    const kL = new LineBatch();
    this.keepouts = (rv.keepouts || []).map((k) => {
      const src = k.source ? this.byId[k.source] : null;
      let to = null;
      if (src) {
        const m = src.part.mount_xyz_m || [0, 0, 0], h = this.halves[k.source] || [0, 0, 0];
        to = [0, 1, 2].map((i) => clamp(k.center[i], m[i] - h[i], m[i] + h[i]));
        buildMeasure(kL, k.center, to, DRC_COL[k.status] || COL.sensor, Math.max(0.006, k.radius * 0.08));
      }
      return { ...k, to, ball: mul(translation(...k.center), scaling(k.radius)) };
    });
    this.h.keepL = R.upload(this.h.keepL || R.linesHandle(), kL);
    // Rev N -> Rev N+1: previous-pose wireframe ghosts + movement vectors
    const aL = new LineBatch(), heads = new Geo();
    this.revDiffs = (rv.diffs || []).filter((d) => d.ghost || d.arrow).map((d) => ({ ...d }));
    for (const d of this.revDiffs) {
      if (d.arrow) buildArrow(aL, heads, d.from, d.to, COL.ghost);
      if (!d.ghost) continue;
      let k = this.kinds?.[d.kind];
      if (!k) {
        const b = buildPart(d.kind, this.catalog?.part_defs?.[d.kind] || null);
        k = this.kinds[d.kind] = { ...b, mesh: R.meshFrom(b.geo), edges: R.upload(R.linesHandle(), edgesToLines(b.geo.edges, A(COL.edge, 0.32), 0.8)) };
      }
      if (!k.ghostEdges) k.ghostEdges = R.upload(R.linesHandle(), edgesToLines(k.geo.edges, A(COL.revGhost, 0.95), 1.3));
      d.k = k;
      d.prev = mul(translation(...d.from), rpyMatrix(d.fromRpy || [0, 0, 0]));
    }
    this.h.revArrows = R.upload(this.h.revArrows || R.linesHandle(), aL);
    this.h.revHeads = heads.nv ? R.meshFrom(heads) : null;
  }

  setCompare(compare) {
    const R = this.R;
    const L = new LineBatch();
    const fr = (compare?.frames || []).filter((f) => Array.isArray(f.real_xyz_m));
    if (count(fr) > 1) L.poly(fr.map((f) => f.real_xyz_m), A(COL.baseline, 0.5), 1.6, 0);
    this.h.compare = R.upload(this.h.compare || R.linesHandle(), L);
    this.compareFrames = fr;
  }

  _buildCage() {
    const R = this.R, c = this.cage;
    const L = new LineBatch(), B = new LineBatch(), F = new FillBatch();
    if (c) {
      const b = c.bounds_m;
      const x = b.x, y = b.y, z = b.z;
      const P = (i, j, k) => [x[i], y[j], z[k]];
      const ec = A(COL.cage, 0.26);
      for (const [a, bb] of [[[0, 0, 0], [1, 0, 0]], [[0, 1, 0], [1, 1, 0]], [[0, 0, 1], [1, 0, 1]], [[0, 1, 1], [1, 1, 1]], [[0, 0, 0], [0, 1, 0]], [[1, 0, 0], [1, 1, 0]], [[0, 0, 1], [0, 1, 1]], [[1, 0, 1], [1, 1, 1]], [[0, 0, 0], [0, 0, 1]], [[1, 0, 0], [1, 0, 1]], [[0, 1, 0], [0, 1, 1]], [[1, 1, 0], [1, 1, 1]]]) {
        L.seg(P(...a), P(...bb), ec, ec, 1.1);
      }
      const dx = x[1] - x[0], dy = y[1] - y[0], dz = z[1] - z[0];
      const bl = Math.min(dx, dy, dz) * 0.09 + 0.2;
      for (let i = 0; i < 2; i++) for (let j = 0; j < 2; j++) for (let k = 0; k < 2; k++) {
        const p = P(i, j, k);
        const s = [i ? -1 : 1, j ? -1 : 1, k ? -1 : 1];
        const bc = A(COL.cage, 0.85);
        B.seg(p, add(p, [s[0] * bl, 0, 0]), bc, bc, 2.2);
        B.seg(p, add(p, [0, s[1] * bl, 0]), bc, bc, 2.2);
        B.seg(p, add(p, [0, 0, s[2] * bl]), bc, bc, 2.2);
      }
      const gc = A(COL.cage, 0.07);
      const step = dx > 40 ? 10 : 5;
      for (let v = Math.ceil(x[0] / step) * step; v <= x[1]; v += step) L.seg([v, y[0], z[1]], [v, y[1], z[1]], gc, gc, 0.8);
      for (let v = Math.ceil(y[0] / step) * step; v <= y[1]; v += step) L.seg([x[0], v, z[1]], [x[1], v, z[1]], gc, gc, 0.8);
      const tc = A(COL.cage, 0.35);
      const tk = Math.max(0.15, Math.min(dx, dy) * 0.012);
      for (let v = Math.ceil(z[0]); v <= z[1]; v += dz > 12 ? 2 : 1) {
        for (const [px, py, nx, ny] of [[x[0], y[0], 1, 0], [x[1], y[0], -1, 0], [x[0], y[1], 1, 0], [x[1], y[1], -1, 0]]) L.seg([px, py, v], [px + nx * tk, py + ny * tk, v], tc, tc, 1);
      }
      const fc = A([0.6, 0.7, 0.85], 0.022);
      F.quad(P(0, 0, 1), P(1, 0, 1), P(1, 1, 1), P(0, 1, 1), A([0.6, 0.7, 0.85], 0.03));
      F.quad(P(0, 0, 0), P(1, 0, 0), P(1, 0, 1), P(0, 0, 1), fc);
      F.quad(P(0, 1, 0), P(1, 1, 0), P(1, 1, 1), P(0, 1, 1), fc);
      F.quad(P(0, 0, 0), P(0, 1, 0), P(0, 1, 1), P(0, 0, 1), fc);
      F.quad(P(1, 0, 0), P(1, 1, 0), P(1, 1, 1), P(1, 0, 1), fc);
    }
    this.h.cage = R.upload(this.h.cage || R.linesHandle(), L);
    this.h.cageBrackets = R.upload(this.h.cageBrackets || R.linesHandle(), B);
    this.h.cageFill = R.upload(this.h.cageFill || R.fillHandle(), F);
  }

  _faceNormal(p) {
    const c = this.cage;
    if (!c) return [0, 0, 1];
    const b = c.bounds_m;
    const cand = [[Math.abs(p[2] - b.z[1]), [0, 0, 1]], [Math.abs(p[2] - b.z[0]), [0, 0, -1]], [Math.abs(p[0] - b.x[1]), [1, 0, 0]], [Math.abs(p[0] - b.x[0]), [-1, 0, 0]], [Math.abs(p[1] - b.y[1]), [0, 1, 0]], [Math.abs(p[1] - b.y[0]), [0, -1, 0]]];
    cand.sort((u, v) => u[0] - v[0]);
    return cand[0][1];
  }

  _buildEvents() {
    const R = this.R;
    this.beacons = [];
    for (const ev of this.events) {
      if (ev.kind === 'SAFETY_CAGE_BLOCK' && Array.isArray(ev.xyz_m)) this.beacons.push({ ev, p: ev.xyz_m, n: this._faceNormal(ev.xyz_m), t: ev.t_s });
    }
    if (!count(this.beacons)) {
      const f = this.frames.find((fr) => fr.guard_blocked);
      if (f) this.beacons.push({ ev: null, p: f.real_xyz_m, n: this._faceNormal(f.real_xyz_m), t: f.t_s });
    }
    const hex = new FillBatch(), hexL = new LineBatch();
    const H = [];
    for (let i = 0; i <= 6; i++) { const a = (i / 6) * Math.PI * 2 + Math.PI / 6; H.push([Math.cos(a), Math.sin(a), 0]); }
    for (let i = 0; i < 6; i++) hex.tri([0, 0, 0], H[i], H[i + 1], A(COL.guard, 0.5), A(COL.guard, 0.16), A(COL.guard, 0.16));
    hexL.poly(H, A([1, 0.55, 0.58], 1), 2.4);
    hexL.poly(H.map((p) => scale(p, 0.6)), A(COL.guard, 0.6), 1.2);
    for (let i = 0; i < 6; i++) hexL.seg(scale(H[i], 0.6), H[i], A(COL.guard, 0.5), A(COL.guard, 0.5), 1);
    this.h.hex = R.upload(this.h.hex || R.fillHandle(), hex);
    this.h.hexL = R.upload(this.h.hexL || R.linesHandle(), hexL);
  }

  // ---------------- per-frame ----------------
  frameAt(t, F=this.frames) {
    if(F===this.frames && this.live && t>=this.live.t_s-1e-6) return this.live;
    const i = frameIndex(F, t);
    const a = F[i], b = F[Math.min(i + 1, count(F) - 1)];
    const span = b.t_s - a.t_s;
    const first=span>0?a:F[Math.max(0,i-1)], interval=b.t_s-first.t_s;
    const u = span > 1e-6 ? clamp((t - a.t_s) / span, 0, 1) : 0;
    const rpy = (x, y) => [mixAngle(x?.[0] || 0, y?.[0] || 0, u), mixAngle(x?.[1] || 0, y?.[1] || 0, u), mixAngle(x?.[2] || 0, y?.[2] || 0, u)];
    const out = {
      t_s: t,
      real_xyz_m: lerp3(a.real_xyz_m, b.real_xyz_m, u),
      real_rpy_deg: rpy(a.real_rpy_deg, b.real_rpy_deg),
      uncertainty_m: mix(a.uncertainty_m || 0, b.uncertainty_m || 0, u),
      signal_state: a.signal_state || 'ok',
      guard_blocked: !!a.guard_blocked,
      part_statuses: a.part_statuses || {},
      act:a.act, ekf:a.ekf, vib:a.vib, channels:{...a.channels},
      shadow:a.shadow, stopping:a.stopping,
      rates:interval>0?[0,1,2].map(axis=>{
        const origin=first.real_rpy_deg?.[axis]??0;
        return (mixAngle(origin,b.real_rpy_deg?.[axis]??0,1)-origin)*DEG*(axis===1?-1:1)/interval;
      }):[0,0,0],
      joint_torque_pct:a.joint_torque_pct, joints_rad:a.joints_rad, detached_poses:a.detached_poses,
      index: i,
    };
    if (this.hasSec && a.ghost_xyz_m && b.ghost_xyz_m) {
      out.ghost_xyz_m = lerp3(a.ghost_xyz_m, b.ghost_xyz_m, u);
      out.ghost_rpy_deg = rpy(a.ghost_rpy_deg || a.real_rpy_deg, b.ghost_rpy_deg || b.real_rpy_deg);
    }
    if (!out.ghost_rpy_deg && a.ghost_rpy_deg) out.ghost_rpy_deg=rpy(a.ghost_rpy_deg,b.ghost_rpy_deg??a.ghost_rpy_deg);
    return out;
  }

  pxWorld(p, px, cam) {
    return (dist(cam.eye, p) * 2 * Math.tan(cam.fov / 2) * px) / Math.max(cam.viewH, 1);
  }

  // Scene bounds for framing: trajectories + cage (+ beacons, events).
  bounds(includeCage = true) {
    const lo = [Infinity, Infinity, Infinity], hi = [-Infinity, -Infinity, -Infinity];
    const grow = (p) => { for (let k = 0; k < 3; k++) { lo[k] = Math.min(lo[k], p[k]); hi[k] = Math.max(hi[k], p[k]); } };
    for (const f of this.frames) { grow(f.real_xyz_m); if (this.hasSec && f.ghost_xyz_m) grow(f.ghost_xyz_m); }
    for (const e of this.events) if (Array.isArray(e.xyz_m)) grow(e.xyz_m);
    if (includeCage && this.cage) { const b = this.cage.bounds_m; grow([b.x[0], b.y[0], b.z[0]]); grow([b.x[1], b.y[1], b.z[1]]); }
    const s = this.span * 1.5;
    grow(sub(lo, [s, s, 0]));
    grow(add(hi, [s, s, s]));
    lo[2] = Math.min(lo[2], 0);
    return { lo, hi, center: scale(add(lo, hi), 0.5), radius: dist(lo, hi) / 2 };
  }

  update(ctx) {
    const { t, cam, layers, time } = ctx;
    const f = this.frameAt(t);
    if(this.poke?.model && f.velocity) f.stopping=stoppingCone(f,f.velocity,this.poke.model,this.cage);
    this.f = f;
    const system=this.run.system??this.rig.system;
    if(!this.live && system && f.joints_rad && this.lastJoints!==f.joints_rad) {
      this.setArticulatedPose(evaluateArticulatedPoseJs(system,f.joints_rad));
      this.lastJoints=f.joints_rad;
    }
    if(this.articulated && !this.live) {
      f.channels={...this.staticReaction.channels,...f.channels};
      f.joint_torque_pct??=this.staticReaction.usage;
    }
    const vehDist = dist(cam.eye, f.real_xyz_m);
    const want = (vehDist * 2 * Math.tan(cam.fov / 2) * 0.08) / this.span;
    const vs = this.articulated || f.detached_poses ? 1 : clamp(want, 1, 400);
    this.vs = vs;
    this.realModel = poseMatrix(f.real_xyz_m, f.real_rpy_deg, vs);
    if(this.live && f===this.live) delete f.channels.occluded;
    this.reportedOcclusion=f.channels?.occluded??0;
    this.shadows=shadowSectors(this);
    if(this.shadows.some(Boolean)) f.channels={...f.channels,occluded:Math.max(this.reportedOcclusion,this.shadows.filter(Boolean).length/4)};
    this.ghostModel = f.ghost_xyz_m ? poseMatrix(f.ghost_xyz_m, f.ghost_rpy_deg, vs) : null;
    this.divNow = f.ghost_xyz_m ? dist(f.real_xyz_m, f.ghost_xyz_m) : 0;
    this.detail = 1 - smoothstep(1.6, 4.0, vs);
    this.dashW = this.pxWorld(f.real_xyz_m, 16, cam);
    this.ctx = ctx;
    this._updateWires(f, time);
    this._dynamic(f, cam, layers, time);
  }

  _updateWires(f, time) {
    const key = this.partObjs.map((o) => statusAt(o.part, f)).join(',');
    if (key === this.wireKey) return;
    this.wireKey = key;
    const L = new LineBatch();
    for (const o of this.partObjs) {
      const p = o.part, hub = this.byId[p.connected_to];
      if (!hub) continue;
      const a = p.mount_xyz_m || [0, 0, 0], b = hub.part.mount_xyz_m || [0, 0, 0];
      const sa = attachPoint(a, this.chassis.supports)?.point || a;
      const sb = attachPoint(b, this.chassis.supports)?.point || b;
      const pts = [];
      for (let i = 0; i <= 20; i++) {
        const u = i / 20, v = 1 - u;
        pts.push(add(add(scale(a, v * v * v), scale(sa, 3 * v * v * u)), add(scale(sb, 3 * v * u * u), scale(b, u * u * u))));
      }
      const st = statusAt(p, f);
      const c = st === 'error' ? COL.error : st === 'warn' ? COL.warn : st === 'silent' ? COL.silent : COL.ok;
      const style = st === 'ok' ? 2 : st === 'silent' ? 1 : 3;
      L.poly(pts, A(c, st === 'ok' ? 0.7 : 0.95), st === 'ok' ? 1.5 : 2, style);
    }
    this.h.wires = this.R.upload(this.h.wires || this.R.linesHandle(), L);
  }

  _dynamic(f, cam, layers, time) {
    const L = new LineBatch(), S = new SpriteBatch();
    const real = f.real_xyz_m;
    // drop lines + foot rings
    if (real[2] > 0.05) L.seg(real, [real[0], real[1], 0.01], A([0.85, 0.9, 0.96], 0.55), A([0.85, 0.9, 0.96], 0.2), 1.1, 1, 0, real[2]);
    if (f.ghost_xyz_m && layers.ghost && f.ghost_xyz_m[2] > 0.05) {
      const g = f.ghost_xyz_m;
      L.seg(g, [g[0], g[1], 0.01], A(COL.ghost, 0.5), A(COL.ghost, 0.12), 1, 1, 0, g[2]);
    }
    const footR = this.span * this.vs * 0.6;
    const circ = (c, r, col, w = 1.2, z = 0.015) => {
      const pts = [];
      for (let i = 0; i <= 40; i++) { const a = (i / 40) * Math.PI * 2; pts.push([c[0] + Math.cos(a) * r, c[1] + Math.sin(a) * r, z]); }
      L.poly(pts, col, w);
    };
    circ(real, footR, A(COL.real, 0.5));
    if (f.ghost_xyz_m && layers.ghost) circ(f.ghost_xyz_m, footR, A(COL.ghost, 0.45), 1.1);
    // current divergence rung
    if (f.ghost_xyz_m && layers.ghost && this.divNow > Math.max(0.2, this.span * 0.4)) {
      L.seg(f.ghost_xyz_m, real, A(COL.ghost, 0.95), A(COL.real, 0.95), 2, 1, 0, this.divNow);
    }
    // guard beacon intercept line
    for (const b of this.beacons) {
      const on = f.t_s >= b.t - 0.05;
      if (!on) continue;
      const fr = this.frameAt(b.t);
      const vis = clamp(1 - (f.t_s - b.t) / 6, 0.35, 1);
      L.seg(fr.real_xyz_m, b.p, A(COL.guard, 0.85 * vis), A(COL.guard, 0.85 * vis), 1.8, 1, 0, dist(fr.real_xyz_m, b.p));
    }
    // event pins: stems
    this.pins = [];
    for (const ev of this.events) {
      if (!Array.isArray(ev.xyz_m)) continue;
      const sz = this.pxWorld(ev.xyz_m, 7, cam);
      const head = add(ev.xyz_m, [0, 0, sz * 4.2]);
      const c = ev.kind === 'SAFETY_CAGE_BLOCK' ? COL.guard : COL[ev.severity] || COL.info;
      const past = f.t_s >= ev.t_s - 0.05;
      L.seg(ev.xyz_m, head, A(c, past ? 0.9 : 0.45), A(c, past ? 0.9 : 0.45), 1.3);
      this.pins.push({ ev, head, size: sz, c, past });
      S.add(head, A(c, past ? 0.55 : 0.2), -16, 0);
    }
    // part glows
    if (this.detail > 0.02 || true) {
      for (const o of this.partObjs) {
        const st = statusAt(o.part, f);
        if (st !== 'warn' && st !== 'error') continue;
        const p = xformPoint(this.realModel, o.part.mount_xyz_m || [0, 0, 0]);
        const pulse = 0.55 + 0.45 * Math.sin(time * Math.PI * 1.7);
        const c = st === 'error' ? COL.error : COL.warn;
        S.add(p, A(c, 0.32 + 0.28 * pulse), Math.max(o.k.r * this.vs * 1.5, this.pxWorld(p, 9, cam)), 0);
      }
    }
    // beacon glow
    for (const b of this.beacons) {
      const k = f.t_s >= b.t - 0.05 ? 1 : 0.25;
      S.add(b.p, A(COL.guard, 0.9 * k), this.pxWorld(b.p, 70, cam), 0);
    }
    // real vehicle soft halo for readability in world mode
    S.add(real, A(COL.real, 0.12 * (1 - this.detail)), this.span * this.vs * 1.4, 0);
    this.R.upload(this.dyn.lines, L, true);
    this.R.upload(this.dyn.sprites, S, true);
  }

  moveMount(id,origin,rotation,dx,dy,rotate,cam) {
    const item=this.byId[id], part=item.part;
    if(rotate) part.mount_rpy_deg=[rotation[0],rotation[1],rotation[2]+15*Math.round(dx/12)];
    else {
      const start=cam.project(this.bodyWorld(origin));
      const axes=[[1,0,0],[0,1,0]].map(axis=>{
        const end=cam.project(this.bodyWorld(add(origin,scale(axis,this.span))));
        return [end.x-start.x,end.y-start.y];
      });
      const [[ax,ay],[bx,by]]=axes, det=ax*by-ay*bx;
      if(Math.abs(det)<1e-6) return;
      const snap=value=>.005*Math.round(value/.005);
      const target=[snap(origin[0]+this.span*(dx*by-dy*bx)/det),snap(origin[1]+this.span*(dy*ax-dx*ay)/det),origin[2]];
      const mount=attachPoint(target,this.chassis.supports)?.point??target;
      part.mount_xyz_m=[mount[0],mount[1],mount[2]+item.k.half[2]];
    }
    item.local=mul(translation(...part.mount_xyz_m),rpyMatrix(part.mount_rpy_deg??[0,0,0]));
    const mounts=buildMounts(this.parts,this.chassis.supports,this.halves);
    this.R.upload(this.h.mounts,{data:mounts.data,n:mounts.nv},true);
    this.wireKey='';
    this.poke.model=buildReflexModel(this.rig,this.catalog);
    this.rig.budget={...this.rig.budget,cog_xyz_m:this.poke.model.cog_xyz_m,cog_offset_xy_m:null};
    this._buildCog();
    for(const [index,rotor] of this.rotors.entries()) {
      rotor.violated=this.partObjs.some(obj=>{
        const pos=obj.part.mount_xyz_m;
        return rotorStrike(pos,obj.k.phys,attachPoint(pos,this.chassis.supports)?.point,rotor);
      });
      if(rotor.violated && !rotor.discRed) {
        rotor.discRed=this.R.upload(this.R.fillHandle(),buildDiscFill(rotor.r,rotor.axis,COL.error));
        rotor.koFill=this.R.upload(this.R.fillHandle(),buildKeepout(rotor.r,rotor.axis,rotor.keepout,COL.error).fill);
      }
    }
    this.anyStrike=this.rotors.some(rotor=>rotor.violated);
  }

  setArticulatedPose(pose) {
    this.articulated = pose;
    this.lastJoints=null;
    if (!pose) return;
    this.staticReaction=pose.bodies?articulatedReaction(pose):{channels:{}};
    const lines = new LineBatch(), faces = new FillBatch();
    const blockers = new Set(pose.visibility.flatMap(v => v.blockers));
    for (const [a,b] of pose.segments) {
      if (dist(a,b) > 1e-9) lines.seg(a,b,[0.82,0.91,1,0.85],undefined,2);
    }
    for (const {link_id, corners} of pose.geometry) {
      const color = blockers.has(link_id) ? [1,0.55,0.2] : [0.35,0.82,0.97];
      for (const bit of [1,2,4]) corners.forEach((p,i) => {
        if (!(i & bit)) lines.seg(p,corners[i|bit],A(color,0.95));
      });
      for (const [i,j,k,l] of [[0,2,3,1],[4,5,7,6],[0,1,5,4],[2,6,7,3],[0,4,6,2],[1,3,7,5]]) {
        faces.quad(corners[i],corners[j],corners[k],corners[l],A(color,0.23));
      }
    }
    for (const {start,end,blocked} of pose.rays) {
      if (dist(start,end) < 1e-9) continue;
      const c = blocked ? [1,0.26,0.18,1] : [0.3,1,0.74,0.42];
      lines.seg(start,end,c,c,blocked ? 2.5 : 1);
    }
    this.R.upload(this.dyn.lines2,lines,true);
    this.R.upload(this.dyn.fills,faces,true);
  }

  // ---------------- draw ----------------
  // opts: { inspect: Inspect Rig mode, hover: picked {type,id} under the pointer }
  draw(layers, sel, opts = {}) {
    const R = this.R, f = this.f, time = this.ctx.time;
    const active={...this.run,rig:{...this.rig,system:this.articulated?.system??this.rig.system},spatial_scene_sui:this.previewSource||this.run.spatial_scene_sui};
    this.spatial = this.previewScene && this.previewSource==null ? this.previewScene : compileAutoDirectorScene(active,f,this.catalog);
    const baseline=this.compareFrames;
    const extra=[];
    if(baseline?.length && f.t_s>=baseline[0].t_s && f.t_s<=baseline.at(-1).t_s && layers.baseline!==false) {
      const prior=this.frameAt(f.t_s,baseline);
      extra.push({id:'race',type:'GhostPose',props:{style:'target',pose:prior.real_xyz_m,rpy:prior.real_rpy_deg}});
    }
    const reference=f.channels?.reference_rpy_deg;
    if(reference && verifyPropsOffMirror(reference,f.real_rpy_deg).length && reference.length===3 && reference.every(Number.isFinite)) {
      extra.push({id:'mirror',type:'GhostPose',props:{style:'flip_warn',pose:f.real_xyz_m,rpy:reference}});
    }
    if(f.stopping && !this.spatial.nodes.some(node=>node.props.kind==='cone')) extra.push({id:'brake',type:'EnvelopeShape',props:{anchor:'body',kind:'cone',wake:.7}});
    if(extra.length) this.spatial={...this.spatial,nodes:[...extra,...this.spatial.nodes].slice(0,24)};
    if(this.poke?.tool && this.spatial.nodes.length<24) this.spatial.nodes.push({id:'handle',type:'PokeHandle',props:{kind:this.poke.tool,anchor:this.poke.anchor}});
    if(this.swap) {
      const {choices,index,id}=this.swap, center=this.partWorld(id);
      choices.forEach((kind,slot)=>{
        if(!this.kinds[kind]) {
          const shape=buildPart(kind,this.catalog.part_defs[kind]);
          this.kinds[kind]={...shape,mesh:R.meshFrom(shape.geo),edges:R.upload(R.linesHandle(),edgesToLines(shape.geo.edges,A(COL.ghost,.7)))};
        }
        const angle=2*Math.PI*slot/choices.length;
        const pos=add(center,scale([Math.cos(angle),Math.sin(angle),.35],this.span*this.vs*.32));
        R.drawMesh(this.kinds[kind].mesh,{model:poseMatrix(pos,[0,0,0],this.vs),mode:1,alpha:slot===index?.94:.32,holo:slot===index?COL.warn:COL.ghost});
      });
    }
    if(this.gaugeUnavailable && !this.spatial.warnings.includes('ALLOCATION_UNAVAILABLE')) this.spatial.warnings.push('ALLOCATION_UNAVAILABLE');
    if (this.articulated) {
      const model = this.realModel;
      R.drawFill(this.dyn.fills,{model});
      R.drawLines(this.dyn.lines2,{model,noDepth:true});
    }
    const strikePulse = 0.5 + 0.5 * Math.sin(time * Math.PI * 2.2);
    const vs = this.vs;
    // trajectories (behind vehicles visually but depth-tested)
    const ta = 1 - 0.6 * this.detail;
    R.drawFill(this.h.curtain, { alpha: ta });
    R.drawLines(this.h.ground, { future: true, alpha: ta, zbias: ZB });
    if (layers.baseline) R.drawLines(this.h.compare, { alpha: 0.9 * ta, zbias: ZB });
    R.drawLines(this.h.realGlow, { future: true, alpha: ta, zbias: ZB });
    R.drawLines(this.h.real, { future: true, dash: this.dashW || Math.max(0.35, this.trackLen / 90), alpha: ta, zbias: ZB });
    R.drawLines(this.h.corridor, { future: true, alpha: ta, zbias: ZB });
    if (layers.ghost && this.hasSec) {
      R.drawLines(this.h.ghost, { future: true, alpha: ta, zbias: ZB });
      R.drawLines(this.h.rungs, { future: true, alpha: ta, zbias: ZB });
    }
    // cage
    if (layers.cage && this.cage) {
      const ca = 1 - 0.75 * this.detail;
      R.drawFill(this.h.cageFill, { alpha: ca });
      R.drawLines(this.h.cage, { alpha: ca });
      R.drawLines(this.h.cageBrackets, { alpha: ca });
    }
    // real vehicle
    const M = this.realModel;
    R.drawMesh(this.h.chassis, { model: M, offset: true });
    R.drawMesh(this.h.mounts, { model: M, offset: true });
    R.drawLines(this.h.edges, { model: M, alpha: 0.6 + 0.4 * this.detail });
    const elapsed = this.rotorTime == null ? 0 : time-this.rotorTime;
    this.rotorTime = time;
    for (const [index,r] of this.rotors.entries()) {
      const level = f.act?.u_norm?.[index] ?? 1;
      r.phase = (r.phase || 0) + elapsed * r.dir * (level <= .01 ? 0 : level);
      const ang = r.phase * 9;
      const rm = r.axis === 'x' ? rotX(ang) : rotZ(ang);
      const m = mul(M, mul(translation(...r.pos), rm));
      if (r.violated) R.drawMesh(r.prop, { model: m, tint: A(COL.error, 0.55), emis: scale(COL.error, 0.12 + 0.3 * strikePulse) });
      else R.drawMesh(r.prop, { model: m });
    }
    // parts
    for (const o of this.partObjs) {
      const st = statusAt(o.part, f);
      const m = mul(M, o.local);
      const pulse = 0.5 + 0.5 * Math.sin(time * Math.PI * 1.7);
      const selected = sel && sel.type === 'part' && sel.id === o.part.part_id;
      const hovered = opts.hover && opts.hover.type === 'part' && opts.hover.id === o.part.part_id;
      let tint = [0, 0, 0, 0], emis = [0, 0, 0], desat = 0;
      if (st === 'error') { tint = A(COL.error, 0.45); emis = scale(COL.error, 0.18 + 0.32 * pulse); }
      else if (st === 'warn') { tint = A(COL.warn, 0.4); emis = scale(COL.warn, 0.14 + 0.24 * pulse); }
      else if (st === 'silent') { desat = 0.85; }
      if (selected) emis = add(emis, [0.08, 0.1, 0.12]);
      else if (hovered) emis = add(emis, [0.05, 0.06, 0.075]);
      R.drawMesh(o.k.mesh, { model: m, tint, emis, desat, offset: true });
      R.drawLines(o.k.edges, { model: m, alpha: this.detail });
    }
    // wiring (inside vehicle, fades with scale)
    if (this.detail > 0.02) R.drawLines(this.h.wires, { model: M, alpha: this.detail, dash: 0.018, pulse: [0.12, 0.09] });
    // ghost vehicle
    const beliefGap = f.ekf?.belief_xyz_m && (dist(f.real_xyz_m,f.ekf.belief_xyz_m) > 1e-6 ||
      (f.ekf.belief_rpy_deg && dist(f.real_rpy_deg,f.ekf.belief_rpy_deg) > 1e-6));
    const inspectNear = this.detail > 0.5 && this.divNow <= .05 && !beliefGap;
    if(this.run.flip_audit?.passed===false && !this.spatial.nodes.some(node=>node.props.style==='flip_warn')) {
      const cue=poseMatrix(f.real_xyz_m,this.run.flip_audit.flip_ghost_rpy_deg,this.vs);
      R.drawMesh(this.h.chassis,{model:cue,mode:1,alpha:.62,holo:COL.error});
    }
    if (layers.ghost && this.hasSec && this.ghostModel && !inspectNear) {
      const near = this.divNow < this.span * 0.5;
      const gm = near ? mul(this.ghostModel, scaling(1.06)) : this.ghostModel;
      R.drawMesh(this.h.chassis, { model: gm, mode: 1, alpha: near ? 0.5 : 1, holo: COL.ghost });
      R.drawLines(this.h.ghostEdges, { model: gm, alpha: near ? 0.35 : 0.9 });
    }
    // translucent rotors + keep-out shells (always when violated, subtle in Inspect Rig)
    for (const r of this.rotors) {
      const m = mul(M, translation(...r.pos));
      const ang = r.phase * 7;
      R.drawFill(r.disc, { model: m, alpha: 0.9 });
      R.drawLines(r.arcs, { model: mul(m, r.axis === 'x' ? rotX(ang) : rotZ(ang)), alpha: 0.9 });
      if (r.violated) {
        R.drawFill(r.discRed, { model: m, alpha: 0.45 + 0.55 * strikePulse, additive: true });
        R.drawFill(r.koFill, { model: m, alpha: 0.55 + 0.45 * strikePulse });
        R.drawLines(r.koLines, { model: m, alpha: 0.62 + 0.38 * strikePulse, dash: r.r * 0.1 });
      } else if (opts.inspect) {
        R.drawLines(r.koLines, { model: m, alpha: 0.2 + 0.55 * this.detail, dash: r.r * 0.1 });
      }
    }
    // sensor volumes + IMU axes
    if (layers.cones) {
      const fade = clamp(this.detail * 1.2, 0, 1);
      for (const o of this.partObjs) {
        const m = mul(M, o.local);
        if (o.sensor && fade > 0.01) {
          const s = o.sensor;
          R.drawFill(s.fillH, { model: m, alpha: fade });
          R.drawLines(s.linesH, { model: m, alpha: fade });
          if (s.sweepH) {
            const a = s.anim === 'spin' ? time * 2.4 : (s.a0 + (s.a1 - s.a0) * (0.5 + 0.5 * Math.sin(time * 1.6))) - 0.0;
            R.drawFill(s.sweepH, { model: mul(m, rotZ(a + (s.anim === 'spin' ? 0 : 0.25))), alpha: fade, additive: true });
          }
          if (s.ringH) {
            // unit ring sits 1 m from the beam apex: scaling by x lands it on the beam at distance x
            const o = s.ringOrigin || [0, 0, 0];
            for (let i = 0; i < 3; i++) {
              const u = (time * 0.55 + i / 3) % 1;
              const x = 0.004 + u * s.range;
              R.drawLines(s.ringH, { model: mul(m, mul(translation(o[0], o[1], o[2]), scaling(x))), alpha: fade * (1 - u) * 0.9 });
            }
          }
        }
        if (o.imu) {
          const ia = Math.max(fade, 0.0);
          if (ia > 0.01) {
            const pm = mul(M, mul(translation(...(o.part.mount_xyz_m || [0, 0, 0])), rpyMatrix(o.part.mount_rpy_deg || [0, 0, 0])));
            R.drawLines(o.imu.axes, { model: pm, alpha: ia, noDepth: true });
            R.drawMesh(o.imu.heads, { model: pm });
            if (o.imu.ref) R.drawLines(o.imu.ref, { model: mul(M, translation(...(o.part.mount_xyz_m || [0, 0, 0]))), alpha: ia, dash: 0.012, noDepth: true });
          }
        }
      }
    }
    // Agent DRC: GNSS sky cones (pass, subtle) and occluded cones (amber / red, x-ray)
    if (layers.cones && count(this.fovCones)) {
      const fade = clamp(this.detail * 1.2, 0, 1);
      if (fade > 0.01) {
        R.drawFill(this.h.conesOkF, { model: M, alpha: fade * (opts.inspect ? 1 : 0.6) });
        R.drawLines(this.h.conesOkL, { model: M, alpha: fade * (opts.inspect ? 1 : 0.6), dash: 0.02 });
        R.drawFill(this.h.conesBadF, { model: M, alpha: fade });
        R.drawLines(this.h.conesBadL, { model: M, alpha: fade, noDepth: true, dash: 0.02 });
      }
    }
    // Retain the audited clearance line separately from the live current field.
    if (layers.keepout && count(this.keepouts) && this.detail > 0.02) {
      const ka = clamp(this.detail * 1.2, 0, 1);
      R.drawLines(this.h.keepL, { model: M, alpha: ka, noDepth: true, dash: 0.012 });
    }
    // Rev N -> Rev N+1 ghost diff: previous pose (amber holo wireframe) + movement vectors
    if (layers.revGhost && count(this.revDiffs) && this.detail > 0.02) {
      const ga = clamp(this.detail * 1.3, 0, 1);
      for (const d of this.revDiffs) {
        if (!d.k) continue;
        const m = mul(M, d.prev);
        R.drawMesh(d.k.mesh, { model: m, mode: 1, alpha: 0.55 * ga, holo: COL.revGhost });
        R.drawLines(d.k.ghostEdges, { model: m, alpha: 0.9 * ga, noDepth: true });
      }
      R.drawLines(this.h.revArrows, { model: M, alpha: ga, noDepth: true });
      if (this.h.revHeads) R.drawMesh(this.h.revHeads, { model: M, tint: A(COL.ghost, 1), emis: scale(COL.ghost, 0.35), alpha: ga, noDepth: true });
    }
    // centre of gravity vs thrust centre (x-ray, Inspect Rig only)
    if (opts.inspect && layers.cones && this.cog && this.detail > 0.45) {
      const ca = smoothstep(0.45, 0.62, this.detail);
      R.drawLines(this.h.cog, { model: M, alpha: ca, noDepth: true });
      R.drawMesh(this.sphere, { model: mul(M, this.cog.ball), tint: A(this.cog.col, 1), emis: scale(this.cog.col, 0.32), alpha: ca, noDepth: true });
    }
    // uncertainty sphere during silence
    if (['silent','degraded'].includes(f.signal_state) && f.uncertainty_m > 0) {
      const r = f.uncertainty_m;
      const m = mul(translation(...f.real_xyz_m), scaling(r));
      const ua = 1 - 0.8 * this.detail;
      R.drawMesh(this.sphere, { model: m, mode: 2, alpha: 0.3 * ua, tint: A([1, 0.7, 0.32], 1) });
      R.drawLines(this.unitRing, { model: m, alpha: 0.6 * ua });
      R.drawLines(this.unitRing, { model: mul(m, rotX(Math.PI / 2)), alpha: 0.28 * ua });
    }
    // guard beacons
    for (const b of this.beacons) {
      const active = f.t_s >= b.t - 0.05;
      const cam = this.ctx.cam;
      const r = this.pxWorld(b.p, 26, cam);
      const n = b.n;
      const ref = Math.abs(n[2]) < 0.9 ? [0, 0, 1] : [1, 0, 0];
      const x = unit(cross(ref, n)), y = cross(n, x);
      const om = ident();
      om.set([x[0], x[1], x[2], 0, y[0], y[1], y[2], 0, n[0], n[1], n[2], 0, b.p[0], b.p[1], b.p[2], 1]);
      const k = active ? 1 : 0.3;
      R.drawFill(this.h.hex, { model: mul(om, scaling(r)), alpha: k, additive: true });
      R.drawLines(this.h.hexL, { model: mul(om, scaling(r)), alpha: k });
      if (active) {
        for (let i = 0; i < 3; i++) {
          const u = (time * 0.6 + i / 3) % 1;
          R.drawLines(this.unitRing, { model: mul(om, scaling(r * (1.1 + u * 2.4))), alpha: (1 - u) * 0.8 });
        }
      }
    }
    // event pin heads
    for (const p of this.pins) {
      const m = mul(translation(...p.head), mul(rotZ(time * 0.8), scaling(p.size)));
      const selected = sel && sel.type === 'event' && sel.id === p.ev.event_id;
      R.drawMesh(this.diamond, { model: m, tint: A(p.c, 1), emis: scale(p.c, selected ? 0.75 : p.past ? 0.45 : 0.15) });
    }
    R.drawLines(this.dyn.lines, { alpha: 1 - 0.65 * this.detail });
    R.drawSprites(this.dyn.sprites);
    drawSpatial(this,layers);
  }

  // ---------------- picking ----------------
  pick(ray, sx, sy, project) {
    let best = null, bd = 18;
    for (const p of this.pins || []) {
      const s = project(p.head);
      if (!s.vis) continue;
      const d = Math.hypot(s.x - sx, s.y - sy);
      if (d < bd) { bd = d; best = { type: 'event', id: p.ev.event_id }; }
    }
    if (best) return best;
    let bt = Infinity;
    for (const o of this.partObjs) {
      const c = xformPoint(this.realModel, o.part.mount_xyz_m || [0, 0, 0]);
      const r = Math.max(o.k.r * this.vs * 1.15, 0.015);
      const oc = sub(ray.o, c);
      const b = dot(oc, ray.d), cc = dot(oc, oc) - r * r;
      const disc = b * b - cc;
      if (disc < 0) continue;
      const t = -b - Math.sqrt(disc);
      if (t > 0 && t < bt) { bt = t; best = { type: 'part', id: o.part.part_id }; }
    }
    for(const {link_id,corners} of this.articulated?.geometry??[]) {
      const center=this.bodyWorld(lerp3(corners[0],corners[7],.5)), offset=sub(center,ray.o);
      const depth=dot(offset,ray.d);
      if(depth>0 && depth<bt && dist(offset,scale(ray.d,depth))<=dist(corners[0],corners[7])/2) {
        best={type:'link',id:link_id}; bt=depth;
      }
    }
    return best;
  }

  partWorld(id) {
    const o = this.byId?.[id];
    if (!o) return null;
    return xformPoint(this.realModel, o.part.mount_xyz_m || [0, 0, 0]);
  }

  // Body-frame point (metres) -> world, on the reference vehicle.
  bodyWorld(p) {
    return this.realModel ? xformPoint(this.realModel, p) : p;
  }

  cogWorld() {
    if(this.f?.channels?.com_xyz_m) return this.bodyWorld(this.f.channels.com_xyz_m);
    return this.cog && this.realModel ? xformPoint(this.realModel, this.cog.p) : null;
  }

  rotorWorld(i) {
    const r = this.rotors?.[i];
    return r && this.realModel ? xformPoint(this.realModel, r.pos) : null;
  }
}

export { SEV };
