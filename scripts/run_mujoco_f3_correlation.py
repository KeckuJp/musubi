"""Compare real MuJoCo dynamics with fixed-base tree calculations."""

import argparse
import json
import math
import os
from copy import deepcopy
from pathlib import Path

from musubi_bench.maturity_ladder import evaluate_evidence_maturity
from musubi_bench.mechanism_graph import (
    _body, _joint, _kinematics, _tree, point, reference_systems,
)
from musubi_bench.mjcf_export import system_to_mjcf
from musubi_bench.multibody_dynamics import compare_external_simulation_evidence
from musubi_bench.system_assembly import (
    client_target_cubesat, compile_assembly_to_system, create_assembly,
    cross_morphology_archetypes, dock_members,
)


def _require(condition, message):
    if not condition:
        raise RuntimeError(message)


def _systems():
    systems = {**reference_systems(), **cross_morphology_archetypes()}
    systems["mobile_manipulator_arm_eye"]["environment_fields"] = [
        {"gravity_m_s2": [0, 0, -9.81]}
    ]
    assembly = create_assembly({
        "host": systems.pop("orbital_servicing_osam_sat"),
        "client": client_target_cubesat(),
    }, root_member="host")
    docked = dock_members(assembly, "port", "host", "left_gripper", "client", "cube",
                          [0.16, 0, 0.2], latch_mode="capture_grapple")
    systems["osam_docked_capture"] = compile_assembly_to_system(docked)
    _require(docked["assembly_generation"] == 2, "unexpected docking generation")
    return systems


def _trajectory(names, time):
    """Synchronize wheel angles and cancel leg pitch to keep supports coplanar."""
    position, velocity, acceleration = {}, {}, {}
    for index, name in enumerate(names):
        amplitude = 0.12
        phase = 0.3 + 0.04 * index
        if name.endswith(("_hip", "_knee", "_ankle", "_wheel")):
            phase = 0.3
            if name.endswith("_knee"):
                amplitude *= -2
        angle = 2 * time + phase
        position[name] = amplitude * math.sin(angle)
        velocity[name] = 2 * amplitude * math.cos(angle)
        acceleration[name] = -4 * position[name]
    return position, velocity, acceleration


def _model(engine, system, **options):
    export = system_to_mjcf(system, **options)
    model = engine.MjModel.from_xml_string(export["mjcf_xml"])
    root = engine.mj_name2id(model, engine.mjtObj.mjOBJ_BODY, export["root_link"])
    names = export["movable_joints"]
    _require(root == 1 and model.nq == model.nv == len(names)
             and names == [model.joint(index).name for index in range(model.njnt)],
             "unexpected model layout")
    return model, engine.MjData(model), root, names


def _compare(system, samples, ideal=False):
    report = compare_external_simulation_evidence(system, samples)
    prerequisites = dict(schema_valid=True, config_space_passed=True, rnea_f2_passed=True,
                         analytical_budget=dict(mass=True, power=True, inertia=True))
    maturity = evaluate_evidence_maturity(dict(prerequisites, external_simulation=report))
    effort = max(report["max_torque_residual_nm"], report["max_force_residual_n"])
    _require(report["max_com_residual_m"] <= 1e-9, "center of mass disagreement")
    if ideal:
        _require(report["fidelity_verdict"] == "MATCH" and effort <= 1e-9,
                 f"rigid tree disagreement: {effort}")
        stage, blocker = "M4_EXTERNAL_SIM_CORRELATED", "dated hardware bench report"
    else:
        _require(report["fidelity_verdict"] == "MISMATCH" and effort > 1e-6,
                 "missing non-ideal effort")
        stage, blocker = "M3_CONFIG_SPACE_SCREENED", "matched F3 residual report"
    _require(maturity["achieved_stage"] == stage and maturity["blocking_requirements"] == [blocker]
             and maturity["is_product_accepted"] is False and maturity["is_release_authorized"] is False,
             "unexpected maturity decision")
    return dict(report=report, maturity=maturity, assumed_prerequisites=prerequisites, samples=samples)


def _inverse(engine, system, *, ideal):
    options = {} if ideal else dict(damping=1.2, frictionloss=0.35)
    model, data, root, names = _model(engine, system, **options)
    samples = []
    for time in (0.0, 0.05, 0.10, 0.15, 0.20):
        position, velocity, acceleration = _trajectory(names, time)
        data.time = time
        data.qpos[:] = list(position.values())
        data.qvel[:] = list(velocity.values())
        data.qacc[:] = list(acceleration.values())
        engine.mj_inverse(model, data)
        _require(data.ncon == 0 and math.dist(data.subtree_com[0], data.subtree_com[root]) <= 1e-12,
                 "unexpected contacts or world mass")
        if not ideal:
            _require(any(data.qfrc_passive) and any(data.qfrc_constraint), "missing friction sources")
        samples.append(dict(t_s=time, q=position, dq=velocity, ddq=acceleration,
                            sim_joint_torques=dict(zip(names, data.qfrc_inverse.tolist())),
                            sim_com_xyz_m=data.subtree_com[root].tolist()))
    return dict(_compare(system, samples, ideal), options=options)


def _contact(engine, source):
    """A common vertical slide lets even fixed cart contacts exert generalized force."""
    system = deepcopy(source)
    base, links, joints, _ = _tree(system)
    poses, _, _ = _kinematics(base, links, joints, {})
    height = min(point(poses[item["link_id"]], item["xyz_m"])[2]
                 for item in system["transducers"] if item["type"] == "rolling_contact")
    system["links"].append(_body("fixture", 0, [0, 0, 0]))
    system["joints"].append(_joint("lift", "fixture", base, [0, 0, 0], "prismatic", [0, 0, 1]))
    system["internal_dof"] += 1
    for pose in system["configurations"].values():
        pose["lift"] = -0.01
    options = dict(enable_ground_contact=True, ground_z_m=height - 0.03)
    model, data, root, names = _model(engine, system, **options)
    data.joint("lift").qpos[0] = -0.01
    sample = dict(t_s=data.time, q=dict(zip(names, data.qpos.tolist())),
                  dq=dict(zip(names, data.qvel.tolist())),
                  sim_joint_torques=dict(zip(names, data.qfrc_applied.tolist())))
    engine.mj_step(model, data)
    upward = float(data.qfrc_constraint[names.index("lift")])
    _require(data.ncon > 0 and upward > 0, "missing upward plane reaction")
    sample.update(ddq=dict(zip(names, data.qacc.tolist())), sim_com_xyz_m=data.subtree_com[root].tolist())
    comparison = _compare(system, [sample])
    residual = comparison["report"]["residuals"][0]["joint_residuals"]["lift"]
    _require(abs(residual - upward) <= 1e-9, "unexplained contact residual")
    return dict(comparison, options=options, contacts=data.ncon,
                fixture="vertical base slide", upward_force_n=upward)


def run_all_mujoco_correlations(*, require_mujoco=False):
    try:
        import mujoco
    except ModuleNotFoundError as error:
        if error.name != "mujoco":
            raise
        if require_mujoco or os.environ.get("MUSUBI_REQUIRE_MUJOCO") == "1":
            raise RuntimeError("MuJoCo 4.2.0 required") from error
        return dict(status="SKIPPED", reason="MuJoCo not installed", systems={})
    version = mujoco.mj_versionString()
    _require(version == mujoco.__version__ == "4.2.0", "MuJoCo 4.2.0 required")
    results = {}
    for name, system in _systems().items():
        result = dict(ideal=_inverse(mujoco, system, ideal=True),
                      friction=_inverse(mujoco, system, ideal=False),
                      environment_fields=system["environment_fields"])
        if "assembly_generation" in system:
            result["assembly_generation"] = system["assembly_generation"]
        if name in ("legged_wheeled_humanoid", "mobile_manipulator_arm_eye"):
            result["contact"] = _contact(mujoco, system)
        results[name] = result
    return dict(status="PASS", engine_version=version, systems=results,
                scope="Rigid trees, gravity only; maturity conditional on assumed M1-M3 gates")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--require-mujoco", action="store_true")
    parser.add_argument("--json-out", type=Path)
    args = parser.parse_args()
    try:
        result = run_all_mujoco_correlations(require_mujoco=args.require_mujoco)
    except RuntimeError as error:
        parser.exit(1, f"{error}\n")
    if args.json_out:
        args.json_out.write_text(json.dumps(result, indent=2, allow_nan=False) + "\n", encoding="utf8")
    print(result["status"], result.get("scope", result.get("reason")))
    for name, cases in result["systems"].items():
        print(name, *(f"{key}: {cases[key]['report']['fidelity_verdict']}" for key in
                      ("ideal", "friction", "contact") if key in cases))


if __name__ == "__main__":
    main()
