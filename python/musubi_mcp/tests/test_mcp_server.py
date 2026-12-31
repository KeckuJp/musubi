import io
import json
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from musubi_bench.log_samples import ULOG_MAGIC, tlog_frame
from musubi_bench.studio_samples import sample_id
from musubi_mcp import server, tools

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
CIVIL = ("depth_m,temp_c,salinity_psu,pressure_dbar,conductivity_s_m,sound_speed_m_s,qc_flag\n"
         "2,15,34,2,4,1500,good\n")
INIT = {"protocolVersion": server.VERSION, "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}}


def request(method, params=None, ident=1):
    return {"jsonrpc": "2.0", "id": ident, "method": method, "params": params or {}}


def lines(messages):
    return b"".join(json.dumps(m).encode() + b"\n" for m in messages)


def handshake():
    return [request("initialize", INIT), {"jsonrpc": "2.0", "method": "notifications/initialized"},
            request("tools/list", ident=2), request("tools/call", {"name": "musubi_list_capabilities"},
                                                    ident=3)]


class ProtocolTest(unittest.TestCase):
    def check_session(self, output):
        init, listing, result = map(json.loads, output.splitlines())
        self.assertEqual([init["id"], listing["id"], result["id"]], [1, 2, 3])
        self.assertEqual(init["result"]["protocolVersion"], "2024-11-05")
        self.assertEqual({t["name"] for t in listing["result"]["tools"]}, set(tools.TOOLS))
        self.assertEqual(len(listing["result"]["tools"]), 33)
        self.assertLessEqual({'musubi_sim_export','musubi_sim_present'}, set(tools.TOOLS))
        self.assertEqual(json.loads(result["result"]["content"][0]["text"])["observation"],
                         "VerticalProfile")

    def test_in_memory_handshake(self):
        output = io.BytesIO()
        server.serve(ROOT, io.BytesIO(lines(handshake())), output)
        self.check_session(output.getvalue())

    def test_subprocess_stdio(self):
        proc = subprocess.run([sys.executable, "-B", "-m", "musubi_mcp.server",
                               "--repo-root", str(ROOT)], input=lines(handshake()), capture_output=True,
                              timeout=10, check=True, cwd=ROOT,
                              env=dict(os.environ, PYTHONPATH=str(ROOT / "python")))
        self.assertEqual(proc.stderr, b"")
        self.check_session(proc.stdout)

    def test_invalid_frame_recovery(self):
        output = io.BytesIO()
        data = b"a" * (server.MAX_FRAME + 8) + b"\n{\nNaN\n" + lines([request("ping")])
        server.serve(ROOT, io.BytesIO(data), output)
        oversized, invalid, nan, pong = map(json.loads, output.getvalue().splitlines())
        self.assertEqual([r["error"]["code"] for r in (oversized, invalid, nan)],
                         [-32600, -32700, -32700])
        self.assertEqual(pong["result"], {})

    def test_errors_and_notifications(self):
        session = server.Session(ROOT)
        self.assertIn("error", session.handle(request("tools/list")))
        for msg in handshake()[:2]:
            session.handle(msg)
        for msg, code in [(request("missing"), -32601), (request("tools/call"), -32602),
                          (request("tools/call", {"name": "missing"}), -32602),
                          (request("ping", [1]), -32602), (request("ping", ident=True), -32600)]:
            self.assertEqual(session.handle(msg)["error"]["code"], code)
        self.assertIsNone(session.handle({"jsonrpc": "2.0", "method": "tools/call"}))
        with patch.object(server, "call", side_effect=RuntimeError("internal detail")):
            response = session.handle(handshake()[-1])
            self.assertEqual(response["error"], {"code": -32603, "message": "Internal error"})


class ToolTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "checkout"
        scripts = self.root / "scripts"
        scripts.mkdir(parents=True)
        for script in ("musubi_adapter_init.py", "ocean_profile_bridge.py"):
            shutil.copyfile(ROOT / "scripts" / script, scripts / script)
        self.session = server.Session(self.root)
        for msg in handshake()[:2]:
            self.session.handle(msg)

    def invoke(self, tool_name, **args):
        return self.session.handle(request("tools/call", {"name": "musubi_" + tool_name,
                                                         "arguments": args}))["result"]

    def success(self, tool_name, **args):
        result = self.invoke(tool_name, **args)
        self.assertFalse(result.get("isError"), result)
        return json.loads(result["content"][0]["text"])

    def rejected(self, tool_name, **args):
        self.assertTrue(self.invoke(tool_name, **args)["isError"], (tool_name, args.keys()))

    def test_simulation_exchange(self):
        spec = self.success('sim_export')['physics_spec']
        self.assertIn('rotor:0', spec['valid_anchors'])
        pose = dict(t_s=0, real_xyz_m=[0, 0, .5])
        result = self.success('sim_present', title='Preview', trace_json=[pose], save_in_studio=False)
        self.assertIsNone(result['run_id'])
        self.rejected('sim_present', title='Preview', trace_json=dict(frames=[pose], human_signoff=True))
        self.rejected('sim_export', rig_path='../outside.json')

    def test_assembly_replay(self):
        from musubi_bench.system_assembly import create_assembly, client_target_cubesat
        a = create_assembly({"a": client_target_cubesat(), "b": client_target_cubesat()})
        args = dict(assembly_json=json.dumps(a))
        dock = dict(operation="dock", attachment_id="port", parent_member="a", parent_link="cube",
                    child_member="b", child_link="cube", origin_xyz_m=[1, 0, 0])
        result = self.success("evaluate_system_assembly", **args, events_json=json.dumps([dock]))
        self.assertEqual(result["drc"]["samples"][0]["mass_g"], 8000)
        self.assertIn("base_reaction_wrench", result["rnea"])
        self.assertEqual(result["maturity"]["achieved_stage"], "M1_SCHEMA_VALID")
        events = [dock, dict(operation="separate", attachment_id="port")]
        result = self.success("evaluate_system_assembly", **args, events_json=json.dumps(events))
        self.assertEqual([e["revoked_generations"] for e in result["events"]], [[1], [2]])
        self.assertEqual(result["drc"]["samples"][0]["mass_g"], 4000)
        self.rejected("evaluate_system_assembly", **args, events_json=json.dumps([dock, dock]))
        for evidence in (dict(assembly_digest=a["assembly_digest"], is_release_authorized=True),
                         dict(assembly_digest="0" * 64)):
            self.rejected("evaluate_system_assembly", **args, evidence_json=json.dumps(evidence))

    def test_inverse_dynamics(self):
        from musubi_bench.mechanism_graph import reference_systems
        system = reference_systems()["cubesat_6u_deployable_wings"]
        q = system["configurations"]["deployed"]
        args = dict(system_json=json.dumps(system), duty_profile_json='{"cycle_s":60}',
                    state_json=json.dumps({"q":q}))
        result = self.success("evaluate_inverse_dynamics", **args)
        self.assertTrue(result["human_review_required"])
        self.assertEqual(result["rnea"]["joint_generalized_forces"], q)
        self.assertEqual(result["mission_erc"]["eclipse_dod"], 0)
        samples = [dict(t_s=0, q=q, dq=q, ddq=q, sim_joint_torques=q,
                        sim_com_xyz_m=result["rnea"]["com_xyz_m"])]
        result = self.success("evaluate_inverse_dynamics", **args, sim_samples_json=json.dumps(samples))
        self.assertEqual(result["external_simulation"]["fidelity_verdict"], "MATCH")

    def test_mechanism_supply_and_tlm(self):
        from musubi_bench.mechanism_graph import reference_systems
        system = json.dumps(reference_systems()["cubesat_6u_deployable_wings"])
        result = self.success("evaluate_system_drc", system_json=system, transition_steps=1)
        self.assertEqual(len(result["samples"]), 3)
        swap = self.success("evaluate_hbom_swap", system_json=system, instance_id="battery",
                            hbom_json=json.dumps({"components": [{"instance_id": "battery"}]}),
                            replacement_json='{"capacity_wh":20}', mission_json='{"cycles":100}')
        self.assertEqual(swap["physics"]["after"]["eclipse_dod"], .6)
        self.assertEqual(swap["delta_qualification_tests"], ["cycles"])
        self.assertTrue(swap["advisory_only"])
        tlm = self.success("import_c2a_tlm", text="name,type,offset\ntemp,uint16_t,0")
        self.assertTrue(tlm["binary_conformance"]["passed"])
        self.rejected("import_c2a_tlm", text="name,type,packet_type\nx,u8,TC")
        self.rejected("evaluate_system_drc", system_json="{}")

    def test_studio_round_trip_and_verification(self):
        with tempfile.TemporaryDirectory(prefix="space ' here") as tmp, patch.dict(os.environ, MUSUBI_STUDIO_DIR=tmp):
            catalog = self.success("list_uxv_assets")
            self.assertGreaterEqual(len(catalog["chassis"]), 20)
            self.assertGreaterEqual(len(catalog["parts"]), 95)
            self.assertFalse((Path(tmp) / "index.json").exists())
            parts = [dict(part_id="computer", kind="compute_box", mount_xyz_m=[0, 0, .2]),
                     dict(part_id="imu", kind="imu", mount_xyz_m=[0, 0, .2], mount_rpy_deg=[0, 0, 90])]
            result = self.success("compose_uxv", name="Rover", chassis="ugv", parts_json=json.dumps(parts))
            for term in ("overlaps", "sideways", "wiring"):
                self.assertIn(term, str(result["warnings"]))
            rig = json.loads((Path(tmp) / "rig.json").read_text())
            self.assertEqual(rig["rig_id"], result["rig_id"])
            pose = dict(t_s=0, real_xyz_m=[0, 0, 1], ghost_xyz_m=[0, 0, 1])
            poses = [pose, dict(pose, t_s=3, ghost_xyz_m=[0, 0, 30])]
            result = self.success("record_run", title="Trial", frames_json=json.dumps(poses), baseline_run_id=sample_id(1))
            self.assertEqual(result["verdict"], "ISSUES_FOUND")
            self.assertEqual([e["kind"] for e in result["events"]], ["SILENCE_WINDOW", "SAFETY_CAGE_BLOCK"])
            self.assertEqual(result["events"][-1]["xyz_m"][2], 22.)
            for run_id, expected in ((result["run_id"], 1), (sample_id(1), 0), (sample_id(2), 1)):
                report = self.success("inspect_run", run_id=run_id)
                self.assertIn("read-only", report["agent_brief"])
                proc = subprocess.run(report["verify_command"], cwd=ROOT, shell=True, capture_output=True)
                self.assertEqual(proc.returncode, expected)
                self.assertEqual(json.loads(proc.stdout)["verdict"], report["verdict"])
            self.assertEqual(self.success("inspect_run")["run_id"], result["run_id"])
            self.rejected("record_run", title="Bad", frames_json=json.dumps([pose, pose]))
            self.rejected("record_run", title="Bad", frames_json=json.dumps([dict(pose, t_s=0, guard_blocked="no")]))
            self.rejected("record_run", title="Bad", frames_json=json.dumps([pose]), baseline_run_id="../x")
            self.rejected("compose_uxv", name="Bad", chassis="ugv", parts_json=json.dumps(parts + parts))
            self.rejected("compose_uxv", name="Bad", chassis="ugv", parts_json=json.dumps(parts),
                          safety_cage_json='{"max_speed_mps": NaN}')
            self.assertEqual(self.success("inspect_run")["run_id"], result["run_id"])

    def test_closed_loop_tools_and_notes(self):
        self.session.studio_dir = self.root / "bench space"
        first = self.success("export_rig_config",target="ardupilot",run_id=sample_id(1))
        audit = self.success("audit_fc_params",param_text=first["content"],run_id=sample_id(1))
        self.assertEqual((audit["passed"],audit["detected_stack"]), (True,"ardupilot"))
        self.assertNotIn("run_id",audit)
        issue = self.success("audit_fc_params",param_text="GPS_POS2_Y -0.052",record_in_studio=True)
        inspected = self.success("inspect_run",run_id=issue["run_id"],field_note="Swapped mast",part_id="gnss-right",t_s=.2)
        self.assertIn("## Builder field notes",inspected["agent_brief"])
        self.assertIn("Swapped mast",inspected["agent_brief"])
        self.assertEqual(inspected["pre_arm"]["status"],"NO_GO")
        self.rejected("audit_fc_params",param_text="FENCE_ENABLE 0",record_run=False,record_in_studio=True)
        self.rejected("export_rig_config",target="missing")
        self.rejected("inspect_run",part_id="missing")
        raw = b"source,lat_deg,lon_deg,alt_m\ngps,0,0,1\ngps,0,0,4\n"
        path = self.session.studio_dir / "bench capture.csv"
        path.write_bytes(raw)
        run = self.success("analyze_flight_log",path=path.name,baseline_run_id=sample_id(1))
        self.assertEqual(run["iteration_diff"]["from_run_id"],sample_id(1))
        self.assertEqual(self.success("inspect_run")["rig"]["rig_id"],"survey-2")
        (self.root / "log.csv").write_bytes(raw)
        run = self.success("analyze_flight_log",path="log.csv",bind_current_rig=False)
        self.assertEqual(self.success("inspect_run",run_id=run["run_id"])["rig"]["authored_by"],"log")

    def test_headless_drc_round_trip(self):
        self.session.studio_dir = self.root / "drc session"
        rules = ["rotor_mount_clearance", "mass_cog_thrust", "bus_port_conflict", "frame_param_completeness",
                 "sensor_fov_occlusion", "compass_magnetic_keepout"]
        report = self.success("run_drc", run_id=sample_id(1))
        self.assertEqual((report["schema"], report["passed"], report["exit_code"]), ("musubi.uxv.drc/1", True, 0))
        self.assertEqual([r["rule_id"] for r in report["rules"]], rules)
        self.assertEqual(report, self.success("inspect_run", run_id=sample_id(1))["drc_report"])
        self.assertEqual(self.success("run_drc")["rig_id"], self.success("inspect_run")["rig"]["rig_id"])
        exported = self.success("export_rig_config", target="px4", run_id=sample_id(1))
        audited = self.success("run_drc", run_id=sample_id(1), param_text=exported["content"])
        self.assertTrue(audited["passed"])
        self.assertEqual(audited["rules"][3]["metrics"]["detected_stack"], "px4")
        drift = self.success("run_drc", run_id=sample_id(1), param_text="SENS_BOARD_ROT 6\nEKF2_GPS_POS_Y 0.052")
        self.assertFalse(drift["passed"])
        self.assertEqual({v["code"] for v in drift["violations"]}, {"DRC_PARAM_MISMATCH"})
        patch = self.success("export_rig_config", target="px4_patch", run_id=sample_id(1))
        self.assertTrue(patch["content"].startswith("# Musubi Studio Safe QGC Parameter Patch (PX4)\n"))
        self.assertEqual(patch["filename"], "quadrotor-rev1-qgc-diff.params")
        rig = self.success("inspect_run", run_id=sample_id(1))["rig"]
        battery = next(p for p in rig["parts"] if p["part_id"] == "battery")
        battery["mount_xyz_m"] = [-.11, .1, .1]
        (self.root / "rig-drc.json").write_text(json.dumps(rig))
        moved = self.success("run_drc", rig_path="rig-drc.json")
        self.assertFalse(moved["passed"])
        keepout = moved["rules"][5]
        self.assertEqual((keepout["rule_id"], keepout["status"]), ("compass_magnetic_keepout", "fail"))
        self.assertIn("gnss-left", keepout["affected_parts"])
        for args in (dict(rig_path="../rig-drc.json"), dict(rig_path=str(self.root / "rig-drc.json")),
                     dict(rig_path="rig-drc.txt"), dict(rig_path="missing.json"),
                     dict(rig_path="rig-drc.json", run_id=sample_id(1)), dict(run_id="../x"),
                     dict(run_id=sample_id(1), param_text=""), dict(run_id=sample_id(1), param_text="NOT A ROW"),
                     dict(run_id=sample_id(1), extra=True)):
            self.rejected("run_drc", **args)

    def test_reconstruct_rig_from_params_and_log(self):
        self.session.studio_dir = self.root / "recon session"
        text = "SYS_AUTOSTART 4001\nSENS_BOARD_ROT 4\nGPS_1_CONFIG 201\nEKF2_GPS_POS_X -0.04\nEKF2_GPS_POS_Z -0.12\n"
        preview = self.success("reconstruct_rig", param_text=text, save_in_studio=False)
        self.assertEqual((preview["chassis"], preview["detected_stack"], preview["saved_in_studio"]),
                         ("quadrotor", "px4", False))
        self.assertIsNone(preview["run_id"])
        self.assertFalse((self.session.studio_dir / "index.json").exists())
        saved = self.success("reconstruct_rig", param_text=text)
        self.assertTrue(saved["saved_in_studio"])
        self.assertEqual(saved["revision_num"], 1)
        self.assertEqual(self.success("inspect_run")["run_id"], saved["run_id"])
        self.assertEqual(json.loads((self.session.studio_dir / "rig.json").read_text())["rig_id"], saved["rig_id"])
        fc = next(p for p in saved["rig"]["parts"] if p["part_id"] == "fc-core")
        self.assertEqual(fc["mount_rpy_deg"], [0, 0, 180])
        self.assertTrue(saved["drc_report"]["passed"], saved["drc_report"]["violations"])
        self.assertTrue(saved["param_audit"]["passed"])
        (self.root / "bench.params").write_text(text)
        from_file = self.success("reconstruct_rig", path="bench.params", save_in_studio=False)
        self.assertEqual(from_file["rig"]["parts"], preview["rig"]["parts"])

        def param(name, value):
            key = (b"int32_t " if isinstance(value, int) else b"float ") + name.encode()
            raw = struct.pack("<i" if isinstance(value, int) else "<f", value)
            return struct.pack("<Hc", len(key) + 5, b"P") + bytes([len(key)]) + key + raw

        header = ULOG_MAGIC + b"\x01" + struct.pack("<Q", 0)
        (self.root / "flight.ulg").write_bytes(header + param("SYS_AUTOSTART", 4001) + param("SENS_BOARD_ROT", 4)
                                               + param("EKF2_GPS_POS_X", -.04) + param("EKF2_GPS_POS_Z", -.12))
        from_log = self.success("reconstruct_rig", path="flight.ulg", save_in_studio=False)
        self.assertEqual((from_log["parameter_count"], from_log["chassis"]), (4, "quadrotor"))
        gnss = next(p for p in from_log["rig"]["parts"] if p["part_id"] == "gnss-primary")
        self.assertEqual(gnss["mount_xyz_m"], [-.04, 0, .12])
        frames = [tlog_frame(22, i, 0, struct.pack("<fHH16sB", value, 2, i, name, 6))[8:]
                  for i, (name, value) in enumerate(((b"SYS_AUTOSTART", 4001.), (b"SENS_BOARD_ROT", 4.)))]
        (self.root / "serial.mavlink").write_bytes(b"".join(frames))
        from_stream = self.success("reconstruct_rig", path="serial.mavlink", save_in_studio=False)
        self.assertEqual((from_stream["parameter_count"], from_stream["chassis"]), (2, "quadrotor"))
        (self.root / "empty.ulg").write_bytes(header)
        (self.root / "notes.txt").write_text(text)
        for args in (dict(), dict(param_text=text, path="bench.params"), dict(path="notes.txt"),
                     dict(path="empty.ulg"), dict(path="../bench.params"), dict(path="/nonexistent/bench.params"),
                     dict(param_text=text, save_in_studio="yes"), dict(param_text="NOT A ROW"),
                     dict(param_text=text, extra=True)):
            self.rejected("reconstruct_rig", **args)

    def test_capture_file_boundaries_and_anchored_io(self):
        self.session.studio_dir = self.root.parent / "separate session"
        # Use the physical checkout path on macOS, where the temporary path can have a system alias.
        self.session.studio_dir.mkdir()
        sub = self.session.studio_dir / "captures"
        sub.mkdir()
        fix = sub / "gps.jsonl"
        fix.write_text('{"source":"gps","lat_deg":1,"lon_deg":0,"alt_m":0}')
        self.assertEqual(tools.capture_bytes(self.root,self.session.studio_dir,"captures/gps.jsonl"),fix.read_bytes())
        (self.root / "alias").symlink_to(sub,target_is_directory=True)
        (self.root / "alias.csv").symlink_to(fix)
        for path in ("alias/gps.jsonl","alias.csv","../separate session/captures/gps.jsonl",str(fix),"scripts/file.py"):
            self.rejected("analyze_flight_log",path=path)
        oversized = self.root / "big.bin"
        with oversized.open("wb") as stream:
            stream.truncate(tools.MAX_LOG + 1)
        self.rejected("analyze_flight_log",path="big.bin")
        pipe = self.root / "pipe.csv"
        os.mkfifo(pipe)
        self.rejected("analyze_flight_log",path="pipe.csv")


    def test_asset_tools_and_custom_composition(self):
        self.session.studio_dir = self.root / "session"
        args = dict(category="chassis", slug="float_demo", domain="surface", target_dir="session/catalog/chassis")
        created = self.success("scaffold_uxv_asset", **args)
        path = created["path"]
        self.assertEqual(path, "session/catalog/chassis/float_demo.json")
        self.assertEqual(self.success("check_uxv_asset", path=path), {"passed": True, "findings": []})
        part = self.success("scaffold_uxv_asset", category="part", slug="eye", target_dir="session/catalog/parts")
        self.assertTrue(self.success("check_uxv_asset", **part)["passed"])
        self.rejected("scaffold_uxv_asset", **args)
        listing = self.success("list_uxv_assets")
        self.assertEqual(listing["chassis_defs"]["float_demo"]["domain"], "surface")
        self.assertIn("eye", listing["part_defs"])
        self.assertEqual(listing["contribution_guide"], "docs/build-a-uxv-asset.md")
        self.assertFalse((self.session.studio_dir / "index.json").exists())
        parts = [dict(part_id="box", kind="compute_box", mount_xyz_m=[0, 0, 0]),
                 dict(part_id="camera", kind="eye", mount_xyz_m=[.1, 0, .05], connected_to="box")]
        params = dict(name="Harbor", chassis="float_demo", parts_json=json.dumps(parts))
        for span in (.05, 1, 100.):
            result = self.success("compose_uxv", chassis_span_m=span, **params)
            self.assertEqual(result["warnings"], [])
            current = self.success("inspect_run")
            self.assertEqual(current["rig"]["chassis_span_m"], span)
            self.assertEqual(current["comparison"]["delta_label"], "Inspection")
        for value in (True, 0, 100.001, float("nan"), float("inf"), "1"):
            self.rejected("compose_uxv", chassis_span_m=value, **params)
        self.rejected("compose_uxv", **dict(params, chassis="absent"))
        parts[1]["kind"] = "absent"
        self.rejected("compose_uxv", **dict(params, parts_json=json.dumps(parts)))
        self.assertTrue(self.success("check_uxv_asset", path="session/rig.json")["passed"])

        rig = current["rig"]
        rig.update(chassis="quadrotor", chassis_span_m=.65)
        rig["parts"][0]["mount_xyz_m"] = [.2287, .2287, .3]
        (self.root / "fixture.json").write_text(json.dumps(rig))
        check = self.success("check_uxv_asset", path="fixture.json")
        self.assertFalse(check["passed"])
        self.assertEqual(check["findings"][0]["kind"], "ROTOR_INTERFERENCE")
        self.assertEqual(self.success("scaffold_uxv_asset", category="part", slug="probe")["path"],
                         "catalog/parts/probe.json")
        (self.root / "python/musubi_bench").mkdir(parents=True)
        self.assertEqual(self.success("scaffold_uxv_asset", category="part", slug="probe")["path"],
                         "python/musubi_bench/catalog/parts/probe.json")

    def test_asset_paths_public_text_and_invalid_json(self):
        args = dict(category="part", slug="test_eye")
        for changes in [dict(slug="../bad"), dict(category="sensor"), dict(target_dir="../outside"),
                        dict(target_dir=str(self.root)), dict(domain="bogus")]:
            self.rejected("scaffold_uxv_asset", **(args | changes))
        outside = self.root.parent / "outside"
        outside.mkdir()
        (self.root / "nested").symlink_to(outside, target_is_directory=True)
        self.rejected("scaffold_uxv_asset", **args, target_dir="nested/new")
        self.assertFalse((outside / "new").exists())
        self.rejected("check_uxv_asset", path="nested/test_eye.json")
        self.rejected("check_uxv_asset", path="../outside/test_eye.json")
        self.rejected("check_uxv_asset", path=str(self.root / "test_eye.json"))
        self.rejected("check_uxv_asset", path="scripts/musubi_adapter_init.py")
        (self.root / "eye.json").symlink_to(outside / "missing")
        self.rejected("check_uxv_asset", path="eye.json")
        (self.root / "catalog/parts").mkdir(parents=True)
        file = self.root / "catalog/parts/test_eye.json"
        file.symlink_to(outside / "new.json")
        self.rejected("scaffold_uxv_asset", **args)
        self.assertFalse((outside / "new.json").exists())
        file.unlink()
        path = self.success("scaffold_uxv_asset", **args)["path"]
        original = file.read_text()
        for raw in ["{", original.replace("Builder example", "/" + "home/example_builder/secret"),
                    original.replace("Builder example", r"\u0053" + "FA-123"),
                    original.replace("Builder example", "https://" + "cdn.example.org"),
                    original.replace('"op": "box"', '"op": "box", "op": "box"')]:
            file.write_text(raw)
            result = self.success("check_uxv_asset", path=path)
            self.assertFalse(result["passed"])
            self.assertTrue(result["findings"])

    def test_recording_modes_and_briefs(self):
        self.session.studio_dir = self.root / "session"
        pose = dict(t_s=0, real_xyz_m=[0, 0, 1], ghost_xyz_m=[0, 0, 1.1])
        params = dict(title="Comparison", frames_json=json.dumps([pose]))
        c = self.success("record_run", **params)["comparison"]
        self.assertEqual((c["mode"], c["reference_short"], c["secondary_short"], c["delta_label"]),
                         ("command_vs_estimate", "Guarded Vehicle Estimate", "Agent Proposed Trajectory", "Proposal↔Estimate Δ"))
        for mode in ("command_vs_estimate", "sim_ground_truth", "sensor_cross_check"):
            c = self.success("record_run", **params, comparison_mode=mode, reference_label="Filtered pose",
                             secondary_label="Reference B", basis_note="Two synchronized fixture tracks.")["comparison"]
            self.assertEqual((c["mode"], c["has_secondary"], c["reference_label"], c["secondary_label"]),
                             (mode, True, "Filtered pose", "Reference B"))
            self.assertIn(c["basis_note"], self.success("inspect_run")["agent_brief"])
        single = dict(title="One fix", frames_json=json.dumps([dict(t_s=0, real_xyz_m=[0, 0, 1])]),
                      comparison_mode="single_observation", basis_note="One recorded fix.")
        c = self.success("record_run", **single)["comparison"]
        self.assertEqual((c["has_secondary"], c["reference_short"], c["secondary_short"], c["delta_label"]),
                         (False, "Reported Observation", None, "Observation"))
        brief = self.success("inspect_run")["agent_brief"]
        self.assertIn("One recorded fix.", brief)
        self.assertNotIn("separation", brief)
        self.rejected("record_run", **params, rig_json="null")
        self.rejected("record_run", **params, comparison_mode="unclear")
        self.rejected("record_run", **single, secondary_label="Extra")

    def test_sealed_civil_and_imc(self):
        args = dict(csv=CIVIL, profile_id="cast", platform_id="ctd", vertical_datum="sea_surface")
        result = self.success("bridge_ocean_csv", **args)
        self.assertEqual(result["mark_status"], "OK")
        digest = result["envelope"]["content_digest"]
        self.assertRegex(digest, r"^[0-9a-f]{64}$")
        self.assertEqual(result, self.success("bridge_ocean_csv", **args))
        args["csv"] = CIVIL.replace("15,34", "16,34")
        self.assertNotEqual(digest, self.success("bridge_ocean_csv", **args)["envelope"]["content_digest"])
        args["csv"] = "depth_m,temperature_k,salinity_psu,external_pressure_pa,sound_speed_m_s\n2,283.15,34,100000,1500\n"
        result = self.success("bridge_ocean_csv", format="imc", **args)
        level = result["envelope"]["observation"]["vertical_profile"]["levels"][0]
        self.assertAlmostEqual(level["measurements"][0]["value"], 10)
        self.assertEqual(level["pressure_dbar"], 10)

    def test_csv_validation(self):
        for data in ("é" * (tools.LIMIT // 2 + 1), "x,y\n1,2", 123):
            self.rejected("bridge_ocean_csv", csv=data, profile_id="p", platform_id="station")
        self.rejected("bridge_ocean_csv", csv=CIVIL, profile_id="p")
        self.rejected("bridge_ocean_csv", csv=CIVIL, profile_id="p", platform_id="s",
                      received_at_ms=True)

    def test_scaffolds_and_surface(self):
        rust = self.success("scaffold_adapter", name="probe", domain="surface")
        path = "adapters/probe/src/lib.rs"
        self.assertIn(path, rust["files"])
        self.assertTrue(self.success("check_adapter_surface", path=path)["passed"])
        self.rejected("scaffold_adapter", name="probe")
        (self.root / path).write_text("unsafe fn actuate() {}\nfn set_mode<T>() {}")
        result = self.success("check_adapter_surface", path=path)
        self.assertFalse(result["passed"])
        self.assertEqual(result["findings"], [{"token": "unsafe", "line": 1},
            {"token": "actuate", "line": 1}, {"token": "set_mode", "line": 2},
            {"missing": "derive_mark"}, {"missing": "quarantine_payload_size"}])
        with patch.object(tools.subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            result = self.success("check_adapter_surface", path=path, run_conformance=True)
            self.assertTrue(result["checkout_conformance"]["passed"])
            self.assertEqual(run.call_args.args[0], ["cargo", "test", "--manifest-path", "Cargo.toml",
                                                    "--frozen", "-p", "musubi-conformance"])
            self.assertEqual(run.call_args.kwargs["cwd"], self.root)
        ocean = self.success("scaffold_adapter", name="cast", kind="ocean-csv",
                             target_dir="adapters/my-cast")
        self.assertTrue(all((self.root / f).is_file() for f in ocean["files"]))
        self.assertIn("python3 test_profile_bridge.py", ocean["next_steps"])

    def test_paths_and_enums(self):
        outside = self.root.parent
        for args in [dict(name="../bad"), dict(name="ab;echo"), dict(name="ok", kind="sh"),
                     dict(name="ok", domain="sea"), dict(name="ok", target_dir="../oops"),
                     dict(name="ok", target_dir=str(outside)), dict(name="ok", force=True)]:
            self.rejected("scaffold_adapter", **args)
        (self.root / "adapters").symlink_to(outside, target_is_directory=True)
        self.rejected("scaffold_adapter", name="probe")
        self.assertFalse((outside / "probe").exists())
        for path in ("../src/lib.rs", "/etc/passwd", "scripts/musubi_adapter_init.py"):
            self.rejected("check_adapter_surface", path=path)
        src = outside / "src"
        src.mkdir()
        (src / "lib.rs").write_text("sensitive")
        (self.root / "src").symlink_to(src, target_is_directory=True)
        self.rejected("check_adapter_surface", path="src/lib.rs")
        (self.root / "src").unlink()
        (self.root / "src").mkdir()
        file = self.root / "src/lib.rs"
        file.symlink_to(src / "lib.rs")
        self.rejected("check_adapter_surface", path="src/lib.rs")
        file.unlink()
        file.write_bytes(b"x" * (tools.LIMIT + 1))
        self.rejected("check_adapter_surface", path="src/lib.rs")

    def test_embodied_sources_and_scene(self):
        from musubi_bench.spatial_ui import parse_spatial_ui
        band = dict(band_id="small", characteristic_extent_mm=500, reason_code="below-threshold",
                    verdict="abstain", remediation_class="reposition_same_modality")
        record = dict(subject_id="cell", sensor_id="cam", observation_id="capture", modality="optical_rgb",
                      nuc_state="not_applicable", self_occluded=False, overhead_or_medium_barrier=False,
                      origin_basis="simulated", barrier_basis="unspecified", bands=[band])
        item = dict(platform_domain="ground", observed_at_us=3000, multi_scale_observability=record)
        rows = [dict(envelope=dict(observation=item)), dict(observation=dict(clock_synced=False))]
        name = "audit_embodied_evidence"
        for value in (rows, json.dumps(rows), "\n".join(map(json.dumps, rows))):
            report = self.success(name, observations_json=value)
            self.assertEqual(report["order_unknown_count"], 1)
            self.assertEqual(report["reposition_same_modality"], ["cell"])
            scene = parse_spatial_ui(report["scene_sui"])
            self.assertEqual(scene["warnings"], [])
            self.assertEqual(scene["nodes"][1]["props"]["kind"], "torus")
        cuts = [dict(cell_id="cell", invalidated_at_utc_ms=4)]
        self.assertFalse(self.success(name, observations_json=rows, invalidations_json=json.dumps(cuts))["coverage"])
        for args in [dict(observations_json=v) for v in ("{", "[1]", "[NaN]", "", [{}])] + [
                dict(port=1, observations_json=rows), dict(port=1, after=-1), dict(unix="../sock"),
                dict(host="192.0.2.1", port=1), dict(observations_json=rows, invalidations_json=[{}])]:
            self.rejected(name, **args)

    def test_handling_audit_in_existing_tool(self):
        hold = dict(platform_domain="air", hold_id="h", policy_id="policy", reason="operator_review",
                    authorized_role="incident_commander", authorization_signature_hex="f"*64,
                    window_start_utc_ms=1, window_end_utc_ms=2, target_artifact_digests=[],
                    created_at_utc_ms=3, expires_at_utc_ms=10)
        row = dict(data_handling_profile="civil_open", retention_hold=hold)
        report = self.success("audit_embodied_evidence", observations_json=[row])
        self.assertEqual(report["handling_profile_counts"], {"civil_open": 1})
        self.assertEqual(report["active_retention_holds"][0]["hold_id"], "h")
        self.assertEqual(report["redaction_lineages"], [])
        self.assertEqual(report["purge_audits"]["purged_bytes"], 0)
        self.assertEqual(report["media_stream_anchors"]["preempted_stream_count"], 0)
        self.assertIn("ACTIVE_RETENTION_HOLDS", report["scene_sui"])

    def test_embodied_local_cursor(self):
        with patch("socket.socket", autospec=True) as factory:
            conn = factory.return_value.__enter__.return_value
            conn.recv.side_effect = [b'{"ok":true,', b'"items":[]}\n', b'{"ok":false}\n']
            report = self.success("audit_embodied_evidence", port=9000, after=7)
            self.assertEqual(report["coverage"], [])
            conn.connect.assert_called_once_with(("127.0.0.1", 9000))
            self.assertEqual(json.loads(conn.sendall.call_args.args[0]), {"op": "observations", "after": 7})
            self.rejected("audit_embodied_evidence", port=9000)

    def test_node_transport(self):
        for op in ("health", "stats"):
            with patch("socket.socket", autospec=True) as factory:
                conn = factory.return_value.__enter__.return_value
                conn.recv.side_effect = [b'{"ok":', b'true}\n']
                self.assertEqual(self.success("node_" + op, host="::1", port=9000), {"ok": True})
                conn.connect.assert_called_once_with(("::1", 9000))
                self.assertEqual(json.loads(conn.sendall.call_args.args[0]), {"op": op})

    def test_missing_unix_node(self):
        self.rejected("node_health", unix="absent.sock")

    def test_scaffold_write_failure_can_retry(self):
        original = os.fdopen
        def fail_source_write(fd, *args, **kwargs):
            os.close(fd)
            raise OSError("write unavailable")
        with patch.object(tools.os, "fdopen", side_effect=fail_source_write):
            self.rejected("scaffold_adapter", name="retry")
        self.assertIs(os.fdopen, original)
        self.assertEqual(list((self.root / "adapters").iterdir()), [])
        self.success("scaffold_adapter", name="retry")

    def test_node_failures(self):
        with patch("socket.socket") as factory:
            for args in [dict(host="192.0.2.1", port=1), dict(host="example.org", port=123),
                         dict(port=65536), dict(unix="../node.sock"), dict(port=1, unix="x")]:
                self.rejected("node_health", **args)
            factory.assert_not_called()
            conn = factory.return_value.__enter__.return_value
            conn.connect.side_effect = ConnectionRefusedError("refused")
            self.rejected("node_health", port=1234)
            conn.connect.side_effect = None
            conn.recv.side_effect = lambda n: b"x" * n
            self.rejected("node_stats", port=1234)


def nmea_line(body):
    checksum = 0
    for char in body.encode("ascii"):
        checksum ^= char
    return f"${body}*{checksum:02X}"


class AtlasToolTest(unittest.TestCase):
    setUp, invoke, success, rejected = ToolTest.setUp, ToolTest.invoke, ToolTest.success, ToolTest.rejected
    GPI = ("time_boot_ms,lat,lon,alt,relative_alt,vx,vy,vz,hdg\n"
           "1000,473977418,85455939,488120,20150,152,-34,5,9130\n"
           "1100,473977419,85455940,488121,20151,151,-33,5,65535\n")

    def test_query_atlas_counts_filters_and_bounds(self):
        result = self.success("query_atlas", limit=5)
        declarative = result["declarative_profile_count"]
        binary_count = result["binary_profile_count"]
        self.assertGreaterEqual(declarative, 325)
        self.assertEqual(binary_count, 6)
        # The temporary checkout carries no converter scripts, so nothing is indexed as verified.
        self.assertEqual(result["checkout_converter_count"], 0)
        self.assertEqual(result["counts"]["by_evidence_tier"],
                         {"verified_converter": 0, "declarative_conformance": declarative + 4,
                          "vendor_gated_kit_ready": 5 + 2})
        self.assertEqual(result["total"], declarative + 5 + binary_count)
        self.assertEqual(sum(result["counts"]["by_domain"].values()), result["total"])
        self.assertEqual(len(result["entries"]), 5)
        nmea = self.success("query_atlas", wire_family="nmea0183", domain="surface", limit=500)
        self.assertTrue(nmea["entries"])
        self.assertTrue(all(e["wire_family"] == "nmea0183" and e["domain"] == "surface" for e in nmea["entries"]))
        found = self.success("query_atlas", query="global_position_int")
        self.assertIn("mavlink.common.global_position_int", [e["id"] for e in found["entries"]])
        kits = self.success("query_atlas", evidence_tier="vendor_gated_kit_ready")
        self.assertEqual(kits["matched_count"], 7)
        space_q = self.success("query_atlas", domain="space")
        self.assertGreaterEqual(space_q["matched_count"], 2)
        for args in (dict(limit=0), dict(limit=1001), dict(limit=True), dict(domain="subterranean_magma"), dict(wire_family="x"),
                     dict(evidence_tier="certified"), dict(filename="a.csv"), dict(sample_text=""),
                     dict(unknown=1)):
            self.rejected("query_atlas", **args)

    def test_query_atlas_identifies_and_decodes_a_sample(self):
        result = self.success("query_atlas", sample_text=self.GPI, filename="flight.csv", limit=1)
        ident = result["identification"]
        self.assertEqual(ident["candidates"][0]["profile_id"], "mavlink.common.global_position_int")
        decoded = ident["decoded"]
        self.assertEqual(decoded["schema"], "musubi.declarative_observation_batch/v1")
        first, second = decoded["records"]
        fields = {f["name"]: f for f in first["fields"]}
        self.assertAlmostEqual(fields["lat"]["value"], 47.3977418)
        self.assertEqual(fields["hdg"]["value"], 91.3)
        self.assertEqual({f["name"]: f for f in second["fields"]}["hdg"]["disposition"], "blank")
        self.assertIn("sentinel:hdg", second["mark_reasons"])
        line = nmea_line("SDDPT,12.4,-0.5,100")
        dpt = self.success("query_atlas", sample_text=line + "\n")["identification"]
        self.assertEqual(dpt["candidates"][0]["profile_id"], "nmea0183.dpt")
        self.assertEqual(dpt["decoded"]["mark_status"], "OK")
        unknown = self.success("query_atlas", sample_text="ch1,ch2\n1,2\n")["identification"]
        self.assertIsNone(unknown["decoded"])
        self.assertIn("musubi_synthesize_profile", unknown["next_step"])

    def test_synthesize_profile_drafts_without_guessing_units(self):
        sample = ("timestamp_us,depth_m,temp_c,ch1,val_a,status\n"
                  "1000000,5.2,17.2,1023,4,OK\n1100000,5.3,17.1,1020,5,OK\n")
        result = self.success("synthesize_profile", sample_text=sample, name="probe-a", domain="subsurface")
        self.assertTrue(result["conformance_self_test"]["passed"])
        self.assertEqual([c["name"] for c in result["conformance_self_test"]["checks"]],
                         ["positive_sample_decode", "missing_blank_preservation", "nonfinite_nan_guard",
                          "clock_regression_guard", "readonly_no_command_surface"])
        self.assertEqual(result["requires_human_unit_confirmation"], ["ch1", "val_a"])
        fields = {f["source_field"]: f for f in result["declarative_profile"]["fields"]}
        self.assertEqual((fields["depth_m"]["canonical_unit"], fields["temp_c"]["source_unit"]), ("m", "degC"))
        self.assertIsNone(fields["val_a"]["basis"])
        recorded = json.loads(result["recorded_profile_json"])
        self.assertEqual(recorded["fields"], {"time": "timestamp_us"})
        self.assertNotIn("ch1", recorded["units"])
        self.assertEqual(json.loads(result["recorded_meanings_json"])["schema"], "recorded-meanings/v1")
        jsonl = self.success("synthesize_profile", sample_text='{"utc":"2024-05-01T12:00:00Z","alt_m":3}\n')
        self.assertEqual(jsonl["clock"]["unit"], "iso8601")
        flagged = self.success("synthesize_profile", sample_text="t_ms=1 cmd_rate=2\nt_ms=2 cmd_rate=3\n")
        self.assertFalse(flagged["conformance_self_test"]["passed"])
        space_draft = self.success("synthesize_profile", sample_text="t_s,alt_km\n1,550\n2,551\n", domain="space")
        self.assertEqual(space_draft["declarative_profile"]["domain"], "space")
        for args in (dict(sample_text="a,b\n"), dict(sample_text=nmea_line("SDDPT,1,0,10")),
                     dict(sample_text="x\n1\n", name="Bad Name"), dict(sample_text="x\n1\n", domain="subterranean_magma"),
                     dict(name="ok")):
            self.rejected("synthesize_profile", **args)

    def test_capabilities_and_real_checkout_index(self):
        caps = self.success("list_capabilities")
        self.assertGreaterEqual(caps["declarative_profile_count"], 325)
        self.assertEqual(caps["binary_profile_count"], 6)
        self.assertEqual(caps["atlas"], "python/musubi_bridges/atlas.py")
        self.assertEqual(caps["binary_bus"], "python/musubi_bridges/binary_bus.py")
        self.assertEqual(caps["field_triage"], "python/musubi_bench/field_triage.py")
        session = server.Session(ROOT)
        for msg in handshake()[:2]:
            session.handle(msg)
        reply = session.handle(request("tools/call", {"name": "musubi_query_atlas", "arguments": {
            "evidence_tier": "verified_converter", "limit": 3}}))["result"]
        atlas_view = json.loads(reply["content"][0]["text"])
        self.assertGreaterEqual(atlas_view["checkout_converter_count"], 160)
        self.assertGreaterEqual(atlas_view["total"], 550)
        self.assertTrue(all(e["source"].startswith("scripts/") for e in atlas_view["entries"]))

    def test_phase11_field_triage_binary_urdf_and_sitl_tools(self):
        self.session.studio_dir = self.root / "p11-studio"
        # 1. musubi_triage_field_log: internal default vs redacted opt-in + file boundary checks
        tok = "Bearer " + "eyJhbGciOiJIUzI1NiJ9.secretPayloadToken12345"
        candump = f"(1700000001.250000) can0 19F80199#DEADBEEF11223344\n# auth={tok}\n"
        internal = self.success("triage_field_log", sample_text=candump, source_name="ugv_bench.candump")
        self.assertEqual(internal["privacy_mode"], "internal")
        self.assertTrue(internal["credentials_clean"])
        self.assertEqual(internal["egress_packets_sent"], 0)
        self.assertIn("DEADBEEF11223344", internal["issue_markdown"])
        self.assertNotIn("secretPayloadToken12345", internal["issue_markdown"])
        self.assertEqual(internal["routing"]["owner"], "未定")

        redacted = self.success("triage_field_log", sample_text=candump, privacy_mode="redacted",
                                bench_context="onboard_bench")
        self.assertEqual(redacted["privacy_mode"], "redacted")
        self.assertTrue(redacted["zero_leak_clean"])
        self.assertNotIn("DEADBEEF11223344", redacted["issue_markdown"])
        self.assertEqual(redacted["routing"]["target"], "onboard_bench_tracker")

        (self.root / "capture.candump").write_text("(1700000002.000000) can0 123#1122\n", encoding="utf-8")
        from_path = self.success("triage_field_log", path="capture.candump")
        self.assertEqual(from_path["source_name"], "capture.candump")
        for bad in (dict(), dict(path="capture.candump", sample_text="x"), dict(path="../capture.candump"),
                    dict(path=str(self.root / "capture.candump")), dict(sample_text="x", privacy_mode="public")):
            self.rejected("triage_field_log", **bad)

        # 2. musubi_synthesize_binary_profile: C struct + DBC + command-shaped refusal
        c_src = ("struct EnvPacket {\n"
                 "  uint16_t sync_word;\n"
                 "  int16_t temp_c_x100;\n"
                 "  uint16_t depth_mm;\n"
                 "  uint16_t crc16;\n"
                 "};\n")
        bs = self.success("synthesize_binary_profile", c_struct_text=c_src, name="subsea_env", domain="subsurface")
        self.assertFalse(bs["refused"])
        self.assertTrue(bs["conformance"]["passed"])
        self.assertEqual(bs["egress_packets_sent"], 0)
        cmd_dbc = 'BO_ 512 ActuatorCommand: 8 ECU\n SG_ set_throttle : 0|16@1+ (1,0) [0|1000] "" Vector__XXX\n'
        quarantined_dbc = self.success("synthesize_binary_profile", dbc_text=cmd_dbc, name="bad_act")
        self.assertFalse(quarantined_dbc["conformance"]["passed"])
        writable_spec = json.dumps({"bus": "uart_binary", "writable": True, "frame_len": 4,
                                    "fields": [{"name": "v", "type": "u16", "offset": 0}]})
        refused = self.success("synthesize_binary_profile", spec_json=writable_spec, name="bad_write")
        self.assertEqual(refused["refused"], "forbidden_command_frame")
        for bad in (dict(), dict(dbc_text="BO_ 1 A: 8 X", c_struct_text=c_src),
                    dict(spec_json='["not_an_object"]'), dict(c_struct_text=c_src, sample_hex_frames_json='{"a":1}'),
                    dict(spec_json='{"x": NaN}')):
            self.rejected("synthesize_binary_profile", **bad)

        # 3. musubi_import_urdf: inline + checkout file + custom mesh + studio persistence + XXE/symlink refusal
        meshes = self.root / "meshes"
        meshes.mkdir()
        stl = ("solid box\n"
               "facet normal 0 0 -1\nouter loop\nvertex -0.04 -0.03 -0.02\nvertex 0.04 0.03 -0.02\nvertex 0.04 -0.03 -0.02\nendloop\nendfacet\n"
               "facet normal 0 0 -1\nouter loop\nvertex -0.04 -0.03 -0.02\nvertex -0.04 0.03 -0.02\nvertex 0.04 0.03 -0.02\nendloop\nendfacet\n"
               "facet normal 0 0 1\nouter loop\nvertex -0.04 -0.03 0.02\nvertex 0.04 -0.03 0.02\nvertex 0.04 0.03 0.02\nendloop\nendfacet\n"
               "facet normal 0 0 1\nouter loop\nvertex -0.04 -0.03 0.02\nvertex 0.04 0.03 0.02\nvertex -0.04 0.03 0.02\nendloop\nendfacet\n"
               "endsolid box\n")
        (meshes / "lidar_pod.stl").write_text(stl, encoding="utf-8")
        urdf = ('<robot name="rover_one">'
                '<link name="base_link"/>'
                '<link name="wheel_fl"/><link name="wheel_fr"/><link name="wheel_rl"/><link name="wheel_rr"/>'
                '<link name="fc_link"/>'
                '<link name="lidar_top"><visual><geometry><mesh filename="package://pkg/lidar_pod.stl"/></geometry></visual></link>'
                '<joint name="w1" type="continuous"><parent link="base_link"/><child link="wheel_fl"/><origin xyz="0.2 0.15 0"/></joint>'
                '<joint name="w2" type="continuous"><parent link="base_link"/><child link="wheel_fr"/><origin xyz="0.2 -0.15 0"/></joint>'
                '<joint name="w3" type="continuous"><parent link="base_link"/><child link="wheel_rl"/><origin xyz="-0.2 0.15 0"/></joint>'
                '<joint name="w4" type="continuous"><parent link="base_link"/><child link="wheel_rr"/><origin xyz="-0.2 -0.15 0"/></joint>'
                '<joint name="j_fc" type="fixed"><parent link="base_link"/><child link="fc_link"/><origin xyz="0 0 0.08"/></joint>'
                '<joint name="j_lidar" type="fixed"><parent link="base_link"/><child link="lidar_top"/><origin xyz="0.1 0 0.22"/></joint>'
                '</robot>')
        (self.root / "rover.urdf").write_text(urdf, encoding="utf-8")
        imported = self.success("import_urdf", path="rover.urdf", mesh_root="meshes", save_in_studio=True)
        self.assertEqual((imported["domain"], imported["saved_in_studio"]), ("ground", True))
        self.assertIsNotNone(imported["run_id"])
        self.assertEqual(self.success("inspect_run", run_id=imported["run_id"])["rig"]["rig_id"], imported["rig_id"])
        outside = self.root.parent / "outside_meshes"
        outside.mkdir(exist_ok=True)
        (self.root / "sym_meshes").symlink_to(outside, target_is_directory=True)
        for bad in (dict(), dict(urdf_text=urdf, path="rover.urdf"), dict(path="../rover.urdf"),
                    dict(path="rover.urdf", mesh_root="sym_meshes"),
                    dict(urdf_text='<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><robot name="x"/>')):
            self.rejected("import_urdf", **bad)

        # 4. musubi_run_sitl_check: single verification + fault injection + revision comparison
        sitl = self.success("run_sitl_check", run_id=sample_id(1), duration_s=12.0,
                            faults_json=json.dumps([{"kind": "gnss_dropout", "start_s": 3.0, "end_s": 5.0}]))
        self.assertEqual((sitl["domain"], sitl["egress_bytes"]), ("air", 0))
        self.assertIn("score_0_100", sitl)
        bad_rig = self.success("inspect_run", run_id=sample_id(1))["rig"]
        good_rig = json.loads(json.dumps(bad_rig))
        batt = next(p for p in bad_rig["parts"] if p["part_id"] == "battery")
        batt["mount_xyz_m"] = [-0.11, 0.10, 0.10]
        (self.root / "bad_rig.json").write_text(json.dumps(bad_rig), encoding="utf-8")
        (self.root / "good_rig.json").write_text(json.dumps(good_rig), encoding="utf-8")
        compared = self.success("run_sitl_check", rig_path="bad_rig.json", compare_rig_path="good_rig.json",
                                duration_s=15.0)
        self.assertEqual(compared["verdict"], "IMPROVED")
        self.assertIn("DRC_MAG_KEEPOUT", compared["resolved_drc_codes"])
        for bad in (dict(run_id=sample_id(1), rig_path="good_rig.json"),
                    dict(compare_run_id=sample_id(1), compare_rig_path="good_rig.json"),
                    dict(duration_s=0.1), dict(faults_json='{"not":"a list"}'),
                    dict(rig_path="../good_rig.json")):
            self.rejected("run_sitl_check", **bad)

        # 5. CLI smoke for --field-triage, --import-urdf, --import-mesh, --sitl-verify
        from musubi_bench import cli as bench_cli
        out_md = self.root / "triage.md"
        self.assertEqual(bench_cli.main(["--field-triage", str(self.root / "capture.candump"), "--out", str(out_md)]), 0)
        self.assertIn("発見サマリー", out_md.read_text(encoding="utf-8"))
        out_mesh = self.root / "mesh_part.json"
        self.assertEqual(bench_cli.main(["--import-mesh", str(meshes / "lidar_pod.stl"),
                                         "--mesh-slug", "custom_pod", "--out", str(out_mesh)]), 0)
        self.assertEqual(json.loads(out_mesh.read_text(encoding="utf-8"))["schema"], "musubi.uxv.part/1")
        out_urdf = self.root / "urdf_report.json"
        self.assertEqual(bench_cli.main(["--import-urdf", str(self.root / "rover.urdf"), "--mesh-root", str(meshes),
                                         "--json", "--out", str(out_urdf)]), 0)
        self.assertEqual(json.loads(out_urdf.read_text(encoding="utf-8"))["schema"], "musubi.uxv.urdf-import/1")
        out_sitl = self.root / "sitl_cmp.json"
        self.assertEqual(bench_cli.main(["--sitl-verify", str(self.root / "bad_rig.json"),
                                         "--compare-rig", str(self.root / "good_rig.json"),
                                         "--duration", "12", "--json", "--out", str(out_sitl)]), 0)
        self.assertEqual(json.loads(out_sitl.read_text(encoding="utf-8"))["verdict"], "IMPROVED")

    def test_phase13_8axis_space_snapshot_and_iteration_report_tools(self):
        # 1. Compose 6U LEO CubeSat via MCP with rig_options_json and run 8-axis DRC
        sat_parts = [
            dict(part_id="obc", kind="flight_controller", mount_xyz_m=[0.0, 0.0, 0.0]),
            dict(part_id="bat", kind="battery", mount_xyz_m=[-0.04, 0.0, -0.02],
                 connected_to="obc", binding="power://bus", capacity_wh=90.0),
            dict(part_id="sa1", kind="solar_panel_deployable_6u", mount_xyz_m=[0.0, 0.14, 0.0],
                 connected_to="obc", binding="power://sa1"),
            dict(part_id="rw", kind="reaction_wheel_3axis", mount_xyz_m=[0.05, 0.0, 0.0],
                 connected_to="obc", binding="can://adcs"),
            dict(part_id="mtq", kind="magnetorquer_3axis", mount_xyz_m=[-0.08, 0.0, 0.02],
                 connected_to="obc", binding="i2c://mtq"),
            dict(part_id="st", kind="star_tracker_baffled", mount_xyz_m=[0.12, 0.0, 0.04],
                 mount_rpy_deg=[0.0, -45.0, 0.0], connected_to="obc", binding="uart://st1"),
            dict(part_id="sband", kind="sband_patch_transceiver", mount_xyz_m=[0.14, 0.0, -0.04],
                 connected_to="obc", binding="uart://rf1"),
        ]
        composed = self.success(
            "compose_uxv",
            name="LEO-6U-Rev2",
            chassis="cubesat_6u_leo",
            parts_json=json.dumps(sat_parts),
            rig_options_json=json.dumps({
                "orbit_altitude_km": 550.0,
                "failsafe_mode": "sun_pointing_safe_hold",
                "telemetry_kbps": 64.0,
                "sun_vector_body_xyz": [-1.0, 0.0, 0.2],
            }),
        )
        sat_run_id = composed["run_id"]
        drc8 = self.success("run_drc", run_id=sat_run_id, include_8axis=True)
        self.assertIn("eight_axis_audit", drc8)
        self.assertEqual(drc8["eight_axis_audit"]["domain"], "space")
        self.assertEqual(len(drc8["eight_axis_audit"]["axes"]), 8)

        # 2. Render PNG snapshot via MCP and verify written file + security bounds
        snap = self.success("render_snapshot", run_id=sat_run_id, view="quad_panel",
                            width=640, height=400, out_path="reports/sat_quad.png")
        self.assertEqual((snap["schema"], snap["out_path"], snap["egress_bytes"]),
                         ("musubi.studio.snapshot/1", "reports/sat_quad.png", 0))
        self.assertTrue((self.root / "reports/sat_quad.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        for bad in (dict(out_path="../escape.png"), dict(out_path="/tmp/abs.png"),
                    dict(out_path="reports/not_png.txt"),
                    dict(run_id=sat_run_id, rig_path="good_rig.json")):
            self.rejected("render_snapshot", **bad)

        # 3. Generate Before/After Human Review Iteration Report via MCP + CLI
        bad_rig = self.success("inspect_run", run_id=sample_id(1))["rig"]
        good_rig = json.loads(json.dumps(bad_rig))
        next(p for p in bad_rig["parts"] if p["part_id"] == "battery")["mount_xyz_m"] = [-0.11, 0.10, 0.10]
        (self.root / "iter_bad.json").write_text(json.dumps(bad_rig), encoding="utf-8")
        (self.root / "iter_good.json").write_text(json.dumps(good_rig), encoding="utf-8")

        rep = self.success("generate_iteration_report", before_rig_path="iter_bad.json",
                           after_rig_path="iter_good.json", duration_s=15.0, output_dir="reports/uav_iter")
        self.assertEqual(rep["verdict"], "IMPROVED")
        self.assertEqual(rep["human_signoff"]["status"], "HUMAN_REVIEW_REQUIRED")
        self.assertIs(rep["human_signoff"]["agent_auto_pass_allowed"], False)
        self.assertTrue((self.root / "reports/uav_iter/iteration_report.html").is_file())
        self.assertTrue((self.root / "reports/uav_iter/before_quad.png").is_file())
        for bad in (dict(before_rig_path="iter_bad.json"),
                    dict(before_rig_path="iter_bad.json", after_rig_path="iter_good.json", output_dir="../escape")):
            self.rejected("generate_iteration_report", **bad)

        from musubi_bench import cli as bench_cli
        cli_png = self.root / "reports/cli_snap.png"
        self.assertEqual(bench_cli.main(["--snapshot", str(self.root / "iter_good.json"),
                                         "--snapshot-view", "iso", "--out", str(cli_png)]), 0)
        self.assertTrue(cli_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        cli_rep_dir = self.root / "reports/cli_iter"
        self.assertEqual(bench_cli.main(["--iteration-report", str(self.root / "iter_bad.json"),
                                         "--compare-rig", str(self.root / "iter_good.json"),
                                         "--duration", "12", "--out", str(cli_rep_dir)]), 0)
        self.assertTrue((cli_rep_dir / "iteration_report.html").is_file())


class PublicSurfaceTest(unittest.TestCase):
    def test_public_sources(self):
        from musubi_bench.catalog_loader import PRIVATE
        package = ROOT / "python/musubi_mcp"
        paths = [ROOT / "docs/mcp-server.md", ROOT / "python/pyproject.toml",
                 *(p for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts)]
        for path in paths:
            self.assertIsNone(PRIVATE.search(path.read_text(encoding="utf-8")), path.name)
        self.assertTrue(PRIVATE.search("/" + "home/example_builder/local"))
        self.assertTrue(PRIVATE.search("https://" + "cdn.example.org/bundle.js"))


if __name__ == "__main__":
    unittest.main()
