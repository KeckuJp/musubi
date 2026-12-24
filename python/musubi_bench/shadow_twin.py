"""Local one-step residuals, not an identification of a fault or wind measurement."""

import math

from .byop_trace import build_physics_spec
from .catalog_loader import rotation_rows
from .domain_regime import get_domain_regime
from .rigid_body_6dof import _cross3, _inv3, _mat3_vec
from .spatial import number, vector


def difference(end, start, seconds=1):
    return [(right-left)/seconds for right, left in zip(end, start, strict=True)]


def stopping_cone(position, velocity, mass_kg, reverse_force_n, cage):
    speed = math.hypot(*vector(velocity))
    if not speed or not reverse_force_n:
        return None
    length = speed**2 * number(mass_kg, 1e-12)/(2*number(reverse_force_n, 1e-12))
    if not length or not math.isfinite(length):
        raise ValueError('unrepresentable stopping distance')
    radius = length * math.tan(math.radians(10))
    axis = [value/speed for value in velocity]
    ratio, contact = 0., None
    if cage.get('enabled'):
        for index, key in enumerate('xyz'):
            for sign, wall in zip((-1, 1), cage['bounds_m'][key]):
                gap = sign*(wall-position[index])
                normal = [sign*int(slot == index) for slot in range(3)]
                lateral = difference(normal, [sign*axis[index]*value for value in axis])
                scale = radius/(math.hypot(*lateral) or 1)
                reach = [length*along+scale*side for along, side in zip(axis, lateral)]
                extent = sign*reach[index]
                if gap > 0 and extent/gap > ratio:
                    ratio = extent/gap
                    contact = [base+delta/ratio for base, delta in zip(position, reach)] if ratio >= 1 else None
    return dict(stopping_cone_length_m=length, stopping_cone_radius_m=radius, axis=axis,
                ratio=ratio, contact_xyz_m=contact, reverse_force_n=reverse_force_n)


def attach_stopping_cones(frames, rig, spec):
    mass = spec['mass_kg']
    gravity = get_domain_regime(spec['domain']).environment['gravity_mps2']
    lift = sum(item['max_thrust_n']*item['thrust_axis'][2] for item in spec['actuators'])
    weight = mass*gravity
    tilt = math.radians(min(90, rig['safety_cage']['max_tilt_deg']))
    for previous, pose in zip(frames, frames[1:]):
        delta = pose['t_s']-previous['t_s']
        if delta <= 0 or 'silent' in (previous.get('signal_state'), pose.get('signal_state')):
            continue
        velocity = difference(pose['real_xyz_m'], previous['real_xyz_m'], delta)
        force = pose.get('channels', {}).get('max_reverse_force_n')
        if force is None and spec['domain'] == 'air' and lift > weight and math.hypot(*velocity):
            vertical = velocity[2]/math.hypot(*velocity)
            horizontal = math.hypot(*velocity[:2])/math.hypot(*velocity)
            force = weight*vertical+math.sqrt(max(0, lift**2-(weight*horizontal)**2))
            angle_limit = horizontal*math.cos(tilt)+vertical*math.sin(tilt)
            if angle_limit > 0:
                force = min(force, weight*math.sin(tilt)/angle_limit)
        cone = stopping_cone(pose['real_xyz_m'], velocity, mass, force, rig['safety_cage'])
        if cone:
            pose['stopping'] = cone


def advisory_notch_proposal(frames):
    peak = max((pose['vib'] for pose in frames if pose.get('vib', {}).get('dom_freq_hz', 0) > 0),
               key=lambda vib: vib.get('rms_mps2', 0), default=None)
    if not peak:
        return None
    frequency = peak['dom_freq_hz']
    crossover = min(20., frequency/2)
    return dict(requires_explicit_human_approval=True, INS_HNTCH_FREQ=frequency, IMU_GYRO_DNF_FREQ=frequency,
                phase_lag_penalty_deg=math.degrees(math.atan2(frequency*crossover/5, frequency**2-crossover**2)),
                model_assumptions=['Analog notch Q=5; illustrative crossover, not measured loop phase.'],
                crossover_hz=crossover)


def angular_rate(end, start, seconds):
    return [math.radians(math.remainder(delta, 360))*sign/seconds for delta, sign in
            zip(difference(end['real_rpy_deg'], start['real_rpy_deg']), (1, -1, 1))]


def shadow_twin(log_run, rig, asset_catalog=None, *, physics_spec=None):
    spec = physics_spec or build_physics_spec(rig, asset_catalog)
    if log_run.get('rig', {}).get('rig_id', spec['rig_id']) != spec['rig_id']:
        raise ValueError('log and shadow rig differ')
    frames = log_run['frames']
    mass, tensor, cog = spec['mass_kg'], spec['inertia_kgm2'], spec['cog_xyz_m']
    inverse = _inv3(tensor)
    gravity = get_domain_regime(spec['domain']).environment['gravity_mps2']
    residuals = []
    for first, middle, end in zip(frames, frames[1:], frames[2:]):
        prev, step = middle['t_s']-first['t_s'], end['t_s']-middle['t_s']
        if min(prev, step) <= 0 or any(row.get('signal_state') == 'silent' for row in (first, middle, end)):
            continue
        velocity = difference(middle['real_xyz_m'], first['real_xyz_m'], prev)
        omega = angular_rate(middle, first, prev)
        force, torque = [0.]*3, [0.]*3
        act = middle.get('act', {})
        commands = act.get('u_norm')
        deficits = []
        if commands is not None:
            for index, (command, motor) in enumerate(zip(commands, spec['actuators'], strict=True)):
                expected = number(command, 0, 1)*motor['max_thrust_n']
                push = [expected*value for value in motor['thrust_axis']]
                moment = _cross3(difference(motor['pos_m'] or cog, cog), push)
                for axis in range(3):
                    force[axis] += push[axis]
                    torque[axis] += moment[axis]+command*motor['max_torque_nm']*motor['torque_axis'][axis]
                if expected > 0 and 'thrust_n' in act and motor['spin_dir'] is not None:
                    deficits.append((100*(1-number(act['thrust_n'][index], 0)/expected), index))
        accel = _mat3_vec(rotation_rows(middle['real_rpy_deg']), force)
        if commands is not None and spec['domain'] == 'air':
            accel[2] -= mass*gravity
        gyroscopic = _cross3(omega, _mat3_vec(tensor, omega))
        alpha = _mat3_vec(inverse, difference(torque, gyroscopic))
        interval = (prev+step)/2
        xyz = [base+step*(speed+interval*load/mass) for base, speed, load in zip(middle['real_xyz_m'], velocity, accel)]
        rpy = [base+sign*math.degrees(step*(rate+interval*change)) for base, sign, rate, change in
               zip(middle['real_rpy_deg'], (1,-1,1), omega, alpha)]
        shift = None
        if math.hypot(*force) > 1e-6:
            observed = difference(angular_rate(end, middle, step), omega, interval)
            error = _mat3_vec(tensor, difference(observed, alpha))
            shift = [value/math.hypot(*force)**2 for value in _cross3(error, force)]
        deficit, rotor = max(deficits, default=(0, None))
        residuals.append(dict(t_s=end['t_s'], xyz_m=xyz, rpy_deg=rpy,
                              inferred_wind_or_current_mps=difference(end['real_xyz_m'], xyz, step),
                              thrust_deficit_rotor_idx=rotor if deficit > 0 else None,
                              deficit_pct=max(0, deficit) if deficits else None, inferred_cog_shift_xyz_m=shift,
                              shifted_cog_m=[base+delta for base, delta in zip(cog, shift)] if shift else None))
    return dict(residuals=residuals, model_assumptions=[
        'Local small-angle Newton-Euler; linear commands, air gravity, otherwise balanced support; no drag.',
        'Absent commands: inertial coast. Velocity error is a disturbance proxy, not measured flow.',
        'Deficits require paired thrust; minimum-norm transverse CoG estimate assumes no other torque.',
        'Stopping assumes constant deceleration, 10 degree spread and supplied reverse force or air cage tilt.'])
