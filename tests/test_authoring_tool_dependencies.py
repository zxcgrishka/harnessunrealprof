import unittest

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.contracts.catalog import resolve_selection
from unreal_harness.policy import read_catalog


class AuthoringDependencyTests(unittest.TestCase):
    def test_graph_authoring_keeps_inspection_and_function_discovery(self):
        catalog = describe_contract()
        selected = {'blueprint.graph.add_node', 'blueprint.graph.connect',
                    'blueprint.graph.add_event_input', 'blueprint.edit',
                    'blueprint.create', 'blueprint.compile'}
        criteria = [{'command': {'action': 'blueprint.graph.inspect'}}]
        result = resolve_selection(catalog, selected, criteria=criteria,
                                   known=['blueprint.graph.connect'], limit=6)
        names = {m['name'] for m in result}
        self.assertEqual(len(result), 6)
        self.assertTrue({'blueprint.graph.add_node', 'blueprint.graph.connect',
                         'blueprint.graph.inspect', 'graph.describe_node',
                         'graph.search_functions'} <= names)

    def test_dependencies_never_add_missing_runtime_capabilities(self):
        catalog = describe_contract(['blueprint.graph.connect', 'asset.inspect'])
        result = resolve_selection(catalog, {'blueprint.graph.connect'}, limit=3)
        self.assertEqual([m['name'] for m in result], ['blueprint.graph.connect'])

    def test_connection_criterion_keeps_wiring_without_a_prior_help_lookup(self):
        selected = {'blueprint.graph.add_node', 'blueprint.graph.add_event_input',
                    'blueprint.compile', 'blueprint.graph.connect'}
        criteria = [dict(command=dict(action='blueprint.graph.inspect'), path='connections', operator='contains')]
        result = resolve_selection(describe_contract(), selected, criteria=criteria, limit=6)
        self.assertTrue({'blueprint.graph.connect', 'blueprint.graph.add_node', 'blueprint.graph.inspect',
                         'graph.search_functions'} <= {m['name'] for m in result})

    def test_small_windows_and_read_only_phase_keep_permissions(self):
        catalog = describe_contract()
        for limit in [1, 2, 3, 6]:
            with self.subTest(limit=limit):
                result = resolve_selection(catalog, {'object.set', 'object.call'}, limit=limit)
                self.assertLessEqual(len(result), limit)
                self.assertTrue(any(m['mutates'] for m in result))
                reads = resolve_selection(read_catalog(catalog), {'object.set', 'object.call'},
                                          read_only=True, limit=limit)
                self.assertLessEqual(len(reads), limit)
                self.assertTrue(all(not m['mutates'] for m in reads))

    def test_reflection_authoring_keeps_its_discovery_contract(self):
        catalog = describe_contract()
        # Explicit requests retain precedence over broad authoring alternatives.
        result = resolve_selection(catalog, {'object.call', 'asset.create', 'asset.save'},
                                   task='Use object.call', limit=4)
        self.assertIn('object.describe_functions', {m['name'] for m in result})
