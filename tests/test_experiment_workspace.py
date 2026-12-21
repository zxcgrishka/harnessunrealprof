import argparse
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from unreal_harness.execution import experiment_workspace as experiments


class ExperimentWorkspaceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / 'Source'
        self.source.mkdir()
        self.project = self.source / 'Test.uproject'
        self.project.write_text('{}')
        (self.source / 'Content').mkdir()
        (self.source / 'Content' / 'A.uasset').write_bytes(b'original')
        self.workspace = self.root / 'Experiment'
        closed = patch.object(experiments, '_closed')
        self.closed = closed.start()
        self.addCleanup(closed.stop)

    def create(self):
        experiments.create(self.project, self.workspace)

    def test_create_diff_restore_and_source_unchanged(self):
        self.create()
        (self.workspace / 'Content/A.uasset').write_bytes(b'new')
        (self.workspace / 'Content/B.uasset').write_bytes(b'added')
        (self.workspace / 'Test.uproject').unlink()
        changes = experiments.diff(self.workspace)
        self.assertEqual(changes, dict(added=['Content/B.uasset'], removed=['Test.uproject'], modified=['Content/A.uasset']))
        result = experiments.restore(self.workspace, 'initial')
        self.assertEqual(experiments.diff(self.workspace), dict(added=[], removed=[], modified=[]))
        self.assertEqual((self.source / 'Content/A.uasset').read_bytes(), b'original')
        self.assertFalse((self.source / 'Content/B.uasset').exists())
        self.assertEqual(experiments.diff(self.workspace, result['rescue']),
                         dict(added=['Test.uproject'], removed=['Content/B.uasset'], modified=['Content/A.uasset']))

    def test_empty_content_folders_and_file_directory_swaps_round_trip(self):
        (self.source / 'Content/Empty').mkdir()
        self.create()
        empty = self.workspace / 'Content/Empty'
        self.assertTrue(empty.is_dir())
        empty.rmdir()
        empty.write_bytes(b'changed')
        asset = self.workspace / 'Content/A.uasset'
        asset.unlink()
        (asset / 'Nested').mkdir(parents=True)
        self.assertIn('Content/A.uasset/Nested/', experiments.diff(self.workspace)['added'])
        result = experiments.restore(self.workspace, 'initial')
        self.assertTrue(empty.is_dir())
        self.assertEqual(asset.read_bytes(), b'original')
        experiments.restore(self.workspace, result['rescue'])
        self.assertTrue((asset / 'Nested').is_dir())
        self.assertEqual(empty.read_bytes(), b'changed')

    def test_open_editor_blocks_before_changes(self):
        self.create()
        (self.workspace / 'Content/A.uasset').write_bytes(b'changed')
        self.closed.side_effect = ValueError('Close the editor')
        with self.assertRaisesRegex(ValueError, 'Close the editor'):
            experiments.restore(self.workspace, 'initial')
        self.assertEqual((self.workspace / 'Content/A.uasset').read_bytes(), b'changed')

    def test_source_and_existing_directories_are_rejected(self):
        for target in [self.source, self.source / 'Nested', self.root]:
            with self.assertRaises(ValueError):
                experiments.create(self.project, target)
        with self.assertRaises(FileNotFoundError):
            experiments.restore(self.source, 'initial')

    def test_snapshot_corruption_never_restores(self):
        self.create()
        (self.workspace / '.harness-experiment/checkpoints/initial/files/Content/A.uasset').write_bytes(b'corrupt')
        with self.assertRaisesRegex(ValueError, 'integrity'):
            experiments.restore(self.workspace, 'initial')
        self.assertEqual((self.workspace / 'Content/A.uasset').read_bytes(), b'original')

    def test_snapshot_name_cannot_escape(self):
        self.create()
        for name in ['../bad', '/absolute', 'x/y', '..', '']:
            with self.assertRaises(ValueError):
                experiments.checkpoint(self.workspace, name)

    def test_manifest_cannot_redirect_restore_to_source(self):
        self.create()
        path = self.workspace / '.harness-experiment/manifest.json'
        value = json.loads(path.read_text())
        value['workspace'] = str(self.source)
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(ValueError, 'identity'):
            experiments.restore(self.workspace, 'initial')

    def test_saved_files_remain_outside_restore(self):
        self.create()
        saved = self.workspace / 'Saved/Logs'
        saved.mkdir(parents=True)
        (saved / 'log.txt').write_text('keep')
        experiments.restore(self.workspace, 'initial')
        self.assertEqual((saved / 'log.txt').read_text(), 'keep')

    def test_symlink_is_rejected(self):
        try:
            (self.source / 'Content/link').symlink_to(self.project)
        except OSError:
            self.skipTest('Symlink creation unavailable')
        with self.assertRaisesRegex(ValueError, 'Linked paths'):
            self.create()

    def test_cli_registration(self):
        parser = argparse.ArgumentParser()
        experiments.register(parser.add_subparsers(dest='command'))
        args = parser.parse_args(['experiment', 'create', '--project', str(self.project), '--workspace', str(self.workspace)])
        with patch('builtins.print'):
            self.assertEqual(experiments.dispatch(args), 0)
        args = parser.parse_args(['experiment', 'restore', '--workspace', str(self.workspace), 'initial'])
        with patch('builtins.print'):
            self.assertEqual(experiments.dispatch(args), 0)
