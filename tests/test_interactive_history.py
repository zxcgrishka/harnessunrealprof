import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from unreal_harness.session import interactive
from unreal_harness.session import history as task_history


class InteractiveHistoryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "Test.uproject"
        self.project.write_text('{"EngineAssociation":"5.8"}', encoding="utf-8")
        self.identifier = "a" * 32
        self.state = {
            "schema_version": 1, "project": str(self.root), "task_id": self.identifier,
            "task": "Создай синий материал", "status": "stopped", "read_only": False,
            "criteria": [{"id": "blue"}, {"id": "assigned"}], "history": [],
            "events": [{"kind": "agent_step", "step": {"reason": "Создаю материал"}},
                       {"kind": "unreal_request", "document": {"commands": [{"action": "asset.create"}]}},
                       {"kind": "model_request", "payload": {"api_key": "never-display"}}],
            "report": {"phase": "verify", "outcome": "partial_success", "changed_objects": ["/Game/Blue"],
                       "error": "Назначение не подтверждено", "remaining_checks": ["assigned"],
                       "latest_acceptance": [{"id": "blue", "success": True}, {"id": "assigned", "success": False}]},
        }
        self.write_state()

    def write_state(self):
        path = self.root / "Saved/HarnessTasks" / (self.identifier + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.state, ensure_ascii=False), encoding="utf-8")

    def run_cli(self, prompts, model=""):
        calls = []
        settings = {"project": str(self.project), "model": model, "auto_editor": False}
        with patch.object(interactive, "load_settings", return_value=settings), \
             patch.object(interactive, "prepare_project", return_value=True) as prepare, \
             patch.object(interactive, "list_models", return_value=["fixture"]) as models, \
             patch("builtins.input", side_effect=prompts), redirect_stdout(io.StringIO()) as output:
            result = interactive.launch(["--no-editor"], cli_main=lambda values, **kwargs: calls.append(values))
        return result, output.getvalue(), calls, prepare, models

    def test_operator_result_and_session_modes(self):
        _, _, calls, _, _ = self.run_cli(["/plan создать материал", "создать материал",
                                          "/permissions read-only", "найди актор", "/exit"], model="fixture")
        self.assertEqual([cmd[cmd.index("--permissions") + 1] for cmd in calls], ["plan", "review", "read-only"])
        actors = [{"label": "Cube", "location": [1, 2, 3], "tags": ["Sample"]}]
        output = task_history.interactive_result({"success": True, "read_only": True, "task_id": self.identifier,
            "result": {"commands": [{"success": True, "data": {"actors": actors}}]}})
        for expected in ["Cube", "[1, 2, 3] см", "Sample", "/show " + self.identifier]:
            self.assertIn(expected, output)

    def test_views_are_available_without_model_and_do_not_execute(self):
        result, output, calls, prepare, models = self.run_cli(["/tasks", "/show", "/continue aaaa", "/tasks", "/exit"])
        self.assertEqual(result, 0)
        self.assertEqual(calls, [])
        models.assert_not_called()
        self.assertEqual(prepare.call_count, 1)  # Startup only, no command prepares execution.
        for expected in ["Создаю материал", "asset.create", "blue: OK", "assigned: FAIL", "/Game/Blue",
                         "Назначение не подтверждено", "* " + self.identifier, "действия пока не запускались"]:
            self.assertIn(expected, output)
        self.assertNotIn("never-display", output)

    def test_continue_context_applies_to_next_request_and_new_clears_it(self):
        _, _, calls, _, _ = self.run_cli(["/continue aaaa", "назначь материал", "/new", "новая задача", "/exit"], model="fixture")
        self.assertEqual(calls[0][:2], ["ask", "назначь материал"])
        self.assertEqual(calls[0][calls[0].index("--session") + 1], self.identifier)
        self.assertNotIn("--session", calls[1])

    def test_invalid_selection_keeps_existing_context(self):
        _, output, calls, _, _ = self.run_cli(["/continue aaaa", "/continue bbbb", "/continue ../bad", "дальше", "/exit"], model="fixture")
        self.assertIn("Задача не найдена", output)
        self.assertIn("однозначный префикс", output)
        self.assertEqual(calls[0][:2], ["resume", self.identifier])

    def test_continuation_is_scoped_to_selected_stopped_task(self):
        _, _, calls, _, _ = self.run_cli(["/continue aaaa", "Продолжай работу!", "дальше создай куб",
                                          "/plan дальше", "/new", "дальше", "/exit"], model="fixture")
        self.assertEqual(calls[0][:2], ["resume", self.identifier])
        self.assertEqual([cmd[0] for cmd in calls[1:]], ["ask"] * 3)
        self.state['status'] = 'completed'
        self.write_state()
        self.assertIsNone(task_history.continuation_target(self.project, self.identifier, "дальше"))

    def test_legacy_continuation_only_skips_unmodified_discovery(self):
        wrapper = dict(self.state, task_id='b' * 32, parent_task_id=self.identifier,
                       task='дальше', criteria=[], report={'phase': 'unsupported'},
                       events=[{'kind': 'unreal_request', 'document': {'commands': [{'action': 'level.inspect'}]}}])
        path = self.root / 'Saved/HarnessTasks' / (wrapper['task_id'] + '.json')
        path.write_text(json.dumps(wrapper), encoding='utf-8')
        self.assertEqual(task_history.continuation_target(self.project, wrapper['task_id'], 'continue'), self.identifier)
        wrapper['events'][0]['document']['commands'][0]['action'] = 'asset.create'
        path.write_text(json.dumps(wrapper), encoding='utf-8')
        self.assertEqual(task_history.continuation_target(self.project, wrapper['task_id'], 'continue'), wrapper['task_id'])

    def test_ambiguous_prefix_and_empty_history(self):
        rows = [{"task_id": "a" * 32}, {"task_id": "a" * 31 + "b"}]
        with self.assertRaisesRegex(ValueError, "Неоднозначный"):
            task_history.resolve_task_id(self.project, "aaa", tasks=rows)
        self.assertEqual(task_history.resolve_task_id(self.project, "a" * 32, tasks=rows), self.identifier)
        with self.assertRaisesRegex(ValueError, "пока нет"):
            task_history.resolve_task_id(self.project, tasks=[])
        self.assertIn("пока нет", task_history.format_tasks([]))

    def test_older_checkpoint_shows_unrun_checks_and_unconfirmed_execution(self):
        self.state["status"] = "running"
        self.state["report"].pop("latest_acceptance")
        output = task_history.format_task(self.state)
        self.assertIn("исполнение не подтверждено", output)
        self.assertIn("blue: не выполнена", output)
        self.assertIn("assigned: не выполнена", output)

    def test_show_missing_or_corrupt_task_keeps_cli_open(self):
        self.state["schema_version"] = 99
        self.write_state()
        _, output, calls, _, _ = self.run_cli(["/show", "/show bbbb", "/continue aaaa", "/exit"])
        self.assertEqual(calls, [])
        self.assertIn("Unsupported task checkpoint", output)
        self.assertIn("Задача не найдена", output)


if __name__ == "__main__":
    unittest.main()
