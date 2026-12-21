import unittest

from unreal_harness.unreal.contracts.action_contract import RESULT_SCHEMAS, check, describe_contract
from unreal_harness.verification.predicates import result_field, result_hints
from unreal_harness.verification.acceptance import validate_criteria


class GraphReadContractTests(unittest.TestCase):
    def test_function_discovery_and_pin_identity_without_blueprint_indices(self):
        from test_runtime_discovery import functions
        import types
        class Owner:
            def get_path_name(self):
                return '/Script/Test.Device'
        owner = Owner()
        def reflected(name):
            return types.SimpleNamespace(get_name=lambda: name, get_outer=lambda: owner,
                                         get_path_name=lambda: owner.get_path_name() + ':' + name)
        engine = types.SimpleNamespace(Class=Owner, Function=object,
                                       ObjectIterator=lambda cls: [reflected('ToggleLight'), reflected('Toggle')])
        native = {'nodes': [{'guid': 'n1', 'title': 'Toggle', 'class': '/Script/Test.Node',
                             'pins': [{'name': 'Enabled', 'default_value': 'true', 'direction': 'input'}]}]}
        ns = functions({'execute_graph_search_functions', 'execute_graph_inspect'}, unreal=engine,
                       require=lambda *args: None, parse_graph_result=lambda value: value,
                       graph_bridge=lambda: types.SimpleNamespace(inspect_graph=lambda *args: native))
        page = ns['execute_graph_search_functions']({'query': 'toggle', 'limit': 1})
        check(page, RESULT_SCHEMAS['graph.search_functions'], 'result')
        self.assertEqual(page['matches'][0]['function'], 'Toggle')
        self.assertTrue(page['has_more'])
        result = ns['execute_graph_inspect']({'blueprint': '/Game/Test'})
        check(result, RESULT_SCHEMAS['blueprint.graph.inspect'], 'result')
        self.assertEqual(result['pins'][0]['node_title'], 'Toggle')
        self.assertEqual(result['pins'][0]['default_value'], 'true')

    def test_connections_and_pin_defaults_have_native_result_contracts(self):
        value = {'success': True, 'blueprint': '/Game/BP_Test', 'graph': 'EventGraph',
                 'nodes': [{'guid': 'abc', 'class': '/Script/BlueprintGraph.K2Node_CallFunction',
                            'title': 'Call', 'x': 0, 'y': 0, 'pins': [
                                {'name': 'Value', 'direction': 'input', 'category': 'float',
                                 'subcategory': '', 'default_value': '0.5', 'linked_to': []}]}],
                 'connections': [{'from': {'guid': 'abc', 'class': '/Script/BlueprintGraph.K2Node_CallFunction',
                                          'title': 'Call', 'pin': 'then'},
                                  'to': {'guid': 'def', 'class': '/Script/BlueprintGraph.K2Node_CallFunction',
                                         'title': 'Other', 'pin': 'execute'}}]}
        check(value, RESULT_SCHEMAS['blueprint.graph.inspect'], 'native')
        for path in ('nodes.0.pins.0.default_value', 'connections.0.from.pin', 'connections.0.to.guid'):
            self.assertEqual(result_field('blueprint.graph.inspect', path)[0]['type'], 'string')
        criterion = {'id': 'link', 'description': 'Expected directed graph link',
                     'command': {'id': 'graph', 'action': 'blueprint.graph.inspect',
                                 'arguments': {'blueprint': '/Game/BP_Test'}},
                     'path': 'connections', 'operator': 'contains',
                     'value': {'from': {'guid': 'abc', 'pin': 'then'}, 'to': {'guid': 'def', 'pin': 'execute'}}}
        validate_criteria([criterion], {'blueprint.graph.inspect'})
        for path in ('nodes.0.function_name', 'connections.0.from.input_action', 'connections.0.to.owner_class'):
            self.assertEqual(result_field('blueprint.graph.inspect', path)[0]['type'], 'string')
        with self.assertRaisesRegex(ValueError, 'Unknown result field'):
            result_field('blueprint.graph.inspect', 'nodes.0.unknown_function_field')

    def test_discovery_results_describe_node_kinds_and_parameter_names(self):
        spec = {'kind': 'function_call', 'title': 'Function Call', 'description': 'Call a reflected Blueprint function',
                'available': True, 'parameters': ['owner_class', 'function']}
        check({'success': True, 'node_spec': spec}, RESULT_SCHEMAS['graph.describe_node'], 'native')
        check({'success': True, 'blueprint': '/Game/BP_Test', 'graph': 'EventGraph', 'query': '',
               'matches': [spec], 'total': 1, 'ambiguous': False}, RESULT_SCHEMAS['graph.search_nodes'], 'native')
        check({'success': True, 'blueprint': '/Game/BP_Test', 'graph': 'EventGraph', 'node_count': 0,
               'parent_class': '', 'generated_class': ''}, RESULT_SCHEMAS['graph.describe'], 'native')
        for name in ('graph.describe', 'graph.search_nodes', 'graph.describe_node', 'blueprint.graph.inspect'):
            meta = describe_contract([name])[0]
            self.assertFalse(meta['mutates'])
            self.assertTrue(result_hints(meta['result_schema']))


if __name__ == '__main__':
    unittest.main()
