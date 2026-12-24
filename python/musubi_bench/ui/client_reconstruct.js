// Browser-local rig reconstruction, parameter audit and agent DRC for Musubi Studio.
//
// A zero-dependency port of the Studio's Python reference (fc_params, rig_reconstruct, spatial,
// physics_budget, rotor_clearance, pre_arm, drc, bench_sheet and the studio_store run assembly).
// The static browser demo uses it so a dropped .params / .param backup or flight log is analysed
// in this page's memory only: nothing here opens a connection, uploads a byte or touches storage
// (egress=0, CSP connect-src 'self'). The Python modules stay the reference; the parity tests in
// tests/test_studio_static_demo.py hold this file to their outputs.

// ---------------------------------------------------------------- Python-compatible text
const clone = (v) => (v === undefined ? v : JSON.parse(JSON.stringify(v)));
const hasOwn = (o, k) => Object.prototype.hasOwnProperty.call(o, k);
const isNum = (v) => typeof v === 'number' && Number.isFinite(v);
const RAD = Math.PI / 180; // math.radians(x) is x * (pi / 180)

// f"{x:.nf}": the exact binary value rounded half-to-even, like CPython.
export function pyFixed(x, n) {
  if (Number.isNaN(x)) return 'nan';
  if (!Number.isFinite(x)) return x > 0 ? 'inf' : '-inf';
  const neg = x < 0 || Object.is(x, -0);
  const a = Math.abs(x);
  let s = a.toFixed(n);
  const t = a * 2 ** (n + 1);
  if (t < 2 ** 53 && Number.isInteger(t) && t % 2 === 1) {
    // An exact tie: toFixed rounded away from zero, CPython keeps the even neighbour.
    let digits = BigInt(s.replace('.', ''));
    if (digits % 2n === 1n) {
      digits -= 1n;
      const d = digits.toString().padStart(n + 1, '0');
      s = n ? d.slice(0, -n) + '.' + d.slice(-n) : d;
    }
  }
  return (neg ? '-' : '') + s;
}

// round(x, n) + 0.
export function pyRound(x, n = 0) {
  return Number(pyFixed(x, n)) + 0;
}

// repr(float)
export function pyFloat(x) {
  if (Number.isNaN(x)) return 'nan';
  if (!Number.isFinite(x)) return x > 0 ? 'inf' : '-inf';
  if (x === 0) return Object.is(x, -0) ? '-0.0' : '0.0';
  const [mant, ex] = x.toExponential().split('e');
  const exp = Number(ex);
  const neg = mant[0] === '-';
  const digits = mant.replace('-', '').replace('.', '');
  let out;
  if (exp >= -4 && exp < 16) {
    if (exp >= 0) {
      const whole = digits.padEnd(exp + 1, '0').slice(0, exp + 1);
      out = whole + '.' + (digits.slice(exp + 1) || '0');
    } else {
      out = '0.' + '0'.repeat(-exp - 1) + digits;
    }
  } else {
    out = digits[0] + (digits.length > 1 ? '.' + digits.slice(1) : '') + 'e' + (exp < 0 ? '-' : '+') + String(Math.abs(exp)).padStart(2, '0');
  }
  return (neg ? '-' : '') + out;
}

// format(x, ".{p}g") / f"{x:g}"
export function pyG(x, p = 6) {
  if (Number.isNaN(x)) return 'nan';
  if (!Number.isFinite(x)) return x > 0 ? 'inf' : '-inf';
  if (x === 0) return Object.is(x, -0) ? '-0' : '0';
  const exp = Number(x.toExponential(p - 1).split('e')[1]);
  const strip = (s) => (s.includes('.') ? s.replace(/0+$/, '').replace(/\.$/, '') : s);
  if (exp >= -4 && exp < p) return strip(pyFixed(x, Math.max(0, p - 1 - exp)));
  const [m, e] = x.toExponential(p - 1).split('e');
  const n = Number(e);
  return strip(m) + 'e' + (n < 0 ? '-' : '+') + String(Math.abs(n)).padStart(2, '0');
}

// str() of a Python value as the reference would print it. Integral numbers print as ints unless
// the caller knows the Python value is a float (mount offsets, rounded metrics).
function pyStr(v, floats = false) {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') return floats || !Number.isInteger(v) ? pyFloat(v) : String(v);
  if (typeof v === 'string') return v;
  return pyRepr(v, floats);
}

function pyRepr(v, floats = false) {
  if (typeof v === 'string') {
    const q = v.includes("'") && !v.includes('"') ? '"' : "'";
    return q + v.replace(/\\/g, '\\\\').replace(new RegExp(q, 'g'), '\\' + q).replace(/\n/g, '\\n').replace(/\r/g, '\\r').replace(/\t/g, '\\t') + q;
  }
  if (Array.isArray(v)) return '[' + v.map((x) => pyRepr(x, floats)).join(', ') + ']';
  if (v && typeof v === 'object') return '{' + Object.entries(v).map(([k, x]) => `${pyRepr(k)}: ${pyRepr(x, floats)}`).join(', ') + '}';
  return pyStr(v, floats);
}

const floatList = (xs) => '[' + xs.map(pyFloat).join(', ') + ']';

// A number the reference holds as a Python float, so json.dumps prints 120.0 rather than 120.
class PyFloat {
  constructor(v) { this.v = v; }
}
const asFloat = (v) => (typeof v === 'number' ? new PyFloat(v) : Array.isArray(v) ? v.map(asFloat) : v);

// json.dumps(obj) with the default separators.
function pyJson(v, ascii = true) {
  if (v instanceof PyFloat) return pyFloat(v.v);
  if (v === null || v === undefined) return 'null';
  if (v === true) return 'true';
  if (v === false) return 'false';
  if (typeof v === 'number') return Number.isInteger(v) ? String(v) : pyFloat(v);
  if (typeof v === 'string') {
    let s = JSON.stringify(v);
    if (ascii) s = s.replace(/[\u007f-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
    return s;
  }
  if (Array.isArray(v)) return '[' + v.map((x) => pyJson(x, ascii)).join(', ') + ']';
  return '{' + Object.entries(v).map(([k, x]) => `${pyJson(k, ascii)}: ${pyJson(x, ascii)}`).join(', ') + '}';
}

function shQuote(s) {
  return s && /^[\w@%+=:,./-]+$/.test(s) ? s : "'" + String(s).replace(/'/g, `'"'"'`) + "'";
}

const htmlEscape = (s) => String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#x27;');
const uniq = (xs) => [...new Set(xs)];
const pmod = (a, m) => ((a % m) + m) % m;
const dist = (a, b) => Math.hypot(...a.map((v, i) => v - b[i]));
const r4 = (v) => pyRound(v, 4);
const r1 = (v) => pyRound(v, 1);
const ID = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,95}$/;

// ---------------------------------------------------------------- SHA-256 (rig identifiers)
const K256 = [
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

export function sha256Hex(text) {
  const data = new TextEncoder().encode(text);
  const bits = data.length * 8;
  const total = (((data.length + 9) >> 6) + 1) << 6;
  const buf = new Uint8Array(total);
  buf.set(data);
  buf[data.length] = 0x80;
  const view = new DataView(buf.buffer);
  view.setUint32(total - 8, Math.floor(bits / 2 ** 32));
  view.setUint32(total - 4, bits >>> 0);
  const h = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
  const w = new Uint32Array(64);
  const rotr = (x, n) => (x >>> n) | (x << (32 - n));
  for (let off = 0; off < total; off += 64) {
    for (let i = 0; i < 16; i++) w[i] = view.getUint32(off + i * 4);
    for (let i = 16; i < 64; i++) {
      const s0 = rotr(w[i - 15], 7) ^ rotr(w[i - 15], 18) ^ (w[i - 15] >>> 3);
      const s1 = rotr(w[i - 2], 17) ^ rotr(w[i - 2], 19) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let [a, b, c, d, e, f, g, k] = h;
    for (let i = 0; i < 64; i++) {
      const t1 = (k + (rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25)) + ((e & f) ^ (~e & g)) + K256[i] + w[i]) >>> 0;
      const t2 = ((rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22)) + ((a & b) ^ (a & c) ^ (b & c))) >>> 0;
      k = g; g = f; f = e; e = (d + t1) >>> 0; d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    h[0] = (h[0] + a) >>> 0; h[1] = (h[1] + b) >>> 0; h[2] = (h[2] + c) >>> 0; h[3] = (h[3] + d) >>> 0;
    h[4] = (h[4] + e) >>> 0; h[5] = (h[5] + f) >>> 0; h[6] = (h[6] + g) >>> 0; h[7] = (h[7] + k) >>> 0;
  }
  return h.map((x) => x.toString(16).padStart(8, '0')).join('');
}

// ---------------------------------------------------------------- board rotations and frames
// Standard FRD board rotations shared by PX4 SENS_BOARD_ROT and ArduPilot AHRS_ORIENTATION.
const BOARD_ROTATIONS = new Map();
{
  const add = (r, p, y, code) => BOARD_ROTATIONS.set(`${r},${p},${y}`, code);
  for (let yaw = 0; yaw < 360; yaw += 45) add(0, 0, yaw, yaw / 45);
  for (let yaw = 0; yaw < 360; yaw += 45) add(180, 0, yaw, 8 + yaw / 45);
  for (let yaw = 0; yaw < 180; yaw += 45) add(90, 0, yaw, 16 + yaw / 45);
  for (let yaw = 0; yaw < 180; yaw += 45) add(270, 0, yaw, 20 + yaw / 45);
  for (const [r, p, y, code] of [
    [0, 180, 0, 12], [0, 90, 0, 24], [0, 270, 0, 25], [0, 180, 90, 26], [0, 180, 270, 27], [90, 90, 0, 28],
    [180, 90, 0, 29], [270, 90, 0, 30], [90, 180, 0, 31], [270, 180, 0, 32], [90, 270, 0, 33], [180, 270, 0, 34],
    [270, 270, 0, 35], [90, 180, 90, 36], [90, 0, 270, 37], [0, 315, 0, 39], [90, 315, 0, 40],
  ]) add(r, p, y, code);
}
// Later rows win, as in the reference ({code: angles for angles, code in BOARD_ROTATIONS.items()}).
export const ROTATION_ANGLES = new Map([...BOARD_ROTATIONS].map(([k, code]) => [code, k.split(',').map(Number)]));

export function rotationCode(part) {
  const [roll, pitch, yaw] = part.mount_rpy_deg;
  // Studio's positive pitch raises the nose. Left-positive yaw changes sign in FRD.
  const key = `${pmod(roll, 360)},${pmod(pitch, 360)},${pmod(-yaw, 360)}`;
  if (BOARD_ROTATIONS.has(key)) return BOARD_ROTATIONS.get(key);
  throw new Error(`No supported board rotation for ${part.part_id} at ${pyRepr(part.mount_rpy_deg)} degrees`);
}

function wrap(angle) {
  const a = pmod(angle, 360);
  return a > 180 ? a - 360 : a;
}

// FLU mount angles whose rotationCode is `code` (FRD yaw is left-negative).
export function boardRpy(code) {
  const [roll, pitch, frdYaw] = ROTATION_ANGLES.get(code);
  return [wrap(roll), wrap(pitch), wrap(-frdYaw)];
}

export function rotationRows(rpy) {
  const [roll, pitch, yaw] = rpy.map((v) => v * RAD);
  // Body pitch raises +X. The Studio transform is Rz(yaw) Ry(-pitch) Rx(roll).
  const [cr, cp, cy] = [Math.cos(roll), Math.cos(-pitch), Math.cos(yaw)];
  const [sr, sp, sy] = [Math.sin(roll), Math.sin(-pitch), Math.sin(yaw)];
  return [[cy * cp, cy * sp * sr - sy * cr, cy * sp * cr + sy * sr],
    [sy * cp, sy * sp * sr + cy * cr, sy * sp * cr - cy * sr],
    [-sp, cp * sr, cp * cr]];
}

function forwardVec(rpy) {
  const pitch = rpy[1] * RAD, yaw = rpy[2] * RAD;
  return [Math.cos(yaw) * Math.cos(pitch), Math.sin(yaw) * Math.cos(pitch), Math.sin(pitch)];
}

// ---------------------------------------------------------------- parameter files
const LINE_BREAK = /\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]/;
const PY_FLOAT = /^[+-]?(?:\d(?:_?\d)*(?:\.(?:\d(?:_?\d)*)?)?|\.\d(?:_?\d)*)(?:[eE][+-]?\d(?:_?\d)*)?$/;
const DECIMAL = /^\p{Nd}+$/u;
const KEY = /^[A-Za-z][A-Za-z0-9_]*$/;
const PX4_MARK = /^(?:SENS_BOARD_|EKF2_|GF_|SYS_AUTOSTART|GPS_1_CONFIG|GPS_2_CONFIG|SER_GPS)/;
const AP_MARK = /^(?:AHRS_|INS_POS|GPS_POS|FENCE_|FRAME_CLASS|Q_ENABLE)/;

const parseNumber = (raw) => (PY_FLOAT.test(raw) ? Number(raw.replace(/_/g, '')) : NaN);

// One stack's saved parameters: QGC tab-separated `veh comp NAME VALUE TYPE` dumps, or Mission
// Planner `NAME,VALUE` / `NAME VALUE` / `NAME=VALUE` rows. A UTF-8 BOM, CRLF line ends, scientific
// notation and inline `#` comments are accepted; a repeated name keeps its last value.
export function readParams(paramText) {
  if (typeof paramText !== 'string' || new TextEncoder().encode(paramText).length > 1024 * 1024) {
    throw new Error('expected parameter text up to 1 MiB');
  }
  const text = paramText.charCodeAt(0) === 0xfeff ? paramText.slice(1) : paramText;
  const values = Object.create(null);
  let tabular = false;
  let system = null;
  text.split(LINE_BREAK).forEach((raw, index) => {
    const row = index + 1;
    const line = raw.split('#')[0].trim();
    if (!line) return;
    const fields = line.replace(/[,=]/g, ' ').trim().split(/\s+/);
    let key, value;
    if (fields.length === 5 && [0, 1, 4].every((i) => DECIMAL.test(fields[i]))) {
      const [vehicle, component] = fields;
      if (component !== '1') return;
      if (system !== null && vehicle !== system) throw new Error('expected parameters from one system');
      system = vehicle;
      tabular = true;
      [, , key, value] = fields;
    } else if (fields.length === 2) {
      [key, value] = fields;
    } else {
      throw new Error(`Invalid parameter row ${row}`);
    }
    const number = parseNumber(value);
    if (!KEY.test(key) || !Number.isFinite(number)) throw new Error(`Invalid parameter at row ${row}`);
    values[key.replace(/^GPS([12])_POS_([XYZ])$/, 'GPS_POS$1_$2')] = number;
  });
  const keys = Object.keys(values);
  const px4 = keys.some((k) => PX4_MARK.test(k));
  const ap = keys.some((k) => AP_MARK.test(k));
  if (px4 && ap) throw new Error('expected parameters from one stack');
  return { values, stack: px4 || (tabular && !ap) ? 'px4' : 'ardupilot', tabular };
}

// ---------------------------------------------------------------- catalog-backed rig model
const METRICS = () => ({ rate_hz: null, latency_ms: null, clock_skew_ms: null, drop_pct: null });
const BUSES = ['uart', 'can', 'spi', 'i2c', 'csi', 'eth', 'usb', 'power'];
const STATUSES = ['ok', 'warn', 'error', 'silent'];
const ROTOR_ISSUE = 'Rotor keep-out interference';
const MOUNT_ISSUE = 'Check part mount or wiring';
const PORT_ISSUE = 'Host bus capacity exceeded';

function part(partId, kind, xyz, rpy = [0, 0, 0], extra = {}) {
  return {
    part_id: partId, kind, label: partId, mount_xyz_m: [...xyz], mount_rpy_deg: [...rpy], connected_to: null, binding: null,
    fov_deg: null, range_m: null, status: 'ok', issue_title: null, issue_detail: null, metrics: METRICS(), ...extra,
  };
}

function need(ok, message) {
  if (!ok) throw new Error(message);
}

function vector(values) {
  need(Array.isArray(values) && values.length === 3 && values.every((v) => isNum(v) && Math.abs(v) <= 1e15), 'expected 3 coordinates');
  return [...values];
}

export function normalizeRig(obj, catalog) {
  const chassis = obj.chassis;
  need(catalog.chassis_defs?.[chassis], 'unknown chassis');
  const def = catalog.chassis_defs[chassis];
  const cage = clone({ ...def.default_safety_cage, ...(obj.safety_cage || {}) });
  need(Array.isArray(obj.parts) && obj.parts.length >= 1 && obj.parts.length <= 128, 'expected 1 to 128 mounted parts');
  const ids = new Set();
  const parts = obj.parts.map((p) => {
    const row = { ...part('', '', [0, 0, 0]), ...clone(p) };
    need(ID.test(row.part_id) && !ids.has(row.part_id), `invalid or duplicate part_id ${row.part_id}`);
    ids.add(row.part_id);
    row.label = p.label ?? row.part_id;
    need(catalog.part_defs?.[row.kind], 'unknown part kind');
    need(STATUSES.includes(row.status), 'invalid part status');
    row.mount_xyz_m = vector(row.mount_xyz_m);
    row.mount_rpy_deg = vector(row.mount_rpy_deg);
    row.metrics = { ...METRICS(), ...(row.metrics || {}) };
    return row;
  });
  for (const p of parts) need(p.connected_to === null || (ids.has(p.connected_to) && p.connected_to !== p.part_id), `invalid wiring for ${p.part_id}`);
  const revision = obj.revision_num ?? 1;
  need(Number.isInteger(revision) && revision >= 1, 'invalid rig revision');
  const parent = obj.parent_rig_id ?? null;
  need(parent === null || ID.test(parent), 'expected a simple identifier');
  need(ID.test(obj.rig_id), 'expected a simple identifier');
  const rig = {
    revision_num: revision, parent_rig_id: parent, rig_id: obj.rig_id, name: obj.name, chassis,
    chassis_span_m: obj.chassis_span_m ?? def.default_span_m, authored_by: obj.authored_by ?? 'mcp',
    updated_at_ms: obj.updated_at_ms ?? Date.now(), safety_cage: cage, parts,
  };
  if (obj.buoyancy_center_xyz_m !== undefined && obj.buoyancy_center_xyz_m !== null) rig.buoyancy_center_xyz_m = vector(obj.buoyancy_center_xyz_m);
  for (const k of ['net_buoyancy_n', 'displaced_volume_l', 'target_depth_m']) {
    if (obj[k] !== undefined && obj[k] !== null) { need(isNum(obj[k]), `invalid ${k}`); rig[k] = obj[k]; }
  }
  if (obj.can_terminated !== undefined && obj.can_terminated !== null) {
    need(typeof obj.can_terminated === 'boolean', 'can_terminated must be a boolean');
    rig.can_terminated = obj.can_terminated;
  }
  rig.budget = computeBudget(rig, catalog);
  return rig;
}

export function computeBudget(rig, catalog) {
  const chassis = catalog.chassis_defs[rig.chassis];
  const defs = catalog.part_defs;
  const empty = chassis.empty_mass_g;
  let payload = 0, watts = 0, capacity = 0;
  const moment = [0, 0, 0];
  const usage = {};
  for (const p of rig.parts) {
    const spec = defs[p.kind];
    const mass = p.mass_g ?? spec.mass_g;
    payload += mass;
    watts += p.power_w ?? spec.power_w;
    capacity += p.capacity_wh ?? spec.capacity_wh;
    p.mount_xyz_m.forEach((v, axis) => { moment[axis] += mass * v; });
    usage[p.part_id] = Object.fromEntries(Object.entries(spec.ports_provided).map(([bus, n]) => [bus, { used: 0, limit: n }]));
  }
  for (const p of rig.parts) {
    const host = p.connected_to;
    const scheme = (p.binding || '').split('://')[0].toLowerCase();
    if (!host || scheme === 'local' || scheme === 'unix') continue;
    let bus = { serial: 'uart', smbus: 'power' }[scheme] || scheme;
    if (!BUSES.includes(bus)) bus = defs[p.kind].bus_kind;
    if (bus) {
      usage[host][bus] ||= { used: 0, limit: 0 };
      usage[host][bus].used += 1;
    }
  }
  const scale = rig.chassis_span_m / chassis.default_span_m;
  const lift = chassis.rotors.filter((r) => r.axis === 'z').map((r) => r.pos_m);
  const center = [0, 1].map((i) => (lift.length ? (scale * lift.reduce((s, p) => s + p[i], 0)) / lift.length : 0));
  const total = empty + payload;
  const cog = moment.map((v) => v / total);
  const thrust = chassis.max_thrust_g;
  const power = watts + (total / 1000) * chassis.hover_power_w_per_kg;
  const ratio = thrust !== null && thrust !== undefined ? thrust / total : null;
  const endurance = capacity && power ? (60 * 0.8 * capacity) / power : null;
  if ([ratio, endurance].some((v) => v !== null && !Number.isFinite(v)) || !power) throw new Error('physical estimate outside numeric range');
  return {
    empty_mass_g: empty, payload_mass_g: payload, total_mass_g: total, max_thrust_g: thrust ?? null, thrust_to_weight: ratio,
    cog_xyz_m: cog, thrust_center_xy_m: center, cog_offset_xy_m: dist(cog.slice(0, 2), center), cog_limit_m: chassis.cog_limit_m,
    avionics_power_w: watts, est_total_power_w: power, battery_capacity_wh: capacity, est_endurance_min: endurance,
    port_usage: Object.fromEntries(Object.entries(usage).filter(([, buses]) => Object.keys(buses).length)),
  };
}

function* budgetFindings(rig, chassis) {
  const b = rig.budget;
  const ratio = b.thrust_to_weight;
  if (ratio !== null && ratio < 1.8 && chassis.rotors.some((r) => r.axis === 'z')) {
    yield ['THRUST_SHORTFALL', null, 'Low lift margin', `Thrust to weight is ${pyFixed(ratio, 2)}.`,
      'Check installed mass and available thrust.', ratio < 1.3 ? 'error' : 'warn'];
  }
  const offset = b.cog_offset_xy_m, limit = b.cog_limit_m;
  if (rig.parts.length >= 2 && offset > limit) {
    yield ['COG_IMBALANCE', null, 'Off-center mass', `XY offset ${pyFixed(offset, 4)} m exceeds ${pyFixed(limit, 4)} m.`,
      'Review the mounting positions of heavy parts.', offset > 1.8 * limit ? 'error' : 'warn'];
  }
  for (const [host, buses] of Object.entries(b.port_usage)) {
    for (const [bus, row] of Object.entries(buses)) {
      if (row.used > row.limit) {
        yield ['PORT_EXHAUSTED', host, PORT_ISSUE, `${host} uses ${row.used} of ${row.limit} ${bus} ports.`,
          'Review the wiring and physical connector count.', 'error'];
      }
    }
  }
}

// ---------------------------------------------------------------- rotor clearance
function closestOnSegment(point, start, end) {
  const dir = start.map((a, i) => end[i] - a);
  const spanSq = dir.reduce((s, v) => s + v * v, 0);
  if (!spanSq) return start;
  let t = point.reduce((s, p, i) => s + (p - start[i]) * dir[i], 0) / spanSq;
  t = Math.min(1, Math.max(0, t));
  return start.map((a, i) => a + t * dir[i]);
}

function attachPoint(point, supports) {
  let best = null, bestD = Infinity;
  for (const s of supports) {
    let nearest;
    if (s.box_m) {
      const [lo, hi] = s.box_m;
      nearest = point.map((p, i) => Math.min(hi[i], Math.max(lo[i], p)));
    } else {
      const center = closestOnSegment(point, ...s.seg_m);
      const d = dist(point, center);
      nearest = d <= s.radius_m ? point : center.map((c, i) => c + ((point[i] - c) * s.radius_m) / d);
    }
    const d = dist(point, nearest);
    if (d < bestD) { best = nearest; bestD = d; }
  }
  return best;
}

function rotorStrike(pos, half, at, rotor, scale) {
  const [axis, u, v] = rotor.axis === 'z' ? [2, 0, 1] : [0, 1, 2];
  const hub = rotor.pos_m.map((a) => a * scale);
  const radius = rotor.radius_m * scale;
  const [lo, hi] = rotor.keepout_z_m.map((d) => d * scale + hub[axis]);
  if (pos[axis] + half[axis] >= lo && pos[axis] - half[axis] <= hi &&
      Math.hypot(pos[u] - hub[u], pos[v] - hub[v]) < radius + 0.75 * Math.hypot(half[u], half[v])) return true;
  if (at === null) return false;
  let crossing;
  if (pos[axis] === at[axis]) {
    if (pos[axis] !== hub[axis]) return false;
    crossing = closestOnSegment(hub, pos, at);
  } else {
    const t = (hub[axis] - pos[axis]) / (at[axis] - pos[axis]);
    if (t < 0 || t > 1) return false;
    crossing = pos.map((p, i) => p + (at[i] - p) * t);
  }
  return Math.hypot(crossing[u] - hub[u], crossing[v] - hub[v]) < radius + 0.006;
}

function interferes(pos, half, chassis, scale) {
  if (!chassis.rotors.length) return false;
  let at = attachPoint(pos.map((v) => v / scale), chassis.supports);
  if (at !== null) at = at.map((v) => v * scale);
  return chassis.rotors.some((r) => rotorStrike(pos, half, at, r, scale));
}

// ---------------------------------------------------------------- inspection runs
function frame(t, real, ghost = null, extra = {}) {
  return {
    t_s: t, real_xyz_m: [...real], ghost_xyz_m: [...(ghost ?? real)], real_rpy_deg: [0, 0, 0], ghost_rpy_deg: [0, 0, 0],
    uncertainty_m: 0, signal_state: 'ok', guard_blocked: false, part_statuses: {}, ...extra,
  };
}

function event(events, f, kind, pid, title, detail, hint, severity = 'warn', xyz = null) {
  events.push({
    event_id: `ev-${events.length + 1}`, t_s: f.t_s, severity, kind, part_id: pid, xyz_m: [...(xyz ?? f.real_xyz_m)],
    title, detail, fix_hint: hint,
  });
}

export function inspectMounts(rig, catalog) {
  rig.budget = computeBudget(rig, catalog);
  const chassis = catalog.chassis_defs[rig.chassis];
  const scale = rig.chassis_span_m / chassis.default_span_m;
  const events = [];
  const pose = frame(0, [0, 0, 0.5]);
  const occupied = new Map();
  for (const p of rig.parts) {
    if ((p.status === 'error' && (p.issue_title === ROTOR_ISSUE || p.issue_title === PORT_ISSUE)) || (p.status === 'warn' && p.issue_title === MOUNT_ISSUE)) {
      Object.assign(p, { status: 'ok', issue_title: null, issue_detail: null });
    }
    const notes = [];
    const xyz = [...p.mount_xyz_m];
    const key = xyz.map((v) => v + 0).join(',');
    if (occupied.has(key)) notes.push(`Mount overlaps ${occupied.get(key)}.`);
    occupied.set(key, p.part_id);
    const def = catalog.part_defs[p.kind];
    if (def.requires_wiring && !p.connected_to) notes.push('Sensor has no wiring destination.');
    if (p.kind === 'imu' && Math.abs(Math.sin(p.mount_rpy_deg[2] * RAD)) > 0.9) notes.push('IMU forward axis points sideways.');
    if (notes.length) {
      Object.assign(p, { status: p.status === 'ok' ? 'warn' : p.status, issue_title: MOUNT_ISSUE, issue_detail: notes.join(' ') });
      event(events, pose, 'MOUNT_WARNING', p.part_id, p.issue_title, p.issue_detail, 'Check the mount against the body axes and confirm its wiring.', 'warn', xyz);
    }
    if (interferes(xyz, def.half_extents_m, chassis, scale)) {
      Object.assign(p, { status: 'error', issue_title: ROTOR_ISSUE, issue_detail: 'Part or mounting mast intersects a spinning rotor disc.' });
      event(events, pose, 'ROTOR_INTERFERENCE', p.part_id, p.issue_title, p.issue_detail, 'Move the mount and its support post clear of the rotor.', 'error', xyz);
    }
    pose.part_statuses[p.part_id] = p.status;
  }
  const byId = Object.fromEntries(rig.parts.map((p) => [p.part_id, p]));
  for (const [kind, pid, title, detail, hint, severity] of budgetFindings(rig, chassis)) {
    const mounted = pid !== null ? byId[pid] : undefined;
    event(events, pose, kind, pid, title, detail, hint, severity, mounted ? mounted.mount_xyz_m : rig.budget.cog_xyz_m);
    if (mounted) {
      if (mounted.status !== 'error') Object.assign(mounted, { status: severity, issue_title: title, issue_detail: detail });
      pose.part_statuses[pid] = mounted.status;
    }
  }
  return [pose, events];
}

export function preArm(source, statics, events, frames, audit = null) {
  const checks = [];
  const check = (id, label, status, detail, findings = []) => {
    if (findings.length) {
      status = status === 'fail' || findings.some((e) => e.severity === 'error') ? 'fail' : 'warn';
      detail = uniq(findings.map((e) => e.detail)).join(' ');
    }
    checks.push({ id, label, status, detail });
  };
  const clearance = statics.filter((e) => e.kind === 'ROTOR_INTERFERENCE' || (e.kind === 'MOUNT_WARNING' && e.detail.includes('overlaps')));
  check('clearance', 'Rotor & mount clearance', clearance.length ? 'fail' : 'pass', 'Modeled mounts clear.', clearance);
  check('balance', 'Thrust margin & CoG balance', 'pass', 'Mass and lift within modeled limits.',
    statics.filter((e) => e.kind === 'THRUST_SHORTFALL' || e.kind === 'COG_IMBALANCE'));
  check('ports', 'Wiring & host bus ports', 'pass', 'Wiring fits host ports.',
    statics.filter((e) => e.kind === 'PORT_EXHAUSTED' || (e.kind === 'MOUNT_WARNING' && e.detail.includes('wiring destination'))));
  const synced = audit && audit.passed && audit.complete;
  check('fc_sync', 'FC parameter / frame sync', synced ? 'pass' : 'pending',
    synced ? 'Saved parameters meet the rig checks.' : 'Awaiting a complete parameter check.',
    events.filter((e) => e.kind.startsWith('PARAM_')));
  const quiet = ['ROTOR_INTERFERENCE', 'MOUNT_WARNING', 'THRUST_SHORTFALL', 'COG_IMBALANCE', 'PORT_EXHAUSTED'];
  const stream = events.filter((e) => !quiet.includes(e.kind) && !e.kind.startsWith('PARAM_'));
  let status = 'pass', detail = 'Evaluated the supplied replay poses and signal states.';
  if (source === 'rig_inspection') [status, detail] = ['pending', 'Awaiting bench observations.'];
  else if (frames.every((f) => f.signal_state === 'silent') || stream.some((e) => e.kind === 'ADAPTER_NEEDED')) [status, detail] = ['fail', 'No usable position stream.'];
  else if (frames.some((f) => Object.values(f.part_statuses).includes('error'))) [status, detail] = ['fail', 'A part reported an error in the replay.'];
  else if (frames.some((f) => f.signal_state !== 'ok' || Object.values(f.part_statuses).some((v) => v !== 'ok'))) [status, detail] = ['warn', 'Degraded signal or part status in the replay.'];
  else if (source === 'log_drop' || source === 'node') [status, detail] = ['pending', 'Position stream available. Attitude sign needs an independent observation.'];
  check('stream', 'Sensor stream & attitude sign', status, detail, stream);
  const result = checks.some((c) => c.status === 'fail') ? 'NO_GO' : source === 'rig_inspection' ? 'PROPS_OFF_CHECK_NEEDED' : 'READY';
  return { status: result, checks };
}

function comparisonRow(mode, referenceShort, secondaryShort, deltaLabel, basisNote) {
  return {
    mode, has_secondary: mode !== 'single_observation', reference_label: referenceShort, reference_short: referenceShort,
    secondary_label: secondaryShort, secondary_short: secondaryShort, delta_label: deltaLabel, basis_note: basisNote,
  };
}

export function observationComparison(source, placeholder = false) {
  if (source === 'rig_inspection') {
    return comparisonRow('single_observation', 'Bench Inspection Pose', null, 'Inspection',
      'A stationary display pose locates the assembled parts for the geometry and wiring checks.');
  }
  let basis = source === 'node' ? 'Positions come from one node observation stream, relative to its first valid fix.'
    : 'Decoded positions come from one capture stream. Intermediate poses are interpolated for display.';
  if (placeholder) {
    basis = (source === 'node' ? 'The node has supplied no usable 3D fix.' : 'The decoder found no usable 3D position in this capture.')
      + ' The stationary coordinates are a display-only bench pose.';
  }
  return comparisonRow('single_observation', 'Reported Observation', null, 'Observation', basis);
}

let runSeq = 0;
function localId(prefix) {
  runSeq += 1;
  return `${prefix}-local-${Date.now().toString(36)}-${runSeq}`;
}

export function makeRun(title, rig, frames, events, catalog, { source = 'agent_sim', headline, baseline = null, runId = null, verdict = null, comparison = null, audit = null } = {}) {
  comparison ||= observationComparison(source);
  const gaps = comparison.has_secondary
    ? frames.filter((f) => f.comparison_valid ?? true).map((f) => dist(f.real_xyz_m, f.ghost_xyz_m)) : [0];
  const starts = frames.filter((f, i) => f.signal_state === 'silent' && (!i || frames[i - 1].signal_state !== 'silent')).length;
  const statuses = Object.fromEntries(rig.parts.map((p) => [p.part_id, p.status]));
  const affected = new Set(Object.entries(statuses).filter(([, s]) => s !== 'ok').map(([pid]) => pid));
  let errors = Object.values(statuses).includes('error');
  for (const f of frames) {
    for (const [k, v] of Object.entries(f.part_statuses)) if (v !== 'ok') affected.add(k);
    errors ||= Object.values(f.part_statuses).includes('error');
  }
  const blocks = events.filter((e) => e.kind === 'SAFETY_CAGE_BLOCK').length;
  if (verdict === null) {
    if (blocks || errors || events.some((e) => e.severity === 'error')) verdict = 'ISSUES_FOUND';
    else if (events.length || affected.size || frames.some((f) => f.signal_state !== 'ok')) verdict = 'WARN';
    else verdict = 'NOMINAL';
  }
  const duration = frames[frames.length - 1].t_s;
  const summary = {
    headline, max_divergence_m: pyRound(Math.max(...gaps), 4), mean_divergence_m: pyRound(gaps.reduce((s, g) => s + g, 0) / gaps.length, 4),
    safety_blocks_count: blocks, part_issues_count: affected.size, silence_windows_count: starts,
  };
  let statics = events;
  if (source !== 'rig_inspection') statics = inspectMounts(clone(rig), catalog)[1];
  const gate = preArm(source, statics, events, frames, audit);
  return {
    pre_arm: gate, field_notes: [], run_id: runId || localId('run'), title, subtitle: `${rig.chassis} · ${pyFixed(duration, 1)} s · ${affected.size} part issues · ${blocks} guard blocks`,
    source, mode_badge: source === 'node' ? 'GUARDED LIVE' : 'SIM / REPLAY', verdict, created_at_ms: Date.now(), comparison,
    duration_s: duration, baseline_run_id: baseline, rig, summary, frames, events,
  };
}

export function inspection(rig, catalog, audit = null) {
  const [pose, events] = inspectMounts(rig, catalog);
  if (audit) {
    for (const item of audit.findings) {
      const mounted = rig.parts.find((p) => p.part_id === item.part_id);
      event(events, pose, item.kind, item.part_id, item.title, item.detail, item.fix_hint, item.severity, mounted ? mounted.mount_xyz_m : null);
      if (mounted) {
        Object.assign(mounted, { status: 'error', issue_title: item.title, issue_detail: item.detail });
        pose.part_statuses[item.part_id] = 'error';
      }
    }
  }
  return makeRun(rig.name, rig, [pose], events, catalog, {
    source: 'rig_inspection', audit, headline: events.map((e) => e.detail).join(' ') || 'Rig assembled for inspection.',
  });
}

function cageReasons(f, prev, cage, observed = false) {
  const ghost = f.ghost_xyz_m;
  const contact = [...ghost];
  const reasons = [];
  if (cage.enabled) {
    ['x', 'y', 'z'].forEach((axis, i) => {
      const [lo, hi] = cage.bounds_m[axis];
      contact[i] = Math.min(hi, Math.max(lo, ghost[i]));
      const actual = f.real_xyz_m[i];
      if (contact[i] === ghost[i] && !(lo <= actual && actual <= hi)) contact[i] = Math.min(hi, Math.max(lo, actual));
      if (contact[i] !== ghost[i] || !(lo <= actual && actual <= hi)) reasons.push(`${axis} bounds`);
    });
    if (dist(f.real_xyz_m, ghost) > cage.max_divergence_m) reasons.push('divergence limit');
    if (Math.max(...f.ghost_rpy_deg.slice(0, 2).map(Math.abs)) > cage.max_tilt_deg) reasons.push('tilt limit');
    if (prev) {
      let span = 0;
      if (observed) {
        const dims = prev.vertical_source === f.vertical_source ? 3 : 2;
        span = dist(prev.real_xyz_m.slice(0, dims), f.real_xyz_m.slice(0, dims));
      }
      if (!observed || (prev.comparison_valid && f.comparison_valid)) span = Math.max(span, dist(prev.ghost_xyz_m, ghost));
      if (span > cage.max_speed_mps * (f.t_s - prev.t_s)) reasons.push('speed limit');
    }
  }
  return [reasons, contact];
}

// ---------------------------------------------------------------- FC parameters and wiring
const PROTECTED_PREFIXES = ['CAL_', 'COMPASS_OFS', 'INS_ACCOFFS', 'INS_GYROFFS', 'RC', 'MC_', 'ATC_', 'MOT_'];
const REBOOT_PARAMS = new Set(['SENS_BOARD_ROT', 'AHRS_ORIENTATION', 'SYS_AUTOSTART', 'GPS_1_CONFIG', 'GPS_2_CONFIG', 'FRAME_CLASS',
  'Q_ENABLE', 'EKF2_GPS_CTRL', 'CAN_P1_DRIVER', 'CAN_P2_DRIVER', ...Array.from({ length: 10 }, (_, i) => `SERIAL${i}_PROTOCOL`)]);
const AIRFRAME_KEYS = ['SYS_AUTOSTART', 'FRAME_CLASS', 'Q_ENABLE'];
const AIRFRAME_RANGES = [['quadrotor', 4000, 4999], ['hexacopter', 6000, 6999], ['fixed_wing', 2100, 2999], ['vtol', 13000, 13999],
  ['ugv', 50000, 50999], ['usv', 51000, 51999], ['rov', 60000, 60999]];
const FC_UARTS = [['TELEM1', null, null, 1], ['TELEM2', null, null, 2], ['GPS1', 201, 'SER_GPS1_BAUD', 3], ['GPS2', 202, 'SER_GPS2_BAUD', 4],
  ['TELEM3', null, null, null], ['TELEM4', null, null, null]];
const GNSS_SLOTS = ['GPS1', 'GPS2'];
const SLOT_ORDER = {
  gnss: ['GPS1', 'GPS2', 'TELEM3', 'TELEM4', 'TELEM2', 'TELEM1'], rangefinder: ['TELEM2', 'TELEM3', 'TELEM4', 'TELEM1', 'GPS2', 'GPS1'],
  proximity: ['TELEM2', 'TELEM3', 'TELEM4', 'TELEM1', 'GPS2', 'GPS1'],
  other: ['TELEM1', 'TELEM2', 'TELEM3', 'TELEM4', 'GPS2', 'GPS1'],
};
const AP_BAUD = new Map([[1200, 1], [2400, 2], [4800, 4], [9600, 9], [19200, 19], [38400, 38], [57600, 57], [111100, 111], [115200, 115],
  [230400, 230], [256000, 256], [460800, 460], [500000, 500], [921600, 921], [1500000, 1500]]);
const DEFAULT_BAUD = 115200;
// ArduPilot GNSS driver types for moving-baseline / dual-antenna heading receivers.
const AP_HEADING_TYPES = new Set([17, 18, 22, 23, 25, 26]);
// ArduPilot SERIALn_PROTOCOL per flight controller serial role (11 = proximity / 360-degree obstacle LiDAR).
const SERIAL_PROTOCOLS = { rangefinder: 9, proximity: 11 };
// A dual-band RTK receiver that can run a moving-baseline (GNSS yaw) driver type.
const headingReceiver = (kind) => kind.startsWith('gnss_rtk') || kind.startsWith('rtk_');
const FC_KINDS = ['flight_controller', 'fc_h7_redundant'];
// True when a saved GPSn_TYPE is a moving-baseline driver type that enables the mounted heading receiver.
function keepsHeadingType(rig, key, ownerId, value) {
  const owner = rig.parts.find((q) => q.part_id === ownerId);
  return /^GPS[12]_TYPE$/.test(key) && !!owner && headingReceiver(owner.kind) && AP_HEADING_TYPES.has(value);
}
const GNSS_KINDS = ['gnss', 'rtk_antenna', 'gnss_rtk_dualband'];
const isFcKind = (kind) => FC_KINDS.includes(kind) || kind.startsWith('fc_') || kind.startsWith('rov_navigator');
const isGnssKind = (kind) => GNSS_KINDS.includes(kind) || kind.startsWith('gnss_') || kind.startsWith('rtk_');

const isProtected = (key) => PROTECTED_PREFIXES.some((p) => key.startsWith(p));
const rebootRequired = (key) => REBOOT_PARAMS.has(key);

function parseBinding(binding) {
  const text = binding || '';
  const at = text.indexOf('://');
  if (at < 0) return [null, text, {}];
  const rest = text.slice(at + 3);
  const q = rest.indexOf('?');
  const endpoint = q < 0 ? rest : rest.slice(0, q);
  const fields = {};
  for (const pair of (q < 0 ? '' : rest.slice(q + 1)).split('&')) {
    const eq = pair.indexOf('=');
    const key = eq < 0 ? pair : pair.slice(0, eq);
    if (key) fields[key.toLowerCase()] = eq < 0 ? '' : pair.slice(eq + 1);
  }
  return [text.slice(0, at).toLowerCase(), endpoint, fields];
}

function partBus(p, catalog) {
  if (!p.connected_to) return null;
  const scheme = (p.binding || '').split('://')[0].toLowerCase();
  if (scheme === 'local' || scheme === 'unix') return null;
  let bus = { serial: 'uart', smbus: 'power' }[scheme] || scheme;
  if (!BUSES.includes(bus)) bus = catalog.part_defs[p.kind].bus_kind;
  return bus;
}

function serialRole(p, catalog) {
  if (isGnssKind(p.kind)) return 'gnss';
  // A 360-degree obstacle scanner on a flight controller UART is an ArduPilot proximity sensor.
  if (p.kind.startsWith('proximity') || p.kind.endsWith('_360')) return 'proximity';
  const volume = catalog.part_defs[p.kind].sensor_volume || {};
  if (['lidar', 'lidar_dome', 'optical_flow', 'rangefinder_laser'].includes(p.kind) || volume.kind === 'downward_beam') return 'rangefinder';
  return 'other';
}

function explicitSlot(endpoint) {
  const m = /^(gps|telem|serial|uart)([0-9])$/.exec(endpoint.replace(/^\/+|\/+$/g, '').toLowerCase());
  if (!m) return null;
  const index = Number(m[2]);
  if (m[1] === 'gps' || m[1] === 'telem') {
    const label = `${m[1].toUpperCase()}${index}`;
    return FC_UARTS.some((row) => row[0] === label) ? label : null;
  }
  return FC_UARTS.find((row) => row[3] === index)?.[0] ?? null;
}

function i2cAddress(endpoint) {
  const s = endpoint.replace(/^\/+|\/+$/g, '').trim();
  let m;
  if ((m = /^([+-]?)0[xX]((?:_?[0-9a-fA-F])+)$/.exec(s))) return (m[1] === '-' ? -1 : 1) * parseInt(m[2].replace(/_/g, ''), 16);
  if ((m = /^([+-]?)0[oO]((?:_?[0-7])+)$/.exec(s))) return (m[1] === '-' ? -1 : 1) * parseInt(m[2].replace(/_/g, ''), 8);
  if ((m = /^([+-]?)0[bB]((?:_?[01])+)$/.exec(s))) return (m[1] === '-' ? -1 : 1) * parseInt(m[2].replace(/_/g, ''), 2);
  if (/^[+-]?(?:[1-9](?:_?\d)*|0(?:_?0)*)$/.test(s)) return Number(s.replace(/_/g, ''));
  return null;
}

function baudRate(fields) {
  const raw = fields.baud ?? '';
  return /^\d+$/.test(raw) && Number(raw) > 0 && Number(raw) <= 12000000 ? Number(raw) : DEFAULT_BAUD;
}

function slotParams(role, label, baud, gpsIndex) {
  const [, code, baudKey, serial] = FC_UARTS.find((row) => row[0] === label);
  const apBaud = AP_BAUD.has(baud) ? AP_BAUD.get(baud) : Math.floor(baud / 1000);
  let px4 = {}, ap = {};
  if (role === 'gnss' && (gpsIndex === 1 || gpsIndex === 2)) {
    if (code !== null) px4 = { [`GPS_${gpsIndex}_CONFIG`]: code, [baudKey]: baud };
    if (serial !== null) ap = { [`SERIAL${serial}_PROTOCOL`]: 5, [`SERIAL${serial}_BAUD`]: apBaud, [`GPS${gpsIndex}_TYPE`]: 1 };
  } else if (hasOwn(SERIAL_PROTOCOLS, role) && serial !== null) {
    ap = { [`SERIAL${serial}_PROTOCOL`]: SERIAL_PROTOCOLS[role], [`SERIAL${serial}_BAUD`]: apBaud };
  }
  return [px4, ap];
}

export function uartAllocations(rig, catalog) {
  const parts = rig.parts;
  const byId = Object.fromEntries(parts.map((p) => [p.part_id, p]));
  const rows = [], conflicts = [];
  const wired = parts.map((p) => [p, partBus(p, catalog)]).filter(([, bus]) => bus);
  const conflict = (kind, host, bus, members, detail) => {
    conflicts.push({ kind, host_id: host, bus, part_ids: members.map((p) => p.part_id), detail });
    for (const p of members) {
      const row = rows.find((r) => r.part_id === p.part_id);
      row.conflict = true;
      row.conflict_detail = [row.conflict_detail, detail].filter(Boolean).join(' ');
    }
  };
  const slots = {}, receivers = {}, reserved = {};
  for (const [p, bus] of wired) {
    if (isFcKind(byId[p.connected_to].kind) && bus === 'uart') {
      const label = explicitSlot(parseBinding(p.binding)[1]);
      if (label !== null) (reserved[p.connected_to] ||= new Set()).add(label);
    }
  }
  for (const [p, bus] of wired) {
    const host = byId[p.connected_to];
    const [, endpoint, fields] = parseBinding(p.binding);
    const onFc = isFcKind(host.kind) && bus === 'uart';
    let label = endpoint || null, baud = null, px4 = {}, ap = {}, role = null;
    if (bus === 'uart') baud = baudRate(fields);
    if (bus === 'i2c' && i2cAddress(endpoint) !== null) label = `0x${i2cAddress(endpoint).toString(16).toUpperCase().padStart(2, '0')}`;
    if (onFc) {
      role = serialRole(p, catalog);
      const taken = (slots[host.part_id] ||= {});
      label = explicitSlot(endpoint);
      if (label === null) {
        const blocked = reserved[host.part_id] || new Set();
        label = SLOT_ORDER[role].find((s) => !(s in taken) && !blocked.has(s)) ?? null;
      }
      if (label !== null) {
        (taken[label] ||= []).push(p);
        if (role !== 'gnss') [px4, ap] = slotParams(role, label, baud, null);
      }
    }
    rows.push({
      part_id: p.part_id, part_label: p.label, host_id: host.part_id, bus, port_label: label, binding: p.binding, baud,
      px4_params: px4, ardupilot_params: ap, conflict: false, conflict_detail: null,
    });
    if (onFc && role === 'gnss' && GNSS_SLOTS.includes(label)) (receivers[host.part_id] ||= []).push(rows[rows.length - 1]);
  }
  // GNSS instances follow GPS port order, so GPS_n_CONFIG, GPSn_TYPE and the n-th lever arm name the same receiver.
  for (const group of Object.values(receivers)) {
    [...group].sort((a, b) => GNSS_SLOTS.indexOf(a.port_label) - GNSS_SLOTS.indexOf(b.port_label)).forEach((row, i) => {
      [row.px4_params, row.ardupilot_params] = slotParams('gnss', row.port_label, row.baud, i + 1);
    });
  }
  const hosts = new Map();
  for (const [p, bus] of wired) {
    if (!hosts.has(p.connected_to)) hosts.set(p.connected_to, []);
    hosts.get(p.connected_to).push([p, bus]);
  }
  for (const [hostId, members] of hosts) {
    const host = byId[hostId];
    const uris = new Map(), addresses = new Map();
    for (const [p, bus] of members) {
      const [scheme, endpoint] = parseBinding(p.binding);
      if (bus === 'i2c' && scheme === 'i2c' && i2cAddress(endpoint) !== null) {
        const a = i2cAddress(endpoint);
        if (!addresses.has(a)) addresses.set(a, []);
        addresses.get(a).push(p);
      } else if (p.binding && bus !== 'can') {
        if (!uris.has(p.binding)) uris.set(p.binding, []);
        uris.get(p.binding).push(p);
      }
    }
    for (const [uri, group] of uris) {
      if (group.length > 1) conflict('duplicate_endpoint', hostId, null, group, `${group.map((p) => p.part_id).join(', ')} share ${uri} on ${hostId}.`);
    }
    for (const [address, group] of addresses) {
      if (group.length > 1) conflict('i2c_address', hostId, 'i2c', group, `${group.map((p) => p.part_id).join(', ')} share I2C address 0x${address.toString(16).toUpperCase().padStart(2, '0')} on ${hostId}.`);
    }
    for (const [label, group] of Object.entries(slots[hostId] || {})) {
      if (group.length > 1) conflict('serial_port', hostId, 'uart', group, `${group.map((p) => p.part_id).join(', ')} share serial port ${label} on ${hostId}.`);
    }
    const provided = catalog.part_defs[host.kind].ports_provided;
    for (const bus of uniq(members.map(([, b]) => b))) {
      const group = members.filter(([, b]) => b === bus).map(([p]) => p);
      const limit = provided[bus] ?? 0;
      if (group.length > limit) conflict('port_exhausted', hostId, bus, group.slice(limit), `${hostId} uses ${group.length} of ${limit} ${bus} ports.`);
    }
  }
  return { allocations: rows, port_conflicts: conflicts };
}

function allocationParams(rig, stack, catalog) {
  const params = {}, owners = {};
  for (const row of uartAllocations(rig, catalog).allocations) {
    if (row.conflict) continue;
    for (const [k, v] of Object.entries(stack === 'px4' ? row.px4_params : row.ardupilot_params)) {
      params[k] = v;
      owners[k] = row.part_id;
    }
  }
  return [params, owners];
}

function gnssInstances(rig, catalog) {
  const out = {};
  for (const row of uartAllocations(rig, catalog).allocations) {
    for (const key of Object.keys(row.px4_params)) {
      const m = /^GPS_([12])_CONFIG$/.exec(key);
      if (m) out[row.part_id] = Number(m[1]);
    }
  }
  return out;
}

// `floats` names the geofence values the reference holds as Python floats (they came from parameters).
function fcParameters(rig, stack, catalog, floats = null) {
  const params = {}, owners = {}, types = {};
  const parts = rig.parts;
  const first = (kind) => parts.find((p) => p.kind === kind) || null;
  const add = (key, value, owner = null, isFloat = false) => {
    params[key] = value;
    owners[key] = owner ? owner.part_id : null;
    types[key] = isFloat;
  };
  const position = (prefix, p) => {
    const [x, y, z] = p.mount_xyz_m;
    [x, -y, -z].forEach((v, i) => add(`${prefix}_${'XYZ'[i]}`, v || 0, p, true));
  };
  const ap = stack === 'ardupilot';
  const controller = parts.find((p) => isFcKind(p.kind)) || null;
  const imu = first('imu') || controller;
  const board = controller || imu;
  const cage = rig.safety_cage;
  const b = cage.bounds_m;
  const radius = Math.min(-b.x[0], b.x[1], -b.y[0], b.y[1]);
  const ceiling = b.z[1];
  if (ap) {
    if (rig.chassis === 'quadrotor' || rig.chassis === 'hexacopter') add('FRAME_CLASS', rig.chassis === 'quadrotor' ? 1 : 2);
    if (rig.chassis === 'vtol' || rig.chassis === 'fixed_wing') add('Q_ENABLE', rig.chassis === 'vtol' ? 1 : 0);
  }
  if (imu) {
    add(ap ? 'AHRS_ORIENTATION' : 'SENS_BOARD_ROT', rotationCode(board), board);
    position(ap ? 'INS_POS1' : 'EKF2_IMU_POS', imu);
  }
  const instances = gnssInstances(rig, catalog);
  const receivers = parts.filter((p) => isGnssKind(p.kind))
    .map((p, i) => [p, i]).sort((a, c) => ((instances[a[0].part_id] ?? 3) - (instances[c[0].part_id] ?? 3)) || a[1] - c[1]).map(([p]) => p);
  receivers.slice(0, ap ? 2 : 1).forEach((receiver, i) => {
    if (ap) add(`GPS${i + 1}_TYPE`, 1, receiver);
    position(ap ? `GPS_POS${i + 1}` : 'EKF2_GPS_POS', receiver);
  });
  const flow = first('optical_flow');
  if (flow) position(ap ? 'FLOW_POS' : 'EKF2_OF_POS', flow);
  const ranger = parts.find((p) => p.kind !== 'optical_flow' && (catalog.part_defs[p.kind].sensor_volume || {}).kind === 'downward_beam') || flow;
  if (ap && ranger) position('RNGFND1_POS', ranger);
  add(ap ? 'FENCE_ENABLE' : 'GF_ACTION', cage.enabled ? (ap ? 1 : 2) : 0, controller);
  add(ap ? 'FENCE_ALT_MAX' : 'GF_MAX_VER_DIST', ceiling, controller, !!floats?.ceiling);
  add(ap ? 'FENCE_RADIUS' : 'GF_MAX_HOR_DIST', Math.max(0, radius), controller, !!floats?.radius || radius <= 0);
  return [params, owners, types];
}

const meaningOf = (key) => {
  const axis = { X: 'X forward', Y: 'Y right', Z: 'Z down' }[key[key.length - 1]];
  if (key === 'SENS_BOARD_ROT' || key === 'AHRS_ORIENTATION') return 'Board orientation in FRD body frame';
  if (key.includes('_POS') && axis && key[key.length - 2] === '_') {
    const sensor = { EKF2_IMU: 'IMU', INS: 'IMU', EKF2_GPS: 'GNSS', GPS: 'GNSS', EKF2_OF: 'Optical flow', FLOW: 'Optical flow', RNGFND1: 'Rangefinder',
      VISO: 'Visual odometry', PRX1: 'Proximity LiDAR', MNT1: 'Gimbal mount' };
    const prefix = key.split('_POS')[0];
    return `${sensor[prefix] ?? prefix} lever arm ${axis} (FRD, m)`;
  }
  const table = {
    GF_ACTION: 'Geofence breach action', FENCE_ENABLE: 'Geofence enable', GF_MAX_VER_DIST: 'Geofence ceiling (m)', FENCE_ALT_MAX: 'Geofence ceiling (m)',
    GF_MAX_HOR_DIST: 'Geofence horizontal radius (m)', FENCE_RADIUS: 'Geofence horizontal radius (m)', FRAME_CLASS: 'Frame class',
    Q_ENABLE: 'QuadPlane VTOL enable', SYS_AUTOSTART: 'Airframe selection', EKF2_GPS_CTRL: 'GNSS fusion control',
  };
  if (hasOwn(table, key)) return table[key];
  if (/^GPS_[12]_CONFIG$/.test(key)) return `GNSS ${key[4]} serial port`;
  if (/^GPS[12]_TYPE$/.test(key)) return `GNSS ${key[3]} driver type`;
  if (/^SERIAL[0-9]_PROTOCOL$/.test(key)) return `SERIAL${key[6]} protocol (5 = GNSS, 9 = rangefinder, 11 = proximity)`;
  if (/^SERIAL[0-9]_BAUD$/.test(key)) return `SERIAL${key[6]} baud rate (kbps code)`;
  if (key.startsWith('SER_') && key.endsWith('_BAUD')) return 'Serial port baud rate (bps)';
  return 'Rig-derived parameter';
};

function unsupportedLimits(rig, params) {
  return ['FENCE_ALT_MAX', 'GF_MAX_VER_DIST', 'FENCE_RADIUS', 'GF_MAX_HOR_DIST'].filter((k) => rig.safety_cage.enabled && hasOwn(params, k) && params[k] <= 0);
}

const PX4_INT_KEYS = new Set(['SENS_BOARD_ROT', 'GF_ACTION', 'SYS_AUTOSTART', 'EKF2_GPS_CTRL']);
const px4Type = (key) => (PX4_INT_KEYS.has(key) || /_(CONFIG|BAUD|DRIVER)$/.test(key) ? 6 : 9);

export function display(value) {
  if (value === null || value === undefined) return null;
  if (Number.isInteger(value)) return String(value + 0);
  const text = pyFixed(value, 6).replace(/0+$/, '').replace(/\.$/, '');
  return text === '-0' ? '0' : text;
}

function targetParameters(rig, stack, catalog) {
  const [params, owners] = fcParameters(rig, stack, catalog);
  for (const key of unsupportedLimits(rig, params)) delete params[key];
  for (const key of Object.keys(params)) if (/^GPS[12]_TYPE$/.test(key)) delete params[key];
  const [serial, serialOwners] = allocationParams(rig, stack, catalog);
  for (const [key, value] of Object.entries(serial)) {
    if (!hasOwn(params, key)) params[key] = value;
    if (!hasOwn(owners, key)) owners[key] = serialOwners[key];
  }
  return [Object.fromEntries(Object.entries(params).filter(([k]) => !isProtected(k))), owners];
}

function sameValue(key, old, next) {
  if (old === null || old === undefined) return false;
  if (old === 0 && key.startsWith('SER_GPS') && key.endsWith('_BAUD')) return true;
  return Math.abs(old - next) <= 1e-5;
}

function patchRows(rig, stack, catalog, baseline = null, baselineKind = null) {
  const [target, owners] = targetParameters(rig, stack, catalog);
  const rows = [];
  for (let [key, next] of Object.entries(target)) {
    const old = baseline === null ? null : hasOwn(baseline, key) ? baseline[key] : null;
    if (AIRFRAME_KEYS.includes(key) && old === null) continue;
    // Keep the backup's moving-baseline driver instead of resetting the heading receiver to auto (1).
    if (old !== null && keepsHeadingType(rig, key, owners[key] ?? null, old)) next = old;
    const oldDisplay = baseline === null ? 'stock / rev-base' : old === null ? (baselineKind === 'backup' ? 'not in backup' : 'not set') : display(old);
    rows.push({
      stack, parameter: key, old_value: old, old_display: oldDisplay, new_value: next, new_display: display(next),
      changed: !sameValue(key, old, next), part_id: owners[key] ?? null, meaning: meaningOf(key), reboot_required: rebootRequired(key),
    });
  }
  return rows;
}

function patchContent(rig, stack, rows, baselineNote, limitations = []) {
  const changed = rows.filter((r) => r.changed);
  const reboot = changed.filter((r) => r.reboot_required).map((r) => r.parameter);
  const lines = [
    stack === 'px4' ? '# Musubi Studio Safe QGC Parameter Patch (PX4)' : '# Musubi Studio Safe Parameter Patch (ArduPilot)',
    `# Rig ${rig.rig_id} rev ${rig.revision_num ?? 1} (${rig.chassis})`, '# FRD body frame (+X forward, +Y right, +Z down)',
    `# Baseline: ${baselineNote}`,
    '# Preserved, never written: calibration (CAL_*, COMPASS_OFS*, INS_ACCOFFS*, INS_GYROFFS*), RC*, PID (MC_*, ATC_*, MOT_*)',
    stack === 'px4' ? '# Load in QGroundControl: Vehicle Setup -> Parameters -> Tools -> Load from file.'
      : '# Load in Mission Planner (Config -> Full Parameter List -> Load from file) or QGroundControl.',
    '# Review every line. Musubi writes this file only; it sends nothing to the vehicle (egress=0).',
    ...limitations.map((item) => `# ${item}`),
  ];
  lines.push(...changed.map((r) => `# [DIFF] ${r.parameter}: ${r.old_display} -> ${r.new_display}`));
  lines.push(...reboot.map((key) => `# [REBOOT REQUIRED] ${key}`));
  if (!changed.length) lines.push('# No parameter changes against the baseline.');
  if (stack === 'px4') {
    lines.push('# Vehicle-Id Component-Id Name Value Type');
    for (const r of changed) {
      const kind = px4Type(r.parameter);
      lines.push(`1\t1\t${r.parameter}\t${kind === 6 ? String(Math.trunc(r.new_value) + 0) : display(r.new_value)}\t${kind}`);
    }
  } else {
    lines.push(...changed.map((r) => `${r.parameter},${r.new_display}`));
  }
  return lines.join('\n') + '\n';
}

function stackPatch(rig, stack, catalog, { baselineValues = null, prevRig = null } = {}) {
  let baseline, kind, note;
  if (baselineValues !== null) [baseline, kind, note] = [baselineValues, 'backup', 'saved parameter backup'];
  else if (prevRig !== null) {
    baseline = { ...fcParameters(prevRig, stack, catalog)[0], ...allocationParams(prevRig, stack, catalog)[0] };
    [kind, note] = ['rig', `Rev ${prevRig.revision_num ?? 1} rig ${prevRig.rig_id}`];
  } else [baseline, kind, note] = [null, null, 'stock / rev-base (rig-derived geometry, bus and fence subset)'];
  const rows = patchRows(rig, stack, catalog, baseline, kind);
  const limitations = unsupportedLimits(rig, fcParameters(rig, stack, catalog)[0]).map((key) => `${key} cannot express this cage with a positive home distance.`);
  const changed = rows.filter((r) => r.changed);
  return {
    rows, content: patchContent(rig, stack, rows, note, limitations), limitations,
    parameters: Object.fromEntries(changed.map((r) => [r.parameter, r.new_value])), reboot_params: changed.filter((r) => r.reboot_required).map((r) => r.parameter),
  };
}

const FORWARDING_GUIDE = {
  mode: 'read_only_co_observation', egress_bytes: 0, qgc_primary_links: ['USB CDC', 'SiK Radio', 'UDP 14550'], qgc_forwarding_target: '127.0.0.1:14445',
  bridge_command: 'PYTHONPATH=python python3 -m musubi_bridges.cli mavlink-udp --qgc-forwarding --node-unix /tmp/musubi-node.sock',
  studio_command: 'PYTHONPATH=python python3 -m musubi_bench.cli --node /tmp/musubi-node.sock',
  steps: ['Keep QGroundControl connected as primary GCS (USB, SiK telemetry, or UDP 14550).',
    'Enable QGC Application Settings -> MAVLink -> MAVLink Forwarding to 127.0.0.1:14445.',
    'Start musubi-bridge with --qgc-forwarding for strictly read-only co-observation (egress=0).'],
};
const PROPS_OFF_ATTITUDE = {
  frame_note: 'Bench attitude & heading check with propellers removed.',
  checks: [{ id: 'pitch_sign', pose: 'Nose UP (+15 deg)', expected_frd: 'Pitch + (positive)', expected_flu: 'Pitch + (nose up)' },
    { id: 'roll_sign', pose: 'Right wing DOWN (+15 deg)', expected_frd: 'Roll + (positive)', expected_flu: 'Roll + (right bank)' },
    { id: 'heading_align', pose: 'Rotate nose North -> East (90 deg CW)', expected_frd: 'NED yaw 0 deg -> +90 deg', expected_flu: 'ENU yaw +90 deg -> 0 deg' }],
};

export function buildQgcDiff(rig, catalog, { prevRig = null, baselineParamText = null, activeStack = 'px4' } = {}) {
  let backup = null, backupStack = null;
  if (baselineParamText !== null) ({ values: backup, stack: backupStack } = readParams(baselineParamText));
  const allocation = uartAllocations(rig, catalog);
  const stem = `${rig.chassis}-rev${rig.revision_num ?? 1}`;
  const stacks = {};
  for (const [stack, suffix] of [['px4', '-qgc-diff.params'], ['ardupilot', '-mp-diff.param']]) {
    let content, rows, error = null;
    try {
      const patch = stackPatch(rig, stack, catalog, { baselineValues: stack === backupStack ? backup : null, prevRig });
      [content, rows] = [patch.content, patch.rows];
    } catch (exc) {
      error = exc.message;
      [content, rows] = [`# Safe parameter patch unavailable: ${error}\n`, []];
    }
    const changed = rows.filter((r) => r.changed);
    const reboot = changed.filter((r) => r.reboot_required);
    stacks[stack] = { filename: stem + suffix, patch_content: content, rows, reboot_required: !!reboot.length, reboot_count: reboot.length, changed_count: changed.length, error };
  }
  const active = hasOwn(stacks, activeStack) ? activeStack : 'px4';
  const reboot = stacks[active].rows.filter((r) => r.changed && r.reboot_required).map((r) => r.parameter);
  return {
    schema: 'musubi.studio.qgc-diff/1', rig_id: rig.rig_id, revision_num: rig.revision_num ?? 1, active_stack: active, reboot_required: !!reboot.length,
    reboot_params: reboot, uart_allocations: allocation.allocations, port_conflicts: allocation.port_conflicts, rows: stacks[active].rows, stacks,
    forwarding_guide: clone(FORWARDING_GUIDE), props_off_attitude_spec: clone(PROPS_OFF_ATTITUDE),
  };
}

function urdf(rig, catalog) {
  const budget = rig.budget;
  const cog = budget.cog_xyz_m;
  const g = (v) => pyG(v, 12);
  const triple = (vs) => vs.map(g).join(' ');
  const chassis = catalog.chassis_defs[rig.chassis];
  const scale = rig.chassis_span_m / chassis.default_span_m;
  const dims = [0, 1, 2].map((i) => (chassis.bounds_m[1][i] - chassis.bounds_m[0][i]) * scale);
  const solids = [[budget.empty_mass_g, [0, 0, 0], [0, 0, 0], dims]];
  const body = [];
  for (const p of rig.parts) {
    let name = p.part_id;
    if (name === 'base_link' || name.startsWith('part_')) name = 'part_' + name;
    const [roll, pitch, yaw] = p.mount_rpy_deg.map((v) => v * RAD);
    body.push(`  <link name="${name}" />`, `  <joint name="mount_${name}" type="fixed">`, '    <parent link="base_link" />',
      `    <child link="${name}" />`, `    <origin xyz="${triple(p.mount_xyz_m)}" rpy="${triple([roll, -pitch, yaw])}" />`, '  </joint>');
    const spec = catalog.part_defs[p.kind];
    solids.push([p.mass_g ?? spec.mass_g, p.mount_xyz_m, p.mount_rpy_deg, spec.half_extents_m.map((v) => 2 * v)]);
  }
  const tensor = [];
  for (let i = 0; i < 3; i++) {
    for (let j = i; j < 3; j++) {
      let value = 0;
      for (const [grams, xyz, rpy, d] of solids) {
        const mass = grams / 1000;
        const delta = xyz.map((a, k) => a - cog[k]);
        const rows = rotationRows(rpy);
        for (let k = 0; k < 3; k++) {
          const a = d[(k + 1) % 3], b = d[(k + 2) % 3];
          const moment = (mass / 12) * (a * a + b * b);
          value += rows[i][k] * rows[j][k] * moment;
        }
        value += mass * ((i === j ? delta.reduce((s, v) => s + v * v, 0) : 0) - delta[i] * delta[j]);
      }
      tensor.push(`i${'xyz'[i]}${'xyz'[j]}="${g(value)}"`);
    }
  }
  return [`<robot name="${rig.rig_id}">`, '  <link name="base_link">', '    <inertial>', `      <origin xyz="${triple(cog)}" rpy="0 0 0" />`,
    `      <mass value="${pyFloat(budget.total_mass_g / 1000)}" />`, `      <inertia ${tensor.join(' ')} />`, '    </inertial>', '  </link>',
    ...body, '</robot>'].join('\n') + '\n';
}

// target: ardupilot | px4 | ros2_urdf | px4_patch | ardupilot_patch
export function exportRigConfig(rig, target, catalog, { prevRig = null, baselineParamText = null, floats = null } = {}) {
  const stem = `${rig.chassis}-rev${rig.revision_num ?? 1}`;
  let params = {}, limitations = [], suffix, frameNote, content;
  if (target === 'px4_patch' || target === 'ardupilot_patch') {
    const stack = target.replace(/_patch$/, '');
    let values = null;
    if (baselineParamText !== null) {
      const parsed = readParams(baselineParamText);
      if (parsed.stack !== stack) throw new Error(`baseline parameters come from ${parsed.stack}, expected ${stack}`);
      values = parsed.values;
    }
    const patch = stackPatch(rig, stack, catalog, { baselineValues: values, prevRig });
    return {
      schema: 'musubi.studio.rig-export/1', target, rig_id: rig.rig_id, revision_num: rig.revision_num ?? 1,
      filename: stem + (stack === 'px4' ? '-qgc-diff.params' : '-mp-diff.param'), frame_convention: 'FRD (+X forward, +Y right, +Z down)',
      parameters: patch.parameters, content: patch.content, limitations: patch.limitations, rows: patch.rows, reboot_params: patch.reboot_params,
    };
  }
  if (target === 'ros2_urdf') {
    [suffix, frameNote] = ['.urdf', 'FLU (+X forward, +Y left, +Z up)'];
    content = urdf(rig, catalog);
  } else if (target === 'ardupilot' || target === 'px4') {
    frameNote = 'FRD (+X forward, +Y right, +Z down)';
    const [all, , types] = fcParameters(rig, target, catalog, floats);
    params = all;
    const limits = unsupportedLimits(rig, params);
    for (const key of limits) delete params[key];
    limitations = limits.map((key) => `${key} cannot express this cage with a positive home distance.`);
    const lines = ['# Generated by Musubi Studio', '# ' + frameNote, ...limitations.map((item) => '# ' + item)];
    const text = (k, v) => (types[k] || !Number.isInteger(v) ? pyFloat(v) : String(v));
    if (target === 'ardupilot') {
      suffix = '.param';
      lines.push(...Object.entries(params).map(([k, v]) => `${k},${text(k, v)}`));
    } else {
      suffix = '.params';
      lines.push(...Object.entries(params).map(([k, v]) => `1\t1\t${k}\t${text(k, v)}\t${!types[k] && Number.isInteger(v) && (k === 'GF_ACTION' || k === 'SENS_BOARD_ROT') ? 6 : 9}`));
    }
    content = lines.join('\n') + '\n';
  } else {
    throw new Error('unsupported export target');
  }
  return {
    schema: 'musubi.studio.rig-export/1', target, rig_id: rig.rig_id, revision_num: rig.revision_num ?? 1, filename: stem + suffix,
    frame_convention: frameNote, parameters: params, content, limitations,
  };
}

function driftChecks(rig, stack, catalog, values, expected) {
  const parts = rig.parts;
  const controller = parts.find((p) => isFcKind(p.kind)) || null;
  const owner = controller ? controller.part_id : null;
  const receivers = parts.filter((p) => isGnssKind(p.kind));
  const checks = [];
  const range = AIRFRAME_RANGES.find(([c]) => c === rig.chassis);
  if (stack === 'px4' && hasOwn(values, 'SYS_AUTOSTART') && range) {
    const [, lo, hi] = range;
    const value = values.SYS_AUTOSTART;
    checks.push(['SYS_AUTOSTART', null, owner, 'PARAM_AIRFRAME_MISMATCH', !(lo <= value && value <= hi),
      `SYS_AUTOSTART is ${pyG(value)}, expected a ${rig.chassis} airframe in ${lo}..${hi}.`, { expected_range: [lo, hi] }]);
  }
  const [serial, owners] = allocationParams(rig, stack, catalog);
  for (const [key, wanted] of Object.entries(serial)) {
    if (hasOwn(expected, key) || !hasOwn(values, key) || key.endsWith('_BAUD')) continue;
    const value = values[key];
    checks.push([key, wanted, owners[key], 'PARAM_PORT_MISMATCH', value !== wanted, `${key} is ${pyG(value)}, expected ${pyG(wanted)} for ${owners[key]}.`, {}]);
  }
  if (stack === 'px4' && hasOwn(values, 'EKF2_GPS_CTRL') && receivers.length) {
    const value = values.EKF2_GPS_CTRL;
    checks.push(['EKF2_GPS_CTRL', null, receivers[0].part_id, 'PARAM_GPS_FUSION_MISMATCH', value === 0,
      `EKF2_GPS_CTRL is 0 (GNSS fusion disabled) while ${receivers.length} GNSS receiver(s) are mounted.`, {}]);
  }
  return checks;
}

export function auditFcParams(rig, paramText, catalog) {
  const { values, stack } = readParams(paramText);
  const [expected, owners] = fcParameters(rig, stack, catalog);
  let checked = 0;
  const findings = [];
  const finding = (kind, key, wanted, value, detail, extra = {}) => findings.push({
    kind, part_id: owners[key] ?? null, parameter: key, expected: wanted, actual: value, severity: 'error', title: key + ' mismatch', detail,
    fix_hint: 'Compare the saved configuration with the rig export.', reboot_required: rebootRequired(key), ...extra,
  });
  for (const [key, value] of Object.entries(values)) {
    if (!hasOwn(expected, key)) continue;
    const wanted = expected[key];
    checked += 1;
    let detail = `${key} is ${pyG(value)}, expected ${pyG(wanted)}.`;
    let kind;
    if ((key === 'AHRS_ORIENTATION' || key === 'SENS_BOARD_ROT') && value !== wanted) kind = 'PARAM_ORIENTATION_MISMATCH';
    else if (key.includes('_POS') && ['_X', '_Y', '_Z'].includes(key.slice(-2)) && Math.abs(value - wanted) > 0.03 + 1e-12) {
      kind = 'PARAM_LEVER_ARM_MISMATCH';
      const close = Math.abs(value + wanted) <= Math.max(1e-9 * Math.max(Math.abs(value), Math.abs(wanted)), 1e-6);
      if ('YZ'.includes(key[key.length - 1]) && close) detail += ' FLU vs FRD sign flip on the body ' + key[key.length - 1] + ' axis.';
    } else if (['GPS1_TYPE', 'GPS2_TYPE', 'FRAME_CLASS', 'Q_ENABLE'].includes(key) && value !== wanted) {
      // A moving-baseline driver type is how a mounted dual-band heading receiver is enabled.
      if (keepsHeadingType(rig, key, owners[key], value)) continue;
      kind = 'PARAM_CONFIG_MISMATCH';
    }
    else if ((key === 'FENCE_ENABLE' || key === 'GF_ACTION') && value !== wanted) kind = 'PARAM_FENCE_MISMATCH';
    else if (rig.safety_cage.enabled && ['FENCE_ALT_MAX', 'FENCE_RADIUS', 'GF_MAX_HOR_DIST', 'GF_MAX_VER_DIST'].includes(key) && (value <= 0 || value > wanted + 0.5)) kind = 'PARAM_FENCE_MISMATCH';
    else continue;
    finding(kind, key, wanted, value, detail);
  }
  const extended = driftChecks(rig, stack, catalog, values, expected);
  for (const [key, wanted, owner, kind, failed, detail, extra] of extended) {
    if (!hasOwn(owners, key)) owners[key] = owner;
    if (failed) finding(kind, key, wanted, values[key], detail, extra);
  }
  if (!(checked + extended.length)) throw new Error('No comparable rig parameters in input');
  return {
    passed: !findings.length, detected_stack: stack, checked_count: checked + extended.length, extended_checked_count: extended.length,
    complete: checked === Object.keys(expected).length && !unsupportedLimits(rig, expected).length, findings,
  };
}

// ---------------------------------------------------------------- agent DRC (six rules)
const DRC_SCHEMA = 'musubi.uxv.drc/1';
const DRC_CLI = 'PYTHONPATH=python python3 -m musubi_bench.cli --drc --json';
const RULES = [
  ['rotor_mount_clearance', 'clearance', 'Rotor & mount clearance'],
  ['mass_cog_thrust', 'balance', 'Mass, CoG & hover thrust margin'],
  ['bus_port_conflict', 'ports', 'UART / I2C / CAN port & address allocation'],
  ['frame_param_completeness', 'fc_sync', 'FLU <-> FRD transform & parameter completeness'],
  ['sensor_fov_occlusion', 'occlusion', 'GNSS sky cone & sensor FOV occlusion'],
  ['compass_magnetic_keepout', 'emi_keepout', 'Compass x high-current magnetic keep-out'],
];
const OVERLAP_M = 1e-4, OVERLAP_ERROR_M = 0.003;
const SKY_HALF_ANGLE_DEG = 65, SKY_RANGE_M = 0.35;
const DOWN_RANGE_M = 0.3, FORWARD_RANGE_M = 0.35, FORWARD_MAX_HALF_DEG = 45;
const OCCLUSION_FAIL_PCT = 15;
const RAYS = 256;
// 360-degree LiDAR horizon ring: RING_AZIMUTHS x RING_ELEVATIONS = RAYS rays across the scan band.
const RING_RANGE_M = 0.45, RING_ELEVATION_DEG = [-10, 25];
const RING_AZIMUTHS = 32, RING_ELEVATIONS = 8;
const RING_MIN_FOV_DEG = 180;
// Catalog kinds are classified by family prefix so added catalog parts join the rules without code changes.
const startsWithAny = (kind, prefixes) => prefixes.some((x) => kind.startsWith(x));
export const isGnssOrSkySensor = (p) => GNSS_KINDS.includes(p.kind) || startsWithAny(p.kind, ['gnss_', 'rtk_', 'usbl_transponder']);
export const isExternalCompass = (p) => GNSS_KINDS.includes(p.kind) || startsWithAny(p.kind, ['gnss_', 'rtk_', 'compass_']);
export const is360Scanner = (p) => p.kind.startsWith('proximity') || p.kind.endsWith('_360');
export const isFcOrImu = (p) => ['flight_controller', 'fc_h7_redundant', 'imu'].includes(p.kind)
  || startsWithAny(p.kind, ['fc_', 'imu_', 'ins_', 'ahrs_', 'rov_navigator']);
const KEEPOUT_MM = 100, KEEPOUT_WARN_MM = 125;
const HIGH_CURRENT_W = 25;
// Lever arms beyond this on a small airframe are almost always millimetres or centimetres typed as metres.
const UNIT_TYPO_M = 5, UNIT_TYPO_SPAN_M = 2.5;

function halfExtents(p, catalog) {
  const half = catalog.part_defs[p.kind].half_extents_m;
  const rows = rotationRows(p.mount_rpy_deg);
  return [0, 1, 2].map((i) => [0, 1, 2].reduce((s, j) => s + Math.abs(rows[i][j]) * half[j], 0));
}

function aabb(p, catalog) {
  const ext = halfExtents(p, catalog);
  return [p.mount_xyz_m.map((c, i) => c - ext[i]), p.mount_xyz_m.map((c, i) => c + ext[i])];
}

const rotate = (rpy, v) => { const rows = rotationRows(rpy); return [0, 1, 2].map((i) => [0, 1, 2].reduce((s, j) => s + rows[i][j] * v[j], 0)); };
const unit = (v) => { const n = Math.sqrt(v.reduce((s, x) => s + x * x, 0)) || 1; return v.map((x) => x / n); };
const cross = (a, b) => [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]];
const pointBoxDistance = (point, [lo, hi]) => dist(point, point.map((p, i) => Math.min(hi[i], Math.max(lo[i], p))));

function rayBox(origin, direction, [lo, hi], reach, epsilon = 1e-9) {
  let near = 0, far = reach;
  for (let i = 0; i < 3; i++) {
    const o = origin[i], d = direction[i];
    if (Math.abs(d) < 1e-12) {
      if (o < lo[i] || o > hi[i]) return null;
      continue;
    }
    let a = (lo[i] - o) / d, b = (hi[i] - o) / d;
    if (a > b) [a, b] = [b, a];
    near = Math.max(near, a);
    far = Math.min(far, b);
    if (near > far) return null;
  }
  return far > epsilon ? near : null;
}

function coneRays(axisIn, halfAngleDeg) {
  const axis = unit(axisIn);
  const helper = Math.abs(axis[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0];
  const u = unit(cross(axis, helper));
  const v = cross(axis, u);
  const low = Math.cos(halfAngleDeg * RAD);
  const golden = Math.PI * (3 - Math.sqrt(5));
  const rays = [];
  for (let k = 0; k < RAYS; k++) {
    const cosT = 1 - ((k + 0.5) / RAYS) * (1 - low);
    const sinT = Math.sqrt(Math.max(0, 1 - cosT * cosT));
    const c = Math.cos(k * golden) * sinT, s = Math.sin(k * golden) * sinT;
    rays.push(axis.map((a, i) => cosT * a + c * u[i] + s * v[i]));
  }
  return rays;
}

// A fixed azimuth x elevation grid of rays around `axis` covering the 360-degree LiDAR scan band.
function ringRays(axisIn) {
  const axis = unit(axisIn);
  const helper = Math.abs(axis[0]) < 0.9 ? [1, 0, 0] : [0, 1, 0];
  const u = unit(cross(axis, helper));
  const v = cross(axis, u);
  const [low, high] = RING_ELEVATION_DEG;
  const rays = [];
  for (let j = 0; j < RING_ELEVATIONS; j++) {
    const elevation = (low + ((high - low) * (j + 0.5)) / RING_ELEVATIONS) * RAD;
    const up = Math.sin(elevation), out = Math.cos(elevation);
    for (let i = 0; i < RING_AZIMUTHS; i++) {
      const azimuth = (2 * Math.PI * i) / RING_AZIMUTHS;
      const c = Math.cos(azimuth) * out, s = Math.sin(azimuth) * out;
      rays.push(axis.map((a, k) => up * a + c * u[k] + s * v[k]));
    }
  }
  return rays;
}

const violation = (ruleId, code, severity, partId, other, title, detail, hint, metrics = {}) => ({
  rule_id: ruleId, code, severity, part_id: partId, interfering_part_id: other, title, detail, fix_hint: hint, metrics,
});

function clearanceRule(rig, catalog, events) {
  const found = [];
  for (const e of events) {
    if (e.kind === 'ROTOR_INTERFERENCE') {
      found.push(violation('rotor_mount_clearance', 'DRC_ROTOR_STRIKE', 'error', e.part_id, null, 'Rotor keep-out strike', `${e.part_id}: ${e.detail}`, e.fix_hint));
    }
  }
  const boxes = rig.parts.map((p) => [p, aabb(p, catalog)]);
  boxes.forEach(([a, ba], i) => {
    for (const [b, bb] of boxes.slice(i + 1)) {
      const depth = Math.min(...[0, 1, 2].map((k) => Math.min(ba[1][k], bb[1][k]) - Math.max(ba[0][k], bb[0][k])));
      const same = a.mount_xyz_m.every((v, k) => v === b.mount_xyz_m[k]);
      if (depth <= OVERLAP_M && !same) continue;
      const severity = same || depth >= OVERLAP_ERROR_M ? 'error' : 'warn';
      const mm = r1(Math.max(depth, 0) * 1000);
      found.push(violation('rotor_mount_clearance', 'DRC_PART_OVERLAP', severity, a.part_id, b.part_id, `Mounted parts overlap (${pyFloat(mm)} mm)`,
        `${a.part_id} and ${b.part_id} bounding boxes intersect by ${pyFloat(mm)} mm.`,
        'Separate the two mounts or add a spacer so the bodies clear each other.', { overlap_mm: mm }));
    }
  });
  return [found, 'All mounted parts and support masts clear rotor keep-out zones.', {
    rotor_strikes: found.filter((v) => v.code === 'DRC_ROTOR_STRIKE').length, overlap_count: found.filter((v) => v.code === 'DRC_PART_OVERLAP').length,
  }];
}

// Hydrostatics (surface / subsurface): buoyant primitives displace 3x their volume weight, everything else 1x.
const BUOYANT_MATERIALS = ['buoyancy_yellow', 'hull', 'shell'];
const BUOYANT_WEIGHT = 3, DENSE_WEIGHT = 1;
const METACENTRIC_WARN_MM = 10;
const SEAWATER_KG_M3 = 1025, GRAVITY_MPS2 = 9.80665;
const TRIM_WARN_N = [-25, 40], TRIM_ERROR_N = [-50, 60];
// Open-air sensors that cannot be submerged unless fitted in a pressure housing.
const OPEN_AIR_KINDS = ['optical_flow', 'lidar_2d_safety_ugv', 'gas_methane_laser_sensor'];
const OPEN_AIR_PREFIXES = ['airspeed_pitot'];
const DEPTH_SLUG = /depth_pressure_([0-9]+)bar/;
// Ground vehicles: static rollover threshold and wheel / track contact plane.
const TIPOVER_ERROR_DEG = 20, TIPOVER_WARN_DEG = 26;
const GROUND_TOLERANCE_M = 1e-4;
// Electrical: 5 V logic rails, flight-controller BEC budget and CAN termination.
const LOGIC_KINDS = ['flight_controller', 'optical_flow', 'rangefinder_laser'];
const LOGIC_PREFIXES = ['fc_', 'gnss', 'rtk_', 'compass_', 'imu', 'uwb_', 'rc_elrs'];
const LOGIC_RANGE_V = [4.5, 5.5], WIDE_RANGE_V = [4.5, 60];
const RAIL_VOLTS = /(?<![a-z0-9.])([0-9]+(?:\.[0-9]+)?)v([0-9])?(?![a-z0-9])/;
const VOLT_NUMBER = /^[0-9]+(?:\.[0-9]+)?$/;
const PACK_VOLTS = /^([0-9]+(?:\.[0-9]+)?) V\b/;
const DATA_SCHEMES = ['uart', 'serial', 'i2c', 'spi', 'can', 'usb'];
const BEC_BUSES = ['uart', 'i2c', 'can', 'spi', 'usb'];
const BEC_VOLTS = 5, BEC_LIMIT_A = 3, BEC_WARN_A = 2.2;
const BEC_HINT = 'Insert a 5 V BEC / step-down regulator between the HV rail and the 5 V logic device.';
const given = (v) => v !== null && v !== undefined;

// (volume m^3, centre) of one catalog primitive; null for shapes that displace no modeled volume.
function primitiveVolume(prim) {
  const op = prim.op;
  let volume, center = prim.pos_m;
  if (op === 'box') {
    const size = prim.size_m;
    volume = size[0] * size[1] * size[2];
  } else if (op === 'cyl') {
    volume = Math.PI * prim.radius_m * prim.radius_m * prim.height_m;
  } else if (op === 'sphere') {
    const r = prim.radius_m;
    volume = 4 / 3 * Math.PI * r * r * r;
  } else if (op === 'cone') {
    const a = prim.r0_m, b = prim.r1_m;
    volume = Math.PI * prim.height_m * (a * a + a * b + b * b) / 3;
  } else if (op === 'rod') {
    const start = prim.from_m, end = prim.to_m;
    const d = [0, 1, 2].map((i) => end[i] - start[i]);
    const length = Math.sqrt(d[0] * d[0] + d[1] * d[1] + d[2] * d[2]);
    volume = Math.PI * prim.radius_m * prim.radius_m * length;
    center = [0, 1, 2].map((i) => (start[i] + end[i]) / 2);
  } else {
    return null;
  }
  return [volume, center];
}

// Center of buoyancy (FLU, m) and its source: explicit rig / chassis value, else the weighted centroid.
function buoyancyCenter(rig, chassisDef, catalog) {
  for (const source of [rig, chassisDef]) {
    const explicit = source.buoyancy_center_xyz_m;
    if (given(explicit)) return [explicit.map(Number), 'explicit'];
  }
  const scale = rig.chassis_span_m / chassisDef.default_span_m;
  let total = 0;
  const moment = [0, 0, 0];
  const placed = (chassisDef.primitives || []).map((prim) => [prim, null]);
  for (const p of rig.parts) for (const prim of catalog.part_defs[p.kind].primitives || []) placed.push([prim, p]);
  for (const [prim, p] of placed) {
    const shape = primitiveVolume(prim);
    if (shape === null) continue;
    const [volume, center] = shape;
    let weight = volume * (BUOYANT_MATERIALS.includes(prim.material) ? BUOYANT_WEIGHT : DENSE_WEIGHT);
    let point;
    if (p === null) {
      weight = weight * scale * scale * scale;
      point = center.map((c) => c * scale);
    } else {
      const rows = rotationRows(p.mount_rpy_deg);
      point = [0, 1, 2].map((i) => rows[i][0] * center[0] + rows[i][1] * center[1] + rows[i][2] * center[2] + p.mount_xyz_m[i]);
    }
    total += weight;
    for (let i = 0; i < 3; i++) moment[i] += weight * point[i];
  }
  if (total <= 0) return [[0, 0, 0], 'derived'];
  return [moment.map((m) => m / total), 'derived'];
}

// Mission depth (m, positive down) from the rig or the cage floor, else null.
function targetDepth(rig) {
  if (given(rig.target_depth_m)) return Number(rig.target_depth_m);
  const floor = rig.safety_cage.bounds_m.z[0];
  return floor < 0 ? Math.abs(Number(floor)) + 0 : null;
}

const openAirPart = (p) => (OPEN_AIR_KINDS.includes(p.kind) || startsWithAny(p.kind, OPEN_AIR_PREFIXES)) && p.enclosure !== 'pressure_housing';

// Rated depth (m) of a mounted part: explicit, from a `depth_pressure_<N>bar` slug, 0 for open-air, or null.
function partMaxDepth(p, catalog) {
  for (const source of [p, catalog.part_defs[p.kind]]) {
    if (given(source.max_depth_m)) return Number(source.max_depth_m);
  }
  const match = DEPTH_SLUG.exec(p.kind);
  if (match) return Number(match[1]) * 10;
  return openAirPart(p) ? 0 : null;
}

function hydrostaticChecks(rig, catalog, budget, chassisDef, metrics) {
  const found = [];
  const [cb, source] = buoyancyCenter(rig, chassisDef, catalog);
  Object.assign(metrics, { cb_xyz_m: cb.map(r4), cb_source: source });
  if (chassisDef.domain !== 'subsurface') return found;
  const dz = r1((cb[2] - budget.cog_xyz_m[2]) * 1000);
  metrics.metacentric_dz_mm = dz;
  if (dz < 0) {
    found.push(violation('mass_cog_thrust', 'DRC_BUOYANCY_INVERTED', 'error', null, null, 'Center of buoyancy below center of gravity',
      `Center of buoyancy sits ${pyG(-dz)} mm below the center of gravity; the vehicle rolls inverted when submerged.`,
      'Move dense parts (batteries, housings) lower or add buoyancy foam above the CoG.', { metacentric_dz_mm: dz }));
  } else if (dz < METACENTRIC_WARN_MM && source === 'explicit') {
    // A derived centroid cannot see internal ballast, so only a stated CB is held to the righting margin.
    found.push(violation('mass_cog_thrust', 'DRC_BUOYANCY_MARGIN_LOW', 'warn', null, null, 'Low righting margin (CB - CG)',
      `Center of buoyancy is only ${pyG(dz)} mm above the center of gravity (margin ${pyG(METACENTRIC_WARN_MM)} mm).`,
      'Lower heavy parts or raise buoyancy to widen the CB - CG separation.', { metacentric_dz_mm: dz }));
  }
  let net = given(rig.net_buoyancy_n) ? rig.net_buoyancy_n : null;
  if (net === null && given(rig.displaced_volume_l)) {
    net = Number(rig.displaced_volume_l) / 1000 * SEAWATER_KG_M3 * GRAVITY_MPS2 - budget.total_mass_g / 1000 * GRAVITY_MPS2;
  }
  if (net !== null) {
    net = r1(net);
    metrics.net_buoyancy_n = net;
    const [low, high] = TRIM_WARN_N;
    if (net < low || net > high) {
      const [hardLow, hardHigh] = TRIM_ERROR_N;
      const severity = net < hardLow || net > hardHigh ? 'error' : 'warn';
      found.push(violation('mass_cog_thrust', 'DRC_BUOYANCY_TRIM', severity, null, null, 'Submerged buoyancy out of trim',
        `Net buoyancy ${pyG(net)} N: the vehicle ${net < 0 ? 'sinks' : 'floats'} outside the ${pyG(low)} to ${pyG(high)} N trim band the thrusters and ballast can hold.`,
        'Add or remove trim weight / foam until net buoyancy is slightly positive.', { net_buoyancy_n: net }));
    }
  }
  const depth = targetDepth(rig);
  metrics.target_depth_m = depth;
  for (const p of rig.parts) {
    const rated = partMaxDepth(p, catalog);
    if (rated === null) continue;
    if (rated === 0 && openAirPart(p)) {
      found.push(violation('mass_cog_thrust', 'DRC_DEPTH_RATING_EXCEEDED', 'error', p.part_id, null, 'Open-air sensor on a submerged hull',
        `${p.part_id} (${p.kind}) is an unsealed open-air sensor mounted on the submerged ${rig.chassis} hull.`,
        'Remove the open-air sensor or fit a pressure-rated subsea equivalent.', { target_depth_m: depth, rated_depth_m: rated }));
    } else if (depth !== null && rated < depth) {
      found.push(violation('mass_cog_thrust', 'DRC_DEPTH_RATING_EXCEEDED', 'error', p.part_id, null, 'Part depth rating exceeded',
        `${p.part_id} is rated to ${pyG(rated)} m but the mission reaches ${pyG(depth)} m.`,
        'Fit a part rated below the mission depth or raise the cage floor.', { target_depth_m: depth, rated_depth_m: rated }));
    }
  }
  return found;
}

function groundChecks(rig, catalog, budget, chassisDef, metrics) {
  const found = [];
  const bounds = chassisDef.bounds_m;
  const scale = rig.chassis_span_m / chassisDef.default_span_m;
  const groundZ = bounds[0][2];
  const halfTrack = (bounds[1][1] - bounds[0][1]) / 2 * scale;
  const height = Math.max(budget.cog_xyz_m[2] - groundZ, 0.01);
  const trackCenterY = 0.5 * (bounds[0][1] + bounds[1][1]) * scale;
  const lateralSupportMargin = halfTrack - Math.abs(budget.cog_xyz_m[1] - trackCenterY);
  const effectiveSsf = lateralSupportMargin / height;
  const ssf = pyRound(effectiveSsf, 3);
  const tipover = r1(Math.atan(effectiveSsf) * (180 / Math.PI));
  Object.assign(metrics, { ssf, tipover_angle_deg: tipover, lateral_support_margin_m: lateralSupportMargin });
  if (tipover < TIPOVER_WARN_DEG) {
    found.push(violation('mass_cog_thrust', 'DRC_UGV_ROLLOVER_RISK', tipover < TIPOVER_ERROR_DEG ? 'error' : 'warn', null, null, 'Static rollover risk',
      `Static stability factor ${pyG(ssf)} gives a ${pyG(tipover)} deg tip-over angle (margin ${pyG(TIPOVER_WARN_DEG)} deg).`,
      'Lower heavy parts or widen the track to raise the tip-over angle.', { ssf, tipover_angle_deg: tipover }));
  }
  for (const p of rig.parts) {
    const bottom = aabb(p, catalog)[0][2];
    if (bottom < groundZ - GROUND_TOLERANCE_M) {
      const mm = r1((groundZ - bottom) * 1000);
      found.push(violation('mass_cog_thrust', 'DRC_GROUND_CLEARANCE', 'error', p.part_id, null, 'Part below the ground contact plane',
        `${p.part_id} protrudes ${pyG(mm)} mm below the wheel / track ground contact plane.`,
        'Raise the mount above the ground plane or move it inside the chassis.', { protrusion_mm: mm }));
    }
  }
  return found;
}

// (scheme, endpoint, query fields) of a wiring URI, lower-cased.
function bindingParts(binding) {
  const text = (binding || '').toLowerCase();
  const at = text.indexOf('://');
  if (at < 0) return [null, text, {}];
  const rest = text.slice(at + 3);
  const q = rest.indexOf('?');
  const fields = Object.create(null);
  for (const pair of (q < 0 ? '' : rest.slice(q + 1)).split('&')) {
    const eq = pair.indexOf('=');
    const key = eq < 0 ? pair : pair.slice(0, eq);
    if (key) fields[key] = eq < 0 ? '' : pair.slice(eq + 1);
  }
  return [text.slice(0, at), q < 0 ? rest : rest.slice(0, q), fields];
}

// Rail voltage named by a binding (`power://24v`, `power://3v3`, `?v=24`, `?voltage=48`), or null.
function bindingVoltage(binding) {
  const [scheme, endpoint, fields] = bindingParts(binding);
  for (const key of ['v', 'voltage']) {
    const value = hasOwn(fields, key) ? fields[key] : null;
    if (value !== null && VOLT_NUMBER.test(value)) return Number(value);
  }
  if (scheme === 'power' || scheme === 'smbus') {
    const match = RAIL_VOLTS.exec(endpoint);
    if (match) return Number(match[1]) + (match[2] !== undefined ? Number(match[2]) / 10 : 0);
  }
  return null;
}

const isBattery = (p) => p.kind.startsWith('battery');

// Nominal pack voltage: explicit `nominal_voltage_v`, else the leading `<N> V` of the catalog description.
function packVoltage(p, catalog) {
  const row = catalog.part_defs[p.kind];
  for (const source of [p, row]) if (given(source.nominal_voltage_v)) return Number(source.nominal_voltage_v);
  const match = PACK_VOLTS.exec(row.description || '');
  return match ? Number(match[1]) : null;
}

const isLogicLevel = (p) => LOGIC_KINDS.includes(p.kind) || startsWithAny(p.kind, LOGIC_PREFIXES);

function voltageRange(p, catalog) {
  for (const source of [p, catalog.part_defs[p.kind]]) {
    if (given(source.voltage_range_v)) return [Number(source.voltage_range_v[0]), Number(source.voltage_range_v[1])];
  }
  return isLogicLevel(p) ? LOGIC_RANGE_V : WIDE_RANGE_V;
}

function voltageViolation(consumer, supplier, supply, [low, high], partId, other) {
  const hint = supply > high && high <= LOGIC_RANGE_V[1] ? BEC_HINT : `Feed ${consumer} from a rail inside its rated ${pyG(low)}-${pyG(high)} V input.`;
  return violation('bus_port_conflict', 'DRC_VOLTAGE_MISMATCH', 'error', partId, other, 'Supply voltage outside the rated input',
    `${supplier} feeds ${pyG(supply)} V into ${consumer}, rated ${pyG(low)}-${pyG(high)} V.`, hint, { supply_v: supply, max_rated_v: high });
}

function voltageChecks(rig, catalog) {
  const found = [];
  const byId = new Map(rig.parts.map((p) => [p.part_id, p]));
  for (const p of rig.parts) {
    const host = byId.get(p.connected_to) ?? null;
    if (isBattery(p)) {
      if (host === null) continue;
      const scheme = bindingParts(p.binding)[0];
      let supply = bindingVoltage(p.binding);
      if (supply === null && DATA_SCHEMES.includes(scheme)) supply = packVoltage(p, catalog);
      if (supply === null) continue;
      const rated = voltageRange(host, catalog);
      if (supply < rated[0] || supply > rated[1]) found.push(voltageViolation(host.part_id, p.part_id, supply, rated, p.part_id, host.part_id));
      continue;
    }
    const supply = given(p.supply_voltage_v) ? Number(p.supply_voltage_v) : bindingVoltage(p.binding);
    if (supply === null) continue;
    const rated = voltageRange(p, catalog);
    if (supply < rated[0] || supply > rated[1]) {
      found.push(voltageViolation(p.part_id, p.connected_to || 'The supply rail', supply, rated, p.part_id, p.connected_to ?? null));
    }
  }
  return found;
}

// Batteries, ESCs, PDBs, power-bus loads and port-providing hosts bring their own supply.
function selfPowered(p, catalog) {
  const row = catalog.part_defs[p.kind];
  return isBattery(p) || p.kind.includes('esc') || p.kind.includes('pdb') || row.bus_kind === 'power' || Object.keys(row.ports_provided).length > 0;
}

function peripheralBus(p, catalog) {
  const scheme = bindingParts(p.binding)[0] || '';
  const bus = { serial: 'uart', smbus: 'power' }[scheme] || scheme;
  return BUSES.includes(bus) ? bus : catalog.part_defs[p.kind].bus_kind;
}

function becChecks(rig, catalog) {
  const found = [];
  let worst = 0;
  for (const host of rig.parts) {
    if (!(isFcOrImu(host) && Object.keys(catalog.part_defs[host.kind].ports_provided).length)) continue;
    let load = 0, count = 0;
    for (const p of rig.parts) {
      if (p.connected_to !== host.part_id || selfPowered(p, catalog)) continue;
      if (!BEC_BUSES.includes(peripheralBus(p, catalog))) continue;
      load += p.power_w ?? catalog.part_defs[p.kind].power_w;
      count += 1;
    }
    const current = pyRound(load / BEC_VOLTS, 2);
    worst = Math.max(worst, current);
    let limit = given(host.bec_limit_a) ? host.bec_limit_a : catalog.part_defs[host.kind].bec_limit_a;
    limit = given(limit) ? Number(limit) : BEC_LIMIT_A;
    if (current > limit || current > BEC_WARN_A) {
      const watts = pyRound(load, 2);
      const over = current > limit;
      found.push(violation('bus_port_conflict', 'DRC_BEC_OVERCURRENT', over ? 'error' : 'warn', host.part_id, null,
        over ? 'Flight-controller 5 V BEC overloaded' : 'Flight-controller 5 V BEC near its limit',
        `${host.part_id} powers ${count} peripheral(s) at ${pyG(watts)} W from its 5 V BEC: ${pyG(current)} A against a ${pyG(limit)} A limit (margin ${pyG(BEC_WARN_A)} A).`,
        'Power heavy peripherals from a separate 5 V BEC or the PDB instead of the flight-controller rail.', { bec_current_a: current, bec_limit_a: limit }));
    }
  }
  return [found, worst];
}

function canChecks(rig) {
  const found = [];
  const onCan = rig.parts.filter((p) => bindingParts(p.binding)[0] === 'can');
  if (onCan.length < 2) return found;
  const hint = 'Multi-drop CAN bus has termination disabled; fit 120-ohm terminators at both bus ends.';
  if (rig.can_terminated === false) {
    found.push(violation('bus_port_conflict', 'DRC_CAN_TERMINATION', 'warn', null, null, 'CAN bus termination disabled',
      `${onCan.length} CAN nodes share a bus with termination disabled.`, hint, { can_node_count: onCan.length }));
    return found;
  }
  const hosts = new Set(onCan.map((p) => p.connected_to));
  for (const p of rig.parts) {
    if (hosts.has(p.part_id) && p.can_terminated === false) {
      found.push(violation('bus_port_conflict', 'DRC_CAN_TERMINATION', 'warn', p.part_id, null, 'CAN bus termination disabled',
        `${p.part_id} hosts a ${onCan.length}-node CAN bus with termination disabled.`, hint, { can_node_count: onCan.length }));
    }
  }
  return found;
}

function balanceRule(rig, catalog, budget, events) {
  const found = [];
  for (const e of events) {
    if (e.kind === 'THRUST_SHORTFALL') found.push(violation('mass_cog_thrust', 'DRC_THRUST_MARGIN', e.severity, null, null, 'Low hover thrust margin', e.detail, e.fix_hint));
    else if (e.kind === 'COG_IMBALANCE') found.push(violation('mass_cog_thrust', 'DRC_COG_OFFSET', e.severity, null, null, 'Off-center CoG', e.detail, e.fix_hint));
  }
  const ratio = budget.thrust_to_weight;
  const metrics = {
    total_mass_g: r1(budget.total_mass_g), thrust_to_weight: ratio === null ? null : pyRound(ratio, 2),
    cog_offset_mm: r1(budget.cog_offset_xy_m * 1000), cog_limit_mm: r1(budget.cog_limit_m * 1000),
  };
  const margin = ratio === null ? 'no vertical lift' : `thrust/weight ${pyFixed(ratio, 2)}`;
  const detail = `Total ${pyG(metrics.total_mass_g)} g, ${margin}, CoG XY offset ${pyG(metrics.cog_offset_mm)} mm within ${pyG(metrics.cog_limit_mm)} mm.`;
  const chassisDef = catalog.chassis_defs[rig.chassis];
  const domain = chassisDef.domain;
  if (domain === 'surface' || domain === 'subsurface') found.push(...hydrostaticChecks(rig, catalog, budget, chassisDef, metrics));
  else if (domain === 'ground') found.push(...groundChecks(rig, catalog, budget, chassisDef, metrics));
  return [found, detail, metrics];
}

function portsRule(rig, catalog, events) {
  const found = [];
  for (const e of events) {
    if (e.kind === 'MOUNT_WARNING' && e.detail.includes('wiring destination')) {
      found.push(violation('bus_port_conflict', 'DRC_UNWIRED_SENSOR', 'warn', e.part_id, null, 'Sensor has no wiring destination',
        `${e.part_id} has no connected_to host.`, 'Set connected_to and binding for the sensor.'));
    }
  }
  const conflicts = uartAllocations(rig, catalog).port_conflicts;
  for (const c of conflicts) {
    const code = c.kind === 'port_exhausted' ? 'DRC_PORT_EXHAUSTED' : 'DRC_PORT_CONFLICT';
    const ids = c.part_ids;
    found.push(violation('bus_port_conflict', code, 'error', ids[0], ids.length === 1 ? c.host_id : ids[1],
      code === 'DRC_PORT_EXHAUSTED' ? 'Host bus capacity exceeded' : 'Port or address collision', c.detail,
      'Move one device to a free port, address or bus.', { conflict_kind: c.kind }));
  }
  found.push(...voltageChecks(rig, catalog));
  const [bec, maxBec] = becChecks(rig, catalog);
  found.push(...bec, ...canChecks(rig));
  return [found, 'Wiring fits host ports with no UART, I2C or URI collision.', {
    conflict_count: conflicts.length, unwired_count: found.filter((v) => v.code === 'DRC_UNWIRED_SENSOR').length, max_bec_current_a: maxBec,
  }];
}

function frameRule(rig, catalog, events, audit, leverArms) {
  const found = [];
  for (const p of rig.parts) {
    if (isFcOrImu(p)) {
      try {
        rotationCode(p);
      } catch (exc) {
        found.push(violation('frame_param_completeness', 'DRC_BOARD_ROTATION', 'error', p.part_id, null, 'No standard FRD board rotation', exc.message,
          'Mount the board at a 45 or 90 degree step the controller can express.'));
      }
    }
  }
  for (const e of events) {
    if (e.kind === 'MOUNT_WARNING' && e.detail.includes('sideways')) {
      found.push(violation('frame_param_completeness', 'DRC_IMU_SIDEWAYS', 'warn', e.part_id, null, 'IMU forward axis points sideways', e.detail, e.fix_hint));
    }
  }
  // Lever arms typed in millimetres or centimetres instead of metres (browser DRC extension).
  const small = rig.chassis_span_m <= UNIT_TYPO_SPAN_M;
  const typo = new Set();
  const flagTypo = (pid, keys, xyz) => {
    const worst = Math.max(...xyz.map(Math.abs));
    if (!small || !(worst > UNIT_TYPO_M) || typo.has(pid)) return;
    typo.add(pid);
    found.push(violation('frame_param_completeness', 'DRC_LEVER_ARM_UNIT_TYPO', 'error', pid, null, 'Probable mm/cm vs m lever-arm unit typo',
      `${pid}: ${keys} puts the mount ${pyG(worst)} m from the body origin on a ${pyG(rig.chassis_span_m)} m airframe. `
      + `${pyG(worst)} m entered — did you mean ${pyG(worst / 1000)} m (${pyG(worst)} mm) or ${pyG(worst / 100)} m (${pyG(worst)} cm)?`,
      'Re-enter the lever arm in metres (FRD body frame) and reconstruct the rig again.', { max_offset_m: worst }));
  };
  for (const arm of leverArms || []) if (arm && Array.isArray(arm.raw_xyz_m)) flagTypo(arm.part_id, arm.keys, arm.raw_xyz_m);
  for (const p of rig.parts) flagTypo(p.part_id, 'mount_xyz_m', p.mount_xyz_m);
  for (const p of rig.parts) {
    if (isGnssKind(p.kind) && p.mount_xyz_m.every((v) => v === 0)) {
      found.push(violation('frame_param_completeness', 'DRC_GNSS_ZERO_LEVER_ARM', 'warn', p.part_id, null, 'GNSS lever arm left at [0, 0, 0]',
        `${p.part_id} lever arm is [0, 0, 0], so the antenna is modelled on the IMU origin; the EKF will fuse its position and heading as if it sat on the flight controller.`,
        'Measure the antenna phase-centre offset from the IMU and set its lever-arm parameters before flight.'));
    }
  }
  const cage = rig.safety_cage;
  const b = cage.bounds_m;
  const radius = Math.min(-b.x[0], b.x[1], -b.y[0], b.y[1]);
  if (cage.enabled && (radius <= 0 || b.z[1] <= 0)) {
    found.push(violation('frame_param_completeness', 'DRC_CAGE_LIMIT', 'warn', null, null, 'Cage not expressible as a home-centered geofence',
      'The enabled cage needs a positive radius and ceiling around home.', 'Include the takeoff point inside the cage bounds.'));
  }
  const metrics = { param_audit: audit !== null && audit !== undefined };
  if (audit) {
    Object.assign(metrics, { detected_stack: audit.detected_stack, checked_count: audit.checked_count, complete: audit.complete });
    for (const f of audit.findings) {
      found.push(violation('frame_param_completeness', 'DRC_PARAM_MISMATCH', f.severity, f.part_id, null, f.title, f.detail, f.fix_hint,
        { parameter: f.parameter, reboot_required: !!f.reboot_required }));
    }
    if (audit.passed && !audit.complete) {
      found.push(violation('frame_param_completeness', 'DRC_PARAM_INCOMPLETE', 'warn', null, null, 'Saved parameters cover only part of the rig',
        'The saved parameters do not include every rig-derived key.', 'Compare a full parameter backup with the rig.'));
    }
  }
  let detail = 'FC/IMU rotations map to standard FRD board codes and the cage is expressible.';
  if (!audit) detail += ' No saved parameters audited yet.';
  return [found, detail, metrics];
}

function coneSpecs(p, catalog) {
  const row = catalog.part_defs[p.kind];
  const half = row.half_extents_m;
  const volume = row.sensor_volume || {};
  const fov = p.fov_deg !== null && p.fov_deg !== undefined ? p.fov_deg : volume.default_fov_deg;
  if (isGnssOrSkySensor(p)) return ['sky_cone', [0, 0, half[2]], [0, 0, 1], SKY_HALF_ANGLE_DEG, SKY_RANGE_M];
  if (p.kind === 'optical_flow' || volume.kind === 'downward_beam') return ['downward_cone', [0, 0, -half[2]], [0, 0, -1], fov ? fov / 2 : 21, DOWN_RANGE_M];
  if (is360Scanner(p) || (row.category === 'perception' && (volume.kind === 'dome' || volume.kind === 'disc' || (fov || 0) >= RING_MIN_FOV_DEG))) {
    // A 360-degree scanner sees a horizon band, not a forward frustum; the half angle spans axis to lowest ray.
    return ['horizon_ring', [0, 0, half[2] * 0.5], [0, 0, 1], 90 - RING_ELEVATION_DEG[0], RING_RANGE_M];
  }
  if (volume.kind === 'frustum' || volume.kind === 'cone') {
    return ['frustum', [half[0], 0, 0], [1, 0, 0], fov ? Math.min(fov / 2, FORWARD_MAX_HALF_DEG) : FORWARD_MAX_HALF_DEG, FORWARD_RANGE_M];
  }
  return null;
}

function occlusionRule(rig, catalog) {
  const found = [], cones = [];
  const boxes = rig.parts.map((p) => [p.part_id, aabb(p, catalog)]);
  for (const p of rig.parts) {
    const cone = coneSpecs(p, catalog);
    if (!cone) continue;
    const [kind, offset, base, angle, reach] = cone;
    const origin = p.mount_xyz_m.map((c, i) => c + offset[i]);
    const axis = unit(rotate(p.mount_rpy_deg, base));
    const near = boxes.filter(([pid, box]) => pid !== p.part_id && pointBoxDistance(origin, box) <= reach);
    const hits = new Map();
    const rays = kind === 'horizon_ring' ? ringRays(axis) : coneRays(axis, angle);
    for (const ray of rays) {
      let best = null;
      for (const [pid, box] of near) {
        const t = rayBox(origin, ray, box, reach);
        if (t !== null && (best === null || t < best[0])) best = [t, pid];
      }
      if (best) hits.set(best[1], (hits.get(best[1]) || 0) + 1);
    }
    const total = [...hits.values()].reduce((s, n) => s + n, 0);
    const pct = r1((100 * total) / rays.length);
    const status = pct > OCCLUSION_FAIL_PCT ? 'fail' : pct > 0 ? 'warn' : 'pass';
    const ranked = [...hits.keys()].sort((a, b) => hits.get(b) - hits.get(a) || (a < b ? -1 : a > b ? 1 : 0));
    cones.push({
      part_id: p.part_id, kind, origin_xyz_m: origin.map(r4), axis_xyz: axis.map(r4), half_angle_deg: r1(angle), range_m: reach, status,
      occlusion_pct: pct, occluding_parts: ranked,
    });
    if (ranked.length) {
      const label = { sky_cone: 'GNSS sky cone', downward_cone: 'Downward sensor cone', frustum: 'Sensor FOV', horizon_ring: '360° LiDAR horizon ring' }[kind];
      const where = { sky_cone: 'upper sky cone', downward_cone: 'downward beam', frustum: 'field of view', horizon_ring: '360° scan ring' }[kind];
      const hint = {
        sky_cone: 'Raise GNSS mast or relocate occluding payload outside upper sky cone.',
        downward_cone: 'Move the occluding part out of the downward beam or relocate the sensor.',
        frustum: 'Move the occluding part out of the sensor field of view.',
        horizon_ring: 'Raise the LiDAR above, or move the occluding part out of, its 360° scan ring.',
      }[kind];
      found.push(violation('sensor_fov_occlusion', 'DRC_SENSOR_OCCLUSION', status === 'fail' ? 'error' : 'warn', p.part_id, ranked[0],
        `${label} occluded (${pyFloat(pct)}%)`, `${ranked.join(', ')} intersects ${p.part_id} ${where} (${pyFloat(pct)}% occluded).`, hint, { occlusion_pct: pct }));
    }
  }
  const worst = cones.length ? Math.max(...cones.map((c) => c.occlusion_pct)) : 0;
  const detail = cones.length ? `${cones.length} sensor cone(s) clear of mounted parts (max occlusion ${pyFloat(worst)}%).` : 'No GNSS sky cone or sensor field of view to test.';
  return [found, detail, { max_occlusion_pct: worst, cone_count: cones.length }, cones];
}

function highCurrent(p, catalog) {
  const row = catalog.part_defs[p.kind];
  const binding = (p.binding || '').toLowerCase();
  return p.kind === 'battery' || row.bus_kind === 'power' || binding.startsWith('power://') || binding.startsWith('smbus://') || (p.power_w ?? row.power_w) >= HIGH_CURRENT_W;
}

function keepoutRule(rig, catalog) {
  const found = [], zones = [], measured = [];
  const sources = rig.parts.filter((p) => highCurrent(p, catalog));
  const external = rig.parts.filter((p) => isExternalCompass(p));
  const internal = rig.parts.filter((p) => isFcOrImu(p) && !external.includes(p));
  for (const p of [...external, ...internal]) {
    const role = external.includes(p) ? 'external_gnss_mag' : external.length ? 'internal_fc_mag_backup' : 'internal_fc_mag';
    const center = p.mount_xyz_m;
    const candidates = sources.filter((s) => s.part_id !== p.part_id).map((s) => [pointBoxDistance(center, aabb(s, catalog)), s.part_id])
      .sort((a, b) => a[0] - b[0] || (a[1] < b[1] ? -1 : a[1] > b[1] ? 1 : 0));
    const [distance, source] = candidates.length ? candidates[0] : [null, null];
    const mm = distance === null ? null : r1(distance * 1000);
    let status = 'pass';
    if (role !== 'internal_fc_mag_backup' && mm !== null) {
      measured.push(mm);
      status = mm < KEEPOUT_MM ? 'fail' : mm < KEEPOUT_WARN_MM ? 'warn' : 'pass';
    }
    zones.push({
      compass_part_id: p.part_id, compass_role: role, center_xyz_m: center.map(r4), keepout_radius_m: KEEPOUT_MM / 1000, keepout_radius_mm: KEEPOUT_MM,
      nearest_source_id: source, measured_distance_m: distance === null ? null : r4(distance), measured_distance_mm: mm, status,
    });
    if (status !== 'pass') {
      found.push(violation('compass_magnetic_keepout', 'DRC_MAG_KEEPOUT', status === 'fail' ? 'error' : 'warn', p.part_id, source,
        `Compass keep-out violated (${pyFloat(mm)} mm < ${pyG(KEEPOUT_WARN_MM)} mm)`,
        `${source} is ${pyFloat(mm)} mm from the ${p.part_id} magnetometer (keep-out ${pyG(KEEPOUT_MM)} mm, margin ${pyG(KEEPOUT_WARN_MM)} mm).`,
        `Move the compass or GNSS mast, or route battery and ESC leads at least ${pyG(KEEPOUT_WARN_MM)} mm away.`, { measured_distance_mm: mm }));
    }
  }
  const least = measured.length ? Math.min(...measured) : null;
  let detail;
  if (!zones.length) detail = 'No magnetometer modeled.';
  else if (least === null) detail = 'No high-current source near an active magnetometer.';
  else detail = `Active magnetometers clear high-current sources (min ${pyFloat(least)} mm, keep-out ${pyG(KEEPOUT_MM)} mm).`;
  return [found, detail, { keepout_radius_mm: KEEPOUT_MM, min_measured_mm: least }, zones];
}

// Six agent DRC rules in fixed order. `leverArms` (from a reconstruction) lets the frame rule cite the
// parameter keys behind a probable unit typo even when the reference fell back to a default mount.
export function runDrc(rig, catalog, audit = null, leverArms = null) {
  const copy = clone(rig);
  const [, events] = inspectMounts(copy, catalog);
  const results = [clearanceRule(copy, catalog, events), balanceRule(copy, catalog, copy.budget, events), portsRule(copy, catalog, events),
    frameRule(copy, catalog, events, audit, leverArms)];
  const occ = occlusionRule(copy, catalog);
  results.push(occ.slice(0, 3));
  const keep = keepoutRule(copy, catalog);
  results.push(keep.slice(0, 3));
  const order = copy.parts.map((p) => p.part_id);
  const rules = [], violations = [];
  RULES.forEach(([ruleId, category, label], i) => {
    const [found, detail0, metrics] = results[i];
    const severity = found.some((v) => v.severity === 'error') ? 'error' : found.length ? 'warn' : 'ok';
    const detail = found.length ? uniq(found.map((v) => v.detail)).join(' ') : detail0;
    const affected = new Set(found.flatMap((v) => [v.part_id, v.interfering_part_id]));
    rules.push({
      rule_id: ruleId, category, label, status: { error: 'fail', warn: 'warn', ok: 'pass' }[severity], severity, detail,
      affected_parts: order.filter((pid) => affected.has(pid)), metrics,
    });
    violations.push(...found);
  });
  const errors = violations.filter((v) => v.severity === 'error').length;
  return {
    schema: DRC_SCHEMA, rig_id: rig.rig_id, revision_num: rig.revision_num ?? 1, chassis: rig.chassis, passed: !errors, exit_code: errors ? 1 : 0,
    summary: { error_count: errors, warn_count: violations.filter((v) => v.severity === 'warn').length, pass_count: rules.filter((r) => r.status === 'pass').length, total_rules: rules.length },
    cli_command: DRC_CLI, rules, violations, overlays: { fov_cones: occ[3], magnetic_keepouts: keep[3] },
  };
}

export function buildHumanSignoff(rig, qgc, rev) {
  const moves = rev && rev.has_diff ? rev.part_diffs.length : 0;
  const geometry = moves
    ? `Inspect 3D ghost wireframe and movement delta vectors (${moves} part change(s) from Rev ${rev.from_revision} to Rev ${rev.to_revision}).`
    : 'Inspect 3D ghost wireframe and movement delta vectors.';
  const reboot = !!(qgc && qgc.reboot_required);
  const params = reboot ? qgc.reboot_params.join(', ') : 'none';
  return {
    schema: 'musubi.studio.human-signoff/1', status: 'HUMAN_REVIEW_REQUIRED', agent_auto_pass_allowed: false,
    authority_note: 'Exclusive human sign-off. Agents resolve Agent ERC/DRC items above and must never auto-approve QGC parameter writes, reboots, or physical bench checks.',
    sections: [
      { id: 'rev_geometry_intent', title: 'Rev N -> Rev N+1 3D Placement Intent', requires_reboot: false, summary: geometry,
        items: [{ id: 'confirm_3d_moves', label: '3D placement & rotation deltas match mechanical design intent', checked: false }] },
      { id: 'qgc_param_reboot', title: 'QGC Safe Patch & Reboot Approval', requires_reboot: reboot,
        summary: `Verify parameter diff table, UART mapping, and [REBOOT REQUIRED] flags (reboot: ${params}).`,
        items: [{ id: 'confirm_qgc_diff', label: 'Approve QGC diff patch (existing calibration/RC/PID preserved)', checked: false },
          { id: 'confirm_fc_reboot', label: 'Acknowledge [REBOOT REQUIRED] parameters and FC reboot in QGC', checked: false }] },
      { id: 'physical_bench_props_off', title: 'Physical Bench & Props-Off Check', requires_reboot: false,
        summary: 'Verify caliper offsets, wiring slack, anti-vibration mount, and attitude signs.',
        items: [{ id: 'caliper_dims', label: 'Caliper X/Y/Z offsets match 1-Page Bench Sheet (+/- 5 mm)', checked: false },
          { id: 'wiring_antivib', label: 'Wiring slack, connector locks & FC anti-vibration pad checked', checked: false },
          { id: 'props_off_tilt_heading', label: 'Props OFF: Nose up = Pitch +, Right bank = Roll +, NED/ENU heading aligned', checked: false }] },
    ],
  };
}

// ---------------------------------------------------------------- 1-page bench sheet
const SHEET_SCHEMA = 'musubi.studio.bench-sheet/1';
const ORIGIN_NOTE = 'FC center reference [0, 0, 0] FLU (+X Forward, +Y Left, +Z Up)';
const BODY_ORIGIN_NOTE = 'Body origin [0, 0, 0] FLU (+X Forward, +Y Left, +Z Up); no flight controller mounted';
const PROPS_OFF_CHECKS = [
  ['caliper_offsets', 'Caliper offsets (+/- 5 mm vs sheet) & fasteners torqued'],
  ['harness_strain', 'Harness slack, connector locks & FC anti-vibration pad clearance'],
  ['compass_keepout', 'High-current battery/ESC leads clear compass keep-out zone'],
  ['attitude_pitch_roll', 'Props OFF: Nose up = Pitch +, Right bank = Roll + in QGC'],
  ['heading_ned_enu', 'Props OFF: North/East 90 deg heading matches QGC compass & GNSS'],
];
const AXES = [['+X', '-X'], ['+Y', '-Y'], ['+Z', '-Z']];
const SHEET_CSS = `
@page { size: A4; margin: 10mm; }
* { box-sizing: border-box; }
body { font: 10px/1.35 system-ui, -apple-system, "Segoe UI", sans-serif; color: #111; margin: 0; }
h1 { font-size: 15px; margin: 0 0 2px; }
h2 { font-size: 11px; margin: 8px 0 3px; text-transform: uppercase; letter-spacing: .04em; }
p { margin: 2px 0; }
table { width: 100%; border-collapse: collapse; margin-bottom: 4px; }
th, td { border: 1px solid #999; padding: 2px 4px; text-align: left; vertical-align: top; }
th { background: #eee; }
td.num { text-align: right; font-variant-numeric: tabular-nums; }
.meta { color: #444; }
.box { display: inline-block; width: 9px; height: 9px; border: 1px solid #111; margin-right: 5px; }
@media print { body { -webkit-print-color-adjust: exact; print-color-adjust: exact; } }
`;

const mmOf = (v) => r1(v * 1000);
const cell = (v) => String(v).replace(/\|/g, '\\|');

function arrow(rpy) {
  const v = forwardVec(rpy);
  let axis = 0;
  for (let i = 1; i < 3; i++) if (Math.abs(v[i]) > Math.abs(v[axis])) axis = i;
  const label = AXES[axis][v[axis] >= 0 ? 0 : 1];
  return `Fwd ${label} (${rpy.map((x) => pyG(r1(x))).join(', ')} deg)`;
}

function addressOrBaud(row) {
  const [scheme, endpoint] = parseBinding(row.binding);
  if (row.bus === 'uart') return `${row.baud} bps`;
  if (row.bus === 'i2c' && row.port_label) return `I2C ${row.port_label}`;
  if (row.bus === 'can') return `CAN ${endpoint || 'bus'}`;
  return endpoint || scheme || '-';
}

function paramText(row) {
  const groups = [];
  for (const [name, key] of [['PX4', 'px4_params'], ['AP', 'ardupilot_params']]) {
    const entries = Object.entries(row[key]);
    if (entries.length) groups.push(`${name}: ` + entries.map(([k, v]) => `${k}=${v}`).join(', '));
  }
  return groups.join(' | ') || '-';
}

function sheetMarkdown(s, notes) {
  const c = s.target_cog_mm;
  const out = ['# 1-Page Bench Wiring & Caliper Sheet', `${s.rig_name} · ${s.chassis} · rig ${s.rig_id} rev ${s.revision_num}`,
    `Origin: ${s.origin_note} (reference part: ${s.reference_part_id || 'none'})`,
    `Total mass ${pyG(s.total_mass_g)} g · target CoG x ${pyG(c.x_mm)} / y ${pyG(c.y_mm)} / z ${pyG(c.z_mm)} mm · XY offset ${pyG(c.xy_offset_mm)} of ${pyG(c.xy_limit_mm)} mm`,
    ...notes, '', '## Caliper offsets from FC center (mm)', '| Part | Kind | Fwd X | Left Y | Up Z | Orientation | Mass g |', '|---|---|---:|---:|---:|---|---:|'];
  out.push(...s.caliper_rows.map((r) => '| ' + [`${r.part_id} (${r.label})`, r.kind, pyG(r.fwd_x_mm), pyG(r.left_y_mm), pyG(r.up_z_mm), r.orientation_arrow, pyG(r.mass_g)].map(cell).join(' | ') + ' |'));
  out.push('', '## Wiring matrix', '| Host port | Device | Bus | Binding | Address / baud | QGC parameters |', '|---|---|---|---|---|---|');
  out.push(...s.wiring_matrix.map((r) => '| ' + [r.host_port, `${r.device_id} (${r.device_label})`, r.bus, r.binding || '-', r.address_or_baud, r.qgc_params].map(cell).join(' | ') + ' |'));
  if (!s.wiring_matrix.length) out.push('| - | No wired peripheral | - | - | - | - |');
  out.push('', '## Props-off final checks (human)', ...s.props_off_checks.map((x) => `- [ ] ${x.label}`));
  return out.join('\n') + '\n';
}

function sheetHtml(s, notes) {
  const e = htmlEscape;
  const c = s.target_cog_mm;
  const caliper = s.caliper_rows.map((r) => `<tr><td>${e(r.part_id)}<br><span class="meta">${e(r.label)}</span></td><td>${e(r.kind)}</td>`
    + `<td class="num">${pyG(r.fwd_x_mm)}</td><td class="num">${pyG(r.left_y_mm)}</td><td class="num">${pyG(r.up_z_mm)}</td><td>${e(r.orientation_arrow)}</td>`
    + `<td class="num">${pyG(r.mass_g)}</td><td></td></tr>`).join('');
  const wiring = s.wiring_matrix.map((r) => `<tr><td>${e(r.host_port)}</td><td>${e(r.device_id)}<br><span class="meta">${e(r.device_label)}</span></td>`
    + `<td>${e(r.bus)}</td><td>${e(r.binding || '-')}</td><td>${e(r.address_or_baud)}</td><td>${e(r.qgc_params)}</td><td></td></tr>`).join('')
    || '<tr><td colspan="7">No wired peripheral</td></tr>';
  const checks = s.props_off_checks.map((x) => `<li><span class="box"></span>${e(x.label)}</li>`).join('');
  const meta = notes.map((line) => `<p>${e(line)}</p>`).join('');
  return '<!doctype html><html lang="en"><head><meta charset="utf-8">'
    + `<title>${e(s.filename_html)}</title><style>${SHEET_CSS}</style></head><body>`
    + '<h1>1-Page Bench Wiring &amp; Caliper Sheet</h1>'
    + `<p class="meta">${e(s.rig_name)} · ${e(s.chassis)} · rig ${e(s.rig_id)} rev ${s.revision_num}</p>`
    + `<p>Origin: ${e(s.origin_note)} (reference part: ${e(s.reference_part_id || 'none')})</p>`
    + `<p>Total mass ${pyG(s.total_mass_g)} g · target CoG x ${pyG(c.x_mm)} / y ${pyG(c.y_mm)} / z ${pyG(c.z_mm)} mm · XY offset ${pyG(c.xy_offset_mm)} of ${pyG(c.xy_limit_mm)} mm</p>${meta}`
    + '<h2>Caliper offsets from FC center (mm)</h2><table><thead><tr><th>Part</th><th>Kind</th><th>Fwd X</th>'
    + '<th>Left Y</th><th>Up Z</th><th>Orientation</th><th>Mass g</th><th>Measured</th></tr></thead>'
    + `<tbody>${caliper}</tbody></table>`
    + '<h2>Wiring matrix</h2><table><thead><tr><th>Host port</th><th>Device</th><th>Bus</th><th>Binding</th>'
    + '<th>Address / baud</th><th>QGC parameters</th><th>OK</th></tr></thead>'
    + `<tbody>${wiring}</tbody></table>`
    + `<h2>Props-off final checks (human)</h2><ul style="list-style:none;padding:0">${checks}</ul>`
    + '</body></html>\n';
}

export function buildBenchSheet(rig, catalog, qgc = null, drc = null) {
  const reference = rig.parts.find((p) => FC_KINDS.includes(p.kind)) || null;
  const origin = reference ? reference.mount_xyz_m : [0, 0, 0];
  const budget = rig.budget;
  const cog = budget.cog_xyz_m;
  const stem = `${rig.chassis}-rev${rig.revision_num ?? 1}-bench-sheet`;
  const counts = new Map();
  const wiring = uartAllocations(rig, catalog).allocations.map((row) => {
    const key = `${row.host_id}\u0000${row.bus}`;
    counts.set(key, (counts.get(key) || 0) + 1);
    let port = `${row.bus.toUpperCase()}${counts.get(key)}`;
    if (row.port_label) port += ` (${row.port_label})`;
    if (row.conflict) port += ' CONFLICT';
    return {
      host_port: `${row.host_id} : ${port}`, device_id: row.part_id, device_label: row.part_label, bus: row.bus, binding: row.binding,
      address_or_baud: addressOrBaud(row), qgc_params: paramText(row),
    };
  });
  const sheet = {
    schema: SHEET_SCHEMA, rig_id: rig.rig_id, rig_name: rig.name, chassis: rig.chassis, revision_num: rig.revision_num ?? 1,
    origin_note: reference ? ORIGIN_NOTE : BODY_ORIGIN_NOTE, reference_part_id: reference ? reference.part_id : null,
    reference_mount_xyz_m: origin.map(r4),
    target_cog_mm: { x_mm: mmOf(cog[0] - origin[0]), y_mm: mmOf(cog[1] - origin[1]), z_mm: mmOf(cog[2] - origin[2]), xy_offset_mm: mmOf(budget.cog_offset_xy_m), xy_limit_mm: mmOf(budget.cog_limit_m) },
    total_mass_g: r1(budget.total_mass_g),
    caliper_rows: rig.parts.map((p) => ({
      part_id: p.part_id, label: p.label, kind: p.kind, fwd_x_mm: mmOf(p.mount_xyz_m[0] - origin[0]), left_y_mm: mmOf(p.mount_xyz_m[1] - origin[1]),
      up_z_mm: mmOf(p.mount_xyz_m[2] - origin[2]), body_xyz_mm: p.mount_xyz_m.map(mmOf), rpy_deg: p.mount_rpy_deg.map(r1),
      orientation_arrow: arrow(p.mount_rpy_deg), mass_g: r1(p.mass_g ?? catalog.part_defs[p.kind].mass_g),
    })),
    wiring_matrix: wiring, props_off_checks: PROPS_OFF_CHECKS.map(([id, label]) => ({ id, label })),
    filename_md: stem + '.md', filename_html: stem + '.html',
  };
  const notes = [];
  if (drc) {
    const s = drc.summary;
    notes.push(`Agent DRC: ${drc.passed ? 'PASS' : 'FAIL'} (${s.error_count} errors, ${s.warn_count} warnings, ${s.pass_count}/${s.total_rules} rules pass)`);
  }
  if (qgc) notes.push(`QGC safe patch (${qgc.active_stack}): [REBOOT REQUIRED] ${qgc.reboot_params.join(', ') || 'none'}`);
  notes.push('Sign-off: human only. Agents never tick these boxes.');
  sheet.markdown = sheetMarkdown(sheet, notes);
  sheet.html = sheetHtml(sheet, notes);
  if (Object.values(sheet.target_cog_mm).some((v) => !Number.isFinite(v))) throw new Error('bench sheet outside numeric range');
  return sheet;
}

// ---------------------------------------------------------------- revisions and run assembly
export function buildRevDiff(before, after, catalog) {
  if (!before) {
    const cog = after.budget.cog_xyz_m.map(r4);
    return {
      schema: 'musubi.studio.rev-diff/1', has_diff: false, from_rig_id: null, to_rig_id: after.rig_id, from_revision: null,
      to_revision: after.revision_num ?? 1, part_diffs: [], cog_diff: { from_xyz_m: cog, to_xyz_m: [...cog], delta_mm: 0 },
    };
  }
  const old = new Map(before.parts.map((p) => [p.part_id, p]));
  const next = new Map(after.parts.map((p) => [p.part_id, p]));
  const order = [...after.parts.map((p) => p.part_id), ...before.parts.map((p) => p.part_id).filter((pid) => !next.has(pid))];
  const diffs = [];
  for (const pid of order) {
    const a = old.get(pid), b = next.get(pid);
    let change;
    if (a && b) {
      const moved = a.mount_xyz_m.some((x, i) => Math.abs(x - b.mount_xyz_m[i]) > 1e-9);
      const rotated = a.mount_rpy_deg.some((x, i) => Math.abs(x - b.mount_rpy_deg[i]) > 1e-9);
      if (!moved && !rotated) continue;
      change = moved && rotated ? 'moved_and_rotated' : moved ? 'moved' : 'rotated';
    } else change = b ? 'added' : 'removed';
    const p = b || a;
    const defs = catalog.part_defs[p.kind];
    const row = {
      part_id: pid, kind: p.kind, label: p.label, change, from_xyz_m: a ? a.mount_xyz_m.map(r4) : null, to_xyz_m: b ? b.mount_xyz_m.map(r4) : null,
      delta_xyz_m: null, delta_xyz_mm: null, distance_mm: null, from_rpy_deg: a ? a.mount_rpy_deg.map(r4) : null, to_rpy_deg: b ? b.mount_rpy_deg.map(r4) : null,
      delta_rpy_deg: null, half_extents_m: defs ? [...defs.half_extents_m] : null,
    };
    if (a && b) {
      const delta = a.mount_xyz_m.map((x, i) => b.mount_xyz_m[i] - x);
      Object.assign(row, {
        delta_xyz_m: delta.map(r4), delta_xyz_mm: delta.map((v) => r1(v * 1000)), distance_mm: r1(Math.hypot(...delta) * 1000),
        delta_rpy_deg: a.mount_rpy_deg.map((x, i) => r4(b.mount_rpy_deg[i] - x)),
      });
    }
    diffs.push(row);
  }
  const ca = before.budget.cog_xyz_m, cb = after.budget.cog_xyz_m;
  const shift = r1(dist(ca, cb) * 1000);
  return {
    schema: 'musubi.studio.rev-diff/1', has_diff: !!diffs.length || shift > 0, from_rig_id: before.rig_id, to_rig_id: after.rig_id,
    from_revision: before.revision_num ?? 1, to_revision: after.revision_num ?? 1, part_diffs: diffs,
    cog_diff: { from_xyz_m: ca.map(r4), to_xyz_m: cb.map(r4), delta_mm: shift },
  };
}

const travelDistance = (frames) => frames.slice(1).reduce((s, f, i) => s + dist(frames[i].real_xyz_m, f.real_xyz_m), 0);
export const isStaticCheck = (run) => run.source === 'rig_inspection' || run.frames.length <= 1 || travelDistance(run.frames) < 0.05;

export function buildRunComparison(run, before) {
  const statik = isStaticCheck(run);
  const travel = travelDistance(run.frames);
  const beforeKind = before ? (isStaticCheck(before) ? 'static_check' : 'flight') : null;
  const toGap = run.summary.max_divergence_m;
  const row = {
    schema: 'musubi.studio.run-comparison/1', run_kind: statik ? 'static_check' : 'flight', is_static_check: statik, travel_distance_m: r4(travel),
    compared_run_id: before ? before.run_id : null, compared_run_kind: beforeKind, comparable_drift: false, from_max_divergence_m: null,
    to_max_divergence_m: null, delta_divergence_m: null,
  };
  if (statik) {
    return { ...row, status: 'STATIC_CHECK', badge_label: 'STATIC CHECK',
      reason: `Static inspection / bench run (${pyFixed(travel, 2)} m travel) is excluded from flight trajectory drift comparison.` };
  }
  row.to_max_divergence_m = toGap;
  if (!before) return { ...row, status: 'FLIGHT_SINGLE', badge_label: 'FLIGHT · NO BASELINE', reason: 'No earlier flight run to compare trajectory drift against.' };
  if (beforeKind === 'static_check') {
    return { ...row, status: 'BASELINE_STATIC', badge_label: 'BASELINE STATIC', reason: 'The selected baseline is a static check, so trajectory drift is not comparable.' };
  }
  const fromGap = before.summary.max_divergence_m;
  const delta = toGap - fromGap;
  const status = Math.abs(delta) <= 0.01 ? 'UNCHANGED' : delta < 0 ? 'IMPROVED' : 'REGRESSED';
  return { ...row, status, badge_label: status, comparable_drift: true, from_max_divergence_m: fromGap, delta_divergence_m: r4(delta),
    reason: `Maximum divergence ${pyG(fromGap)} m -> ${pyG(toGap)} m between two flight runs.` };
}

const plusFixed = (v, n) => (v > 0 || Object.is(v, 0) ? '+' : '') + pyFixed(v, n);

export function rigChanges(before, after) {
  const changes = [];
  for (const key of ['chassis', 'chassis_span_m', 'safety_cage']) {
    if (JSON.stringify(before[key]) !== JSON.stringify(after[key])) changes.push(`${key} changed from ${pyStr(before[key], key === 'chassis_span_m')} to ${pyStr(after[key], key === 'chassis_span_m')}`);
  }
  const old = new Map(before.parts.map((p) => [p.part_id, p]));
  const next = new Map(after.parts.map((p) => [p.part_id, p]));
  for (const pid of [...new Set([...old.keys(), ...next.keys()])].sort()) {
    if (!old.has(pid)) { changes.push(`${pid} added (${next.get(pid).kind})`); continue; }
    if (!next.has(pid)) { changes.push(`${pid} removed (${old.get(pid).kind})`); continue; }
    const a = old.get(pid), b = next.get(pid);
    for (const key of ['kind', 'mount_xyz_m', 'connected_to', 'binding', 'mass_g', 'power_w', 'capacity_wh', 'fov_deg', 'range_m']) {
      const x = a[key] ?? null, y = b[key] ?? null;
      if (JSON.stringify(x) !== JSON.stringify(y)) {
        const mount = key === 'mount_xyz_m';
        changes.push(`${pid} ${mount ? 'moved' : key} ${mount ? floatList(x) : pyStr(x)} -> ${mount ? floatList(y) : pyStr(y)}${mount ? ' m' : ''}`);
      }
    }
    ['roll', 'pitch', 'yaw'].forEach((axis, i) => {
      const x = a.mount_rpy_deg[i], y = b.mount_rpy_deg[i];
      if (x !== y) changes.push(`${pid} rotated ${axis} ${plusFixed(x, 1)}° -> ${pyFixed(y, 1)}°`);
    });
  }
  const ca = before.budget.cog_offset_xy_m, cb = after.budget.cog_offset_xy_m;
  if (ca !== cb) changes.push(`CoG offset ${pyFixed(ca, 4)} m -> ${pyFixed(cb, 4)} m`);
  return changes;
}

export function iterationDiff(before, after) {
  const outcomes = {};
  for (const [prefix, run] of [['from', before], ['to', after]]) {
    outcomes[prefix + '_verdict'] = run.verdict;
    outcomes[prefix + '_max_divergence_m'] = run.summary.max_divergence_m;
    outcomes[prefix + '_safety_blocks'] = run.summary.safety_blocks_count;
  }
  return {
    from_run_id: before.run_id, to_run_id: after.run_id, from_revision: before.rig.revision_num, to_revision: after.rig.revision_num,
    rig_changes: rigChanges(before.rig, after.rig), outcome_changes: outcomes,
  };
}

// Studio run entry as listed in the run rail.
export function runEntry(run) {
  const statik = isStaticCheck(run);
  return {
    run_id: run.run_id, title: run.title, subtitle: run.subtitle, verdict: run.verdict, source: run.source, created_at_ms: run.created_at_ms,
    chassis: run.rig.chassis, rig_id: run.rig.rig_id, run_kind: statik ? 'static_check' : 'flight', is_static_check: statik,
  };
}

const ATTACHED = ['drc_report', 'qgc_diff', 'rev_diff', 'bench_sheet', 'run_comparison', 'human_signoff_checklist', 'iteration_diff'];

// The computed review panels the Studio attaches to every run it returns (studio_store._attach).
import { compileAutoDirectorScene } from './spatial_ui.js';
import { stoppingCone } from './director.js';

function advisoryNotchProposal(frames) {
  let peak;
  for(const {vib} of frames) {
    if(vib?.dom_freq_hz>0 && (!peak || (vib.rms_mps2??0)>(peak.rms_mps2??0))) peak=vib;
  }
  if(!peak) return null;
  const freq=peak.dom_freq_hz, crossover=Math.min(20,freq/2);
  return {requires_explicit_human_approval:true,INS_HNTCH_FREQ:freq,IMU_GYRO_DNF_FREQ:freq,
    phase_lag_penalty_deg:Math.atan2(freq*crossover/5,freq**2-crossover**2)/RAD,crossover_hz:crossover,
    model_assumptions:['Analog notch Q=5; illustrative crossover, not measured loop phase.']};
}

export function attachRun(run, catalog, { before = null, parentRig = null } = {}) {
  for (const key of ATTACHED) delete run[key];
  if (before) run.iteration_diff = iterationDiff(before, run);
  const rig = run.rig;
  const audit = run.param_audit || null;
  const drc = runDrc(rig, catalog, audit, run.reconstruction?.lever_arms || run.lever_arm_inputs || null);
  const qgc = buildQgcDiff(rig, catalog, { prevRig: parentRig, activeStack: audit?.detected_stack || 'px4' });
  const rev = buildRevDiff(parentRig || (before ? before.rig : null), rig, catalog);
  const comparison = buildRunComparison(run, before);
  Object.assign(run, {
    drc_report: drc, qgc_diff: qgc, rev_diff: rev, bench_sheet: buildBenchSheet(rig, catalog, qgc, drc), run_comparison: comparison,
    human_signoff_checklist: buildHumanSignoff(rig, qgc, rev),
    advisory_notch_proposal: advisoryNotchProposal(run.frames??[]),
  });
  run.spatial_scene = compileAutoDirectorScene(run, run.frames?.[0] || {}, catalog);
  if (run.iteration_diff) Object.assign(run.iteration_diff, { comparison_status: comparison.status, comparable_drift: comparison.comparable_drift });
  if (run.source === 'rig_inspection' || comparison.is_static_check) {
    run.comparison = { ...run.comparison, status: 'STATIC_CHECK', eligible: false, reason: 'static_bench_pose' };
  }
  return run;
}

// physics_budget accumulates masses, power, capacity and moments as floats.
const BUDGET_FLOATS = ['payload_mass_g', 'total_mass_g', 'thrust_to_weight', 'cog_xyz_m', 'thrust_center_xy_m', 'cog_offset_xy_m',
  'cog_limit_m', 'avionics_power_w', 'est_total_power_w', 'battery_capacity_wh', 'est_endurance_min'];
function typedBudget(budget) {
  return Object.fromEntries(Object.entries(budget).map(([k, v]) => [k, BUDGET_FLOATS.includes(k) ? asFloat(v) : v]));
}

// Geofence limits read from parameters are floats; the chassis defaults keep their catalog type.
function typedCage(cage, floats) {
  if (!floats || !cage?.bounds_m) return cage;
  const b = cage.bounds_m;
  const z = floats.ceiling ? [b.z[0] === b.z[1] - 1 ? asFloat(b.z[0]) : b.z[0], asFloat(b.z[1])] : b.z;
  const xy = (axis) => (floats.radius ? asFloat(b[axis]) : b[axis]);
  return { ...cage, bounds_m: { ...b, x: xy('x'), y: xy('y'), z } };
}

export function brief(run, { partId = null, eventId = null, studioDir = '/tmp/musubi-studio', cageFloats = run.reconstruction?.cage_source || null } = {}) {
  let parts = run.rig.parts;
  let events = run.events;
  if (partId !== null) {
    parts = parts.filter((p) => p.part_id === partId);
    if (!parts.length) throw new Error('unknown part_id');
  }
  if (eventId !== null) {
    events = events.filter((e) => e.event_id === eventId);
    if (!events.length) throw new Error('unknown event_id');
  } else if (partId) events = events.filter((e) => e.part_id === partId);
  const source = run.reconstruction?.source_name;
  // Browser-local runs live only in this tab, so the check rebuilds them from the same file.
  const command = source
    ? `PYTHONPATH=python python3 -m musubi_bench.cli --reconstruct ${shQuote(source)} --drc`
    : `PYTHONPATH=python python3 -m musubi_bench.cli --studio-dir ${shQuote(studioDir)} --drc --json`;
  const rig = run.rig;
  const cmp = run.comparison;
  const lines = [`# ${run.title}`, `${rig.name} (${rig.chassis}) · ${run.verdict}`, run.summary.headline, '## How this is measured', cmp.basis_note, `Reference: ${cmp.reference_label}.`];
  if (cmp.has_secondary) {
    const valid = run.frames.filter((f) => f.comparison_valid ?? true);
    const peak = valid.reduce((best, f) => (dist(f.ghost_xyz_m, f.real_xyz_m) > dist(best.ghost_xyz_m, best.real_xyz_m) ? f : best), valid[0]);
    lines.push(`Compared track: ${cmp.secondary_label}. Maximum ${cmp.delta_label}: ${pyFloat(pyRound(run.summary.max_divergence_m, 2))} m.`,
      `At ${pyFixed(peak.t_s, 2)} s, ${cmp.reference_label} was at ${floatList(peak.real_xyz_m.map((v) => pyRound(v, 2)))} m and ${cmp.secondary_label} at ${floatList(peak.ghost_xyz_m.map((v) => pyRound(v, 2)))} m.`);
  } else {
    lines.push(run.source !== 'rig_inspection' ? 'Single observation stream.' : 'Static inspection pose.');
  }
  lines.push('## Physical budget', pyJson(typedBudget(rig.budget), false), '## Pre-Arm', run.pre_arm.status);
  lines.push(...run.pre_arm.checks.map((c) => `- ${c.label} · ${c.status} · ${c.detail}`));
  if (run.iteration_diff) {
    const d = run.iteration_diff;
    // max_divergence_m is round(float, 4) in the reference, so it prints as 0.0.
    const outcomes = Object.fromEntries(Object.entries(d.outcome_changes).map(([k, v]) => [k, k.endsWith('_max_divergence_m') ? asFloat(v) : v]));
    lines.push('## Iteration diff', `Rev ${d.from_revision} → Rev ${d.to_revision}`, ...d.rig_changes, pyJson(outcomes));
  }
  if (run.field_notes?.length) {
    lines.push('## Builder field notes');
    lines.push(...run.field_notes.map((n) => `- ${pyFixed(n.t_s, 3)} s · ${n.part_id || 'rig'} · ${n.author} · ${n.text}`));
  }
  lines.push('## Mounted parts');
  for (const p of parts) {
    lines.push(`- ${p.part_id} · ${p.kind} · mount_xyz_m=${floatList(p.mount_xyz_m)} · mount_rpy_deg=${pyRepr(p.mount_rpy_deg)} · binding=${pyStr(p.binding)} · ${p.status}`);
    if (p.issue_title) lines.push(`  ${p.issue_title}. ${p.issue_detail || ''}`);
  }
  for (const e of events) lines.push(`- ${pyFixed(e.t_s, 3)} s at ${floatList(e.xyz_m)} m · ${e.title}. ${e.detail} ${e.fix_hint}`);
  lines.push('Keep the observation path strictly read-only (egress=0; Studio evaluates pose bounds offline on recorded runs and sends zero device commands).',
    `Cage settings: ${pyJson(typedCage(rig.safety_cage, cageFloats))}`, '## Verify from the checkout', command);
  return { schema: 'musubi.studio.brief/1', run_id: run.run_id, title: run.title, markdown: lines.join('\n\n'), verify_command: command };
}

// ---------------------------------------------------------------- reconstruction from parameters
const RECON_SCHEMA = 'musubi.uxv.rig-reconstruct/1';
const NAME = /^[A-Za-z][A-Za-z0-9_]{0,63}$/;
const PX4_PORTS = new Map([[101, ['telem1', 'SER_TEL1_BAUD']], [102, ['telem2', 'SER_TEL2_BAUD']], [103, ['telem3', 'SER_TEL3_BAUD']],
  [104, ['telem4', 'SER_TEL4_BAUD']], [201, ['gps1', 'SER_GPS1_BAUD']], [202, ['gps2', 'SER_GPS2_BAUD']], [203, ['gps3', 'SER_GPS3_BAUD']],
  [6, ['uart6', null]], [300, ['rc_port', null]], [301, ['wifi', null]]]);
const PX4_RANGE_CFG = ['SENS_TFMINI_CFG', 'SENS_SF0X_CFG', 'SENS_LEDDAR1_CFG', 'SENS_ULAND_CFG', 'SENS_CM8JL65_CFG', 'SENS_TFLOW_CFG'];
const PX4_RANGE_EN = ['SENS_EN_LL40LS', 'SENS_EN_SF1XX', 'SENS_EN_TRANGER', 'SENS_EN_MB12XX', 'SENS_EN_PGA460', 'SENS_EN_SR05', 'SENS_EN_VL53L1X', 'SENS_EN_TF02PRO'];
const AP_BAUD_RATE = new Map([...AP_BAUD].map(([rate, code]) => [code, rate]));
const AP_TYPE_KEYS = [['GPS_TYPE', 'GPS1_TYPE'], ['GPS_TYPE2', 'GPS2_TYPE']];
const RECOGNIZED = new RegExp('^(?:SYS_AUTOSTART|CA_AIRFRAME|VT_TYPE|SENS_BOARD_ROT|EKF2_GPS_POS_[XYZ]|EKF2_IMU_POS_[XYZ]|GPS_[12]_CONFIG'
  + '|GF_(?:ACTION|MAX_HOR_DIST|MAX_VER_DIST)|FRAME_CLASS|Q_ENABLE|AHRS_ORIENTATION|GPS_POS[12]_[XYZ]'
  + '|GPS[12]_POS_[XYZ]|GPS_TYPE2?|GPS[12]_TYPE|SERIAL[0-9]_PROTOCOL|FENCE_(?:ENABLE|RADIUS|ALT_MAX)|INS_POS1_[XYZ]'
  + '|MOT_SKID_STEER|WENC_TYPE|VISO_TYPE|VISO_POS_[XYZ]|PRX1?_TYPE|PRX1_POS_[XYZ]|MNT1_TYPE|MNT1_POS_[XYZ]|SURFACE_DEPTH|FRAME_CONFIG)$');
const FC_MOUNT = [0, 0, 0.02];
const BATTERY_MOUNT = [0, 0, -0.032];
const GNSS_MAST = [-0.04, 0, 0.12];
const DUAL_MAST_Y = 0.055;
const FLOW_MOUNT = [0.08, 0, -0.025];
const RANGE_MOUNT = [0.11, 0, -0.022];
// Default payload mounts before the hull deck offset: 360-degree LiDAR, VIO camera, ROV camera, DVL, gimbal.
const LIDAR_MOUNT = [0.12, 0, 0.08];
const VIO_MOUNT = [0.24, 0, 0.04];
const ROV_CAMERA_MOUNT = [0.21, 0, 0.02];
const DVL_MOUNT = [-0.06, 0, -0.09];
const GIMBAL_MOUNT = [0.10, 0, -0.055];
// Nose-down pitch (positive pitch raises the nose) turns a sonar's forward beam to point at the seabed.
const DOWNWARD_RPY = [0, -90, 0];
// ArduPilot SERIALn_PROTOCOL values for a proximity LiDAR and a gimbal.
const AP_PROXIMITY = 11, AP_GIMBAL = 8;
const DECK_Z = { air: 0, ground: 0.18, surface: 0.25, subsurface: 0 };
const LEVER_LIMIT_M = 100;
const FENCE_LIMIT_M = 1e6;

class Params {
  constructor(values) { this.values = values; this.used = new Set(); }
  has(key) { return hasOwn(this.values, key); }
  get(key, fallback = null) {
    if (this.has(key)) { this.used.add(key); return this.values[key]; }
    return fallback;
  }
  num(key, fallback = 0) {
    const value = this.get(key, fallback);
    return value === null || value === undefined ? fallback : value;
  }
  first(...keys) {
    for (const key of keys) if (this.has(key)) return this.get(key);
    return null;
  }
}

const integer = (v) => (typeof v === 'number' && Number.isInteger(v) ? v + 0 : null);
const axes = (prefix, suffixes = ['_X', '_Y', '_Z']) => suffixes.map((s) => prefix + s);
const flu = ([x, y, z]) => [x + 0, -y + 0, -z + 0];
const bits = (p, key) => integer(p.num(key)) || 0;

function cleanValues(mapping) {
  const out = Object.create(null);
  for (const [key, value] of Object.entries(mapping || {})) {
    if (NAME.test(key) && typeof value === 'number' && Number.isFinite(value)) out[key] = value;
  }
  return out;
}

function load(input) {
  if (typeof input === 'string') {
    const { values, stack } = readParams(input);
    return [values, stack, input, null];
  }
  if (!input || typeof input !== 'object') throw new Error('expected parameter text or a parameter mapping');
  const values = cleanValues(input);
  const text = Object.entries(values).map(([k, v]) => `${k},${pyFloat(v)}\n`).join('');
  try {
    const parsed = readParams(text);
    return [parsed.values, parsed.stack, text, null];
  } catch (exc) {
    const px4 = Object.keys(values).some((k) => /^(?:SENS_BOARD_|EKF2_|GF_|SYS_AUTOSTART|CA_AIRFRAME)/.test(k));
    return [values, px4 ? 'px4' : 'ardupilot', null, `Parameter audit skipped: ${exc.message}.`];
  }
}

function lever(p, names, notes) {
  for (const keys of names) {
    if (keys.some((k) => p.has(k))) {
      const xyz = flu(keys.map((k) => p.num(k)));
      const label = keys.join('/');
      if (xyz.some((v) => Math.abs(v) > LEVER_LIMIT_M)) {
        notes.push(`${label} is more than ${pyG(LEVER_LIMIT_M)} m from the origin, which is not a body lever arm; a default mount is used instead.`);
        return [null, null, { keys: label, raw_xyz_m: xyz }];
      }
      return [xyz, label, { keys: label, raw_xyz_m: xyz }];
    }
  }
  return [null, null, null];
}

function detectChassis(p, stack, notes) {
  if (stack === 'px4') {
    const autostart = integer(p.get('SYS_AUTOSTART'));
    if (autostart) {
      for (const [chassis, lo, hi] of AIRFRAME_RANGES) {
        if (lo <= autostart && autostart <= hi) {
          if (chassis !== 'vtol' && p.has('VT_TYPE')) notes.push(`VT_TYPE is set but SYS_AUTOSTART ${autostart} names a ${chassis} airframe.`);
          return chassis;
        }
      }
      for (const [lo, hi, chassis] of [[5000, 5999, 'quadrotor'], [7000, 12999, 'hexacopter'], [3000, 3999, 'fixed_wing'], [14000, 14999, 'quadrotor']]) {
        if (lo <= autostart && autostart <= hi) {
          notes.push(`SYS_AUTOSTART ${autostart} has no exact catalog chassis; using ${chassis}. The parameter audit compares it with the audited airframe range.`);
          return chassis;
        }
      }
    }
    const airframe = integer(p.get('CA_AIRFRAME'));
    if (p.has('VT_TYPE') || [2, 3, 4].includes(airframe)) return 'vtol';
    if (airframe === 1) return 'fixed_wing';
    if ([5, 6, 12].includes(airframe)) return 'ugv';
    if (airframe === 0) return p.num('CA_ROTOR_COUNT') >= 6 ? 'hexacopter' : 'quadrotor';
  } else {
    if (integer(p.get('Q_ENABLE')) === 1) return 'vtol';
    if (['SURFACE_DEPTH', 'FRAME_CONFIG', 'JS_GAIN_DEFAULT'].some((k) => p.has(k))) {
      p.get('SURFACE_DEPTH');
      return 'rov';
    }
    if (['Q_ENABLE', 'ROLL_LIMIT_DEG', 'LIM_ROLL_CD', 'PTCH2SRV_TCONST', 'NAVL1_PERIOD', 'TRIM_ARSPD_CM', 'AIRSPEED_CRUISE'].some((k) => p.has(k))) {
      for (const key of ['Q_ENABLE', 'ROLL_LIMIT_DEG', 'PTCH2SRV_TCONST', 'NAVL1_PERIOD']) p.get(key);
      return 'fixed_wing';
    }
    if (['CRUISE_SPEED', 'CRUISE_THROTTLE', 'PILOT_STEER_TYPE', 'MOT_STR_THR_MIX', 'ATC_STR_RAT_P', 'TURN_RADIUS'].some((k) => p.has(k))) {
      for (const key of ['CRUISE_SPEED', 'PILOT_STEER_TYPE']) p.get(key);
      return integer(p.get('FRAME_CLASS')) === 2 ? 'usv' : 'ugv';
    }
    const frame = integer(p.get('FRAME_CLASS'));
    if (frame !== null && frame > 0) {
      const chassis = [2, 3, 4, 5, 12, 14].includes(frame) ? 'hexacopter' : 'quadrotor';
      if (frame !== 1 && frame !== 2) notes.push(`FRAME_CLASS ${frame} has no exact catalog chassis; using ${chassis}. The parameter audit compares the rig's frame class with it.`);
      return chassis;
    }
  }
  notes.push('No airframe parameter identifies the chassis; assuming a quadrotor.');
  return 'quadrotor';
}

function uartPeripherals(p, stack) {
  if (stack === 'px4') {
    const ports = new Set();
    for (const [key, value] of Object.entries(p.values)) {
      if (/^\w+_(?:CONFIG|CFG)$/.test(key) && PX4_PORTS.has(integer(value))) {
        p.get(key);
        ports.add(integer(value));
      }
    }
    return ports.size;
  }
  let used = 0;
  for (let n = 1; n < 10; n++) if ((p.num(`SERIAL${n}_PROTOCOL`, -1) || 0) > 0) used += 1;
  return used;
}

function apSerial(p, protocol) {
  const out = [];
  for (let n = 1; n < 10; n++) {
    if (integer(p.values[`SERIAL${n}_PROTOCOL`] ?? null) === protocol) {
      p.get(`SERIAL${n}_PROTOCOL`);
      const code = integer(p.get(`SERIAL${n}_BAUD`));
      const rate = AP_BAUD_RATE.has(code) ? AP_BAUD_RATE.get(code) : code && code > 0 ? code * 1000 : null;
      out.push(`serial://serial${n}` + (rate ? `?baud=${rate}` : ''));
    }
  }
  return out;
}

function px4Binding(p, key) {
  const code = integer(p.get(key));
  if (!PX4_PORTS.has(code)) return null;
  const [endpoint, baudKey] = PX4_PORTS.get(code);
  const baud = baudKey ? integer(p.get(baudKey)) : null;
  return `serial://${endpoint}` + (baud ? `?baud=${baud}` : '');
}

function headingGnss(p, stack) {
  if (stack === 'px4') return !!(bits(p, 'EKF2_GPS_CTRL') & 8) || (p.num('GPS_UBX_MODE') || 0) > 0;
  const types = AP_TYPE_KEYS.map((keys) => integer(p.first(...keys)));
  return types.some((t) => AP_HEADING_TYPES.has(t)) || [2, 3].includes(integer(p.num('EK3_SRC1_YAW')));
}

function gnssPlan(p, stack) {
  if (stack === 'px4') {
    const first = integer(p.num('GPS_1_CONFIG')) || 0;
    const second = integer(p.num('GPS_2_CONFIG')) || 0;
    const offsets = axes('SENS_GPS1_OFF', ['X', 'Y', 'Z']);
    const dual = second > 0 || !!(bits(p, 'EKF2_GPS_CTRL') & 8) || offsets.some((k) => !!p.num(k));
    const present = first > 0 || dual || axes('EKF2_GPS_POS').some((k) => p.has(k)) || p.num('EKF2_GPS_CTRL') > 0;
    return [present, dual, px4Binding(p, 'GPS_1_CONFIG') || 'serial://gps1', px4Binding(p, 'GPS_2_CONFIG') || 'serial://gps2'];
  }
  const ports = apSerial(p, 5);
  const types = AP_TYPE_KEYS.map((keys) => integer(p.first(...keys)) || 0);
  const secondArm = axes('GPS_POS2').some((k) => !!p.num(k));
  const explicit = AP_TYPE_KEYS[1].some((k) => p.has(k));
  const dual = explicit ? types[1] > 0 : ports.length >= 2 || secondArm;
  const present = types[0] > 0 || dual || !!ports.length || axes('GPS_POS1').some((k) => p.has(k));
  return [present, dual, ports[0] || 'serial://gps1', ports.length > 1 ? ports[1] : 'serial://gps2'];
}

function flowPlan(p, stack) {
  const keys = stack === 'px4' ? axes('EKF2_OF_POS') : axes('FLOW_POS');
  const enabled = stack === 'px4' ? (p.num('EKF2_OF_CTRL') || 0) > 0 || !!(bits(p, 'EKF2_AID_MASK') & 2) : (p.num('FLOW_TYPE') || 0) > 0;
  return [enabled || keys.some((k) => p.has(k) && !!p.num(k)), keys];
}

function rangePlan(p, stack) {
  if (stack === 'px4') {
    const keys = axes('EKF2_RNG_POS');
    let binding = null;
    for (const key of PX4_RANGE_CFG) {
      if (p.has(key) && (p.num(key) || 0) > 0) {
        binding = px4Binding(p, key);
        break;
      }
    }
    const enabled = binding !== null || PX4_RANGE_EN.some((k) => p.has(k) && (p.num(k) || 0) > 0)
      || integer(p.num('EKF2_RNG_CTRL')) === 2 || integer(p.num('EKF2_HGT_REF')) === 2;
    return [enabled || keys.some((k) => p.has(k) && !!p.num(k)), binding, keys];
  }
  const keys = axes('RNGFND1_POS');
  const ports = apSerial(p, 9);
  return [(p.num('RNGFND1_TYPE') || 0) > 0 || !!ports.length, ports[0] || null, keys];
}

// `preferred` when the host board provides its bus, else a UART `fallback` the board can carry.
function hostBinding(catalog, hostKind, preferred, fallback) {
  const bus = preferred.split('://')[0];
  return (catalog.part_defs[hostKind].ports_provided[bus] || 0) > 0 ? preferred : fallback;
}

// (proximity LiDAR, VIO camera, subsea camera, DVL, gimbal) evidence, in mount order.
function payloadPlan(p, domain) {
  const proximity = (p.num('PRX1_TYPE') || 0) > 0 || (p.num('PRX_TYPE') || 0) > 0 || axes('PRX1_POS').some((k) => p.has(k));
  const viso = (p.num('VISO_TYPE') || 0) > 0 || axes('VISO_POS').some((k) => p.has(k));
  const vio = viso && (domain === 'air' || domain === 'ground');
  const subsea = domain === 'subsurface';
  return [proximity, vio, subsea && !vio, subsea && viso, domain === 'air' && (p.num('MNT1_TYPE') || 0) > 0];
}

function cagePlan(p, stack, chassisDef, notes) {
  const cage = clone(chassisDef.default_safety_cage);
  const bounds = cage.bounds_m;
  let radius, ceiling, action = null, armed;
  if (stack === 'px4') {
    [radius, ceiling] = [p.num('GF_MAX_HOR_DIST'), p.num('GF_MAX_VER_DIST')];
    action = p.get('GF_ACTION');
    armed = action === null || action > 0;
  } else {
    [radius, ceiling] = [p.num('FENCE_RADIUS'), p.num('FENCE_ALT_MAX')];
    const enable = p.get('FENCE_ENABLE');
    armed = enable === null || enable > 0;
  }
  if (Math.max(radius, ceiling) > FENCE_LIMIT_M) {
    notes.push(`A geofence distance above ${pyG(FENCE_LIMIT_M)} m is not a usable cage bound, so it is ignored.`);
    [radius, ceiling] = [radius, ceiling].map((v) => (v <= FENCE_LIMIT_M ? v : 0));
  }
  if (stack === 'px4' && action !== null && action > 0 && !(radius > 0 || ceiling > 0)) {
    notes.push(`GF_ACTION ${pyG(action)} is armed without a positive GF_MAX_HOR_DIST or GF_MAX_VER_DIST, so no distance geofence applies `
      + '(the PX4 default; uploaded polygon fences are not parameters). The rig cage stays disabled and the GF_ACTION difference is '
      + 'listed in param_audit.waived_findings.');
  } else if (stack === 'px4' && ![null, 0, 2].includes(action) && (radius > 0 || ceiling > 0)) {
    notes.push(`GF_ACTION ${pyG(action)}: an enabled rig cage exports GF_ACTION 2, so the audit reports it.`);
  }
  const source = { radius: radius > 0, ceiling: ceiling > 0 };
  if (radius > 0) bounds.x = bounds.y = [-radius, radius];
  if (ceiling > 0) bounds.z = [bounds.z[0] < ceiling ? bounds.z[0] : ceiling - 1, ceiling];
  const configured = radius > 0 || ceiling > 0;
  if (configured && armed && !(radius > 0 && ceiling > 0)) notes.push('Only one geofence limit is positive; the other cage bound keeps the chassis default.');
  cage.bounds_m = { x: [...bounds.x], y: [...bounds.y], z: [...bounds.z] };
  cage.enabled = !!(configured && armed);
  return [cage, source];
}

function printable(c) {
  if (c === ' ') return true;
  return !/^[\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}]$/u.test(c);
}

function baseName(name, fallback) {
  const parts = String(name).replace(/\\/g, '/').split('/').filter((s) => s && s !== '.');
  return (parts.length ? parts[parts.length - 1] : '') || fallback;
}

function safeName(sourceName) {
  return Array.from(baseName(sourceName, '')).filter(printable).slice(0, 120).join('') || 'fc-params';
}

// The repr of sorted(values.items()) that names the reconstructed rig (rig-recon-<sha256[:20]>).
function valuesRepr(values) {
  const keys = Object.keys(values).sort();
  return '[' + keys.map((k) => `(${pyRepr(k)}, ${pyFloat(values[k])})`).join(', ') + ']';
}

// rig_reconstruct.reconstruct_rig: rebuild a rig, then run the DRC and the parameter audit.
export function reconstructRig(input, catalog, sourceName = 'fc-params') {
  const [values, stack, text, loadNote] = load(input);
  const p = new Params(values);
  const notes = loadNote ? [loadNote] : [];
  const provenance = {};
  const leverArms = [];
  const chassis = detectChassis(p, stack, notes);
  const chassisDef = catalog.chassis_defs[chassis];
  const deck = DECK_Z[chassisDef.domain] ?? 0;
  const dflt = (xyz) => [xyz[0], xyz[1], xyz[2] + deck];
  const parts = [];
  const mount = (pid, kind, label, xyz, source, rpy = [0, 0, 0], extra = {}) => {
    parts.push(part(pid, kind, xyz, rpy, { label, ...extra }));
    provenance[pid] = { kind, mount_xyz_m: source };
  };
  const noteArm = (pid, arm) => { if (arm) leverArms.push({ part_id: pid, ...arm }); };

  const uarts = uartPeripherals(p, stack);
  const fcKind = uarts > 4 ? 'fc_h7_redundant' : 'flight_controller';
  const [imu, imuKeys, imuArm] = lever(p, [stack === 'px4' ? axes('EKF2_IMU_POS') : axes('INS_POS1')], notes);
  noteArm('fc-core', imuArm);
  const rotKey = stack === 'px4' ? 'SENS_BOARD_ROT' : 'AHRS_ORIENTATION';
  let code = integer(p.get(rotKey, 0));
  if (!ROTATION_ANGLES.has(code)) {
    notes.push(`${rotKey} ${pyStr(p.get(rotKey), true)} is not a standard board rotation; the board is mounted level.`);
    code = 0;
  }
  mount('fc-core', fcKind, catalog.part_defs[fcKind].label, imu !== null ? imu : dflt(FC_MOUNT), imuKeys || 'default_assumed', boardRpy(code));
  Object.assign(provenance['fc-core'], { mount_rpy_deg: p.has(rotKey) ? rotKey : 'default_assumed', uart_peripherals: uarts });
  mount('battery', 'battery', 'Battery', dflt(BATTERY_MOUNT), 'default_assumed', [0, 0, 0], { connected_to: 'fc-core', binding: 'power://main' });

  const [present, dual, firstBinding, secondBinding] = gnssPlan(p, stack);
  const gnssKind = headingGnss(p, stack) ? 'gnss_rtk_dualband' : 'gnss';
  if (present) {
    const arms = stack === 'px4'
      ? [lever(p, [axes('EKF2_GPS_POS'), axes('SENS_GPS0_OFF', ['X', 'Y', 'Z'])], notes), lever(p, [axes('SENS_GPS1_OFF', ['X', 'Y', 'Z'])], notes)]
      : [lever(p, [axes('GPS_POS1')], notes), lever(p, [axes('GPS_POS2')], notes)];
    const receivers = [['gnss-primary', 'Primary GNSS', firstBinding]];
    if (dual) receivers.push(['gnss-secondary', 'Secondary GNSS', secondBinding]);
    const placed = [];
    receivers.forEach(([pid, label, binding], i) => {
      let [xyz, keys, arm] = arms[i];
      noteArm(pid, arm);
      if (xyz === null) {
        if (dual && i === 0 && arms[1][0] === null) xyz = dflt([GNSS_MAST[0], DUAL_MAST_Y, GNSS_MAST[2]]);
        else if (dual && i === 1) {
          const firstY = placed.length ? placed[0][1] : DUAL_MAST_Y;
          xyz = dflt([GNSS_MAST[0], firstY >= 0 ? firstY - 2 * DUAL_MAST_Y : firstY + 2 * DUAL_MAST_Y, GNSS_MAST[2]]);
        } else xyz = dflt(GNSS_MAST);
        notes.push(`${pid}: no lever-arm parameter; mounted on a default mast (default_assumed).`);
        keys = 'default_assumed';
      } else if (!xyz.some((v) => v !== 0)) {
        notes.push(`${pid}: lever arm ${keys} is [0, 0, 0], so the antenna sits on the IMU origin. Measure the antenna offset and set it before flight.`);
      }
      placed.push(xyz);
      mount(pid, gnssKind, label, xyz, keys, [0, 0, 0], { connected_to: 'fc-core', binding });
      provenance[pid].binding = binding;
    });
  } else {
    notes.push('No GNSS parameter found; no receiver mounted.');
  }

  {
    const [enabled, keys] = flowPlan(p, stack);
    if (enabled) {
      const [xyz, used, arm] = lever(p, [keys], notes);
      noteArm('flow-belly', arm);
      mount('flow-belly', 'optical_flow', 'Optical Flow', xyz === null ? dflt(FLOW_MOUNT) : xyz, used || 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding: 'i2c://0x42' });
    }
  }
  {
    const [enabled, binding, keys] = rangePlan(p, stack);
    if (enabled) {
      let [xyz, used, arm] = lever(p, [keys], notes);
      noteArm('rng-belly', arm);
      if (xyz === null) {
        // Sit clear of any mounted optical-flow sensor's bounding box rather than overlapping it.
        const flowPart = parts.find((q) => q.kind === 'optical_flow');
        const rx = flowPart ? Math.max(RANGE_MOUNT[0], flowPart.mount_xyz_m[0] + 0.055) : RANGE_MOUNT[0];
        xyz = dflt([rx, RANGE_MOUNT[1], RANGE_MOUNT[2]]);
      }
      mount('rng-belly', 'rangefinder_laser', 'Downward Laser Altimeter', xyz, used || 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding: binding || 'i2c://0x62' });
    }
  }

  // Domain payloads: 360-degree proximity LiDAR, VIO camera, subsea camera and DVL, UAV gimbal.
  {
    const domain = chassisDef.domain;
    const [lidar, vio, rovCam, dvl, gimbal] = payloadPlan(p, domain);
    const payloadArm = (pid, prefix) => {
      const [xyz, used, arm] = lever(p, [axes(prefix)], notes);
      noteArm(pid, arm);
      return [xyz, used];
    };
    if (lidar) {
      const [xyz, used] = payloadArm('lidar-360', 'PRX1_POS');
      const ports = apSerial(p, AP_PROXIMITY);
      const binding = ports.length ? ports[0] : hostBinding(catalog, fcKind, 'eth://lidar', 'serial://lidar');
      mount('lidar-360', 'lidar_dome_360', '360° Obstacle LiDAR', xyz === null ? dflt(LIDAR_MOUNT) : xyz, used || 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding, fov_deg: 360 });
    }
    if (vio) {
      const [xyz, used] = payloadArm('cam-vio', 'VISO_POS');
      mount('cam-vio', 'camera', 'Visual Odometry Camera', xyz === null ? dflt(VIO_MOUNT) : xyz, used || 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding: hostBinding(catalog, fcKind, 'csi://cam0', 'serial://vio') });
    }
    if (rovCam) {
      mount('cam-rov', 'camera', 'Subsea Forward Camera', dflt(ROV_CAMERA_MOUNT), 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding: hostBinding(catalog, fcKind, 'eth://rov-cam', 'serial://rov-cam') });
    }
    if (dvl) {
      const [xyz, used] = payloadArm('dvl-belly', 'VISO_POS');
      mount('dvl-belly', 'sonar', 'Downward Acoustic DVL / Sonar', xyz === null ? dflt(DVL_MOUNT) : xyz, used || 'default_assumed', DOWNWARD_RPY,
        { connected_to: 'fc-core', binding: 'serial://dvl' });
    }
    if (gimbal) {
      const [xyz, used] = payloadArm('gimbal-payload', 'MNT1_POS');
      const ports = apSerial(p, AP_GIMBAL);
      mount('gimbal-payload', 'thermal_gimbal', 'Stabilized EO/IR Gimbal', xyz === null ? dflt(GIMBAL_MOUNT) : xyz, used || 'default_assumed', [0, 0, 0],
        { connected_to: 'fc-core', binding: ports.length ? ports[0] : 'uart://gimbal' });
    }
    if (domain === 'ground' && (p.num('WENC_TYPE') || 0) > 0) {
      notes.push('Wheel encoders enabled (WENC_TYPE); odometry comes from the wheels, not a mounted part.');
    }
  }

  const [cage, cageSource] = cagePlan(p, stack, chassisDef, notes);
  const name = safeName(sourceName);
  const digest = sha256Hex(valuesRepr(values)).slice(0, 20);
  const rig = normalizeRig({
    rig_id: `rig-recon-${digest}`, name: `Reconstructed · ${name}`.slice(0, 200), chassis, authored_by: 'reconstruct', updated_at_ms: 0, safety_cage: cage, parts,
  }, catalog);
  let audit = null;
  if (text !== null) {
    try {
      audit = auditFcParams(rig, text, catalog);
    } catch (exc) {
      notes.push(`Parameter audit skipped: ${exc.message}.`);
    }
  }
  if (audit && stack === 'px4' && (values.GF_ACTION || 0) > 0 && !cage.enabled) {
    // An armed GF_ACTION without distances enforces no distance fence, while the disabled rig cage exports GF_ACTION 0.
    const waived = audit.findings.filter((f) => f.parameter === 'GF_ACTION' && f.kind === 'PARAM_FENCE_MISMATCH');
    if (waived.length) {
      const kept = audit.findings.filter((f) => !waived.includes(f));
      audit = { ...audit, findings: kept, passed: !kept.length, waived_findings: waived };
    }
  }
  const drc = runDrc(rig, catalog, audit, leverArms);
  const recognized = [...new Set([...p.used, ...Object.keys(values).filter((k) => RECOGNIZED.test(k))])].sort();
  return {
    schema: RECON_SCHEMA, source_name: name, detected_stack: stack, chassis, parameter_count: Object.keys(values).length, recognized_keys: recognized,
    notes, provenance, rig, drc_report: drc, param_audit: audit, lever_arms: leverArms, cage_source: cageSource,
  };
}

export function canReconstructFromParams(params) {
  if (!params || typeof params !== 'object') return false;
  const keys = Object.keys(cleanValues(params));
  return keys.some((k) => RECOGNIZED.test(k) || RECOGNIZED.test(k.replace(/^GPS([12])_POS_([XYZ])$/, 'GPS_POS$1_$2')));
}

// ---------------------------------------------------------------- flight logs (embedded parameters + track)
export const LOCAL_STUDIO_HINT = 'Open it in the local Musubi Studio instead (zero-clone: uvx --from musubi_python-<version>-py3-none-any.whl '
  + 'musubi-studio --open-browser, as in the alpha release quickstart); dropped files stay on this device either way.';
const ULOG_MAGIC = [0x55, 0x4c, 0x6f, 0x67, 0x01, 0x12, 0x35];
const MAX_LOG = 32 * 1024 * 1024;
const MAX_PARAMS = 4096;
const MAV_INT_TYPES = { 1: ['getUint8', 1], 2: ['getInt8', 1], 3: ['getUint16', 2], 4: ['getInt16', 2], 5: ['getUint32', 4], 6: ['getInt32', 4], 7: ['getUint32', 4], 8: ['getInt32', 4] };
// MAVLink messages read here: [CRC extra, payload length].
const MAVLINK = { 22: [220, 25], 24: [24, 30], 30: [39, 28], 33: [104, 28] };

function crc16(bytes, extra) {
  let crc = 0xffff;
  const step = (byte) => {
    let tmp = byte ^ (crc & 0xff);
    tmp ^= (tmp << 4) & 0xff;
    crc = ((crc >> 8) ^ (tmp << 8) ^ (tmp << 3) ^ (tmp >> 4)) & 0xffff;
  };
  for (const b of bytes) step(b);
  step(extra);
  return crc;
}

// The shortest decimal that names the same 32-bit float, so 0.1 stays 0.1 (log_xray.float32_value).
export function float32Value(value) {
  if (!Number.isFinite(value)) return value;
  const packed = Math.fround(value);
  for (let digits = 6; digits < 10; digits++) {
    const text = pyG(value, digits);
    if (Math.fround(Number(text)) === packed && Object.is(Math.fround(Number(text)), packed)) return Number(text);
  }
  return value;
}

const cstr = (bytes) => {
  const end = bytes.indexOf(0);
  return String.fromCharCode(...(end < 0 ? bytes : bytes.subarray(0, end))).replace(/[\x80-\xff]/g, '\ufffd');
};

class LogReport {
  constructor(name) {
    this.name = name;
    this.format = 'unknown_raw';
    this.params = Object.create(null);
    this.defaults = new Set();
    this.tracks = new Map();
    this.attitude = [];
    this.desired = [];
    this.firstUs = null;
  }
  time(us) {
    if (this.firstUs === null) this.firstUs = us;
    return Math.max(0, (us - this.firstUs) / 1e6);
  }
  param(key, value, isDefault = false) {
    if (typeof key !== 'string' || !NAME.test(key) || typeof value !== 'number' || !Number.isFinite(value)) return;
    if (isDefault && hasOwn(this.params, key) && !this.defaults.has(key)) return;
    if (!hasOwn(this.params, key) && Object.keys(this.params).length >= MAX_PARAMS) return;
    this.params[key] = value;
    if (isDefault) this.defaults.add(key); else this.defaults.delete(key);
  }
  position(t, lat, lon, alt, role) {
    if (![lat, lon, alt].every(Number.isFinite) || Math.abs(lat) > 90 || Math.abs(lon) > 180 || Math.abs(alt) >= 1e8) return;
    if (!this.tracks.has(role)) this.tracks.set(role, []);
    this.tracks.get(role).push([t, lat, lon, alt]);
  }
  attitudeDeg(t, roll, pitch, yaw) {
    if ([roll, pitch, yaw].every(Number.isFinite)) this.attitude.push([t, roll, pitch, yaw]);
  }
}

function readTlog(r, data, stamped) {
  r.format = stamped ? 'mavlink_tlog' : 'mavlink_raw';
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  const lead = stamped ? 8 : 0;
  let pos = 0, t = 0, paramSystem = null, clockSystem = null;
  while (pos + lead + 1 <= data.length) {
    const magic = data[pos + lead];
    if (magic !== 0xfd && magic !== 0xfe) {
      if (stamped) return;
      let next = pos + 1;
      while (next < data.length && data[next] !== 0xfd && data[next] !== 0xfe) next++;
      pos = next;
      continue;
    }
    const v2 = magic === 0xfd;
    const head = pos + lead + 1;
    const base = head + (v2 ? 9 : 5);
    if (base > data.length) break;
    const size = data[head];
    const flags = v2 ? data[head + 1] : 0;
    if (flags & ~1) return;
    const crcPos = base + size;
    const end = crcPos + 2 + (flags & 1 ? 13 : 0);
    if (end > data.length) break;
    if (stamped) t = r.time(Number(view.getBigUint64(pos)));
    const seqpos = head + (v2 ? 3 : 1);
    const system = data[seqpos + 1], component = data[seqpos + 2];
    const msgid = v2 ? data[seqpos + 3] | (data[seqpos + 4] << 8) | (data[seqpos + 5] << 16) : data[seqpos + 3];
    const spec = MAVLINK[msgid];
    if (spec && view.getUint16(crcPos, true) === crc16(data.subarray(head, crcPos), spec[0]) && (v2 ? size > 0 : size === spec[1])) {
      const payload = new Uint8Array(spec[1]);
      payload.set(data.subarray(base, crcPos).subarray(0, spec[1]));
      const p = new DataView(payload.buffer);
      if (!stamped && (msgid === 30 || msgid === 33)) {
        if (clockSystem === null) clockSystem = system;
        if (system === clockSystem) t = r.time(p.getUint32(0, true) * 1000);
      }
      if (msgid === 22 && component === 1) {
        if (paramSystem === null) paramSystem = system;
        if (system === paramSystem) {
          const kind = payload[24];
          const key = cstr(payload.subarray(8, 24));
          let value = p.getFloat32(0, true);
          if (MAV_INT_TYPES[kind]) {
            if (!Number.isFinite(value) || (Math.abs(value) > 0 && Math.abs(value) < 1e-30)) {
              const [getter] = MAV_INT_TYPES[kind];
              value = p[getter](0, true);
            } else value = Math.round(value) === value + 0.5 && Math.round(value) % 2 ? Math.round(value) - 1 : Math.round(value);
            r.param(key, value);
          } else if (kind === 9 || kind === 10) r.param(key, float32Value(value));
        }
      } else if (msgid === 33) {
        r.primarySystem ??= system;
        if (system !== r.primarySystem) { pos = end; continue; }
        r.position(t, p.getInt32(4, true) / 1e7, p.getInt32(8, true) / 1e7, p.getInt32(12, true) / 1000, 'fused');
      } else if (msgid === 24 && payload[28] >= 3) {
        r.position(t, p.getInt32(8, true) / 1e7, p.getInt32(12, true) / 1e7, p.getInt32(16, true) / 1000, 'gps');
      } else if (msgid === 30 && component === 1) {
        const before = r.attitude.length;
        r.attitudeDeg(t, p.getFloat32(4, true) / RAD, p.getFloat32(8, true) / RAD, p.getFloat32(12, true) / RAD);
        if (r.attitude.length > before) r.attitude.at(-1).push(system);
      }
    }
    pos = end;
  }
}

const BIN_SIZES = Object.fromEntries([...'bBhHiIfdeEcCLnNZqQMa'].map((c, i) => [c, [1, 1, 2, 2, 4, 4, 4, 8, 4, 4, 2, 2, 4, 4, 16, 64, 8, 8, 1, 64][i]]));

function binNumber(view, char, at) {
  switch (char) {
    case 'f': return view.getFloat32(at, true);
    case 'd': return view.getFloat64(at, true);
    case 'b': return view.getInt8(at);
    case 'B': case 'M': return view.getUint8(at);
    case 'h': return view.getInt16(at, true);
    case 'H': return view.getUint16(at, true);
    case 'i': return view.getInt32(at, true);
    case 'I': return view.getUint32(at, true);
    case 'c': return view.getInt16(at, true) / 100;
    case 'C': return view.getUint16(at, true) / 100;
    case 'e': return view.getInt32(at, true) / 100;
    case 'E': return view.getUint32(at, true) / 100;
    case 'L': return view.getInt32(at, true) / 1e7;
    case 'q': return Number(view.getBigInt64(at, true));
    case 'Q': return Number(view.getBigUint64(at, true));
    default: return null;
  }
}

function readBin(r, data) {
  r.format = 'ardupilot_bin';
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  const formats = new Map([[128, [89, 'FMT', null, {}]]]);
  let pos = 0, t = 0;
  while (pos + 3 <= data.length) {
    if (data[pos] !== 0xa3 || data[pos + 1] !== 0x95 || !formats.has(data[pos + 2])) return;
    const msgid = data[pos + 2];
    const [size, name, clock, layout] = formats.get(msgid);
    if (pos + size > data.length) break;
    if (msgid === 128) {
      const key = data[pos + 3], wire = data[pos + 4];
      if (wire < 3 || (key === 128 && wire !== 89)) return;
      const ident = cstr(data.subarray(pos + 5, pos + 9));
      const form = cstr(data.subarray(pos + 9, pos + 25));
      const labels = cstr(data.subarray(pos + 25, pos + 89)).split(',');
      let offset = 3, stamp = null;
      const fields = {};
      for (let i = 0; i < Math.min(form.length, labels.length); i++) {
        const char = form[i], label = labels[i];
        if (!BIN_SIZES[char]) break;
        if (((char === 'Q' && label === 'TimeUS') || (char === 'I' && label === 'TimeMS')) && offset + BIN_SIZES[char] <= wire) stamp = [offset, char];
        if (offset + BIN_SIZES[char] <= wire) fields[label] = [char, offset];
        offset += BIN_SIZES[char];
      }
      formats.set(key, [wire, ident, stamp, fields]);
    } else {
      if (clock) {
        const [at, char] = clock;
        t = r.time(char === 'Q' ? Number(view.getBigUint64(pos + at, true)) : view.getUint32(pos + at, true) * 1000);
      }
      if (name === 'PARM') {
        const n = layout.Name, v = layout.Value;
        if (n && n[0] === 'N' && v && (v[0] === 'f' || v[0] === 'd')) {
          const value = binNumber(view, v[0], pos + v[1]);
          r.param(cstr(data.subarray(pos + n[1], pos + n[1] + 16)), v[0] === 'f' ? float32Value(value) : value);
        }
      } else if (clock && (name === 'GPS' || name === 'GPS2' || name === 'POS')) {
        const alt = layout.Alt;
        if (layout.Lat?.[0] === 'L' && layout.Lng?.[0] === 'L' && alt && (alt[0] === 'f' || alt[0] === 'e')) {
          const column = ['I', 'Instance'].find((k) => layout[k]?.[0] === 'B');
          const instance = column ? data[pos + layout[column][1]] : null;
          const fix = layout.Status?.[0] === 'B' ? data[pos + layout.Status[1]] : 3;
          if (fix >= 3) {
            const role = name === 'POS' ? 'fused' : name === 'GPS2' || instance === 1 ? 'gps2' : 'gps';
            r.position(t, binNumber(view, 'L', pos + layout.Lat[1]), binNumber(view, 'L', pos + layout.Lng[1]), binNumber(view, alt[0], pos + alt[1]), role);
          }
        }
      } else if (clock && name === 'ATT') {
        const [roll, pitch, yaw] = ['Roll', 'Pitch', 'Yaw'].map((k) => (layout[k] ? binNumber(view, layout[k][0], pos + layout[k][1]) : null));
        if (roll !== null && pitch !== null && yaw !== null) r.attitudeDeg(t, roll, pitch, yaw);
        const desired = ['DesRoll', 'DesPitch', 'DesYaw'].map(key => layout[key] && binNumber(view, layout[key][0], pos + layout[key][1]));
        if (desired.every(Number.isFinite)) r.desired.push([t, ...desired]);
      }
    }
    pos += size;
  }
}

const ULOG_TYPES = { int8_t: ['getInt8', 1], uint8_t: ['getUint8', 1], char: ['getUint8', 1], bool: ['getUint8', 1], int16_t: ['getInt16', 2],
  uint16_t: ['getUint16', 2], int32_t: ['getInt32', 4], uint32_t: ['getUint32', 4], float: ['getFloat32', 4], int64_t: ['getBigInt64', 8],
  uint64_t: ['getBigUint64', 8], double: ['getFloat64', 8] };
const ULOG_FIELD = /^(\w+)(?:\[(\d{1,6})\])? (\w+)$/;

function ulogLayout(form, sizeOf) {
  let offset = 0;
  const layout = {};
  for (const raw of form.split(';')) {
    const field = raw.trim();
    if (!field) continue;
    const m = ULOG_FIELD.exec(field);
    if (!m) break;
    const count = Number(m[2] || 1);
    let size;
    if (ULOG_TYPES[m[1]]) {
      size = ULOG_TYPES[m[1]][1];
      layout[m[3]] = { type: m[1], offset, count };
    } else {
      size = sizeOf(m[1]);
      if (size === null) break;
    }
    offset += size * count;
  }
  return layout;
}

function ulogSizes(forms) {
  const sizes = new Map();
  const size = (name, depth = 0) => {
    if (ULOG_TYPES[name]) return ULOG_TYPES[name][1];
    if (sizes.has(name)) return sizes.get(name);
    if (!hasOwn(forms, name) || depth > 8) return null;
    let total = 0;
    for (const raw of forms[name].split(';')) {
      const field = raw.trim();
      if (!field) continue;
      const m = ULOG_FIELD.exec(field);
      const inner = m ? size(m[1], depth + 1) : null;
      if (inner === null) return null;
      total += inner * Number(m[2] || 1);
    }
    sizes.set(name, total);
    return total;
  };
  return size;
}

function readUlog(r, data) {
  r.format = 'px4_ulog';
  if (data.length < 16) return;
  const view = new DataView(data.buffer, data.byteOffset, data.byteLength);
  r.time(Number(view.getBigUint64(8, true)));
  const forms = Object.create(null), layouts = new Map(), topics = new Map();
  let sizeOf = ulogSizes(forms);
  let pos = 16, limit = data.length;
  const ascii = (bytes) => String.fromCharCode(...bytes);
  while (pos + 3 <= limit) {
    const size = view.getUint16(pos, true);
    const tag = String.fromCharCode(data[pos + 2]);
    const end = pos + 3 + size;
    if (end > limit) break;
    const payload = data.subarray(pos + 3, end);
    const pv = new DataView(payload.buffer, payload.byteOffset, payload.byteLength);
    try {
      if (tag === 'F') {
        const text = ascii(payload);
        const at = text.indexOf(':');
        if (at > 0) {
          forms[text.slice(0, at)] = text.slice(at + 1);
          layouts.clear();
          sizeOf = ulogSizes(forms);
        }
      } else if (tag === 'A') {
        topics.set(pv.getUint16(1, true), [ascii(payload.subarray(3)), payload[0]]);
      } else if (tag === 'D') {
        const id = pv.getUint16(0, true);
        const [topic, instance] = topics.get(id) || [];
        if (topic && hasOwn(forms, topic)) {
          if (!layouts.has(topic)) layouts.set(topic, ulogLayout(forms[topic], sizeOf));
          const layout = layouts.get(topic);
          const read = (key, i = 0) => {
            const f = layout[key];
            if (!f || i >= f.count) return null;
            const [getter, width] = ULOG_TYPES[f.type];
            const at = 2 + f.offset + i * width;
            if (at + width > payload.length) return null;
            const v = pv[getter](at, true);
            return typeof v === 'bigint' ? Number(v) : v;
          };
          if (layout.timestamp?.type === 'uint64_t') {
            const t = r.time(read('timestamp'));
            if (topic === 'vehicle_attitude' && instance === 0 && layout.q?.count === 4) {
              const quat = [0, 1, 2, 3].map((i) => read('q', i));
              const norm = Math.sqrt(quat.reduce((sum, value) => sum + value * value, 0));
              const [w, x, y, z] = quat.map(value => norm >= 1e-9 ? value / norm : NaN);
              const roll = Math.atan2(2 * (w * x + y * z), 1 - 2 * (x * x + y * y));
              const pitch = Math.asin(Math.max(-1, Math.min(1, 2 * (w * y - z * x))));
              const yaw = Math.atan2(2 * (w * z + x * y), 1 - 2 * (y * y + z * z));
              r.attitudeDeg(t, roll / RAD, pitch / RAD, yaw / RAD);
            } else if (['vehicle_global_position', 'vehicle_gps_position', 'sensor_gps'].includes(topic)) {
              const role = topic === 'vehicle_global_position' ? (instance === 0 ? 'fused' : null) : ({ 0: 'gps', 1: 'gps2' }[instance] ?? null);
              const fix = layout.fix_type ? read('fix_type') : 3;
              if (role && fix >= 3) {
                if (layout.latitude_deg && layout.longitude_deg && layout.altitude_msl_m) {
                  r.position(t, read('latitude_deg'), read('longitude_deg'), read('altitude_msl_m'), role);
                } else if (layout.lat && layout.lon && layout.alt) {
                  const scale = layout.lat.type === 'int32_t' ? 1e7 : 1;
                  const vertical = layout.alt.type === 'int32_t' ? 1000 : 1;
                  r.position(t, read('lat') / scale, read('lon') / scale, read('alt') / vertical, role);
                }
              }
            }
          }
        }
      } else if (tag === 'B') {
        if (payload.length >= 40) {
          const appended = Number(pv.getBigUint64(16, true));
          if (payload[8] & 1 && end <= appended && appended < limit) limit = appended;
        }
      } else if (tag === 'P' || tag === 'Q') {
        const skip = tag === 'Q' ? 1 : 0;
        const n = payload[skip];
        if (n && payload.length >= skip + 1 + n + 4) {
          const text = ascii(payload.subarray(skip + 1, skip + 1 + n));
          const space = text.indexOf(' ');
          const kind = space < 0 ? text : text.slice(0, space);
          const key = space < 0 ? '' : text.slice(space + 1);
          const at = skip + 1 + n;
          if (kind === 'float') r.param(key, float32Value(pv.getFloat32(at, true)), tag === 'Q');
          else if (kind === 'int32_t') r.param(key, pv.getInt32(at, true), tag === 'Q');
        }
      }
    } catch {
      // A malformed record is skipped; the rest of the log still decodes.
    }
    pos = end;
  }
}

function readText(r, data) {
  let text;
  try {
    text = new TextDecoder('utf-8', { fatal: true }).decode(data);
  } catch {
    return;
  }
  const lines = text.replace(/^\ufeff/, '').split(/\r\n|\n|\r/);
  if (text.replace(/^\ufeff/, '').trimStart().startsWith('{')) {
    let count = 0;
    for (const line of lines) {
      if (!line.trim()) continue;
      let row;
      try {
        row = JSON.parse(line);
      } catch {
        continue;
      }
      const env = row && typeof row === 'object' ? row.envelope ?? row : null;
      const obs = env && typeof env === 'object' ? env.observation ?? env : null;
      if (!obs || typeof obs !== 'object' || !['platform_id', 'source', 'node_id', 'vertical_profile', 'lat_deg', 'observed_at_us'].some((k) => hasOwn(obs, k))) continue;
      r.format = 'jsonl';
      let t = null;
      for (const [field, scale] of [['received_at_ms', 1000], ['observed_at_us', 1]]) {
        const raw = Number(obs[field]);
        if (obs[field] !== undefined && obs[field] !== null && Number.isFinite(raw)) { t = r.time(Math.trunc(raw) * scale); break; }
      }
      if (t === null) t = count * 0.2;
      const timing = Object.fromEntries(['clock_skew_ms','sampling_window_ms'].filter(key=>hasOwn(obs,key)).map(key=>[key,obs[key]]));
      if(Object.keys(timing).length && Object.values(timing).every(value=>isNum(value)&&Math.abs(value)<=1e9) && !(timing.sampling_window_ms<0)) (r.exposures??={})[t]=timing;
      count += 1;
      r.position(t, Number(obs.lat_deg), Number(obs.lon_deg), Number(obs.alt_m ?? 0), 'gps');
    }
    return;
  }
  // NMEA 0183: $..GGA fixes carry position and altitude; the clock is the UTC time of day.
  const nmeaCoord = (v, hemi, width) => {
    if (!v || !/^\d+(\.\d+)?$/.test(v)) return NaN;
    const deg = Number(v.slice(0, width)), min = Number(v.slice(width));
    const out = deg + min / 60;
    return hemi === 'S' || hemi === 'W' ? -out : out;
  };
  let day = 0, last = null;
  for (const line of lines) {
    const m = /^\$[A-Z]{2}GGA,([^*]*)/.exec(line.trim());
    if (!m) continue;
    const f = m[1].split(',');
    if (!(Number(f[5]) > 0)) continue;
    r.format = 'nmea';
    const hms = /^(\d{2})(\d{2})(\d{2}(?:\.\d+)?)$/.exec(f[0] || '');
    let secs = hms ? Number(hms[1]) * 3600 + Number(hms[2]) * 60 + Number(hms[3]) : null;
    if (secs !== null && last !== null && secs + day < last - 43200) day += 86400;
    const us = secs === null ? null : (secs + day) * 1e6;
    const t = us === null ? (r.tracks.get('gps')?.length || 0) * 0.2 : r.time(us);
    if (secs !== null) last = secs + day;
    r.position(t, nmeaCoord(f[1], f[2], 2), nmeaCoord(f[3], f[4], 3), Number(f[8]), 'gps');
  }
}

// Decode a dropped log in memory: embedded controller parameters, a position track and attitude.
export function decodeLog(buffer, filename = 'capture.log') {
  const data = buffer instanceof Uint8Array ? buffer : new Uint8Array(buffer);
  const name = baseName(filename, 'capture.log');
  if (data.length > MAX_LOG) throw new Error('log exceeds 32 MiB');
  const r = new LogReport(name);
  const starts = (bytes, at = 0) => bytes.every((b, i) => data[at + i] === b);
  const marker = (b) => b === 0xfd || b === 0xfe;
  if (starts([0x43, 0x44, 0x46]) && (data[3] === 1 || data[3] === 2)) {
    throw new Error(`${name}: NetCDF ocean profiles are not decoded in the browser demo. ${LOCAL_STUDIO_HINT}`);
  }
  if (starts(ULOG_MAGIC)) readUlog(r, data);
  else if (data[0] === 0xa3 && data[1] === 0x95) readBin(r, data);
  else if (data.length > 9 && marker(data[8])) readTlog(r, data, true);
  else if (marker(data[0])) readTlog(r, data, false);
  else readText(r, data);
  const role = ['fused', 'gps', 'gps2'].find((k) => (r.tracks.get(k) || []).length) || null;
  const track = role ? r.tracks.get(role).sort((a, b) => a[0] - b[0]) : [];
  const attitudes = r.attitude.filter(row => !r.primarySystem || row[4] === r.primarySystem).map(row => row.slice(0, 4)).sort((a,b) => a[0]-b[0]);
  return { exposures:r.exposures, filename: name, format: r.format, params: r.params, param_count: Object.keys(r.params).length, position_role: role, positions: track, attitude: attitudes, attitudes, desired: r.desired.sort((a,b) => a[0]-b[0]) };
}

function project(origin, [lat, lon, alt]) {
  const east = (pmod(lon - origin[1] + 180, 360) - 180) * RAD * 6378137 * Math.cos(origin[0] * RAD);
  const north = (lat - origin[0]) * RAD * 6378137;
  return [pyRound(east, 5), pyRound(north, 5), pyRound(alt - origin[2], 5)];
}

export function simExportClient(rig,catalog,model) {
  const anchors = ['body','cog','ground', ...(catalog.chassis_defs[rig.chassis].rotors || []).map((_,index) => `rotor:${index}`)];
  const sensors = [];
  let nominal_v = null, capacity_wh = 0, r_int_mohm = rig.internal_resistance_mohm ?? null;
  for (const part of rig.parts) {
    anchors.push('part:'+part.part_id);
    const spec = catalog.part_defs[part.kind], volume = spec.sensor_volume;
    if (spec.category === 'power') {
      nominal_v ??= part.nominal_voltage_v ?? spec.nominal_voltage_v ?? null;
      capacity_wh += part.capacity_wh ?? spec.capacity_wh ?? 0;
      r_int_mohm ??= part.internal_resistance_mohm ?? spec.internal_resistance_mohm ?? null;
    }
    if (volume || FC_KINDS.includes(part.kind) || ['navigation','perception'].includes(spec.category)) {
      anchors.push('sensor:'+part.part_id);
      sensors.push({part_id:part.part_id,mount_xyz_m:part.mount_xyz_m,mount_rpy_deg:part.mount_rpy_deg,
        fov_deg:part.fov_deg ?? volume?.default_fov_deg ?? null,range_m:part.range_m ?? volume?.default_range_m ?? null,
        temporal_contract:{expected_rate_hz:part.metrics.rate_hz ?? null,max_latency_ms:part.metrics.latency_ms ?? null,max_skew_ms:part.metrics.clock_skew_ms ?? null}});
    }
  }
  nominal_v ||= ({space:28,subsurface:14.8})[model.domain] ?? 22.2;
  capacity_wh ||= model.domain === 'space' ? 40 : 133.2;
  r_int_mohm ??= Math.max(12,Math.min(180,180/Math.max(.5,capacity_wh/nominal_v)));
  const {inv,mixer,flip_audit,controlled,liftCount,...spec} = model;
  const prompt = 'musubi.spatial_ui/1: one name=Primitive(key=value) per line; valid_anchors, $ch.<name>, $vib.*, $act.*, $ekf.*. '+
    'GhostPose CylinderGauge EnvelopeShape PhaseArc ModalDeform StressRipple RayBundle FrustumField SensorEyePip '+
    'CometMarker RibbonTrack PokeHandle StrobeLens Scene([names]). Prose only in DrawerSection(kind="note",body="...").';
  const [[xx,xy,xz],[,yy,yz],[,,zz]] = model.inertia_kgm2;
  const sites = model.actuators.map((item,index)=>item.pos_m ? `<site name="actuator_${index}" pos="${item.pos_m.join(' ')}"/>` : '').join('');
  const gravity = model.domain === 'space' ? '<option gravity="0 0 0"/>' : '';
  const mjcf_xml = `<mujoco>${gravity}<worldbody><body name="base_link"><freejoint/><inertial mass="${model.mass_kg}" pos="${model.cog_xyz_m.join(' ')}" fullinertia="${[xx,yy,zz,xy,xz,yz].join(' ')}"/>${sites}</body></worldbody></mujoco>`;
  return structuredClone({schema:'musubi.sim_export/1',physics_spec:{...spec,valid_anchors:anchors,sensors,battery:{nominal_v,capacity_wh,r_int_mohm},spatial_ui_grammar_spec:prompt},
    mjcf_xml,ros2_urdf:urdf(rig,catalog),flip_audit,spatial_ui_prompt:prompt+' FLU, metres, degrees, +Z up. Anchors: '+anchors.join(', ')});
}

export function simPresentClient(options,rig,catalog,model) {
  let payload = options.trace_json;
  if (typeof payload === 'string') {
    try { payload = JSON.parse(payload); }
    catch {
      payload = payload.split(/\r?\n/).filter(line => line.trim()).map(line => JSON.parse(line));
      if(payload[0]?.schema && !hasOwn(payload[0],'t_s')) {
        need(!hasOwn(payload[0],'frames'),'Duplicate trace frames');
        payload={...payload[0],frames:payload.slice(1)};
      }
    }
  }
  const scene = options.scene_sui ?? '';
  need(typeof scene === 'string' && new TextEncoder().encode(scene).length <= 65536,'Invalid scene');
  need(typeof options.title === 'string' && options.title.trim(),'Missing title');
  need(!payload.schema || payload.schema === 'musubi.sim_trace/1','Invalid schema');
  need(!hasOwn(payload,'coordinate_frame') || payload.coordinate_frame==='FLU','Invalid coordinate frame');
  const rows = Array.isArray(payload) ? payload : payload.frames ?? [payload];
  const system=hasOwn(payload,'mechanism_id') && hasOwn(REFERENCE_SYSTEMS_JS,payload.mechanism_id)?REFERENCE_SYSTEMS_JS[payload.mechanism_id]:null;
  need(!hasOwn(payload,'mechanism_id')||system,'Unknown reference mechanism');
  const joints=system?.joints.filter(joint=>joint.type!=='fixed');
  need(Array.isArray(rows) && rows.length && rows.length <= 100000,'Invalid trace');
  const warnings = [], events = [], frames = [];
  const angles = values => vector(values).map(value => { need(Math.abs(value)<=360,'Invalid rotation'); return value; });
  const check = value => {
    if (typeof value === 'number') need(Number.isFinite(value),'Invalid number');
    if (value && typeof value === 'object') {
      need(!value.human_signoff && !/^\s*M5/i.test(value.maturity_tier),'Invalid approval');
      Object.values(value).forEach(check);
    }
  };
  check(payload);
  for (const row of rows) {
    const time = row.t_s, prev = frames.at(-1);
    need(isNum(time) && time >= 0 && (!prev || time > prev.t_s),'Invalid time');
    const real = vector(row.real_xyz_m), rpy = angles(row.real_rpy_deg ?? [0,0,0]);
    const pose = frame(time,real,vector(row.ghost_xyz_m ?? real),{real_rpy_deg:rpy,ghost_rpy_deg:angles(row.ghost_rpy_deg ?? rpy)});
    const warn = code => {
      warnings.push({code,t_s:time});
      event(events,pose,code,null,code,'Simulation envelope check','Review the source simulation.');
    };
    if (prev && row.impulse !== true && dist(real,prev.real_xyz_m) > 5*model.max_speed_mps*(time-prev.t_s)) warn('KINEMATIC_DISCONTINUITY');
    if ((row.closed_loop ?? payload.closed_loop) && (row.temporal_delay_ms ?? payload.temporal_delay_ms) === 0 && !warnings.some(item => item.code === 'IDEAL_ZERO_LATENCY_WARN')) warn('IDEAL_ZERO_LATENCY_WARN');
    for (const key of ['vib','ekf','channels','joints_rad','joint_torque_pct','detached_poses']) {
      if (row[key] != null) pose[key] = structuredClone(row[key]);
    }
    pose.signal_state = row.signal_state ?? 'ok';
    if(system) need(Object.keys(pose.joints_rad??{}).length===joints.length && joints.every(joint=>isNum(pose.joints_rad[joint.joint_id])),'Incomplete mechanism pose');
    for(const key of ['clock_skew_ms','sampling_window_ms','harness_bend_ratio','regen_overvolt_pct']) {
      if(hasOwn(row,key)) {
        need(!hasOwn(pose.channels??{},key),'Duplicate channel');
        (pose.channels??={})[key]=row[key];
      }
      if(hasOwn(pose.channels??{},key)) {
        const value=pose.channels[key];
        need(isNum(value)&&Math.abs(value)<=1e9&&(key==='clock_skew_ms'||value>=0),'Invalid measurement');
      }
    }
    pose.uncertainty_m = row.uncertainty_m ?? 0;
    need(['ok','silent','degraded'].includes(pose.signal_state) && isNum(pose.uncertainty_m) && pose.uncertainty_m >= 0,'Invalid uncertainty');
    if (pose.ekf) {
      const ekf = pose.ekf;
      vector(ekf.belief_xyz_m); angles(ekf.belief_rpy_deg);
      need(vector(ekf.cov_xyz_m2).every(value=>value>=0) && isNum(ekf.nis_max) && ekf.nis_max>=0,'Invalid estimate');
      ekf.rejected_sensors ??= [];
      need(Array.isArray(ekf.rejected_sensors) && ekf.rejected_sensors.every(value=>typeof value === 'string' && value.trim()),'Invalid sensors');
    }
    for (const key of ['vib','channels','joints_rad','joint_torque_pct','detached_poses']) {
      if (!(key in pose)) continue;
      need(typeof pose[key] === 'object' && !Array.isArray(pose[key]),'Invalid telemetry');
      for (const [name,value] of Object.entries(pose[key])) {
        if (key === 'detached_poses') { vector(value.xyz_m); angles(value.rpy_deg); }
        else if(key==='channels' && ['angular_rate_rad_s','com_xyz_m','cob_xyz_m','tether_anchor_xyz_m','recoil_impulse_ns','cog_jump_m','sun_xyz','mtq_dipole_am2','tipping_torque_nm','base_delta_omega_rad_s'].includes(name)) vector(value);
        else if(key==='channels' && ['bus_a','floor_m','child_scale','rw_limit_nms','tether_tension_n','tether_limit_n','cavitation_ratio','occluded','stribeck_spike','plume_impingement','eclipse_snap','gnss_denied','range_m','sun_exclusion_deg','horizon_deg','seafloor_z_m'].includes(name)) need(isNum(value)&&Math.abs(value)<=1e9,'Invalid spatial measurement');
        else if(key==='channels' && ['support_polygon_xy_m','harness_xyz_m'].includes(name)) {
          const polygon=name==='support_polygon_xy_m';
          need(Array.isArray(value)&&value.length>=(polygon?3:2)&&value.length<=64&&value.every(point=>Array.isArray(point)&&point.length===(polygon?2:3)&&point.every(isNum)),'Invalid spatial path');
        } else if(key==='channels'&&name==='zmp_xy_m') need(Array.isArray(value)&&value.length===2&&value.every(isNum),'Invalid ZMP');
        else if(key==='channels' && name==='child_corners_m') need(Array.isArray(value)&&value.length&&value.length<=1024&&value.length%24===0&&value.every(isNum),'Invalid detached boxes');
        else if (key === 'channels' && Array.isArray(value)) need(value.length && value.length<=1024 && value.every(isNum),'Invalid channel');
        else if (key === 'vib' && name === 'bands_mps2') need(vector(value).every(level=>level>=0),'Invalid bands');
        else need(isNum(value) && (key !== 'vib' || name === 'phase_lag_deg' || (value>=0 && (name !== 'imu_clip_pct' || value<=100))),'Invalid value');
      }
    }
    if (row.act) {
      const act = structuredClone(row.act), count = model.actuators.length;
      const limits=model.actuators.map(item=>item.max_momentum_nms).filter(Boolean);
      if(limits.length && act.rw_momentum_nms) (pose.channels??={}).rw_limit_nms??=Math.min(...limits);
      const flags = act.ceiling_flags ?? Array(count).fill(false);
      need(Array.isArray(flags) && flags.length === count && flags.every(value => typeof value === 'boolean'),'Invalid flags');
      let exceeded = false;
      for (const key of ['u_norm','thrust_n','torque_nm','momentum_nms']) {
        if (!(key in act)) continue;
        need(Array.isArray(act[key]) && act[key].length === count && act[key].every(isNum),'Invalid actuator array');
        act[key] = act[key].map((value,index) => {
          const limit = key === 'u_norm' ? 1 : model.actuators[index]['max_'+key] ?? 0;
          const bounded = Math.min(limit,Math.max(key === 'u_norm' ? 0 : -limit,value));
          exceeded ||= bounded !== value;
          flags[index] ||= bounded !== value || (limit > 0 && Math.abs(value) === limit);
          return bounded;
        });
      }
      if (act.rw_momentum_nms) act.rw_momentum_nms = vector(act.rw_momentum_nms).map((value,axis) => {
        const limit = model.actuators.reduce((sum,item) => sum+Math.abs(item.torque_axis[axis])*(item.max_momentum_nms || 0),0);
        if (Math.abs(value) > limit) {
          exceeded = true;
          model.actuators.forEach((item,index)=>{ if (item.torque_axis[axis] && item.max_momentum_nms) flags[index]=true; });
        }
        return Math.max(-limit,Math.min(limit,value));
      });
      if (exceeded) warn('ACTUATOR_CEILING_EXCEEDED');
      need(isNum(act.sat_pct ?? 0) && (act.sat_pct ?? 0) >= 0 && (act.sat_pct ?? 0) <= 100,'Invalid saturation');
      pose.act = {...act,ceiling_flags:flags,sat_pct:Math.max(act.sat_pct ?? 0,100*flags.filter(Boolean).length/(count || 1))};
    }
    if(pose.channels?.reference_rpy_deg!=null) vector(pose.channels.reference_rpy_deg);
    const reverse=pose.channels?.max_reverse_force_n;
    need(reverse===undefined || (isNum(reverse)&&reverse>=0&&reverse<=1e9),'Invalid braking force');
    if(prev && prev.signal_state!=='silent' && pose.signal_state!=='silent') {
      const cone=stoppingCone(pose,real.map((value,index)=>(value-prev.real_xyz_m[index])/(time-prev.t_s)),model,rig.safety_cage);
      if(cone) pose.stopping=cone;
    }
    const [reasons,contact] = cageReasons(pose,prev,rig.safety_cage);
    pose.guard_blocked = !!reasons.length;
    if (reasons.length && !prev?.guard_blocked) event(events,pose,'SAFETY_CAGE_BLOCK',null,'Simulation cage breach',reasons.join(', '),'Review the source trace.','error',contact);
    frames.push(pose);
  }
  if (model.flip_audit.passed === false) event(events,frames[0],model.flip_audit.code,null,'NO_GO: positive feedback',model.flip_audit.inverted_axes.join(', '),'Verify orientation.','error');
  const run = makeRun(options.title,rig,frames,events,catalog,{headline:'External simulation · human review required',
    comparison:comparisonRow('command_vs_estimate','Simulation','Reference','Difference','External simulation')});
  run.spatial_scene_sui = scene;
  if(system) run.system=structuredClone(system);
  run.flip_audit = model.flip_audit;
  run.physics_audit = {schema:'musubi.sim_trace/1',sim_engine:options.sim_engine ?? 'external_agent',warnings,passed:!warnings.length,maturity_tier:'M3_AGENT_SIM',human_signoff:false};
  attachRun(run,catalog);
  return run;
}

function trackFrames(decoded, sensorId) {
  const points = decoded.positions;
  const origin = points[0].slice(1);
  const stride = Math.max(1, Math.ceil(points.length / 2048));
  const picked = points.filter((_, i) => i % stride === 0);
  if (picked[picked.length - 1] !== points[points.length - 1]) picked.push(points[points.length - 1]);
  const att = decoded.attitude;
  if (att.some(row => row[0] >= points[0][0] && row[0] <= points.at(-1)[0])) {
    let stride = 1;
    while (Math.ceil(points.length/stride) >= 4096) stride *= 2;
    const fixes = [...new Map(points.filter((_,index)=>index%stride===0 || index===points.length-1)
      .map(([time,...geo])=>[time,project(origin,geo)])).entries()];
    const times = [...new Set([...fixes, ...att].map(row => row[0]))].sort((a,b) => a-b);
    const ticks = times.length <= 2048 ? times : Array.from({length:2048}, (_, index) => times[Math.floor(index*(times.length-1)/2047)]);
    const sampler = rows => {
      rows = [...new Map(rows.map(row=>[row[0],row])).values()];
      let index = 0;
      return time => {
        while (index+1 < rows.length && Math.abs(rows[index+1][0]-time) <= Math.abs(rows[index][0]-time)) index++;
        const [, roll, pitch, yaw] = rows[index];
        return [roll, pitch, pmod(270-yaw, 360)-180].map(value => pyRound(value, 3));
      };
    };
    const real = sampler(att), ghost = sampler(decoded.desired.length ? decoded.desired : att);
    let index = 0;
    return ticks.map(time => {
      while (index+1 < fixes.length && fixes[index+1][0] <= time) index++;
      const [start, left] = fixes[index], [end, right] = fixes[index+1] || fixes[index];
      const ratio = end > start ? Math.max(0, (time-start)/(end-start)) : 0;
      const xyz = left.map((value, axis) => pyRound(value+(right[axis]-value)*ratio, 5));
      return frame(time, xyz, null, {real_rpy_deg: real(time), ghost_rpy_deg: ghost(time), part_statuses: {[sensorId]:'ok'}});
    });
  }
  const frames = [];
  let lastT = -1;
  for (const [t, ...geo] of picked) {
    if (t <= lastT) continue;
    lastT = t;
    const xyz = project(origin, geo);
    const prev = frames[frames.length - 1];
    const yaw = prev && (xyz[0] !== prev.real_xyz_m[0] || xyz[1] !== prev.real_xyz_m[1])
      ? Math.atan2(xyz[1] - prev.real_xyz_m[1], xyz[0] - prev.real_xyz_m[0]) / RAD : prev ? prev.real_rpy_deg[2] : 0;
    const rpy = [0, 0, pyRound(yaw, 3)];
    frames.push(frame(t, xyz, null, { real_rpy_deg: rpy, ghost_rpy_deg: [...rpy], part_statuses: { [sensorId]: 'ok' } }));
    if(decoded.exposures?.[t]) frames.at(-1).channels=decoded.exposures[t];
  }
  return frames;
}

function observationRig(catalog) {
  return normalizeRig({
    rig_id: localId('rig'), name: 'Capture inspection', chassis: 'quadrotor', authored_by: 'log', safety_cage: { enabled: false },
    parts: [part('capture', 'mcu_node', [0, 0, 0.02], [0, 0, 0], { label: 'Observation input', binding: 'local://observations' })],
  }, catalog);
}

// ---------------------------------------------------------------- browser-local Studio session
const nextRevision = (rig, current) => {
  const prev = current?.rig;
  const lineage = !!prev && prev.authored_by !== 'studio' && prev.chassis === rig.chassis;
  return lineage ? { revision_num: (prev.revision_num || 1) + 1, parent_rig_id: prev.rig_id, prev } : { revision_num: 1, parent_rig_id: null, prev: null };
};

function uniqueRigId(rig, known) {
  if (!known(rig.rig_id)) return rig.rig_id;
  let n = 2;
  while (known(`${rig.rig_id}-r${n}`)) n += 1;
  return `${rig.rig_id}-r${n}`;
}

const META_KEYS = ['schema', 'detected_stack', 'chassis', 'parameter_count', 'recognized_keys', 'notes', 'provenance'];

// studio_store.reconstruct in the browser. `currentRun` decides the revision: untouched stock
// (authored_by "studio") or another chassis starts at Rev 1; otherwise the rig becomes Rev N+1 of
// the current rig so the 3D Rev N -> Rev N+1 ghost diff works without a server.
export function reconstructRigClient(paramText, filename, catalog, currentRun = null, { knownRig = () => false } = {}) {
  if (typeof paramText === 'string') {
    if (!paramText.trim()) throw new Error('expected parameter text');
  } else if (!paramText || typeof paramText !== 'object') throw new Error('expected parameter text or a parameter mapping');
  if (typeof filename !== 'string' || !filename.trim() || filename.length > 1024) throw new Error('expected a parameter filename');
  const name = baseName(filename, 'fc.params');
  const result = reconstructRig(paramText, catalog, name);
  let rig = clone(result.rig);
  const current = currentRun?.rig || null;
  if ((current && rig.rig_id === current.rig_id) || knownRig(rig.rig_id)) rig.rig_id = uniqueRigId(rig, (id) => id === current?.rig_id || knownRig(id));
  const rev = nextRevision(rig, currentRun);
  Object.assign(rig, { revision_num: rev.revision_num, parent_rig_id: rev.parent_rig_id, updated_at_ms: Date.now() });
  rig = normalizeRig(rig, catalog);
  const audit = result.param_audit;
  const run = inspection(rig, catalog, audit);
  Object.assign(run, { title: `Reconstructed Rig · ${result.source_name}`, param_audit: clone(audit) });
  if (rev.prev) run.rig_diff = rigChanges(rev.prev, rig);
  const meta = Object.fromEntries(META_KEYS.map((k) => [k, clone(result[k])]));
  run.reconstruction = { ...meta, source_name: result.source_name, lever_arms: result.lever_arms, cage_source: result.cage_source };
  attachRun(run, catalog, { before: rev.prev ? currentRun : null, parentRig: rev.prev });
  return {
    run, result: { ...result, drc_report: run.drc_report },
    reconstruction: { ...meta, run_id: run.run_id, rig_id: rig.rig_id, revision_num: rig.revision_num },
  };
}

// studio_store.audit(record_run=True) in the browser: audit saved parameters against a run's rig.
export function auditRunClient(paramText, run, catalog, { before = null, parentRig = null } = {}) {
  const rig = clone(run.rig);
  const result = auditFcParams(rig, paramText, catalog);
  for (const p of rig.parts) Object.assign(p, { status: 'ok', issue_title: null, issue_detail: null });
  const next = inspection(rig, catalog, result);
  Object.assign(next, { title: 'FC parameter audit', param_audit: { ...result } });
  // The same rig keeps the lever-arm inputs its reconstruction recorded, for the unit-typo DRC rule.
  const arms = run.reconstruction?.lever_arms || run.lever_arm_inputs;
  if (arms) next.lever_arm_inputs = clone(arms);
  attachRun(next, catalog, { before, parentRig });
  return { run: next, result: { ...result, run_id: next.run_id } };
}

// A dropped flight log: rebuild the rig from embedded parameters when they identify one, bind the
// decoded track, or show the static bench pose of the rebuilt rig when the log has no position fix.
export function logRunClient(buffer, filename, catalog, currentRun = null, opts = {}) {
  const decoded = decodeLog(buffer, filename);
  const hasTrack = decoded.positions.length > 0;
  const current = currentRun?.rig || null;
  if (canReconstructFromParams(decoded.params)) {
    const rebuilt = reconstructRigClient(decoded.params, decoded.filename, catalog, currentRun, opts);
    if (!hasTrack) {
      const run = rebuilt.run;
      run.title = `Reconstructed Rig · ${decoded.filename}`;
      run.summary.headline = `${decoded.format}: ${decoded.param_count} embedded parameters, no position fix. ${run.summary.headline}`;
      return { ...rebuilt, decoded };
    }
    const rig = clone(rebuilt.run.rig);
    for (const p of rig.parts) Object.assign(p, { status: 'ok', issue_title: null, issue_detail: null });
    const run = trackRun(decoded, rig, catalog, true);
    run.reconstruction = rebuilt.run.reconstruction;
    run.param_audit = rebuilt.run.param_audit;
    attachRun(run, catalog, { parentRig: rebuilt.run.rig.parent_rig_id ? current : null });
    return { run, decoded, reconstruction: rebuilt.reconstruction };
  }
  if (!hasTrack) {
    throw new Error(`${decoded.filename}: no position fix or controller parameters could be decoded in the browser (${decoded.format}). ${LOCAL_STUDIO_HINT}`);
  }
  const bind = !!current && !['studio', 'log'].includes(current.authored_by);
  const rig = bind ? clone(current) : observationRig(catalog);
  for (const p of rig.parts) Object.assign(p, { status: 'ok', issue_title: null, issue_detail: null });
  const run = trackRun(decoded, normalizeRig(rig, catalog), catalog, bind);
  attachRun(run, catalog);
  return { run, decoded, reconstruction: null };
}

function trackRun(decoded, rig, catalog, bound) {
  const receivers = rig.parts.filter((p) => GNSS_KINDS.includes(p.kind));
  const sensor = receivers[0] || rig.parts.find((p) => FC_KINDS.includes(p.kind)) || rig.parts[0];
  const frames = trackFrames(decoded, sensor.part_id);
  const events = [];
  if (bound) {
    frames.forEach((f, i) => {
      const prev = i ? frames[i - 1] : null;
      const [reasons, contact] = cageReasons(f, prev, rig.safety_cage, true);
      f.guard_blocked = !!reasons.length;
      if (reasons.length && !(prev && prev.guard_blocked)) {
        event(events, f, 'SAFETY_CAGE_BLOCK', null, 'Observed cage breach', reasons.join(', '), 'Inspect the reported tracks at this time.', 'error', contact);
      }
    });
  }
  let headline = `${decoded.format} positions relative to the first fix, decoded in this browser tab. Intermediate poses are for display.`;
  if (decoded.attitude.length) headline += ' Attitude comes from the logged estimator.';
  if (bound && decoded.param_count) headline += ` 3D ${rig.chassis} rig reconstructed from ${decoded.param_count} embedded parameters.`;
  return makeRun(decoded.filename, rig, frames, events, catalog, { source: 'log_drop', headline, comparison: observationComparison('log_drop') });
}

// ---------------------------------------------------------------- 1-click sample presets
// UAV / UGV / USV / UUV badge per preset id, kept beside the presets so the preset objects stay as published.
export const PRESET_DOMAINS = {
  hex_rtk_gps2: 'UAV', quad_mag_fail: 'UAV', vtol_flow_rng: 'UAV', ugv_lidar_occluded: 'UGV', usv_rtk_survey: 'USV', rov_subsea_inspect: 'UUV',
};
const qgc = (rows) => ['# Onboard parameters for Vehicle 1', '#', '# Stack: PX4 Pro', ...rows.header, '#', '# Vehicle-Id Component-Id Name Value Type',
  ...rows.params.map(([k, v, t]) => `1\t1\t${k}\t${v}\t${t}`)].join('\n') + '\n';

export const SAMPLE_PARAMS = [
  {
    id: 'hex_rtk_gps2', label: 'Hex RTK · Forgotten GPS2 Arm', filename: 'field_hex_rtk_forgotten_gps2.params', stack: 'px4', tone: 'fail',
    expect: 'DRC WARN [0,0,0] arm → FAIL overlap',
    title: 'PX4 hexacopter (SYS_AUTOSTART 6001, SENS_BOARD_ROT 4) with dual-antenna RTK heading (EKF2_GPS_CTRL 15) whose secondary lever arm (SENS_GPS1_OFF*) was never measured: the DRC warns on the [0, 0, 0] arm and fails on what it puts the antenna into (flight controller, battery, compass keep-out).',
    content: qgc({
      header: ['# Vehicle: Multi-Rotor', '# Version: 1.15.2'],
      params: [['SYS_AUTOSTART', '6001', 6], ['SENS_BOARD_ROT', '4', 6], ['EKF2_IMU_POS_X', '0.000000000000000000', 9], ['EKF2_IMU_POS_Y', '0.000000000000000000', 9],
        ['EKF2_IMU_POS_Z', '0.000000000000000000', 9], ['EKF2_GPS_CTRL', '15', 6], ['EKF2_GPS_POS_X', '-0.050000000745058060', 9],
        ['EKF2_GPS_POS_Y', '-0.180000007152557373', 9], ['EKF2_GPS_POS_Z', '-0.150000005960464478', 9], ['SENS_GPS1_OFFX', '0.000000000000000000', 9],
        ['SENS_GPS1_OFFY', '0.000000000000000000', 9], ['SENS_GPS1_OFFZ', '0.000000000000000000', 9], ['GPS_1_CONFIG', '201', 6], ['GPS_2_CONFIG', '202', 6],
        ['SER_GPS1_BAUD', '0', 6], ['SER_GPS2_BAUD', '0', 6], ['GPS_UBX_MODE', '1', 6], ['MAV_0_CONFIG', '101', 6], ['GF_ACTION', '2', 6],
        ['GF_MAX_HOR_DIST', '150.000000000000000000', 9], ['GF_MAX_VER_DIST', '60.000000000000000000', 9], ['CAL_ACC0_XOFF', '0.012000000104308128', 9],
        ['CAL_GYRO0_XOFF', '-0.001800000085495412', 9], ['MC_ROLLRATE_P', '0.150000005960464478', 9]],
    }),
  },
  {
    id: 'quad_mag_fail', label: 'Quad · Compass Mag Keep-Out Fail', filename: 'quad_toiletbowl_mag_fail.param', stack: 'ardupilot', tone: 'fail',
    expect: 'DRC FAIL · GNSS 55.9 mm from battery',
    title: 'ArduPilot quad (FRAME_CLASS 1) whose GNSS/compass mast sits 55.9 mm from the battery pack: the compass keep-out (< 100 mm) fails in red, the classic toilet-bowl setup.',
    content: ['#NOTE: Mission Planner full parameter list, QUAD/X', 'FRAME_CLASS,1', 'FRAME_TYPE,1', 'AHRS_ORIENTATION,0', 'INS_POS1_X,0', 'INS_POS1_Y,0',
      'INS_POS1_Z,0', 'GPS1_TYPE,1', 'GPS_POS1_X,-0.09', 'GPS_POS1_Y,0', 'GPS_POS1_Z,-0.035', 'SERIAL3_PROTOCOL,5', 'SERIAL3_BAUD,230', 'FENCE_ENABLE,1',
      'FENCE_RADIUS,150', 'FENCE_ALT_MAX,80', 'COMPASS_OFS_X,-41', 'COMPASS_OFS_Y,73', 'COMPASS_OFS_Z,-12', 'ATC_RAT_RLL_P,0.135'].join('\r\n') + '\r\n',
  },
  {
    id: 'vtol_flow_rng', label: 'VTOL · Yaw 180° + Flow + Laser', filename: 'vtol_yaw180_flow_rng.params', stack: 'px4', tone: 'pass',
    expect: 'DRC 6/6 PASS · [REBOOT] patch',
    title: 'PX4 VTOL (SYS_AUTOSTART 13000) with the flight controller turned 180° (SENS_BOARD_ROT 4), optical flow and a TFmini laser on TELEM2: all six DRC rules pass and the QGC patch flags [REBOOT].',
    content: qgc({
      header: ['# Vehicle: VTOL Quad Tailsitter', '# Version: 1.15.2'],
      params: [['SYS_AUTOSTART', '13000', 6], ['SENS_BOARD_ROT', '4', 6], ['EKF2_IMU_POS_X', '0.000000000000000000', 9], ['EKF2_IMU_POS_Y', '0.000000000000000000', 9],
        ['EKF2_IMU_POS_Z', '0.000000000000000000', 9], ['EKF2_GPS_CTRL', '7', 6], ['EKF2_GPS_POS_X', '-0.039999999105930328', 9],
        ['EKF2_GPS_POS_Y', '0.000000000000000000', 9], ['EKF2_GPS_POS_Z', '-0.119999997317790985', 9], ['GPS_1_CONFIG', '201', 6], ['SER_GPS1_BAUD', '115200', 6],
        ['EKF2_OF_CTRL', '1', 6], ['EKF2_OF_POS_X', '0.090000003576278687', 9], ['EKF2_OF_POS_Y', '0.000000000000000000', 9], ['EKF2_OF_POS_Z', '0.025000000372529030', 9],
        ['SENS_TFMINI_CFG', '102', 6], ['SER_TEL2_BAUD', '115200', 6], ['EKF2_RNG_CTRL', '1', 6], ['EKF2_RNG_POS_X', '0.140000000596046448', 9],
        ['EKF2_RNG_POS_Y', '0.000000000000000000', 9], ['EKF2_RNG_POS_Z', '0.025000000372529030', 9], ['GF_ACTION', '2', 6],
        ['GF_MAX_HOR_DIST', '300.000000000000000000', 9], ['GF_MAX_VER_DIST', '120.000000000000000000', 9], ['CAL_MAG0_XOFF', '0.031000001356005669', 9],
        ['MC_PITCHRATE_P', '0.140000000596046448', 9]],
    }),
  },
  {
    id: 'ugv_lidar_occluded', label: 'UGV · 360° LiDAR Ring Occluded', filename: 'ugv_rover_lidar_mast_occluded.param', stack: 'ardupilot', tone: 'fail',
    expect: 'DRC FAIL · LiDAR ring 27.7% occluded',
    title: 'ArduRover survey UGV (CRUISE_SPEED, FRAME_CLASS 1) with a 360° obstacle LiDAR (PRX1_TYPE 5), a visual odometry camera (VISO_TYPE 1) and wheel encoders (WENC_TYPE 1): the GNSS lever arm puts the receiver right in front of the LiDAR, so the 360° horizon ring is occluded, the two bodies overlap and the compass sits inside the battery keep-out.',
    content: ['#NOTE: Mission Planner full parameter list, Rover / skid-steer survey UGV', 'CRUISE_SPEED,2.5', 'PILOT_STEER_TYPE,0', 'FRAME_CLASS,1',
      'GPS1_TYPE,1', 'GPS_POS1_X,0.10', 'GPS_POS1_Y,0.0', 'GPS_POS1_Z,-0.10', 'PRX1_TYPE,5', 'PRX1_POS_X,0.04', 'PRX1_POS_Y,0.0', 'PRX1_POS_Z,-0.08',
      'VISO_TYPE,1', 'VISO_POS_X,0.28', 'VISO_POS_Y,0.0', 'VISO_POS_Z,-0.04', 'WENC_TYPE,1', 'FENCE_ENABLE,1', 'FENCE_RADIUS,80'].join('\r\n') + '\r\n',
  },
  {
    id: 'usv_rtk_survey', label: 'USV · Dual-RTK Hydrographic Catamaran', filename: 'usv_catamaran_dual_rtk.param', stack: 'ardupilot', tone: 'pass',
    expect: 'DRC 6/6 PASS · moving-baseline heading',
    title: 'ArduBoat survey catamaran (FRAME_CLASS 2) with port / starboard moving-baseline RTK receivers (GPS1_TYPE 17, GPS2_TYPE 18) 0.44 m apart for GNSS heading and a hull echosounder (RNGFND1_TYPE 20): every lever arm, the board orientation and the geofence match the rig, so all six DRC rules pass.',
    content: ['#NOTE: Mission Planner full parameter list, Rover / boat survey catamaran', 'CRUISE_SPEED,3.0', 'FRAME_CLASS,2', 'AHRS_ORIENTATION,0',
      'INS_POS1_X,0', 'INS_POS1_Y,0', 'INS_POS1_Z,0', 'GPS1_TYPE,17', 'GPS2_TYPE,18', 'GPS_POS1_X,0.25', 'GPS_POS1_Y,-0.22', 'GPS_POS1_Z,-0.30',
      'GPS_POS2_X,0.25', 'GPS_POS2_Y,0.22', 'GPS_POS2_Z,-0.30', 'RNGFND1_TYPE,20', 'RNGFND1_POS_X,0.15', 'RNGFND1_POS_Y,0.0', 'RNGFND1_POS_Z,0.08',
      'FENCE_ENABLE,1', 'FENCE_RADIUS,300', 'FENCE_ALT_MAX,10'].join('\r\n') + '\r\n',
  },
  {
    id: 'rov_subsea_inspect', label: 'ROV · Subsea Camera + DVL Inspection', filename: 'ardusub_rov_dvl_inspect.param', stack: 'ardupilot', tone: 'fail',
    expect: 'DRC FAIL · FC compass 35 mm from battery',
    title: 'ArduSub inspection ROV (SURFACE_DEPTH, FRAME_CONFIG 1) with a forward subsea camera, a downward DVL (VISO_TYPE 1) and an echosounder altimeter (RNGFND1_TYPE 20). No GNSS works underwater, so the flight controller compass is the active magnetometer, and the default battery mount 35 mm below it fails the keep-out until the real battery enclosure position is entered.',
    content: ['#NOTE: Mission Planner full parameter list, Sub / vectored inspection ROV', 'SURFACE_DEPTH,-10', 'FRAME_CONFIG,1', 'AHRS_ORIENTATION,0',
      'VISO_TYPE,1', 'VISO_POS_X,-0.06', 'VISO_POS_Y,0.0', 'VISO_POS_Z,0.09', 'RNGFND1_TYPE,20', 'RNGFND1_POS_X,0.08', 'RNGFND1_POS_Y,0.0', 'RNGFND1_POS_Z,0.09',
      'FENCE_ENABLE,1', 'FENCE_ALT_MAX,30'].join('\r\n') + '\r\n',
  },
];

export const REFERENCE_SYSTEMS_JS = {
  mobile_manipulator_arm_eye: {
    support_margin_m:.02, model_assumptions:['Synthetic cuboids and ratings for screening'],
    schema: "musubi.system/1",
    links: [
      {"link_id": "cart", "instance_id": "cart", "mass_g": 2500, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.02877083333333334, 0, 0], [0, 0.04502083333333333, 0], [0, 0, 0.06441666666666668]], "primitives": [{"size_xyz_m": [0.44, 0.34, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "shoulder", "instance_id": "shoulder", "mass_g": 500, "com_xyz_m": [0.18, 0, 0], "inertia_kg_m2": [[0.0003, 0, 0], [0, 0.005549999999999999, 0], [0, 0, 0.005549999999999999]], "primitives": [{"size_xyz_m": [0.36, 0.06, 0.06], "center_xyz_m": [0.18, 0, 0]}]},
      {"link_id": "elbow", "instance_id": "elbow", "mass_g": 550, "com_xyz_m": [0.16, 0, 0], "inertia_kg_m2": [[0.00032999999999999994, 0, 0], [0, 0.004858333333333333, 0], [0, 0, 0.004858333333333333]], "primitives": [{"size_xyz_m": [0.32, 0.06, 0.06], "center_xyz_m": [0.16, 0, 0]}]},
      {"link_id": "wrist", "instance_id": "wrist", "mass_g": 150, "com_xyz_m": [0.05, 0, 0], "inertia_kg_m2": [[9e-05, 0, 0], [0, 0.00017, 0], [0, 0, 0.00017]], "primitives": [{"size_xyz_m": [0.1, 0.06, 0.06], "center_xyz_m": [0.05, 0, 0]}]},
      {"link_id": "payload", "instance_id": "payload", "mass_g": 1800, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0051, 0, 0], [0, 0.0051, 0], [0, 0, 0.00432]], "primitives": [{"size_xyz_m": [0.12, 0.12, 0.14], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "pan", "instance_id": "pan", "mass_g": 100, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.00022666666666666668, 0, 0], [0, 0.00022666666666666668, 0], [0, 0, 2.6666666666666667e-05]], "primitives": [{"size_xyz_m": [0.04, 0.04, 0.16], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "camera", "instance_id": "camera", "mass_g": 100, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[4.166666666666667e-05, 0, 0], [0, 4.166666666666667e-05, 0], [0, 0, 4.166666666666667e-05]], "primitives": [{"size_xyz_m": [0.05, 0.05, 0.05], "center_xyz_m": [0.0, 0.0, 0.0]}]}
    ],
    joints: [
      {"joint_id": "shoulder", "parent": "cart", "child": "shoulder", "type": "revolute", "origin_xyz_m": [0.1, 0, 0.28], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "elbow", "parent": "shoulder", "child": "elbow", "type": "revolute", "origin_xyz_m": [0.36, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "wrist", "parent": "elbow", "child": "wrist", "type": "revolute", "origin_xyz_m": [0.32, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "tool", "parent": "wrist", "child": "payload", "type": "fixed", "origin_xyz_m": [0.16, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "pan", "parent": "cart", "child": "pan", "type": "revolute", "origin_xyz_m": [-0.16, 0, 0.16], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "camera", "parent": "pan", "child": "camera", "type": "revolute", "origin_xyz_m": [0, 0, 0.12], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0}
    ],
    transducers: [
      {"type": "rolling_contact", "link_id": "cart", "xyz_m": [-0.2, -0.16, -0.1]},
      {"type": "rolling_contact", "link_id": "cart", "xyz_m": [-0.2, 0.16, -0.1]},
      {"type": "rolling_contact", "link_id": "cart", "xyz_m": [0.2, -0.16, -0.1]},
      {"type": "rolling_contact", "link_id": "cart", "xyz_m": [0.2, 0.16, -0.1]},
      {"type": "joint_effort", "link_id": "shoulder", "joint_id": "shoulder"},
      {"type": "joint_effort", "link_id": "elbow", "joint_id": "elbow"},
      {"type": "joint_effort", "link_id": "wrist", "joint_id": "wrist"},
      {"type": "joint_effort", "link_id": "pan", "joint_id": "pan"},
      {"type": "joint_effort", "link_id": "camera", "joint_id": "camera"}
    ],
    sensors: [
      {"sensor_id": "camera", "link_id": "camera", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]]},
      {"sensor_id": "tool_eye", "link_id": "wrist", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]], "xyz_m": [0.08, 0, 0.04]},
      {"sensor_id": "lidar", "link_id": "cart", "xyz_m": [0, 0, 0.15], "rays": [[1.0, 0.0, 0], [0.984807753012208, 0.17364817766693033, 0], [0.9396926207859084, 0.3420201433256687, 0], [0.8660254037844387, 0.49999999999999994, 0], [0.766044443118978, 0.6427876096865393, 0], [0.6427876096865394, 0.766044443118978, 0], [0.5000000000000001, 0.8660254037844386, 0], [0.3420201433256688, 0.9396926207859083, 0], [0.17364817766693041, 0.984807753012208, 0], [6.123233995736766e-17, 1.0, 0], [-0.1736481776669303, 0.984807753012208, 0], [-0.3420201433256685, 0.9396926207859084, 0], [-0.49999999999999983, 0.8660254037844387, 0], [-0.6427876096865394, 0.766044443118978, 0], [-0.7660444431189779, 0.6427876096865395, 0], [-0.8660254037844385, 0.5000000000000003, 0], [-0.9396926207859083, 0.3420201433256689, 0], [-0.984807753012208, 0.17364817766693028, 0], [-1.0, 1.2246467991473532e-16, 0], [-0.9848077530122081, -0.17364817766693003, 0], [-0.9396926207859084, -0.34202014332566866, 0], [-0.8660254037844386, -0.5000000000000001, 0], [-0.7660444431189783, -0.6427876096865389, 0], [-0.6427876096865395, -0.7660444431189779, 0], [-0.5000000000000004, -0.8660254037844384, 0], [-0.34202014332566855, -0.9396926207859084, 0], [-0.17364817766693033, -0.984807753012208, 0], [-1.8369701987210297e-16, -1.0, 0], [0.17364817766692997, -0.9848077530122081, 0], [0.342020143325669, -0.9396926207859083, 0], [0.49999999999999933, -0.866025403784439, 0], [0.6427876096865393, -0.7660444431189781, 0], [0.7660444431189778, -0.6427876096865396, 0], [0.8660254037844388, -0.49999999999999967, 0], [0.9396926207859084, -0.3420201433256686, 0], [0.984807753012208, -0.1736481776669304, 0]]}
    ],
    configurations: {"home": {"shoulder": -1.57, "elbow": -1.5, "wrist": 0, "pan": 1.0, "camera": 0}, "working": {"shoulder": -0.7, "elbow": 1.0, "wrist": 0, "pan": 0.4, "camera": 0}, "max_reach": {"shoulder": 0, "elbow": 0, "wrist": 0, "pan": 0, "camera": 0}, "recovery": {"shoulder": -1.57, "elbow": -1.5, "wrist": 0, "pan": 1.0, "camera": 0}},
    environment_fields: [
      {"gravity_m_s2": [0, 0, -9.80665]}
    ],
    internal_dof: 5,
    dc_bus:{capacitance_f:.002,nominal_v:24,max_v:30,brake_j:.1},
    braking_velocities:{shoulder:1,elbow:1},
    harness_routes: [
      {"route_id": "tool-power", "waypoints": [["cart", [0.0, 0.0, 0.0]], ["shoulder", [0.25, 0.04, 0]], ["wrist", [0.1, 0.04, 0]]], "available_length_m": 0.8, "min_bend_radius_m": 0.04, "resistance_ohm_per_m": 0.08, "current_a": 4, "max_drop_v": 0.2}
    ],
  },
  cubesat_6u_deployable_wings: {
    eclipse_load_wh:12, model_assumptions:['Synthetic cuboids and ratings for screening'],
    schema: "musubi.system/1",
    links: [
      {"link_id": "bus", "instance_id": "bus", "mass_g": 5800, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.04833333333333334, 0, 0], [0, 0.06283333333333334, 0], [0, 0, 0.024166666666666673]], "primitives": [{"size_xyz_m": [0.2, 0.1, 0.3], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left", "instance_id": "left", "mass_g": 350, "com_xyz_m": [-0.14, 0, 0], "inertia_kg_m2": [[0.00023811666666666666, 0, 0], [0, 0.0022885333333333337, 0], [0, 0, 0.002522916666666667]], "primitives": [{"size_xyz_m": [0.28, 0.09, 0.008], "center_xyz_m": [-0.14, 0, 0]}]},
      {"link_id": "right", "instance_id": "right", "mass_g": 350, "com_xyz_m": [0.14, 0, 0], "inertia_kg_m2": [[0.00023811666666666666, 0, 0], [0, 0.0022885333333333337, 0], [0, 0, 0.002522916666666667]], "primitives": [{"size_xyz_m": [0.28, 0.09, 0.008], "center_xyz_m": [0.14, 0, 0]}]},
      {"link_id": "tracker", "instance_id": "tracker", "mass_g": 120, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[4.5e-06, 0, 0], [0, 4.5e-06, 0], [0, 0, 4.5e-06]], "primitives": [{"size_xyz_m": [0.015, 0.015, 0.015], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "s_band", "instance_id": "s_band", "mass_g": 65, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[2.4375e-06, 0, 0], [0, 2.4375e-06, 0], [0, 0, 2.4375e-06]], "primitives": [{"size_xyz_m": [0.015, 0.015, 0.015], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "rw", "instance_id": "rw", "mass_g": 260, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[9.75e-06, 0, 0], [0, 9.75e-06, 0], [0, 0, 9.75e-06]], "primitives": [{"size_xyz_m": [0.015, 0.015, 0.015], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "mtq", "instance_id": "mtq", "mass_g": 80, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[3e-06, 0, 0], [0, 3e-06, 0], [0, 0, 3e-06]], "primitives": [{"size_xyz_m": [0.015, 0.015, 0.015], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "battery", "instance_id": "battery", "mass_g": 720, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[2.7e-05, 0, 0], [0, 2.7e-05, 0], [0, 0, 2.7e-05]], "primitives": [{"size_xyz_m": [0.015, 0.015, 0.015], "center_xyz_m": [0.0, 0.0, 0.0]}], "capacity_wh": 40}
    ],
    joints: [
      {"joint_id": "left", "parent": "bus", "child": "left", "type": "revolute", "origin_xyz_m": [-0.106, 0, 0.14], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "right", "parent": "bus", "child": "right", "type": "revolute", "origin_xyz_m": [0.106, 0, 0.14], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 5.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 3.0},
      {"joint_id": "tracker", "parent": "bus", "child": "tracker", "type": "fixed", "origin_xyz_m": [0.12, 0, 0.07], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "s_band", "parent": "bus", "child": "s_band", "type": "fixed", "origin_xyz_m": [0, 0, 0.16], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "rw", "parent": "bus", "child": "rw", "type": "fixed", "origin_xyz_m": [0, 0.01, -0.06], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "mtq", "parent": "bus", "child": "mtq", "type": "fixed", "origin_xyz_m": [0, -0.02, 0.04], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "battery", "parent": "bus", "child": "battery", "type": "fixed", "origin_xyz_m": [0, 0, -0.11], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"}
    ],
    transducers: [
      {"link_id": "rw", "type": "internal_momentum"},
      {"type": "joint_effort", "link_id": "left", "joint_id": "left"},
      {"type": "joint_effort", "link_id": "right", "joint_id": "right"}
    ],
    sensors: [
      {"sensor_id": "tracker", "link_id": "tracker", "rays": [[1, -0.03, 0.47], [1, -0.03, 0.5], [1, -0.03, 0.53], [1, 0, 0.47], [1, 0, 0.5], [1, 0, 0.53], [1, 0.03, 0.47], [1, 0.03, 0.5], [1, 0.03, 0.53]], "depends_on": ["rw"]},
      {"sensor_id": "s_band", "link_id": "s_band", "rays": [[0, -0.03, 0.97], [0, -0.03, 1], [0, -0.03, 1.03], [0, 0, 0.97], [0, 0, 1], [0, 0, 1.03], [0, 0.03, 0.97], [0, 0.03, 1], [0, 0.03, 1.03]]}
    ],
    configurations: {"stowed": {"left": -1.5707963267948966, "right": 1.5707963267948966}, "deployed": {"left": 0, "right": 0}},
    environment_fields: [
      {"gravity_m_s2": [0.0, 0.0, 0.0]}
    ],
    internal_dof: 2,
    harness_routes: [
      {"route_id": "panel-left", "waypoints": [["bus", [-0.08, 0, 0.12]], ["left", [-0.08, 0, 0]]], "available_length_m": 0.1, "min_bend_radius_m": 0.005, "resistance_ohm_per_m": 0.05, "current_a": 1},
      {"route_id": "panel-right", "waypoints": [["bus", [0.08, 0, 0.12]], ["right", [0.08, 0, 0]]], "available_length_m": 0.1, "min_bend_radius_m": 0.005, "resistance_ohm_per_m": 0.05, "current_a": 1}
    ],
  },
  dual_arm_wheeled_manipulator: {
    schema: "musubi.system/1",
    links: [
      {"link_id": "base", "instance_id": "base", "mass_g": 24000, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.585, 0, 0], [0, 0.6799999999999999, 0], [0, 0, 0.905]], "primitives": [{"size_xyz_m": [0.5, 0.45, 0.3], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_shoulder", "instance_id": "left_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_elbow", "instance_id": "left_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_wrist", "instance_id": "left_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_roll", "instance_id": "left_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_gripper", "instance_id": "left_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_shoulder", "instance_id": "right_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_elbow", "instance_id": "right_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_wrist", "instance_id": "right_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_roll", "instance_id": "right_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_gripper", "instance_id": "right_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "pan", "instance_id": "pan", "mass_g": 200, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0005333333333333334, 0, 0], [0, 0.0005333333333333334, 0], [0, 0, 0.00021333333333333333]], "primitives": [{"size_xyz_m": [0.08, 0.08, 0.16], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "tilt", "instance_id": "tilt", "mass_g": 150, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0003812500000000001, 0, 0], [0, 0.00014125000000000002, 0], [0, 0, 0.0004]], "primitives": [{"size_xyz_m": [0.08, 0.16, 0.07], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_front_wheel", "instance_id": "left_front_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_rear_wheel", "instance_id": "left_rear_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_front_wheel", "instance_id": "right_front_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_rear_wheel", "instance_id": "right_rear_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
    ],
    joints: [
      {"joint_id": "left_shoulder", "parent": "base", "child": "left_shoulder", "type": "revolute", "origin_xyz_m": [0.1, 0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_elbow", "parent": "left_shoulder", "child": "left_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_wrist", "parent": "left_elbow", "child": "left_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_roll", "parent": "left_wrist", "child": "left_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_gripper", "parent": "left_roll", "child": "left_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "right_shoulder", "parent": "base", "child": "right_shoulder", "type": "revolute", "origin_xyz_m": [0.1, -0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_elbow", "parent": "right_shoulder", "child": "right_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_wrist", "parent": "right_elbow", "child": "right_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_roll", "parent": "right_wrist", "child": "right_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_gripper", "parent": "right_roll", "child": "right_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "pan", "parent": "base", "child": "pan", "type": "revolute", "origin_xyz_m": [0, 0, 0.25], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "tilt", "parent": "pan", "child": "tilt", "type": "revolute", "origin_xyz_m": [0, 0, 0.24], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_front_wheel", "parent": "base", "child": "left_front_wheel", "type": "revolute", "origin_xyz_m": [0.2, 0.29, -0.15], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_rear_wheel", "parent": "base", "child": "left_rear_wheel", "type": "revolute", "origin_xyz_m": [-0.2, 0.29, -0.15], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_front_wheel", "parent": "base", "child": "right_front_wheel", "type": "revolute", "origin_xyz_m": [0.2, -0.29, -0.15], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_rear_wheel", "parent": "base", "child": "right_rear_wheel", "type": "revolute", "origin_xyz_m": [-0.2, -0.29, -0.15], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
    ],
    internal_dof: 14,
    configurations: {"home": {"left_shoulder": 0.0, "left_elbow": 0.0, "left_wrist": 0.0, "left_roll": 0.0, "right_shoulder": 0.0, "right_elbow": 0.0, "right_wrist": 0.0, "right_roll": 0.0, "pan": 0.0, "tilt": 0.0, "left_front_wheel": 0.0, "left_rear_wheel": 0.0, "right_front_wheel": 0.0, "right_rear_wheel": 0.0}, "working": {"left_shoulder": -0.25, "left_elbow": 0.45, "left_wrist": 0.15, "left_roll": 0.25, "right_shoulder": -0.25, "right_elbow": 0.45, "right_wrist": -0.15, "right_roll": 0.25, "pan": 0.25, "tilt": -0.15, "left_front_wheel": 0.0, "left_rear_wheel": 0.0, "right_front_wheel": 0.0, "right_rear_wheel": 0.0}},
    environment_fields: [
      {"gravity_m_s2": [0, 0, -9.80665]},
    ],
    transducers: [
      {"type": "joint_effort", "link_id": "left_shoulder", "joint_id": "left_shoulder"},
      {"type": "joint_effort", "link_id": "left_elbow", "joint_id": "left_elbow"},
      {"type": "joint_effort", "link_id": "left_wrist", "joint_id": "left_wrist"},
      {"type": "joint_effort", "link_id": "left_roll", "joint_id": "left_roll"},
      {"type": "joint_effort", "link_id": "right_shoulder", "joint_id": "right_shoulder"},
      {"type": "joint_effort", "link_id": "right_elbow", "joint_id": "right_elbow"},
      {"type": "joint_effort", "link_id": "right_wrist", "joint_id": "right_wrist"},
      {"type": "joint_effort", "link_id": "right_roll", "joint_id": "right_roll"},
      {"type": "joint_effort", "link_id": "pan", "joint_id": "pan"},
      {"type": "joint_effort", "link_id": "tilt", "joint_id": "tilt"},
      {"type": "joint_effort", "link_id": "left_front_wheel", "joint_id": "left_front_wheel"},
      {"type": "rolling_contact", "link_id": "left_front_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "left_rear_wheel", "joint_id": "left_rear_wheel"},
      {"type": "rolling_contact", "link_id": "left_rear_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "right_front_wheel", "joint_id": "right_front_wheel"},
      {"type": "rolling_contact", "link_id": "right_front_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "right_rear_wheel", "joint_id": "right_rear_wheel"},
      {"type": "rolling_contact", "link_id": "right_rear_wheel", "xyz_m": [0, 0, -0.075]},
    ],
    harness_routes: [
      {"route_id": "left", "waypoints": [["base", [0.0, 0.0, 0.0]], ["left_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
      {"route_id": "right", "waypoints": [["base", [0.0, 0.0, 0.0]], ["right_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
    ],
    sensors: [
      {"sensor_id": "tilt0", "link_id": "tilt", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]], "xyz_m": [0, -0.05, 0]},
      {"sensor_id": "tilt1", "link_id": "tilt", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]], "xyz_m": [0, 0.05, 0]},
    ],
    temporal_contract: {"sample_period_s": 0.02, "max_age_s": 0.1},
    model_assumptions: [
      "Synthetic dimensions and limits, idealized box links",
      "Only gravity enters the rigid body load calculation",
    ],
    hbom: {"components": [{"instance_id": "base", "parent_instance": null, "mass_g": 24000}, {"instance_id": "left_shoulder", "parent_instance": "base", "mass_g": 420}, {"instance_id": "left_elbow", "parent_instance": "left_shoulder", "mass_g": 420}, {"instance_id": "left_wrist", "parent_instance": "left_elbow", "mass_g": 420}, {"instance_id": "left_roll", "parent_instance": "left_wrist", "mass_g": 420}, {"instance_id": "left_gripper", "parent_instance": "left_roll", "mass_g": 250}, {"instance_id": "right_shoulder", "parent_instance": "base", "mass_g": 420}, {"instance_id": "right_elbow", "parent_instance": "right_shoulder", "mass_g": 420}, {"instance_id": "right_wrist", "parent_instance": "right_elbow", "mass_g": 420}, {"instance_id": "right_roll", "parent_instance": "right_wrist", "mass_g": 420}, {"instance_id": "right_gripper", "parent_instance": "right_roll", "mass_g": 250}, {"instance_id": "pan", "parent_instance": "base", "mass_g": 200}, {"instance_id": "tilt", "parent_instance": "pan", "mass_g": 150}, {"instance_id": "left_front_wheel", "parent_instance": "base", "mass_g": 450}, {"instance_id": "left_rear_wheel", "parent_instance": "base", "mass_g": 450}, {"instance_id": "right_front_wheel", "parent_instance": "base", "mass_g": 450}, {"instance_id": "right_rear_wheel", "parent_instance": "base", "mass_g": 450}]},
  },
  legged_wheeled_humanoid: {
    schema: "musubi.system/1",
    links: [
      {"link_id": "pelvis", "instance_id": "pelvis", "mass_g": 17000, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.414375, 0, 0], [0, 0.48166666666666663, 0], [0, 0, 0.6410416666666667]], "primitives": [{"size_xyz_m": [0.5, 0.45, 0.3], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "torso", "instance_id": "torso", "mass_g": 5500, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.12558333333333332, 0, 0], [0, 0.10633333333333332, 0], [0, 0, 0.11311666666666667]], "primitives": [{"size_xyz_m": [0.32, 0.38, 0.36], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_shoulder", "instance_id": "left_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_elbow", "instance_id": "left_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_wrist", "instance_id": "left_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_roll", "instance_id": "left_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_gripper", "instance_id": "left_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_shoulder", "instance_id": "right_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_elbow", "instance_id": "right_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_wrist", "instance_id": "right_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_roll", "instance_id": "right_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_gripper", "instance_id": "right_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "head_mount", "instance_id": "head_mount", "mass_g": 150, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0003812500000000001, 0, 0], [0, 0.00014125000000000002, 0], [0, 0, 0.0004]], "primitives": [{"size_xyz_m": [0.08, 0.16, 0.07], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_hip", "instance_id": "left_hip", "mass_g": 1800, "com_xyz_m": [0, 0, -0.13], "inertia_kg_m2": [[0.0111, 0, 0], [0, 0.0111, 0], [0, 0, 0.00192]], "primitives": [{"size_xyz_m": [0.08, 0.08, 0.26], "center_xyz_m": [0, 0, -0.13]}]},
      {"link_id": "left_knee", "instance_id": "left_knee", "mass_g": 1400, "com_xyz_m": [0, 0, -0.13], "inertia_kg_m2": [[0.008633333333333335, 0, 0], [0, 0.008633333333333335, 0], [0, 0, 0.0014933333333333335]], "primitives": [{"size_xyz_m": [0.08, 0.08, 0.26], "center_xyz_m": [0, 0, -0.13]}]},
      {"link_id": "left_ankle", "instance_id": "left_ankle", "mass_g": 550, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.00032999999999999994, 0, 0], [0, 0.004858333333333333, 0], [0, 0, 0.004858333333333333]], "primitives": [{"size_xyz_m": [0.32, 0.06, 0.06], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_front_wheel", "instance_id": "left_front_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_rear_wheel", "instance_id": "left_rear_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_hip", "instance_id": "right_hip", "mass_g": 1800, "com_xyz_m": [0, 0, -0.13], "inertia_kg_m2": [[0.0111, 0, 0], [0, 0.0111, 0], [0, 0, 0.00192]], "primitives": [{"size_xyz_m": [0.08, 0.08, 0.26], "center_xyz_m": [0, 0, -0.13]}]},
      {"link_id": "right_knee", "instance_id": "right_knee", "mass_g": 1400, "com_xyz_m": [0, 0, -0.13], "inertia_kg_m2": [[0.008633333333333335, 0, 0], [0, 0.008633333333333335, 0], [0, 0, 0.0014933333333333335]], "primitives": [{"size_xyz_m": [0.08, 0.08, 0.26], "center_xyz_m": [0, 0, -0.13]}]},
      {"link_id": "right_ankle", "instance_id": "right_ankle", "mass_g": 550, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.00032999999999999994, 0, 0], [0, 0.004858333333333333, 0], [0, 0, 0.004858333333333333]], "primitives": [{"size_xyz_m": [0.32, 0.06, 0.06], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_front_wheel", "instance_id": "right_front_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_rear_wheel", "instance_id": "right_rear_wheel", "mass_g": 450, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0009787499999999998, 0, 0], [0, 0.0016875, 0], [0, 0, 0.0009787499999999998]], "primitives": [{"size_xyz_m": [0.15, 0.06, 0.15], "center_xyz_m": [0.0, 0.0, 0.0]}]},
    ],
    joints: [
      {"joint_id": "torso", "parent": "pelvis", "child": "torso", "type": "revolute", "origin_xyz_m": [0, 0, 0.36], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_shoulder", "parent": "torso", "child": "left_shoulder", "type": "revolute", "origin_xyz_m": [0.1, 0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_elbow", "parent": "left_shoulder", "child": "left_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_wrist", "parent": "left_elbow", "child": "left_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_roll", "parent": "left_wrist", "child": "left_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_gripper", "parent": "left_roll", "child": "left_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "right_shoulder", "parent": "torso", "child": "right_shoulder", "type": "revolute", "origin_xyz_m": [0.1, -0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_elbow", "parent": "right_shoulder", "child": "right_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_wrist", "parent": "right_elbow", "child": "right_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_roll", "parent": "right_wrist", "child": "right_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_gripper", "parent": "right_roll", "child": "right_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "head_mount", "parent": "torso", "child": "head_mount", "type": "revolute", "origin_xyz_m": [0, 0, 0.24], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_hip", "parent": "pelvis", "child": "left_hip", "type": "revolute", "origin_xyz_m": [0, 0.15, -0.18], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_knee", "parent": "left_hip", "child": "left_knee", "type": "revolute", "origin_xyz_m": [0, 0, -0.3], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_ankle", "parent": "left_knee", "child": "left_ankle", "type": "revolute", "origin_xyz_m": [0, 0, -0.32], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_front_wheel", "parent": "left_ankle", "child": "left_front_wheel", "type": "revolute", "origin_xyz_m": [0.2, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_rear_wheel", "parent": "left_ankle", "child": "left_rear_wheel", "type": "revolute", "origin_xyz_m": [-0.2, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_hip", "parent": "pelvis", "child": "right_hip", "type": "revolute", "origin_xyz_m": [0, -0.15, -0.18], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_knee", "parent": "right_hip", "child": "right_knee", "type": "revolute", "origin_xyz_m": [0, 0, -0.3], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_ankle", "parent": "right_knee", "child": "right_ankle", "type": "revolute", "origin_xyz_m": [0, 0, -0.32], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_front_wheel", "parent": "right_ankle", "child": "right_front_wheel", "type": "revolute", "origin_xyz_m": [0.2, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_rear_wheel", "parent": "right_ankle", "child": "right_rear_wheel", "type": "revolute", "origin_xyz_m": [-0.2, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
    ],
    internal_dof: 20,
    configurations: {"home": {"torso": 0.0, "left_shoulder": 0.0, "left_elbow": 0.0, "left_wrist": 0.0, "left_roll": 0.0, "right_shoulder": 0.0, "right_elbow": 0.0, "right_wrist": 0.0, "right_roll": 0.0, "head_mount": 0.0, "left_hip": 0.0, "left_knee": 0.0, "left_ankle": 0.0, "left_front_wheel": 0.0, "left_rear_wheel": 0.0, "right_hip": 0.0, "right_knee": 0.0, "right_ankle": 0.0, "right_front_wheel": 0.0, "right_rear_wheel": 0.0}, "working": {"torso": 0.0, "left_shoulder": -0.25, "left_elbow": 0.45, "left_wrist": 0.15, "left_roll": 0.25, "right_shoulder": -0.25, "right_elbow": 0.45, "right_wrist": -0.15, "right_roll": 0.25, "head_mount": -0.15, "left_hip": 0.1, "left_knee": -0.2, "left_ankle": 0.1, "left_front_wheel": 0.0, "left_rear_wheel": 0.0, "right_hip": 0.1, "right_knee": -0.2, "right_ankle": 0.1, "right_front_wheel": 0.0, "right_rear_wheel": 0.0}},
    environment_fields: [
      {"gravity_m_s2": [0, 0, -9.80665]},
    ],
    transducers: [
      {"type": "joint_effort", "link_id": "torso", "joint_id": "torso"},
      {"type": "joint_effort", "link_id": "left_shoulder", "joint_id": "left_shoulder"},
      {"type": "joint_effort", "link_id": "left_elbow", "joint_id": "left_elbow"},
      {"type": "joint_effort", "link_id": "left_wrist", "joint_id": "left_wrist"},
      {"type": "joint_effort", "link_id": "left_roll", "joint_id": "left_roll"},
      {"type": "joint_effort", "link_id": "right_shoulder", "joint_id": "right_shoulder"},
      {"type": "joint_effort", "link_id": "right_elbow", "joint_id": "right_elbow"},
      {"type": "joint_effort", "link_id": "right_wrist", "joint_id": "right_wrist"},
      {"type": "joint_effort", "link_id": "right_roll", "joint_id": "right_roll"},
      {"type": "joint_effort", "link_id": "head_mount", "joint_id": "head_mount"},
      {"type": "joint_effort", "link_id": "left_hip", "joint_id": "left_hip"},
      {"type": "joint_effort", "link_id": "left_knee", "joint_id": "left_knee"},
      {"type": "joint_effort", "link_id": "left_ankle", "joint_id": "left_ankle"},
      {"type": "joint_effort", "link_id": "left_front_wheel", "joint_id": "left_front_wheel"},
      {"type": "rolling_contact", "link_id": "left_front_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "left_rear_wheel", "joint_id": "left_rear_wheel"},
      {"type": "rolling_contact", "link_id": "left_rear_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "right_hip", "joint_id": "right_hip"},
      {"type": "joint_effort", "link_id": "right_knee", "joint_id": "right_knee"},
      {"type": "joint_effort", "link_id": "right_ankle", "joint_id": "right_ankle"},
      {"type": "joint_effort", "link_id": "right_front_wheel", "joint_id": "right_front_wheel"},
      {"type": "rolling_contact", "link_id": "right_front_wheel", "xyz_m": [0, 0, -0.075]},
      {"type": "joint_effort", "link_id": "right_rear_wheel", "joint_id": "right_rear_wheel"},
      {"type": "rolling_contact", "link_id": "right_rear_wheel", "xyz_m": [0, 0, -0.075]},
    ],
    harness_routes: [
      {"route_id": "left", "waypoints": [["torso", [0.0, 0.0, 0.0]], ["left_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
      {"route_id": "right", "waypoints": [["torso", [0.0, 0.0, 0.0]], ["right_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
    ],
    sensors: [
      {"sensor_id": "head_mount0", "link_id": "head_mount", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]], "xyz_m": [0, 0, 0]},
    ],
    temporal_contract: {"sample_period_s": 0.02, "max_age_s": 0.1},
    model_assumptions: [
      "Synthetic dimensions and limits, idealized box links",
      "Only gravity enters the rigid body load calculation",
    ],
    hbom: {"components": [{"instance_id": "pelvis", "parent_instance": null, "mass_g": 17000}, {"instance_id": "torso", "parent_instance": "pelvis", "mass_g": 5500}, {"instance_id": "left_shoulder", "parent_instance": "torso", "mass_g": 420}, {"instance_id": "left_elbow", "parent_instance": "left_shoulder", "mass_g": 420}, {"instance_id": "left_wrist", "parent_instance": "left_elbow", "mass_g": 420}, {"instance_id": "left_roll", "parent_instance": "left_wrist", "mass_g": 420}, {"instance_id": "left_gripper", "parent_instance": "left_roll", "mass_g": 250}, {"instance_id": "right_shoulder", "parent_instance": "torso", "mass_g": 420}, {"instance_id": "right_elbow", "parent_instance": "right_shoulder", "mass_g": 420}, {"instance_id": "right_wrist", "parent_instance": "right_elbow", "mass_g": 420}, {"instance_id": "right_roll", "parent_instance": "right_wrist", "mass_g": 420}, {"instance_id": "right_gripper", "parent_instance": "right_roll", "mass_g": 250}, {"instance_id": "head_mount", "parent_instance": "torso", "mass_g": 150}, {"instance_id": "left_hip", "parent_instance": "pelvis", "mass_g": 1800}, {"instance_id": "left_knee", "parent_instance": "left_hip", "mass_g": 1400}, {"instance_id": "left_ankle", "parent_instance": "left_knee", "mass_g": 550}, {"instance_id": "left_front_wheel", "parent_instance": "left_ankle", "mass_g": 450}, {"instance_id": "left_rear_wheel", "parent_instance": "left_ankle", "mass_g": 450}, {"instance_id": "right_hip", "parent_instance": "pelvis", "mass_g": 1800}, {"instance_id": "right_knee", "parent_instance": "right_hip", "mass_g": 1400}, {"instance_id": "right_ankle", "parent_instance": "right_knee", "mass_g": 550}, {"instance_id": "right_front_wheel", "parent_instance": "right_ankle", "mass_g": 450}, {"instance_id": "right_rear_wheel", "parent_instance": "right_ankle", "mass_g": 450}]},
  },
  dual_arm_subsea_rov: {
    schema: "musubi.system/1",
    links: [
      {"link_id": "hull", "instance_id": "hull", "mass_g": 32000, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.7799999999999999, 0, 0], [0, 0.9066666666666665, 0], [0, 0, 1.2066666666666666]], "primitives": [{"size_xyz_m": [0.5, 0.45, 0.3], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_shoulder", "instance_id": "left_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_elbow", "instance_id": "left_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_wrist", "instance_id": "left_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_roll", "instance_id": "left_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_gripper", "instance_id": "left_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_shoulder", "instance_id": "right_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_elbow", "instance_id": "right_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_wrist", "instance_id": "right_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_roll", "instance_id": "right_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_gripper", "instance_id": "right_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "hd_tilt", "instance_id": "hd_tilt", "mass_g": 150, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0003812500000000001, 0, 0], [0, 0.00014125000000000002, 0], [0, 0, 0.0004]], "primitives": [{"size_xyz_m": [0.08, 0.16, 0.07], "center_xyz_m": [0.0, 0.0, 0.0]}]},
    ],
    joints: [
      {"joint_id": "left_shoulder", "parent": "hull", "child": "left_shoulder", "type": "revolute", "origin_xyz_m": [0.1, 0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_elbow", "parent": "left_shoulder", "child": "left_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_wrist", "parent": "left_elbow", "child": "left_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_roll", "parent": "left_wrist", "child": "left_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_gripper", "parent": "left_roll", "child": "left_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "right_shoulder", "parent": "hull", "child": "right_shoulder", "type": "revolute", "origin_xyz_m": [0.1, -0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_elbow", "parent": "right_shoulder", "child": "right_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_wrist", "parent": "right_elbow", "child": "right_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_roll", "parent": "right_wrist", "child": "right_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_gripper", "parent": "right_roll", "child": "right_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "hd_tilt", "parent": "hull", "child": "hd_tilt", "type": "revolute", "origin_xyz_m": [0, 0, 0.24], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
    ],
    internal_dof: 9,
    configurations: {"home": {"left_shoulder": 0.0, "left_elbow": 0.0, "left_wrist": 0.0, "left_roll": 0.0, "right_shoulder": 0.0, "right_elbow": 0.0, "right_wrist": 0.0, "right_roll": 0.0, "hd_tilt": 0.0}, "working": {"left_shoulder": -0.25, "left_elbow": 0.45, "left_wrist": 0.15, "left_roll": 0.25, "right_shoulder": -0.25, "right_elbow": 0.45, "right_wrist": -0.15, "right_roll": 0.25, "hd_tilt": -0.15}},
    environment_fields: [
      {"gravity_m_s2": [0, 0, -9.80665]},
      {"fluid_density_kg_m3": 1025, "displaced_volume_m3": 0.035, "buoyancy_center_xyz_m": [0, 0, 0.04]},
    ],
    transducers: [
      {"type": "joint_effort", "link_id": "left_shoulder", "joint_id": "left_shoulder"},
      {"type": "joint_effort", "link_id": "left_elbow", "joint_id": "left_elbow"},
      {"type": "joint_effort", "link_id": "left_wrist", "joint_id": "left_wrist"},
      {"type": "joint_effort", "link_id": "left_roll", "joint_id": "left_roll"},
      {"type": "joint_effort", "link_id": "right_shoulder", "joint_id": "right_shoulder"},
      {"type": "joint_effort", "link_id": "right_elbow", "joint_id": "right_elbow"},
      {"type": "joint_effort", "link_id": "right_wrist", "joint_id": "right_wrist"},
      {"type": "joint_effort", "link_id": "right_roll", "joint_id": "right_roll"},
      {"type": "joint_effort", "link_id": "hd_tilt", "joint_id": "hd_tilt"},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [0.0, -0.21, 0.0], "direction_xyz": [1, 0, 0], "reversible": true},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [0.0, 0.21, 0.0], "direction_xyz": [1, 0, 0], "reversible": true},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [0.0, 0.0, -0.21], "direction_xyz": [0, 1, 0], "reversible": true},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [0.0, 0.0, 0.21], "direction_xyz": [0, 1, 0], "reversible": true},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [-0.21, 0.0, 0.0], "direction_xyz": [0, 0, 1], "reversible": true},
      {"type": "fluid_reaction", "link_id": "hull", "xyz_m": [0.21, 0.0, 0.0], "direction_xyz": [0, 0, 1], "reversible": true},
    ],
    harness_routes: [
      {"route_id": "left", "waypoints": [["hull", [0.0, 0.0, 0.0]], ["left_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
      {"route_id": "right", "waypoints": [["hull", [0.0, 0.0, 0.0]], ["right_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
      {"route_id": "tether", "waypoints": [["hull", [-0.25, 0, 0]], ["hd_tilt", [0.0, 0.0, 0.0]]], "available_length_m": 0.6, "min_bend_radius_m": 0.03, "resistance_ohm_per_m": 0.02, "current_a": 3.0, "max_drop_v": 0.2},
    ],
    sensors: [
      {"sensor_id": "hd_tilt0", "link_id": "hd_tilt", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]], "xyz_m": [0, 0, 0]},
    ],
    temporal_contract: {"sample_period_s": 0.02, "max_age_s": 0.1},
    model_assumptions: [
      "Synthetic dimensions and limits, idealized box links",
      "Only gravity enters the rigid body load calculation",
      "Buoyancy, drag and tether tension require supplied external loads",
    ],
    hbom: {"components": [{"instance_id": "hull", "parent_instance": null, "mass_g": 32000}, {"instance_id": "left_shoulder", "parent_instance": "hull", "mass_g": 420}, {"instance_id": "left_elbow", "parent_instance": "left_shoulder", "mass_g": 420}, {"instance_id": "left_wrist", "parent_instance": "left_elbow", "mass_g": 420}, {"instance_id": "left_roll", "parent_instance": "left_wrist", "mass_g": 420}, {"instance_id": "left_gripper", "parent_instance": "left_roll", "mass_g": 250}, {"instance_id": "right_shoulder", "parent_instance": "hull", "mass_g": 420}, {"instance_id": "right_elbow", "parent_instance": "right_shoulder", "mass_g": 420}, {"instance_id": "right_wrist", "parent_instance": "right_elbow", "mass_g": 420}, {"instance_id": "right_roll", "parent_instance": "right_wrist", "mass_g": 420}, {"instance_id": "right_gripper", "parent_instance": "right_roll", "mass_g": 250}, {"instance_id": "hd_tilt", "parent_instance": "hull", "mass_g": 150}]},
  },
  orbital_servicing_osam_sat: {
    schema: "musubi.system/1",
    links: [
      {"link_id": "bus", "instance_id": "bus", "mass_g": 44000, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[1.0724999999999998, 0, 0], [0, 1.2466666666666666, 0], [0, 0, 1.6591666666666667]], "primitives": [{"size_xyz_m": [0.5, 0.45, 0.3], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_shoulder", "instance_id": "left_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_elbow", "instance_id": "left_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_wrist", "instance_id": "left_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_roll", "instance_id": "left_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "left_gripper", "instance_id": "left_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "right_shoulder", "instance_id": "right_shoulder", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_elbow", "instance_id": "right_elbow", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_wrist", "instance_id": "right_wrist", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_roll", "instance_id": "right_roll", "mass_g": 420, "com_xyz_m": [0.08, 0, 0], "inertia_kg_m2": [[0.00021175000000000002, 0, 0], [0, 0.0010018750000000002, 0], [0, 0, 0.0010018750000000002]], "primitives": [{"size_xyz_m": [0.16, 0.055, 0.055], "center_xyz_m": [0.08, 0, 0]}]},
      {"link_id": "right_gripper", "instance_id": "right_gripper", "mass_g": 250, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0002666666666666667, 0, 0], [0, 0.0003020833333333333, 0], [0, 0, 0.0003020833333333333]], "primitives": [{"size_xyz_m": [0.09, 0.08, 0.08], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "left_wing", "instance_id": "left_wing", "mass_g": 900, "com_xyz_m": [0, 0.33, 0], "inertia_kg_m2": [[0.031704375, 0, 0], [0, 0.0007668750000000001, 0], [0, 0, 0.0324375]], "primitives": [{"size_xyz_m": [0.1, 0.65, 0.015], "center_xyz_m": [0, 0.33, 0]}]},
      {"link_id": "right_wing", "instance_id": "right_wing", "mass_g": 900, "com_xyz_m": [0, -0.33, 0], "inertia_kg_m2": [[0.031704375, 0, 0], [0, 0.0007668750000000001, 0], [0, 0, 0.0324375]], "primitives": [{"size_xyz_m": [0.1, 0.65, 0.015], "center_xyz_m": [0, -0.33, 0]}]},
      {"link_id": "star_tracker", "instance_id": "star_tracker", "mass_g": 150, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[6.250000000000001e-05, 0, 0], [0, 6.250000000000001e-05, 0], [0, 0, 6.250000000000001e-05]], "primitives": [{"size_xyz_m": [0.05, 0.05, 0.05], "center_xyz_m": [0.0, 0.0, 0.0]}]},
      {"link_id": "hall_thruster", "instance_id": "hall_thruster", "mass_g": 600, "com_xyz_m": [0.0, 0.0, 0.0], "inertia_kg_m2": [[0.0010000000000000002, 0, 0], [0, 0.0010000000000000002, 0], [0, 0, 0.0010000000000000002]], "primitives": [{"size_xyz_m": [0.1, 0.1, 0.1], "center_xyz_m": [0.0, 0.0, 0.0]}]},
    ],
    joints: [
      {"joint_id": "left_shoulder", "parent": "bus", "child": "left_shoulder", "type": "revolute", "origin_xyz_m": [0.1, 0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_elbow", "parent": "left_shoulder", "child": "left_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_wrist", "parent": "left_elbow", "child": "left_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_roll", "parent": "left_wrist", "child": "left_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "left_gripper", "parent": "left_roll", "child": "left_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "right_shoulder", "parent": "bus", "child": "right_shoulder", "type": "revolute", "origin_xyz_m": [0.1, -0.32, 0.2], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_elbow", "parent": "right_shoulder", "child": "right_elbow", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_wrist", "parent": "right_elbow", "child": "right_wrist", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 0, 1], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_roll", "parent": "right_wrist", "child": "right_roll", "type": "revolute", "origin_xyz_m": [0.18, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_gripper", "parent": "right_roll", "child": "right_gripper", "type": "fixed", "origin_xyz_m": [0.22, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "left_wing", "parent": "bus", "child": "left_wing", "type": "revolute", "origin_xyz_m": [-0.18, 0.26, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "right_wing", "parent": "bus", "child": "right_wing", "type": "revolute", "origin_xyz_m": [-0.18, -0.26, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [1, 0, 0], "lower": -3.141592653589793, "upper": 3.141592653589793, "max_effort_nm": 100.0, "max_velocity_rad_s": 2.0, "brake_mode": "hold", "continuous_effort_nm": 60.0},
      {"joint_id": "star_tracker", "parent": "bus", "child": "star_tracker", "type": "fixed", "origin_xyz_m": [0, 0.32, 0.4], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
      {"joint_id": "hall_thruster", "parent": "bus", "child": "hall_thruster", "type": "fixed", "origin_xyz_m": [-0.32, 0, 0], "origin_rpy_deg": [0.0, 0.0, 0.0], "axis_xyz": [0, 1, 0], "lower": null, "upper": null, "max_effort_nm": null, "max_velocity_rad_s": null, "brake_mode": "unknown"},
    ],
    internal_dof: 10,
    configurations: {"home": {"left_shoulder": 0.0, "left_elbow": 0.0, "left_wrist": 0.0, "left_roll": 0.0, "right_shoulder": 0.0, "right_elbow": 0.0, "right_wrist": 0.0, "right_roll": 0.0, "left_wing": 0.0, "right_wing": 0.0}, "working": {"left_shoulder": -0.25, "left_elbow": 0.45, "left_wrist": 0.15, "left_roll": 0.25, "right_shoulder": -0.25, "right_elbow": 0.45, "right_wrist": -0.15, "right_roll": 0.25, "left_wing": 1.3, "right_wing": -1.3}},
    environment_fields: [
      {"gravity_m_s2": [0.0, 0.0, 0.0]},
    ],
    transducers: [
      {"type": "joint_effort", "link_id": "left_shoulder", "joint_id": "left_shoulder"},
      {"type": "joint_effort", "link_id": "left_elbow", "joint_id": "left_elbow"},
      {"type": "joint_effort", "link_id": "left_wrist", "joint_id": "left_wrist"},
      {"type": "joint_effort", "link_id": "left_roll", "joint_id": "left_roll"},
      {"type": "joint_effort", "link_id": "right_shoulder", "joint_id": "right_shoulder"},
      {"type": "joint_effort", "link_id": "right_elbow", "joint_id": "right_elbow"},
      {"type": "joint_effort", "link_id": "right_wrist", "joint_id": "right_wrist"},
      {"type": "joint_effort", "link_id": "right_roll", "joint_id": "right_roll"},
      {"type": "joint_effort", "link_id": "left_wing", "joint_id": "left_wing"},
      {"type": "joint_effort", "link_id": "right_wing", "joint_id": "right_wing"},
      {"type": "mass_expulsion", "link_id": "hall_thruster", "xyz_m": [0.0, 0.0, 0.0], "direction_xyz": [1, 0, 0]},
    ],
    harness_routes: [
      {"route_id": "left", "waypoints": [["bus", [0.0, 0.0, 0.0]], ["left_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
      {"route_id": "right", "waypoints": [["bus", [0.0, 0.0, 0.0]], ["right_gripper", [0.0, 0.0, 0.0]]], "available_length_m": 1.5, "min_bend_radius_m": 0.02, "resistance_ohm_per_m": 0.02, "current_a": 2.0, "max_drop_v": 0.2},
    ],
    sensors: [
      {"sensor_id": "star_tracker", "link_id": "star_tracker", "rays": [[1, -0.03, -0.03], [1, -0.03, 0], [1, -0.03, 0.03], [1, 0, -0.03], [1, 0, 0], [1, 0, 0.03], [1, 0.03, -0.03], [1, 0.03, 0], [1, 0.03, 0.03]]},
    ],
    temporal_contract: {"sample_period_s": 0.02, "max_age_s": 0.1},
    model_assumptions: [
      "Synthetic dimensions and limits, idealized box links",
      "Only gravity enters the rigid body load calculation",
    ],
    hbom: {"components": [{"instance_id": "bus", "parent_instance": null, "mass_g": 44000}, {"instance_id": "left_shoulder", "parent_instance": "bus", "mass_g": 420}, {"instance_id": "left_elbow", "parent_instance": "left_shoulder", "mass_g": 420}, {"instance_id": "left_wrist", "parent_instance": "left_elbow", "mass_g": 420}, {"instance_id": "left_roll", "parent_instance": "left_wrist", "mass_g": 420}, {"instance_id": "left_gripper", "parent_instance": "left_roll", "mass_g": 250}, {"instance_id": "right_shoulder", "parent_instance": "bus", "mass_g": 420}, {"instance_id": "right_elbow", "parent_instance": "right_shoulder", "mass_g": 420}, {"instance_id": "right_wrist", "parent_instance": "right_elbow", "mass_g": 420}, {"instance_id": "right_roll", "parent_instance": "right_wrist", "mass_g": 420}, {"instance_id": "right_gripper", "parent_instance": "right_roll", "mass_g": 250}, {"instance_id": "left_wing", "parent_instance": "bus", "mass_g": 900}, {"instance_id": "right_wing", "parent_instance": "bus", "mass_g": 900}, {"instance_id": "star_tracker", "parent_instance": "bus", "mass_g": 150}, {"instance_id": "hall_thruster", "parent_instance": "bus", "mass_g": 600}]},
  },
};

function contactMargin(points, p, polygon) {
  if (!points.length) return null;
  const turn = (a, b, c) => (b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0]);
  const chain = (seq) => {
    const h = [];
    for (const x of seq) {
      while (h.length > 1 && turn(h.at(-2), h.at(-1), x) <= 0) h.pop();
      h.push(x);
    }
    return h.slice(0, -1);
  };
  points.sort((a,b) => a[0]-b[0] || a[1]-b[1]);
  const hull = [...chain(points), ...chain(points.reverse())];
  if (hull.length < 3) throw Error('Degenerate support');
  polygon.push(...hull.map(point=>point.slice(0,2)));
  let inside = true, margin = Infinity;
  hull.forEach((a,i) => {
    const b = hull[(i+1)%hull.length];
    const x = b[0]-a[0], y = b[1]-a[1], u = p[0]-a[0], v = p[1]-a[1];
    const t = Math.max(0, Math.min(1, (x*u+y*v)/(x*x+y*y)));
    if (turn(a,b,p) < 0) inside = false;
    margin = Math.min(margin, Math.hypot(u-t*x, v-t*y));
  });
  return inside ? margin : -margin;
}

export function evaluateArticulatedPoseJs(system, configOrJoints) {
  const {links, joints, configurations = {}} = system;
  const q = typeof configOrJoints === 'string' ? configurations[configOrJoints]
    : configOrJoints ?? Object.values(configurations)[0] ?? {};
  const zero = [0,0,0], identity = rotationRows(zero);
  const plus = (a,b,k=1) => a.map((x,i) => x+k*b[i]);
  const mv = (r,v) => r.map(row => row.reduce((s,x,i) => s+x*v[i],0));
  const mm = (a,b) => a.map(row => b[0].map((_,i) => row.reduce((s,x,j) => s+x*b[j][i],0)));
  const point = ([p,r],x) => plus(p,mv(r,x));
  const direction = v => {
    const n = Math.hypot(...v);
    if (!n || !Number.isFinite(n)) throw Error('Invalid direction');
    return v.map(x => x/n);
  };
  const ids = new Set(links.map(l => l.link_id)), children = new Set(joints.map(j => j.child));
  const roots = [...ids].filter(id => !children.has(id));
  if (!q || roots.length !== 1 || ids.size !== links.length || children.size !== joints.length ||
      new Set(joints.map(j => j.joint_id)).size !== joints.length) throw Error('Invalid pose tree');
  const poses = Object.create(null);
  const jointAxes = new Map();
  poses[roots[0]] = [zero,identity];
  let todo = joints;
  while (todo.length) {
    const pending = [];
    for (const j of todo) {
      const parent = poses[j.parent];
      if (!parent) { pending.push(j); continue; }
      if (!ids.has(j.child)) throw Error('Unknown child');
      let p = point(parent,j.origin_xyz_m), r = mm(parent[1],rotationRows(j.origin_rpy_deg || zero));
      if (j.type !== 'fixed') {
        const a = direction(j.axis_xyz), v = q[j.joint_id];
        jointAxes.set(j.child,{...j,axis:mv(r,a),origin:p});
        if (!isNum(v)) throw Error('Incomplete pose');
        if (j.type === 'prismatic') p = plus(p,mv(r,a),v);
        else if (['revolute','continuous'].includes(j.type)) {
          const c = Math.cos(v), s = Math.sin(v);
          r = mm(r,identity.map((row,i) => row.map((x,k) =>
            c*x+(1-c)*a[i]*a[k]+s*cross(a,identity[k])[i])));
        } else throw Error('Unsupported joint');
      }
      poses[j.child] = [p,r];
    }
    if (pending.length === todo.length) throw Error('Disconnected pose tree');
    todo = pending;
  }
  let mass = 0, first = zero;
  const boxes = [], geometry = [];
  for (const l of links) {
    const pose = poses[l.link_id], m = l.mass_g/1000;
    if (!isNum(m) || m < 0) throw Error('Invalid mass');
    mass += m;
    first = plus(first,point(pose,l.com_xyz_m),m);
    for (const b of l.primitives || []) {
      const center = point(pose,b.center_xyz_m), r = mm(pose[1],rotationRows(b.rpy_deg || zero));
      const h = mv(r.map(row => row.map(Math.abs)),b.size_xyz_m);
      boxes.push([l.link_id,[plus(center,h,-0.5),plus(center,h,0.5)]]);
      geometry.push({link_id:l.link_id, corners:Array.from({length:8},(_,mask) =>
        plus(center,mv(r,b.size_xyz_m.map((x,i) => x*(mask & (1<<i) ? 0.5 : -0.5)))))});
    }
  }
  if (!(mass > 0)) throw Error('Missing mass');
  const com = first.map(x => x/mass);
  const contacts = (system.transducers || []).filter(c =>
    ['rolling_contact','intermittent_contact'].includes(c.type) && c.active !== false)
    .map(c => point(poses[c.link_id],c.xyz_m));
  const rays = [];
  const visibility = (system.sensors || []).map(sensor => {
    const pose = poses[sensor.link_id], p = point(pose,sensor.xyz_m || zero);
    const blockers = new Set(), directions = sensor.rays || [sensor.direction_xyz];
    if (!directions.length) throw Error('Missing sightlines');
    let hits = 0;
    for (const v of directions) {
      const d = mv(pose[1],direction(v));
      let nearest = Infinity;
      for (const [key,box] of boxes) {
        if (key === sensor.link_id) continue;
        const t = rayBox(p,d,box,Infinity,0);
        if (t !== null) { blockers.add(key); nearest = Math.min(nearest,t); }
      }
      const blocked = nearest !== Infinity;
      if (blocked) hits++;
      rays.push({start:p,end:plus(p,d,blocked ? nearest : 0.6),blocked});
    }
    return {sensor_id:sensor.sensor_id,position_m:p,occlusion_fraction:hits/directions.length,
      blockers:[...blockers].sort()};
  });
  const segments = joints.map(j => [poses[j.parent][0],poses[j.child][0]]);
  const support_polygon_xy_m=[], parents=new Map(joints.map(joint=>[joint.child,joint.parent]));
  const bodies=links.map(link=>{
    const [pos,orient]=poses[link.link_id], path=[];
    for(let id=link.link_id;parents.has(id);id=parents.get(id)) if(jointAxes.has(id)) path.push(jointAxes.get(id));
    const tensor=mm(mm(orient,link.inertia_kg_m2??identity.map(()=>zero)),identity.map((_,index)=>orient.map(row=>row[index])));
    return {id:link.link_id,mass:link.mass_g/1000,center:point([pos,orient],link.com_xyz_m),tensor,path};
  });
  return {poses,segments,boxes,com_xyz_m:com,support_margin_m:contactMargin(contacts,com,support_polygon_xy_m),support_polygon_xy_m,
    floor_m:contacts[0]?.[2],visibility,geometry,rays,system,q:{...q},mass_kg:mass,
    bodies,
    routes:(system.harness_routes??[]).map(route=>({...route,points:route.waypoints.map(([key,pos])=>point(poses[key],pos))}))};
}

function inventorySummary(components) {
  for (const p of components) {
    if (typeof p.instance_id !== 'string' || !p.instance_id ||
        (p.depends_on != null && (!Array.isArray(p.depends_on) || new Set(p.depends_on).size !== p.depends_on.length))) {
      throw Error('Invalid component');
    }
    for (const key of ['lead_days','mass_g','cost']) {
      if (p[key] != null && (!isNum(p[key]) || p[key] < 0)) throw Error('Invalid '+key);
    }
  }
  const parts = new Map(components.map(p => [p.instance_id,p]));
  if (parts.size !== components.length || parts.has(undefined)) throw Error('Invalid inventory');
  const edges = new Map(components.map(p => [p.instance_id,new Set(p.depends_on || [])]));
  for (const p of components) if (p.parent_instance != null) edges.get(p.parent_instance).add(p.instance_id);
  const roots = new Set(parts.keys()), active = new Set(), memo = new Map();
  for (const children of edges.values()) for (const id of children) roots.delete(id);
  function visit(id) {
    if (active.has(id) || !parts.has(id)) throw Error('Invalid component graph');
    if (memo.has(id)) return memo.get(id);
    active.add(id);
    const descendants = new Set();
    let days = 0;
    for (const child of edges.get(id)) {
      const result = visit(child);
      days = Math.max(days,result.days);
      descendants.add(child);
      for (const sub of result.descendants) descendants.add(sub);
    }
    active.delete(id);
    const status = {descendants,days:days+(parts.get(id).lead_days ?? 0)};
    memo.set(id,status);
    return status;
  }
  for (const id of parts.keys()) visit(id);
  const suppliers = new Map();
  for (const branch of roots.size === 1 ? edges.get([...roots][0]) : roots) {
    for (const id of visit(branch).descendants) {
      const supplier = parts.get(id).supplier;
      if (!supplier) continue;
      if (!suppliers.has(supplier)) suppliers.set(supplier,new Set());
      suppliers.get(supplier).add(branch);
    }
  }
  const known = key => components.every(p => isNum(p[key]) && p[key] >= 0);
  const total = key => known(key) ? components.reduce((n,p) => n+p[key],0) : null;
  const cost = total('cost');
  return {mass_g:total('mass_g'),cost,
    cost_share_pct:Object.fromEntries(components.map(p => [p.instance_id,cost ? 100*p.cost/cost : null])),
    subtier_spof:[...suppliers].filter(([,branches]) => branches.size > 1).map(([s]) => s).sort(),
    lead_days:known('lead_days') ? Math.max(...[...roots].map(id => visit(id).days)) : null};
}

export function previewHbomSwapJs(hbom, instanceId, replacementPart) {
  if (!hbom.components.some(p => p.instance_id === instanceId)) throw Error('Unknown instance');
  const before = inventorySummary(hbom.components);
  const after = inventorySummary(hbom.components.map(p => p.instance_id === instanceId ?
    {...p,...replacementPart,instance_id:instanceId} : p));
  const change = key => before[key] == null || after[key] == null ? null : after[key]-before[key];
  return {before,after,delta_mass_g:change('mass_g'),delta_lead_days:change('lead_days'),
    advisory_only:true,legal_determination:false,human_compliance_signoff_required:true};
}
