import { direct } from './director.js';

const fields = {
  GhostPose:'pose cov style', CylinderGauge:'anchor values ceiling wake vector kind',
  EnvelopeShape:'anchor kind radius ratio wake axes', PhaseArc:'anchor angle_deg limit_deg wake kind',
  ModalDeform:'anchor freq rms lens', StressRipple:'from to intensity kind', RayBundle:'from to nis gate',
  FrustumField:'anchor occluded clock_skew_ms skew_ms sampling_window_ms wake ratio hfov_deg vfov_deg mount_rpy_deg', SensorEyePip:'anchor jello streak wake occluded',
  CometMarker:'anchor position radius vector wake', RibbonTrack:'bands', PokeHandle:'anchor kind',
  StrobeLens:'lock_hz apparent_hz gain', Scene:'nodes', DrawerSection:'kind body',
};
const choices = {
  CylinderGauge:'thrust bias wind current', PhaseArc:'lag torque yaw', StressRipple:'wave harness regen tether',
  GhostPose:'belief target shadow flip_warn detached', EnvelopeShape:'sphere ellipsoid cone torus polygon',
  PokeHandle:'force_drag fault_toggle mass_hook rail_slide hbom_ring', DrawerSection:'note',
  RibbonTrack:'divergence vib_spectrum saturation link_state',
};
const own = (obj,key) => obj && Object.hasOwn(obj,key);
const clamp = (value,min,max) => Math.max(min,Math.min(max,value));
const token = /\s*("(?:[^"\\]|\\.)*"|\$\w+\.[\w.]+|[a-zA-Z_]\w*|[-+.\d][\d.eE+-]*|[=()[\],])/y;
const numeric = value => Number.isFinite(value) && Math.abs(value)<=1e9;

export function anchorsFor(rig={},catalog={}) {
  const valid = new Set(['body','ground','cog',...rig.valid_anchors||[]]);
  const rotors = catalog?.chassis_defs?.[rig.chassis]?.rotors || rig.rotors || [];
  rotors.forEach((_,index)=>valid.add('rotor:'+index));
  for (const part of rig.parts||[]) {
    valid.add('part:'+part.part_id);
    const spec=catalog?.part_defs?.[part.kind];
    if (spec?.sensor_volume || ['navigation','perception'].includes(spec?.category) || /^(flight_controller|fc_|rov_navigator)/.test(part.kind)) valid.add('sensor:'+part.part_id);
  }
  for (const key of ['link','joint']) for (const item of rig[key+'s']||rig.system?.[key+'s']||[]) valid.add(key+':'+(item[key+'_id']??item.id??item));
  if (valid.has('rotor:0')) valid.add('rotor:*');
  return valid;
}

export function spatialStream(rig={},frame={},catalog={}) {
  const anchors=anchorsFor(rig,catalog), bindings=new Map(), warnings=[], drawer=[];
  let pending='', size=0, selected, stopped=false;
  const warn=code=>{ if(warnings.length<128) warnings.push(code); };
  function line(raw) {
    if(!raw.trim() || raw.trimStart().startsWith('#')) return;
    const words=[];
    token.lastIndex=0;
    while(token.lastIndex<raw.length) {
      const index=token.lastIndex, match=token.exec(raw);
      if(!match) { if(!raw.slice(index).trim() || raw.slice(index).trimStart().startsWith('#')) break; return warn('INVALID_LINE'); }
      words.push(match[1]);
    }
    const [id,eq,type,open]=words;
    if(!/^[A-Za-z_]\w*$/.test(id)||eq!=='='||open!=='(') return warn('INVALID_LINE');
    if(!own(fields,type)) return warn(type==='TextBox'?'TIER0_PROSE_STRIPPED':'UNKNOWN_PRIMITIVE');
    const props={}, allowed=fields[type].split(' ');
    let members=[];
    let pos=4;
    function read() {
      const word=words[pos++];
      if(word?.startsWith('"')) return JSON.parse(word);
      if(word?.startsWith('$')) {
        const path=word.slice(1).split('.');
        if(path[0]==='ch') path[0]='channels';
        if(['pose','belief_pose'].includes(path[1]) && path[0]==='ekf') path[1]='belief_xyz_m';
        return path.reduce((obj,key)=>own(obj,key)?obj[key]:null,frame);
      }
      if(word==='true'||word==='false') return Number(word==='true');
      if(Number.isFinite(+word)) return +word;
      return bindings.get(word);
    }
    while(pos<words.length && words[pos]!==')') {
      const key=type==='Scene'?'nodes':words[pos++];
      if(type!=='Scene' && words[pos++]!=='=') return warn('TIER0_PROSE_STRIPPED');
      let value;
      if(words[pos]==='[') {
        pos++; value=[];
        while(pos<words.length && words[pos]!==']') {
          value.push(read());
          if(words[pos]!==',') break;
          pos++;
        }
        if(words[pos]===']') pos++;
      } else value=read();
      const prose='TIER0_PROSE_STRIPPED';
      if(!allowed.includes(key)) warn(['text','label','title','html','markdown','body'].includes(key)?prose:'UNKNOWN_PROPERTY');
      else if(['anchor','from','to'].includes(key)) {
        if(typeof value!=='string'|| !/^(body|ground|cog|world:sky|belief|(?:rotor|part|sensor):[\w.*-]+|(?:link|joint):[\w.-]+(?:::[\w.-]+)?)$/.test(value)) warn(prose);
        else if(anchors.has(value)||key==='from'&&value==='world:sky'||key==='to'&&value==='belief') props[key]=value;
        else {props[key]='body';warn('UNKNOWN_ANCHOR_FALLBACK');}
      } else if(key==='nodes' && Array.isArray(value)) members=value;
      else if(key==='body' && typeof value==='string') props.body=value.slice(0,512);
      else if(key==='lens' && value?.type==='StrobeLens' && bindings.get(value.id)===value) props.lens=value.props;
      else if(['kind','style','bands'].includes(key)) {
        const list=key==='bands' && Array.isArray(value)?value:[value];
        const valid=list.filter(item=>choices[type].split(' ').includes(item));
        if(valid.length!==list.length) warn(prose);
        if(key==='bands') props.bands=valid.slice(0,4);
        else if(valid.length) props[key]=valid[0];
      } else if(['pose','cov','values','vector','axes','position','mount_rpy_deg'].includes(key) && Array.isArray(value) &&
        (key==='values'||value.length===3) && value.every(numeric)) props[key]=value.slice(0,64);
      else if(numeric(value)&&!['nodes','lens','body','pose','cov','values','vector','axes','position','mount_rpy_deg'].includes(key)) props[key]=value;
      else warn(typeof value==='string'?prose:'INVALID_VALUE');
      if(words[pos]!==',') break;
      pos++;
    }
    if(pos<words.length && (words[pos]!==')'||pos+1!==words.length)) return warn('INVALID_LINE');
    if(['EnvelopeShape','PhaseArc','FrustumField'].includes(type)) props.wake=clamp(props.wake??.7,0,1);
    if(type==='StrobeLens') props.gain=clamp(props.gain??25,5,50);
    if(type==='DrawerSection' && props.kind==='note' && props.body && drawer.length<8) drawer.push(props.body);
    if(type==='Scene') selected=members;
    bindings.set(id,{id,type,props});
  }
  return (chunk='',end=false)=>{
    size+=new TextEncoder().encode(chunk).length;
    if(size>65536&&!stopped) {stopped=true;warn('SIZE_LIMIT');}
    const lines=(pending+(stopped?'':chunk)).split('\n');
    pending=end?'':lines.pop();
    for(const raw of lines) {try {line(raw);} catch {warn('INVALID_LINE');}}
    const before=warnings.length, notes=drawer.length, prior=selected, name=pending.trim().split(/\W/,1)[0], old=bindings.get(name);
    if(pending) {try {line(pending);} catch {warn('INVALID_LINE');}}
    const nodes=[];
    let eyes=0,bands=4;
    for(const node of selected??bindings.values()) {
      if(!node||bindings.get(node.id)!==node||['Scene','DrawerSection','StrobeLens'].includes(node.type)) continue;
      if(nodes.length>=24 || node.type==='SensorEyePip' && ++eyes>2) {warn('CLUTTER_LIMIT');continue;}
      if(node.type==='RibbonTrack') {
        const used=(node.props.bands??choices.RibbonTrack.split(' ')).slice(0,bands);
        bands-=used.length;
        if(used.length) nodes.push({...node,props:{bands:used}});
      } else nodes.push(node);
    }
    const result={schema:'musubi.spatial_ui/1',author_kind:'coding_agent',nodes,drawer:[...drawer],warnings:[...warnings]};
    if(pending) old?bindings.set(name,old):bindings.delete(name);
    selected=prior; drawer.length=notes; warnings.length=before;
    return result;
  };
}

export const parseSpatialUI=(source,rig,frame,catalog)=>spatialStream(rig,frame,catalog)(source,true);
export function compileAutoDirectorScene(run,frame,catalog) {
  const source=run.spatial_scene_sui || direct(run,frame,catalog);
  const result=parseSpatialUI(source,run.system?{...run.rig,system:run.system}:run.rig,frame,catalog);
  if(!run.spatial_scene_sui) result.author_kind='auto_director';
  return result;
}
