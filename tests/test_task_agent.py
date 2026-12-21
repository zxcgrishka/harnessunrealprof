import copy
import json
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.execution.transport import UnrealExecutionError
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.contracts.action_contract import describe_contract


def command(action, arguments=None, ident="step"):
    return {"id": ident, "action": action, "arguments": arguments or {}}


def act(action, arguments=None):
    return {"status": "act", "reason": "next step", "commands": [command(action, arguments)]}


FINISH = {"status": "finish", "reason": "ready for checks", "commands": []}
RESEARCH = act("content.list", {"path": "/Game"})
CREATE = act("content.create_folder", {"path": "/Game/Target"})
CRITERIA = [{"id": "folder", "description": "Requested folder exists", "command": command("content.list", {"path": "/Game/Target"}, "check"),
             "path": "directory_exists", "operator": "equals", "value": True}]


class Planner:
    def __init__(self, steps, criteria=None):
        self.steps = deque(copy.deepcopy(steps))
        self.criteria = copy.deepcopy(CRITERIA if criteria is None else criteria)
        self.contexts = []
    def next_step(self, task, context):
        self.contexts.append(copy.deepcopy(context))
        return self.steps.popleft()
    def prepare_task(self, task, context):
        self.preparation_context = copy.deepcopy(context)
        return {"status": "ready", "goal": task, "criteria": self.criteria}


class World:
    timeout = 1
    def __init__(self, root=None):
        self.folders = {"/Game"}
        self.documents = []
        self.fail_next = False
        self.unknown_next = False
        if root:
            self.project_root = root
    def submit(self, document, **kwargs):
        self.documents.append(copy.deepcopy(document))
        if document.get("dry_run"):
            return {"success": True, "commands": []}
        results, changed = [], []
        for c in document["commands"]:
            action, args = c["action"], c["arguments"]
            data = {}
            success = True
            if action == "system.capabilities":
                data = {"actions": ["content.list", "content.create_folder"], "graph_bridge_available": False}
            elif action == "content.list":
                data = {"directory_exists": args.get("path", "/Game") in self.folders, "assets": []}
            elif action == "content.create_folder":
                if self.unknown_next:
                    raise UnrealExecutionError("Timed out")
                if self.fail_next:
                    self.fail_next, success = False, False
                else:
                    self.folders.add(args["path"])
                    changed.append(args["path"])
                data = {"path": args["path"]}
            results.append({"id": c["id"], "action": action, "success": success, "data": data,
                            **({"error": "native failure"} if not success else {})})
        return {"success": all(r["success"] for r in results), "commands": results, "changed_objects": changed}


class TaskAgentTests(unittest.TestCase):
    def test_runtime_change_restarts_discovery_without_erasing_audit(self):
        from unreal_harness.unreal.contracts.action_contract import CONTRACT_FINGERPRINT
        from unreal_harness.session.store import load_task
        class VersionedWorld(World):
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                for row in result['commands']:
                    if row['action'] == 'system.capabilities':
                        row['data']['contract_fingerprint'] = self.fingerprint
                return result
        class Stop(Planner):
            def prepare_task(self, task, context):
                self.preparation_context = context
                return {'status': 'unsupported', 'goal': task, 'criteria': [], 'reason': 'test'}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            world = VersionedWorld(root)
            world.fingerprint = 'old'
            with patch('unreal_harness.unreal.contracts.compatibility.CONTRACT_FINGERPRINT', 'old'):
                first = TaskAgent(world, Stop([RESEARCH])).run('Create a folder')
            world.fingerprint = CONTRACT_FINGERPRINT
            self.assertEqual(first['phase'], 'unsupported')
            second = Stop([RESEARCH])
            result = TaskAgent(world, second).resume(first['task_id'])
            self.assertEqual(result['phase'], 'unsupported')
            self.assertEqual(len(second.preparation_context['history']), 1)
            self.assertEqual(len(load_task(root, result['task_id'])['history']), 2)
            third = Stop([RESEARCH])
            retry = TaskAgent(world, third).resume(result['task_id'])
            self.assertEqual(retry['phase'], 'unsupported')
            self.assertEqual(len(third.preparation_context['history']), 2)
            self.assertEqual(len(load_task(root, retry['task_id'])['history']), 3)
            self.assertFalse(TaskAgent._only_discovery([{'phase': 'research', 'document': CREATE}]))

    def test_third_inspection_and_repeated_probe_recover_before_editing(self):
        class ResearchPlanner(Planner):
            probes = iter(["A", "B", "B", "C"])

            def prepare_task(self, task, context):
                path = next(self.probes, None)
                if path is None:
                    return super().prepare_task(task, context)
                return {"status": "inspect", "goal": task, "criteria": [],
                        "inspection": [command("content.list", {"path": "/Game/" + path})]}

        planner = ResearchPlanner([RESEARCH, CREATE, FINISH])
        agent = TaskAgent(World(), planner)
        result = agent.run("create folder")
        self.assertTrue(result["success"], result)
        self.assertEqual(planner.preparation_context["inspection_rounds_remaining"], 3)
        self.assertEqual(sum(e["kind"] == "inspection_repeated" for e in agent.events), 1)
        self.assertEqual([h["document"]["commands"][0]["arguments"]["path"] for h in agent.history
                          if h["phase"] == "criteria_inspection"], ["/Game/A", "/Game/B", "/Game/C"])

    def test_last_inspection_requires_a_decision_in_provider_schema(self):
        planner = OpenAICompatiblePlanner(model="test")
        context = {"action_catalog": describe_contract(["level.inspect"]), "history": [],
                   "inspection_rounds_remaining": 0}
        def decide(instruction, payload, schema, validate):
            self.assertEqual(payload["inspection_tools"], [])
            self.assertNotIn("inspection", schema["properties"])
            self.assertNotIn("inspect", schema["properties"]["status"]["enum"])
            clarification = {"status": "clarify", "goal": "place platform", "criteria": [],
                             "reason": "Where should the platform be placed?"}
            validate(clarification)
            return clarification
        with patch.object(planner, "_structured", side_effect=decide):
            self.assertEqual(planner.prepare_task("place platform", context)["status"], "clarify")

    def test_inspection_cap_enforced_even_if_planner_ignores_it(self):
        class EndlessPlanner(Planner):
            def prepare_task(self, task, context):
                path = "/Game/Probe" + str(len(context["history"]))
                return {"status": "inspect", "goal": task, "criteria": [],
                        "inspection": [command("content.list", {"path": path})]}

        agent = TaskAgent(World(), EndlessPlanner([RESEARCH]), max_inspection_rounds=1)
        result = agent.run("create folder")
        self.assertEqual(result["phase"], "criteria_inspection")
        self.assertEqual(sum(h["phase"] == "criteria_inspection" for h in agent.history), 1)
        self.assertFalse(result["changed_objects"])

    def test_criteria_can_request_new_reads_but_cannot_edit_or_repeat_them(self):
        detail = command("content.list", {"path": "/Game/Target"}, "detail")

        class InspectingPlanner(Planner):
            def __init__(self, probe, repeat=False):
                super().__init__([RESEARCH, CREATE, FINISH])
                self.probe, self.repeat = probe, repeat

            def prepare_task(self, task, context):
                if self.repeat or not any(entry["phase"] == "criteria_inspection" for entry in context["history"]):
                    return {"status": "inspect", "goal": task, "criteria": [], "inspection": [self.probe]}
                return super().prepare_task(task, context)

        for probe, repeat, succeeds in [(detail, False, True), (detail, True, False),
                                        (CREATE["commands"][0], False, False)]:
            with self.subTest(probe=probe, repeat=repeat):
                world = World()
                result = TaskAgent(world, InspectingPlanner(probe, repeat)).run("create folder")
                self.assertEqual(result["success"], succeeds, result)
                actual = [c for d in world.documents if not d.get("dry_run") for c in d["commands"]]
                self.assertEqual(actual.count(detail), int(probe == detail))
                self.assertEqual("/Game/Target" in world.folders, succeeds)
                if succeeds:
                    self.assertLess(actual.index(detail), actual.index(CREATE["commands"][0]))

    def test_play_acceptance_is_run_after_changes_and_gates_success(self):
        play = command("gameplay.verify_startup", {
            "world": "/Game/Arena.Arena", "game_mode": "/Script/Engine.GameMode",
            "pawn": "/Script/Engine.DefaultPawn"}, "play")
        criteria = CRITERIA + [{"id": "startup", "description": "Mode starts in Play", "command": play,
                               "path": "game_mode", "operator": "equals", "value": "/Script/Engine.GameMode"}]

        test = self

        class PlayWorld(World):
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                for item in result["commands"]:
                    if item["action"] == "system.capabilities":
                        item["data"]["actions"].append(play["action"])
                    elif item["action"] == play["action"]:
                        test.assertEqual("/Game/Target" in self.folders, self.expects_edit)
                        item["data"] = {"game_mode": "/Script/Engine.GameMode"}
                        if not self.play_passes:
                            item.update(success=False, error="Play assertion failed", error_code="play_assertion_failed")
                            result["success"] = False
                return result

        for passed in (True, False):
            with self.subTest(passed=passed):
                world = PlayWorld()
                world.play_passes = passed
                world.expects_edit = True
                result = TaskAgent(world, Planner([RESEARCH, CREATE, FINISH], criteria), max_steps=3).run("create folder")
                self.assertEqual(result["success"], passed, result)
                submissions = [d for d in world.documents if any(c["action"] == play["action"] for c in d["commands"])]
                self.assertEqual([d["commands"] for d in submissions], [[play]])

        world = PlayWorld()
        world.play_passes = True
        world.expects_edit = False
        planner = Planner([RESEARCH], criteria[1:])
        result = TaskAgent(world, planner, max_steps=2).run("Проверь в Play, что режим запускается")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["changed_objects"], [])
        self.assertEqual(len(planner.contexts), 1)
        self.assertTrue(planner.preparation_context["play_only"])

        world = PlayWorld()
        result = TaskAgent(world, Planner([])).run("Проверь в Play, что режим запускается", read_only=True)
        self.assertEqual(result["phase"], "unsupported")
        self.assertEqual(len(world.documents), 1)

    def test_research_precedes_frozen_criteria_and_mutation(self):
        world = World()
        planner = Planner([RESEARCH, CREATE, FINISH])
        result = TaskAgent(world, planner).run("create folder /Game/Target")
        self.assertTrue(result["success"], result)
        self.assertTrue(result["acceptance"][0]["success"])
        self.assertEqual(planner.preparation_context["history"][0]["phase"], "research")
        self.assertEqual(planner.contexts[-1]["history"][-1]["result"]["changed_objects"], ["/Game/Target"])

    def test_failed_task_criteria_trigger_another_step(self):
        world = World()
        planner = Planner([RESEARCH, act("content.create_folder", {"path": "/Game/Wrong"}), FINISH, CREATE, FINISH])
        result = TaskAgent(world, planner).run("create /Game/Target")
        self.assertTrue(result["success"], result)
        acceptances = [h for h in result["history"] if h["phase"] == "acceptance"]
        self.assertFalse(acceptances[0]["checks"][0]["success"])
        self.assertTrue(acceptances[1]["checks"][0]["success"])
        self.assertEqual(result["changed_objects"], ["/Game/Target", "/Game/Wrong"])

    def test_native_error_requires_inspection_before_revised_mutation(self):
        world = World()
        world.fail_next = True
        planner = Planner([RESEARCH, CREATE, RESEARCH, act("content.create_folder", {"path": "/Game/Target", "conflict_mode": "reuse"}), FINISH])
        result = TaskAgent(world, planner).run("create folder")
        self.assertTrue(result["success"], result)
        self.assertEqual(planner.contexts[2]["phase"], "reconcile")

    def test_mutation_during_reconciliation_is_rejected(self):
        world = World()
        world.fail_next = True
        result = TaskAgent(world, Planner([RESEARCH, CREATE, CREATE])).run("create")
        self.assertFalse(result["success"])
        self.assertIn("read-only", result["error"])

    def test_unknown_execution_status_is_never_retried(self):
        world = World()
        world.unknown_next = True
        planner = Planner([RESEARCH, CREATE, RESEARCH, CREATE])
        result = TaskAgent(world, planner).run("create")
        self.assertFalse(result["success"])
        self.assertIn("unknown", result["error"])
        self.assertEqual(len(planner.contexts), 2)

    def test_first_step_cannot_mutate(self):
        world = World()
        result = TaskAgent(world, Planner([CREATE])).run("create")
        self.assertFalse(result["success"])
        self.assertEqual(len(world.documents), 1)

    def test_model_cannot_change_criteria_after_preparation(self):
        class TamperingPlanner(Planner):
            def next_step(self, task, context):
                if context["criteria"]:
                    context["criteria"][0]["value"] = False
                return super().next_step(task, context)
        result = TaskAgent(World(), TamperingPlanner([RESEARCH, CREATE, FINISH])).run("create")
        self.assertTrue(result["success"], result)
        self.assertTrue(result["criteria"][0]["value"])

    def test_mutating_acceptance_rejected_before_changes(self):
        criteria = copy.deepcopy(CRITERIA)
        criteria[0]["command"] = CREATE["commands"][0]
        world = World()
        result = TaskAgent(world, Planner([RESEARCH, CREATE], criteria)).run("create")
        self.assertFalse(result["success"])
        self.assertEqual(world.folders, {"/Game"})

    def test_repeated_identical_mutation_is_blocked(self):
        result = TaskAgent(World(), Planner([RESEARCH, CREATE, CREATE])).run("create")
        self.assertFalse(result["success"])
        self.assertIn("identical", result["error"])

    def test_command_and_step_budgets_do_not_claim_completion(self):
        for limits in ({"max_commands": 3}, {"max_steps": 2}):
            with self.subTest(limits=limits):
                result = TaskAgent(World(), Planner([RESEARCH, CREATE, FINISH]), **limits).run("create")
                self.assertFalse(result["success"])
                self.assertIn("budget", result["error"])

    def test_reserved_commands_verify_existing_changes_before_budget_stop(self):
        world = World()
        next_write = act('content.create_folder', {'path': '/Game/Other'})
        result = TaskAgent(world, Planner([RESEARCH, CREATE, next_write]), max_commands=6).run('create')
        self.assertFalse(result['success'])
        self.assertEqual(result['phase'], 'budget')
        self.assertEqual(result['commands_submitted'], 6)
        self.assertTrue(result['acceptance'][0]['success'])
        self.assertNotIn('/Game/Other', world.folders)
        self.assertIn('reserved for verification', result['error'])

    def test_task_trace_survives_failure_and_contains_original_request(self):
        with tempfile.TemporaryDirectory() as directory:
            result = TaskAgent(World(Path(directory)), Planner([RESEARCH, CREATE, CREATE])).run("original request")
            trace = json.loads(Path(result["audit_path"]).read_text(encoding="utf-8"))
            self.assertEqual(trace["task"], "original request")
            self.assertFalse(trace["report"]["success"])
            self.assertTrue(trace["events"])

    def test_trace_write_failure_preserves_changed_objects_in_response(self):
        agent = TaskAgent(World(), Planner([RESEARCH, CREATE, FINISH]))
        def persist():
            if agent.changed:
                raise OSError("disk full")
        with patch.object(agent, "_persist", side_effect=persist):
            result = agent.run("create")
        self.assertFalse(result["success"])
        self.assertEqual(result["phase"], "audit")
        self.assertEqual(result["changed_objects"], ["/Game/Target"])
        self.assertTrue(result["partial_changes"])

    def test_missing_acceptance_response_cannot_pass(self):
        self.assertFalse(evaluate_criteria(CRITERIA, [])[0]["success"])

    def test_real_provider_and_agent_loop_with_scripted_model_responses(self):
        def response(value):
            return {"choices": [{"message": {"content": json.dumps(value)}}]}
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model="test")
        preparation = {"status": "ready", "goal": "create requested folder", "criteria": CRITERIA}
        with patch.object(planner, "_request", side_effect=[response(RESEARCH), response(preparation), response(CREATE), response(FINISH)]):
            result = TaskAgent(World(), planner).run("create folder /Game/Target")
        self.assertTrue(result["success"], result)

    def test_task_deadline_stops_after_slow_model_before_mutation(self):
        class SlowPlanner(Planner):
            def prepare_task(self, task, context):
                clock[0] += 10
                return super().prepare_task(task, context)
        clock = [100]
        world = World()
        with patch("unreal_harness.session.agent.time.monotonic", side_effect=lambda: clock[0]):
            result = TaskAgent(world, SlowPlanner([RESEARCH, CREATE]), task_timeout=5).run("create")
        self.assertFalse(result["success"])
        self.assertIn("time budget", result["error"])
        self.assertEqual(world.folders, {"/Game"})

    def test_read_only_result_contains_acceptance_observations(self):
        world = World()
        world.folders.add("/Game/Target")
        result = TaskAgent(world, Planner([RESEARCH, FINISH])).run("inspect target", read_only=True)
        self.assertTrue(result["success"])
        self.assertTrue(result["result"]["commands"][0]["data"]["directory_exists"])

    def test_empty_router_selection_does_not_claim_backend_is_unsupported(self):
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model="test")
        context = {"phase": "action", "action_catalog": describe_contract(),
                   "criteria": [], "history": [], "steps_remaining": 3, "read_only": False}
        with patch.object(planner, '_select_actions', return_value=set()), patch.object(planner, '_request', return_value={'choices': [{'message': {'content': json.dumps(CREATE)}}]}) as request:
            result = planner.next_step('create folder', context)
        self.assertEqual(result['status'], 'act')
        self.assertIn('content.create_folder', request.call_args.args[0]['messages'][1]['content'])


if __name__ == "__main__":
    unittest.main()
