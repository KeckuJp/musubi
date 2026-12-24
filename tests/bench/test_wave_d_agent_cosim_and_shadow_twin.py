"""Offline external integration and renderer evidence, without controller access."""

import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from musubi_bench.byop_trace import audit_sim_trace, build_physics_spec, verify_props_off_mirror
from musubi_bench.catalog_loader import catalog
from musubi_bench.shadow_twin import shadow_twin, stopping_cone
from musubi_bench.snapshot_renderer import render_snapshot
from musubi_bench.spatial_ui import compile_auto_director_scene
from musubi_bench.studio_replay import log_run
from musubi_bench.studio_samples import sample
from musubi_bench.studio_store import StudioStore
from musubi_mcp import tools
from tests.test_studio_static_demo import run_node

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT/'python/musubi_bench/ui'
EXTERNAL = '''
import json, math, sys, os
from pathlib import Path
from xml.etree import ElementTree
export = json.load(sys.stdin)
spec = export['physics_spec']
mass = float(ElementTree.fromstring(export['mjcf_xml']).find('.//inertial').get('mass'))
assert mass == spec['mass_kg']
step = .001
try:
    import mujoco
except ModuleNotFoundError as error:
    if error.name != 'mujoco' or os.getenv('MUSUBI_REQUIRE_MUJOCO') == '1':
        raise
    mujoco = None
if mujoco:
    model = mujoco.MjModel.from_xml_string(export['mjcf_xml'])
    model.opt.timestep = step
    data = mujoco.MjData(model)
    data.qpos[:3] = [14.8,0,1]
    data.qvel[0] = 3
position, speed, angle, rate = 14.8, 3., 0., 0.
rows = [dict(schema='musubi.sim_trace/1',coordinate_frame='FLU',mechanism_id='mobile_manipulator_arm_eye')]
for tick in range(51):
    time = tick*step
    vibration = 5*math.sin(math.tau*160*time)
    rate += step*(40-3*rate-12*math.sin(angle))
    angle += step*rate
    demand = [1.2,.4,.5,.3]
    forces = [value*motor['max_thrust_n'] for value,motor in zip(demand,spec['actuators'])]
    if mujoco:
        data.xfrc_applied[1,:3] = [mass*vibration,0,sum(forces)]
        mujoco.mj_step(model,data)
        xyz = data.qpos[:3].tolist()
    else:
        speed += vibration*step
        position += speed*step
        xyz = [position,0,1+.5*(sum(forces)/mass-9.81)*(time+step)**2]
    rows.append(dict(t_s=time,real_xyz_m=xyz,real_rpy_deg=[-15,0,90],act=dict(u_norm=demand,thrust_n=forces),
        vib=dict(dom_freq_hz=160,rms_mps2=5/math.sqrt(2)),closed_loop=True,temporal_delay_ms=0,
        joints_rad=dict(shoulder=angle,elbow=-1,wrist=0,pan=0,camera=0),
        ekf=dict(belief_xyz_m=[xyz[0]+.04,0,1],belief_rpy_deg=[0,0,0],cov_xyz_m2=[.001,.002,.0002],nis_max=2),
        detached_poses=dict(payload=dict(xyz_m=[14.8,0,.6],rpy_deg=[0,0,0])),
        channels=dict(reference_rpy_deg=[15,0,0],zmp_xy_m=[.02,0],support_polygon_xy_m=[[-.2,-.2],[.2,-.2],[0,.2]])))
Path('trace.ndjson').write_text(chr(10).join(map(json.dumps,rows)))
Path('scene.sui').write_text(chr(10).join([
    'thrust=CylinderGauge(kind="thrust",anchor="rotor:*",values=$act.u_norm,ceiling=1,wake=0)',
    'belief=GhostPose(style="belief",pose=$ekf.belief_pose,cov=$ekf.cov_xyz_m2)',
    'support=EnvelopeShape(kind="polygon",anchor="ground",ratio=1,wake=0)',
    'zmp=CometMarker(anchor="ground",wake=.6)',
    'brake=EnvelopeShape(kind="cone",anchor="body",wake=.7)',
    'flex=ModalDeform(anchor="body",freq=$vib.dom_freq_hz,rms=$vib.rms_mps2)',
    'child0=GhostPose(style="detached",pose=[14.8,0,.6])']))
print('mujoco' if mujoco else 'python')
'''


class AgentIntegration(unittest.TestCase):
    def test_external_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            def call(name, **options):
                return tools.call(ROOT, 'musubi_'+name, options, studio_dir=directory)

            export = call('sim_export')
            self.assertIn('rotor:0', export['spatial_ui_prompt'])
            engine = subprocess.run([sys.executable, '-c', EXTERNAL], input=json.dumps(export), cwd=directory,
                                    stdout=subprocess.PIPE, text=True, check=True, timeout=45).stdout.strip()
            result = call('sim_present', title='External swing', sim_engine=engine,
                          trace_json=Path(directory,'trace.ndjson').read_text(), scene_sui=Path(directory,'scene.sui').read_text())
            audit = result['physics_audit']
            self.assertFalse(audit['passed'])
            self.assertEqual(audit['maturity_tier'], 'M3_AGENT_SIM')
            self.assertEqual({item['code'] for item in audit['warnings']}, {'ACTUATOR_CEILING_EXCEEDED','IDEAL_ZERO_LATENCY_WARN'})
            run = StudioStore(directory).get(result['run_id'])
            notch = run['advisory_notch_proposal']
            self.assertTrue(notch['requires_explicit_human_approval'])
            self.assertGreater(notch['phase_lag_penalty_deg'], 0)
            for param in ('INS_HNTCH_FREQ','IMU_GYRO_DNF_FREQ'):
                self.assertEqual(notch[param], 160)
                self.assertNotIn(param, json.dumps(run['qgc_diff']))
            pose = run['frames'][-1]
            self.assertAlmostEqual(pose['stopping']['contact_xyz_m'][0], 15)
            self.assertFalse(pose['guard_blocked'])
            self.assertGreater(pose['joints_rad']['shoulder'], run['frames'][0]['joints_rad']['shoulder'])
            snapshot = call('render_snapshot', run_id=run['run_id'], view='iso', frame_index=50, width=480, height=360)
            self.assertTrue(base64.b64decode(snapshot['png_base64']).startswith(b'\x89PNG'))
            self.assertEqual(snapshot['sha256'], call('render_snapshot', run_id=run['run_id'], view='iso',
                             frame_index=50, width=480, height=360)['sha256'])
            self.assertEqual(snapshot['spatial_scene']['warnings'], [])
            for identifier in ('thrust','belief','support','brake'):
                variant = dict(run)
                if identifier == 'brake':
                    variant['frames'] = [dict(pose, stopping=None) for pose in run['frames']]
                else:
                    variant['spatial_scene_sui'] = '\n'.join(line for line in run['spatial_scene_sui'].splitlines()
                                                             if not line.startswith(identifier+'='))
                changed = render_snapshot(variant, view='iso', frame_index=50, width=480, height=360)
                self.assertNotEqual(snapshot['sha256'], changed['sha256'], identifier)
            self.check_stage(run)

    def check_stage(self, run):
        output = run_node(f"import {{Stage}} from '{(UI/'scene.js').as_uri()}';\n"+
                          f"import {{verifyPropsOffMirror,stoppingCone}} from '{(UI/'director.js').as_uri()}';"+
                          f"import {{buildReflexModel}} from '{(UI/'reflex_kernel.js').as_uri()}';"+
                          f"import {{compileAutoDirectorScene}} from '{(UI/'spatial_ui.js').as_uri()}';"+'''
          let raw=''; for await(const chunk of process.stdin) raw+=chunk;
          const {run,defs}=JSON.parse(raw), batches=[];
          let stage;
          const renderer=new Proxy({upload(handle,batch){
            if(!batch.data.every(Number.isFinite)) throw Error('invalid vertex');
            if(handle===stage?.spatialLines || handle===stage?.spatialFaces) batches.push(batch.n);
            return handle;
          }},{get:(obj,key)=>obj[key]??(()=>({}))});
          stage=new Stage(renderer);
          const layers={ghost:true,baseline:true};
          stage.setRun(run,{frames:[0,.1].map(t_s=>({t_s,real_xyz_m:[10*t_s,0,1],real_rpy_deg:[400*t_s,0,0]}))},defs);
          const cam={eye:[15,2,4],fov:.5,viewH:900};
          stage.update({t:.05,time:.05,cam,layers}); stage.draw(layers,null);
          const frame=stage.f;
          const previous=run.frames.at(-2), velocity=frame.real_xyz_m.map((value,index)=>(value-previous.real_xyz_m[index])/(frame.t_s-previous.t_s));
          const cone=stoppingCone(frame,velocity,buildReflexModel(run.rig,defs),run.rig.safety_cage);
          const auto=compileAutoDirectorScene({...run,spatial_scene_sui:''},frame,defs);
          console.log(JSON.stringify({batches,nodes:stage.spatial.nodes,arm:stage.lastJoints.shoulder,cone,auto,
            faults:verifyPropsOffMirror(frame.channels.reference_rpy_deg,frame.real_rpy_deg)}));
        ''', dict(run=run, defs=catalog()))
        self.assertGreater(sum(output['batches']), 0)
        self.assertAlmostEqual(output['cone']['stopping_cone_length_m'], run['frames'][-1]['stopping']['stopping_cone_length_m'])
        automatic = {node['id']: node['props'] for node in output['auto']['nodes']}
        self.assertEqual(automatic['child0']['pose'], run['frames'][-1]['detached_poses']['payload']['xyz_m'])
        self.assertTrue({'support','zmp','belief','flex','thrust','brake'} <= automatic.keys())
        self.assertEqual(output['arm'], run['frames'][-1]['joints_rad']['shoulder'])
        props = {node['id']: node['props'] for node in output['nodes']}
        self.assertEqual(props['race'], dict(style='target', pose=[.5,0,1], rpy=[20,0,0]))
        self.assertEqual(props['mirror']['style'], 'flip_warn')
        self.assertIn('YAW_OFFSET_90', output['faults'])
        self.assertIn('roll_SIGN_INVERTED', output['faults'])
        self.assertEqual(props['thrust']['values'][0], 1)
        self.assertEqual(props['flex']['freq'], 160)
        self.assertEqual(props['belief']['cov'][0], .001)
        self.assertEqual(props['brake']['wake'], .7)
        self.assertEqual(props['support']['kind'], 'polygon')
        self.assertEqual(props['child0']['style'], 'detached')

    def test_shadow_and_mirror(self):
        rig = sample(2)['rig']
        sample_pair = dict(reference_rpy_deg=[15,0,0], real_rpy_deg=[-15,0,90])
        mirror = verify_props_off_mirror(rig, [sample_pair])
        self.assertEqual(mirror['egress_bytes'], 0)
        self.assertFalse(mirror['passed'])
        self.assertIn('YAW_OFFSET_90', mirror['faults'])
        self.assertIn('roll_SIGN_INVERTED', mirror['faults'])
        self.assertIsNone(verify_props_off_mirror(rig, [])['passed'])
        self.assertTrue(verify_props_off_mirror(rig, [dict(reference_rpy_deg=[10,15,20], real_rpy_deg=[10,15,20])])['passed'])
        frames = [dict(t_s=tick*.1,real_xyz_m=[.01*tick*tick,0,1],real_rpy_deg=[tick*tick,0,0]) for tick in range(3)]
        observed = dict(frames=frames)
        coast = shadow_twin(observed, rig)['residuals'][0]
        self.assertAlmostEqual(coast['inferred_wind_or_current_mps'][0], .2)
        self.assertIsNone(coast['deficit_pct'])
        self.assertIsNone(coast['inferred_cog_shift_xyz_m'])
        thrust = [motor['max_thrust_n']*.5 for motor in build_physics_spec(rig)['actuators']]
        thrust[2] *= .75
        frames[1]['act'] = dict(u_norm=[.5]*4, thrust_n=thrust)
        result = shadow_twin(observed, rig)['residuals'][0]
        self.assertEqual(result['thrust_deficit_rotor_idx'], 2)
        self.assertAlmostEqual(result['deficit_pct'], 25)
        rows = [dict(platform_id='bench',observed_at_us=1000000+tick*100000,lat_deg=35+tick*.000001,
                     lon_deg=139,alt_m=2,twin_sample=dict(real_rpy_deg=[tick*tick,0,0],**frames[1]['act']))
                for tick in range(3)]
        replay = log_run('\n'.join(map(json.dumps, rows)).encode(), 'bench.jsonl', rig)
        self.assertAlmostEqual(replay['frames'][-1]['shadow']['deficit_pct'], 25)
        self.assertNotEqual(result['inferred_cog_shift_xyz_m'], [0]*3)
        scene = compile_auto_director_scene(dict(rig=rig),dict(frames[-1],shadow=result),catalog())
        self.assertTrue({'shift','prediction','residual'} <= {node['id'] for node in scene['nodes']})
        cone = stopping_cone([0,14.9,1],[4,0,0],2,4,rig['safety_cage'])
        self.assertEqual(cone['stopping_cone_length_m'], 4)
        self.assertAlmostEqual(cone['contact_xyz_m'][1], 15)
        for claim in (dict(maturity_tier='M5'),dict(coordinate_frame='NED')):
            with self.assertRaises(ValueError):
                audit_sim_trace(rig, dict(frames=frames,**claim))
        excessive = audit_sim_trace(rig, [dict(frames[0], act=dict(thrust_n=[1000,0,0,0]))])
        self.assertEqual(excessive['warnings'][0]['code'], 'ACTUATOR_CEILING_EXCEEDED')
        self.assertFalse(excessive['passed'])
