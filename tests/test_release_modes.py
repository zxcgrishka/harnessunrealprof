import importlib.util
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location('release_modes', Path(__file__).resolve().parents[1] / 'scripts/check_release.py')
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


class ReleaseModeTests(unittest.TestCase):
    def test_definition_validation_cannot_claim_model_inference(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'report.json'
            with patch.object(release.subprocess, 'run', return_value=SimpleNamespace(returncode=0, stdout='ok')) as run:
                self.assertEqual(release.main(['--output', str(output)]), 0)
            report = json.loads(output.read_text())
            self.assertFalse(report['model_inference_tested'])
            self.assertFalse(report['live_execution_requested'])
            self.assertTrue(any(g['name'] == 'live_suite_definition' for g in report['gates']))
            self.assertFalse(any('--disposable' in call.args[0] for call in run.call_args_list))

    def test_live_success_requires_evidence_validation(self):
        with tempfile.TemporaryDirectory() as folder:
            output = Path(folder) / 'report.json'
            def execute(command, **kwargs):
                evidence = 'scripts/validate_release_evidence.py' in command
                return SimpleNamespace(returncode=1 if evidence else 0, stdout='missing gameplay evidence' if evidence else 'ok')
            with patch.object(release.subprocess, 'run', side_effect=execute) as run:
                result = release.main(['--output', str(output), '--live-disposable', str(Path(folder)/'new'),
                    '--endpoint', 'http://fixture/v1', '--model', 'fixture', '--graph-plugin-package', folder,
                    '--play-fixture-project', folder])
            report = json.loads(output.read_text())
            self.assertEqual(result, 1)
            self.assertFalse(report['success'])
            self.assertFalse(report['model_inference_tested'])
            live = next(c.args[0] for c in run.call_args_list if '--disposable' in c.args[0])
            self.assertIn('--reopen', live)
            self.assertNotIn('--validate-only', live)

    def test_live_mode_rejects_missing_parameters_before_launch(self):
        with patch.object(release.subprocess, 'run') as run:
            with self.assertRaises(SystemExit):
                release.main(['--live-disposable', 'unused'])
            run.assert_not_called()
