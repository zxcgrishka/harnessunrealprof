import copy
import unittest

from unreal_harness.unreal.blueprint.session import interrupted_behavior
from unreal_harness.unreal.blueprint.behavior_ir import compile_behavior


def link(left, out_pin, right, in_pin):
    return {'from': dict(node=left, pin=out_pin), 'to': dict(node=right, pin=in_pin)}


def socket(name, direction, category, *links, default=''):
    return dict(name=name, direction=direction, category=category, linked_to=list(links), default_value=default)


class GraphIdentityTests(unittest.TestCase):
    def setUp(self):
        desc = dict(kind='function_call', owner_class='/Script/Engine.KismetMathLibrary',
                    function='EqualEqual_IntInt')
        self.program = dict(blueprint='/Game/BP_Sensor', nodes=[
            dict(id='sample', node=dict(kind='variable_get', variable_name='Reading'), existing_guid='V'),
            dict(id='low', node=desc, defaults={'B': '1'}),
            dict(id='high', node=desc, defaults={'B': '9'})], links=[
                link('sample', 'Reading', 'low', 'A'), link('sample', 'Reading', 'high', 'A')])
        self.obs = dict(blueprint=self.program['blueprint'], nodes=[
            dict(guid='V', pins=[socket('Reading', 'output', 'int', 'X:A', 'Y:A')]),
            *[dict(guid=guid, function_name=desc['function'], owner_class=desc['owner_class'],
                   pins=[socket('A', 'input', 'int', 'V:Reading'), socket('B', 'input', 'int', default=value),
                         socket('ReturnValue', 'output', 'bool', gate + ':Condition')])
              for guid, value, gate in [('X', '1', 'L'), ('Y', '9', 'H')]]])

    def test_shared_data_output_does_not_identify_a_consumer(self):
        for count in (1, 2):
            obs = dict(self.obs, nodes=self.obs['nodes'][:1 + count])
            result = compile_behavior(self.program, obs)
            self.assertEqual([cmd['arguments']['node_id'] for cmd in result['commands']], ['low', 'high'])

    def test_anchored_inputs_identify_calls_after_rename_and_reordering(self):
        for ident, guid, src in [('low', 'L', 'X'), ('high', 'H', 'Y')]:
            self.obs['nodes'].append(dict(guid=guid, pins=[socket('Condition', 'input', 'bool', src+':ReturnValue')]))
            self.program['nodes'].append(dict(id=guid, node=dict(kind='branch'), existing_guid=guid))
            self.program['links'].append(link(ident, 'ReturnValue', guid, 'Condition'))
        self.obs['nodes'].reverse()
        self.assertTrue(compile_behavior(self.program, self.obs)['complete'])
        self.program['nodes'][1]['defaults']['B'] = '8'
        with self.assertRaisesRegex(ValueError, 'existing_guid'):
            compile_behavior(self.program, self.obs)

    def test_duplicate_links_coalesce_but_competing_sources_do_not(self):
        self.program['links'] *= 2
        self.obs['nodes'][1]['pins'][0]['linked_to'] = []
        result = compile_behavior(self.program, self.obs, bindings=dict(low='X', high='Y'))
        self.assertEqual(len(result['commands']), 1)
        self.program['links'].append(link('high', 'ReturnValue', 'low', 'A'))
        with self.assertRaisesRegex(ValueError, 'low.*Reading.*ReturnValue'):
            compile_behavior(self.program, dict(self.obs, nodes=[]))

    def test_explicit_and_implicit_execution_edges_coalesce(self):
        program = dict(blueprint=self.program['blueprint'], nodes=[
            dict(id='begin', existing_guid='A', node=dict(kind='custom_event', event_name='Start')),
            dict(id='write', existing_guid='B', node=dict(kind='variable_set', variable_name='Reading'))],
            sequences=[['begin', 'write']] * 2, links=[link('begin', 'then', 'write', 'execute')])
        obs = dict(self.obs, nodes=[dict(guid='A', pins=[socket('then', 'output', 'exec')]),
                                    dict(guid='B', pins=[socket('execute', 'input', 'exec'),
                                                         socket('Reading', 'input', 'int')])])
        self.assertEqual(len(compile_behavior(program, obs)['commands']), 1)
        obs['nodes'][0]['pins'][0]['linked_to'] = ['B:execute']
        obs['nodes'][1]['pins'][0]['linked_to'] = ['A:then']
        program['nodes'][1].pop('existing_guid')
        self.assertTrue(compile_behavior(program, obs)['complete'])

    def test_only_latest_unfinished_proposal_is_reconsidered(self):
        events = [dict(kind='behavior_proposal', program=self.program), dict(kind='behavior_rejected')]
        original = copy.deepcopy(events)
        restored, dirty = interrupted_behavior(events)
        self.assertFalse(dirty)
        restored['nodes'].clear()
        self.assertEqual(events, original)
        for boundary in ('criteria_superseded', 'graph_readback', 'host_build', 'verification'):
            self.assertIsNone(interrupted_behavior(events + [dict(kind=boundary)]))

    def test_explicit_and_generated_branch_wires_are_idempotent(self):
        program = dict(blueprint=self.program['blueprint'], nodes=[
            dict(id='flag', existing_guid='F', node=dict(kind='variable_get', variable_name='Enabled')),
            dict(id='gate', existing_guid='G', node=dict(kind='branch')),
            dict(id='setter', existing_guid='S', node=dict(kind='variable_set', variable_name='Reading'))],
            links=[link('flag', 'Enabled', 'gate', 'Condition'), link('gate', 'then', 'setter', 'execute')],
            branches=[dict(node='gate', condition=dict(node='flag', pin='Enabled'), then=['setter'])])
        obs = dict(self.obs, nodes=[
            dict(guid='F', pins=[socket('Enabled', 'output', 'bool')]),
            dict(guid='G', pins=[socket('Condition', 'input', 'bool'), socket('then', 'output', 'exec')]),
            dict(guid='S', pins=[socket('execute', 'input', 'exec', 'Other:then'),
                                 socket('Reading', 'input', 'int')])])
        original = copy.deepcopy(obs)
        result = compile_behavior(program, obs)
        self.assertEqual(len(result['commands']), 2)
        self.assertEqual(obs, original)
        obs['nodes'][1]['pins'][0]['linked_to'] = ['F:Enabled']
        obs['nodes'][2]['pins'][0]['linked_to'].append('G:then')
        self.assertTrue(compile_behavior(program, obs)['complete'])
        obs['nodes'][1]['pins'][1]['linked_to'] = ['External:execute']
        with self.assertRaisesRegex(ValueError, 'already connected'):
            compile_behavior(program, obs)
