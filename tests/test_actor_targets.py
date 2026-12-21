import copy
import unittest
from unittest.mock import patch

from unreal_harness.unreal.scene.actor_targets import actor_target, actor_coverage_errors, editor_only_request
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.recipes import explicit_requirements
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ActionSelection


class ActorTargetTests(unittest.TestCase):
    def test_future_play_does_not_force_game_start_during_asset_authoring(self):
        task = "Implement the player movement component for a playable game"
        context = {"phase": "research", "history": [], "criteria": [], "read_only": False,
                   "steps_remaining": 5, "host_discovery": True, "action_catalog": describe_contract()}
        for later, requested in ((True, False), (False, False), (True, True)):
            planner = OpenAICompatiblePlanner(model="fixture", profile={"probe_schema": False})
            planner.prompt_context = {"current_task": task, "verification": "inspect", "later_play": later}
            selected = ActionSelection({"blueprint.create", "gameplay.verify_startup"}, playable=True)
            with patch.object(planner, "_select_actions", return_value=selected):
                planner.next_step(task, dict(context, play_requested=requested))
            scope = planner._resolved_capability_scope
            self.assertEqual(scope["playable"], requested or not later)
            self.assertEqual("gameplay.verify_startup" in scope["actions"], requested or not later)

    def test_find_is_read_only_unless_followed_by_an_edit(self):
        from unreal_harness.policy import infer_read_only
        self.assertTrue(infer_read_only("Найди актор с меткой Test"))
        self.assertTrue(infer_read_only("Search for actor A"))
        self.assertFalse(infer_read_only("Найди актор и перемести его"))
        self.assertFalse(infer_read_only("Find actor A and rename it"))

    def test_tools_are_not_object_names_and_transforms_must_match_together(self):
        task = ("Создай актор с точной меткой My_Cube, тегом Target, положением [1,2,3] "
                "и масштабом [2,3,4]. Используй level.spawn_actor.")
        expected = {"label": "My_Cube", "tags": ["Target"], "location": [1, 2, 3], "scale": [2, 3, 4]}
        self.assertEqual(actor_target(task), expected)
        self.assertEqual(explicit_requirements(task), ["My_Cube"])
        check = {"command": {"action": "level.inspect"}, "path": "actors", "operator": "contains", "value": expected}
        self.assertFalse(actor_coverage_errors(task, [check]))
        for field in expected:
            incomplete = copy.deepcopy(check)
            del incomplete["value"][field]
            self.assertTrue(actor_coverage_errors(task, [incomplete]))
        self.assertFalse(editor_only_request(task + " Проверь в Play."))
        self.assertTrue(editor_only_request("Создай Blueprint BP_Thing в /Game/Props."))
        self.assertFalse(editor_only_request("Create Blueprint BP_Thing in /Game/Props for a playable game."))
        self.assertFalse(actor_target("Create two actors with label A and label B"))

    def test_explicit_actor_inspection_survives_wrong_tool_selection(self):
        task = 'Find actor with exact label "Test Actor" at location=[10,20,30]'
        planner = OpenAICompatiblePlanner(model="fixture", profile={"probe_schema": False})
        context = {"phase": "research", "history": [], "criteria": [], "read_only": True, "steps_remaining": 5,
                   "host_discovery": True, "action_catalog": describe_contract()}
        with patch.object(planner, "_select_actions", return_value=ActionSelection({"object.inspect"}, playable=True)):
            step = planner.next_step(task, context)
        self.assertEqual(step["commands"][0]["arguments"], {"actor_label": "Test Actor"})
        with patch.object(planner, "_structured", return_value={"scope": "actor_record"}):
            preparation = planner.prepare_task(task, context)
        self.assertEqual(preparation["criteria"][0]["value"], {"label": "Test Actor", "location": [10, 20, 30]})
        self.assertEqual(planner.next_step(task, dict(context, phase="action", criteria=preparation["criteria"]))["status"], "finish")

    def test_scene_request_is_not_a_play_session(self):
        task = "Place actor with label Box_A using level.spawn_actor at position [2,3,4]"
        planner = OpenAICompatiblePlanner(model="fixture", profile={"probe_schema": False})
        context = {"phase": "research", "history": [], "criteria": [], "read_only": False, "steps_remaining": 5,
                   "host_discovery": True, "action_catalog": describe_contract()}
        with patch.object(planner, "_select_actions", return_value=ActionSelection({"level.inspect", "gameplay.verify_startup"}, playable=True)):
            step = planner.next_step(task, context)
        self.assertFalse(planner._resolved_capability_scope["playable"])
        self.assertNotIn("gameplay.verify_startup", planner._resolved_capability_scope["actions"])
        self.assertIn("level.spawn_actor", planner._resolved_capability_scope["actions"])
        self.assertIn("asset.search", {c["action"] for c in step["commands"]})
