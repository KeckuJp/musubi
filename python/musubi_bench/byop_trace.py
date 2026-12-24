"""Offline simulation exchange. Evidence and approval are never delegated to a trace."""

import json
import math
from xml.etree import ElementTree as ET

from .catalog_loader import catalog, rotation_rows
from .domain_regime import get_domain_regime
from .fc_params import is_fc_kind, read_params, urdf
from .rig_reconstruct import ROTATION_ANGLES, board_rpy
from .rigid_body_6dof import analyze_control_allocation, battery_electrical_model, compute_inertia_tensor, pseudo_inverse
from .spatial import fields, frame, ident, label, normalize_rig, number, vector

GRAMMAR = ('musubi.spatial_ui/1: one name=Primitive(key=value) per line; valid_anchors, $ch.<name>, $vib.*, $act.*, $ekf.*. '
           'GhostPose CylinderGauge EnvelopeShape PhaseArc ModalDeform StressRipple RayBundle FrustumField SensorEyePip '
           'CometMarker RibbonTrack PokeHandle StrobeLens Scene([names]). Prose only in DrawerSection(kind="note",body="...").')
AXES = ('roll', 'pitch', 'yaw')


def build_physics_spec(rig, asset_catalog=None):
    definitions = asset_catalog or catalog()
    rig = normalize_rig({'rig_id':'unsaved', **rig}, asset_catalog=definitions)
    chassis = definitions['chassis_defs'][rig['chassis']]
    domain = chassis['domain']
    inertia = compute_inertia_tensor(rig, definitions)
    allocation = analyze_control_allocation(rig, definitions, inertia)
    matrix = allocation['effectiveness_matrix']
    battery = battery_electrical_model(rig, definitions, domain)
    anchors = ['body', 'cog', 'ground']
    actuators, sensors = [], []
    scale = rig['chassis_span_m']/chassis['default_span_m']
    for index, column in enumerate(zip(*matrix)):
        spin = momentum = None
        if domain == 'air':
            rotor = chassis['rotors'][index]
            position = [value*scale for value in rotor['pos_m']]
            spin = rotor['dir']
            axis = [0, 0, 1] if rotor['axis'] == 'z' else [1, 0, 0]
            thrust = abs(column[0]) if axis[2] else allocation['per_rotor_max_thrust_n']
            torque = [-spin*allocation['yaw_drag_coeff_m']*thrust*value for value in axis]
            anchors.append(f'rotor:{index}')
        else:
            position = allocation['actuator_positions'][index]
            if domain == 'space':
                torque = column
                momentum = allocation['wheel_max_momenta_nms'][index]
                force = [0.]*3
            elif len(column) == 4:
                force, torque = column[:3], [0., 0., column[3]]
            else:
                force = [column[0], 0., 0.]
                torque = [0., column[1] if len(column) == 3 else 0., column[-1]]
            thrust = math.hypot(*force)
            axis = [value/(thrust or 1) for value in force]
        limit = math.hypot(*torque)
        actuators.append(dict(pos_m=position, thrust_axis=axis, spin_dir=spin, max_thrust_n=thrust,
                              torque_axis=[value/(limit or 1) for value in torque], max_torque_nm=limit,
                              max_momentum_nms=momentum))
    for part in rig['parts']:
        key = part['part_id']
        anchors.append('part:'+key)
        spec = definitions['part_defs'][part['kind']]
        volume = spec.get('sensor_volume') or {}
        if volume or is_fc_kind(part['kind']) or spec['category'] in ('navigation', 'perception'):
            anchors.append('sensor:'+key)
            metrics = part['metrics']
            sensors.append(dict(part_id=key, mount_xyz_m=part['mount_xyz_m'], mount_rpy_deg=part['mount_rpy_deg'],
                                fov_deg=part['fov_deg'] or volume.get('default_fov_deg'),
                                range_m=part['range_m'] or volume.get('default_range_m'),
                                temporal_contract=dict(expected_rate_hz=metrics.get('rate_hz'),
                                                       max_latency_ms=metrics.get('latency_ms'),
                                                       max_skew_ms=metrics.get('clock_skew_ms'))))
    return dict(schema='musubi.physics_spec/1', rig_id=rig['rig_id'], chassis=rig['chassis'], domain=domain,
                mass_kg=inertia['mass_kg'], cog_xyz_m=inertia['cog_xyz_m'], inertia_kgm2=inertia['inertia_kg_m2'],
                actuators=actuators, allocation_matrix=matrix, sensors=sensors, valid_anchors=anchors,
                max_speed_mps=get_domain_regime(domain).environment['max_speed_mps'],
                battery=dict(nominal_v=battery['nominal_voltage_v'], capacity_wh=battery['capacity_wh'],
                             r_int_mohm=battery['internal_resistance_mohm']), spatial_ui_grammar_spec=GRAMMAR,
                model_assumptions=['Composite boxes; linearized mixer; space matrix covers wheels only.',
                                   'Mount metrics as timing targets; null means unspecified.'])


def audit_flip_on_takeoff(rig, fc_params=None, asset_catalog=None):
    definitions = asset_catalog or catalog()
    params = read_params(fc_params)[0] if isinstance(fc_params, str) else fc_params or {}
    code = params.get('SENS_BOARD_ROT', params.get('AHRS_ORIENTATION'))
    mount = next((part.get('mount_rpy_deg', [0]*3) for part in rig['parts']
                  if is_fc_kind(part['kind']) or part['kind'].startswith('imu')), [0]*3)
    if code is not None and number(code) not in ROTATION_ANGLES:
        raise ValueError('unsupported board rotation')
    rotation = rotation_rows(mount if code is None else board_rpy(code))
    inertia = compute_inertia_tensor(rig, definitions)
    allocation = analyze_control_allocation(rig, definitions, inertia)
    if allocation['domain'] == 'space' or (allocation['domain'] == 'air' and not allocation['lift_rotor_count']):
        return dict(passed=None, verdict='NOT_APPLICABLE', inverted_axes=[], flip_ghost_rpy_deg=None)
    nominal = catalog()
    if rig['chassis'] not in nominal['chassis_defs']:
        nominal = definitions
    reference = dict(definitions, chassis_defs=nominal['chassis_defs'])
    mixer = pseudo_inverse(analyze_control_allocation(rig, reference, inertia)['effectiveness_matrix'])
    matrix = allocation['effectiveness_matrix']
    controlled = (0, 1, 2) if allocation['domain'] == 'air' else (1, 2) if len(matrix) == 3 else (2,)
    actual = [[0.] * allocation['actuator_count'] for _ in range(3-len(controlled))] + matrix[-len(controlled):]
    if len(mixer) != len(actual[0]):
        raise ValueError('rotor count differs from reference mixer')
    bad, coupling = [], []
    for index, axis in enumerate(AXES):
        if index not in controlled:
            coupling.append(None)
            continue
        demand = [0.] * (len(matrix)-len(controlled)) + [rotation[axis_id][index] for axis_id in controlled]
        response = demand
        for transform in (mixer, actual, inertia['inertia_inv_kg_m2']):
            response = [sum(left*right for left,right in zip(row, response)) for row in transform]
        cosine = response[index]/(math.hypot(*response) or 1.)
        coupling.append(math.degrees(math.acos(max(-1., min(1., cosine)))))
        if coupling[-1] > 65:
            bad.append(axis)
    return dict(passed=not bad, verdict='NO_GO' if bad else 'PASS', inverted_axes=bad, coupling_deg=coupling,
                code='DRC_FLIP_POSITIVE_FEEDBACK' if bad else None,
                flip_ghost_rpy_deg=[135. if axis in bad else 0. for axis in AXES],
                model_assumptions=['Uncompensated board rotation; reference catalog motor order; no gain changes.'])


def sim_export(rig, definitions, params=None):
    spec = build_physics_spec(rig, definitions)
    triple = lambda values: ' '.join(map(str, values))
    tensor = spec['inertia_kgm2']
    root = ET.Element('mujoco', model=spec['rig_id'])
    if spec['domain'] == 'space':
        ET.SubElement(root, 'option', gravity='0 0 0')
    body = ET.SubElement(ET.SubElement(root, 'worldbody'), 'body', name='base_link')
    ET.SubElement(body, 'freejoint')
    ET.SubElement(body, 'inertial', mass=str(spec['mass_kg']), pos=triple(spec['cog_xyz_m']),
                  fullinertia=triple(tensor[row][col] for row,col in ((0,0),(1,1),(2,2),(0,1),(0,2),(1,2))))
    for index, actuator in enumerate(spec['actuators']):
        if actuator['pos_m'] is not None:
            ET.SubElement(body, 'site', name=f'actuator_{index}', pos=triple(actuator['pos_m']))
    return dict(schema='musubi.sim_export/1', physics_spec=spec, mjcf_xml=ET.tostring(root, encoding='unicode'),
                ros2_urdf=urdf(rig, definitions), flip_audit=audit_flip_on_takeoff(rig, params, definitions),
                spatial_ui_prompt=GRAMMAR+' FLU, metres, degrees, +Z up. Anchors: '+', '.join(spec['valid_anchors']))


def verify_props_off_mirror(rig, attitude_samples):
    faults, excited = set(), set()
    for sample in attitude_samples:
        reference = vector(sample['reference_rpy_deg'])
        measured = vector(sample['real_rpy_deg'])
        for axis, expected, actual in zip(AXES, reference, measured):
            delta = abs(math.remainder(actual-expected, 360))
            if 5 <= abs(expected) <= 85:
                excited.add(axis)
                if delta > 5 and abs(math.remainder(actual+expected, 360)) <= 5:
                    faults.add(axis+'_SIGN_INVERTED')
            if axis == 'yaw' and abs(delta-90) <= 5:
                faults.add('YAW_OFFSET_90')
            elif delta > 5:
                faults.add(axis+'_MISMATCH')
    return dict(rig_id=rig.get('rig_id'), egress_bytes=0, faults=sorted(faults),
                passed=False if faults else True if len(excited) == 3 else None)


def parse_trace(payload):
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = [json.loads(line) for line in payload.splitlines() if line.strip()]
            if payload and isinstance(payload[0], dict) and 'schema' in payload[0] and 't_s' not in payload[0]:
                header = payload[0]
                if 'frames' in header:
                    raise ValueError('duplicate trace frames')
                payload = dict(header, frames=payload[1:])
    if isinstance(payload, dict) and 't_s' in payload:
        row = payload.copy()
        payload = {'schema': row.pop('schema', 'musubi.sim_trace/1'), 'frames': [row]}
    if isinstance(payload, list):
        payload = {'frames':payload}
    if not isinstance(payload, dict) or payload.get('schema', 'musubi.sim_trace/1') != 'musubi.sim_trace/1':
        raise ValueError('invalid trace schema')
    fields(payload, ('schema','frames','sim_engine','closed_loop','temporal_delay_ms','maturity_tier','human_signoff',
                     'correlated_evidence','passed','warnings','mechanism_id','coordinate_frame'))
    if payload.get('coordinate_frame', 'FLU') != 'FLU':
        raise ValueError('convert trace to Studio FLU before presentation')
    rows = payload.get('frames')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 100000:
        raise ValueError('expected 1..100000 frames')
    return payload


def angles(values):
    return [number(value, -360., 360.) for value in vector(values)]


def series(values):
    if not isinstance(values, list) or not 1 <= len(values) <= 1024:
        raise ValueError('invalid numeric array')
    return [number(value) for value in values]


def actuator_state(raw, actuators):
    fields(raw, ('u_norm','sat_pct','ceiling_flags','yaw_scale','rw_momentum_nms','bus_v','bus_a','thrust_n','torque_nm','momentum_nms'))
    state = {}
    count = len(actuators)
    flags = raw.get('ceiling_flags', [False]*count)
    if not isinstance(flags,list) or len(flags) != count or not all(type(value) is bool for value in flags):
        raise ValueError('invalid actuator flags')
    flags = list(flags)
    exceeded = False
    for key in ('u_norm','thrust_n','torque_nm','momentum_nms'):
        if key not in raw:
            continue
        values = series(raw[key])
        if len(values) != count:
            raise ValueError('actuator count mismatch')
        for index, value in enumerate(values):
            limit = 1. if key == 'u_norm' else actuators[index]['max_'+key] or 0.
            values[index] = max(0. if key == 'u_norm' else -limit, min(limit, value))
            exceeded |= values[index] != value
            flags[index] |= values[index] != value or (limit > 0 and abs(value) == limit)
        state[key] = values
    if 'rw_momentum_nms' in raw:
        momentum = vector(raw['rw_momentum_nms'])
        for axis, value in enumerate(momentum):
            limits = [abs(item['torque_axis'][axis])*(item['max_momentum_nms'] or 0.) for item in actuators]
            limit = sum(limits)
            if abs(value) > limit:
                exceeded = True
                momentum[axis] = math.copysign(limit, value)
                flags = [flag or bound > 0 for flag,bound in zip(flags,limits)]
        state['rw_momentum_nms'] = momentum
    for key in ('bus_v','bus_a','yaw_scale'):
        if key in raw:
            state[key] = number(raw[key], 0, 1) if key == 'yaw_scale' else number(raw[key])
    state.update(ceiling_flags=flags, sat_pct=max(number(raw.get('sat_pct',0),0,100),100*sum(flags)/max(1,count)))
    return state, exceeded


def mechanism_channels(system, q=None, dq=None, ddq=None):
    from .mechanism_graph import evaluate_configuration_space_drc
    from .multibody_dynamics import compute_rnea_inverse_dynamics

    state = next(iter(system['configurations'].values())) if q is None else q
    dynamics = compute_rnea_inverse_dynamics(system, state, dq, ddq)
    sample = evaluate_configuration_space_drc(dict(system, configurations={'pose': state}))['samples'][0]
    channels = {key: sample[key] for key in ('harness_bend_ratio', 'regen_overvolt_pct') if sample[key] is not None}
    channels['com_xyz_m'] = dynamics['com_xyz_m']
    if dynamics['zmp_xy_m'] is not None:
        channels.update(zmp_xy_m=dynamics['zmp_xy_m'], support_polygon_xy_m=dynamics['support_polygon_xy_m'],
                        tipping_torque_nm=dynamics['tipping_torque_nm'])
    if dynamics['base_delta_omega_rad_s'] is not None:
        channels['base_delta_omega_rad_s'] = dynamics['base_delta_omega_rad_s']
    if sample['harness']:
        route = min(sample['harness'].values(), key=lambda item: item['bend_ratio'] if item['bend_ratio'] is not None else math.inf)
        channels['harness_xyz_m'] = route['points_m']
    return dict(channels=channels, joint_torque_pct=dynamics['joint_torque_pct'], joints_rad=state)


def optional_fields(row):
    result = {}
    for key in ('channels','joints_rad','joint_torque_pct','detached_poses'):
        if key not in row:
            continue
        if not isinstance(row[key],dict):
            raise ValueError('invalid '+key)
        result[key] = {}
        for name,value in row[key].items():
            if key == 'detached_poses':
                fields(value, ('xyz_m','rpy_deg'))
                value = dict(xyz_m=vector(value.get('xyz_m')), rpy_deg=angles(value.get('rpy_deg')))
            elif key == 'channels' and name in ('support_polygon_xy_m', 'harness_xyz_m'):
                polygon = name == 'support_polygon_xy_m'
                if not isinstance(value, list) or not (3 if polygon else 2) <= len(value) <= 64:
                    raise ValueError('invalid spatial path')
                value = [vector(vertex, 2 if polygon else 3) for vertex in value]
            elif key == 'channels' and name == 'max_reverse_force_n':
                value = number(value, 0, 1e9)
            elif key == 'channels' and name in ('reference_rpy_deg','angular_rate_rad_s','com_xyz_m','cob_xyz_m','tether_anchor_xyz_m',
                                               'recoil_impulse_ns','cog_jump_m','sun_xyz','mtq_dipole_am2',
                                               'tipping_torque_nm','base_delta_omega_rad_s'):
                value = vector(value)
            elif key == 'channels' and name in ('bus_a','floor_m','child_scale','rw_limit_nms','tether_tension_n',
                    'tether_limit_n','cavitation_ratio','occluded','stribeck_spike','plume_impingement','eclipse_snap',
                    'gnss_denied','range_m','sun_exclusion_deg','horizon_deg','seafloor_z_m'):
                value = number(value, -1e9, 1e9)
            elif key == 'channels' and name == 'zmp_xy_m':
                value = vector(value, 2)
            elif key == 'channels' and name == 'child_corners_m':
                value = series(value)
                if len(value) % 24:
                    raise ValueError('expected complete detached boxes')
            elif key == 'channels' and isinstance(value,list):
                value = series(value)
            else:
                value = number(value)
            if key in ('joints_rad','joint_torque_pct') and isinstance(name,str) and name.count('::') == 1:
                name = '::'.join(ident(part) for part in name.split('::'))
            else:
                name = label(name) if key == 'channels' else ident(name)
            result[key][name] = value
    for key in ('clock_skew_ms', 'sampling_window_ms', 'harness_bend_ratio', 'regen_overvolt_pct'):
        if key in row:
            if key in result.get('channels', {}):
                raise ValueError('duplicate channel')
            result.setdefault('channels', {})[key] = number(row[key])
        if key in result.get('channels', {}):
            number(result['channels'][key], -1e9 if key == 'clock_skew_ms' else 0, 1e9)
    if 'vib' in row:
        vib = fields(row['vib'], ('rms_mps2','dom_freq_hz','bands_mps2','phase_lag_deg','imu_clip_pct'))
        result['vib'] = {key:vector(value) if key == 'bands_mps2' else number(value) for key,value in vib.items()}
        number(vib.get('imu_clip_pct',0),0,100)
        for value in [vib.get('rms_mps2',0), vib.get('dom_freq_hz',0), *vib.get('bands_mps2',[])]:
            number(value, 0)
    if 'ekf' in row:
        ekf = fields(row['ekf'], ('belief_xyz_m','belief_rpy_deg','cov_xyz_m2','nis_max','rejected_sensors'))
        rejected = ekf.get('rejected_sensors',[])
        if not isinstance(rejected,list):
            raise ValueError('invalid rejected_sensors')
        result['ekf'] = dict(belief_xyz_m=vector(ekf.get('belief_xyz_m')), belief_rpy_deg=angles(ekf.get('belief_rpy_deg')),
                             cov_xyz_m2=[number(value,0) for value in vector(ekf.get('cov_xyz_m2'))],
                             nis_max=number(ekf.get('nis_max'),0), rejected_sensors=[label(value) for value in rejected])
    return result


def audit_sim_trace(rig, trace_payload, *, physics_spec=None, sim_engine='external_agent', correlated_evidence=False):
    payload = parse_trace(trace_payload)
    mechanism = {}
    if 'mechanism_id' in payload:
        from .mechanism_graph import reference_systems
        from .system_assembly import cross_morphology_archetypes
        key = ident(payload['mechanism_id'])
        system = reference_systems().get(key) or cross_morphology_archetypes().get(key)
        if not system:
            raise ValueError('unknown reference mechanism')
        mechanism['system'] = system
        joints = {item['joint_id'] for item in system['joints'] if item['type'] != 'fixed'}
    spec = physics_spec or build_physics_spec(rig)
    frames, warnings = [], []
    for row in payload['frames']:
        if not isinstance(row,dict):
            raise ValueError('expected frame object')
        fields(row, ('t_s','real_xyz_m','real_rpy_deg','ghost_xyz_m','ghost_rpy_deg','act','vib','ekf',
                     'channels','joints_rad','joint_torque_pct','detached_poses','impulse','closed_loop',
                     'temporal_delay_ms','human_signoff','maturity_tier','signal_state','uncertainty_m',
                     'guard_blocked','part_statuses','clock_skew_ms','sampling_window_ms','harness_bend_ratio','regen_overvolt_pct'))
        for source in (payload,row):
            if source.get('human_signoff') or str(source.get('maturity_tier','')).strip().upper().startswith('M5'):
                raise ValueError('simulation cannot grant approval')
            if 'temporal_delay_ms' in source:
                number(source['temporal_delay_ms'], 0)
            if any(type(source.get(key,False)) is not bool for key in ('impulse','closed_loop')):
                raise ValueError('invalid simulation claim')
        tick = number(row.get('t_s'),0)
        xyz = vector(row.get('real_xyz_m'))
        real = angles(row.get('real_rpy_deg',[0.]*3))
        pose = frame(tick, xyz, vector(row.get('ghost_xyz_m',xyz)), real_rpy_deg=real,
                     ghost_rpy_deg=angles(row.get('ghost_rpy_deg',real)), **optional_fields(row))
        if mechanism and set(pose.get('joints_rad', {})) != joints:
            raise ValueError('incomplete mechanism pose')
        if row.get('signal_state','ok') not in ('ok','degraded','silent'):
            raise ValueError('invalid signal state')
        pose.update(signal_state=row.get('signal_state','ok'), uncertainty_m=number(row.get('uncertainty_m',0),0))
        if frames:
            delta = tick-frames[-1]['t_s']
            if delta <= 0:
                raise ValueError('non-increasing simulation time')
            if math.dist(xyz,frames[-1]['real_xyz_m']) > 5*spec['max_speed_mps']*delta and row.get('impulse') is not True:
                warnings.append(dict(code='KINEMATIC_DISCONTINUITY',t_s=tick))
        if 'act' in row:
            pose['act'], exceeded = actuator_state(row['act'],spec['actuators'])
            limits = [item['max_momentum_nms'] for item in spec['actuators'] if item['max_momentum_nms']]
            if limits and 'rw_momentum_nms' in pose['act']:
                pose.setdefault('channels', {}).setdefault('rw_limit_nms', min(limits))
            if exceeded:
                warnings.append(dict(code='ACTUATOR_CEILING_EXCEEDED',t_s=tick))
        if row.get('closed_loop',payload.get('closed_loop')) and row.get('temporal_delay_ms',payload.get('temporal_delay_ms')) == 0:
            if not any(item['code']=='IDEAL_ZERO_LATENCY_WARN' for item in warnings):
                warnings.append(dict(code='IDEAL_ZERO_LATENCY_WARN',t_s=tick))
        frames.append(pose)
    from .shadow_twin import attach_stopping_cones
    attach_stopping_cones(frames, rig, spec)
    return dict(schema='musubi.sim_trace/1', frames=frames, warnings=warnings, passed=not warnings,
                sim_engine=label(sim_engine), human_signoff=False,
                maturity_tier='M4_CORRELATED' if correlated_evidence is True else 'M3_AGENT_SIM', **mechanism)
