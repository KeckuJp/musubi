"""Cross-surface simulation, replay and calm-stage contracts."""

import base64
from contextlib import redirect_stdout
from copy import deepcopy
import io
import json
from pathlib import Path
import re
import struct
import sys
import tempfile
import unittest
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'python'))
from musubi_bench import cli
from musubi_bench.byop_trace import audit_flip_on_takeoff, audit_sim_trace, build_physics_spec
from musubi_bench.catalog_loader import catalog
from musubi_bench.iteration_report import _replay_metrics_and_score
from musubi_bench.rigid_body_6dof import PHYSICS_FIDELITY_6DOF
from musubi_bench.sitl_harness import run_sitl_verification
from musubi_bench.studio_replay import log_run
from musubi_bench.studio import Studio
from musubi_bench.studio_samples import sample
from musubi_bench.studio_store import StudioStore
from musubi_mcp import tools
from tests import test_studio_static_demo as demo
from tests.bench.test_musubi_bench import request
from tests.bench.test_p13_rigid_body_6dof import rov_rig
from tests.bench.test_phase11_cad_and_sitl import quad

UI = ROOT / 'python/musubi_bench/ui'
POSE = dict(t_s=0., real_xyz_m=[0., 0., .5], real_rpy_deg=[1., 2., 3.])


class Exchange(unittest.TestCase):
    def setUp(self):
        self.rig = sample(2)['rig']

    def test_auto_and_export_all_domains(self):
        for rig in [sample(index)['rig'] for index in range(2, 6)] + [rov_rig()]:
            with self.subTest(chassis=rig['chassis']):
                spec = build_physics_spec(rig)
                self.assertEqual(spec['schema'], 'musubi.physics_spec/1')
                self.assertGreater(spec['mass_kg'], 0)
                self.assertIn('cog', spec['valid_anchors'])
                self.assertEqual(len(spec['actuators']), len(spec['allocation_matrix'][0]))
                card = run_sitl_verification(rig, duration_s=5.)
                self.assertEqual(card['physics_fidelity'], PHYSICS_FIDELITY_6DOF)
                for pose in card['run']['frames']:
                    self.assertEqual(len(pose['act']['u_norm']), len(spec['actuators']))
                    self.assertGreater(pose['act']['bus_v'], 0.)
                    self.assertEqual(len(pose['vib']['bands_mps2']), 3)
                json.dumps(card['run']['frames'], allow_nan=False)

    def test_auto_vtol_preserves_rigid_screening_result(self):
        rig = dict(quad(), chassis='vtol')
        auto = run_sitl_verification(rig, duration_s=40.)
        rigid = run_sitl_verification(rig, duration_s=40., physics_mode='rigid_body_6dof')
        self.assertEqual(auto['physics_fidelity'], PHYSICS_FIDELITY_6DOF)
        self.assertEqual(auto['metrics'], rigid['metrics'])
        self.assertFalse(auto['closed_loop_passed'])
        self.assertEqual(len(auto['run']['frames'][0]['act']['u_norm']), len(build_physics_spec(rig)['actuators']))

    def test_flip_is_read_only(self):
        params = {'AHRS_ORIENTATION': 8, 'ATC_RAT_RLL_P': .125}
        before = deepcopy((params, self.rig))
        audit = audit_flip_on_takeoff(self.rig, params)
        self.assertEqual(audit['verdict'], 'NO_GO')
        self.assertIn('pitch', audit['inverted_axes'])
        self.assertEqual(before, (params, self.rig))
        definitions = deepcopy(catalog())
        for rotor in definitions['chassis_defs']['quadrotor']['rotors']:
            rotor['dir'] *= -1
        self.assertIn('yaw', audit_flip_on_takeoff(self.rig, {}, definitions)['inverted_axes'])

    def test_momentum_and_saturation_report(self):
        rig = sample(5)['rig']
        trace = audit_sim_trace(rig, [POSE,dict(POSE,t_s=.1,act={'rw_momentum_nms':[4.,0.,0.]})])
        self.assertEqual(trace['frames'][1]['act']['rw_momentum_nms'],[.05,0.,0.])
        metrics = _replay_metrics_and_score(trace, rig, {'summary':dict(error_count=0,warn_count=0)})[2]
        self.assertAlmostEqual(metrics['motor_saturation_pct'],100/3)

    def test_envelopes_and_provenance(self):
        single = audit_sim_trace(self.rig, dict(POSE, schema='musubi.sim_trace/1'))
        self.assertEqual(single['frames'][0]['real_rpy_deg'], POSE['real_rpy_deg'])
        row = dict(POSE, act=dict(u_norm=[1.2,.2,.4,.5], thrust_n=[99,0,0,0]),
                   vib=dict(rms_mps2=.3, bands_mps2=[0,.3,0]), channels={'motor.temp':[1,2]},
                   joints_rad={'arm':.1}, joint_torque_pct={'arm':20},
                   detached_poses={'arm':dict(xyz_m=[0,0,0],rpy_deg=[1,2,3])},
                   ekf=dict(belief_xyz_m=[1,0,0], belief_rpy_deg=[0,0,0], cov_xyz_m2=[1,2,3], nis_max=1),
                   closed_loop=True, temporal_delay_ms=0)
        jump = dict(POSE, t_s=.01, real_xyz_m=[100,0,0])
        result = audit_sim_trace(self.rig, '\n'.join(map(json.dumps, [row,jump])))
        self.assertEqual({item['code'] for item in result['warnings']},
                         {'ACTUATOR_CEILING_EXCEEDED','KINEMATIC_DISCONTINUITY','IDEAL_ZERO_LATENCY_WARN'})
        pose = result['frames'][0]
        self.assertEqual(pose['act']['sat_pct'], 25.)
        self.assertEqual(pose['act']['u_norm'][0], 1.)
        self.assertEqual(row['act']['u_norm'][0], 1.2)
        self.assertEqual(pose['channels'], row['channels'])
        self.assertEqual(result['maturity_tier'], 'M3_AGENT_SIM')
        trusted = audit_sim_trace(self.rig, [POSE,dict(jump,impulse=True)], correlated_evidence=True)
        self.assertTrue(trusted['passed'])
        self.assertEqual(trusted['maturity_tier'], 'M4_CORRELATED')
        self.assertFalse(trusted['human_signoff'])

    def test_reject_invalid_or_approval_claims(self):
        for payload in ([], [POSE,POSE], dict(POSE, schema='unknown'), dict(frames=[POSE], human_signoff=True), dict(POSE,maturity_tier='M5'),
                        dict(POSE,t_s=float('nan')), dict(POSE,real_rpy_deg=[0,0,999]), dict(POSE,act={'u_norm':[1]}),
                        dict(POSE,channels={'a':[float('inf')]}), dict(POSE,vib={'rms_mps2':-1})):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                audit_sim_trace(self.rig, payload)

    def test_http_round_trip(self):
        engine = Studio()
        self.addCleanup(engine.close)
        status, _, spec = request(engine, 'GET', '/api/v1/sim-export')
        self.assertEqual(status, 200)
        self.assertEqual(spec['schema'], 'musubi.sim_export/1')
        options = dict(title='Preview', trace_json=[POSE])
        status, _, result = request(engine, 'POST', '/api/v1/sim-present', options)
        self.assertEqual(status, 200)
        self.assertEqual(result['run_id'],engine.store.get()['run_id'])
        self.assertEqual(request(engine,'POST','/api/v1/sim-present',dict(options,correlated_evidence=True))[0],400)

    def test_store_cli_and_mcp(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StudioStore(directory)
            start = store.get()['run_id']
            result = tools.call(ROOT, 'musubi_sim_export', {}, studio_dir=directory)
            self.assertEqual(ElementTree.fromstring(result['mjcf_xml']).tag,'mujoco')
            self.assertEqual(ElementTree.fromstring(result['ros2_urdf']).tag,'robot')
            self.assertIn('$ch.',result['spatial_ui_prompt'])
            options = dict(title='Preview',trace_json=[POSE],scene_sui='point')
            dry = tools.call(ROOT,'musubi_sim_present',dict(options,save_in_studio=False),studio_dir=directory)
            self.assertIsNone(dry['run_id'])
            self.assertEqual(store.get()['run_id'],start)
            with self.assertRaises(ValueError):
                store.sim_present('Preview',[POSE],scene_sui='あ'*22000)
            saved = tools.call(ROOT,'musubi_sim_present',options,studio_dir=directory)
            self.assertEqual(store.get()['run_id'],saved['run_id'])
            self.assertEqual(store.get()['spatial_scene_sui'],'point')
            path = Path(directory)/'trace.json'
            path.write_text(json.dumps([POSE]))
            for args in (['--sim-export','--run-id',start], ['--sim-present',str(path)]):
                with redirect_stdout(io.StringIO()) as output:
                    self.assertEqual(cli.main(['--studio-dir',directory,*args]),0)
                self.assertTrue(json.loads(output.getvalue()))


@unittest.skipUnless(demo.NODE, 'Node required for browser contract')
class Browser(unittest.TestCase):
    def test_offline_exchange(self):
        script = """
        let raw=''; for await (const chunk of process.stdin) raw+=chunk;
        const {rigs,defs,pose}=JSON.parse(raw);
        const run={run_id:'seed',rig:rigs[0]}, state={asset_catalog:defs,active_run:run,active_run_id:'seed',revision:1,runs:[run]};
        globalThis.document={querySelector:()=>({getAttribute:()=> 'bundle'})};
        let loads=0;
        globalThis.fetch=async ()=>({ok:true,json:async()=>{loads++;return {runs:{seed:run},state};}});
        """ + f"const {{api}}=await import('{demo.API}');\n" + """
        const matrices=[];
        for (const rig of rigs) {
          const result=await api.simPresent({title:'Preview',trace_json:[pose],rig_json:rig});
          const exported=await api.simExport(result.run_id);
          matrices.push(exported.physics_spec.allocation_matrix);
        }
        console.log(JSON.stringify({loads,matrices}));
        """
        rigs = [sample(index)['rig'] for index in range(2,6)] + [rov_rig()]
        result = demo.run_node(script,dict(rigs=rigs,defs=catalog(),pose=POSE))
        self.assertEqual(result['loads'],1)
        for rig,matrix in zip(rigs,result['matrices'],strict=True):
            self.assertEqual(demo.mismatches(build_physics_spec(rig)['allocation_matrix'],matrix),[],rig['chassis'])

    def test_kernel_and_rotations(self):
        kernel = UI/'reflex_kernel.js'
        self.assertLessEqual(kernel.stat().st_size, 20480)
        self.assertNotRegex(kernel.read_text(),r'UXV|https?://|fetch|EventSource|XMLHttpRequest|WebSocket|sendBeacon|localStorage|indexedDB|(?:import|require|eval|Function)\(')
        rig = sample(2)['rig']
        script = f"import * as kernel from '{kernel.as_uri()}';\n" + """
        let raw = ''; for await (const chunk of process.stdin) raw += chunk;
        const {rig,defs} = JSON.parse(raw), model = kernel.buildReflexModel(rig,defs);
        const axes = Array.from({length:24},(_,index)=>kernel.auditFlipOnTakeoffJs(rig,index,model).inverted_axes);
        const frames = kernel.synthesizeReflexFrames(rig,defs);
        console.log(JSON.stringify({model,axes,frames}));
        """
        result = demo.run_node(script,dict(rig=rig,defs=catalog()))
        spec = build_physics_spec(rig)
        for key in ('mass_kg','inertia_kgm2','cog_xyz_m','allocation_matrix'):
            self.assertEqual(demo.mismatches(spec[key],result['model'][key]),[],key)
        self.assertEqual(result['axes'],[audit_flip_on_takeoff(rig,{'SENS_BOARD_ROT':index})['inverted_axes'] for index in range(24)])
        self.assertEqual(len(result['frames']),60)
        self.assertGreater(max(abs(row['real_rpy_deg'][0]) for row in result['frames']),.01)
        self.assertGreater(result['frames'][-1]['vib']['rms_mps2'],0)

    def test_binary_attitude_parity(self):
        ulog = (demo.ulog({},fixes=2) + demo.ulog_msg(b'F',b'vehicle_attitude:uint64_t timestamp;float[4] q;')
                + demo.ulog_msg(b'A',struct.pack('<BH',0,2)+b'vehicle_attitude')
                + demo.ulog_msg(b'D',struct.pack('<HQ4f',2,4100000,.9,.2,.3,.1)))
        dense = demo.dataflash({},fixes=1) + b''.join(b'\xa3\x95\x42'+struct.pack('<Qfff',2000000+index*1000,(-1)**index,2.,90.)
                                                   for index in range(1,2501))
        dense += b'\xa3\x95\x41'+struct.pack('<QBBiii',4500000,0,3,-334999990,1511000000,1200)
        logs = {'a.tlog':demo.tlog({}), 'b.bin':demo.dataflash({}), 'c.ulg':ulog, 'dense.bin':dense}
        browser = demo.run_node(demo.LOG_SCRIPT,dict(logs={key:base64.b64encode(data).decode() for key,data in logs.items()},
                                                    catalog=catalog(),current=None))
        for name,data in logs.items():
            with self.subTest(name=name):
                poses = log_run(data,name)['frames']
                self.assertTrue(any(row['real_rpy_deg'][0] for row in poses))
                if name == 'dense.bin':
                    self.assertEqual(len(poses),2048)
                for key in ('t_s','real_xyz_m','real_rpy_deg','ghost_rpy_deg'):
                    self.assertEqual(demo.mismatches([row[key] for row in poses],
                                                     [row[key] for row in browser[name]['run']['frames']])[:3],[],key)

    def test_calm_rect_and_chips(self):
        main = (UI/'main.js').read_text()
        css = (UI/'styles.css').read_text()
        def extent(panel, edge):
            rule = re.search(r'body\.calm-stage #'+panel+r' \{([^}]+)',css)[1]
            return sum(int(re.search(field+r': (\d+)px',rule)[1]) for field in (edge,'height'))
        rects = dict(topbar=dict(bottom=extent('topbar','top')),timeline=dict(top=900-extent('timeline','bottom')),rail={},card={})
        code = '\n'.join(re.search('function '+name+r'\(W, H\) \{.*?\n\}',main,re.S)[0] for name in ('safeRect','buildLabels'))
        result = demo.run_node(code+"""
        let raw=''; for await (const chunk of process.stdin) raw+=chunk;
        const rects=JSON.parse(raw), stage={realModel:true,partWorld:()=>[0,0,0]}, viewLayers=()=>({});
        const S={calmMode:true,run:{verdict:'NOMINAL'}}, partById=()=>({label:'A very long anomaly title'}), statusAt=()=> 'warn';
        const nominal=buildLabels(1440,900); S.run.verdict='ISSUES_FOUND'; const silent=buildLabels(1440,900);
        S.hover={type:'part',id:'sensor'};
        console.log(JSON.stringify([safeRect(1440,900),nominal,silent,buildLabels(1440,900)]));
        """,rects)
        self.assertGreaterEqual(result[0]['w']*result[0]['h'],.9*1440*900)
        self.assertEqual(result[1:3],[[],[]])
        self.assertLessEqual(len(result[3][0]['text']),18)
