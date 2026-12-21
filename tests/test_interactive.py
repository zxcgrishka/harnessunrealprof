import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from unreal_harness.session import interactive
from unreal_harness.cli import main
from unreal_harness.providers.profile import profile


class InteractiveTests(unittest.TestCase):
    def test_contract_reload_refreshes_compatibility_and_validator_before_planning(self):
        with patch.object(interactive, '_LAST_VERSIONS', {'action_contract.py': 1, 'cli.py': 3}), \
                patch.object(interactive, '_module_versions', return_value={'action_contract.py': 2, 'cli.py': 3}), \
                patch('importlib.reload') as reload_module:
            interactive._reload_if_changed()
            modules = [call.args[0].__name__ for call in reload_module.call_args_list]
            for name in ('unreal.contracts.compatibility', 'verification.predicates'):
                self.assertLess(modules.index('unreal_harness.unreal.contracts.action_contract'), modules.index('unreal_harness.' + name))
                self.assertLess(modules.index('unreal_harness.' + name), modules.index('unreal_harness.unreal.planner'))
            interactive._reload_if_changed()
            self.assertEqual(reload_module.call_count, len(modules))

    def setUp(self):
        patcher = patch.object(interactive, "needs_native", return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def project(self, root):
        project = root / "Test.uproject"
        project.write_text('{"EngineAssociation":"5.8"}', encoding="utf-8")
        python = root / "Content/Python"
        python.mkdir(parents=True)
        (python / "execute_actions.py").write_text("# fixture")
        return project

    def test_no_arguments_open_interactive_entrypoint(self):
        with patch.object(interactive, "launch", return_value=0) as launch:
            self.assertEqual(main([]), 0)
            launch.assert_called_once_with([], cli_main=main, refresh=True)

    def test_start_cmd_runs_reload_before_a_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {'project': str(self.project(root)), 'model': 'fixture', 'auto_editor': False}
            with patch.object(interactive, 'load_settings', return_value=settings), \
                    patch.object(interactive, 'inspect_project', return_value=(root, [])), \
                    patch.object(interactive, 'list_models', return_value=['fixture']), \
                    patch.object(interactive, '_reload_if_changed') as refresh, \
                    patch('unreal_harness.cli.main', return_value=0) as dispatch, \
                    patch('builtins.input', side_effect=['/resume ' + 'a' * 32, '/exit']), redirect_stdout(io.StringIO()):
                self.assertEqual(main(['start', '--no-editor']), 0)
            refresh.assert_called_once()
            self.assertEqual(dispatch.call_args.args[0][:2], ['resume', 'a' * 32])
            self.assertTrue(dispatch.call_args.kwargs['auto_save'])

    def test_first_setup_saves_and_discovers_model_without_starting_services(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = self.project(root)
            settings = root / "settings.json"
            answers = [str(project), "http://localhost:9000/v1", "1", "", "нет"]
            with patch.object(interactive, "config_path", return_value=settings), patch.object(interactive, "discover_projects", return_value=[]), patch.object(interactive, "default_editor", return_value=""), patch.object(interactive, "list_models", return_value=["fixture"]), patch("builtins.input", side_effect=answers), patch.object(interactive.subprocess, "Popen") as launch, redirect_stdout(io.StringIO()):
                configured = interactive.configure({})
                self.assertEqual(interactive.load_settings(), {k: v for k, v in configured.items() if k != "api_key"})
                self.assertEqual(configured["model"], "fixture")
                self.assertFalse(configured["auto_editor"])
                launch.assert_not_called()
            self.assertNotIn("api_key", settings.read_text(encoding="utf-8"))
            with patch.object(interactive, "config_path", return_value=settings):
                interactive.save_settings(dict(configured, api_key="private-secret"))
            self.assertNotIn("private-secret", settings.read_text(encoding="utf-8"))

    def test_prompt_context_and_new_and_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = self.project(root)
            calls = []
            def cli(values, **kwargs):
                calls.append(values)
                kwargs["result_callback"]({"task_id": "task" + str(len(calls)), "audit_path": "fixture", "success": True})
                return 0
            settings = {"project": str(project), "model": "fixture", "endpoint": "http://localhost:9000/v1"}
            prompts = ["синий материал", "сделай темнее", "/new", "новая задача", "/resume saved", "/exit"]
            with patch.object(interactive, "load_settings", return_value=settings), patch.object(interactive, "inspect_project", return_value=(root, [])), patch.object(interactive, "list_models", return_value=["fixture"]), patch.object(interactive, "open_editor") as editor, patch("builtins.input", side_effect=prompts), redirect_stdout(io.StringIO()):
                self.assertEqual(interactive.launch(["--no-editor"], cli_main=cli), 0)
                editor.assert_not_called()
            self.assertIn("task1", calls[1])
            self.assertNotIn("--session", calls[2])
            self.assertEqual(calls[3][:2], ["resume", "saved"])

    def test_profile_and_model_commands_are_reachable_and_settings_reach_execution(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = {'project': str(self.project(root)), 'model': 'fixture', 'auto_editor': False}
            calls = []
            with patch.object(interactive, 'config_path', return_value=root / 'settings.json'), patch.object(interactive, 'load_settings', return_value=settings), patch.object(interactive, 'inspect_project', return_value=(root, [])), patch.object(interactive, 'list_models', return_value=['fixture']), patch('unreal_harness.providers.transport.model_info', return_value={'server_context': 8192}) as info, patch('unreal_harness.unreal.planner.OpenAICompatiblePlanner') as planner, patch('builtins.input', side_effect=['/profile max_mutations 1', '/profile max_steps 12', '/model-info', '/probe', 'create folder /Game/T', '/exit']), redirect_stdout(io.StringIO()) as output:
                planner.return_value.probe_capabilities.return_value = {'schema_constraint_probe': True}
                interactive.launch(['--no-editor'], cli_main=lambda values, **kwargs: calls.append(values))
            self.assertNotIn('Неизвестная команда', output.getvalue())
            info.assert_called_once()
            planner.return_value.probe_capabilities.assert_called_once_with(refresh=True)
            values = calls[0]
            configured = json.loads(values[values.index('--model-profile') + 1])
            self.assertEqual(configured['max_mutations'], 1)
            self.assertEqual(configured['max_steps'], 12)
            self.assertEqual(configured['progress_step_cap'], 30)
            self.assertNotIn('--max-steps', values)

    def test_cloud_context_and_inspection_profile_persist_and_reach_cli(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings_path = root / 'settings.json'
            settings = {'project': str(self.project(root)), 'model': 'cloud-model', 'auto_editor': False}
            calls = []
            prompts = ['/profile context_budget 32768', '/profile max_inspection_rounds 9', 'inspect level', '/exit']
            with patch.object(interactive, 'config_path', return_value=settings_path), patch.object(interactive, 'load_settings', return_value=settings), patch.object(interactive, 'inspect_project', return_value=(root, [])), patch.object(interactive, 'list_models', return_value=['cloud-model']), patch('builtins.input', side_effect=prompts), redirect_stdout(io.StringIO()):
                self.assertEqual(interactive.launch(['--no-editor'], cli_main=lambda values, **kwargs: calls.append(values)), 0)
            saved = json.loads(settings_path.read_text(encoding='utf-8'))['model_profile']
            self.assertEqual(saved['context_budget'], 32768)
            self.assertEqual(saved['max_inspection_rounds'], 9)
            sent = json.loads(calls[0][calls[0].index('--model-profile') + 1])
            self.assertEqual(sent, saved)
            with patch('unreal_harness.cli.inspect_project', return_value=(root, [])), patch('unreal_harness.cli.OpenAICompatiblePlanner') as planner, patch('unreal_harness.cli.TaskAgent') as agent, redirect_stdout(io.StringIO()):
                agent.return_value.run.return_value = {'success': True}
                self.assertEqual(main(['ask', 'inspect level', '--project', str(root), '--model', 'cloud-model', '--json', '--model-profile', json.dumps(sent)]), 0)
            self.assertEqual(agent.call_args.kwargs['max_inspection_rounds'], 9)
            self.assertEqual(planner.call_args.kwargs['profile']['context_budget'], 32768)
            self.assertEqual(agent.call_args.kwargs['max_steps'], 16)
            self.assertEqual(planner.call_args.kwargs['profile']['progress_step_cap'], 30)
            with patch('unreal_harness.cli.inspect_project', return_value=(root, [])), patch('unreal_harness.cli.OpenAICompatiblePlanner') as planner, patch('unreal_harness.cli.TaskAgent') as agent, redirect_stdout(io.StringIO()):
                agent.return_value.run.return_value = {'success': True}
                self.assertEqual(main(['ask', 'inspect level', '--project', str(root), '--model', 'cloud-model',
                                       '--json', '--max-steps=4']), 0)
            self.assertEqual(planner.call_args.kwargs['profile']['progress_step_cap'], 4)

    def test_inspection_profile_rejects_invalid_budgets(self):
        self.assertEqual(profile()['max_inspection_rounds'], 6)
        for value in (0, 13, True, 1.5, '6'):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'max_inspection_rounds'):
                profile({'max_inspection_rounds': value})

    def test_unavailable_api_keeps_cli_open_without_sending_task(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = self.project(root)
            settings = {"project": str(project), "model": "fixture"}
            with patch.object(interactive, "load_settings", return_value=settings), patch.object(interactive, "inspect_project", return_value=(root, [])), patch.object(interactive, "list_models", side_effect=RuntimeError("offline")), patch("builtins.input", side_effect=["материал", "/exit"]), redirect_stdout(io.StringIO()) as output:
                calls = []
                self.assertEqual(interactive.launch(["--no-editor"], cli_main=lambda *a, **k: calls.append(a)), 0)
                self.assertEqual(calls, [])
                self.assertIn("CLI остаётся открытым", output.getvalue())

    def test_existing_editor_is_not_launched_again(self):
        with patch.object(interactive, "project_file", return_value="fixture.uproject"), patch.object(interactive, "editor_running", return_value=True), patch.object(interactive, "confirm_watcher"), patch.object(interactive.subprocess, "Popen") as launch, redirect_stdout(io.StringIO()):
            interactive.open_editor({"project": "fixture.uproject"})
            launch.assert_not_called()

    def test_incomplete_project_requires_explicit_install(self):
        failures = [{"name": "plugins", "status": "fail", "message": "missing"}]
        with patch.object(interactive, "inspect_project", return_value=(Path("."), failures)), patch.object(interactive, "install_runtime") as install, patch.object(interactive, "open_editor") as editor, redirect_stdout(io.StringIO()):
            self.assertFalse(interactive.prepare_project({"project": "Test.uproject"}, start_editor=True))
            install.assert_not_called()
            editor.assert_not_called()

    def test_unknown_execution_is_not_repaired_or_sent_to_model(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = self.project(root)
            checks = [{"name": "pending", "status": "fail", "message": "Unknown execution"}]
            settings = {"project": str(project), "model": "fixture"}
            with patch.object(interactive, "load_settings", return_value=settings), patch.object(interactive, "inspect_project", return_value=(root, checks)), patch.object(interactive, "list_models") as models, patch.object(interactive, "install_runtime") as install, patch("builtins.input", side_effect=["создай материал", "/exit"]), redirect_stdout(io.StringIO()):
                self.assertEqual(interactive.launch(["--no-editor"]), 0)
                install.assert_not_called()
                models.assert_not_called()

    def test_invalid_settings_can_be_replaced_with_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = self.project(root)
            settings = {"project": str(project), "auto_editor": False}
            with patch.object(interactive, "load_settings", side_effect=ValueError("bad settings")), patch.object(interactive, "configure", return_value=settings) as setup, patch.object(interactive, "inspect_project", return_value=(root, [])), patch("builtins.input", side_effect=["/exit"]), redirect_stdout(io.StringIO()):
                self.assertEqual(interactive.launch(["--setup"]), 0)
                setup.assert_called_once_with({})
