import copy
import unittest

from unreal_harness.verification.acceptance import evaluate_criteria


class GraphConversionAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.source = dict(guid='source', title='Get Setting', pin='Setting')
        self.target = dict(guid='target', function_name='UseNumber', pin='Value')
        self.node = dict(guid='convert', function_name='Conv_IntToDouble',
                         owner_class='/Script/Engine.KismetMathLibrary',
                         **{'class': '/Script/BlueprintGraph.K2Node_CallFunction'}, pins=[
                             dict(name='InInt', direction='input'), dict(name='ReturnValue', direction='output')])
        self.graph = dict(nodes=[self.node], connections=[
            {'from': self.source, 'to': dict(guid='convert', pin='InInt')},
            {'from': dict(guid='convert', pin='ReturnValue'), 'to': self.target}])
        self.criterion = dict(id='setting', description='Setting drives value',
                              command=dict(id='graph', action='blueprint.graph.inspect', arguments={}),
                              path='connections', operator='contains',
                              value={'from': dict(title='Get Setting', pin='Setting'),
                                     'to': dict(function_name='UseNumber', pin='Value')})

    def evaluate(self):
        return evaluate_criteria([self.criterion], [dict(success=True, commands=[
            dict(id='graph', success=True, data=self.graph)])])[0]

    def test_lossless_conversion_keeps_raw_evidence(self):
        original = copy.deepcopy(self.graph)
        outcome = self.evaluate()
        self.assertTrue(outcome['success'])
        self.assertEqual(outcome['actual'], original['connections'])
        self.assertEqual(self.graph, original)

    def test_rejects_lossy_or_arbitrary_functions_and_foreign_owner(self):
        for field, value in [('function_name', 'Conv_DoubleToInt'), ('function_name', 'Multiply_IntInt'),
                             ('owner_class', '/Game/OtherLibrary'), ('class', '/Script/Test.Fake')]:
            with self.subTest(field=field, value=value):
                previous = self.node[field]
                self.node[field] = value
                self.assertFalse(self.evaluate()['success'])
                self.node[field] = previous

    def test_missing_node_wrong_pin_and_extra_constraint_fail(self):
        self.graph['nodes'] = []
        self.assertFalse(self.evaluate()['success'])
        self.graph['nodes'] = [self.node]
        self.graph['connections'][1]['from']['pin'] = 'OtherOutput'
        self.assertFalse(self.evaluate()['success'])
        self.graph['connections'][1]['from']['pin'] = 'ReturnValue'
        self.criterion['value']['to']['guid'] = 'different'
        self.assertFalse(self.evaluate()['success'])

    def test_equals_still_requires_literal_structure(self):
        self.criterion['operator'] = 'equals'
        self.criterion['value'] = [self.criterion['value']]
        self.assertFalse(self.evaluate()['success'])

    def test_disconnected_and_executable_conversion_fail(self):
        edge = self.graph['connections'].pop()
        self.assertFalse(self.evaluate()['success'])
        self.graph['connections'].append(edge)
        self.node['pins'].append(dict(name='execute', direction='input'))
        self.assertFalse(self.evaluate()['success'])

    def test_conversion_loop_terminates_without_inventing_a_target(self):
        self.graph['connections'][1]['to'] = dict(guid='convert', pin='InInt')
        self.assertFalse(self.evaluate()['success'])
