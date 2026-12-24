"""Spatial contracts across the offline client, renderer, Studio and tool boundary."""

import json
from pathlib import Path
import tempfile
import unittest

from musubi_bench.catalog_loader import catalog
from musubi_bench.snapshot_renderer import render_snapshot
from musubi_bench.spatial_ui import SpatialStream, compile_auto_director_scene, parse_spatial_ui
from musubi_bench.studio_samples import sample
from musubi_bench.studio_store import StudioStore
from musubi_mcp import tools
from tests import test_studio_static_demo as demo


ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / 'python/musubi_bench/ui'
SOURCE = '''# musubi.spatial_ui/1
lens=StrobeLens(lock_hz=$vib.dom_freq_hz, apparent_hz=1.5, gain=200)
arm=ModalDeform(anchor="part:fc-core",freq=$vib.dom_freq_hz,rms=$vib.rms_mps2,lens=lens)
load=EnvelopeShape(kind="sphere",anchor="part:absent",ratio=$ch.load,label="Warning!",bad=8)
box=TextBox("Warning!")
bad=Unknown()
arc=PhaseArc(angle_deg=50)
cone=FrustumField(occluded=true)
note=DrawerSection(kind="note",body="review #1, <b>only</b>")
stage=Scene([load,arm,arc,cone'''
FRAME = dict(t_s=0, real_xyz_m=[0, 0, .5], real_rpy_deg=[0, 0, 0], channels=dict(load=.85),
             vib=dict(dom_freq_hz=84, rms_mps2=4))


class SpatialContract(unittest.TestCase):
    def test_parser_bounds_and_lock(self):
        result = parse_spatial_ui(SOURCE, sample(2)['rig'], FRAME)
        self.assertEqual(result['author_kind'], 'coding_agent')
        self.assertEqual(result['drawer'], ['review #1, <b>only</b>'])
        self.assertEqual(set(result['warnings']), {'UNKNOWN_ANCHOR_FALLBACK', 'TIER0_PROSE_STRIPPED',
                                                   'UNKNOWN_PROPERTY', 'UNKNOWN_PRIMITIVE'})
        load, arm, arc, cone = result['nodes']
        self.assertEqual(load['props'], dict(kind='sphere', anchor='body', ratio=.85, wake=.7))
        self.assertEqual(arm['props']['lens'], dict(lock_hz=84, apparent_hz=1.5, gain=50))
        self.assertEqual([node['props']['wake'] for node in [arc, cone]], [.7, .7])
        self.assertNotIn('Warning!', json.dumps(result))
        self.assertLess((UI/'spatial_ui.js').stat().st_size, 8192)
        for path in UI.iterdir():
            if path.suffix in ('.js', '.html', '.css'):
                self.assertNotIn('UXV', path.read_text())
            if path.suffix == '.js':
                self.assertNotRegex(path.read_text(), r'https?://|/users/|/home/|/private/|cdn\.|unpkg|jsdelivr|(?:eval|Function|import|require)\(|localStorage|indexedDB')

    def test_presentation_and_headless(self):
        with tempfile.TemporaryDirectory() as directory:
            store = StudioStore(directory)
            result = tools.call(ROOT, 'musubi_sim_present', dict(title='Spatial test', trace_json=[FRAME],
                                rig_json=sample(2)['rig'], scene_sui=SOURCE), studio_dir=directory)
            saved = store.get(result['run_id'])
            self.assertEqual(result['spatial_scene'], saved['spatial_scene'])
            self.assertEqual(render_snapshot(saved, view='iso')['spatial_scene'], saved['spatial_scene'])
            self.assertFalse(result['physics_audit']['human_signoff'])
            self.assertEqual(result['physics_audit']['maturity_tier'], 'M3_AGENT_SIM')

    @unittest.skipUnless(demo.NODE, 'Node required')
    def test_stream_parity_and_hostile_input(self):
        chunks = [SOURCE[:70], SOURCE[70:175], SOURCE[175:], '])\n']
        stream = SpatialStream(sample(2)['rig'], FRAME)
        expected = [stream.feed(chunk) for chunk in chunks]
        sources = ['\n'.join([f'eye{index}=SensorEyePip()' for index in range(5)] +
                             ['tracks=RibbonTrack()', 'more=RibbonTrack()'] +
                             [f'p{index}=PokeHandle(kind="mass_hook")' for index in range(40)]),
                   'bad=GhostPose(pose="hello",style="text",human_signoff_checklist=1,maturity_tier="M5")',
                   'bad=EnvelopeShape(ratio=1e999)\n__proto__=constructor()\nfoo=Scene([missing])',
                   'bad=Scene([[[[[[)\nokay=PhaseArc(angle_deg=-45.5)', 'a' * 65537]
        expected += [parse_spatial_ui(source) for source in sources]
        actual = demo.run_node(f"import * as spatial from '{(UI/'spatial_ui.js').as_uri()}';" + '''
          let raw=''; for await (const chunk of process.stdin) raw+=chunk;
          const {chunks,sources,rig,frame}=JSON.parse(raw), feed=spatial.spatialStream(rig,frame);
          console.log(JSON.stringify([...chunks.map(chunk=>feed(chunk)),...sources.map(source=>spatial.parseSpatialUI(source))]));
        ''', dict(chunks=chunks, sources=sources, rig=sample(2)['rig'], frame=FRAME))
        self.assertEqual(actual, expected)
        nodes = actual[len(chunks)]['nodes']
        self.assertEqual(len(nodes), 24)
        self.assertEqual(sum(node['type'] == 'SensorEyePip' for node in nodes), 2)
        self.assertEqual(sum(len(node['props'].get('bands', [])) for node in nodes), 4)
        self.assertNotIn('M5', json.dumps(actual))
        self.assertEqual(actual[-1]['warnings'], ['SIZE_LIMIT'])

    @unittest.skipUnless(demo.NODE, 'Node required')
    def test_overlay_and_sound_gates(self):
        result = demo.run_node(f"import {{sensorWipes}} from '{(UI/'sensor_eye.js').as_uri()}';\n" +
                               f"import {{physicalSynth}} from '{(UI/'audio_synth.js').as_uri()}';\n" +
                               f"import {{Timeline}} from '{(UI/'timeline.js').as_uri()}';" + '''
          let raw=''; for await(const chunk of process.stdin) raw+=chunk;
          const run=JSON.parse(raw), calls=[], levels=[], voices=[];
          const ctx=new Proxy({},{get:(obj,key)=>obj[key]??((...args)=>calls.push([key,...args]))});
          const canvas=()=>({getContext:()=>ctx,addEventListener:()=>{}});
          Object.assign(globalThis,{innerWidth:1440,innerHeight:900,window:globalThis,
            document:{createElement:canvas,addEventListener:()=>{}},AudioContext:class {
              resume(){} suspend(){} createOscillator(){return {connect:gain=>gain,start:()=>voices.push(1),frequency:{setTargetAtTime:()=>{}}};}
              createGain(){return {gain:{setTargetAtTime:value=>levels.push(value)},connect:()=>{}};}
            }});
          const canvases=[canvas(),canvas()], button={setAttribute:()=>{}}, invalidate=()=>{};
          const draw=sensorWipes(canvases,button,invalidate);
          draw([],0,1); const hidden=canvases.every(item=>item.hidden);
          draw([{type:'SensorEyePip',props:{jello:2,streak:50,occluded:1}}],1,1);
          const visible=canvases.map(item=>!item.hidden);
          const timeline=new Timeline(canvas(),{},{});
          timeline.setRun(run,run.frames,1); timeline.setRect({width:600,height:32});
          timeline.draw(1,null,1,[{type:'RibbonTrack',props:{bands:['divergence','vib_spectrum','saturation','link_state']}}]);
          const sound=physicalSynth(button,invalidate);sound(run.frames[25]);const before=voices.length;
          await button.onclick();sound(run.frames[25]);sound(null);
          console.log(JSON.stringify({hidden,visible,before,voices:voices.length,levels,
            text:calls.some(([key])=>key==='fillText'),strip:calls.some(([key])=>key==='drawImage')}));
        ''', sample(2))
        self.assertTrue(result['hidden'] and result['strip'])
        self.assertFalse(result['text'])
        self.assertEqual(result['visible'], [True, False])
        self.assertEqual((result['before'], result['voices']), (0, 4))
        self.assertGreater(max(result['levels']), 0)
        self.assertEqual(result['levels'][-4:], [0]*4)

    @unittest.skipUnless(demo.NODE, 'Node required')
    def test_director_and_stage_geometry(self):
        run, definitions = sample(2), catalog()
        times = [5, 9, 12, 17.4]
        expected = [compile_auto_director_scene(run, run['frames'][round(time*5)], definitions) for time in times]
        for scene, signature in zip(expected, [{'ModalDeform', 'StressRipple'}, {'GhostPose', 'RayBundle', 'EnvelopeShape'},
                                               {'PhaseArc', 'CylinderGauge'}, {'SensorEyePip', 'FrustumField'}], strict=True):
            self.assertTrue(signature <= {node['type'] for node in scene['nodes']})
            self.assertEqual(scene['author_kind'], 'auto_director')
            self.assertEqual(scene['warnings'], [])
        actual = demo.run_node(f"import {{Stage}} from '{(UI/'scene.js').as_uri()}';\n" +
                               f"import {{wakeAlpha}} from '{(UI/'spatial_draw.js').as_uri()}';" + '''
          let raw=''; for await (const chunk of process.stdin) raw+=chunk;
          const {run,definitions,times}=JSON.parse(raw), batches=[];
          const renderer=new Proxy({upload:(handle,batch)=>{
            if(handle===stage?.spatialLines || handle===stage?.spatialFaces) {
              if(!batch.data.every(Number.isFinite)) throw Error('non-finite vertex');
              batches.push(batch.n);
            }
            return handle;
          }},{get:(obj,key)=>obj[key]??(()=>({}))});
          let stage; stage=new Stage(renderer);stage.setRun(run,null,definitions);
          const layers={ghost:true}, cam={eye:[3,2,10],fov:.5,viewH:900};
          const scenes=times.map(time=>{
            const before=batches.length;
            stage.update({t:time,time,cam,layers}); stage.draw(layers,null);
            if(batches.length===before) throw Error('no geometry');
            return stage.spatial;
          });
          console.log(JSON.stringify({scenes,alpha:[wakeAlpha(.69),wakeAlpha(.85),wakeAlpha(1)]}));
        ''', dict(run=run, definitions=definitions, times=times))
        self.assertEqual(actual['scenes'], expected)
        self.assertEqual(actual['alpha'][::2], [0, 1])
        self.assertAlmostEqual(actual['alpha'][1], .5)
