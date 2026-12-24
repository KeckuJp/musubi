"""Offline Wave C contracts: physical signs, parser parity, and projected geometry."""

import json
import math
import tempfile
from pathlib import Path
import unittest

from musubi_bench.byop_trace import audit_sim_trace, mechanism_channels
from musubi_bench.catalog_loader import catalog
from musubi_bench.mechanism_graph import reference_systems
from musubi_bench.multibody_dynamics import compute_rnea_inverse_dynamics
from musubi_bench.spatial_ui import compile_auto_director_scene
from musubi_bench.studio_replay import log_run
from musubi_bench.studio_samples import sample
from musubi_bench.studio_store import StudioStore
from musubi_bench.system_assembly import (
    client_target_cubesat, create_assembly, cross_morphology_archetypes,
    dock_members, separation_trace,
)
from tests.test_studio_static_demo import mismatches, run_node


UI = Path(__file__).resolve().parents[2]/'python/musubi_bench/ui'


def browser(script, **data):
    prefix = '\n'.join(f"import * as {name} from '{(UI/(name+'.js')).as_uri()}';" for name in
                       ('reflex_kernel', 'client_reconstruct', 'scene', 'spatial_ui', 'spatial_draw'))
    return run_node(prefix + '''
        let raw=''; for await(const chunk of process.stdin) raw+=chunk;
        const input=JSON.parse(raw), {defs,rig,systems}=input;
        const {buildReflexModel,stepReflex,articulatedReaction}=reflex_kernel;
        const {evaluateArticulatedPoseJs:pose}=client_reconstruct;
    ''' + script, dict(defs=catalog(), systems=reference_systems(), **data))


class WaveC(unittest.TestCase):
    def test_composite_snapshots(self):
        systems = cross_morphology_archetypes()
        snapshots = browser('''
          const data=client_reconstruct.REFERENCE_SYSTEMS_JS;
          for(const system of Object.values(data)) for(const key of Object.keys(system.configurations)) {
            const reaction=articulatedReaction(pose(system,key));
            if(!reaction.locked.flat().every(Number.isFinite)) throw Error('Invalid inertia');
          }
          console.log(JSON.stringify(data));
        ''')
        for key, system in systems.items():
            frame = dict(t_s=0, real_xyz_m=[0,0,0], **mechanism_channels(system))
            audit = audit_sim_trace(sample(3)['rig'],dict(mechanism_id=key,frames=[frame]))
            self.assertEqual(mismatches(snapshots[key], json.loads(json.dumps(audit['system']))), [])

    def test_mechanism_roundtrip(self):
        key = 'mobile_manipulator_arm_eye'
        system = reference_systems()[key]
        rig = sample(3)['rig']
        trace = dict(mechanism_id=key, frames=[dict(t_s=0, real_xyz_m=[0,0,.5], **mechanism_channels(system))])
        with tempfile.TemporaryDirectory() as directory:
            store = StudioStore(directory)
            saved = store.sim_present('Arm', trace, rig_json=rig)
            run = store.get(saved['run_id'])
        result = browser('''
          const run=client_reconstruct.simPresentClient({title:'Arm',trace_json:input.trace},rig,defs,buildReflexModel(rig,defs));
          console.log(JSON.stringify([run.system,run.frames[0].joints_rad]));
        ''', rig=rig, trace=trace)
        self.assertEqual(run['system'], json.loads(json.dumps(system)))
        self.assertEqual(mismatches(result, [run['system'], run['frames'][0]['joints_rad']]), [])

    def test_support_and_reaction(self):
        cart, satellite = reference_systems().values()
        home = compute_rnea_inverse_dynamics(cart)
        reach = compute_rnea_inverse_dynamics(cart, cart['configurations']['max_reach'])
        self.assertGreater(home['dynamic_zmp_margin_m'], 0)
        self.assertLess(reach['dynamic_zmp_margin_m'], 0)
        self.assertGreater(reach['tipping_torque_nm'][1], 0)
        omega = compute_rnea_inverse_dynamics(satellite, dq={'left': 1})['base_delta_omega_rad_s']
        self.assertGreater(math.hypot(*omega), 0)
        result = browser('''
          const cart=systems.mobile_manipulator_arm_eye, sat=pose(systems.cubesat_6u_deployable_wings,'stowed');
          const reaction=articulatedReaction(sat,{q:{...sat.q,left:sat.q.left-.01}},.01);
          const model=buildReflexModel(rig,defs), extended=pose(cart,'max_reach');
          const step=stepReflex(model,{},.02,{pose:extended});
          console.log(JSON.stringify([reaction.omega,step.real_rpy_deg,step.channels,articulatedReaction(extended,{},.02,1).channels]));
        ''', rig=sample(3)['rig'])
        for actual, expected in zip(result[0], omega, strict=True):
            self.assertAlmostEqual(actual, expected, places=9)
        self.assertLess(result[1][1], 0)
        self.assertAlmostEqual(result[2]['zmp_xy_m'][0], reach['zmp_xy_m'][0])
        self.assertGreater(result[3]['com_xyz_m'][0], result[2]['com_xyz_m'][0])

    def test_trace_and_director(self):
        system = reference_systems()['mobile_manipulator_arm_eye']
        data = mechanism_channels(system)
        self.assertGreater(data['channels']['regen_overvolt_pct'], 0)
        self.assertGreater(data['channels']['harness_bend_ratio'], 1)
        rig = sample(2)['rig']
        row = dict(t_s=0, real_xyz_m=[0,0,0], **data, clock_skew_ms=-35, sampling_window_ms=10)
        frame = audit_sim_trace(rig, [row])['frames'][0]
        self.assertEqual(frame['channels']['support_polygon_xy_m'], data['channels']['support_polygon_xy_m'])
        for field, bad in [('zmp_xy_m',[1]), ('support_polygon_xy_m',[[1,2]]), ('sampling_window_ms',-1), ('bus_a',[1])]:
            with self.assertRaises(ValueError):
                audit_sim_trace(rig,[dict(t_s=0, real_xyz_m=[0,0,0], channels={field:bad})])
        run = {'rig':dict(rig, system=system)}
        frames = [frame, {'channels':dict(cob_xyz_m=[0,0,.1],tether_tension_n=20,cavitation_ratio=.7)},
                  {'act':dict(rw_momentum_nms=[.01,.01,0]), 'channels':dict(stribeck_spike=1, mtq_dipole_am2=[1,0,0], plume_impingement=.8, eclipse_snap=.5)},
                  {'act':dict(bus_a=50),'channels':dict(gnss_denied=1,harness_bend_ratio=.4)}]
        scenes = browser('console.log(JSON.stringify(input.frames.map(frame=>spatial_ui.compileAutoDirectorScene(input.run,frame,defs))));',run=run,frames=frames)
        for item, scene in zip(frames,scenes,strict=True):
            self.assertFalse(scene['warnings'])
            self.assertEqual(mismatches(compile_auto_director_scene(run,item,catalog()),scene),[])
        ids = {node['id'] for scene in scenes for node in scene['nodes']}
        self.assertTrue({'emi','north','field','zmp','support','joint0','bend','regen','buoy','weight','cavitation','tether','momentum','wall','friction','mtq','plume','snap','denied'} <= ids)

    def test_marine_and_orbital_faults(self):
        result = browser('''
          const spin={rates:[.2,.2,.2]}, sat=buildReflexModel(rig,defs);
          const disabled=stepReflex(sat,spin,.02,{actuator_fault_mask:[false,true,false]});
          const marine=input.boats.map(boat=>{
            const model=buildReflexModel(boat,defs);
            const channels={tether_anchor_xyz_m:[-3,0,.5],tether_tension_n:10,cavitation_ratio:1};
            const next=stepReflex(model,spin,.02,{channels});
            return [model.domain,next.velocity[0],Math.max(...next.u_norm)];
          });
          console.log(JSON.stringify([disabled.act.rw_momentum_nms,marine]));
        ''',rig=sample(5)['rig'],boats=[sample(4)['rig'],dict(sample(4)['rig'],chassis='rov')])
        self.assertEqual(result[0][1],0)
        self.assertNotEqual(result[0][0],0)
        self.assertEqual([item[0] for item in result[1]],['surface','subsurface'])
        for _, speed, thrust in result[1]:
            self.assertLess(speed,0)
            self.assertEqual(thrust,0)

    def test_release(self):
        host = cross_morphology_archetypes()['orbital_servicing_osam_sat']
        child = client_target_cubesat()
        docked = dock_members(create_assembly({'host':host,'client':child},root_member='host'),
                              'port','host','left_gripper','client','cube',[.16,0,.2])
        trace = separation_trace(docked,'port',[1,0,0])
        frames = audit_sim_trace(sample(5)['rig'],trace)['frames']
        initial, final = frames[1], frames[-1]
        self.assertEqual(len(initial['channels']['child_corners_m']),24)
        self.assertEqual(initial['channels']['recoil_impulse_ns'],[-1,0,0])
        child_dx = final['detached_poses']['client']['xyz_m'][0]-initial['detached_poses']['client']['xyz_m'][0]
        self.assertAlmostEqual(child_dx*sum(link['mass_g'] for link in child['links']),
                               -final['real_xyz_m'][0]*sum(link['mass_g'] for link in host['links']))
        self.assertEqual(len(docked['attachments']),1)

    def test_shadow_release(self):
        result = browser('''
          const sensor={kind:'camera',part_id:'eye',mount_xyz_m:[0,0,0]}, box=[[.1,-1,-1],[.2,1,1]];
          const stage={f:{channels:{},real_rpy_deg:[0,0,0]},parts:[sensor],partObjs:[],chassis:{supports:[]},
            partWorld:()=>[0,0,0],span:1,vs:1,realModel:[1,0,0,0,0,1,0,0,0,0,1,0,0,0,0,1]};
          const sectors=()=>spatial_draw.shadowSectors(stage).filter(Boolean).length;
          const clear=sectors();
          stage.articulated={boxes:[['arm',box]]};
          const blocked=sectors();
          stage.articulated=null;
          const restored=sectors();
          stage.f.channels.horizon_deg=0;
          console.log(JSON.stringify([clear,blocked,restored,sectors()]));
        ''')
        self.assertEqual(result,[0,4,0,2])

    def test_timing(self):
        text = '\n'.join(json.dumps(dict(platform_id='test',observed_at_us=1000000+index*100000,
            lat_deg=35+index*.00001,lon_deg=139,alt_m=2,clock_skew_ms=25,sampling_window_ms=10)) for index in range(3))
        timing = log_run(text.encode(),'capture.jsonl')['frames'][0]['channels']
        result = browser('''
          const decoded=client_reconstruct.decodeLog(new TextEncoder().encode(input.text).buffer,'capture.jsonl');
          const frame={real_rpy_deg:[0,0,0],rates:[0,0,1],channels:decoded.exposures[0]};
          const [first,last]=spatial_draw.exposureDirections(frame);
          console.log(JSON.stringify([frame.channels,Math.atan2(last[0][1],last[0][0])-Math.atan2(first[0][1],first[0][0])]));
        ''', text=text)
        self.assertEqual(result[0],timing)
        self.assertAlmostEqual(result[1],.03)

    def test_stage_and_pokes(self):
        result = browser('''
          let meshes=0;
          const renderer=new Proxy({drawMesh:()=>meshes++,upload:(handle,batch)=>{
            if(!batch.data.every(Number.isFinite)) throw Error('invalid geometry'); return handle;
          }},{get:(obj,key)=>obj[key]??(()=>({}))});
          const stage=new scene.Stage(renderer), model=buildReflexModel(rig,defs);
          const live=stepReflex(model,{},.02,{wind_xyz_mps:[1,0,0],impulse_nm:[.001,0,0],gnss_denied:true,actuator_fault_mask:1});
          stage.setRun({rig,frames:[live]},null,defs);
          const cam={eye:[2,2,5],fov:.5,viewH:900,project:point=>({x:point[0]*100,y:point[1]*100,vis:true})};
          const id=rig.parts[0].part_id, part=stage.byId[id].part;
          stage.poke={model,tool:'rail_slide',anchor:'part:'+id};
          stage.setArticulatedPose(pose(systems.mobile_manipulator_arm_eye,'home'));
          stage.update({t:.02,time:.02,cam,layers:{}});
          stage.moveMount(id,part.mount_xyz_m,[0,0,0],8,2,false,cam);
          stage.draw({},null);
          const point=stage.partWorld(id),hit=stage.pick({o:[point[0],point[1],point[2]+1],d:[0,0,-1]},0,0,cam.project);
          console.log(JSON.stringify([meshes,stage.vs,hit,live.u_norm[0],live.signal_state,live.velocity[0],live.rates[0],stage.poke.model.cog_xyz_m,model.cog_xyz_m]));
        ''',rig=sample(2)['rig'])
        self.assertGreater(result[0],1)
        self.assertEqual(result[1],1)
        self.assertIsNotNone(result[2])
        self.assertEqual(result[3:5],[0,'degraded'])
        self.assertGreater(result[5],0)
        self.assertNotEqual(result[6],0)
        self.assertNotEqual(result[7],result[8])
