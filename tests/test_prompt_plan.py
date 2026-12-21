import copy
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

from unreal_harness.execution.transport import UnrealExecutionError
from unreal_harness.planning.prompt_plan import resume_prompt, run_prompt
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


def command(action, arguments=None, ident="step"):
    return {"id": ident, "action": action, "arguments": arguments or {}}


def act(action, arguments=None):
    return {"status": "act", "reason": "next step", "commands": [command(action, arguments)]}


RESEARCH = act("content.list", {"path": "/Game"})


class Planner:
    def __init__(self, fail_second=False):
        self.fail_second = fail_second
        self.steps = {}
        self.plan_calls = []

    def plan_tasks(self, task, context):
        self.plan_calls.append((task, context))
        return ["Create first room", "Create second room"]

    def next_step(self, task, context):
        steps = self.steps.setdefault(task, deque([
            RESEARCH,
            act("content.create_folder", {"path": "/Game/" + ("First" if "first" in task else "Second")}),
            {"status": "finish", "reason": "done", "commands": []},
        ]))
        step = copy.deepcopy(steps.popleft())
        if self.fail_second and "second" in task and step["commands"][0]["action"] == "content.create_folder":
            step["commands"][0]["arguments"]["path"] = "/Game/Failure"
        return step

    def prepare_task(self, task, context):
        path = "/Game/" + ("First" if "first" in task else "Second")
        return {"status": "ready", "goal": task, "criteria": [{
            "id": "folder", "description": "Folder exists",
            "command": command("content.list", {"path": path}, "check"),
            "path": "directory_exists", "operator": "equals", "value": True,
        }]}


class World:
    timeout = 1

    def __init__(self, root):
        self.folders = {"/Game"}
        self.documents = []
        self.project_root = root

    def submit(self, document, **kwargs):
        self.documents.append(copy.deepcopy(document))
        if document.get("dry_run"):
            return {"success": True, "commands": []}
        results, changed = [], []
        for item in document["commands"]:
            action, args = item["action"], item["arguments"]
            if action == "system.capabilities":
                data = {"actions": ["content.list", "content.create_folder"], "graph_bridge_available": False}
                success = True
            elif action == "content.list":
                data, success = {"directory_exists": args.get("path", "/Game") in self.folders, "assets": []}, True
            elif action == "content.create_folder":
                success = args["path"] != "/Game/Failure"
                if success:
                    self.folders.add(args["path"])
                    changed.append(args["path"])
                data = {"path": args["path"]}
            else:
                data, success = {}, False
            results.append({"id": item["id"], "action": action, "success": success, "data": data,
                            **({"error": "native failure"} if not success else {})})
        return {"success": all(item["success"] for item in results), "commands": results, "changed_objects": changed}


class PromptPlanTests(unittest.TestCase):
    def test_legacy_plan_uses_saved_root_policy_on_resume(self):
        from unreal_harness.planning.prompt_plan import stage_read_only
        plan = {"read_only": False, "items": [
            {"title": "Осмотри карту, создай копию. Исходник не изменяй.", "status": "active"}]}
        self.assertFalse(stage_read_only(plan))
        plan["read_only"] = True
        self.assertTrue(stage_read_only(plan))

    def test_scoped_prohibition_does_not_hide_writes_in_first_or_later_stage(self):
        title = ('Осмотри текущий мир Unreal Editor и содержимое /Game. Если подходящего рабочего уровня нет, '
                 'выбери обнаруженную Engine-карту только как шаблон, создай новый уровень /Game/Racing/RacingTrack, '
                 'открой именно его, повторно проверь мир и сохрани его; Engine-карты не изменяй.')
        target = "/Game/Racing/RacingTrack"

        class MapWorld(World):
            active = "/Temp/Untitled_1.Untitled_1"

            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                for item in result["commands"]:
                    if item["action"] == "system.capabilities":
                        item["data"]["actions"].extend(["level.open", "gameplay.inspect_level"])
                    if item["action"] in ("level.open", "gameplay.inspect_level"):
                        if item["action"] == "level.open":
                            self.active = target + ".RacingTrack"
                        item.update(success=True, data={"world": self.active})
                        item.pop("error", None)
                        result["success"] = True
                return result

        class MapPlanner(Planner):
            def prepare_task(self, task, context):
                if task != title:
                    return super().prepare_task(task, context)
                return {"status": "ready", "goal": task, "criteria": [{
                    "id": "map", "description": "Active map", "command": command("gameplay.inspect_level"),
                    "path": "world", "operator": "equals", "value": target + ".RacingTrack"}]}

        planner = MapPlanner()
        planner.steps[title] = deque([RESEARCH, act("level.open", {
            "level": target, "template": "/Engine/Maps/Templates/Template_Default"}),
            {"status": "finish", "reason": "done", "commands": []}])
        planner.plan_tasks = lambda *_: [{"title": title, "access": "write"},
                                        {"title": "Create first room; исходный шаблон не изменяй", "access": "write"}]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Test.uproject").write_text("{}")
            world = MapWorld(root)
            with patch("unreal_harness.verification.reopen.verify_saved_state", return_value={
                    "success": True, "checks": [], "result": {"commands": []}}) as reopened:
                result = run_prompt(TaskAgent(world, planner), "Создай игру и сохрани изменения")
            reopened.assert_called_once()
            self.assertTrue(result["success"], result)
            self.assertEqual(world.active, target + ".RacingTrack")
            self.assertIn("/Game/First", world.folders)

    def test_stage_access_cannot_override_user_session_or_read_stage_on_resume(self):
        for request, mode, access in (("Read only, inspect this", "auto", "write"),
                                      ("Create rooms", "read-only", "write"),
                                      ("Create rooms", "auto", "read")):
            with self.subTest(request=request, mode=mode), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                (root / "Test.uproject").write_text("{}")
                world, planner = World(root), Planner()
                planner.plan_tasks = lambda *_: [{"title": "Create first room", "access": access},
                                                {"title": "Create second room", "access": "write"}]
                agent = TaskAgent(world, planner, permissions=mode)
                result = run_prompt(agent, request)
                self.assertFalse(result["success"])
                self.assertNotIn("content.create_folder", agent.available_actions)
                resumed = TaskAgent(world, Planner())
                retry = resume_prompt(resumed, result["task_id"])
                self.assertFalse(retry["success"])
                self.assertNotIn("content.create_folder", resumed.available_actions)
                self.assertEqual(world.folders, {"/Game"})

    def test_planner_establishes_project_map_before_scene_edits(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
        tasks = [{'title': 'Inspect current world and open /Game/Racing/Maps/Race', 'access': 'write'},
                 {'title': 'Build track in /Game/Racing/Maps/Race', 'access': 'write'}]
        with patch.object(planner, '_structured', return_value={'tasks': tasks}) as structured:
            self.assertEqual(planner.plan_tasks('Build a race from scratch',
                                               {'single_outcome': False, 'read_only': False}), tasks)
        instruction = structured.call_args.args[0]
        self.assertIn('level.open', instruction)
        self.assertIn('Engine maps are template sources only', instruction)
        self.assertIn('then reinspect the opened world', instruction)
        self.assertIn('Read-only tasks must not open or create maps', instruction)

    def test_short_prompt_runs_planned_tasks_in_order_and_chains_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Test.uproject").write_text("{}")
            agent = TaskAgent(World(root), Planner())
            result = run_prompt(agent, "Build a tiny outpost")

        self.assertTrue(result["success"], result)
        self.assertEqual(agent.planner.plan_calls[0][0], "Build a tiny outpost")
        self.assertEqual([item["title"] for item in result["prompt_plan"]["items"]],
                         ["Create first room", "Create second room"])
        self.assertEqual([item["status"] for item in result["prompt_plan"]["items"]],
                         ["verified", "verified"])
        self.assertEqual(result["task_id"], result["prompt_plan"]["items"][-1]["task_id"])
        self.assertEqual(result["parent_task_id"], result["prompt_plan"]["items"][0]["task_id"])

    def test_failed_planned_task_stops_before_later_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Test.uproject").write_text("{}")
            agent = TaskAgent(World(root), Planner(fail_second=True))
            result = run_prompt(agent, "Build a tiny outpost")

        self.assertFalse(result["success"])
        self.assertEqual([item["status"] for item in result["prompt_plan"]["items"]],
                         ["verified", "active"])
        self.assertEqual(result["prompt_plan"]["items"][1]["task_id"], result["task_id"])
        self.assertEqual(len(agent.planner.plan_calls), 1)

    def test_resume_failed_planned_task_continues_saved_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "Test.uproject").write_text("{}")
            world = World(root)
            agent = TaskAgent(world, Planner(fail_second=True))
            failed = run_prompt(agent, "Build a tiny outpost")
            self.assertFalse(failed["success"])

            resumed_agent = TaskAgent(world, Planner())
            completed = resume_prompt(resumed_agent, failed["task_id"])

            self.assertTrue(completed["success"], completed)
            self.assertEqual([item["status"] for item in completed["prompt_plan"]["items"]],
                             ["verified", "verified"])
            self.assertEqual(completed["parent_task_id"], failed["task_id"])


if __name__ == "__main__":
    unittest.main()
