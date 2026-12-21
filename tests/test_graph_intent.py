import copy
import unittest

from unreal_harness.unreal.recipes import Recipe, intent_schema


class GraphIntentTests(unittest.TestCase):
    def test_resolves_source_guid_and_refuses_to_replace_link(self):
        path = '/Game/Evals/BP_Graph.BP_Graph'
        task = f'In EventGraph of {path}, connect HarnessTrigger then to the execute pin of a new Sequence and save.'
        available = {'blueprint.graph.inspect', 'blueprint.inspect', 'blueprint.graph.add_node',
                     'blueprint.graph.connect', 'blueprint.compile'}
        intent = {'operation': 'graph_append', 'arguments': {
            'blueprint': path, 'source_title': 'HarnessTrigger', 'source_pin': 'then',
            'target_pin': 'execute', 'kind': 'sequence', 'save': True}}
        recipe = Recipe(intent, task, available)
        data = {'nodes': [{'guid': 'native-guid', 'title': 'HarnessTrigger',
                           'pins': [{'name': 'then', 'direction': 'output', 'linked_to': []}]}]}
        context = {'phase': 'action', 'history': [{'phase': 'research',
                   'result': {'success': True, 'commands': [{'data': data}]}}]}
        occupied = copy.deepcopy(context)
        occupied['history'][0]['result']['commands'][0]['data']['nodes'][0]['pins'][0]['linked_to'] = ['other:execute']
        self.assertIsNone(recipe.step(occupied))
        commands = recipe.step(context)['commands']
        self.assertEqual(commands[1]['arguments']['from']['node'], 'native-guid')
        self.assertEqual(commands[1]['arguments']['to']['node'], commands[0]['arguments']['node_id'])
        self.assertTrue(commands[2]['arguments']['save'])
        self.assertEqual(recipe.criteria[0]['path'], 'connections')
        self.assertNotIn('object_edit', {v['properties']['operation']['const'] for v in intent_schema(task)['oneOf']})
