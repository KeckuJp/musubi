export function stoppingCone(frame,velocity,model,cage) {
  const speed=Math.hypot(...velocity), mass=model.mass_kg;
  if(!speed || !Number.isFinite(speed) || !cage) return null;
  const axis=velocity.map(value=>value/speed);
  let force=frame.channels?.max_reverse_force_n;
  if(force==null && model.domain==='air') {
    const lift=model.actuators.reduce((sum,motor)=>sum+motor.max_thrust_n*motor.thrust_axis[2],0);
    const weight=mass*9.80665, tilt=Math.min(90,cage.max_tilt_deg)*Math.PI/180;
    if(lift>weight) {
      const horizontal=Math.hypot(axis[0],axis[1]);
      force=weight*axis[2]+Math.sqrt(Math.max(0,lift**2-(weight*horizontal)**2));
      const limit=horizontal*Math.cos(tilt)+axis[2]*Math.sin(tilt);
      if(limit>0) force=Math.min(force,weight*Math.sin(tilt)/limit);
    }
  }
  if(!(force>0)) return null;
  const length=speed**2*mass/(2*force), radius=length*Math.tan(Math.PI/18);
  let ratio=0, contact=null;
  if(cage.enabled) axis.forEach((component,index)=>{
    cage.bounds_m['xyz'[index]].forEach((wall,slot)=>{
      const sign=slot?1:-1, gap=sign*(wall-frame.real_xyz_m[index]);
      const lateral=axis.map((value,coord)=>sign*(Number(coord===index)-component*value));
      const gain=radius/(Math.hypot(...lateral)||1);
      const reach=axis.map((value,coord)=>length*value+gain*lateral[coord]);
      if(gap>0 && sign*reach[index]/gap>ratio) {
        ratio=sign*reach[index]/gap;
        contact=ratio>=1?reach.map((value,coord)=>frame.real_xyz_m[coord]+value/ratio):null;
      }
    });
  });
  return {axis,ratio,contact_xyz_m:contact,reverse_force_n:force,stopping_cone_length_m:length,stopping_cone_radius_m:radius};
}

export function verifyPropsOffMirror(reference,measured) {
  const faults=[];
  const distance=angle=>Math.abs(((angle%360+540)%360)-180);
  if(![reference,measured].every(row=>Array.isArray(row)&&row.length===3&&row.every(Number.isFinite))) return ['INVALID_ATTITUDE'];
  reference.forEach((expected,index)=>{
    const delta=distance(measured[index]-expected), axis=['roll','pitch','yaw'][index];
    if(Math.abs(expected)>=5 && Math.abs(expected)<=85 && delta>5 && distance(measured[index]+expected)<=5) faults.push(axis+'_SIGN_INVERTED');
    if(index===2 && Math.abs(delta-90)<=5) faults.push('YAW_OFFSET_90');
    else if(delta>5) faults.push(axis+'_MISMATCH');
  });
  return faults.sort();
}

export function direct(run,frame,catalog) {
  const {vib={},act={},ekf,channels={}}=frame;
  const fc=run.rig?.parts?.find(part=>/^(flight_controller|fc_|rov_navigator)/.test(part.kind));
  const rotors=(catalog?.chassis_defs?.[run.rig?.chassis]?.rotors??run.rig?.rotors)?.length || run.rig?.valid_anchors?.includes('rotor:0');
  const center=JSON.stringify(fc?'part:'+fc.part_id:'body');
  const lines=['tracks=RibbonTrack()'];
  if(frame.stopping) lines.push('brake=EnvelopeShape(anchor="body",kind="cone",wake=.7)');
  if(frame.shadow) {
    lines.push(`prediction=GhostPose(style="shadow",pose=[${frame.shadow.xyz_m}])`,
      `residual=CylinderGauge(vector=[${frame.shadow.inferred_wind_or_current_mps}])`);
    if(frame.shadow.shifted_cog_m) lines.push(`shift=CometMarker(position=[${frame.shadow.shifted_cog_m}])`);
  }
  if(vib.rms_mps2>0 && vib.dom_freq_hz>0) lines.push(
    'lens=StrobeLens(lock_hz=$vib.dom_freq_hz,apparent_hz=1.5,gain=25)',
    'flex=ModalDeform(anchor="body",freq=$vib.dom_freq_hz,rms=$vib.rms_mps2,lens=lens)',
    `wave=StressRipple(from="${rotors?'rotor:0':'body'}",to=${center},intensity=$vib.rms_mps2)`);
  if(vib.imu_clip_pct>=.7) lines.push(`imu=EnvelopeShape(anchor=${center},kind="sphere",radius=.14,ratio=$vib.imu_clip_pct)`,
    `bias=CylinderGauge(kind="bias",anchor=${center},values=[$vib.imu_clip_pct])`);
  if(ekf) lines.push('belief=GhostPose(pose=$ekf.belief_pose,cov=$ekf.cov_xyz_m2,style="belief")',
    'rays=RayBundle(from="world:sky",to="belief",nis=$ekf.nis_max,gate=5)');
  if(act.u_norm?.length) lines.push(`thrust=CylinderGauge(kind="thrust",anchor="${rotors?'rotor:*':'body'}",values=$act.u_norm,ceiling=1,wake=0)`);
  if(Math.abs(vib.phase_lag_deg)>0) lines.push('lag=PhaseArc(anchor="body",angle_deg=$vib.phase_lag_deg,limit_deg=90,wake=.25)');
  else if(frame.ghost_rpy_deg && frame.real_rpy_deg) {
    const errors=frame.ghost_rpy_deg.map((target,index)=>((target-frame.real_rpy_deg[index]+180)%360+360)%360-180);
    const angle=Number(errors.reduce((best,value)=>Math.abs(value)>Math.abs(best)?value:best,0).toFixed(6));
    if(Math.abs(angle)>=22.5) lines.push(`attitude=PhaseArc(anchor="body",angle_deg=${angle},limit_deg=90,wake=.25)`);
  }
  if(act.yaw_scale<.3) lines.push(`yaw=PhaseArc(kind="yaw",angle_deg=${(1-act.yaw_scale)*360},limit_deg=360)`);
  for(const key of ['wind','current']) if(Array.isArray(channels[key])) lines.push(`${key}=CylinderGauge(kind="${key}",vector=$ch.${key})`);
  if(channels.jello || channels.occluded || vib.rms_mps2>=.5 && Math.abs(vib.phase_lag_deg)>=20)
    lines.push(`eye=SensorEyePip(jello=${channels.jello?'$ch.jello':'$vib.rms_mps2'},streak=${vib.phase_lag_deg??0},occluded=${channels.occluded??0},wake=.5)`);
  const parts=run.rig?.parts??[], site=pattern=>parts.find(part=>pattern.test(part.kind));
  const at=part=>JSON.stringify(part?'part:'+part.part_id:'body');
  const sensor=site(/camera|lidar|gimbal|optical|star_tracker/)??fc;
  const battery=site(/battery/), source=site(/motor|esc_|power_|pdb/)??battery;
  const compass=site(/compass|magnet|gnss|gps/)??fc;
  const amps=Math.abs(act.bus_a??channels.bus_a??0);
  if(amps && source) {
    const radius=.005*amps;
    const gap=compass?Math.hypot(...source.mount_xyz_m.map((value,index)=>value-compass.mount_xyz_m[index])):Infinity;
    lines.push(`emi=EnvelopeShape(anchor=${at(source)},kind="torus",radius=${radius},ratio=${Math.min(1,radius/Math.max(.001,gap))},wake=0)`);
    if(gap<radius) lines.push(`north=PhaseArc(kind="yaw",anchor=${at(compass)},angle_deg=${90*(1-gap/radius)},limit_deg=90,wake=0)`);
  }
  if(channels.clock_skew_ms || channels.sampling_window_ms || channels.occluded) lines.push(`field=FrustumField(anchor=${at(sensor)},skew_ms=${channels.clock_skew_ms??0},sampling_window_ms=${channels.sampling_window_ms??0},occluded=${channels.occluded??0},wake=0)`);
  if(channels.support_polygon_xy_m && channels.zmp_xy_m) lines.push('support=EnvelopeShape(anchor="ground",kind="polygon",ratio=1,wake=0)','zmp=CometMarker(anchor="ground",wake=.6)');
  if(channels.com_xyz_m) lines.push('mass=CometMarker(position=$ch.com_xyz_m)');
  if(channels.harness_bend_ratio<1) lines.push(`bend=StressRipple(kind="harness",from=${at(battery)},to=${center},intensity=1)`);
  if(channels.regen_overvolt_pct>0) lines.push(`regen=StressRipple(kind="regen",from=${at(battery)},to=${center},intensity=1)`);
  if(channels.recoil_impulse_ns) lines.push('recoil=CylinderGauge(vector=$ch.recoil_impulse_ns)');
  if(channels.gnss_denied) lines.push('denied=RayBundle(from="world:sky",to="belief",nis=10,gate=5)');
  if(channels.cob_xyz_m) lines.push('buoy=CometMarker(position=$ch.cob_xyz_m,vector=[0,0,.2])','weight=CylinderGauge(anchor="cog",vector=[0,0,-.2])');
  if(channels.tether_tension_n>0) lines.push(`tether=StressRipple(kind="tether",intensity=${Math.min(1,channels.tether_tension_n/Math.max(.001,channels.tether_limit_n??100))})`);
  if(channels.cavitation_ratio>0) lines.push('cavitation=ModalDeform(freq=12,rms=$ch.cavitation_ratio)');
  if(act.rw_momentum_nms) {
    const limit=Math.max(.000001,channels.rw_limit_nms??.03);
    lines.push(`wall=EnvelopeShape(kind="sphere",ratio=${Math.hypot(...act.rw_momentum_nms)/limit},wake=0)`, 'momentum=CylinderGauge(vector=$act.rw_momentum_nms)');
  }
  if(channels.stribeck_spike) lines.push(`friction=StressRipple(from=${at(site(/wheel|^rw_/))},to="body",intensity=$ch.stribeck_spike)`);
  if(channels.mtq_dipole_am2) lines.push(`mtq=PhaseArc(kind="torque",angle_deg=${180*Math.min(1,Math.hypot(...channels.mtq_dipole_am2))},limit_deg=180,wake=0)`);
  const wing=at(site(/solar|wing/));
  if(channels.plume_impingement) lines.push(`plume=RayBundle(from=${at(site(/thruster/))},to=${wing},nis=$ch.plume_impingement,gate=.01)`);
  if(channels.eclipse_snap) lines.push(`snap=ModalDeform(anchor=${wing},freq=3,rms=$ch.eclipse_snap)`);
  Object.values(frame.detached_poses??{}).slice(0,8).forEach((pose,index)=>lines.push(`child${index}=GhostPose(style="detached",pose=[${pose.xyz_m}])`));
  Object.entries(frame.joint_torque_pct??{}).filter(([,pct])=>pct>=70).slice(0,16).forEach(([key,pct],index)=>lines.push(`joint${index}=PhaseArc(anchor=${JSON.stringify('joint:'+key)},kind="torque",angle_deg=${pct*3.6},limit_deg=360,wake=.7)`));
  if(run.flip_audit?.passed===false) lines.push('flip=GhostPose(style="flip_warn")');
  if((run.drc_report??run.drc)?.passed===false) lines.push('balance=CometMarker(anchor="cog")');
  return lines.join('\n');
}
