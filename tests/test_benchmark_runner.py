import json
import runpy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/run_ue_benchmark.py"


class BenchmarkRunnerTests(unittest.TestCase):
    def test_native_uses_private_mailboxes_and_preserves_live_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            project = root / 'Test.uproject'
            project.write_text('{}')
            runtime = root / 'Content/Python'
            runtime.mkdir(parents=True)
            executor = runtime / 'execute_actions.py'
            executor.write_text('ACTIONS_FILE = os.path.join(SCRIPT_DIR, "actions.json")\n'
                                'RESULT_FILE = os.path.join(SCRIPT_DIR, "result.json")\n')
            editor = root / 'Editor.exe'
            editor.write_text('fixture')
            actions, result = runtime / 'actions.json', runtime / 'result.json'
            actions.write_bytes(b'old actions')
            result.write_bytes(b'old result')

            def commandlet(argv, **kwargs):
                wrapper = Path(next(arg[8:] for arg in argv if arg.startswith('-script=')))
                private_actions = wrapper.parent / 'actions.json'
                self.assertEqual(actions.read_bytes(), b'old actions')
                self.assertIn(repr(str(executor.resolve())), wrapper.read_text(encoding="utf-8"))
                document = json.loads(private_actions.read_text())
                (wrapper.parent / 'result.json').write_text(json.dumps({'run_id': document['run_id'], 'success': True}))
                return SimpleNamespace(returncode=0)

            with patch('subprocess.run', side_effect=commandlet):
                reply = self.module['_run_native']({'commands': []}, project, editor)
            self.assertTrue(reply['success'])
            self.assertEqual(actions.read_bytes(), b'old actions')
            self.assertEqual(result.read_bytes(), b'old result')

    @classmethod
    def setUpClass(cls):
        cls.module = runpy.run_path(str(RUNNER))

    def test_reference_manifest_dry_run_is_contract_only_not_native_coverage(self):
        manifest = self.module["load_manifest"](ROOT / "examples/benchmark-tasks.json")
        report = self.module["benchmark"](manifest)
        self.assertEqual(report["mode"], "contract")
        self.assertEqual(report["total_tasks"], 3)
        self.assertEqual(report["counts"], {"supported": 0, "contract_only": 3, "unsupported": 0, "failed": 0})
        self.assertIsNone(report["coverage_percent"])

    def test_manifest_rejects_duplicate_ids_and_shell_fields_are_ignored(self):
        manifest = {"version": "0.1", "tasks": [
            {"id": "same", "category": "supported", "shell": "rm -rf /", "document": {"commands": []}},
            {"id": "same", "category": "supported", "document": {"commands": []}},
        ]}
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate task id"):
                self.module["load_manifest"](manifest_path)

    def test_dry_run_envelope_classifies_failed_task(self):
        manifest = {"version": "0.1", "tasks": [{
            "id": "bad", "category": "supported", "document": {"commands": [
                {"id": "x", "action": "level.inspect", "arguments": {}},
                {"id": "x", "action": "level.inspect", "arguments": {}}
            ]}
        }]}
        report = self.module["benchmark"](manifest)
        self.assertEqual(report["counts"]["failed"], 1)
        self.assertEqual(report["tasks"][0]["category"], "failed")


if __name__ == "__main__":
    unittest.main()
