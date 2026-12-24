// Procedural CAD-style geometry: chamfered lofts, seven UxV chassis presets,
// fourteen snap-on part presets, a declarative primitive compiler for catalog
// manifests, sensor volumes, rotor keep-out shells and auto-generated masts.
// Everything is built in metres in the body frame (+X nose, +Y port, +Z up).

import { count, ident, mul, translation, rotX, rotY, rotZ, xformPoint, xformDir, unit, cross, sub, add, scale, dot, norm, DEG } from './m3.js';
import { LineBatch, FillBatch } from './gl.js';

export function spatialRing(center, radii, plane = 2, sweep = 2 * Math.PI, steps = 32, start = 0) {
  return Array.from({length:steps+1}, (_,index) => {
    const point = [...center], angle = start+sweep*index/steps;
    const first = (plane+1)%3, second = (plane+2)%3;
    point[first] += radii[first]*Math.cos(angle);
    point[second] += radii[second]*Math.sin(angle);
    return point;
  });
}

// ---------- palette (albedo) ----------
export const C = {
  graphite: [0.2, 0.225, 0.26],
  shell: [0.64, 0.67, 0.72],
  bone: [0.82, 0.84, 0.87],
  carbon: [0.1, 0.11, 0.125],
  alu: [0.58, 0.62, 0.67],
  anod: [0.15, 0.17, 0.2],
  rubber: [0.065, 0.07, 0.078],
  pcb: [0.09, 0.24, 0.19],
  glass: [0.04, 0.06, 0.09],
  white: [0.92, 0.95, 0.98],
  hull: [0.7, 0.73, 0.77],
  copper: [0.72, 0.5, 0.3],
  safety_orange: [0.96, 0.42, 0.1],
  buoyancy_yellow: [0.94, 0.75, 0.16],
  germanium: [0.66, 0.5, 0.22],
  lens: [0.25, 0.4, 0.6],
  cyan: [0.45, 0.88, 1.0],
  green: [0.35, 0.95, 0.6],
};
// [gloss, emissive]
const MATTE = [0.15, 0];
const SATIN = [0.45, 0];
const METAL = [0.9, 0];
const GLOW = [0.2, 0.75];
const GLASS = [1, 0.08];

// Catalog material names -> [albedo, finish]. Unknown names fall back to `shell`.
export const MATERIAL = {
  carbon: [C.carbon, SATIN],
  alu: [C.alu, METAL],
  anod: [C.anod, SATIN],
  shell: [C.shell, SATIN],
  bone: [C.bone, SATIN],
  graphite: [C.graphite, SATIN],
  rubber: [C.rubber, MATTE],
  pcb: [C.pcb, SATIN],
  glass: [C.glass, GLASS],
  copper: [C.copper, METAL],
  hull: [C.hull, SATIN],
  safety_orange: [C.safety_orange, SATIN],
  buoyancy_yellow: [C.buoyancy_yellow, SATIN],
  glow_white: [C.white, GLOW],
  glow_cyan: [C.cyan, GLOW],
  glow_green: [C.green, GLOW],
};

export class Geo {
  constructor() {
    this.data = [];
    this.nv = 0;
    this.edges = [];
    this.stack = [ident()];
  }
  get M() { return this.stack.at(-1); }
  push(m) { this.stack.push(mul(this.M, m)); return this; }
  pop() { this.stack.pop(); return this; }
  at(x, y, z, m = null) { return this.push(m ? mul(translation(x, y, z), m) : translation(x, y, z)); }

  _v(p, n, col, mat) {
    const P = xformPoint(this.M, p), N = unit(xformDir(this.M, n));
    this.data.push(P[0], P[1], P[2], N[0], N[1], N[2], col[0], col[1], col[2], mat[0], mat[1]);
    this.nv++;
  }
  tri(a, b, c, col, mat = MATTE, na = null, nb = null, nc = null) {
    const fn = unit(cross(sub(b, a), sub(c, a)));
    this._v(a, na || fn, col, mat);
    this._v(b, nb || fn, col, mat);
    this._v(c, nc || fn, col, mat);
  }
  edge(a, b) { this.edges.push([xformPoint(this.M, a), xformPoint(this.M, b)]); }
  ring(pts) { const n = count(pts); for (let i = 0; i < n; i++) this.edge(pts[i], pts[(i + 1) % n]); }

  // Generic loft: profile(inset) -> CCW 2D points; rings [{z, inset, s, dx, dy}].
  loft(profile, rings, col, mat = MATTE, o = {}) {
    const R = rings.map((r) => {
      const pts = profile(r.inset || 0);
      const sx = Array.isArray(r.s) ? r.s[0] : r.s ?? 1, sy = Array.isArray(r.s) ? r.s[1] : r.s ?? 1;
      return pts.map(([x, y]) => [x * sx + (r.dx || 0), y * sy + (r.dy || 0), r.z]);
    });
    const nr = count(R), np = count(R[0]);
    for (let i = 0; i < nr - 1; i++) {
      const A = R[i], B = R[i + 1];
      const fN = [];
      for (let j = 0; j < np; j++) {
        const j2 = (j + 1) % np;
        let n = cross(sub(A[j2], A[j]), sub(B[j], A[j]));
        if (norm(n) < 1e-12) n = cross(sub(B[j2], B[j]), sub(B[j], A[j]));
        fN.push(unit(n));
      }
      for (let j = 0; j < np; j++) {
        const j2 = (j + 1) % np;
        let n0 = fN[j], n1 = fN[j], n2 = fN[j], n3 = fN[j];
        if (o.smooth) {
          const prev = fN[(j - 1 + np) % np], next = fN[j2];
          n0 = n3 = unit(add(prev, fN[j]));
          n1 = n2 = unit(add(fN[j], next));
        }
        this.tri(A[j], A[j2], B[j2], col, mat, n0, n1, n2);
        this.tri(A[j], B[j2], B[j], col, mat, n0, n2, n3);
      }
    }
    const cap = (P, up) => {
      const c = P.reduce((s, p) => add(s, p), [0, 0, 0]).map((v) => v / np);
      for (let j = 0; j < np; j++) {
        const j2 = (j + 1) % np;
        if (up) this.tri(c, P[j], P[j2], o.capCol || col, mat);
        else this.tri(c, P[j2], P[j], o.capCol || col, mat);
      }
    };
    if (o.caps !== false) {
      if ((rings[0].s ?? 1) !== 0) cap(R[0], false);
      if ((rings.at(-1).s ?? 1) !== 0) cap(R.at(-1), true);
    }
    const er = o.edgeRings ?? (o.smooth ? [0, nr - 1] : R.map((_, i) => i));
    for (const i of er) if (R[i]) this.ring(R[i]);
    if (o.sharp) for (let i = 0; i < nr - 1; i++) for (let j = 0; j < np; j++) this.edge(R[i][j], R[i + 1][j]);
    return this;
  }

  // Chamfered box centred at the current origin.
  box(sx, sy, sz, col, mat = MATTE, bev = null, o = {}) {
    const b = bev ?? Math.min(sx, sy, sz) * 0.14;
    const prof = (ins) => {
      const a = sx / 2 - ins, c = sy / 2 - ins, k = Math.max(b - ins * 0.6, 0.0002);
      return [[a - k, -c], [a, -c + k], [a, c - k], [a - k, c], [-a + k, c], [-a, c - k], [-a, -c + k], [-a + k, -c]];
    };
    const h = sz / 2;
    const rings = b > 0 ? [{ z: -h, inset: b }, { z: -h + b }, { z: h - b }, { z: h, inset: b }] : [{ z: -h }, { z: h }];
    return this.loft(prof, rings, col, mat, { sharp: o.sharp ?? true, capCol: o.capCol, edgeRings: o.edgeRings });
  }

  // Chamfered regular polygon plate (hexagonal decks etc.).
  plate(sides, rad, t, col, mat = SATIN, rot = 0) {
    const b = Math.min(t * 0.32, rad * 0.05);
    const prof = (ins) => {
      const out = [];
      for (let i = 0; i < sides; i++) { const a = rot + (i / sides) * Math.PI * 2; out.push([Math.cos(a) * (rad - ins), Math.sin(a) * (rad - ins)]); }
      return out;
    };
    return this.loft(prof, [{ z: -t / 2, inset: b }, { z: -t / 2 + b }, { z: t / 2 - b }, { z: t / 2, inset: b }], col, mat, { sharp: true });
  }

  cyl(r, h, col, mat = MATTE, o = {}) {
    const n = o.n || 18, b = o.bev ?? Math.min(r, h) * 0.12;
    const prof = (ins) => {
      const out = [];
      for (let i = 0; i < n; i++) { const a = (i / n) * Math.PI * 2; out.push([Math.cos(a) * (r - ins), Math.sin(a) * (r - ins)]); }
      return out;
    };
    const z0 = o.z0 ?? -h / 2, z1 = z0 + h;
    const rings = b > 0 ? [{ z: z0, inset: b }, { z: z0 + b }, { z: z1 - b }, { z: z1, inset: b }] : [{ z: z0 }, { z: z1 }];
    return this.loft(prof, rings, col, mat, { smooth: true, edgeRings: b > 0 ? [1, 2] : [0, 1], capCol: o.capCol });
  }

  // Truncated cone from z=0 (radius r0) to z=h (radius r1).
  cone(r0, r1, h, col, mat = MATTE, o = {}) {
    const n = o.n || 18;
    const prof = () => { const out = []; for (let i = 0; i < n; i++) { const a = (i / n) * Math.PI * 2; out.push([Math.cos(a), Math.sin(a)]); } return out; };
    return this.loft(prof, [{ z: 0, s: r0 }, { z: h, s: r1 }], col, mat, { smooth: true, edgeRings: o.edgeRings ?? [0] });
  }

  sphere(r, col, mat = SATIN, seg = 10) {
    const P = (i, j) => {
      const th = (i / seg) * Math.PI, ph = (j / (seg * 2)) * Math.PI * 2;
      return [Math.sin(th) * Math.cos(ph) * r, Math.sin(th) * Math.sin(ph) * r, Math.cos(th) * r];
    };
    for (let i = 0; i < seg; i++) {
      for (let j = 0; j < seg * 2; j++) {
        const a = P(i, j), b = P(i + 1, j), c = P(i + 1, j + 1), d = P(i, j + 1);
        this.tri(a, b, c, col, mat, unit(a), unit(b), unit(c));
        this.tri(a, c, d, col, mat, unit(a), unit(c), unit(d));
      }
    }
    return this;
  }

  // Upper hemisphere (z >= 0) with an edge ring at the rim.
  dome(r, col, mat = SATIN, seg = 10) {
    const P = (i, j) => {
      const th = (i / seg) * Math.PI * 0.5, ph = (j / (seg * 2)) * Math.PI * 2;
      return [Math.sin(th) * Math.cos(ph) * r, Math.sin(th) * Math.sin(ph) * r, Math.cos(th) * r];
    };
    for (let i = 0; i < seg; i++) {
      for (let j = 0; j < seg * 2; j++) {
        const a = P(i, j), b = P(i + 1, j), c = P(i + 1, j + 1), d = P(i, j + 1);
        this.tri(a, b, c, col, mat, unit(a), unit(b), unit(c));
        this.tri(a, c, d, col, mat, unit(a), unit(c), unit(d));
      }
    }
    this.ring([...Array(seg * 2).keys()].map((j) => P(seg, j)));
    return this;
  }

  // Cylinder between two points (struts, arms, posts).
  rod(a, b, r, col, mat = METAL, o = {}) {
    const d = sub(b, a), L = norm(d);
    if (L < 1e-6) return this;
    const z = scale(d, 1 / L);
    const ref = Math.abs(z[2]) < 0.9 ? [0, 0, 1] : [1, 0, 0];
    const x = unit(cross(ref, z)), y = cross(z, x);
    const m = ident();
    m.set([x[0], x[1], x[2], 0, y[0], y[1], y[2], 0, z[0], z[1], z[2], 0, a[0], a[1], a[2], 1]);
    this.push(m);
    this.cyl(r, L, col, mat, { n: o.n || 12, bev: o.bev ?? 0, z0: 0 });
    return this.pop();
  }
}

const Z2X = rotY(90 * DEG);
const Z2Y = rotX(-90 * DEG);

// Catalog orientation convention: R = Rz(yaw) · Ry(pitch) · Rx(roll), so
// rpy [0, 90, 0] turns a primitive's +Z axis onto the body +X axis.
export function catalogRpy(rpy) {
  const r = (Number(rpy?.[0]) || 0) * DEG, p = (Number(rpy?.[1]) || 0) * DEG, y = (Number(rpy?.[2]) || 0) * DEG;
  return mul(rotZ(y), mul(rotY(p), rotX(r)));
}

// NACA 4-digit section, chord 1 with the quarter-chord at the origin. The
// default puts the leading edge on +X (forward); `aft` mirrors it for props.
function airfoil(t = 0.12, n = 9, aft = true) {
  const pts = [];
  const yt = (u) => 5 * t * (0.2969 * Math.sqrt(u) - 0.126 * u - 0.3516 * u * u + 0.2843 * u ** 3 - 0.1036 * u ** 4);
  for (let i = 0; i <= n; i++) { const u = 1 - (1 - Math.cos((i / n) * Math.PI)) / 2; pts.push([0.25 - u, yt(u)]); }
  for (let i = 1; i < n; i++) { const u = (1 - Math.cos((i / n) * Math.PI)) / 2; pts.push([0.25 - u, -yt(u)]); }
  return aft ? pts.map(([x, y]) => [-x, y]) : pts;
}
const wingFoil = (t) => airfoil(t, 9, false);

// Wing panel anchored at its root quarter-chord: chord along X (leading edge
// forward), thickness along Z, spanning +Y (side=1) or -Y (side=-1).
function wingPanel(g, root, tip, span, sweep, dihedral, side, col, o = {}) {
  const A = wingFoil(o.t || 0.12);
  const m = ident();
  m.set([1, 0, 0, 0, 0, 0, 1, 0, 0, side, 0, 0, 0, 0, 0, 1]);
  g.push(m);
  g.loft(() => A, [{ z: 0, s: root }, { z: span, s: tip, dx: -sweep, dy: dihedral }], col, o.mat || SATIN, { smooth: true, edgeRings: [0, 1] });
  g.pop();
}

// ---------- declarative primitives (catalog manifests) ----------
const finite = (v) => typeof v === 'number' && Number.isFinite(v);
const vec3 = (a) => (Array.isArray(a) && count(a) === 3 && a.every(finite) ? a.map(Number) : null);
const pos = (v) => finite(v) && v > 0;

// Compile up to 96 manifest primitives into `g`, scaled by `k` (chassis span ratio).
export function compilePrimitives(g, prims, k = 1) {
  let n = 0;
  for (const p of Array.isArray(prims) ? prims.slice(0, 96) : []) {
    if (!p || typeof p !== 'object') continue;
    const [col, mat] = MATERIAL[p.material] || MATERIAL.shell;
    const at = vec3(p.pos_m);
    const place = () => g.push(mul(translation(at[0] * k, at[1] * k, at[2] * k), catalogRpy(p.rpy_deg)));
    switch (p.op) {
      case 'box': {
        const s = vec3(p.size_m);
        if (!at || !s || !s.every(pos)) break;
        place().box(s[0] * k, s[1] * k, s[2] * k, col, mat, Math.min(...s) * k * 0.14).pop();
        n++;
        break;
      }
      case 'cyl': {
        if (!at || !pos(p.radius_m) || !pos(p.height_m)) break;
        const r = p.radius_m * k, h = p.height_m * k;
        place().cyl(r, h, col, mat, { bev: Math.min(r, h) * 0.1 }).pop();
        n++;
        break;
      }
      case 'cone': {
        if (!at || !pos(p.height_m) || !finite(p.r0_m) || !finite(p.r1_m) || p.r0_m < 0 || p.r1_m < 0 || Math.max(p.r0_m, p.r1_m) <= 0) break;
        const h = p.height_m * k;
        place().push(translation(0, 0, -h / 2)).cone(p.r0_m * k, p.r1_m * k, h, col, mat).pop().pop();
        n++;
        break;
      }
      case 'sphere': {
        if (!at || !pos(p.radius_m)) break;
        g.at(at[0] * k, at[1] * k, at[2] * k).sphere(p.radius_m * k, col, mat, 10).pop();
        n++;
        break;
      }
      case 'rod': {
        const a = vec3(p.from_m), b = vec3(p.to_m);
        if (!a || !b || !pos(p.radius_m)) break;
        g.rod(scale(a, k), scale(b, k), p.radius_m * k, col, mat, { n: 12 });
        n++;
        break;
      }
      case 'wing': {
        if (!at || !pos(p.root_m) || !pos(p.tip_m) || !pos(p.span_m) || !finite(p.sweep_m) || !finite(p.dihedral_m)) break;
        const side = p.side === -1 ? -1 : 1;
        g.at(at[0] * k, at[1] * k, at[2] * k);
        wingPanel(g, p.root_m * k, p.tip_m * k, p.span_m * k, p.sweep_m * k, p.dihedral_m * k, side, col, { mat });
        g.pop();
        n++;
        break;
      }
      default:
        break;
    }
  }
  return n;
}

// Presets were sculpted against the shipped manifests below (FNV-1a of a
// canonical form of `primitives`). A manifest whose primitives differ — a
// studio overlay or an edited catalog entry — is rendered from its own
// primitives instead, so the declared geometry always wins.
function canon(v) {
  if (Array.isArray(v)) return '[' + v.map(canon).join(',') + ']';
  if (v && typeof v === 'object') return '{' + Object.keys(v).sort().map((k) => k + ':' + canon(v[k])).join(',') + '}';
  if (typeof v === 'number') return String(Math.round(v * 1e5) / 1e5);
  return JSON.stringify(v);
}
export function primitivesPrint(prims) {
  const s = canon(prims ?? null);
  let h = 0x811c9dc5;
  for (const ch of s) { h ^= ch.codePointAt(0); h = Math.imul(h, 0x01000193) >>> 0; }
  return h.toString(36);
}
const SHIPPED = {
  chassis: {
    quadrotor: '175rrxb', hexacopter: '1o64ygh', fixed_wing: '16egf98', vtol: '1wpaf1s',
    ugv: '1tna2rj', usv: '1slmbp3', rov: 'habg7g',
  },
  part: {
    compute_box: 'w4daxr', flight_controller: '1pmtaer', gnss: '1c36urb', mcu_node: '1odnwz7',
    camera: '1smnwe1', lidar: 'elltv', sonar: 'civ707', imu: '17xnnbc', radio: '1gbg34h',
    battery: '9ajjh6', rtk_antenna: '15wuoyf', lidar_dome: '143dsu6', optical_flow: 'g6ux0u',
    thermal_gimbal: 'f8m2xz',
  },
};
const hasPrims = (def) => Array.isArray(def?.primitives) && count(def.primitives) > 0;
function manifestWins(category, slug, def, hasPreset) {
  if (!hasPrims(def)) return false;
  if (!hasPreset) return true;
  return SHIPPED[category][slug] !== primitivesPrint(def.primitives);
}

// ---------- chassis ----------
const CHASSIS_PRESET = { quadrotor: quad, hexacopter: hexa, fixed_wing: wing, vtol, usv, ugv, rov };
const KEEPOUT = [-0.283, 0.445]; // fallback keep-out band as a fraction of rotor radius

export function buildChassis(kind, span, def = null) {
  const g = new Geo();
  const out = { geo: g, rotors: [], supports: [], kind, bounds: null, source: 'preset' };
  const s = span > 0 ? span : 0.6;
  const preset = CHASSIS_PRESET[kind];
  const k = s / (finite(def?.default_span_m) && def.default_span_m > 0 ? def.default_span_m : s);
  if (manifestWins('chassis', kind, def, !!preset) && compilePrimitives(g, def.primitives, k)) out.source = 'manifest';
  else if (preset) preset(g, s, out);
  else generic(g, s, out);
  if (def) applyChassisDef(out, def, k);
  if (!out.bounds) out.bounds = [[-s / 2, -s / 2, 0], [s / 2, s / 2, s * 0.2]];
  for (const r of out.rotors) if (!r.keepout) r.keepout = [KEEPOUT[0] * r.r, KEEPOUT[1] * r.r];
  return out;
}

// Rotors, supports and bounds always come from the manifest (scaled to the
// rig span) so mounts and keep-out shells match the server-side checker.
function applyChassisDef(out, def, k) {
  if (Array.isArray(def.rotors)) {
    const rotors = [];
    for (const r of def.rotors) {
      const p = vec3(r?.pos_m);
      if (!p || !pos(r.radius_m)) continue;
      const ko = Array.isArray(r.keepout_z_m) && count(r.keepout_z_m) === 2 && r.keepout_z_m.every(finite) ? r.keepout_z_m : null;
      rotors.push({
        pos: scale(p, k), r: r.radius_m * k, axis: r.axis === 'x' ? 'x' : 'z', dir: r.dir === -1 ? -1 : 1,
        keepout: ko ? [ko[0] * k, ko[1] * k] : null,
      });
    }
    out.rotors = rotors;
  }
  if (Array.isArray(def.supports)) {
    const sup = [];
    for (const s of def.supports) {
      if (Array.isArray(s?.box_m) && count(s.box_m) === 2) {
        const a = vec3(s.box_m[0]), b = vec3(s.box_m[1]);
        if (a && b) sup.push({ box: [scale(a, k), scale(b, k)] });
      } else if (Array.isArray(s?.seg_m) && count(s.seg_m) === 2 && pos(s.radius_m)) {
        const a = vec3(s.seg_m[0]), b = vec3(s.seg_m[1]);
        if (a && b) sup.push({ seg: [scale(a, k), scale(b, k)], r: s.radius_m * k });
      }
    }
    if (count(sup) || !count(out.supports)) out.supports = sup;
  }
  if (Array.isArray(def.bounds_m) && count(def.bounds_m) === 2) {
    const a = vec3(def.bounds_m[0]), b = vec3(def.bounds_m[1]);
    if (a && b) out.bounds = [scale(a, k), scale(b, k)];
  }
}

function motor(g, x, y, k, r = 0.026, lift = 0) {
  g.at(x, y, -0.004 * k + lift).box(r * 1.95 * k, r * 1.95 * k, 0.006 * k, C.anod, SATIN, r * 0.4 * k).pop();
  g.at(x, y, 0.012 * k + lift).cyl(r * k, 0.026 * k, C.alu, METAL, { bev: 0.003 * k }).pop();
  for (let i = 0; i < 6; i++) {
    const a = (i / 6) * Math.PI * 2 + 0.26;
    g.edge([x + Math.cos(a) * r * 0.99 * k, y + Math.sin(a) * r * 0.99 * k, 0.001 * k + lift], [x + Math.cos(a) * r * 0.99 * k, y + Math.sin(a) * r * 0.99 * k, 0.023 * k + lift]);
  }
  g.at(x, y, 0.029 * k + lift).cyl(r * 0.78 * k, 0.008 * k, C.anod, SATIN).pop();
  g.at(x, y, 0.036 * k + lift).cyl(0.006 * k, 0.008 * k, C.alu, METAL).pop();
}

function quad(g, s, out) {
  const k = s / 0.65;
  const R = (s / 2) * 0.995, prop = s * 0.19;
  // open-frame stack: bottom plate, standoffs, top shell plate, nose rail
  g.at(0, 0, -0.013 * k).box(0.19 * k, 0.12 * k, 0.004 * k, C.carbon, SATIN, 0.012 * k).pop();
  g.at(0, 0, 0.05 * k).box(0.21 * k, 0.14 * k, 0.005 * k, C.shell, SATIN, 0.02 * k).pop();
  for (const [x, y] of [[0.075, 0.048], [-0.075, 0.048], [0.075, -0.048], [-0.075, -0.048]]) {
    g.rod([x * k, y * k, -0.011 * k], [x * k, y * k, 0.048 * k], 0.0035 * k, C.alu, METAL);
  }
  g.at(0.17 * k, 0, -0.008 * k).box(0.17 * k, 0.04 * k, 0.004 * k, C.carbon, SATIN, 0.006 * k).pop();
  // nose chevron (+X) on the top plate
  const chev = (y) => { g.push(mul(translation(0.07 * k, y * k, 0.0535 * k), rotZ(-Math.sign(y) * 35 * DEG))); g.box(0.04 * k, 0.008 * k, 0.002 * k, C.white, GLOW, 0.001); g.pop(); };
  chev(0.016); chev(-0.016);
  // arms + motors
  for (const [i, a] of [45, -45, 135, -135].entries()) {
    const c = Math.cos(a * DEG), sn = Math.sin(a * DEG);
    const p0 = [c * 0.055 * k, sn * 0.055 * k, 0], p1 = [c * R, sn * R, 0];
    g.rod(p0, p1, 0.012 * k, C.carbon, SATIN, { n: 14 });
    g.push(mul(translation(c * 0.075 * k, sn * 0.075 * k, 0), rotZ(a * DEG))).box(0.04 * k, 0.034 * k, 0.03 * k, C.anod, SATIN, 0.005 * k).pop();
    motor(g, p1[0], p1[1], k);
    if (a === 45 || a === -45) g.at(c * (R + 0.026 * k), sn * (R + 0.026 * k), 0.0).sphere(0.0042 * k, C.white, GLOW, 8).pop();
    out.rotors.push({ pos: [p1[0], p1[1], 0.04 * k], r: prop, dir: [1, -1, -1, 1][i] });
  }
  // landing gear (two skids)
  for (const y of [0.075, -0.075]) {
    g.rod([0.05 * k, y * 0.75 * k, -0.014 * k], [0.06 * k, y * 1.45 * k, -0.115 * k], 0.004 * k, C.carbon, SATIN);
    g.rod([-0.05 * k, y * 0.75 * k, -0.014 * k], [-0.06 * k, y * 1.45 * k, -0.115 * k], 0.004 * k, C.carbon, SATIN);
    g.rod([-0.12 * k, y * 1.45 * k, -0.115 * k], [0.12 * k, y * 1.45 * k, -0.115 * k], 0.005 * k, C.carbon, SATIN);
  }
  out.supports = [
    { box: [[-0.105 * k, -0.07 * k, 0.047 * k], [0.105 * k, 0.07 * k, 0.053 * k]] },
    { box: [[-0.095 * k, -0.06 * k, -0.015 * k], [0.095 * k, 0.06 * k, -0.011 * k]] },
    { box: [[0.085 * k, -0.02 * k, -0.01 * k], [0.255 * k, 0.02 * k, -0.006 * k]] },
    ...[45, -45, 135, -135].map((a) => ({ seg: [[Math.cos(a * DEG) * 0.06 * k, Math.sin(a * DEG) * 0.06 * k, 0], [Math.cos(a * DEG) * R, Math.sin(a * DEG) * R, 0]], r: 0.012 * k })),
  ];
  out.bounds = [[-R - prop, -R - prop, -0.12 * k], [R + prop, R + prop, 0.1 * k]];
}

// Six-arm heavy-lift survey hexacopter: hexagonal avionics deck, folding
// carbon arms at ±30/±90/±150°, wide T-skids and a nose chevron.
function hexa(g, s, out) {
  const k = s / 0.85;
  const R = 0.425 * k, prop = 0.145 * k;
  const ARMS = [30, -30, 90, -90, 150, -150], DIRS = [1, -1, -1, 1, 1, -1];
  // hexagonal stack (flats face the arms)
  g.at(0, 0, 0.05 * k).plate(6, 0.128 * k, 0.006 * k, C.shell, SATIN).pop();
  g.at(0, 0, -0.013 * k).plate(6, 0.112 * k, 0.004 * k, C.carbon, SATIN).pop();
  g.at(0, 0, 0.0545 * k).plate(6, 0.07 * k, 0.003 * k, C.graphite, SATIN).pop();
  for (let i = 0; i < 6; i++) {
    const a = (i / 6) * Math.PI * 2;
    const x = Math.cos(a) * 0.092 * k, y = Math.sin(a) * 0.092 * k;
    g.rod([x, y, -0.011 * k], [x, y, 0.047 * k], 0.0035 * k, C.alu, METAL);
  }
  g.at(0.17 * k, 0, -0.008 * k).box(0.17 * k, 0.04 * k, 0.004 * k, C.carbon, SATIN, 0.006 * k).pop();
  const chev = (y) => { g.push(mul(translation(0.092 * k, y * k, 0.0545 * k), rotZ(-Math.sign(y) * 35 * DEG))); g.box(0.04 * k, 0.008 * k, 0.002 * k, C.white, GLOW, 0.001); g.pop(); };
  chev(0.016); chev(-0.016);
  ARMS.forEach((a, i) => {
    const c = Math.cos(a * DEG), sn = Math.sin(a * DEG);
    g.rod([c * 0.06 * k, sn * 0.06 * k, 0], [c * R, sn * R, 0], 0.012 * k, C.carbon, SATIN, { n: 14 });
    g.push(mul(translation(c * 0.1 * k, sn * 0.1 * k, 0), rotZ(a * DEG))).box(0.042 * k, 0.034 * k, 0.03 * k, C.anod, SATIN, 0.005 * k).pop();
    g.push(mul(translation(c * 0.21 * k, sn * 0.21 * k, 0), rotZ(a * DEG))).box(0.026 * k, 0.03 * k, 0.03 * k, C.alu, METAL, 0.004 * k).pop();
    motor(g, c * R, sn * R, k, 0.03);
    if (a === 30 || a === -30) g.at(c * (R + 0.034 * k), sn * (R + 0.034 * k), 0).sphere(0.0045 * k, C.white, GLOW, 8).pop();
    out.rotors.push({ pos: [c * R, sn * R, 0.04 * k], r: prop, dir: DIRS[i] });
  });
  // wide T-skids
  for (const side of [1, -1]) {
    const y = side * 0.17 * k, zs = -0.15 * k;
    for (const x of [0.07, -0.07]) {
      g.rod([x * k, side * 0.05 * k, -0.015 * k], [x * 1.3 * k, y, zs], 0.0045 * k, C.carbon, SATIN);
      g.at(x * 1.3 * k, y, zs).box(0.02 * k, 0.014 * k, 0.014 * k, C.anod, SATIN, 0.003 * k).pop();
    }
    g.rod([-0.2 * k, y, zs], [0.2 * k, y, zs], 0.0055 * k, C.carbon, SATIN, { n: 12 });
    for (const x of [0.2, -0.2]) g.at(x * k, y, zs).sphere(0.008 * k, C.rubber, MATTE, 6).pop();
  }
  g.rod([0.091 * k, 0.11 * k, -0.11 * k], [0.091 * k, -0.11 * k, -0.11 * k], 0.003 * k, C.carbon, SATIN);
  g.rod([-0.091 * k, 0.11 * k, -0.11 * k], [-0.091 * k, -0.11 * k, -0.11 * k], 0.003 * k, C.carbon, SATIN);
  out.supports = [
    { box: [[-0.12 * k, -0.11 * k, 0.047 * k], [0.12 * k, 0.11 * k, 0.053 * k]] },
    { box: [[-0.095 * k, -0.06 * k, -0.015 * k], [0.095 * k, 0.06 * k, -0.011 * k]] },
    { box: [[0.085 * k, -0.02 * k, -0.01 * k], [0.255 * k, 0.02 * k, -0.006 * k]] },
    ...ARMS.map((a) => ({ seg: [[Math.cos(a * DEG) * 0.06 * k, Math.sin(a * DEG) * 0.06 * k, 0], [Math.cos(a * DEG) * R, Math.sin(a * DEG) * R, 0]], r: 0.012 * k })),
  ];
  out.bounds = [[-0.58 * k, -0.58 * k, -0.16 * k], [0.58 * k, 0.58 * k, 0.16 * k]];
}

// Shared fuselage, swept main wing with winglets, V-tail and pusher motor.
function airframe(g, k, half) {
  const ell = (ins) => { const n = 20, o2 = []; for (let i = 0; i < n; i++) { const a = (i / n) * Math.PI * 2; o2.push([Math.cos(a) * (1 - ins), Math.sin(a) * 0.82 * (1 - ins)]); } return o2; };
  g.push(Z2X);
  g.loft(ell, [
    { z: -0.6 * k, s: 0.012 * k, dx: -0.01 * k },
    { z: -0.48 * k, s: 0.03 * k, dx: -0.012 * k },
    { z: -0.15 * k, s: 0.058 * k },
    { z: 0.22 * k, s: 0.068 * k },
    { z: 0.42 * k, s: 0.06 * k, dx: 0.005 * k },
    { z: 0.5 * k, s: 0.042 * k, dx: 0.008 * k },
  ], C.hull, SATIN, { smooth: true, edgeRings: [2, 4] });
  g.loft(ell, [{ z: 0.5 * k, s: 0.042 * k, dx: 0.008 * k }, { z: 0.555 * k, s: 0.03 * k, dx: 0.01 * k }, { z: 0.585 * k, s: 0.008 * k, dx: 0.012 * k }], C.bone, METAL, { smooth: true, edgeRings: [0] });
  g.pop();
  // canopy fairing
  g.push(mul(translation(0.24 * k, 0, 0.045 * k), Z2X));
  g.loft(ell, [{ z: -0.12 * k, s: [0.006 * k, 0.012 * k] }, { z: -0.04 * k, s: [0.026 * k, 0.034 * k] }, { z: 0.08 * k, s: [0.02 * k, 0.03 * k] }, { z: 0.12 * k, s: [0.004 * k, 0.008 * k] }], C.glass, METAL, { smooth: true, edgeRings: [] });
  g.pop();
  // main wings with dihedral, sweep and winglets
  for (const side of [1, -1]) {
    g.at(0.04 * k, side * 0.05 * k, 0.05 * k);
    wingPanel(g, 0.27 * k, 0.15 * k, half - 0.05 * k, 0.09 * k, 0.035 * k, side, C.hull, { t: 0.13 });
    g.pop();
    g.at(0.04 * k - 0.09 * k - 0.015 * k, side * half, 0.085 * k); // trailing edges flush at the tip
    const m = ident();
    m.set([1, 0, 0, 0, 0, 0, 1, 0, 0, -side * 0.18, 0.98, 0, 0, 0, 0, 1]);
    g.push(m);
    g.loft(() => wingFoil(0.1), [{ z: 0, s: 0.13 * k }, { z: 0.09 * k, s: 0.07 * k, dx: -0.04 * k }], C.bone, SATIN, { smooth: true, edgeRings: [0, 1] });
    g.pop();
    g.pop();
  }
  // V-tail
  for (const side of [1, -1]) {
    g.at(-0.47 * k, side * 0.012 * k, 0.03 * k);
    const a = 38 * DEG;
    const m = ident();
    m.set([1, 0, 0, 0, 0, -side * Math.sin(a), Math.cos(a), 0, 0, side * Math.cos(a), Math.sin(a), 0, 0, 0, 0, 1]);
    g.push(m);
    g.loft(() => wingFoil(0.1), [{ z: 0, s: 0.16 * k }, { z: 0.26 * k, s: 0.09 * k, dx: -0.07 * k }], C.hull, SATIN, { smooth: true, edgeRings: [0, 1] });
    g.pop();
    g.pop();
  }
  // pusher motor
  g.push(mul(translation(-0.61 * k, 0, 0.012 * k), Z2X)).cyl(0.022 * k, 0.04 * k, C.alu, METAL).pop();
}

function wing(g, s, out) {
  const k = s / 1.8, half = s / 2;
  airframe(g, k, half);
  out.rotors.push({ pos: [-0.64 * k, 0, 0.012 * k], r: 0.12 * k, dir: 1, axis: 'x' });
  out.supports = [{ seg: [[-0.45 * k, 0, 0.0], [0.45 * k, 0, 0.0]], r: 0.062 * k }];
  out.bounds = [[-0.7 * k, -half, -0.12 * k], [0.61 * k, half, 0.2 * k]];
}

// QuadPlane VTOL: fixed-wing airframe + twin carbon booms on ±Y carrying four
// vertical lift rotors, plus the rear pusher on the X axis.
function vtol(g, s, out) {
  const k = s / 1.8, half = s / 2;
  airframe(g, k, half);
  const lift = [[0.37, 1, 1], [-0.4, 1, -1], [0.37, -1, -1], [-0.4, -1, 1]];
  for (const side of [1, -1]) {
    const y = side * 0.42 * k, z = 0.09 * k;
    g.rod([-0.45 * k, y, z], [0.42 * k, y, z], 0.016 * k, C.carbon, SATIN, { n: 14 });
    g.push(mul(translation(0.42 * k, y, z), Z2X)).cone(0.016 * k, 0.005 * k, 0.034 * k, C.anod, SATIN, { n: 14 }).pop();
    g.push(mul(translation(-0.45 * k, y, z), rotY(-90 * DEG))).cone(0.016 * k, 0.007 * k, 0.026 * k, C.anod, SATIN, { n: 14 }).pop();
    g.at(-0.03 * k, y, 0.076 * k).box(0.08 * k, 0.042 * k, 0.012 * k, C.anod, SATIN, 0.004 * k).pop();
    g.at(0.455 * k, y, z).sphere(0.0045 * k, C.white, GLOW, 8).pop();
  }
  for (const [x, side, dir] of lift) {
    const X = x * k, Y = side * 0.42 * k;
    g.at(X, Y, 0.101 * k).box(0.05 * k, 0.04 * k, 0.006 * k, C.anod, SATIN, 0.008 * k).pop();
    g.at(X, Y, 0.114 * k).cyl(0.028 * k, 0.02 * k, C.alu, METAL, { bev: 0.003 * k }).pop();
    g.at(X, Y, 0.128 * k).cyl(0.021 * k, 0.008 * k, C.anod, SATIN).pop();
    g.at(X, Y, 0.135 * k).cyl(0.006 * k, 0.008 * k, C.alu, METAL).pop();
    out.rotors.push({ pos: [X, Y, 0.14 * k], r: 0.152 * k, dir, axis: 'z' });
  }
  out.rotors.push({ pos: [-0.64 * k, 0, 0.012 * k], r: 0.12 * k, dir: 1, axis: 'x' });
  out.supports = [
    { seg: [[-0.45 * k, 0, 0.0], [0.42 * k, 0, 0.0]], r: 0.062 * k },
    { seg: [[-0.4 * k, -0.42 * k, 0.09 * k], [0.37 * k, -0.42 * k, 0.09 * k]], r: 0.016 * k },
    { seg: [[-0.4 * k, 0.42 * k, 0.09 * k], [0.37 * k, 0.42 * k, 0.09 * k]], r: 0.016 * k },
  ];
  out.bounds = [[-0.7 * k, -0.91 * k, -0.12 * k], [0.61 * k, 0.91 * k, 0.2 * k]];
}

function usv(g, s, out) {
  const k = s / 1.6;
  const hullProf = (ins) => {
    const w = 0.1 - ins, h = 0.09 - ins;
    return [[0, -h * 1.25], [w * 0.7, -h * 0.95], [w, -h * 0.25], [w, h], [-w, h], [-w, -h * 0.25], [-w * 0.7, -h * 0.95]];
  };
  for (const y of [0.38, -0.38]) {
    g.push(mul(translation(0, y * k, 0.01 * k), Z2X));
    g.loft((ins) => hullProf(ins).map(([a, b]) => [-b * k, a * k]), [
      { z: -0.8 * k, s: [0.92, 1] },
      { z: -0.55 * k },
      { z: 0.42 * k },
      { z: 0.68 * k, s: [0.8, 0.6], dx: -0.03 * k },
      { z: 0.82 * k, s: [0.35, 0.12], dx: -0.085 * k },
    ], C.hull, SATIN, { smooth: false, edgeRings: [0, 2, 4] });
    g.pop();
    // stern thruster pods
    g.push(mul(translation(-0.74 * k, y * k, -0.105 * k), Z2X)).cyl(0.035 * k, 0.16 * k, C.anod, SATIN, { bev: 0.006 * k }).pop();
    g.push(mul(translation(-0.84 * k, y * k, -0.105 * k), Z2X)).cyl(0.05 * k, 0.03 * k, C.alu, METAL, { bev: 0.004 * k }).pop();
    g.rod([-0.72 * k, y * k, -0.07 * k], [-0.72 * k, y * k, -0.01 * k], 0.008 * k, C.alu, METAL);
    // waterline stripe
    g.edge([-0.8 * k, (y + 0.1) * k, 0.02 * k], [0.62 * k, (y + 0.1) * k, 0.02 * k]);
    g.edge([-0.8 * k, (y - 0.1) * k, 0.02 * k], [0.62 * k, (y - 0.1) * k, 0.02 * k]);
  }
  // bridge deck + cross beams
  g.at(-0.02 * k, 0, 0.165 * k).box(0.92 * k, 0.86 * k, 0.03 * k, C.graphite, SATIN, 0.012 * k).pop();
  for (const x of [0.32, -0.38]) g.rod([x * k, 0.4 * k, 0.12 * k], [x * k, -0.4 * k, 0.12 * k], 0.018 * k, C.alu, METAL);
  // electronics cabin with chamfered lid
  g.at(-0.08 * k, 0, 0.235 * k).box(0.46 * k, 0.36 * k, 0.11 * k, C.shell, SATIN, 0.02 * k).pop();
  g.at(-0.08 * k, 0, 0.292 * k).box(0.42 * k, 0.32 * k, 0.012 * k, C.anod, SATIN, 0.01 * k).pop();
  // mast with cross-tree
  g.rod([-0.1 * k, 0, 0.29 * k], [-0.1 * k, 0, 0.86 * k], 0.014 * k, C.alu, METAL);
  g.rod([-0.1 * k, 0.12 * k, 0.6 * k], [-0.1 * k, -0.12 * k, 0.6 * k], 0.007 * k, C.alu, METAL);
  // bow rail
  g.rod([0.4 * k, 0.32 * k, 0.2 * k], [0.4 * k, -0.32 * k, 0.2 * k], 0.006 * k, C.alu, METAL);
  out.supports = [
    { box: [[-0.31 * k, -0.18 * k, 0.29 * k], [0.15 * k, 0.18 * k, 0.298 * k]] },
    { box: [[-0.48 * k, -0.43 * k, 0.15 * k], [0.44 * k, 0.43 * k, 0.18 * k]] },
    { seg: [[-0.1 * k, 0, 0.29 * k], [-0.1 * k, 0, 0.86 * k]], r: 0.014 * k },
    { box: [[-0.8 * k, 0.28 * k, -0.1 * k], [0.7 * k, 0.48 * k, 0.1 * k]] },
    { box: [[-0.8 * k, -0.48 * k, -0.1 * k], [0.7 * k, -0.28 * k, 0.1 * k]] },
  ];
  out.bounds = [[-0.88 * k, -0.5 * k, -0.15 * k], [0.82 * k, 0.5 * k, 0.9 * k]];
}

function ugv(g, s, out) {
  const k = s / 0.92;
  // chassis tub (tapered), deck, rails, bumpers
  const tub = (ins) => { const a = 0.38 - ins, b = 0.2 - ins, c = 0.05; return [[a - c, -b], [a, -b + c], [a, b - c], [a - c, b], [-a + c, b], [-a, b - c], [-a, -b + c], [-a + c, -b]].map(([x, y]) => [x * k, y * k]); };
  g.loft(tub, [{ z: 0.07 * k, s: 0.92 }, { z: 0.1 * k }, { z: 0.165 * k }, { z: 0.175 * k, inset: 0.008 }], C.graphite, SATIN, { sharp: true });
  g.at(0, 0, 0.18 * k).box(0.66 * k, 0.42 * k, 0.012 * k, C.shell, SATIN, 0.015 * k).pop();
  for (const y of [0.19, -0.19]) g.rod([-0.3 * k, y * k, 0.2 * k], [0.3 * k, y * k, 0.2 * k], 0.006 * k, C.alu, METAL);
  for (const [x, y] of [[0.3, 0.19], [-0.3, 0.19], [0.3, -0.19], [-0.3, -0.19]]) g.rod([x * k, y * k, 0.186 * k], [x * k, y * k, 0.2 * k], 0.006 * k, C.alu, METAL);
  g.at(0.42 * k, 0, 0.11 * k).box(0.04 * k, 0.4 * k, 0.05 * k, C.carbon, SATIN, 0.01 * k).pop();
  g.at(-0.41 * k, 0, 0.11 * k).box(0.03 * k, 0.34 * k, 0.04 * k, C.carbon, SATIN, 0.008 * k).pop();
  for (const y of [0.13, -0.13]) g.at(0.443 * k, y * k, 0.115 * k).box(0.006 * k, 0.05 * k, 0.018 * k, C.white, GLOW, 0.002).pop();
  // wheels with suspension
  const wr = 0.11 * k, ww = 0.085 * k;
  for (const [x, y] of [[0.29, 0.29], [-0.29, 0.29], [0.29, -0.29], [-0.29, -0.29]]) {
    const X = x * k, Y = y * k;
    g.push(mul(translation(X, Y, wr), Z2Y));
    g.cyl(wr, ww, C.rubber, MATTE, { n: 20, bev: 0.018 * k });
    g.cyl(wr * 0.55, ww * 1.04, C.alu, METAL, { n: 16, bev: 0.004 * k });
    g.cyl(wr * 0.2, ww * 1.12, C.anod, SATIN, { n: 10, bev: 0.002 * k });
    for (let i = 0; i < 18; i++) {
      const a = (i / 18) * Math.PI * 2;
      g.edge([Math.cos(a) * wr * 0.97, Math.sin(a) * wr * 0.97, -ww / 2], [Math.cos(a) * wr * 0.97, Math.sin(a) * wr * 0.97, ww / 2]);
    }
    g.pop();
    const sy = Math.sign(Y);
    g.rod([X * 0.7, sy * 0.2 * k, 0.16 * k], [X, Y - sy * 0.05 * k, wr], 0.009 * k, C.alu, METAL);
    g.rod([X * 0.55, sy * 0.2 * k, 0.09 * k], [X, Y - sy * 0.05 * k, wr], 0.007 * k, C.anod, SATIN);
  }
  out.supports = [
    { box: [[-0.33 * k, -0.21 * k, 0.174 * k], [0.33 * k, 0.21 * k, 0.186 * k]] },
    { box: [[-0.36 * k, -0.19 * k, 0.07 * k], [0.36 * k, 0.19 * k, 0.175 * k]] },
    { box: [[0.4 * k, -0.2 * k, 0.085 * k], [0.44 * k, 0.2 * k, 0.135 * k]] },
  ];
  out.bounds = [[-0.45 * k, -0.34 * k, 0], [0.46 * k, 0.34 * k, 0.3 * k]];
}

// Open-frame subsea inspection ROV: anodised aluminium tube frame, syntactic
// buoyancy block, pressure bottle with acrylic dome, four vectored corner
// thrusters, two vertical thrusters and twin forward lumen lights.
function rov(g, s, out) {
  const k = s / 0.58;
  const T = (x, y, z) => [x * k, y * k, z * k];
  const tube = 0.012 * k;
  for (const y of [-0.18, 0.18]) {
    g.rod(T(-0.255, y, -0.115), T(0.255, y, -0.115), tube, C.alu, METAL);
    g.rod(T(-0.255, y, 0.085), T(0.255, y, 0.085), tube, C.alu, METAL);
    for (const x of [-0.24, 0.24]) g.rod(T(x, y, -0.115), T(x, y, 0.085), tube, C.alu, METAL);
    for (const x of [-0.258, 0.258]) for (const z of [-0.115, 0.085]) g.at(...T(x, y, z)).sphere(0.0135 * k, C.rubber, MATTE, 6).pop();
    g.at(...T(0, y, -0.131)).box(0.46 * k, 0.018 * k, 0.006 * k, C.graphite, SATIN, 0.002 * k).pop();
  }
  for (const x of [-0.24, -0.1, 0.08, 0.24]) g.rod(T(x, -0.18, -0.115), T(x, 0.18, -0.115), tube * (x === -0.24 || x === 0.24 ? 1 : 0.8), C.alu, METAL);
  for (const x of [-0.24, 0.24]) g.rod(T(x, -0.18, 0.085), T(x, 0.18, 0.085), tube * 0.85, C.alu, METAL);
  // syntactic foam buoyancy block with a recessed top panel
  g.at(...T(0, 0, 0.119)).box(0.46 * k, 0.32 * k, 0.062 * k, C.buoyancy_yellow, SATIN, 0.012 * k).pop();
  g.at(...T(0, 0, 0.1504)).box(0.12 * k, 0.2 * k, 0.001 * k, C.graphite, SATIN, 0.0005 * k).pop();
  g.at(...T(0.2315, 0, 0.13)).box(0.002 * k, 0.03 * k, 0.006 * k, C.green, GLOW, 0.001).pop();
  // vertical thruster ports through the block
  for (const x of [-0.165, 0.165]) {
    g.at(...T(x, 0, 0.119)).cyl(0.05 * k, 0.066 * k, C.anod, SATIN, { bev: 0.004 * k }).pop();
    g.at(...T(x, 0, 0.1535)).cyl(0.013 * k, 0.004 * k, C.alu, METAL).pop();
    g.ring([...Array(20).keys()].map((i) => { const a = (i / 20) * Math.PI * 2; return T(x + Math.cos(a) * 0.04, Math.sin(a) * 0.04, 0.1525); }));
    g.edge(T(x - 0.045, 0, 0.1525), T(x + 0.045, 0, 0.1525));
    g.edge(T(x, -0.045, 0.1525), T(x, 0.045, 0.1525));
  }
  // pressure bottle along X with flanges, acrylic dome and camera
  g.push(mul(translation(...T(-0.02, 0, 0)), Z2X)).cyl(0.06 * k, 0.33 * k, C.shell, SATIN, { bev: 0.006 * k }).pop();
  g.push(mul(translation(...T(0.14, 0, 0)), Z2X)).cyl(0.064 * k, 0.014 * k, C.alu, METAL, { bev: 0.002 * k }).pop();
  g.push(mul(translation(...T(-0.185, 0, 0)), Z2X)).cyl(0.064 * k, 0.018 * k, C.alu, METAL, { bev: 0.003 * k }).pop();
  g.push(mul(translation(...T(0.147, 0, 0)), Z2X)).dome(0.057 * k, C.glass, GLASS, 10).pop();
  g.push(mul(translation(...T(0.166, 0, 0)), Z2X)).cyl(0.018 * k, 0.02 * k, C.anod, SATIN).pop();
  g.push(mul(translation(...T(0.177, 0, 0)), Z2X)).cyl(0.011 * k, 0.003 * k, C.lens, [1, 0.35], { bev: 0 }).pop();
  for (const [y, z] of [[0.026, 0.02], [-0.026, 0.02], [0, -0.03]]) g.push(mul(translation(...T(-0.204, y, z)), Z2X)).cyl(0.007 * k, 0.02 * k, C.anod, SATIN).pop();
  for (const x of [-0.1, 0.08]) g.at(...T(x, 0, -0.082)).box(0.026 * k, 0.07 * k, 0.04 * k, C.anod, SATIN, 0.005 * k).pop();
  // vectored horizontal thrusters (35° shrouded ducts in the side frames)
  for (const [x, y, yaw] of [[0.16, 0.178, 35], [0.16, -0.178, -35], [-0.16, 0.178, -35], [-0.16, -0.178, 35]]) {
    g.push(mul(translation(...T(x, y, -0.025)), catalogRpy([0, 90, yaw])));
    g.cyl(0.054 * k, 0.076 * k, C.graphite, SATIN, { bev: 0.006 * k });
    g.at(0, 0, 0.0385 * k).cyl(0.045 * k, 0.002 * k, C.anod, SATIN, { bev: 0 }).pop();
    g.at(0, 0, 0.041 * k).cyl(0.012 * k, 0.004 * k, C.alu, METAL).pop();
    g.at(0, 0, -0.043 * k).cyl(0.02 * k, 0.012 * k, C.alu, METAL).pop();
    g.ring([...Array(20).keys()].map((i) => { const a = (i / 20) * Math.PI * 2; return [Math.cos(a) * 0.045 * k, Math.sin(a) * 0.045 * k, 0.04 * k]; }));
    for (let i = 0; i < 3; i++) { const a = (i / 3) * Math.PI * 2 + 0.4; g.edge([0, 0, 0.0405 * k], [Math.cos(a) * 0.044 * k, Math.sin(a) * 0.044 * k, 0.0405 * k]); }
    g.pop();
    g.rod(T(x + Math.sign(x) * 0.035, y, -0.025), T(Math.sign(x) * 0.24, y, -0.025), 0.006 * k, C.anod, SATIN);
  }
  // twin forward lumen lights resting on the front crossbar
  for (const y of [0.11, -0.11]) {
    g.push(mul(translation(...T(0.246, y, -0.085)), Z2X)).cyl(0.017 * k, 0.03 * k, C.anod, SATIN, { bev: 0.003 * k }).pop();
    for (const dx of [-0.008, 0, 0.008]) g.ring([...Array(16).keys()].map((i) => { const a = (i / 16) * Math.PI * 2; return T(0.246 + dx, y + Math.cos(a) * 0.0172, -0.085 + Math.sin(a) * 0.0172); }));
    g.push(mul(translation(...T(0.262, y, -0.085)), Z2X)).cyl(0.013 * k, 0.003 * k, C.white, GLOW, { bev: 0 }).pop();
  }
  // tether termination with a safety-orange strain relief
  g.push(mul(translation(...T(-0.2, 0, 0.158)), rotY(-90 * DEG))).cone(0.009 * k, 0.004 * k, 0.07 * k, C.safety_orange, SATIN, { n: 14 }).pop();
  g.at(...T(-0.2, 0, 0.154)).box(0.03 * k, 0.03 * k, 0.008 * k, C.alu, METAL, 0.003 * k).pop();
  out.rotors = [];
  out.supports = [
    { box: [T(-0.23, -0.16, 0.088), T(0.23, 0.16, 0.15)] },
    ...[[-0.18, -0.115], [-0.18, 0.085], [0.18, -0.115], [0.18, 0.085]].map(([y, z]) => ({ seg: [T(-0.255, y, z), T(0.255, y, z)], r: tube })),
  ];
  out.bounds = [T(-0.29, -0.27, -0.14), T(0.29, 0.27, 0.16)];
}

function generic(g, s, out) {
  g.at(0, 0, 0.06 * s).box(0.8 * s, 0.5 * s, 0.12 * s, C.graphite, SATIN).pop();
  g.at(0, 0, 0.125 * s).box(0.7 * s, 0.42 * s, 0.01 * s, C.shell, SATIN).pop();
  out.supports = [{ box: [[-0.35 * s, -0.21 * s, 0.12 * s], [0.35 * s, 0.21 * s, 0.13 * s]] }];
  out.bounds = [[-0.4 * s, -0.25 * s, 0], [0.4 * s, 0.25 * s, 0.13 * s]];
}

// Rotor: two-blade prop (opaque) built around the local origin.
export function buildProp(r, axis) {
  const g = new Geo();
  if (axis === 'x') g.push(Z2X);
  for (const sgn of [1, -1]) {
    g.push(rotZ(sgn > 0 ? 0 : Math.PI));
    const m = ident();
    m.set([0, 1, 0, 0, 0, 0, 1, 0, 1, 0, 0, 0, 0, 0, 0, 1]);
    g.push(m);
    g.loft(() => airfoil(0.14, 6).map(([x, y]) => [x * 0.9, y]), [{ z: r * 0.12, s: r * 0.2 }, { z: r * 0.5, s: r * 0.24 }, { z: r * 0.98, s: r * 0.1, dx: -r * 0.02 }], C.carbon, SATIN, { smooth: true, edgeRings: [] });
    g.pop();
    g.pop();
  }
  g.cyl(r * 0.1, r * 0.06, C.alu, METAL);
  return g;
}

const discPt = (axis) => (a, rr, h = 0) => (axis === 'x' ? [h, Math.cos(a) * rr, Math.sin(a) * rr] : [Math.cos(a) * rr, Math.sin(a) * rr, h]);

export function buildDisc(r, axis) {
  const f = new FillBatch(), L = new LineBatch();
  const n = 48;
  const P = discPt(axis);
  for (let i = 0; i < n; i++) {
    const a0 = (i / n) * Math.PI * 2, a1 = ((i + 1) / n) * Math.PI * 2;
    f.tri([0, 0, 0], P(a0, r), P(a1, r), [0.75, 0.82, 0.9, 0.05], [0.75, 0.82, 0.9, 0.13], [0.75, 0.82, 0.9, 0.13]);
  }
  const arcs = [];
  for (const base of [0, Math.PI]) {
    const pts = [], cols = [];
    for (let i = 0; i <= 14; i++) { const a = base + (i / 14) * 1.1; pts.push(P(a, r * 0.93)); cols.push([0.85, 0.92, 1, (i / 14) * 0.55]); }
    arcs.push([pts, cols]);
  }
  for (const [pts, cols] of arcs) L.poly(pts, cols, 1.4);
  const rim = [];
  for (let i = 0; i <= n; i++) rim.push(P((i / n) * Math.PI * 2, r));
  L.poly(rim, [0.7, 0.78, 0.88, 0.22], 0.9);
  return { fill: f, lines: L };
}

// Tinted rotor disc (used to flag a violated keep-out).
export function buildDiscFill(r, axis, rgb) {
  const f = new FillBatch(), P = discPt(axis), n = 48;
  for (let i = 0; i < n; i++) {
    const a0 = (i / n) * Math.PI * 2, a1 = ((i + 1) / n) * Math.PI * 2;
    f.tri([0, 0, 0], P(a0, r), P(a1, r), [...rgb, 0.08], [...rgb, 0.3], [...rgb, 0.3]);
  }
  return f;
}

// Keep-out shell around a rotor disc: blade-tip rim, dashed bounding rings at
// the keep-out band limits, vertical ticks, and (when violated) a faint band.
export function buildKeepout(r, axis, ko, rgb, violated = false) {
  const L = new LineBatch(), F = new FillBatch(), P = discPt(axis), n = 64;
  const lo = ko?.[0] ?? KEEPOUT[0] * r, hi = ko?.[1] ?? KEEPOUT[1] * r;
  const ringAt = (h, rr, a, w, style) => {
    const pts = [];
    for (let i = 0; i <= n; i++) pts.push(P((i / n) * Math.PI * 2, rr, h));
    L.poly(pts, [...rgb, a], w, style);
  };
  ringAt(0, r, violated ? 0.95 : 0.55, violated ? 2 : 1.1, 0);
  ringAt(lo, r, violated ? 0.8 : 0.32, violated ? 1.4 : 0.9, 1);
  ringAt(hi, r, violated ? 0.8 : 0.32, violated ? 1.4 : 0.9, 1);
  for (let i = 0; i < 12; i++) {
    const a = (i / 12) * Math.PI * 2;
    L.seg(P(a, r, lo), P(a, r, hi), [...rgb, violated ? 0.7 : 0.26], [...rgb, violated ? 0.7 : 0.26], violated ? 1.3 : 0.9);
  }
  if (violated) {
    for (let i = 0; i < n; i++) {
      const a0 = (i / n) * Math.PI * 2, a1 = ((i + 1) / n) * Math.PI * 2;
      F.quad(P(a0, r, lo), P(a1, r, lo), P(a1, r, hi), P(a0, r, hi), [...rgb, 0.1], [...rgb, 0.1], [...rgb, 0.03], [...rgb, 0.03]);
    }
  }
  return { lines: L, fill: F };
}

// Server-side rotor clearance rule, mirrored for display: does the part body
// or its mounting mast (part -> nearest support point) cut the rotor disc?
export function rotorStrike(p, half, at, rotor) {
  const [ax, u, v] = rotor.axis === 'x' ? [0, 1, 2] : [2, 0, 1];
  const hub = rotor.pos;
  const lo = rotor.keepout[0] + hub[ax], hi = rotor.keepout[1] + hub[ax];
  if (p[ax] + half[ax] >= lo && p[ax] - half[ax] <= hi && Math.hypot(p[u] - hub[u], p[v] - hub[v]) < rotor.r + 0.75 * Math.hypot(half[u], half[v])) return 'body';
  if (!at) return null;
  let x;
  if (p[ax] === at[ax]) {
    if (p[ax] !== hub[ax]) return null;
    const ab = sub(at, p), t = Math.min(Math.max(dot(sub(hub, p), ab) / (dot(ab, ab) || 1), 0), 1);
    x = add(p, scale(ab, t));
  } else {
    const t = (hub[ax] - p[ax]) / (at[ax] - p[ax]);
    if (t < 0 || t > 1) return null;
    x = add(p, scale(sub(at, p), t));
  }
  return Math.hypot(x[u] - hub[u], x[v] - hub[v]) < rotor.r + 0.006 ? 'mast' : null;
}

// ---------- parts (body in part frame, sensors look along +X unless noted) ----------
const PART_PRESET = {
  compute_box(g) {
    g.box(0.1, 0.075, 0.026, C.anod, SATIN, 0.005);
    for (let i = 0; i < 9; i++) g.at(0, -0.032 + i * 0.008, 0.019).box(0.092, 0.0024, 0.012, C.alu, METAL, 0.0006, { sharp: false, edgeRings: [3] }).pop();
    g.at(0.0505, 0.022, 0.002).box(0.002, 0.012, 0.005, C.white, GLOW, 0.0005).pop();
    for (let i = 0; i < 3; i++) g.at(0.0505, -0.02 + i * 0.01, -0.003).box(0.003, 0.007, 0.004, C.alu, METAL, 0.0005).pop();
    return [0.05, 0.038, 0.025];
  },
  flight_controller(g) {
    g.box(0.046, 0.046, 0.02, C.bone, SATIN, 0.006);
    g.at(0, 0, 0.0105).box(0.034, 0.034, 0.002, C.anod, SATIN, 0.004).pop();
    g.at(-0.001, 0, 0.012).box(0.028, 0.004, 0.0015, C.white, GLOW, 0.0004).pop();
    g.push(mul(translation(0.009, 0.004, 0.012), rotZ(-40 * DEG))).box(0.009, 0.003, 0.0015, C.white, GLOW, 0.0004).pop();
    g.push(mul(translation(0.009, -0.004, 0.012), rotZ(40 * DEG))).box(0.009, 0.003, 0.0015, C.white, GLOW, 0.0004).pop();
    for (const y of [-0.016, -0.008, 0, 0.008, 0.016]) g.at(-0.0235, y, -0.004).box(0.003, 0.005, 0.006, C.alu, METAL, 0.0005).pop();
    return [0.023, 0.023, 0.012];
  },
  // Low-profile precision survey puck on a collar; the mount builder adds the mast.
  gnss(g) {
    g.at(0, 0, -0.0085).cyl(0.017, 0.005, C.alu, METAL, { bev: 0.0008 }).pop();
    g.at(0, 0, -0.0048).cyl(0.027, 0.0034, C.anod, SATIN, { bev: 0.0008 }).pop();
    g.at(0, 0, 0.0005).cyl(0.032, 0.0072, C.bone, SATIN, { bev: 0.0024 }).pop();
    g.at(0, 0, 0.0041).cone(0.0298, 0.019, 0.0044, C.white, SATIN, { n: 24 }).pop();
    g.at(0.006, 0, 0.0088).box(0.012, 0.0028, 0.0008, C.anod, SATIN, 0.0003).pop();
    g.push(mul(translation(0.0132, 0, 0.0088), rotZ(45 * DEG))).box(0.0042, 0.0042, 0.0008, C.anod, SATIN, 0.0003).pop();
    g.at(-0.019, 0.012, 0.0062).box(0.0034, 0.0034, 0.0012, C.green, GLOW, 0.0004).pop();
    return [0.032, 0.032, 0.011];
  },
  mcu_node(g) {
    g.box(0.056, 0.036, 0.0025, C.pcb, SATIN, 0.002);
    g.at(0.002, 0, 0.0025).box(0.014, 0.014, 0.0025, C.carbon, SATIN, 0.001).pop();
    g.at(-0.016, 0.008, 0.0022).box(0.008, 0.006, 0.002, C.carbon, SATIN, 0.0006).pop();
    g.at(0.026, 0, 0.003).box(0.008, 0.011, 0.004, C.alu, METAL, 0.0008).pop();
    for (let i = 0; i < 8; i++) g.at(-0.021 + i * 0.006, -0.015, 0.0035).box(0.0018, 0.0018, 0.005, C.copper, METAL, 0.0003, { sharp: false, edgeRings: [] }).pop();
    g.at(-0.012, -0.002, 0.002).box(0.004, 0.003, 0.0015, C.white, GLOW, 0.0004).pop();
    return [0.028, 0.018, 0.004];
  },
  camera(g) {
    g.at(-0.004, 0, 0).box(0.03, 0.034, 0.03, C.carbon, SATIN, 0.005).pop();
    g.push(mul(translation(0.011, 0, 0), Z2X)).cyl(0.012, 0.02, C.anod, SATIN, { bev: 0.002 }).pop();
    g.push(mul(translation(0.0215, 0, 0), Z2X)).cyl(0.0095, 0.002, C.glass, [1, 0.12], { bev: 0 }).pop();
    g.push(mul(translation(0.0215, 0, 0), Z2X)).cyl(0.004, 0.0024, C.lens, [1, 0.35], { bev: 0 }).pop();
    for (const y of [0.02, -0.02]) g.at(-0.004, y, 0.004).box(0.018, 0.003, 0.034, C.alu, METAL, 0.001).pop();
    return [0.02, 0.022, 0.02];
  },
  lidar(g) {
    g.at(0, 0, -0.012).cyl(0.034, 0.016, C.anod, SATIN, { bev: 0.003 }).pop();
    g.at(0, 0, 0.004).cyl(0.031, 0.016, C.glass, [1, 0.05], { bev: 0 }).pop();
    g.at(0, 0, 0.017).cyl(0.033, 0.01, C.bone, SATIN, { bev: 0.003 }).pop();
    g.at(0.031, 0, 0.004).box(0.003, 0.012, 0.006, [0.5, 0.75, 0.9], GLOW, 0.001).pop();
    return [0.034, 0.034, 0.022];
  },
  sonar(g) {
    g.push(Z2X);
    g.cyl(0.024, 0.022, C.anod, SATIN, { bev: 0.003 });
    g.at(0, 0, 0.0115).cyl(0.019, 0.002, [0.3, 0.33, 0.37], METAL, { bev: 0 }).pop();
    for (const r of [0.006, 0.012]) g.ring([...Array(24).keys()].map((i) => [Math.cos((i / 24) * Math.PI * 2) * r, Math.sin((i / 24) * Math.PI * 2) * r, 0.0126]));
    g.pop();
    return [0.012, 0.024, 0.024];
  },
  imu(g) {
    g.box(0.03, 0.03, 0.013, C.alu, METAL, 0.003);
    g.at(0, 0, 0.0068).box(0.022, 0.022, 0.001, C.anod, SATIN, 0.002).pop();
    g.at(0.004, 0, 0.0078).box(0.012, 0.003, 0.0008, C.white, GLOW, 0.0003).pop();
    for(const sign of [-1,1]) g.push(mul(translation(.006,sign*.003,.0078),rotZ(-sign*40*DEG))).box(.009,.002,.0008,C.white,GLOW,.0003).pop();
    return [0.015, 0.015, 0.007];
  },
  radio(g) {
    g.box(0.04, 0.026, 0.012, C.anod, SATIN, 0.003);
    g.at(0.012, 0, 0.008).cyl(0.005, 0.006, C.alu, METAL).pop();
    g.rod([0.012, 0, 0.011], [0.012, 0, 0.14], 0.0022, C.carbon, SATIN, { n: 8 });
    g.at(0.012, 0, 0.142).sphere(0.004, C.rubber, MATTE, 6).pop();
    g.at(-0.012, 0.008, 0.0062).box(0.004, 0.004, 0.0012, C.white, GLOW, 0.0004).pop();
    return [0.02, 0.013, 0.006];
  },
  battery(g) {
    g.box(0.13, 0.052, 0.034, [0.16, 0.19, 0.24], SATIN, 0.006);
    g.box(0.06, 0.053, 0.036, C.bone, SATIN, 0.004, { sharp: false });
    g.at(-0.068, 0.01, 0.006).box(0.008, 0.008, 0.008, [0.75, 0.62, 0.2], SATIN, 0.001).pop();
    g.at(-0.068, -0.01, 0.006).box(0.008, 0.008, 0.008, C.rubber, SATIN, 0.001).pop();
    return [0.065, 0.026, 0.017];
  },
  // Dual-band helical survey antenna: clamp collar, ground plane, quadrifilar radome.
  rtk_antenna(g) {
    g.at(0, 0, -0.0365).cyl(0.0095, 0.011, C.alu, METAL, { bev: 0.0012 }).pop();
    g.at(0, 0, -0.0362).box(0.004, 0.0215, 0.006, C.anod, SATIN, 0.0008).pop();
    g.at(0, 0, -0.0295).cyl(0.022, 0.0022, C.alu, METAL, { bev: 0.0005, n: 24 }).pop();
    g.at(0, 0, -0.0262).cyl(0.0172, 0.0044, C.copper, METAL, { bev: 0.0006 }).pop();
    g.at(0, 0, 0.0015).cyl(0.0162, 0.052, C.bone, SATIN, { bev: 0.0016, n: 20 }).pop();
    g.at(0, 0, 0.0275).cone(0.0162, 0.0085, 0.0085, C.bone, SATIN).pop();
    g.at(0, 0, 0.0368).sphere(0.0052, C.white, SATIN, 8).pop();
    for (let f = 0; f < 2; f++) {
      let prev = null;
      for (let i = 0; i <= 64; i++) {
        const u = i / 64, a = f * Math.PI + u * Math.PI * 2 * 2.5;
        const pt = [Math.cos(a) * 0.0165, Math.sin(a) * 0.0165, -0.023 + u * 0.048];
        if (prev) g.edge(prev, pt);
        prev = pt;
      }
    }
    return [0.022, 0.022, 0.042];
  },
  // Hemispherical 360° 3D LiDAR: anodised base, seam ring, optical dome.
  lidar_dome(g) {
    g.at(0, 0, -0.0175).cyl(0.033, 0.025, C.anod, SATIN, { bev: 0.0028, n: 24 }).pop();
    for (let i = 0; i < 4; i++) g.ring([...Array(24).keys()].map((j) => { const a = (j / 24) * Math.PI * 2; return [Math.cos(a) * 0.0331, Math.sin(a) * 0.0331, -0.026 + i * 0.004]; }));
    g.at(0, 0, -0.0045).cyl(0.0318, 0.003, C.bone, SATIN, { bev: 0.0008, n: 24 }).pop();
    g.at(0, 0, -0.003).dome(0.0292, C.glass, [1, 0.06], 10).pop();
    g.at(0, 0, 0.0262).cyl(0.006, 0.0012, C.anod, SATIN, { bev: 0 }).pop();
    g.at(0.0332, 0, -0.012).box(0.0016, 0.008, 0.003, C.cyan, GLOW, 0.0005).pop();
    g.push(mul(translation(-0.034, 0, -0.019), rotY(-90 * DEG))).cyl(0.0045, 0.008, C.rubber, MATTE).pop();
    return [0.033, 0.033, 0.03];
  },
  // Belly optical-flow camera + time-of-flight rangefinder, both looking down (-Z).
  optical_flow(g) {
    g.at(0, 0, 0.005).box(0.036, 0.032, 0.0018, C.pcb, SATIN, 0.0012).pop();
    for (const [x, y] of [[0.015, 0.013], [-0.015, 0.013], [0.015, -0.013], [-0.015, -0.013]]) g.at(x, y, 0.0062).cyl(0.0021, 0.0006, C.copper, METAL, { bev: 0, n: 12 }).pop();
    g.at(-0.006, 0, 0.0005).box(0.0145, 0.0145, 0.0074, C.graphite, SATIN, 0.0012).pop();
    g.at(-0.006, 0, -0.0044).cyl(0.0056, 0.0026, C.anod, SATIN, { bev: 0.0004 }).pop();
    g.at(-0.006, 0, -0.0062).cyl(0.0042, 0.0012, C.glass, [1, 0.12], { bev: 0 }).pop();
    g.at(-0.006, 0, -0.0066).cyl(0.0018, 0.0006, C.lens, [1, 0.35], { bev: 0 }).pop();
    g.at(0.009, 0, 0.0018).box(0.011, 0.0068, 0.0046, C.carbon, SATIN, 0.0008).pop();
    g.at(0.0065, 0, -0.0007).box(0.0022, 0.0022, 0.0006, [1, 0.42, 0.42], GLOW, 0.0002).pop();
    g.at(0.0115, 0, -0.0007).box(0.0026, 0.0026, 0.0006, C.glass, [1, 0.1], 0.0002).pop();
    g.at(0.016, -0.011, 0.0068).box(0.0022, 0.0022, 0.0008, C.green, GLOW, 0.0003).pop();
    return [0.018, 0.016, 0.008];
  },
  // Two-axis EO/IR gimbal: damped top plate, yaw motor, pitch yoke, ball pod
  // with a germanium thermal window and a visible-band lens.
  thermal_gimbal(g) {
    g.at(0, 0, 0.0308).box(0.03, 0.05, 0.0045, C.alu, METAL, 0.0012).pop();
    for (const [x, y] of [[0.011, 0.02], [-0.011, 0.02], [0.011, -0.02], [-0.011, -0.02]]) g.at(x, y, 0.0262).sphere(0.0034, C.rubber, MATTE, 6).pop();
    g.at(0, 0, 0.0215).cyl(0.0125, 0.0085, C.anod, SATIN, { bev: 0.0012 }).pop();
    g.at(0, 0, 0.0158).box(0.014, 0.058, 0.0042, C.alu, METAL, 0.0012).pop();
    for (const y of [0.0268, -0.0268]) {
      g.at(0, y, 0.0035).box(0.013, 0.0038, 0.025, C.alu, METAL, 0.001).pop();
      g.push(mul(translation(0, y * 0.95, -0.008), Z2Y)).cyl(0.0088, 0.0058, C.anod, SATIN, { bev: 0.001 }).pop();
    }
    g.at(0, 0, -0.008).sphere(0.0226, C.graphite, SATIN, 12).pop();
    g.push(mul(translation(0.0185, 0, -0.008), Z2X)).cyl(0.0152, 0.008, C.anod, SATIN, { bev: 0.0014 }).pop();
    g.push(mul(translation(0.0232, 0.0058, -0.008), Z2X)).cyl(0.0075, 0.0024, C.germanium, METAL, { bev: 0.0004 }).pop();
    g.push(mul(translation(0.0232, -0.0078, -0.008), Z2X)).cyl(0.0042, 0.0024, C.glass, [1, 0.12], { bev: 0 }).pop();
    g.push(mul(translation(0.0242, -0.0078, -0.008), Z2X)).cyl(0.0019, 0.0006, C.lens, [1, 0.35], { bev: 0 }).pop();
    g.at(0.0215, -0.0008, -0.0185).box(0.0018, 0.0026, 0.0018, C.white, GLOW, 0.0004).pop();
    return [0.028, 0.028, 0.034];
  },
};

export function buildPart(kind, def = null) {
  const g = new Geo();
  const preset = PART_PRESET[kind];
  const declared = vec3(def?.half_extents_m);
  let half, source = 'preset';
  if (manifestWins('part', kind, def, !!preset) && compilePrimitives(g, def.primitives, 1)) {
    half = declared || [0.02, 0.02, 0.02];
    source = 'manifest';
  } else if (preset) half = preset(g);
  else {
    const h = declared || [0.02, 0.015, 0.01];
    g.box(h[0] * 2, h[1] * 2, h[2] * 2, C.shell, SATIN, Math.min(...h) * 0.3);
    half = h;
  }
  // `phys` is the declared envelope used by the rotor clearance check.
  return { geo: g, half, phys: declared || half, r: Math.max(norm(half), 0.02), source };
}

// ---------- sensor volumes ----------
const LEGACY_VOLUME = { camera: 'frustum', thermal_gimbal: 'frustum', lidar: 'disc', lidar_dome: 'dome', sonar: 'cone', optical_flow: 'downward_beam', imu: 'axes' };
const DEFAULT_FOV = { frustum: 60, disc: 360, cone: 30, dome: 360, downward_beam: 42, axes: 90 };
const DEFAULT_RANGE = { frustum: 0.5, disc: 0.8, cone: 0.5, dome: 0.8, downward_beam: 0.5, axes: 0.18 };

// Volume kind + fov/range for a mounted part (rig override > manifest > legacy default).
export function sensorSpec(part, def) {
  const sv = def && 'sensor_volume' in def ? def.sensor_volume : undefined;
  const kind = sv === undefined ? LEGACY_VOLUME[part.kind] || null : sv?.kind || null;
  if (!kind) return null;
  const fov = pos(part.fov_deg) ? part.fov_deg : pos(sv?.default_fov_deg) ? sv.default_fov_deg : DEFAULT_FOV[kind] ?? 60;
  const range = pos(part.range_m) ? part.range_m : pos(sv?.default_range_m) ? sv.default_range_m : DEFAULT_RANGE[kind] ?? 0.5;
  const el = Array.isArray(sv?.elevation_deg) && count(sv.elevation_deg) === 2 && sv.elevation_deg.every(finite) ? sv.elevation_deg : [-7, 52];
  return { kind, fov: Math.min(fov, 360), range, elev: [Math.max(-89, Math.min(el[0], el[1])), Math.min(89, Math.max(el[0], el[1]))] };
}

const FRUSTUM_ORIGIN = { camera: [0.022, 0, 0], thermal_gimbal: [0.026, 0, -0.008] };
const FRUSTUM_ASPECT = { camera: 0.75, thermal_gimbal: 0.8 };

// Sensor volume in the part frame (metres).
export function buildSensor(part, rgb, spec, half = [0.02, 0.02, 0.02]) {
  if (!spec) return null;
  const fov = spec.fov * DEG, range = spec.range;
  const f = new FillBatch(), L = new LineBatch();
  const c = (a) => [rgb[0], rgb[1], rgb[2], a];
  switch (spec.kind) {
    case 'frustum': return frustum(f, L, c, fov, range, FRUSTUM_ORIGIN[part.kind] || [half[0], 0, 0], FRUSTUM_ASPECT[part.kind] || 0.75);
    case 'disc': return discVolume(f, L, c, fov, range);
    case 'cone': return beamCone(f, L, c, fov, range, false);
    case 'dome': return domeVolume(f, L, c, fov, range, spec.elev, part.kind === 'lidar_dome' ? [0, 0, -0.003] : [0, 0, 0]);
    case 'downward_beam': return downBeam(f, L, c, fov, range, part.kind === 'optical_flow' ? [-0.006, 0, -0.0068] : [0, 0, -half[2]], part.kind === 'optical_flow' ? [0.0065, 0, -0.001] : [0, 0, -half[2]]);
    default: return null;
  }
}

function frustum(f, L, c, fov, range, o, aspect) {
  const h = Math.tan(Math.min(fov, 170 * DEG) / 2) * range, v = h * aspect;
  const q = [[o[0] + range, h, o[2] + v], [o[0] + range, -h, o[2] + v], [o[0] + range, -h, o[2] - v], [o[0] + range, h, o[2] - v]];
  for (let i = 0; i < 4; i++) {
    const a = q[i], b = q[(i + 1) % 4];
    f.tri(o, a, b, c(0.1), c(0.025), c(0.025));
    L.seg(o, a, c(0.7), c(0.12), 1.1);
  }
  L.poly([...q, q[0]], c(0.45), 1.1);
  const mid = q.map((p) => [o[0] + (p[0] - o[0]) * 0.5, o[1] + (p[1] - o[1]) * 0.5, o[2] + (p[2] - o[2]) * 0.5]);
  L.poly([...mid, mid[0]], c(0.22), 0.9);
  f.quad(q[0], q[1], q[2], q[3], c(0.018));
  return { fill: f, lines: L, anim: null, range };
}

function discVolume(f, L, c, fov, range) {
  const full = fov >= 300 * DEG;
  if (fov <= 60 * DEG && !full) return beamCone(f, L, c, fov, range, true);
  const a0 = full ? 0 : -fov / 2, a1 = full ? Math.PI * 2 : fov / 2, n = 72;
  for (let i = 0; i < n; i++) {
    const p = a0 + ((a1 - a0) * i) / n, q = a0 + ((a1 - a0) * (i + 1)) / n;
    f.tri([0, 0, 0.004], [Math.cos(p) * range, Math.sin(p) * range, 0.004], [Math.cos(q) * range, Math.sin(q) * range, 0.004], c(0.05), c(0.008), c(0.008));
  }
  for (const fr of [0.33, 0.66, 1]) {
    const pts = [];
    for (let i = 0; i <= n; i++) { const p = a0 + ((a1 - a0) * i) / n; pts.push([Math.cos(p) * range * fr, Math.sin(p) * range * fr, 0.004]); }
    L.poly(pts, c(fr === 1 ? 0.6 : 0.18), fr === 1 ? 1.2 : 0.8);
  }
  for (let i = 0; i < (full ? 12 : 6); i++) {
    const p = a0 + ((a1 - a0) * i) / (full ? 12 : 5);
    L.seg([0, 0, 0.004], [Math.cos(p) * range, Math.sin(p) * range, 0.004], c(0.14), c(0.02), 0.8);
  }
  const sweep = new FillBatch();
  const sw = 0.5;
  for (let i = 0; i < 10; i++) {
    const p = -sw * (i / 10), q = -sw * ((i + 1) / 10);
    sweep.tri([0, 0, 0.005], [Math.cos(p) * range, Math.sin(p) * range, 0.005], [Math.cos(q) * range, Math.sin(q) * range, 0.005], c(0.32 * (1 - i / 10)), c(0.32 * (1 - i / 10)), c(0.32 * (1 - (i + 1) / 10)));
  }
  return { fill: f, lines: L, sweep, anim: full ? 'spin' : 'scan', range, a0, a1 };
}

// Translucent spherical zone between the elevation limits, latitude rings,
// longitude ribs, and a ribbon spanning the elevation band that sweeps in azimuth.
function domeVolume(f, L, c, fov, range, elev, o) {
  const full = fov >= 300 * DEG;
  const a0 = full ? 0 : -fov / 2, a1 = full ? Math.PI * 2 : fov / 2;
  const e0 = elev[0] * DEG, e1 = elev[1] * DEG;
  const nA = 48, nE = 7;
  const P = (az, el, r = range) => [o[0] + Math.cos(el) * Math.cos(az) * r, o[1] + Math.cos(el) * Math.sin(az) * r, o[2] + Math.sin(el) * r];
  const A = (i) => a0 + ((a1 - a0) * i) / nA, E = (j) => e0 + ((e1 - e0) * j) / nE;
  for (let i = 0; i < nA; i++) {
    for (let j = 0; j < nE; j++) {
      const k0 = 0.05 - 0.035 * (j / nE), k1 = 0.05 - 0.035 * ((j + 1) / nE);
      f.quad(P(A(i), E(j)), P(A(i + 1), E(j)), P(A(i + 1), E(j + 1)), P(A(i), E(j + 1)), c(k0), c(k0), c(k1), c(k1));
    }
  }
  const lat = [e0, e1, (e0 + e1) / 2];
  if (e0 < 0 && e1 > 0) lat.push(0);
  for (const el of lat) {
    const pts = [];
    for (let i = 0; i <= nA; i++) pts.push(P(A(i), el));
    L.poly(pts, c(el === e0 || el === e1 ? 0.55 : 0.2), el === e0 || el === e1 ? 1.2 : 0.8);
  }
  const ribs = full ? 12 : 6;
  for (let i = 0; i <= ribs - (full ? 1 : 0); i++) {
    const az = a0 + ((a1 - a0) * i) / ribs, pts = [];
    for (let j = 0; j <= 16; j++) pts.push(P(az, e0 + ((e1 - e0) * j) / 16));
    L.poly(pts, c(0.22), 0.8);
    L.seg(o, P(az, e0), c(0.12), c(0.02), 0.7);
  }
  const sweep = new FillBatch(), sw = 0.42, nS = 8, nB = 10;
  for (let i = 0; i < nS; i++) {
    const p = -sw * (i / nS), q = -sw * ((i + 1) / nS), ka = 0.3 * (1 - i / nS), kb = 0.3 * (1 - (i + 1) / nS);
    for (let j = 0; j < nB; j++) {
      const ea = e0 + ((e1 - e0) * j) / nB, eb = e0 + ((e1 - e0) * (j + 1)) / nB;
      sweep.quad(P(p, ea), P(q, ea), P(q, eb), P(p, eb), c(ka), c(kb), c(kb), c(ka));
    }
  }
  return { fill: f, lines: L, sweep, anim: full ? 'spin' : 'scan', range, a0, a1 };
}

// Downward (-Z) pyramid for an optical-flow camera plus the rangefinder laser line.
function downBeam(f, L, c, fov, range, o, laser) {
  const h = Math.tan(Math.min(fov, 170 * DEG) / 2) * range, z = o[2] - range;
  const q = [[o[0] + h, h, z], [o[0] - h, h, z], [o[0] - h, -h, z], [o[0] + h, -h, z]];
  for (let i = 0; i < 4; i++) {
    const a = q[i], b = q[(i + 1) % 4];
    f.tri(o, a, b, c(0.1), c(0.022), c(0.022));
    L.seg(o, a, c(0.62), c(0.1), 1.05);
  }
  L.poly([...q, q[0]], c(0.45), 1.1);
  const mid = q.map((p) => [o[0] + (p[0] - o[0]) * 0.5, o[1] + p[1] * 0.5, o[2] + (p[2] - o[2]) * 0.5]);
  L.poly([...mid, mid[0]], c(0.2), 0.9);
  f.quad(q[0], q[1], q[2], q[3], c(0.02));
  const red = [1, 0.42, 0.42];
  const hit = [laser[0], laser[1], laser[2] - range];
  L.seg(laser, hit, [...red, 0.95], [...red, 0.55], 1.6);
  const s = Math.max(range * 0.035, 0.01);
  L.seg([hit[0] - s, hit[1], hit[2]], [hit[0] + s, hit[1], hit[2]], [...red, 0.9], [...red, 0.9], 1.4);
  L.seg([hit[0], hit[1] - s, hit[2]], [hit[0], hit[1] + s, hit[2]], [...red, 0.9], [...red, 0.9], 1.4);
  const ring = new LineBatch(), t = Math.tan(Math.min(fov, 170 * DEG) / 2);
  ring.poly([[t, t, -1], [-t, t, -1], [-t, -t, -1], [t, -t, -1], [t, t, -1]], c(0.9), 1.3);
  return { fill: f, lines: L, ring, ringOrigin: o, anim: 'pulse', range };
}

function beamCone(f, L, c, fov, range, solid) {
  const r = Math.tan(fov / 2) * range, n = 36, o = [0.012, 0, 0];
  const P = (a, x, rr) => [x, Math.cos(a) * rr, Math.sin(a) * rr];
  for (let i = 0; i < n; i++) {
    const a = (i / n) * Math.PI * 2, b = ((i + 1) / n) * Math.PI * 2;
    f.tri(o, P(a, o[0] + range, r), P(b, o[0] + range, r), c(solid ? 0.12 : 0.09), c(0.015), c(0.015));
  }
  const rim = [];
  for (let i = 0; i <= n; i++) rim.push(P((i / n) * Math.PI * 2, o[0] + range, r));
  L.poly(rim, c(0.5), 1.1);
  for (let i = 0; i < 4; i++) L.seg(o, P((i / 4) * Math.PI * 2 + Math.PI / 4, o[0] + range, r), c(0.6), c(0.12), 1);
  // unit ring one metre from the apex: scaling by x places it on the cone at distance x
  const ring = new LineBatch();
  const unitRing = [];
  for (let i = 0; i <= n; i++) unitRing.push(P((i / n) * Math.PI * 2, 1, Math.tan(fov / 2)));
  ring.poly(unitRing, c(0.9), 1.3);
  return { fill: f, lines: L, ring, ringOrigin: o, anim: 'pulse', range };
}

// ---------- supports: attach each part to the nearest chassis surface ----------
function closestOnBox(p, b) {
  return [Math.min(Math.max(p[0], b[0][0]), b[1][0]), Math.min(Math.max(p[1], b[0][1]), b[1][1]), Math.min(Math.max(p[2], b[0][2]), b[1][2])];
}
function closestOnSeg(p, s, r) {
  const ab = sub(s[1], s[0]);
  const t = Math.min(Math.max(dot(sub(p, s[0]), ab) / (dot(ab, ab) || 1), 0), 1);
  const c = add(s[0], scale(ab, t));
  const d = sub(p, c), n = norm(d);
  return n <= r ? p : add(c, scale(d, r / n));
}

export function attachPoint(p, supports) {
  let best = null, bd = Infinity;
  for (const s of supports || []) {
    const c = s.box ? closestOnBox(p, s.box) : closestOnSeg(p, s.seg, s.r);
    const d = norm(sub(p, c));
    if (d < bd) { bd = d; best = c; }
  }
  return best ? { point: best, d: bd } : null;
}

// One crisp mast per offset part: carbon tube from a collar under the part
// down/over to an aluminium base clamp on the deck, arm or masthead.
export function buildMounts(parts, supports, halves) {
  const g = new Geo();
  for (const part of parts || []) {
    const p = part.mount_xyz_m || [0, 0, 0];
    const at = attachPoint(p, supports);
    if (!at) continue;
    const half = halves[part.part_id] || [0.02, 0.02, 0.02];
    const reach = Math.min(...half);
    if (at.d <= reach + 0.006) continue;
    const dir = unit(sub(at.point, p));
    const start = add(p, scale(dir, reach * 0.92));
    const end = at.point;
    const len = norm(sub(end, start));
    const r = 0.0042;
    g.rod(start, end, r, C.carbon, SATIN, { n: 12 });
    const cl = Math.min(0.007, len * 0.25);
    g.rod(start, add(start, scale(dir, cl)), r * 1.75, C.alu, METAL, { n: 14, bev: r * 0.25 });
    g.rod(sub(end, scale(dir, cl * 1.1)), end, r * 2.2, C.alu, METAL, { n: 14, bev: r * 0.3 });
    g.rod(sub(end, scale(dir, cl * 1.45)), sub(end, scale(dir, cl * 1.1)), r * 1.6, C.anod, SATIN, { n: 14 });
  }
  return g;
}

// ---------- UxV review overlays (body frame, metres) ----------
// Agent DRC sensor / sky cones, magnetic keep-out measurement lines and Rev N -> Rev N+1
// movement arrows. Built once per run into batches; nothing here animates.

function perp(a) {
  const ref = Math.abs(a[2]) < 0.9 ? [0, 0, 1] : [1, 0, 0];
  const u = unit(cross(ref, a));
  return [u, cross(a, u)];
}

// Cone of `halfDeg` around the unit `axis` from `origin`, slant length `range`:
// translucent fan + rim / mid rings + eight generatrix lines. `strong` for DRC findings.
export function buildConeVolume(fill, lines, origin, axis, halfDeg, range, rgb, strong = false) {
  const a = unit(axis), [u, v] = perp(a);
  const th = Math.min(Math.max(halfDeg, 1), 89) * DEG;
  const ring = (s) => {
    const h = range * s * Math.cos(th), r = range * s * Math.sin(th), pts = [];
    for (let i = 0; i <= 48; i++) {
      const q = (i / 48) * Math.PI * 2;
      pts.push(add(add(origin, scale(a, h)), add(scale(u, Math.cos(q) * r), scale(v, Math.sin(q) * r))));
    }
    return pts;
  };
  const c = (al) => [rgb[0], rgb[1], rgb[2], al];
  const rim = ring(1), mid = ring(0.55);
  for (let i = 0; i < 48; i++) fill.tri(origin, rim[i], rim[i + 1], c(strong ? 0.2 : 0.05), c(strong ? 0.06 : 0.01), c(strong ? 0.06 : 0.01));
  lines.poly(rim, c(strong ? 0.95 : 0.3), strong ? 1.6 : 1);
  lines.poly(mid, c(strong ? 0.5 : 0.14), 0.9, 1);
  for (let k = 0; k < 8; k++) lines.seg(origin, rim[k * 6], c(strong ? 0.85 : 0.3), c(strong ? 0.3 : 0.05), strong ? 1.3 : 1);
}

// Dashed measurement line a -> b with end ticks (tick length t).
export function buildMeasure(lines, a, b, rgb, t = 0.008) {
  const d = sub(b, a), L = norm(d);
  if (L < 1e-6) return;
  const [u] = perp(scale(d, 1 / L));
  const c = [rgb[0], rgb[1], rgb[2], 0.95];
  lines.seg(a, b, c, c, 1.6, 1, 0, L);
  for (const p of [a, b]) lines.seg(add(p, scale(u, -t)), add(p, scale(u, t)), c, c, 1.6);
}

// Movement vector a -> b: shaft into `lines`, cone arrowhead into `heads` (Geo mesh).
export function buildArrow(lines, heads, a, b, rgb, w = 2.2) {
  const d = sub(b, a), L = norm(d);
  if (L < 1e-6) return;
  const z = scale(d, 1 / L), [x, y] = perp(z);
  const hl = Math.min(Math.max(L * 0.32, 0.006), 0.03), base = sub(b, scale(z, hl));
  lines.seg(a, base, [rgb[0], rgb[1], rgb[2], 0.35], [rgb[0], rgb[1], rgb[2], 1], w);
  const m = ident();
  m.set([x[0], x[1], x[2], 0, y[0], y[1], y[2], 0, z[0], z[1], z[2], 0, base[0], base[1], base[2], 1]);
  heads.push(m).cone(hl * 0.42, 0, hl, rgb, GLOW, { n: 16 }).pop();
}

export { MATTE, SATIN, METAL, GLOW, Z2X, Z2Y };
