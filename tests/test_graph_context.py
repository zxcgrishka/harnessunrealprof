import copy
import unittest

from unreal_harness.unreal.planner import compact_observations, recent_observations


class GraphContextTests(unittest.TestCase):
    def graph(self, count=36):
        return {'blueprint': '/Game/BP', 'graph': 'EventGraph',
                'nodes': [{'guid': str(i), 'title': 'Repeated', 'class': 'Node'} for i in range(count)],
                'pins': [{'node_guid': str(i), 'name': 'Value' + str(j), 'category': 'real',
                          'direction': 'input', 'default_value': '0'} for i in range(count) for j in range(8)],
                'connections': [{'from': {'guid': '0', 'pin': 'Value0'}, 'to': {'guid': '1', 'pin': 'Value1'}}]}

    def test_large_graph_retains_guid_and_all_pin_names(self):
        graph = self.graph()
        original = copy.deepcopy(graph)
        result = compact_observations(graph, limit=1)
        self.assertEqual(len(result['nodes']), 36)
        self.assertEqual([p['name'] for p in result['nodes'][-1]['pins']], ['Value' + str(i) for i in range(8)])
        self.assertEqual(result['connections'], graph['connections'])
        self.assertEqual(result['omitted'], dict(nodes=0, pins=0, connections=0))
        self.assertEqual(compact_observations(result, limit=1), result)
        self.assertEqual(graph, original)

    def test_omissions_are_explicit(self):
        result = compact_observations(self.graph(90))
        self.assertEqual(len(result['nodes']), 64)
        self.assertEqual(result['omitted']['nodes'], 26)
        self.assertEqual(result['omitted']['pins'], 26 * 8)
        self.assertEqual(result['nodes'][-1]['guid'], '89')
        self.assertEqual(result['omitted']['connections'], 1)

    def test_snapshot_retains_freshness_and_query_binding(self):
        history = [{'evidence_snapshot': True, 'action': 'blueprint.graph.inspect',
                    'mutation_epoch': 4, 'current_mutation_epoch': 5,
                    'arguments': {'blueprint': '/Game/BP', 'graph': 'EventGraph'},
                    'result': {'success': True, 'data': self.graph()}}]
        result = recent_observations(history, limit=1)[0]
        self.assertEqual(result['arguments'], history[0]['arguments'])
        self.assertEqual(result['mutation_epoch'], 4)
        self.assertEqual(result['current_mutation_epoch'], 5)
        self.assertEqual(len(result['result']['data']['nodes']), 36)
