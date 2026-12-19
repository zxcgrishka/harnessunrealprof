import sys
import types
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parents[1] / "templates/unreal-project/Content/Python"))
from backend_registry import BackendRegistry, BackendError, register_stock_backends


class StockBackendTests(unittest.TestCase):
    def setUp(self):
        self.registry = BackendRegistry()
        self.calls = []
        def actor(label):
            return types.SimpleNamespace(get_actor_label=lambda: label,
                get_path_name=lambda: '/Game/Map.Map:' + label,
                get_class=lambda: types.SimpleNamespace(get_path_name=lambda: '/Script/Engine.Actor'))
        subsystem = types.SimpleNamespace(get_all_level_actors=lambda: [actor('TowerB'), actor('TowerA'), actor('Ground')])
        self.unreal = types.SimpleNamespace(EditorActorSubsystem=object(), get_editor_subsystem=lambda _: subsystem)
        register_stock_backends(self.registry, self.unreal,
                               lambda a: self.calls.append(a.get_actor_label()) or {'label': a.get_actor_label()})

    def test_discovery_schema_and_bounded_native_read(self):
        meta = self.registry.capabilities()[0]
        self.assertEqual(meta['backend_id'], 'unreal.editor')
        self.assertEqual(set(meta['operations']), {'inspect'})
        schema = self.registry.describe('unreal.editor')['operations']['inspect']['arguments_schema']
        self.assertFalse(schema['additionalProperties'])
        self.assertEqual(schema['properties']['tool']['enum'], ['actors.summary'])
        reply = self.registry.invoke('unreal.editor', 'inspect', {'tool': 'actors.summary', 'query': 'tower', 'limit': 1})
        self.assertEqual(reply['total'], 2)
        self.assertTrue(reply['truncated'])
        self.assertEqual(reply['actors'], [{'label': 'TowerA'}])
        self.assertEqual(self.calls, ['TowerA'])

    def test_unknown_or_executable_payloads_are_rejected_before_native_read(self):
        for payload in ({}, {'tool': 'eval', 'code': 'anything'}, {'tool': 'actors.summary', 'python': 'x'},
                        {'tool': 'actors.summary', 'limit': True}, {'tool': 'actors.summary', 'limit': 1001},
                        {'tool': 'actors.summary', 'query': []}):
            with self.assertRaises(BackendError):
                self.registry.invoke('unreal.editor', 'inspect', payload)
        self.assertEqual(self.calls, [])
        for backend, operation in [('missing', 'inspect'), ('unreal.editor', 'mutate')]:
            with self.assertRaises(BackendError):
                self.registry.invoke(backend, operation, {'tool': 'actors.summary'})

    def test_unavailable_editor_is_discovered_without_authority(self):
        registry = BackendRegistry()
        register_stock_backends(registry, types.SimpleNamespace(), lambda a: {})
        self.assertFalse(registry.describe('unreal.editor')['operations']['inspect']['available'])
        with self.assertRaises(BackendError):
            registry.invoke('unreal.editor', 'inspect', {'tool': 'actors.summary'})

    def test_runtime_registration_changes_discovery_without_new_host_action(self):
        self.registry.register({'backend_id': 'test.read', 'version': '1', 'engine': 'test',
            'capabilities': ['ping'], 'operations': {'inspect': lambda p: {'pong': True}},
            'operation_schemas': {'inspect': {'type': 'object', 'additionalProperties': False}}})
        self.assertEqual(len(self.registry.capabilities()), 2)
        self.assertEqual(self.registry.invoke('test.read', 'inspect', {}), {'pong': True})
