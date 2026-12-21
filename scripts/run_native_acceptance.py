#!/usr/bin/env python3
"""Exercise the real Editor transport and agent lifecycle without a model server."""
import argparse
import copy
import json
import sys
import uuid
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.run_ue_smoke_test import smoke_document
from unreal_harness.session.agent import TaskAgent
from unreal_harness.execution.transport import FileExecutionTransport
from unreal_harness.diagnostics.health import inspect_project
from unreal_harness.hooks import Hooks


class FixturePlanner:
    """Predeclared test steps; this is not a test of natural language inference."""
    def __init__(self, steps, criteria):
        self.steps = deque(copy.deepcopy(steps))
        self.criteria = copy.deepcopy(criteria)

    def next_step(self, task, context):
        if not self.steps:
            raise RuntimeError("Fixture steps exhausted before acceptance passed; inspect failed predicates")
        return self.steps.popleft()

    def prepare_task(self, task, context):
        return {"status": "ready", "goal": task, "criteria": self.criteria}


def action(commands):
    return {"status": "act", "reason": "native acceptance fixture", "commands": commands}


FINISH = {"status": "finish", "reason": "run fixed checks", "commands": []}


def command(ident, name, /, **arguments):
    return {"id": ident, "action": name, "arguments": arguments}


def criterion(ident, probe, path, operator, value):
    return {"id": ident, "description": ident, "command": probe,
            "path": path, "operator": operator, "value": value}


def play_fixture(transport, namespace):
    capability = transport.submit({"commands": [command("capabilities", "system.capabilities")]})
    runtime = capability["commands"][0].get("data", {})
    graph_bridge = runtime.get("graph_bridge", {})
    if not runtime.get("graph_bridge_available") or not {"event", "variable_set"} <= set(graph_bridge.get("node_kinds", [])):
        raise ValueError("The native graph bridge must support event and variable_set")
    read_world = command("world", "gameplay.inspect_level")
    current = transport.submit({"commands": [read_world]})["commands"][0]["data"]
    world = current["world"]
    if not world.startswith("/Game/CodexHarnessSmoke/") or current["game_mode"] not in (None, "/Script/Engine.GameMode"):
        raise ValueError("Open a disposable map under /Game/CodexHarnessSmoke with no custom GameMode override")

    folder = "/Game/CodexHarnessSmoke/" + namespace
    blueprint = folder + "/BP_Zone.BP_Zone"
    graph = {"blueprint": blueprint, "graph": "EventGraph"}
    tag = namespace + "_Zone"
    location = [600, 0, 200]
    mode = "/Script/Engine.GameMode"
    pawn = "/Script/Engine.DefaultPawn"
    create = [
        command("create", "blueprint.create", folder=folder, name="BP_Zone", parent_class="/Script/Engine.TriggerBox"),
        command("variable", "blueprint.edit", blueprint=blueprint, save=False,
                operations=[{"operation": "add_variable", "name": "ActivationCount", "variable_type": "int"}]),
        command("graph", "blueprint.graph.inspect", **graph),
    ]
    wire = [
        command("enter", "blueprint.graph.add_node", **graph, node_id="enter",
                node={"kind": "event", "owner_class": "/Script/Engine.Actor", "function": "ReceiveActorBeginOverlap"}),
        command("activate", "blueprint.graph.add_node", **graph, node_id="activate",
                node={"kind": "variable_set", "variable_name": "ActivationCount"}),
        command("wire", "blueprint.graph.connect", **graph, **{
            "from": {"node": "enter", "pin": "then"}, "to": {"node": "activate", "pin": "execute"}}),
        command("value", "blueprint.graph.set_pin_value", **graph, node="activate", pin="ActivationCount", value="1"),
        command("compile", "blueprint.compile", blueprint=blueprint, save=True),
    ]
    place = [
        command("mode", "gameplay.set_mode", world=world, expected_mode=current["game_mode"], game_mode=mode),
        command("zone", "level.spawn_actor", **{"class": blueprint + "_C"}, actor_label=tag, tags=[tag],
                transform={"location": location}),
        command("save_level", "project.save", save_level=True, save_assets=False),
    ]
    property_check = {"kind": "assert_property", "target": {"tag": tag}, "property": "ActivationCount", "equals": 0}
    play = command("play", "gameplay.verify_startup", world=world, game_mode=mode, pawn=pawn, steps=[
        property_check, {"kind": "move_pawn", "location": location},
        {"kind": "assert_overlap", "tag": tag, "equals": True}, dict(property_check, equals=1),
    ])
    checks = [
        criterion("saved_blueprint", command("asset", "asset.inspect", asset=blueprint), "exists_on_disk", "equals", True),
        criterion("placed_zone", command("zone", "level.inspect", tag=tag), "actors", "contains",
                  {"label": tag, "class": blueprint + "_C", "tags": [tag]}),
        criterion("activated_in_play", play, "game_mode", "equals", mode),
    ]
    planner = FixturePlanner([action([read_world]), action(create), action(wire), action(place), FINISH], checks)
    authored = TaskAgent(transport, planner).run("Author an overlap-driven state change and verify it in Play")
    if not authored["success"]:
        return {"success": False, "planner": "fixture", "namespace": namespace, "authored": authored}
    placed = next(check for check in authored["acceptance"] if check["id"] == "placed_zone")
    actor_path = placed["actual"][0]["path"]
    path_property = {"target": {"actor_path": actor_path}, "property": "ActivationCount"}
    capture = dict(path_property, kind="capture_property")
    delta = dict(path_property, kind="assert_property_delta", operator="gte", value=1)
    path_play = dict(play, arguments=dict(play["arguments"], steps=[
        capture, {"kind": "move_pawn", "location": location},
        {"kind": "assert_overlap", "actor_path": actor_path, "equals": True}, delta,
    ]))
    path_check = criterion("activation_by_actor_path", path_play, "game_mode", "equals", mode)
    by_path = TaskAgent(transport, FixturePlanner([action([read_world])], [path_check])).run(
        "Verify in Play that entering the zone activates it")
    negative = dict(play, arguments=dict(play["arguments"], steps=[capture, delta]))
    check = criterion("activation_without_overlap", negative, "game_mode", "equals", mode)
    rejected = TaskAgent(transport, FixturePlanner([action([read_world])], [check])).run(
        "Verify in Play that activation occurred before entering the zone")
    play_checks = [entry for entry in rejected["history"] if entry["phase"] == "acceptance"]
    response = play_checks[0]["results"][0]["commands"][0] if play_checks else {}
    return {"success": by_path["success"] and not rejected["success"] and response.get("error_code") == "play_assertion_failed",
            "planner": "fixture", "namespace": namespace, "authored": authored, "actor_path_check": by_path,
            "negative_control": rejected}


def fixture(namespace):
    folder = "/Game/CodexHarnessSmoke/" + namespace
    material, blueprint = folder + "/M_Smoke.M_Smoke", folder + "/BP_Smoke.BP_Smoke"
    commands = [c for c in smoke_document(namespace)["commands"] if c["id"] not in {"capabilities", "spawn", "inspect_actor", "save_assets"}]
    commands.append({"id": "save_selected", "action": "asset.save", "depends_on": ["compile"], "arguments": {"assets": [material, blueprint]}})
    def check(ident, act, args, path, op, value):
        return criterion(ident, {"id": ident, "action": act, "arguments": args}, path, op, value)
    criteria = [
        check("metallic", "material.inspect", {"material": material}, "scalar_parameters", "contains", {"name": "Metallic", "value": 1}),
        check("roughness", "material.inspect", {"material": material}, "scalar_parameters", "contains", {"name": "Roughness", "value": 0.35}),
        check("color", "material.inspect", {"material": material}, "vector_parameters", "contains", {"name": "BaseColor", "value": [0.12, 0.14, 0.17, 1]}),
        check("saved_material", "asset.inspect", {"asset": material}, "exists_on_disk", "equals", True),
        check("saved_blueprint", "asset.inspect", {"asset": blueprint}, "exists_on_disk", "equals", True),
        check("graph_call", "blueprint.graph.inspect", {"blueprint": blueprint, "graph": "EventGraph"}, "nodes", "contains", {"class": "/Script/BlueprintGraph.K2Node_CallFunction"}),
    ]
    research = action([{"id": "research", "action": "content.list", "arguments": {"path": folder}}])
    return research, action(commands), criteria


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--play", action="store_true", help="Author and exercise a mechanic on a disposable smoke map")
    args = parser.parse_args(argv)
    project, checks = inspect_project(args.project)
    if any(c["status"] == "fail" for c in checks):
        raise ValueError("Project preflight failed: " + json.dumps(checks))
    namespace = "Acceptance_" + uuid.uuid4().hex[:12]
    transport = FileExecutionTransport(project, timeout=45 if args.play else 30)
    if args.play:
        with transport.session():
            report = play_fixture(transport, namespace)
    else:
        report = lifecycle_fixture(transport, namespace)
    destination = project / "Saved/HarnessReadiness" / (namespace + ".json")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    suite = "Native Play acceptance" if args.play else "Native lifecycle acceptance"
    print(suite + ": " + ("PASS" if report["success"] else "FAIL"))
    print("Model inference: not tested (fixture planner)")
    print("Report: " + str(destination))
    return 0 if report["success"] else 1


def lifecycle_fixture(transport, namespace):
    research, mutation, criteria = fixture(namespace)
    hooks = Hooks.from_file(ROOT / "examples/hooks.json")
    with transport.session():
        planned = TaskAgent(transport, FixturePlanner([research, mutation], criteria), permissions="plan",
                            hooks=hooks).run("Native material, components, graph and save fixture")
        if planned.get("phase") != "approval_required" or planned["changed_objects"]:
            return {"success": False, "planner": "fixture", "namespace": namespace, "planned": planned}
        decisions = []
        def approve(proposal):
            decisions.append(proposal["batch_id"])
            return len(decisions) == 1 and proposal == planned["proposal"]
        stopped = TaskAgent(transport, FixturePlanner([research, mutation], criteria), max_steps=2,
                            approve=approve).resume(planned["task_id"])
        if stopped.get("phase") != "budget" or stopped.get("result", {}).get("success") is not True:
            report = {"success": False, "planner": "fixture", "namespace": namespace, "stopped": stopped}
        else:
            resumed = TaskAgent(transport, FixturePlanner([research, FINISH], criteria)).resume(stopped["task_id"])
            reader = action([criteria[0]["command"]])
            followup = TaskAgent(transport, FixturePlanner([reader, FINISH], criteria[:3])).run("Read parameters from the fixture material", read_only=True, session=resumed["task_id"]) if resumed["success"] else None
            report = {"success": bool(resumed["success"] and followup and followup["success"] and len(decisions) == 1
                                      and sum(c.get("host_requirement") == "persistence" for c in resumed["acceptance"]) == 3
                                      and any(c["id"].startswith("host_reopen") and c["success"] for c in resumed["acceptance"])),
                      "planner": "fixture", "namespace": namespace,
                      "stopped": stopped, "resumed": resumed, "followup": followup}
        report.update(planned=planned, approved_batches=decisions)
    return report


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, RuntimeError, OSError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        sys.exit(2)
