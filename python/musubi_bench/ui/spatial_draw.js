import { LineBatch, FillBatch } from './gl.js';
import { spatialRing } from './geo.js';
import { add, sub, scale, unit, lerp3, clamp, smoothstep, poseMatrix, mul, cross, dot, rpyMatrix, xformDir, xformPoint, DEG } from './m3.js';

const cyan=[.12,.9,1], red=[1,.09,.2], amber=[1,.58,.12], violet=[1,.19,.85];
const uniform=radius=>[radius,radius,radius];
const turn=2*Math.PI;
export function wakeAlpha(load,wake=.7) {
  if(load<wake) return 0;
  if(wake===1) return 1;
  return smoothstep(wake,1,load);
}

function anchor(stage,name='body') {
  const kind=name.split(':')[0], id=name.slice(kind.length+1), body=stage.f.real_xyz_m;
  if(kind==='ground') return [body[0],body[1],0];
  if(kind==='cog') return stage.cogWorld() || body;
  if(kind==='rotor') return stage.rotorWorld(id==='*'?0:Number(id)) || body;
  if(kind==='part'||kind==='sensor') return stage.partWorld(id) || body;
  if(kind==='link'||kind==='joint') {
    const child=(stage.articulated?.system?.joints??stage.rig.joints)?.find(joint=>joint.joint_id===id)?.child;
    const point=stage.articulated?.poses?.[child??id]?.[0];
    if(point) return stage.bodyWorld(point);
    const item=stage.rig[kind+'s']?.find(entry=>entry[kind+'_id']===id);
    if(item?.xyz_m) return stage.bodyWorld(item.xyz_m);
  }
  return body;
}

export function exposureDirections(frame,mount=[0,0,0],props={}) {
  const channels=frame.channels??{}, rate=channels.angular_rate_rad_s??frame.rates??[0,0,0];
  const delay=((props.skew_ms??props.clock_skew_ms??channels.clock_skew_ms??0)+(props.sampling_window_ms??channels.sampling_window_ms??0)/2)/1000;
  const {hfov_deg:h,vfov_deg:v}=props;
  let outline;
  if(h>0 && h<180 && v>0 && v<180) {
    const y=Math.tan(h*DEG/2), z=Math.tan(v*DEG/2);
    outline=[[1,-y,-z],[1,y,-z],[1,y,z],[1,-y,z],[1,-y,-z]].map(point=>unit(point));
  } else {
    outline=spatialRing([1,0,0],[.5,.5,.5],0,turn,4);
  }
  return [0,delay].map(seconds=>{
    const rotation=mul(rpyMatrix(frame.real_rpy_deg),mul(rpyMatrix(rate.map((value,index)=>value*seconds/DEG*(index===1?-1:1))),rpyMatrix(props.mount_rpy_deg??mount)));
    return outline.map(point=>xformDir(rotation,point));
  });
}

function blocksRay(box,origin,direction,range) {
  let near=0, far=range;
  for(let axis=0;axis<3;axis++) {
    const low=box[0][axis]-origin[axis], high=box[1][axis]-origin[axis];
    const speed=direction[axis];
    if(Math.abs(speed)<1e-8) {
      if(low>0 || high<0) return false;
      continue;
    }
    near=Math.max(near,Math.min(low/speed,high/speed));
    far=Math.min(far,Math.max(low/speed,high/speed));
  }
  return near>0 && near<far;
}

export function shadowSectors(stage) {
  const sensor=stage.parts.find(part=>/camera|lidar|gimbal|optical|star_tracker/.test(part.kind));
  const frame=stage.f, channels=frame.channels??{}, rays=stage.articulated?.rays??[];
  const corners=exposureDirections(frame,sensor?.mount_rpy_deg)[1];
  const origin=sensor?stage.partWorld(sensor.part_id):frame.real_xyz_m;
  const sun=channels.sun_xyz;
  return corners.slice(0,4).map((point,index)=>{
    const direction=unit(add(point,corners[index+1]));
    if(!sensor && rays.some((ray,slot)=>slot%4===index && ray.blocked)) return true;
    if(sun && dot(direction,unit(sun))>Math.cos((channels.sun_exclusion_deg??15)*DEG)) return true;
    if(channels.horizon_deg!=null && direction[2]<Math.sin(channels.horizon_deg*DEG)) return true;
    if(channels.seafloor_z_m!=null && origin[2]+direction[2]*(channels.range_m??sensor?.range_m??1)>channels.seafloor_z_m) return true;
    if(!sensor) return false;
    const bodyDir=[0,4,8].map(offset=>dot(direction,stage.realModel.slice(offset,offset+3))/stage.vs);
    const range=channels.range_m??sensor.range_m??stage.span;
    if(stage.chassis.supports?.some(({box})=>box && blocksRay(box,sensor.mount_xyz_m,bodyDir,range))) return true;
    if(stage.articulated?.boxes?.some(([,box])=>blocksRay(box,sensor.mount_xyz_m,bodyDir,range))) return true;
    return stage.partObjs.some(other=>{
      if(other.part===sensor) return false;
      const delta=sub(stage.partWorld(other.part.part_id),origin), depth=dot(delta,direction);
      return depth>0 && depth<range*stage.vs && Math.hypot(...sub(delta,scale(direction,depth)))<other.k.r*stage.vs;
    });
  });
}

export function drawSpatial(stage,layers) {
  const {R,spatial,vs}=stage, frame=stage.f, span=stage.span*vs, time=frame.t_s;
  const lines=new LineBatch(), faces=new FillBatch(), pulse=.65+.35*Math.cos(turn*time*3);
  const belief=spatial.nodes.find(node=>node.props.style==='belief')?.props;
  const estimate=belief?.pose??frame.ekf?.belief_xyz_m??frame.real_xyz_m;
  const axes=(belief?.cov??frame.ekf?.cov_xyz_m2??uniform(0)).map(value=>clamp(5*Math.sqrt(Math.max(0,value)),.008,1000));
  const ring=(center,radius,color,plane=2)=>lines.poly(spatialRing(center,uniform(radius),plane),color);
  function arrow(start,delta,color) {
    const end=add(start,delta);
    lines.seg(start,end,color,color,3);
    for(const sign of [-1,1]) lines.seg(end,add(lerp3(start,end,.75),[0,sign*span*.04,0]),color);
  }
  const channels=frame.channels??{};
  const ground=point=>stage.bodyWorld([...point,channels.floor_m??stage.chassis.bounds?.[0]?.[2]??0]);
  for(const {id,type,props} of spatial.nodes) {
    const center=anchor(stage,props.anchor), radius=clamp(props.radius??stage.span*.24,.001,100)*vs;
    if(type==='GhostPose') {
      const flip=props.style==='flip_warn', target=props.style==='target';
      const detached=props.style==='detached';
      if(!detached && !flip && !target && layers.ghost===false && props.style!=='belief') continue;
      const position=props.pose??(flip?frame.real_xyz_m:frame.ghost_xyz_m)??center;
      const angles=flip?stage.run.flip_audit?.flip_ghost_rpy_deg??[135,0,0]:props.style==='belief'?frame.ekf?.belief_rpy_deg:frame.ghost_rpy_deg;
      const child=detached?Object.values(frame.detached_poses??{})[Number(id.slice(5))]:null;
      if(child && id==='child0' && channels.child_corners_m) {
        const transform=poseMatrix(position,child.rpy_deg,vs), data=channels.child_corners_m;
        for(let offset=0;offset<data.length;offset+=24) {
          const corners=Array.from({length:8},(_,slot)=>xformPoint(transform,data.slice(offset+3*slot,offset+3*slot+3)));
          for(const bit of [1,2,4]) corners.forEach((point,index)=>{
            if(!(index&bit)) lines.seg(point,corners[index|bit],[...cyan,.95],undefined,2);
          });
        }
        continue;
      }
      const orientation=props.rpy??child?.rpy_deg??(props.style==='shadow'?frame.shadow?.rpy_deg:angles);
      const model=poseMatrix(position,orientation??frame.real_rpy_deg,vs*(detached?channels.child_scale??.5:1));
      if(!target) R.drawMesh(stage.h.chassis,{model,mode:1,alpha:.55,holo:flip?red:props.style==='shadow'?[.6,.65,.8]:cyan});
      if(target) R.drawLines(stage.h.ghostEdges,{model,noDepth:true});
      if(flip) lines.poly(spatialRing(center,uniform(span*.55),0,4.6),[...red,.9],3);
      if(props.cov) for(const plane of [0,1,2]) lines.poly(spatialRing(position,axes,plane),[...cyan,.72]);
    } else if(type==='ModalDeform') {
      const frequency=props.freq??0, lens=props.lens??{};
      if(frequency<=0 || !props.rms) continue;
      const beat=frequency-(lens.lock_hz??frequency)+clamp(lens.apparent_hz??1.5,.1,5);
      const amplitude=clamp(Math.SQRT2*props.rms/(turn*frequency)**2*(lens.gain??25)*vs,0,span*.25);
      const part=stage.byId?.[props.anchor?.split(':')[1]];
      for(const sign of [-1,1]) {
        const shift=sign*amplitude*Math.sin(turn*beat*time);
        const model=new Float32Array(stage.realModel);
        model[14]+=shift;
        R.drawLines(part?.k?.edges??stage.h.ghostEdges,{model:part?mul(model,part.local):model,alpha:.85,noDepth:true});
        ring(add(center,[0,0,shift]),span*.11,[...amber,.6]);
      }
    } else if(type==='StressRipple') {
      const tether=props.kind==='tether', regen=props.kind==='regen';
      const start=tether?stage.bodyWorld([-stage.span*.5,0,0]):anchor(stage,props.from);
      const end=tether?channels.tether_anchor_xyz_m??add(start,[-span,0,span]):anchor(stage,props.to);
      const route=(regen||props.kind==='harness')&&channels.harness_xyz_m?.map(point=>stage.bodyWorld(point));
      if(regen && route && Math.hypot(...sub(route.at(-1),start))<Math.hypot(...sub(route[0],start))) route.reverse();
      const load=clamp(props.intensity??1,0,1);
      const path=fraction=>{
        if(route?.length>1) {
          const cursor=fraction*(route.length-1), slot=Math.min(route.length-2,Math.floor(cursor));
          return lerp3(route[slot],route[slot+1],cursor-slot);
        }
        const point=lerp3(start,end,fraction);
        if(props.kind==='tether') point[2]-=span*(1-load)*(Math.cosh(1)-Math.cosh(2*fraction-1));
        if(props.kind==='harness') point[1]+=span*.18*Math.sin(Math.PI*fraction);
        return point;
      };
      const heat=regen?[1,.65+.35*pulse,pulse]:props.kind==='harness'?red:amber;
      if(props.kind && props.kind!=='wave') lines.poly(Array.from({length:49},(_,index)=>path(index/48)),[...heat,.95],3);
      for(let index=0;index<4;index++) {
        const phase=(time*1.5+index/4)%1;
        ring(path(regen?1-phase:phase),span*(.035+.24*phase),[...heat,(1-phase)*load]);
      }
    } else if(type==='EnvelopeShape') {
      if(props.kind==='cone' && frame.stopping) {
        const {axis,stopping_cone_length_m:length,stopping_cone_radius_m:width,ratio,contact_xyz_m:hit}=frame.stopping;
        const alpha=wakeAlpha(ratio,props.wake);
        if(!alpha) continue;
        const side=unit(cross(axis,Math.abs(axis[2])>.9?[1,0,0]:[0,0,1])), up=cross(axis,side);
        const tip=add(center,scale(axis,length)), tint=[...(hit?red:amber),alpha];
        const rim=Array.from({length:25},(_,step)=>{
          const angle=turn*step/24;
          return add(tip,add(scale(side,width*Math.cos(angle)),scale(up,width*Math.sin(angle))));
        });
        lines.poly(rim,tint,2);
        for(let step=0;step<24;step+=3) lines.seg(center,rim[step],tint,tint,2);
        if(hit) for(const plane of [0,1,2]) ring(hit,span*.24*pulse,[...red,1],plane);
        continue;
      }
      const ratio=props.ratio??0, alpha=wakeAlpha(ratio,props.wake)*(ratio>=1?pulse:1);
      if(!alpha) continue;
      const color=[...(ratio>=1?red:amber),alpha];
      const radii=props.kind==='ellipsoid'?(props.axes??[1,.65,.4]).map(value=>radius*clamp(value,0,10)):uniform(radius);
      if(props.kind==='polygon' && channels.support_polygon_xy_m) {
        const hull=channels.support_polygon_xy_m.map(ground);
        lines.poly([...hull,hull[0]],[...cyan,.85]);
        for(let index=2;index<hull.length;index++) faces.tri(hull[0],hull[index-1],hull[index],[...cyan,.15]);
        continue;
      } else if(props.kind==='cone'||props.kind==='polygon') {
        const base=spatialRing(center,radii,2,turn,props.kind==='cone'?24:6);
        lines.poly(base,color);
        if(props.kind==='cone') for(const point of base) lines.seg(point,add(center,[0,0,radius]),color);
      } else if(props.kind==='torus') {
        for(const factor of [.85,1,1.15]) ring(center,radius*factor,color);
      } else for(const plane of [0,1,2]) lines.poly(spatialRing(center,radii,plane),color,2);
      if(ratio>=.7) for(const point of spatialRing(center,radii,1,turn,12)) lines.seg(point,lerp3(center,point,1+.4*pulse),[...red,alpha]);
    } else if(type==='RayBundle') {
      if(id==='plume') {
        const wing=anchor(stage,props.to);
        for(const offset of [-.08,0,.08]) lines.seg(anchor(stage,props.from),add(wing,[0,offset*span,0]),[...amber,.9]);
        ring(wing,span*.15,[...red,pulse]);
        continue;
      }
      const rejected=(props.nis??0)>=(props.gate??5), end=props.to==='belief'?estimate:anchor(stage,props.to);
      for(const side of [-1,0,1]) {
        const start=props.from==='world:sky'?add(end,[side*span,span*.4,2*span+Math.max(...axes)]):anchor(stage,props.from);
        const direction=unit(sub(start,end));
        const distance=1/Math.max(.001,Math.hypot(...direction.map((value,index)=>value/axes[index])));
        const hit=rejected?add(end,scale(direction,distance)):end;
        lines.seg(start,hit,rejected?[...red,.95]:[...cyan,.4]);
        if(rejected) lines.seg(hit,add(hit,[span*.4,side*span*.3,span*.35]),[...red,.9]);
      }
    } else if(type==='CylinderGauge') {
      if(props.vector || props.kind==='bias') {
        const gain=id==='momentum'?span*.24/Math.max(.000001,channels.rw_limit_nms??.03):span;
        arrow(center,scale(props.vector??[.2,0,clamp(props.values?.[0]??0,0,1)*.5],gain),[...(props.vector?cyan:red),.9]);
        continue;
      }
      for(const [index,rotor] of stage.gauges.slice(0,64).entries()) {
        if(!rotor.pos || props.anchor?.startsWith('rotor:') && props.anchor!=='rotor:*' && props.anchor!==`rotor:${index}`) continue;
        const load=clamp(Math.abs(props.values?.[index]??props.values?.[0]??0)/Math.max(.001,props.ceiling??1),0,1);
        if(load<(props.wake??0)) continue;
        const axis=rotor.direction??(rotor.axis==='x'?[1,0,0]:[0,0,1]);
        const side=unit(cross(axis,Math.abs(axis[2])>.9?[1,0,0]:[0,0,1])), up=cross(axis,side);
        const rim=level=>Array.from({length:25},(_,step)=>{
          const angle=turn*step/24, radial=add(scale(side,Math.cos(angle)),scale(up,Math.sin(angle)));
          return stage.bodyWorld(add(rotor.pos,add(scale(axis,stage.span*.45*level),scale(radial,rotor.r*.49))));
        });
        const foot=rim(0), cap=rim(load), color=load>=1||frame.act?.ceiling_flags?.[index]?red:cyan;
        lines.poly(rim(1-clamp(channels.cavitation_ratio??0,0,1)),[...red,.95],2);
        lines.poly(cap,[...color,.95]);
        for(let step=1;step<cap.length;step++) faces.quad(foot[step-1],foot[step],cap[step],cap[step-1],[...color,.33]);
      }
    } else if(type==='PhaseArc') {
      const angle=clamp(props.angle_deg??0,-360,360), alpha=wakeAlpha(Math.abs(angle)/Math.max(1,props.limit_deg??90),props.wake);
      if(!alpha) continue;
      const plane=props.kind==='yaw'||props.kind==='torque'?2:1;
      const start=plane===2?frame.real_rpy_deg[2]:frame.real_rpy_deg[1];
      const arc=spatialRing(center,uniform(span*(props.kind==='torque'?.12:.68)),plane,angle*DEG,32,start*DEG);
      if(id==='north'||id==='mtq') lines.seg(center,arc.at(-1),[...cyan,1],3);
      lines.poly(arc,[...red,alpha],4);
      for(let step=1;step<arc.length;step++) faces.tri(center,arc[step-1],arc[step],[...red,.38*alpha]);
    } else if(type==='FrustumField') {
      const views=exposureDirections(frame,stage.byId[props.anchor?.split(':')[1]]?.part.mount_rpy_deg,props);
      const split=views[0].some((point,index)=>Math.hypot(...sub(point,views[1][index]))>1e-7);
      views.forEach((view,index)=>{
        const corners=view.map(point=>add(center,scale(point,span))), color=[...(index?violet:cyan),.92];
        if(split || (!index && props.hfov_deg && props.vfov_deg)) { lines.poly(corners,color); for(const point of corners) lines.seg(center,point,color); }
        if(index && props.occluded) for(let sector=0;sector<4;sector++) {
          if(stage.shadows?.[sector] || sector<Math.ceil(4*(stage.reportedOcclusion??props.occluded))) faces.tri(center,corners[sector],corners[sector+1],[.55,0,.04,.72]);
        }
      });
    } else if(type==='CometMarker'||type==='PokeHandle') {
      const point=id==='zmp'&&channels.zmp_xy_m?ground(channels.zmp_xy_m):['mass','buoy','shift'].includes(id)&&props.position?stage.bodyWorld(props.position):props.position??center;
      if(id==='mass' && props.position && channels.cog_jump_m) {
        const echo=stage.bodyWorld(add(props.position,channels.cog_jump_m));
        lines.seg(point,echo,[...amber,.95],3);
        ring(echo,span*.06,[...amber,.85]);
      }
      const balance=props.anchor==='cog' && stage.cog;
      ring(balance?stage.bodyWorld(balance.tc):point,balance?.lim?balance.lim*vs:span*.065,[...amber,.88]);
      R.drawMesh(stage.sphere,{model:poseMatrix(point,[0,0,0],span*.04),mode:2,tint:[...cyan,1],alpha:.88});
      if(props.vector) arrow(point,scale(props.vector,vs),[...cyan,.9]);
      if(id==='zmp') lines.poly(stage.frames.slice(Math.max(0,frame.index-36),frame.index+1).filter(item=>item.channels?.zmp_xy_m && time-item.t_s<=props.wake).map(item=>ground(item.channels.zmp_xy_m)),[...cyan,.8]);
      else if(type==='CometMarker') lines.poly(stage.frames.slice(Math.max(0,frame.index-12),frame.index+1).map(item=>[...item.real_xyz_m.slice(0,2),point[2]]),[...cyan,.6]);
    }
  }
  if(faces.n) { R.upload(stage.spatialFaces,faces,true); R.drawFill(stage.spatialFaces); }
  if(lines.n) { R.upload(stage.spatialLines,lines,true); R.drawLines(stage.spatialLines,{noDepth:true}); }
}
