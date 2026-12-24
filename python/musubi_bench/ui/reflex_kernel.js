const rad = Math.PI / 180;
const zero = () => [0, 0, 0];
const clampUnit = value => Math.max(0, Math.min(1, value));
const dot = (left, right) => left.reduce((sum, value, index) => sum + value * right[index], 0);
const product = (matrix, values) => matrix.map(row => dot(row, values));
const cross = ([ax,ay,az], [bx,by,bz]) => [ay*bz-az*by, az*bx-ax*bz, ax*by-ay*bx];
const transpose = matrix => matrix[0].map((_, index) => matrix.map(row => row[index]));

function rotation([roll, pitch, yaw]) {
  const values = [roll*rad, -pitch*rad, yaw*rad];
  const [cr,cp,cy] = values.map(Math.cos), [sr,sp,sy] = values.map(Math.sin);
  return [[cy*cp,cy*sp*sr-sy*cr,cy*sp*cr+sy*sr], [sy*cp,sy*sp*sr+cy*cr,sy*sp*cr-cy*sr], [-sp,cp*sr,cp*cr]];
}

function inverse(matrix) {
  const size = matrix.length;
  const rows = matrix.map((row, index) => [...row, ...row.map((_, col) => +(index === col))]);
  for (let col = 0; col < size; col++) {
    let pivot = col;
    for (let row = col+1; row < size; row++) if (Math.abs(rows[row][col]) > Math.abs(rows[pivot][col])) pivot = row;
    [rows[col], rows[pivot]] = [rows[pivot], rows[col]];
    const divisor = rows[col][col];
    if (Math.abs(divisor) < 1e-14) return null;
    rows[col] = rows[col].map(value => value/divisor);
    for (let row = 0; row < size; row++) {
      if (row !== col) rows[row] = rows[row].map((value, index) => value-rows[row][col]*rows[col][index]);
    }
  }
  return rows.map(row => row.slice(size));
}

function boardAngles(rig, code) {
  if (code == null) return rig.parts.find(part => /^(flight_controller|fc_|imu|rov_navigator)/.test(part.kind))?.mount_rpy_deg || zero();
  if (!Number.isInteger(code) || code < 0) throw Error('Invalid rotation');
  if (code < 24) return [code < 8 ? 0 : code < 16 ? 180 : code < 20 ? 90 : 270, 0, -(code % (code < 16 ? 8 : 4))*45];
  const other = [[0,90,0],[0,270,0],[0,180,90],[0,180,270],[90,90,0],[180,90,0],[270,90,0],[90,180,0],
    [270,180,0],[90,270,0],[180,270,0],[270,270,0],[90,180,90],[90,0,270],null,[0,315,0],[90,315,0]];
  if (!other[code-24]) throw Error('Unsupported board rotation');
  const [roll,pitch,yaw] = other[code-24];
  return [roll,pitch,-yaw];
}

export function auditFlipOnTakeoffJs(rig, fcBoardRot, model = null) {
  if (model && (model.domain === 'space' || (model.domain === 'air' && !model.liftCount))) return {passed:null, verdict:'NOT_APPLICABLE', inverted_axes:[], flip_ghost_rpy_deg:null};
  const axes = ['roll','pitch','yaw'];
  const coupling_deg = transpose(rotation(boardAngles(rig, fcBoardRot))).map((column, index) => {
    const count = model?.controlled ?? 3;
    if (index < 3-count) return null;
    let response = column;
    if (model) {
      const demand = [...Array(model.allocation_matrix.length-count).fill(0),...column.slice(-count)];
      const torque = model.mixer ? product(model.allocation_matrix.slice(-count),product(model.mixer,demand)) : Array(count).fill(0);
      response = product(model.inv,[...Array(3-count).fill(0),...torque]);
    }
    return Math.acos(Math.max(-1, Math.min(1, response[index]/(Math.hypot(...response) || 1))))/rad;
  });
  const inverted_axes = axes.filter((_, index) => coupling_deg[index] > 65);
  const passed = !inverted_axes.length;
  return {passed, verdict:passed ? 'PASS' : 'NO_GO', code:passed ? null : 'DRC_FLIP_POSITIVE_FEEDBACK', inverted_axes, coupling_deg,
    flip_ghost_rpy_deg:axes.map(axis => inverted_axes.includes(axis) ? 135 : 0)};
}

function supportedActuators(rig,catalog,chassis,scale,mass,cog) {
  const result = [];
  const add = (pos_m,force,torque,column,max_momentum_nms=null) => {
    const max_thrust_n = Math.hypot(...force), max_torque_nm = Math.hypot(...torque);
    result.push({pos_m,arm:pos_m?.map((value,index)=>value-cog[index]) ?? null,spin_dir:null,
      thrust_axis:force.map(value=>value/(max_thrust_n || 1)),torque_axis:torque.map(value=>value/(max_torque_nm || 1)),
      max_thrust_n,max_torque_nm,max_momentum_nms,column});
  };
  if (chassis.domain === 'space') {
    for (const part of rig.parts) {
      if (!/reaction_wheel|^rw_|^wheel_momentum/.test(part.kind) || ['error','silent'].includes(part.status) || part.enabled === false) continue;
      const spec = catalog.part_defs[part.kind], axes = part.axes ?? spec.axes;
      const tag = axes ?? `${part.kind} ${part.part_id} ${spec.label} ${spec.description}`;
      const count = Number(String(tag).match(/([123])[-_ ]?axis|^([123])$/)?.[0][0] || (/triad|three.axis/i.test(tag) ? 3 : 1));
      const mount = rotation(part.mount_rpy_deg || zero());
      const start = count === 1 && !(part.mount_rpy_deg || []).some(Boolean) ? Math.max(0,'xyz'.indexOf(`${part.part_id} ${part.kind}`.match(/[-_]([yz])(?: |$)/)?.[1])) : 0;
      const basis = Array.isArray(axes) ? axes.map(axis=>product(mount,axis.map(value=>value/Math.hypot(...axis)))) : transpose(mount).slice(start,start+count);
      for (const axis of basis) {
        const torque = axis.map(value=>value*(part.max_torque_nm ?? spec.max_torque_nm ?? .002));
        add(part.mount_xyz_m,zero(),torque,torque,part.max_momentum_nms ?? spec.max_momentum_nms ?? .03);
      }
    }
  } else if (chassis.domain === 'subsurface') {
    if (/torpedo|auv/.test(rig.chassis)) {
      const moment = .35*35*Math.max(.25,.4*chassis.default_span_m*scale);
      add(null,[35,0,0],zero(),[35,0,0]);
      add(null,zero(),[0,moment,0],[0,moment,0]);
      add(null,zero(),[0,0,moment],[0,0,moment]);
    } else {
      for (const [along,side,up,sign] of [[-.16,-.178,-.025,1],[.16,-.178,-.025,-1],[-.16,.178,-.025,-1],[.16,.178,-.025,1],[-.18,0,.014,0],[.18,0,.014,0]]) {
        const pos = [along*scale,side*scale,up*scale];
        const force = sign ? [22*Math.cos(35*rad),sign*22*Math.sin(35*rad),0] : [0,0,22];
        const yaw = cross(pos.map((value,index)=>value-cog[index]),force)[2];
        add(pos,force,[0,0,yaw],[...force,yaw]);
      }
    }
  } else {
    const half = Math.max(.08,(chassis.bounds_m[1][1]-chassis.bounds_m[0][1])*scale/2);
    const force = mass*(chassis.domain === 'ground' ? 1.5 : .7);
    for (const side of [-half,half]) {
      const yaw = (cog[1]-side)*force;
      add([0,side,0],[force,0,0],[0,0,yaw],[force,yaw]);
    }
  }
  return result;
}

export function buildReflexModel(rig, catalog) {
  const chassis = catalog.chassis_defs[rig.chassis];
  const scale = (rig.chassis_span_m || chassis.default_span_m)/chassis.default_span_m;
  const [low, high] = chassis.bounds_m;
  const bodies = [[chassis.empty_mass_g/1000, low.map((value,index) => (value+high[index])*scale/2),
    low.map((value,index) => (high[index]-value)*scale/2), rotation(zero())]];
  for (const part of rig.parts) {
    const spec = catalog.part_defs[part.kind];
    bodies.push([(part.mass_g ?? spec.mass_g)/1000, part.mount_xyz_m, part.half_extents_m || spec.half_extents_m, rotation(part.mount_rpy_deg || zero())]);
  }
  const mass = bodies.reduce((sum, body) => sum+body[0], 0);
  if (!(mass > 0)) throw Error('Positive mass required');
  const cog = zero().map((_,axis) => bodies.reduce((sum,[weight,pos]) => sum+weight*pos[axis],0)/mass);
  const tensor = [zero(),zero(),zero()];
  for (const [weight,pos,half,axes] of bodies) {
    const arm = pos.map((value,index) => value-cog[index]);
    const diag = half.map(value => weight/3*(dot(half,half)-value*value));
    tensor.forEach((row, first) => row.forEach((_, second) => {
      row[second] += dot(axes[first].map((value,index) => value*diag[index]), axes[second]) +
        weight*((first === second ? dot(arm,arm) : 0)-arm[first]*arm[second]);
    }));
  }
  const rotors = chassis.rotors || [], liftCount = rotors.filter(item => item.axis === 'z').length;
  const thrust = (chassis.max_thrust_g || 0)*9.80665/1000/(liftCount || rotors.length || 1);
  const actuators = chassis.domain !== 'air' ? supportedActuators(rig,catalog,chassis,scale,mass,cog) : rotors.map(item => {
    const pos_m = item.pos_m.map(value => value*scale), arm = pos_m.map((value,index) => value-cog[index]);
    const thrust_axis = item.axis === 'z' ? [0,0,1] : [1,0,0];
    const torque_axis = thrust_axis.map(value => -item.dir*value);
    const torque = cross(arm,thrust_axis).map((value,index) => thrust*(value+.025*torque_axis[index]));
    return {pos_m, arm, thrust_axis, torque_axis, spin_dir:item.dir, max_thrust_n:thrust, max_torque_nm:.025*thrust,
      max_momentum_nms:null, column:[thrust_axis[2]*thrust,...torque]};
  });
  const matrix = actuators.length ? transpose(actuators.map(item => item.column)) : Array.from({length:chassis.domain === 'space' ? 3 : 4},()=>[]);
  const reference = matrix.map(row=>row.slice());
  const spins = {quadrotor:[1,-1,-1,1],fpv_quad_5in:[1,-1,-1,1],cinewhoop_ducted:[1,-1,-1,1],tailsitter_vtol:[1,-1,-1,1],
    coaxial_x8:[1,-1,-1,1,-1,1,1,-1],hexacopter:[1,-1,-1,1,1,-1],octocopter_heavy:[1,-1,1,-1,1,-1,1,-1],vtol:[1,1,-1,-1,1]}[rig.chassis];
  if (spins) rotors.forEach((item,index)=>{ reference[item.axis === 'z' ? 3 : 1][index] += .025*thrust*(item.dir-spins[index]); });
  const gram = inverse(reference.map(row => product(reference,row)));
  const mixer = gram && transpose(reference).map(row => product(gram,row));
  const controlled = ['air','space'].includes(chassis.domain) ? 3 : matrix.length === 3 ? 2 : 1;
  const model = {schema:'musubi.physics_spec/1', rig_id:rig.rig_id, chassis:rig.chassis, domain:chassis.domain,
    mass_kg:mass, cog_xyz_m:cog, inertia_kgm2:tensor, inv:inverse(tensor), actuators, allocation_matrix:matrix, mixer, liftCount, controlled,
    max_speed_mps:chassis.domain === 'space' ? 8500 : 60,
    model_assumptions:['Rigid boxes; linearized small-angle hover; non-lifting bodies use a damped bench support.',
      'Preview: point-load ZMP without mixed acceleration terms; impulse in N m s; 10 A per full command, EMI 5 mm/A; tether applied at stern.']};
  model.flip_audit = auditFlipOnTakeoffJs(rig, null, model);
  return model;
}

const difference=(left,right)=>left.map((value,index)=>value-right[index]);
const accumulate=(dest,source,factor=1)=>source.forEach((value,index)=>dest[index]+=factor*value);

export function articulatedReaction(pose,previous={},dt=1/60,payload=0,link) {
  const bodies=pose.bodies.slice(), tip=bodies.find(body=>body.id===link)??bodies.find(body=>/payload|gripper/.test(body.id))??bodies.at(-1);
  if(payload>0) bodies.push({...tip,mass:payload,tensor:[zero(),zero(),zero()]});
  const mass=pose.mass_kg+payload, center=zero(), momentum=zero(), locked=[zero(),zero(),zero()];
  for(const body of bodies) accumulate(center,body.center,body.mass/mass);
  const rates={}, effort={}, usage={}, torque=zero(), channels={com_xyz_m:center};
  const polygon=pose.support_polygon_xy_m, force=zero(), moment=zero();
  const gravity=zero();
  for(const field of pose.system.environment_fields??[]) if(field.gravity_m_s2) accumulate(gravity,field.gravity_m_s2);
  let energy=0;
  for(const {mass:weight,center:pos,path,tensor} of bodies) {
    const arm=difference(pos,center), velocity=zero(), spin=zero(), accel=gravity.map(value=>-value);
    for(const joint of path) {
      const {axis,origin,joint_id:key}=joint, linear=joint.type==='prismatic';
      const jac=linear?axis:cross(axis,difference(pos,origin));
      const brake=pose.system.braking_velocities?.[key]??0;
      energy+=.5*brake**2*(weight*dot(jac,jac)+(linear?0:dot(axis,product(tensor,axis))));
      const speed=rates[key]=(pose.q[key]-(previous.q?.[key]??pose.q[key]))/dt;
      accumulate(velocity,jac,speed);
      accumulate(accel,jac,(speed-(previous.rates?.[key]??0))/dt);
      if(!linear) { accumulate(spin,axis,speed); accumulate(accel,cross(axis,jac),speed*speed); }
    }
    for(const joint of path) {
      const {axis,origin,joint_id:key}=joint, linear=joint.type==='prismatic';
      const limit=linear?joint.max_effort_n:joint.max_effort_nm;
      effort[key]=(effort[key]??0)+weight*dot(accel,linear?axis:cross(axis,difference(pos,origin)));
      if(limit>0) usage[key]=100*Math.abs(effort[key])/limit;
    }
    accumulate(force,accel,weight); accumulate(moment,cross(pos,accel),weight);
    accumulate(momentum,cross(arm,velocity),weight); accumulate(momentum,product(tensor,spin));
    locked.forEach((row,index)=>row.forEach((_,col)=>row[col]+=tensor[index][col]+weight*((index===col?dot(arm,arm):0)-arm[index]*arm[col])));
  }
  if(polygon.length && force[2]>0) {
    const zmp=channels.zmp_xy_m=[(pose.floor_m*force[0]-moment[1])/force[2],(pose.floor_m*force[1]+moment[0])/force[2]];
    channels.support_polygon_xy_m=polygon;
    channels.floor_m=pose.floor_m;
    polygon.forEach((start,index)=>{
      const edge=difference(polygon[(index+1)%polygon.length],start), offset=difference(zmp,start);
      const outside=offset[0]*edge[1]-offset[1]*edge[0];
      if(outside>0) accumulate(torque,[...edge,0],force[2]*outside/dot(edge,edge));
    });
    channels.tipping_torque_nm=torque;
  }
  const bus=pose.system.dc_bus;
  if(bus?.capacitance_f>0 && bus.max_v>0) channels.regen_overvolt_pct=100*Math.max(0,Math.sqrt(bus.nominal_v**2+2*Math.max(0,energy-(bus.brake_j??0))/bus.capacitance_f)/bus.max_v-1);
  const inv=inverse(locked);
  const omega=!polygon.length&&inv?product(inv,momentum).map(value=>-value):zero();
  for(const route of pose.routes) {
    const points=route.points;
    for(let index=1;index<points.length-1;index++) {
      const left=difference(points[index],points[index-1]), right=difference(points[index+1],points[index]);
      const len=Math.hypot(...left), next=Math.hypot(...right);
      const angle=Math.acos(Math.max(-1,Math.min(1,dot(left,right)/(len*next))));
      const ratio=Math.min(len,next)/(2*Math.tan(angle/2)*route.min_bend_radius_m);
      if(ratio<(channels.harness_bend_ratio??Infinity)) Object.assign(channels,{harness_bend_ratio:ratio,harness_xyz_m:points});
    }
  }
  return {q:pose.q,rates,omega,torque,channels,usage,locked};
}

export function stepReflex(model, state = {}, dt = 1/60, disturbance = {}) {
  if (!(dt > 0 && dt <= 1)) throw Error('Invalid reflex interval');
  const steps = Math.ceil(dt*240), step = dt/steps;
  const position = [...(state.real_xyz_m || [0,0,.5])], velocity = [...(state.velocity || zero())];
  const angles = (state.real_rpy_deg || zero()).map(value => value*rad), rates = [...(state.rates || zero())];
  angles[1] *= -1;
  const {mass_kg:mass, mixer} = model;
  const external = [...(disturbance.force_n || (Array.isArray(disturbance) ? disturbance : zero()))];
  const moment = [...(disturbance.torque_nm || zero())];
  const reaction=disturbance.pose && articulatedReaction(disturbance.pose,state.reaction,dt,disturbance.tip_payload_kg??0,disturbance.tip_link);
  const tensor=reaction?.locked??model.inertia_kgm2, inv=reaction?inverse(tensor):model.inv;
  if(!inv) throw Error('Singular base inertia');
  const channels={...reaction?.channels,...disturbance.channels};
  if(reaction) {
    accumulate(moment,reaction.torque);
    accumulate(rates,difference(reaction.omega,state.reaction?.omega??zero()));
  }
  if(disturbance.wind_xyz_mps) accumulate(external,channels.wind=disturbance.wind_xyz_mps,mass*.4);
  if(disturbance.impulse_nm) accumulate(rates,product(inv,disturbance.impulse_nm));
  if(disturbance.gnss_denied) channels.gnss_denied=1;
  const efficiency=1-clampUnit(channels.cavitation_ratio??0);
  if(channels.tether_tension_n && channels.tether_anchor_xyz_m) {
    const delta=difference(channels.tether_anchor_xyz_m,position);
    const pull=delta.map(value=>value*channels.tether_tension_n/Math.max(.001,Math.hypot(...delta)));
    accumulate(external,pull); accumulate(moment,cross([-.2,0,0],pull));
  }
  const wheels=model.actuators.filter(item=>item.max_momentum_nms);
  const momentum=[...(state.act?.rw_momentum_nms??zero())];
  if(wheels.length) channels.rw_limit_nms=Math.min(...wheels.map(item=>item.max_momentum_nms));
  let time = state.t_s || 0, wave = state.wave || 0, square = 0, clipped = 0, levels = [];
  const frequency = 72, lag = .004;
  for (let index = 0; index < steps; index++) {
    time += step;
    const target = reaction&&!channels.support_polygon_xy_m?zero():product(tensor, angles.map((angle,axis) => -36*angle-9*rates[axis]));
    const vertical = 16*(.5-position[2])-6*velocity[2]+.25*Math.sin(6*time);
    const demand = [...Array(model.allocation_matrix.length-model.controlled).fill(0),...target.slice(-model.controlled)];
    const supported = !model.liftCount;
    if (!supported) demand[0] = mass*(9.80665+vertical);
    const commands = mixer ? product(mixer,demand).map(value=>supported ? Math.max(-1,Math.min(1,value)) : clampUnit(value)) : model.actuators.map(() => 0);
    commands.forEach((value,slot)=>{
      const mask=disturbance.actuator_fault_mask;
      commands[slot]=(Array.isArray(mask)?mask[slot]:mask&(1<<slot))?0:value*efficiency;
    });
    levels = commands.map(Math.abs);
    const output = product(model.allocation_matrix,commands);
    if(wheels.length) output.forEach((value,axis)=>{
      const limit=channels.rw_limit_nms, old=momentum[axis];
      const next=Math.max(-limit,Math.min(limit,old-step*value));
      if(old*next<0) channels.stribeck_spike=1;
      output[axis]=(old-next)/step;
      momentum[axis]=next;
    });
    const lift = supported ? 0 : output[0];
    const torque = [...target.slice(0,3-model.controlled),...output.slice(-model.controlled)];
    if(channels.cob_xyz_m) {
      const lever=difference(channels.cob_xyz_m,channels.com_xyz_m??model.cog_xyz_m);
      accumulate(torque,cross(lever,[-angles[1],angles[0],1]),mass*9.80665);
    }
    const gyro = cross(rates,product(tensor,rates));
    const alpha = product(inv,torque.map((value,axis) => value+moment[axis]-gyro[axis]));
    const accel = supported ? [0,0,-2*velocity[2]] : [angles[1]*lift/mass, -angles[0]*lift/mass, lift/mass-9.80665];
    for (let axis = 0; axis < 3; axis++) {
      rates[axis] += step*alpha[axis];
      angles[axis] += step*rates[axis];
      velocity[axis] += step*(accel[axis]+external[axis]/mass-(axis < 2 ? 2*velocity[axis] : 0));
      position[axis] += step*velocity[axis];
    }
    wave += (1-Math.exp(-step/lag))*((disturbance.vibration ?? Math.max(0,...levels))*Math.sin(2*Math.PI*frequency*time)-wave);
    square += wave*wave;
    if (Math.abs(wave) > 16*9.80665) clipped++;
  }
  const rms = Math.sqrt(square/steps), flags = levels.map(value => value >= 1);
  const flip_warn = model.flip_audit.passed === false;
  angles[1] *= -1;
  channels.angular_rate_rad_s=rates;
  let rise=0;
  if(channels.support_polygon_xy_m && channels.floor_m!=null) {
    const floor=channels.floor_m, up=rotation(angles.map(value=>value/rad))[2];
    rise=floor-Math.min(...channels.support_polygon_xy_m.map(point=>dot(up,[...point,floor])));
  }
  position[2]+=rise-(state.rise??0);
  return {t_s:time, real_xyz_m:position, real_rpy_deg:angles.map(value => value/rad), velocity, rates, wave, u_norm:levels,
    channels,reaction,rise,joint_torque_pct:reaction?.usage,
    ghost_xyz_m:[0,0,.5], ghost_rpy_deg:flip_warn ? model.flip_audit.flip_ghost_rpy_deg : zero(), flip_warn,
    act:{u_norm:levels,bus_a:10*levels.reduce((sum,value)=>sum+value,0),...(wheels.length?{rw_momentum_nms:momentum}:{}), ceiling_flags:flags, sat_pct:100*flags.filter(Boolean).length/(levels.length || 1), yaw_scale:1},
    vib:{rms_mps2:rms,dom_freq_hz:rms ? frequency : 0,bands_mps2:[0,rms,0],phase_lag_deg:Math.atan(2*Math.PI*frequency*lag)/rad,imu_clip_pct:100*clipped/steps},
    part_statuses:{},signal_state:disturbance.gnss_denied?'degraded':'ok',guard_blocked:false,uncertainty_m:disturbance.gnss_denied?(state.uncertainty_m??0)+dt:0};
}

export function synthesizeReflexFrames(rig, catalog, opts = {}) {
  const model = buildReflexModel(rig,catalog);
  let state = {t_s:-1/60};
  return Array.from({length:60}, (_, index) => {
    state = stepReflex(model,state,1/60,index >= 8 && index < 14 ? opts.disturbance || {force_n:[.6,0,0],torque_nm:[.04,.02,.005]} : {});
    return state;
  });
}
