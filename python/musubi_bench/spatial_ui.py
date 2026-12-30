"""Bounded data-only spatial bindings. No authority or evidence fields are writable."""

import json
import math
import re


FIELDS = {
    'GhostPose': 'pose cov style', 'CylinderGauge': 'anchor values ceiling wake vector kind',
    'EnvelopeShape': 'anchor kind radius ratio wake axes', 'PhaseArc': 'anchor angle_deg limit_deg wake kind',
    'ModalDeform': 'anchor freq rms lens', 'StressRipple': 'from to intensity kind', 'RayBundle': 'from to nis gate',
    'FrustumField': 'anchor occluded clock_skew_ms skew_ms sampling_window_ms wake ratio hfov_deg vfov_deg mount_rpy_deg', 'SensorEyePip': 'anchor jello streak wake occluded',
    'CometMarker': 'anchor position radius vector wake', 'RibbonTrack': 'bands', 'PokeHandle': 'anchor kind',
    'StrobeLens': 'lock_hz apparent_hz gain', 'Scene': 'nodes', 'DrawerSection': 'kind body',
}
CHOICES = {
    'CylinderGauge': 'thrust bias wind current', 'PhaseArc': 'lag torque yaw', 'StressRipple': 'wave harness regen tether',
    'GhostPose': 'belief target shadow flip_warn detached', 'EnvelopeShape': 'sphere ellipsoid cone torus polygon',
    'PokeHandle': 'force_drag fault_toggle mass_hook rail_slide hbom_ring', 'DrawerSection': 'note',
    'RibbonTrack': 'divergence vib_spectrum saturation link_state',
}
TOKEN = re.compile(r'\s*("(?:[^"\\]|\\.)*"|\$\w+\.[\w.]+|[a-zA-Z_]\w*|[-+.\d][\d.eE+-]*|[=()[\],])', re.ASCII)
ANCHOR = re.compile(r'body|ground|cog|world:sky|belief|(?:rotor|part|sensor):[\w.*-]+|(?:link|joint):[\w.-]+(?:::[\w.-]+)?', re.ASCII)
VECTORS = {'pose', 'cov', 'values', 'vector', 'axes', 'position', 'mount_rpy_deg'}
PROSE = 'TIER0_PROSE_STRIPPED'


def numeric(value):
    return type(value) in (float, int) and abs(value) <= 1e9 and math.isfinite(value)


def anchors_for(rig, catalog):
    valid = {'body', 'ground', 'cog', *rig.get('valid_anchors', [])}
    chassis = catalog.get('chassis_defs', {}).get(rig.get('chassis'), {})
    valid.update(f'rotor:{index}' for index, _ in enumerate(chassis.get('rotors', rig.get('rotors', []))))
    if 'rotor:0' in valid:
        valid.add('rotor:*')
    for part in rig.get('parts', []):
        valid.add('part:' + part['part_id'])
        spec = catalog.get('part_defs', {}).get(part.get('kind'), {})
        if spec.get('sensor_volume') or spec.get('category') in ('navigation', 'perception') or part.get('kind', '').startswith(('flight_controller', 'fc_', 'rov_navigator')):
            valid.add('sensor:' + part['part_id'])
    for key in ('link', 'joint'):
        for item in rig.get(key + 's', (rig.get('system') or {}).get(key + 's', [])):
            name = item.get(key + '_id', item.get('id')) if isinstance(item, dict) else item
            valid.add(f'{key}:{name}')
    return valid


class SpatialStream:
    def __init__(self, rig=None, frame=None, catalog=None):
        self.anchors = anchors_for(rig or {}, catalog or {})
        self.frame = frame or {}
        self.pending = ''
        self.size = 0
        self.bindings = {}
        self.selected = None
        self.warnings = []
        self.drawer = []

    def warn(self, code):
        if len(self.warnings) < 128:
            self.warnings.append(code)

    def read(self, word):
        if word.startswith('"'):
            return json.loads(word)
        if word.startswith('$'):
            path = word[1:].split('.')
            if path[0] == 'ch':
                path[0] = 'channels'
            if path[0] == 'ekf' and path[1] in ('pose', 'belief_pose'):
                path[1] = 'belief_xyz_m'
            value = self.frame
            for key in path:
                value = value.get(key) if isinstance(value, dict) else None
            return value
        if word in ('true', 'false'):
            return int(word == 'true')
        if word[:1] in '0123456789+-.':
            try:
                return float(word)
            except ValueError:
                return None
        return self.bindings.get(word)

    def assign(self, kind, props, key, value):
        if key not in FIELDS[kind].split():
            self.warn(PROSE if key in ('text', 'label', 'title', 'html', 'markdown', 'body') else 'UNKNOWN_PROPERTY')
        elif key in ('anchor', 'from', 'to'):
            if not isinstance(value, str) or not ANCHOR.fullmatch(value):
                self.warn(PROSE)
            elif value in self.anchors or (key, value) in (('from', 'world:sky'), ('to', 'belief')):
                props[key] = value
            else:
                props[key] = 'body'
                self.warn('UNKNOWN_ANCHOR_FALLBACK')
        elif key == 'body' and isinstance(value, str):
            props[key] = value[:512]
        elif key == 'lens' and isinstance(value, dict) and value.get('type') == 'StrobeLens' and self.bindings.get(value.get('id')) is value:
            props[key] = value['props']
        elif key in ('kind', 'style', 'bands'):
            items = value if key == 'bands' and isinstance(value, list) else [value]
            valid = [item for item in items if item in CHOICES[kind].split()]
            if len(valid) != len(items):
                self.warn(PROSE)
            if key == 'bands':
                props[key] = valid[:4]
            elif valid:
                props[key] = valid[0]
        elif key in VECTORS and isinstance(value, list) and (key == 'values' or len(value) == 3) and all(map(numeric, value)):
            props[key] = value[:64]
        elif numeric(value) and key not in VECTORS | {'nodes', 'lens', 'body'}:
            props[key] = value
        else:
            self.warn(PROSE if isinstance(value, str) else 'INVALID_VALUE')

    def line(self, raw):
        words = []
        index = 0
        while index < len(raw):
            match = TOKEN.match(raw, index)
            if not match:
                if not raw[index:].strip() or raw[index:].lstrip().startswith('#'):
                    break
                return self.warn('INVALID_LINE')
            words.append(match[1])
            index = match.end()
        if not words:
            return
        if len(words) < 4 or not re.fullmatch(r'[A-Za-z_]\w*', words[0]) or words[1] != '=' or words[3] != '(':
            return self.warn('INVALID_LINE')
        name, kind = words[0], words[2]
        if kind not in FIELDS:
            return self.warn(PROSE if kind == 'TextBox' else 'UNKNOWN_PRIMITIVE')
        props, members = {}, []
        tokens = iter(words[4:])
        word = next(tokens, '')
        while word and word != ')':
            if kind == 'Scene':
                key = 'nodes'
            else:
                key = word
                if next(tokens, '') != '=':
                    return self.warn(PROSE)
                word = next(tokens, '')
            if word == '[':
                value = []
                word = next(tokens, '')
                while word and word != ']':
                    value.append(self.read(word))
                    word = next(tokens, '')
                    if word != ',':
                        break
                    word = next(tokens, '')
                if word == ']':
                    word = next(tokens, '')
            else:
                value = self.read(word)
                word = next(tokens, '')
            if kind == 'Scene' and isinstance(value, list):
                members = value
            else:
                self.assign(kind, props, key, value)
            if word != ',':
                break
            word = next(tokens, '')
        if word not in ('', ')') or next(tokens, None) is not None:
            return self.warn('INVALID_LINE')
        if kind in ('EnvelopeShape', 'PhaseArc', 'FrustumField'):
            props['wake'] = min(1, max(0, props.get('wake', .7)))
        if kind == 'StrobeLens':
            props['gain'] = min(50, max(5, props.get('gain', 25)))
        if kind == 'DrawerSection' and props.get('kind') == 'note' and props.get('body') and len(self.drawer) < 8:
            self.drawer.append(props['body'])
        if kind == 'Scene':
            self.selected = members
        self.bindings[name] = dict(id=name, type=kind, props=props)

    def feed(self, chunk='', end=False):
        if self.size <= 65536:
            self.size += len(chunk.encode('utf8', 'replace'))
            if self.size > 65536:
                self.warn('SIZE_LIMIT')
            else:
                self.pending += chunk
        lines = self.pending.split('\n')
        self.pending = '' if end else lines.pop()
        for raw in lines:
            self._safe_line(raw)
        before, notes, prior = len(self.warnings), len(self.drawer), self.selected
        name = re.split(r'\W', self.pending.strip(), 1)[0]
        old = self.bindings.get(name)
        if self.pending:
            self._safe_line(self.pending)
        nodes, eyes, bands = [], 0, 4
        for node in self.bindings.values() if self.selected is None else self.selected:
            if not isinstance(node, dict) or self.bindings.get(node.get('id')) is not node or node['type'] in ('Scene', 'DrawerSection', 'StrobeLens'):
                continue
            eyes += node['type'] == 'SensorEyePip'
            if len(nodes) >= 24 or (node['type'] == 'SensorEyePip' and eyes > 2):
                self.warn('CLUTTER_LIMIT')
                continue
            if node['type'] == 'RibbonTrack':
                used = node['props'].get('bands', CHOICES['RibbonTrack'].split())[:bands]
                bands -= len(used)
                if not used:
                    continue
                node = dict(node, props=dict(bands=used))
            nodes.append(node)
        result = dict(schema='musubi.spatial_ui/1', author_kind='coding_agent', nodes=nodes,
                      drawer=self.drawer.copy(), warnings=self.warnings.copy())
        if self.pending:
            if old:
                self.bindings[name] = old
            else:
                self.bindings.pop(name, None)
        self.selected = prior
        del self.drawer[notes:]
        del self.warnings[before:]
        return result

    def _safe_line(self, raw):
        try:
            self.line(raw)
        except (TypeError, ValueError):
            self.warn('INVALID_LINE')


def parse_spatial_ui(source, rig=None, frame=None, catalog=None):
    return SpatialStream(rig, frame, catalog).feed(source, True)


def direct(run, frame, catalog):
    vib, act, channels = (frame.get(key) or {} for key in ('vib', 'act', 'channels'))
    rig = run.get('rig', {})
    fc = next((part for part in rig.get('parts', []) if part.get('kind', '').startswith(('flight_controller', 'fc_', 'rov_navigator'))), None)
    rotors = 'rotor:*' in anchors_for(rig, catalog)
    center = json.dumps('part:' + fc['part_id'] if fc else 'body')
    lines = ['tracks=RibbonTrack()']
    if frame.get('stopping'):
        lines.append('brake=EnvelopeShape(anchor="body",kind="cone",wake=.7)')
    shadow = frame.get('shadow')
    if shadow:
        lines.extend([f'prediction=GhostPose(style="shadow",pose={json.dumps(shadow["xyz_m"])})',
                      f'residual=CylinderGauge(vector={json.dumps(shadow["inferred_wind_or_current_mps"])})'])
        if shadow['shifted_cog_m']:
            lines.append(f'shift=CometMarker(position={json.dumps(shadow["shifted_cog_m"])})')
    rms, lag = vib.get('rms_mps2', 0), vib.get('phase_lag_deg', 0)
    if rms > 0 and vib.get('dom_freq_hz', 0) > 0:
        source = 'rotor:0' if rotors else 'body'
        lines.extend(['lens=StrobeLens(lock_hz=$vib.dom_freq_hz,apparent_hz=1.5,gain=25)',
                      'flex=ModalDeform(anchor="body",freq=$vib.dom_freq_hz,rms=$vib.rms_mps2,lens=lens)',
                      f'wave=StressRipple(from="{source}",to={center},intensity=$vib.rms_mps2)'])
    if vib.get('imu_clip_pct', 0) >= .7:
        lines.extend([f'imu=EnvelopeShape(anchor={center},kind="sphere",radius=.14,ratio=$vib.imu_clip_pct)',
                      f'bias=CylinderGauge(kind="bias",anchor={center},values=[$vib.imu_clip_pct])'])
    if frame.get('ekf') is not None:
        lines.extend(['belief=GhostPose(pose=$ekf.belief_pose,cov=$ekf.cov_xyz_m2,style="belief")',
                      'rays=RayBundle(from="world:sky",to="belief",nis=$ekf.nis_max,gate=5)'])
    if act.get('u_norm'):
        site = 'rotor:*' if rotors else 'body'
        lines.append(f'thrust=CylinderGauge(kind="thrust",anchor="{site}",values=$act.u_norm,ceiling=1,wake=0)')
    if abs(lag) > 0:
        lines.append('lag=PhaseArc(anchor="body",angle_deg=$vib.phase_lag_deg,limit_deg=90,wake=.25)')
    elif frame.get('ghost_rpy_deg') and frame.get('real_rpy_deg'):
        errors = [(target - actual + 180) % 360 - 180 for target, actual in zip(frame['ghost_rpy_deg'], frame['real_rpy_deg'])]
        angle = round(max(errors, key=abs), 6)
        if abs(angle) >= 22.5:
            lines.append(f'attitude=PhaseArc(anchor="body",angle_deg={angle},limit_deg=90,wake=.25)')
    if act.get('yaw_scale', 1) < .3:
        lines.append(f'yaw=PhaseArc(kind="yaw",angle_deg={(1-act["yaw_scale"])*360},limit_deg=360)')
    for key in ('wind', 'current'):
        if isinstance(channels.get(key), list):
            lines.append(f'{key}=CylinderGauge(kind="{key}",vector=$ch.{key})')
    occluded, skew = channels.get('occluded', 0), channels.get('clock_skew_ms', 0)
    if channels.get('jello') or occluded or rms >= .5 and abs(lag) >= 20:
        jitter = '$ch.jello' if channels.get('jello') else '$vib.rms_mps2'
        lines.append(f'eye=SensorEyePip(jello={jitter},streak={lag},occluded={occluded},wake=.5)')
    def site(pattern):
        return next((part for part in rig.get('parts', []) if re.search(pattern, part.get('kind', ''))), None)

    def at(part):
        return json.dumps('part:'+part['part_id'] if part else 'body')

    sensor = site('camera|lidar|gimbal|optical|star_tracker') or fc
    battery = site('battery')
    source = site('motor|esc_|power_|pdb') or battery
    compass = site('compass|magnet|gnss|gps') or fc
    amps = abs(act.get('bus_a', channels.get('bus_a', 0)))
    if amps and source:
        radius = .005*amps
        gap = math.dist(source['mount_xyz_m'], compass['mount_xyz_m']) if compass else math.inf
        lines.append(f'emi=EnvelopeShape(anchor={at(source)},kind="torus",radius={radius},ratio={min(1,radius/max(.001,gap))},wake=0)')
        if gap < radius:
            lines.append(f'north=PhaseArc(kind="yaw",anchor={at(compass)},angle_deg={90*(1-gap/radius)},limit_deg=90,wake=0)')
    window = channels.get('sampling_window_ms', 0)
    if skew or window or occluded:
        lines.append(f'field=FrustumField(anchor={at(sensor)},skew_ms={skew},sampling_window_ms={window},occluded={occluded},wake=0)')
    if channels.get('support_polygon_xy_m') and channels.get('zmp_xy_m'):
        lines.extend(['support=EnvelopeShape(anchor="ground",kind="polygon",ratio=1,wake=0)', 'zmp=CometMarker(anchor="ground",wake=.6)'])
    if channels.get('com_xyz_m'):
        lines.append('mass=CometMarker(position=$ch.com_xyz_m)')
    if channels.get('harness_bend_ratio', 1) < 1:
        lines.append(f'bend=StressRipple(kind="harness",from={at(battery)},to={center},intensity=1)')
    if channels.get('regen_overvolt_pct', 0) > 0:
        lines.append(f'regen=StressRipple(kind="regen",from={at(battery)},to={center},intensity=1)')
    if channels.get('recoil_impulse_ns'):
        lines.append('recoil=CylinderGauge(vector=$ch.recoil_impulse_ns)')
    if channels.get('gnss_denied'):
        lines.append('denied=RayBundle(from="world:sky",to="belief",nis=10,gate=5)')
    if channels.get('cob_xyz_m'):
        lines.extend(['buoy=CometMarker(position=$ch.cob_xyz_m,vector=[0,0,.2])','weight=CylinderGauge(anchor="cog",vector=[0,0,-.2])'])
    if channels.get('tether_tension_n', 0) > 0:
        load = min(1, channels['tether_tension_n']/max(.001, channels.get('tether_limit_n', 100)))
        lines.append(f'tether=StressRipple(kind="tether",intensity={load})')
    if channels.get('cavitation_ratio', 0) > 0:
        lines.append('cavitation=ModalDeform(freq=12,rms=$ch.cavitation_ratio)')
    if act.get('rw_momentum_nms'):
        ratio = math.hypot(*act['rw_momentum_nms'])/max(.000001, channels.get('rw_limit_nms', .03))
        lines.extend([f'wall=EnvelopeShape(kind="sphere",ratio={ratio},wake=0)', 'momentum=CylinderGauge(vector=$act.rw_momentum_nms)'])
    if channels.get('stribeck_spike'):
        lines.append(f'friction=StressRipple(from={at(site("wheel|^rw_"))},to="body",intensity=$ch.stribeck_spike)')
    if channels.get('mtq_dipole_am2'):
        angle = 180*min(1, math.hypot(*channels['mtq_dipole_am2']))
        lines.append(f'mtq=PhaseArc(kind="torque",angle_deg={angle},limit_deg=180,wake=0)')
    wing = at(site('solar|wing'))
    if channels.get('plume_impingement'):
        lines.append(f'plume=RayBundle(from={at(site("thruster"))},to={wing},nis=$ch.plume_impingement,gate=.01)')
    if channels.get('eclipse_snap'):
        lines.append(f'snap=ModalDeform(anchor={wing},freq=3,rms=$ch.eclipse_snap)')
    for index, pose in enumerate(list(frame.get('detached_poses', {}).values())[:8]):
        lines.append(f'child{index}=GhostPose(style="detached",pose={json.dumps(pose["xyz_m"])})')
    loaded = [(key, pct) for key, pct in frame.get('joint_torque_pct', {}).items() if pct >= 70]
    for index, (key, pct) in enumerate(loaded[:16]):
        lines.append(f'joint{index}=PhaseArc(anchor={json.dumps("joint:"+key)},kind="torque",angle_deg={pct*3.6},limit_deg=360,wake=.7)')
    if (run.get('flip_audit') or {}).get('passed') is False:
        lines.append('flip=GhostPose(style="flip_warn")')
    if (run.get('drc_report') or run.get('drc') or {}).get('passed') is False:
        lines.append('balance=CometMarker(anchor="cog")')
    return '\n'.join(lines)


def compile_auto_director_scene(run, frame, catalog=None):
    source = run.get('spatial_scene_sui')
    rig = dict(run.get('rig') or {})
    if run.get('system'):
        rig['system'] = run['system']
    result = parse_spatial_ui(source or direct(run, frame, catalog or {}), rig, frame, catalog)
    if not source:
        result['author_kind'] = 'auto_director'
    return result


compileAutoDirectorScene = compile_auto_director_scene
