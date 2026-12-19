import hashlib
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts.run_project_workflow import edit_sources, run_workflow


class ProjectWorkflowTests(unittest.TestCase):
    def test_zero_exit_without_test_report_is_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / 'Test.uproject'
            project.write_text('{}')
            editor = root / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe'
            editor.parent.mkdir(parents=True)
            editor.touch()
            with patch('scripts.run_project_workflow.subprocess.run', return_value=types.SimpleNamespace(returncode=0, stdout='', stderr='')):
                report = run_workflow(project, root, test_prefix='Project.Unit')
            self.assertFalse(report['success'])
            self.assertIn('report', report['steps'][0]['error'])

    def test_native_report_is_required_and_embedded(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / 'Test.uproject'
            project.write_text('{}')
            editor = root / 'Engine/Binaries/Win64/UnrealEditor-Cmd.exe'
            editor.parent.mkdir(parents=True)
            editor.touch()
            def execute(command, **kwargs):
                destination = Path(next(a.split('=', 1)[1] for a in command if a.startswith('-ReportExportPath=')))
                destination.mkdir(parents=True)
                (destination / 'index.json').write_text(json.dumps({'tests': [{'state': 'Success', 'testDisplayName': 'Unit'}]}))
                return types.SimpleNamespace(returncode=0, stdout='passed', stderr='')
            with patch('scripts.run_project_workflow.subprocess.run', side_effect=execute):
                report = run_workflow(project, root, test_prefix='Project.Unit')
            self.assertTrue(report['success'])
            self.assertEqual(report['steps'][0]['evidence']['tests'][0]['state'], 'Success')
            with self.assertRaises(ValueError):
                run_workflow(project, root, test_prefix='Project.Unit;Quit')


class SourceEditTests(unittest.TestCase):
    def test_preview_and_apply_exact_bytes(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / 'Game.uproject'
            project.write_text('{}')
            source = root / 'Source/Game/Actor.cpp'
            source.parent.mkdir(parents=True)
            original = b'int X = 1;\r\n'
            source.write_bytes(original)
            edits = [{'path': 'Source/Game/Actor.cpp', 'sha256': hashlib.sha256(original).hexdigest(),
                      'old': 'X = 1', 'new': 'X = 2'}]
            self.assertFalse(edit_sources(project, 'Source/Game', edits)['applied'])
            self.assertEqual(source.read_bytes(), original)
            self.assertTrue(edit_sources(project, 'Source/Game', edits, apply=True)['applied'])
            self.assertEqual(source.read_bytes(), b'int X = 2;\r\n')
            with self.assertRaises(ValueError): edit_sources(project, 'Source/Game', edits, apply=True)

    def test_entire_batch_validates_before_any_write(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            project = root / 'Game.uproject'
            project.write_text('{}')
            source = root / 'Source/Game/Actor.cpp'
            source.parent.mkdir(parents=True)
            source.write_bytes(b'old')
            edit = {'path': 'Source/Game/Actor.cpp', 'sha256': hashlib.sha256(b'old').hexdigest(), 'old': 'old', 'new': 'new'}
            for invalid in (dict(edit, path='../Outside.cpp'), dict(edit, path='Content/Actor.cpp'),
                            dict(edit, sha256='stale'), dict(edit, old='missing')):
                with self.assertRaises(ValueError): edit_sources(project, 'Source/Game', [edit, invalid], apply=True)
                self.assertEqual(source.read_bytes(), b'old')
            with self.assertRaises(ValueError): edit_sources(project, '../Outside', [edit], apply=True)
