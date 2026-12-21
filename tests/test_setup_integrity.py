import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unreal_harness.session import interactive
from unreal_harness.cli import make_parser


class SetupIntegrityTests(unittest.TestCase):
    def test_provider_switch_never_sends_previous_key(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'Test.uproject'
            project.write_text('{}', encoding='utf8')
            settings = {'project': str(project), 'endpoint': 'https://old.example/v1',
                        'api_key': 'old-secret', 'editor': '', 'auto_editor': False}
            answers = [str(project), 'https://new.example/v1', 'model', '', 'нет']
            with patch.object(interactive, 'discover_projects', return_value=[]), \
                    patch.object(interactive, 'default_editor', return_value=''), \
                    patch.object(interactive, 'save_settings'), \
                    patch.object(interactive, 'list_models', return_value=[]) as models, \
                    patch('builtins.input', side_effect=answers), redirect_stdout(io.StringIO()):
                updated = interactive.configure(settings)
            self.assertEqual(models.call_args.kwargs['api_key'], '')
            self.assertEqual(updated['api_key'], '')
            self.assertEqual(settings['api_key'], 'old-secret')

    def test_unix_process_detection_checks_selected_project(self):
        project = str(Path('Test.uproject').resolve())
        with patch.object(interactive, 'os', SimpleNamespace(name='posix')), \
                patch.object(interactive.subprocess, 'run', return_value=SimpleNamespace(
                    returncode=0, stdout='/opt/UnrealEditor ' + project)):
            self.assertTrue(interactive.editor_running(project))
            self.assertFalse(interactive.editor_running('Other.uproject'))

    def test_task_defaults_reserve_time_for_play_and_require_review(self):
        parser = make_parser()
        args = parser.parse_args(['ask', '--project', 'Test.uproject', 'Inspect'])
        self.assertEqual(args.permissions, 'review')
        self.assertGreaterEqual(args.timeout, 60)

    def test_watcher_requires_confirmed_capabilities(self):
        settings = {"project": "Test.uproject"}
        with patch.object(interactive, "project_file", return_value="Test.uproject"), \
                patch.object(interactive, "FileExecutionTransport") as factory:
            send = factory.return_value.submit
            reply = {"id": "setup_ready", "success": True, "data": {"actions": ["level.inspect"]}}
            send.return_value = {"success": True, "commands": [reply]}
            self.assertEqual(interactive.confirm_watcher(settings), reply["data"])
            for change in ({"skipped": True}, {"data": {}}, {"success": False}, {"id": "other"}):
                send.return_value = {"success": True, "commands": [dict(reply, **change)]}
                with self.assertRaises(RuntimeError):
                    interactive.confirm_watcher(settings)

    def test_status_without_editor_never_publishes_a_request(self):
        settings = {"project": "Test.uproject", "model": "test"}
        with patch.object(interactive, "editor_running", return_value=False), \
                patch("unreal_harness.diagnostics.health.inspect_project", return_value=(Path("."), [])), \
                patch.object(interactive, "FileExecutionTransport") as transport, \
                patch.object(interactive, "list_models", return_value=["test"]):
            result = interactive.readiness_report(settings)
            transport.assert_not_called()
            checks = {c["name"]: c["status"] for c in result["checks"]}
            self.assertEqual(checks["editor"], "fail")
            self.assertEqual(checks["inference"], "warning")
            self.assertEqual(checks["model"], "pass")
