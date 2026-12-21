import copy
import unittest
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.security.identity import signature
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


class InspectionRoutingTests(unittest.TestCase):
    def test_interfaces_before_creation_and_batch_budget(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'max_reads': 5})
        catalog = describe_contract(['object.call', 'object.inspect', 'graph.search_functions',
                                     'graph.describe_node', 'blueprint.graph.inspect'])
        context = {'action_catalog': catalog, 'history': [], 'commands_remaining': 4,
                   'capabilities': {'graph_bridge_available': True,
                                    'graph_bridge': {'node_kinds': ['function_call', 'unknown_node']},
                                    'object_call_contracts': {'/Script/Test.Class': {'Link': {}}}}}
        def capture(instruction, data, schema, validate):
            self.assertIn('graph.search_functions', data['inspection_tools'])
            self.assertEqual(data['graph_node_parameters'], {'function_call': ['owner_class', 'function']})
            self.assertIn('Link', data['object_call_contracts']['/Script/Test.Class'])
            self.assertEqual(schema['properties']['inspection']['maxItems'], 4)
            self.assertEqual(schema['properties']['criteria']['maxItems'], 20)
            response = {'status': 'inspect', 'goal': 'Find reflected operations', 'criteria': [],
                        'inspection': [{'id': str(i), 'action': 'graph.search_functions',
                                        'arguments': {'query': 'Action' + str(i)}} for i in range(4)]}
            validate(response)
            return response
        with patch.object(planner, '_structured', side_effect=capture):
            planner.prepare_task('Build a reusable tool', context)

    def prepare(self, catalog, *, remaining=2, reply=None):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        task = 'Create a reusable component asset'
        planner._resolved_capability_scope = {'task': task, 'catalog': signature([m['name'] for m in catalog]),
                                              'actions': {'blueprint.create'}, 'playable': False}
        captured = []
        def structured(instruction, context, schema, validate):
            captured.append((context, schema))
            value = copy.deepcopy(reply or {'status': 'unsupported', 'goal': task,
                                           'reason': 'Fixture cannot decide', 'criteria': []})
            validate(value)
            return value
        with patch.object(planner, '_structured', side_effect=structured):
            planner.prepare_task(task, {'action_catalog': catalog, 'history': [], 'read_only': True,
                                        'inspection_rounds_remaining': remaining})
        return captured

    def test_discovery_survives_acceptance_shortlist_and_has_actual_contract(self):
        reply = {'status': 'inspect', 'criteria': [], 'inspection': [
            {'id': 'backend', 'action': 'backend.describe', 'arguments': {'backend': 'unreal.editor'}}]}
        context, schema = self.prepare(describe_contract(), reply=reply)[0]
        self.assertIn('backend.describe', context['inspection_tools'])
        self.assertIn('backend.capabilities', context['inspection_tools'])
        contract = next(m for m in context['inspection_contracts'] if m['name'] == 'backend.describe')
        self.assertEqual(contract['arguments_schema']['required'], ['backend'])
        self.assertNotIn('blueprint.create', context['inspection_tools'])
        self.assertNotIn('gameplay.verify_startup', context['inspection_tools'])

    def test_backend_reads_never_grant_mutate_permission(self):
        reply = {'status': 'inspect', 'criteria': [], 'inspection': [
            {'id': 'backend', 'action': 'backend.operation', 'arguments': {
                'backend': 'unreal.editor', 'operation': 'mutate', 'payload': {}}}]}
        with self.assertRaisesRegex(ValueError, 'read-only'):
            self.prepare(describe_contract(), reply=reply)

    def test_only_advertised_reads_and_remaining_budget_are_available(self):
        catalog = describe_contract(['blueprint.create', 'asset.inspect', 'content.list'])
        context, _ = self.prepare(catalog)[0]
        self.assertEqual(set(context['inspection_tools']), {'asset.inspect', 'content.list'})
        self.assertTrue(all(m['name'] == 'content.list' for m in context.get('inspection_contracts', [])))
        context, schema = self.prepare(catalog, remaining=0)[0]
        self.assertEqual(context['inspection_tools'], [])
        self.assertNotIn('inspection', schema['properties'])
