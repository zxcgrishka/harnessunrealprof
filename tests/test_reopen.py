import json
from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from unreal_harness.verification.reopen import _inventory, verify_saved_state


class ReopenTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / 'Test.uproject').write_text('{}')
        runtime = self.root / 'Content/Python'
        runtime.mkdir(parents=True)
        (runtime / 'execute_actions.py').write_text('# fixture')
        (runtime / 'init_unreal.py').write_text('raise RuntimeError("live watcher")')
        (runtime / 'actions.json').write_text('live actions')
        (runtime / 'result.json').write_text('live result')
        self.criteria = [{'id': 'state', 'description': 'Saved revision', 'command': {
            'id': 'check', 'action': 'asset.inspect', 'arguments': {'asset': '/Game/A.A'}},
            'path': 'exists_on_disk', 'operator': 'equals', 'value': True}]

    def run_child(self, args, **kwargs):
        clone = Path(args[1]).parent
        self.assertNotEqual(clone, self.root)
        runtime = clone / 'Content/Python'
        self.assertNotIn('raise', (runtime / 'init_unreal.py').read_text())
        doc = json.loads((runtime / 'actions.json').read_text())
        (runtime / 'result.json').write_text(json.dumps({'run_id': doc['run_id'], 'success': True,
            'changed_objects': [], 'commands': [{'id': 'reopen_0', 'success': True,
                                                'data': {'exists_on_disk': True}}]}))
        return types.SimpleNamespace(returncode=0)

    def test_inventory_accepts_equivalent_root_spelling(self):
        alias = self.root / 'Content' / '..'
        self.assertEqual(_inventory(alias), _inventory(self.root.resolve()))

    def test_fresh_process_reads_clone_and_preserves_live_mailbox(self):
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=self.run_child):
            result = verify_saved_state(self.root, self.criteria)
        self.assertTrue(result['success'], result)
        self.assertEqual((self.root / 'Content/Python/actions.json').read_text(), 'live actions')
        self.assertEqual((self.root / 'Content/Python/result.json').read_text(), 'live result')

    def test_original_disk_change_invalidates_success(self):
        def execute(args, **kwargs):
            value = self.run_child(args, **kwargs)
            (self.root / 'Content/other.uasset').write_bytes(b'new revision')
            return value
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            result = verify_saved_state(self.root, self.criteria)
        self.assertFalse(result['success'])
        self.assertIn('changed', result['error'])

    def test_child_error_overrides_success_envelope_and_preserves_diagnostics(self):
        def execute(args, **kwargs):
            self.run_child(args, **kwargs)
            logs = Path(args[1]).parent / 'Saved/Logs'
            logs.mkdir(parents=True)
            error = 'LogStaticMesh: Error: Bad MeshDescription on /Game/Example.Mesh'
            (logs / 'Test.log').write_text(
                'LogInit: unrelated\n' + error + '\nLogInit: Display: ' + error +
                '\nLogPython: Error: Bearer sensitive-token\n', encoding='utf8')
            return types.SimpleNamespace(returncode=1)
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            result = verify_saved_state(self.root, self.criteria)
        self.assertFalse(result['success'])
        self.assertIn('exit code 1', result['error'])
        self.assertEqual(result['error'].count('Bad MeshDescription on /Game/Example.Mesh'), 1)
        self.assertNotIn('sensitive-token', result['error'])
        self.assertNotIn('unrelated', result['error'])

    def test_no_mutations_or_unknown_map_are_dispatched(self):
        for action, args in [('project.save', {}), ('level.inspect', {})]:
            criteria = [dict(self.criteria[0], command={'id': 'check', 'action': action, 'arguments': args})]
            with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                    patch('unreal_harness.verification.reopen.subprocess.run') as run:
                self.assertFalse(verify_saved_state(self.root, criteria)['success'])
                run.assert_not_called()

    def test_wrong_correlation_or_partial_result_never_confirms_persistence(self):
        def execute(args, **kwargs):
            result = self.run_child(args, **kwargs)
            path = Path(args[1]).parent / 'Content/Python/result.json'
            data = json.loads(path.read_text())
            data['run_id'] = 'unrelated'
            path.write_text(json.dumps(data))
            return result
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            self.assertFalse(verify_saved_state(self.root, self.criteria)['success'])

    def test_gameplay_readback_reopens_switched_world(self):
        criteria = [dict(self.criteria[0], command={'id': 'level', 'action': 'gameplay.inspect_level', 'arguments': {}})]
        history = [{'result': {'commands': [
            {'action': 'project.inspect_state', 'success': True, 'data': {'world': '/Game/Old.Old'}},
            {'action': 'level.open', 'success': True, 'data': {'world': '/Game/Race.Race'}}]}}]
        def execute(args, **kwargs):
            script = Path(next(a[len('-script='):] for a in args if a.startswith('-script=')))
            source = script.read_text(encoding='utf8')
            self.assertIn("target = '/Game/Race'", source)
            self.assertNotIn('/Game/Old', source)
            self.assertIn('levels.load_level(target)', source)
            return self.run_child(args, **kwargs)
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute) as child:
            verify_saved_state(self.root, criteria, history)
        child.assert_called_once()

    def test_world_from_inspection_and_capabilities(self):
        criteria = [dict(self.criteria[0], command={'id': 'level', 'action': 'level.inspect', 'arguments': {}})]
        for action, data in [('project.inspect_state', {'world': '/Game/Maps/Test.Test'}),
                             ('system.capabilities', {'editor_world': '/Game/Maps/Test.Test'})]:
            history = [{'result': {'commands': [{'action': action, 'success': True, 'data': data}]}}]
            def execute(args, **kwargs):
                script = Path(next(a[len('-script='):] for a in args if a.startswith('-script=')))
                self.assertIn('/Game/Maps/Test', script.read_text(encoding='utf8'))
                return self.run_child(args, **kwargs)
            with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                    patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
                verify_saved_state(self.root, criteria, history)

    def test_snapshot_keeps_proxy_and_omits_mailbox(self):
        runtime = self.root / 'Content/Python'
        (runtime / 'mcp_proxy.py').write_text('# proxy')
        (runtime / 'harness.pending.json').write_text('pending')
        def execute(args, **kwargs):
            clone = Path(args[1]).parent / 'Content/Python'
            self.assertTrue((clone / 'mcp_proxy.py').is_file())
            self.assertNotEqual((clone / 'actions.json').read_text(), 'live actions')
            for name in ('result.json', 'harness.pending.json'):
                self.assertFalse((clone / name).exists())
            return self.run_child(args, **kwargs)
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            self.assertTrue(verify_saved_state(self.root, self.criteria)['success'])

    def test_shared_blueprint_probe_gets_distinct_command_ids(self):
        criteria = self.criteria + [dict(self.criteria[0], id='second')]
        def execute(args, **kwargs):
            runtime = Path(args[1]).parent / 'Content/Python'
            doc = json.loads((runtime / 'actions.json').read_text())
            self.assertEqual([c['id'] for c in doc['commands']], ['reopen_0', 'reopen_1'])
            (runtime / 'result.json').write_text(json.dumps({'run_id': doc['run_id'], 'success': True,
                'changed_objects': [], 'commands': [{'id': c['id'], 'success': True, 'data': {'exists_on_disk': True}}
                                                   for c in doc['commands']]}))
            return types.SimpleNamespace(returncode=0)
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            self.assertTrue(verify_saved_state(self.root, criteria)['success'])

    def test_project_modules_and_host_probes_above_model_limit(self):
        from unreal_harness.verification.acceptance import validate_criteria
        from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA
        for relative in ('Binaries/Win64/UnrealEditor-Test.dll', 'Source/Test/Test.Build.cs'):
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'project module')
        criteria = [dict(self.criteria[0], id='check_' + str(i)) for i in range(21)]
        with self.assertRaises(ValueError):
            validate_criteria(criteria, set(ACTION_METADATA))

        def execute(args, **kwargs):
            clone = Path(args[1]).parent
            self.assertTrue((clone / 'Binaries/Win64/UnrealEditor-Test.dll').is_file())
            self.assertTrue((clone / 'Source/Test/Test.Build.cs').is_file())
            runtime = clone / 'Content/Python'
            doc = json.loads((runtime / 'actions.json').read_text())
            self.assertEqual(len(doc['commands']), 21)
            (runtime / 'result.json').write_text(json.dumps({'run_id': doc['run_id'], 'success': True,
                'changed_objects': [], 'commands': [{'id': c['id'], 'success': True, 'data': {'exists_on_disk': True}}
                                                   for c in doc['commands']]}))
            return types.SimpleNamespace(returncode=0)
        with patch('unreal_harness.verification.reopen._editor', return_value=Path('Editor')), \
                patch('unreal_harness.verification.reopen.subprocess.run', side_effect=execute):
            self.assertTrue(verify_saved_state(self.root, criteria)['success'])
