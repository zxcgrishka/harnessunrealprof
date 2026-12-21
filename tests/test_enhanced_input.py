import unittest
from types import SimpleNamespace

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts.action_contract import CONTRACT_FINGERPRINT, validate_arguments
from unreal_harness.unreal.contracts.compatibility import runtime_catalog
from unreal_harness.unreal.planner import runtime_interfaces


class EnhancedInputTests(unittest.TestCase):
    def test_graph_requires_concrete_action(self):
        args = {'blueprint': '/Game/BP', 'node_id': 'event'}
        node = {'kind': 'enhanced_input_action'}
        for invalid in (node, dict(node, action='/Script/EnhancedInput.InputAction')):
            with self.assertRaises(ValueError):
                validate_arguments('blueprint.graph.add_node', dict(args, node=invalid))
        validate_arguments('blueprint.graph.add_node', dict(args, node=dict(node, action='/Game/IA.IA')))

    def test_live_bridge_limits_both_authoring_and_guidance(self):
        for supported in (False, True):
            kinds = ['function_call'] + (['enhanced_input_action'] if supported else [])
            caps = {'contract_fingerprint': CONTRACT_FINGERPRINT, 'graph_bridge_available': True,
                    'graph_bridge': {'node_kinds': kinds}}
            if supported:
                caps['scoped_input_component'] = '/Script/UnrealCodexInput.ScopedInputMappingComponent'
            catalog, _ = runtime_catalog(caps, ['blueprint.graph.add_node', 'graph.describe_node', 'blueprint.edit'], None)
            contracts = {m['name']: m['arguments_schema']['properties'] for m in catalog}
            variants = contracts['blueprint.graph.add_node']['node']['anyOf']
            self.assertEqual({v['properties']['kind']['const'] for v in variants}, set(kinds))
            self.assertEqual(set(contracts['graph.describe_node']['kind']['enum']), set(kinds))
            hints = runtime_interfaces({'action_catalog': catalog, 'capabilities': caps})
            self.assertEqual('input_event' in hints, supported)
            self.assertEqual('local_input' in hints, supported)

    def test_graph_link_preserves_semantics_without_title_matching(self):
        graph = {'nodes': [
            {'guid': 'a', 'class': 'Event', 'title': 'A', 'input_action': '/Game/IA.IA',
             'pins': [{'name': 'Triggered', 'direction': 'output', 'linked_to': ['b:execute']}]},
            {'guid': 'b', 'class': 'Call', 'title': 'B', 'function_name': 'Jump',
             'owner_class': '/Script/Engine.Character', 'pins': []}]}
        env = functions({'execute_graph_inspect'}, parse_graph_result=lambda value: value,
                        graph_bridge=lambda: SimpleNamespace(inspect_graph=lambda *args: graph))
        result = env['execute_graph_inspect']({'blueprint': '/Game/BP'})
        link, = result['connections']
        self.assertEqual(link['from']['input_action'], '/Game/IA.IA')
        self.assertEqual(link['to']['function_name'], 'Jump')
        self.assertEqual(result['pins'][0]['input_action'], '/Game/IA.IA')

    def test_possession_sequence(self):
        args = {'world': '/Game/Map', 'game_mode': '/Game/Mode', 'pawn': '/Game/Pawn'}
        release = {'kind': 'release_pawn'}
        acquire = {'kind': 'repossess_pawn'}
        check = {'kind': 'assert_mapping_context', 'asset': '/Game/IMC', 'active': True}
        validate_arguments('gameplay.verify_startup', dict(args, steps=[
            check, release, dict(check, active=False), acquire, check]))
        for invalid in ([acquire], [release, release], [release, {'kind': 'move_pawn', 'location': [0, 0, 0]}]):
            with self.assertRaises(ValueError):
                validate_arguments('gameplay.verify_startup', dict(args, steps=invalid))

    def test_mapping_priority_zero_is_active_even_without_pawn(self):
        statics = SimpleNamespace(get_player_pawn=lambda *a: None, get_player_controller=lambda *a: object())
        subsystem = SimpleNamespace()
        library = SimpleNamespace(call_method=lambda *a, **k: subsystem)
        unreal = SimpleNamespace(GameplayStatics=statics, EnhancedInputLocalPlayerSubsystem=SimpleNamespace(
            static_class=lambda: object()), get_default_object=lambda *a: library,
            load_asset=str, InputMappingContext=str)
        env = functions({'observe_play_step'}, unreal=unreal, require=lambda ok, *a: self.assertTrue(ok),
                        validate_game_path=str, asset_package_path=str, object_path=str, load_unreal_class=str)
        for value, expected in ((None, False), (0, True), (2, True), (False, False)):
            subsystem.has_mapping_context = lambda context: value
            step = {'kind': 'assert_mapping_context', 'asset': '/Game/IMC', 'active': expected}
            self.assertTrue(env['observe_play_step'](None, step, [])['passed'])
