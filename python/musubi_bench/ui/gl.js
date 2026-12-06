// WebGL2 renderer core: lit CAD meshes, hologram ghosts, screen-space thick
// lines (dash + signal pulses), unlit translucent fills, a procedural metric
// ground grid and additive glow sprites. No external dependencies.

import { count, ident, normalMat } from './m3.js';

const MESH_VS = `#version 300 es
layout(location=0) in vec3 a_pos;
layout(location=1) in vec3 a_nrm;
layout(location=2) in vec3 a_col;
layout(location=3) in vec2 a_mat;
uniform mat4 u_vp, u_model;
uniform mat3 u_nmat;
out vec3 v_wpos; out vec3 v_n; out vec3 v_col; out vec2 v_mat;
void main() {
  vec4 w = u_model * vec4(a_pos, 1.0);
  v_wpos = w.xyz; v_n = u_nmat * a_nrm; v_col = a_col; v_mat = a_mat;
  gl_Position = u_vp * w;
}`;

const MESH_FS = `#version 300 es
precision highp float;
in vec3 v_wpos; in vec3 v_n; in vec3 v_col; in vec2 v_mat;
uniform vec3 u_eye, u_emis, u_holo, u_fogColor;
uniform vec4 u_tint;
uniform float u_alpha, u_fogDens, u_time, u_desat;
uniform int u_mode;
out vec4 o;
void main() {
  vec3 n = normalize(v_n);
  vec3 V = normalize(u_eye - v_wpos);
  if (dot(n, V) < 0.0) n = -n;
  float ndv = clamp(dot(n, V), 0.0, 1.0);
  float fres = pow(1.0 - ndv, 2.2);
  vec3 base = mix(v_col, u_tint.rgb, u_tint.a);
  base = mix(base, vec3(dot(base, vec3(0.3, 0.59, 0.11))) * 0.7, u_desat);
  vec3 col; float a = u_alpha;
  if (u_mode == 1) {
    float scan = 0.86 + 0.14 * step(0.5, fract(gl_FragCoord.y / 3.0));
    col = u_holo * (0.32 + 1.5 * fres) * scan;
    a = u_alpha * (0.07 + 0.62 * fres);
  } else if (u_mode == 2) {
    col = base * (0.6 + 1.1 * fres);
    a = u_alpha * (0.3 + 0.7 * fres);
  } else {
    vec3 L1 = normalize(vec3(0.42, -0.5, 0.76));
    vec3 L2 = normalize(vec3(-0.62, 0.48, 0.3));
    float d1 = max(dot(n, L1), 0.0), d2 = max(dot(n, L2), 0.0);
    float hemi = n.z * 0.5 + 0.5;
    vec3 amb = mix(vec3(0.045, 0.05, 0.058), vec3(0.16, 0.18, 0.22), hemi);
    vec3 H = normalize(L1 + V);
    float sp = pow(max(dot(n, H), 0.0), mix(18.0, 110.0, v_mat.x)) * (0.05 + 0.85 * v_mat.x);
    col = base * (amb + d1 * vec3(1.0, 0.96, 0.9) * 0.92 + d2 * vec3(0.52, 0.62, 0.78) * 0.32);
    col += sp * vec3(1.0, 0.98, 0.95) + fres * vec3(0.22, 0.3, 0.4) * 0.28;
    col += v_col * v_mat.y * 1.3 + u_emis;
  }
  float f = 1.0 - exp(-distance(u_eye, v_wpos) * u_fogDens);
  col = mix(col, u_fogColor, f * 0.88);
  o = vec4(col, a);
}`;

const LINE_VS = `#version 300 es
layout(location=0) in vec2 a_corner;
layout(location=1) in vec3 a_p0;
layout(location=2) in vec3 a_p1;
layout(location=3) in vec4 a_c0;
layout(location=4) in vec4 a_c1;
layout(location=5) in vec4 a_aux;
layout(location=6) in vec2 a_ws;
uniform mat4 u_vp, u_model;
uniform vec2 u_res;
uniform float u_dpr, u_wscale, u_cap, u_zbias;
out vec4 v_col; out float v_d; out float v_t; out float v_side; out float v_w; out float v_style; out vec3 v_wp;
void main() {
  vec4 w0 = u_model * vec4(a_p0, 1.0), w1 = u_model * vec4(a_p1, 1.0);
  vec4 c0 = u_vp * w0, c1 = u_vp * w1;
  float e0 = c0.z + c0.w, e1 = c1.z + c1.w;
  float d0 = a_aux.x, d1 = a_aux.y;
  if (e0 < 0.0 && e1 < 0.0) { gl_Position = vec4(2.0, 2.0, 2.0, 1.0); return; }
  if (e0 < 0.0) { float k = e0 / (e0 - e1); c0 = mix(c0, c1, k); d0 = mix(d0, d1, k); }
  else if (e1 < 0.0) { float k = e1 / (e1 - e0); c1 = mix(c1, c0, k); d1 = mix(d1, d0, k); }
  vec2 s0 = c0.xy / c0.w * 0.5 * u_res, s1 = c1.xy / c1.w * 0.5 * u_res;
  vec2 dir = s1 - s0;
  float L = sqrt(dot(dir, dir));
  dir = L > 1e-4 ? dir / L : vec2(1.0, 0.0);
  vec2 nr = vec2(-dir.y, dir.x);
  float w = a_ws.x * u_dpr * u_wscale + 1.0;
  float t = a_corner.x;
  vec4 c = mix(c0, c1, t);
  vec2 off = nr * a_corner.y * w * 0.5 + dir * (t * 2.0 - 1.0) * w * 0.5 * u_cap;
  c.xy += off / (0.5 * u_res) * c.w;
  c.z -= u_zbias * c.w;
  gl_Position = c;
  v_col = mix(a_c0, a_c1, t); v_d = mix(d0, d1, t); v_t = mix(a_aux.z, a_aux.w, t);
  v_side = a_corner.y; v_w = w; v_style = a_ws.y; v_wp = mix(w0.xyz, w1.xyz, t);
}`;

const LINE_FS = `#version 300 es
precision highp float;
in vec4 v_col; in float v_d; in float v_t; in float v_side; in float v_w; in float v_style; in vec3 v_wp;
uniform float u_time, u_tnow, u_future, u_alpha, u_dash, u_fogDens;
uniform vec2 u_pulse;
uniform vec3 u_eye, u_fogColor;
out vec4 o;
void main() {
  float aa = 1.0 - smoothstep(1.0 - 2.2 / v_w, 1.0, abs(v_side));
  vec4 col = v_col;
  col.a *= aa * u_alpha;
  int st = int(v_style + 0.5);
  if ((st & 1) == 1) { if (fract(v_d / u_dash) > 0.56) discard; }
  if ((st & 2) == 2) {
    float ph = fract((v_d - u_time * u_pulse.x) / u_pulse.y);
    float g = smoothstep(0.0, 0.06, ph) * (1.0 - smoothstep(0.06, 0.2, ph));
    col.rgb = mix(col.rgb, vec3(1.0), g * 0.75);
    col.a = min(1.0, col.a + g * 0.55 * aa);
  }
  if (u_future > 0.5 && v_t > u_tnow + 0.001) col.a *= 0.36;
  float f = 1.0 - exp(-distance(u_eye, v_wp) * u_fogDens);
  col.rgb = mix(col.rgb, u_fogColor, f * 0.8);
  if (col.a < 0.003) discard;
  o = col;
}`;

const FILL_VS = `#version 300 es
layout(location=0) in vec3 a_pos;
layout(location=1) in vec4 a_col;
uniform mat4 u_vp, u_model;
out vec4 v_col; out vec3 v_wp;
void main() { vec4 w = u_model * vec4(a_pos, 1.0); v_wp = w.xyz; v_col = a_col; gl_Position = u_vp * w; }`;

const FILL_FS = `#version 300 es
precision highp float;
in vec4 v_col; in vec3 v_wp;
uniform float u_alpha, u_fogDens;
uniform vec3 u_eye, u_fogColor;
out vec4 o;
void main() {
  float f = 1.0 - exp(-distance(u_eye, v_wp) * u_fogDens);
  o = vec4(mix(v_col.rgb, u_fogColor, f * 0.8), v_col.a * u_alpha);
}`;

const GRID_VS = `#version 300 es
layout(location=0) in vec2 a_xy;
uniform mat4 u_vp;
uniform vec2 u_center;
uniform float u_extent;
out vec3 v_wp;
void main() { vec3 p = vec3(u_center + a_xy * u_extent, 0.0); v_wp = p; gl_Position = u_vp * vec4(p, 1.0); }`;

const GRID_FS = `#version 300 es
precision highp float;
in vec3 v_wp;
uniform vec2 u_center;
uniform float u_fadeR, u_dpr, u_water, u_time, u_fogDens;
uniform vec4 u_shadow[2];
uniform vec3 u_eye, u_fogColor;
out vec4 o;
float gridLine(vec2 p, float px) {
  vec2 fw = fwidth(p);
  vec2 g = abs(fract(p - 0.5) - 0.5) / (fw * px);
  return 1.0 - min(min(g.x, g.y), 1.0);
}
void main() {
  vec2 p = v_wp.xy;
  float r = distance(p, u_center) / u_fadeR;
  vec3 deep = mix(vec3(0.043, 0.055, 0.075), vec3(0.035, 0.06, 0.085), u_water);
  vec3 lift = mix(vec3(0.066, 0.086, 0.118), vec3(0.05, 0.095, 0.13), u_water);
  vec3 col = mix(lift, deep, smoothstep(0.0, 1.0, r));
  vec2 fw = fwidth(p);
  float cellPx = 1.0 / max(max(fw.x, fw.y), 1e-5);
  float minor = gridLine(p, u_dpr * 0.85) * smoothstep(5.0 * u_dpr, 16.0 * u_dpr, cellPx);
  float major = gridLine(p / 5.0, u_dpr * 1.1) * smoothstep(1.2 * u_dpr, 5.0 * u_dpr, cellPx);
  float tenth = gridLine(p * 10.0, u_dpr * 0.7) * smoothstep(9.0 * u_dpr, 26.0 * u_dpr, cellPx * 0.1);
  vec3 lineCol = mix(vec3(0.56, 0.64, 0.75), vec3(0.45, 0.68, 0.8), u_water);
  col += lineCol * (minor * 0.075 + major * 0.17 + tenth * 0.035);
  float ax = 1.0 - min(abs(p.y) / (fw.y * u_dpr * 1.3), 1.0);
  float ay = 1.0 - min(abs(p.x) / (fw.x * u_dpr * 1.3), 1.0);
  col = mix(col, vec3(0.93, 0.42, 0.42), ax * (p.x > 0.0 ? 0.55 : 0.18));
  col = mix(col, vec3(0.45, 0.85, 0.55), ay * (p.y > 0.0 ? 0.55 : 0.18));
  if (u_water > 0.5) {
    float wv = sin(p.x * 1.7 + u_time * 0.9) * sin(p.y * 1.3 - u_time * 0.7) + sin((p.x + p.y) * 0.6 + u_time * 0.5);
    col += vec3(0.012, 0.03, 0.042) * smoothstep(1.2, 2.2, wv);
  }
  for (int i = 0; i < 2; i++) {
    vec4 s = u_shadow[i];
    if (s.z > 0.0) { float d = distance(p, s.xy) / s.z; col *= 1.0 - s.w * exp(-d * d * 2.4); }
  }
  float edge = 1.0 - smoothstep(0.62, 1.0, r);
  float f = 1.0 - exp(-distance(u_eye, v_wp) * u_fogDens);
  col = mix(col, u_fogColor, f * 0.75);
  o = vec4(col, edge);
}`;

const SPRITE_VS = `#version 300 es
layout(location=0) in vec2 a_corner;
layout(location=1) in vec3 a_center;
layout(location=2) in vec4 a_col;
layout(location=3) in vec2 a_sz;
uniform mat4 u_vp;
uniform vec3 u_right, u_up;
uniform vec2 u_res;
uniform float u_dpr;
out vec2 v_uv; out vec4 v_col; flat out int v_kind;
void main() {
  vec4 c;
  if (a_sz.x > 0.0) {
    c = u_vp * vec4(a_center + (u_right * a_corner.x + u_up * a_corner.y) * a_sz.x, 1.0);
  } else {
    c = u_vp * vec4(a_center, 1.0);
    c.xy += a_corner * (-a_sz.x * u_dpr) / (0.5 * u_res) * c.w;
  }
  gl_Position = c; v_uv = a_corner; v_col = a_col; v_kind = int(a_sz.y + 0.5);
}`;

const SPRITE_FS = `#version 300 es
precision highp float;
in vec2 v_uv; in vec4 v_col; flat in int v_kind;
out vec4 o;
void main() {
  float r = sqrt(dot(v_uv, v_uv));
  float a;
  if (v_kind == 1) a = smoothstep(0.7, 0.8, r) * (1.0 - smoothstep(0.86, 0.98, r));
  else if (v_kind == 2) a = 1.0 - smoothstep(0.86, 1.0, abs(v_uv.x) + abs(v_uv.y));
  else a = exp(-r * r * 4.2) * (1.0 - smoothstep(0.8, 1.0, r));
  a *= v_col.a;
  o = vec4(v_col.rgb * a, a);
}`;

function compile(gl, vs, fs) {
  const mk = (type, src) => {
    const s = gl.createShader(type);
    gl.shaderSource(s, src);
    gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s) || 'shader');
    return s;
  };
  const p = gl.createProgram();
  gl.attachShader(p, mk(gl.VERTEX_SHADER, vs));
  gl.attachShader(p, mk(gl.FRAGMENT_SHADER, fs));
  gl.linkProgram(p);
  if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p) || 'link');
  const u = {};
  const n = gl.getProgramParameter(p, gl.ACTIVE_UNIFORMS);
  for (let i = 0; i < n; i++) {
    const info = gl.getActiveUniform(p, i);
    const name = info.name.replace(/\[0\]$/, '');
    u[name] = gl.getUniformLocation(p, info.name);
  }
  return { p, u };
}

// ----- CPU-side batches -----
export class LineBatch {
  constructor() { this.data = []; this.n = 0; }
  seg(p0, p1, c0, c1 = c0, w = 1.5, style = 0, d0 = 0, d1 = 1, t0 = -1, t1 = -1) {
    this.data.push(p0[0], p0[1], p0[2], p1[0], p1[1], p1[2],
      c0[0], c0[1], c0[2], c0[3], c1[0], c1[1], c1[2], c1[3], d0, d1, t0, t1, w, style);
    this.n++;
  }
  // points: array of [x,y,z]; colors: single rgba or per-point array; times optional.
  poly(points, color, w = 1.5, style = 0, times = null, closed = false) {
    const n = count(points);
    let d = 0;
    const per = Array.isArray(color[0]);
    for (let i = 0; i < n - 1 + (closed ? 1 : 0); i++) {
      const a = points[i], b = points[(i + 1) % n];
      const sd = Math.hypot(b[0] - a[0], b[1] - a[1], b[2] - a[2]);
      const ca = per ? color[i] : color, cb = per ? color[(i + 1) % n] : color;
      this.seg(a, b, ca, cb, w, style, d, d + sd, times ? times[i] : -1, times ? times[(i + 1) % n] : -1);
      d += sd;
    }
  }
}

export class FillBatch {
  constructor() { this.data = []; this.n = 0; }
  tri(a, b, c, ca, cb = ca, cc = ca) {
    for (const [p, k] of [[a, ca], [b, cb], [c, cc]]) this.data.push(p[0], p[1], p[2], k[0], k[1], k[2], k[3]);
    this.n += 3;
  }
  quad(a, b, c, d, ca, cb = ca, cc = cb, cd = ca) { this.tri(a, b, c, ca, cb, cc); this.tri(a, c, d, ca, cc, cd); }
}

export class SpriteBatch {
  constructor() { this.data = []; this.n = 0; }
  // size > 0: world metres (half-size); size < 0: CSS pixels (half-size). kind 0 glow, 1 ring, 2 diamond.
  add(p, color, size, kind = 0) { this.data.push(p[0], p[1], p[2], color[0], color[1], color[2], color[3], size, kind); this.n++; }
}

export class Renderer {
  constructor(canvas) {
    const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, premultipliedAlpha: false, powerPreference: 'high-performance' });
    if (!gl) throw new Error('webgl2-unavailable');
    this.gl = gl;
    this.canvas = canvas;
    this.mesh = compile(gl, MESH_VS, MESH_FS);
    this.line = compile(gl, LINE_VS, LINE_FS);
    this.fill = compile(gl, FILL_VS, FILL_FS);
    this.grid = compile(gl, GRID_VS, GRID_FS);
    this.sprite = compile(gl, SPRITE_VS, SPRITE_FS);
    this.quadCorners = this._static(new Float32Array([0, -1, 1, -1, 1, 1, 0, -1, 1, 1, 0, 1]));
    this.spriteCorners = this._static(new Float32Array([-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1]));
    this.gridVao = gl.createVertexArray();
    gl.bindVertexArray(this.gridVao);
    gl.bindBuffer(gl.ARRAY_BUFFER, this._static(new Float32Array([-1, -1, 1, -1, 1, 1, -1, -1, 1, 1, -1, 1])));
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    gl.bindVertexArray(null);
    this.frame = { vp: ident(), eye: [0, 0, 10], res: [1, 1], dpr: 1, time: 0, tnow: 0, fogDens: 0.004, fogColor: [0.03, 0.036, 0.05], right: [1, 0, 0], up: [0, 0, 1] };
    this.I = ident();
  }

  _static(arr) {
    const gl = this.gl, b = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, b);
    gl.bufferData(gl.ARRAY_BUFFER, arr, gl.STATIC_DRAW);
    return b;
  }

  resize(w, h, dpr) {
    const W = Math.max(1, Math.round(w * dpr)), H = Math.max(1, Math.round(h * dpr));
    if (this.canvas.width !== W || this.canvas.height !== H) {
      this.canvas.width = W;
      this.canvas.height = H;
    }
    this.frame.res = [W, H];
    this.frame.dpr = dpr;
  }

  begin(bg) {
    const gl = this.gl;
    gl.viewport(0, 0, this.frame.res[0], this.frame.res[1]);
    gl.clearColor(bg[0], bg[1], bg[2], 1);
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    gl.enable(gl.DEPTH_TEST);
    gl.depthFunc(gl.LEQUAL);
    gl.enable(gl.BLEND);
    gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
  }

  // ----- uploads -----
  meshFrom(geo) {
    const gl = this.gl;
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(geo.data), gl.STATIC_DRAW);
    const S = 11 * 4;
    [[0, 3, 0], [1, 3, 3], [2, 3, 6], [3, 2, 9]].forEach(([loc, sz, off]) => {
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, S, off * 4);
    });
    gl.bindVertexArray(null);
    return { vao, buf, n: geo.nv };
  }

  _instanced(corners, layout, stride) {
    const gl = this.gl;
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, corners);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    for (const [loc, sz, off] of layout) {
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, sz, gl.FLOAT, false, stride * 4, off * 4);
      gl.vertexAttribDivisor(loc, 1);
    }
    gl.bindVertexArray(null);
    return { vao, buf, n: 0 };
  }

  linesHandle() {
    return this._instanced(this.quadCorners, [[1, 3, 0], [2, 3, 3], [3, 4, 6], [4, 4, 10], [5, 4, 14], [6, 2, 18]], 20);
  }
  spritesHandle() {
    return this._instanced(this.spriteCorners, [[1, 3, 0], [2, 4, 3], [3, 2, 7]], 9);
  }
  fillHandle() {
    const gl = this.gl;
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const buf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buf);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 3, gl.FLOAT, false, 28, 0);
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 4, gl.FLOAT, false, 28, 12);
    gl.bindVertexArray(null);
    return { vao, buf, n: 0 };
  }

  upload(handle, batch, dynamic = false) {
    const gl = this.gl;
    gl.bindBuffer(gl.ARRAY_BUFFER, handle.buf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(batch.data), dynamic ? gl.DYNAMIC_DRAW : gl.STATIC_DRAW);
    handle.n = batch.n;
    return handle;
  }

  // ----- draws -----
  _common(prog) {
    const gl = this.gl, f = this.frame, u = prog.u;
    gl.useProgram(prog.p);
    if (u.u_vp) gl.uniformMatrix4fv(u.u_vp, false, f.vp);
    if (u.u_eye) gl.uniform3fv(u.u_eye, f.eye);
    if (u.u_fogColor) gl.uniform3fv(u.u_fogColor, f.fogColor);
    if (u.u_fogDens) gl.uniform1f(u.u_fogDens, f.fogDens);
    if (u.u_time) gl.uniform1f(u.u_time, f.time);
    if (u.u_res) gl.uniform2fv(u.u_res, f.res);
    if (u.u_dpr) gl.uniform1f(u.u_dpr, f.dpr);
    return u;
  }

  drawMesh(h, o = {}) {
    if (!h || !h.n) return;
    const gl = this.gl;
    const u = this._common(this.mesh);
    const model = o.model || this.I;
    gl.uniformMatrix4fv(u.u_model, false, model);
    gl.uniformMatrix3fv(u.u_nmat, false, normalMat(model));
    gl.uniform4fv(u.u_tint, o.tint || [0, 0, 0, 0]);
    gl.uniform3fv(u.u_emis, o.emis || [0, 0, 0]);
    gl.uniform3fv(u.u_holo, o.holo || [0.45, 0.88, 1.0]);
    gl.uniform1f(u.u_alpha, o.alpha ?? 1);
    gl.uniform1f(u.u_desat, o.desat || 0);
    gl.uniform1i(u.u_mode, o.mode || 0);
    const translucent = (o.alpha ?? 1) < 1 || o.mode;
    gl.depthMask(!translucent);
    if (o.offset) { gl.enable(gl.POLYGON_OFFSET_FILL); gl.polygonOffset(1, 1); }
    if (o.cull) gl.enable(gl.CULL_FACE);
    if (o.noDepth) gl.disable(gl.DEPTH_TEST);
    gl.bindVertexArray(h.vao);
    gl.drawArrays(gl.TRIANGLES, 0, h.n);
    gl.disable(gl.POLYGON_OFFSET_FILL);
    gl.disable(gl.CULL_FACE);
    gl.enable(gl.DEPTH_TEST);
    gl.depthMask(true);
  }

  drawLines(h, o = {}) {
    if (!h || !h.n) return;
    const gl = this.gl, f = this.frame;
    const u = this._common(this.line);
    gl.uniformMatrix4fv(u.u_model, false, o.model || this.I);
    gl.uniform1f(u.u_wscale, o.wscale ?? 1);
    gl.uniform1f(u.u_cap, o.cap ?? 0);
    gl.uniform1f(u.u_zbias, o.zbias ?? 0);
    gl.uniform1f(u.u_alpha, o.alpha ?? 1);
    gl.uniform1f(u.u_dash, o.dash ?? 1);
    gl.uniform2fv(u.u_pulse, o.pulse || [1, 1]);
    gl.uniform1f(u.u_tnow, f.tnow);
    gl.uniform1f(u.u_future, o.future ? 1 : 0);
    gl.depthMask(false);
    if (o.noDepth) gl.disable(gl.DEPTH_TEST);
    gl.bindVertexArray(h.vao);
    gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, h.n);
    gl.enable(gl.DEPTH_TEST);
    gl.depthMask(true);
  }

  drawFill(h, o = {}) {
    if (!h || !h.n) return;
    const gl = this.gl;
    const u = this._common(this.fill);
    gl.uniformMatrix4fv(u.u_model, false, o.model || this.I);
    gl.uniform1f(u.u_alpha, o.alpha ?? 1);
    gl.depthMask(false);
    if (o.additive) gl.blendFunc(gl.SRC_ALPHA, gl.ONE);
    gl.bindVertexArray(h.vao);
    gl.drawArrays(gl.TRIANGLES, 0, h.n);
    gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.depthMask(true);
  }

  drawGrid(o) {
    const gl = this.gl;
    const u = this._common(this.grid);
    gl.uniform2fv(u.u_center, o.center);
    gl.uniform1f(u.u_extent, o.extent);
    gl.uniform1f(u.u_fadeR, o.fadeR);
    gl.uniform1f(u.u_water, o.water ? 1 : 0);
    gl.uniform4fv(u.u_shadow, o.shadows);
    gl.enable(gl.POLYGON_OFFSET_FILL);
    gl.polygonOffset(2, 8);
    gl.bindVertexArray(this.gridVao);
    gl.drawArrays(gl.TRIANGLES, 0, 6);
    gl.disable(gl.POLYGON_OFFSET_FILL);
  }

  drawSprites(h) {
    if (!h || !h.n) return;
    const gl = this.gl, f = this.frame;
    const u = this._common(this.sprite);
    gl.uniform3fv(u.u_right, f.right);
    gl.uniform3fv(u.u_up, f.up);
    gl.depthMask(false);
    gl.blendFunc(gl.ONE, gl.ONE);
    gl.bindVertexArray(h.vao);
    gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, h.n);
    gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA, gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
    gl.depthMask(true);
  }
}
