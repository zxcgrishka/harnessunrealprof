import copy
import unittest

from unreal_harness.unreal.blueprint.behavior_ir import compile_behavior, update_bindings
from unreal_harness.unreal.contracts.action_contract import describe_contract


def pin(name, direction, category='exec', **kwargs):
    return dict(name=name, direction=direction, category=category, **kwargs)


class BehaviorIRTests(unittest.TestCase):
    def test_real_widening_uses_native_schema_and_rechecks_link(self):
        self.program.pop('sequences')
        self.program['links'] = [{'from': dict(node='start', pin='Reading'),
                                  'to': dict(node='write', pin='Enabled')}]
        self.observation['nodes'][0]['pins'].append(pin('Reading', 'output', 'real', subcategory='float'))
        dest = self.observation['nodes'][1]['pins'][2]
        dest.update(category='real', subcategory='double')
        def diff():
            return compile_behavior(self.program, self.observation, bindings={'write': 'B'})
        self.assertEqual([cmd['action'] for cmd in diff()['commands']], ['blueprint.graph.connect'])
        dest['linked_to'] = ['A:Reading']
        self.assertTrue(diff()['complete'])
        self.observation['nodes'][0]['pins'][-1]['subcategory'] = 'double'
        dest.update(subcategory='float', linked_to=[])
        with self.assertRaisesRegex(ValueError, 'start.Reading.*write.Enabled'):
            diff()

    def setUp(self):
        self.program = dict(blueprint='/Game/BP_Sensor', nodes=[
            dict(id='start', node=dict(kind='event', owner_class='/Script/Engine.Actor', function='ReceiveBeginPlay')),
            dict(id='write', node=dict(kind='variable_set', variable_name='Enabled'))], sequences=[['start', 'write']])
        self.observation = dict(blueprint='/Game/BP_Sensor', graph='EventGraph', nodes=[
            dict(guid='A', function_name='ReceiveBeginPlay', owner_class='/Script/Engine.Actor', pins=[pin('then', 'output')]),
            dict(guid='B', pins=[pin('execute', 'input'), pin('then', 'output'), pin('Enabled', 'input', 'bool', default_value='false')])])

    def test_creation_then_inspection_then_diff_and_idempotence(self):
        first = compile_behavior(self.program, dict(self.observation, nodes=self.observation['nodes'][:1]))
        self.assertEqual(len(first['commands']), 1)
        self.assertEqual(first['commands'][0]['arguments']['node_id'], 'write')
        bindings = update_bindings({}, [dict(commands=[dict(action='blueprint.graph.add_node', success=True,
                                    data=dict(node_id='write', node_guid='B'))])])
        result = compile_behavior(self.program, self.observation, describe_contract(), bindings=bindings)
        self.assertEqual(result['commands'][0]['action'], 'blueprint.graph.connect')
        self.observation['nodes'][1]['pins'][0]['linked_to'] = ['A:then']
        repeated = compile_behavior(self.program, self.observation, bindings=bindings)
        self.assertEqual(repeated['commands'], [])
        self.assertTrue(repeated['complete'])

    def test_no_blind_recreation_or_foreign_connection_replacement(self):
        with self.assertRaisesRegex(ValueError, 'no longer exists'):
            compile_behavior(self.program, self.observation, bindings=dict(write='deleted'))
        self.observation['nodes'][1]['pins'][0]['linked_to'] = ['Other:then']
        with self.assertRaisesRegex(ValueError, 'explicitly reviewed'):
            compile_behavior(self.program, self.observation, bindings=dict(write='B'))

    def test_types_defaults_permissions_and_bounding(self):
        self.program['nodes'][1]['defaults'] = dict(Enabled='true')
        result = compile_behavior(self.program, self.observation, bindings=dict(write='B'), limit=1)
        self.assertEqual(len(result['commands']), 1)
        with self.assertRaisesRegex(ValueError, 'Unavailable'):
            compile_behavior(self.program, self.observation, catalog=[], bindings=dict(write='B'))
        original = copy.deepcopy(self.program)
        self.program['links'] = [{'from': dict(node='start', pin='then'), 'to': dict(node='write', pin='Enabled')}]
        with self.assertRaisesRegex(ValueError, 'default and a link'):
            compile_behavior(self.program, self.observation, bindings=dict(write='B'))
        self.assertEqual(original['nodes'], self.program['nodes'])
        self.program['nodes'][1].pop('defaults')
        with self.assertRaisesRegex(ValueError, 'Execution output'):
            compile_behavior(self.program, self.observation, bindings=dict(write='B'))
        self.program.pop('sequences')
        with self.assertRaisesRegex(ValueError, 'types differ'):
            compile_behavior(self.program, self.observation, bindings=dict(write='B'))

    def test_invalid_sequence_rejected_before_creation(self):
        self.program['sequences'][0].append('absent')
        with self.assertRaisesRegex(ValueError, 'Unknown behavior endpoint'):
            compile_behavior(self.program, dict(self.observation, nodes=[]))

    def test_cannot_displace_external_execution_edge(self):
        self.observation['nodes'][0]['pins'][0]['linked_to'] = ['Other:execute']
        with self.assertRaisesRegex(ValueError, 'already connected'):
            compile_behavior(self.program, self.observation, bindings=dict(write='B'))

    def test_branch_expansion_uses_observed_exec_and_boolean_pins(self):
        self.program['nodes'].extend([dict(id='gate', node=dict(kind='branch'), existing_guid='C'),
                                     dict(id='flag', node=dict(kind='variable_get', variable_name='Ready'), existing_guid='D')])
        self.program['sequences'] = [['start', 'gate']]
        self.program['branches'] = [dict(node='gate', condition=dict(node='flag', pin='Ready'), then=['write'])]
        self.observation['nodes'].extend([
            dict(guid='C', pins=[pin('execute', 'input'), pin('then', 'output'), pin('else', 'output'), pin('Condition', 'input', 'bool')]),
            dict(guid='D', pins=[pin('Ready', 'output', 'bool')])])
        result = compile_behavior(self.program, self.observation, bindings=dict(write='B'))
        self.assertEqual(len(result['commands']), 3)

    def test_inspection_is_explicit_and_bindings_only_from_confirmed_results(self):
        self.assertEqual(compile_behavior(self.program, None)['commands'], [])
        self.assertFalse(compile_behavior(self.program, None)['complete'])
        self.assertEqual(update_bindings({}, [dict(dry_run=True, commands=[]), dict(commands=[
            dict(action='blueprint.graph.add_node', success=False, data=dict(node_id='a', node_guid='B'))])]), {})
