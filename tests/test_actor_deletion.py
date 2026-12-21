import unittest
from contextlib import nullcontext
from types import SimpleNamespace

import test_executor_contract
from unreal_harness.unreal.contracts.action_contract import validate_document
from unreal_harness.cli import delete_actor
from unreal_harness.policy import missing_explicit_capability

PATH = '/Game/Map.Map:PersistentLevel.Actor_0'


class DeletionTests(unittest.TestCase):
    def test_executor_deletes_only_exact_actor_and_records_path(self):
        exact = SimpleNamespace(get_path_name=lambda: PATH, get_actor_label=lambda: 'Marker')
        other = SimpleNamespace(get_path_name=lambda: PATH + '1', get_actor_label=lambda: 'Marker')
        deleted = []
        subsystem = SimpleNamespace(get_all_level_actors=lambda: [exact, other],
                                    destroy_actor=lambda actor: deleted.append(actor) or True)
        def configure(unreal):
            unreal.EditorActorSubsystem = object()
            unreal.get_editor_subsystem = lambda _: subsystem
            unreal.ScopedEditorTransaction = lambda _: SimpleNamespace(cancel=lambda: None)
        document = {'commands': [{'id': 'delete', 'action': 'level.delete_actor',
                                  'arguments': {'actor_path': PATH, 'confirmed': True}}]}
        result = test_executor_contract.ExecutorContractTests().run_document(document, configure)
        self.assertTrue(result['success'], result)
        self.assertEqual(deleted, [exact])
        self.assertEqual(result['changed_objects'], [PATH])
        with self.assertRaisesRegex(ValueError, 'standalone operator'):
            validate_document(document, planner=True)
        document['commands'].append({'id': 'save', 'action': 'project.save', 'arguments': {}})
        with self.assertRaisesRegex(ValueError, 'standalone operator'):
            validate_document(document)

    def test_confirmation_and_exact_absence_check(self):
        class Transport:
            session = staticmethod(nullcontext)
            def __init__(self, ambiguous=False):
                self.calls = []
                self.ambiguous = ambiguous
            def submit(self, doc):
                self.calls.append(doc)
                action = doc['commands'][0]['action']
                if action == 'level.inspect':
                    check = 'actor_path' in doc['commands'][0]['arguments']
                    return {'success': True, 'commands': [{'data': {'total': 0 if check else (2 if self.ambiguous else 1),
                        'actors': [] if check else [{'path': PATH, 'label': 'Marker'}]}}]}
                return {'success': True}
        for confirm, ambiguous, expected in [(False, False, False), (True, True, False), (True, False, True)]:
            with self.subTest(confirm=confirm, ambiguous=ambiguous):
                t = Transport(ambiguous)
                result = delete_actor(t, {'actor_label': 'Marker'}, lambda _: confirm)
                self.assertEqual(result['success'], expected)
                writes = [d['commands'][0] for d in t.calls if not d.get('dry_run')
                          and d['commands'][0]['action'] == 'level.delete_actor']
                self.assertEqual(len(writes), int(expected))
                if expected:
                    self.assertEqual(writes[0]['arguments']['actor_path'], PATH)
                    self.assertEqual(t.calls[-1]['commands'][0]['arguments']['actor_path'], PATH)

    def test_bulk_cleanup_remains_unavailable(self):
        self.assertTrue(missing_explicit_capability('удали все объекты на карте', {'level.delete_actor'}))
        self.assertIsNone(missing_explicit_capability('удали узел в графе', {'blueprint.graph.remove_node'}))
