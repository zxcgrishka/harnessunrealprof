import copy
import json
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

from test_task_agent import Planner, World, RESEARCH, FINISH, CREATE, act, command
from test_guidance import response
from test_recovery import AdaptivePlanner
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.blueprint.session import bindings_for


BP = '/Game/BP_Sensor'
PROGRAM = dict(blueprint=BP, nodes=[
    dict(id='start', node=dict(kind='event', owner_class='/Script/Engine.Actor', function='ReceiveBeginPlay')),
    dict(id='write', node=dict(kind='variable_set', variable_name='Enabled'), defaults={'Enabled': 'true'})],
    sequences=[['start', 'write']])
BEHAVIOR = dict(status='behavior', reason='Initialize sensor', program=PROGRAM, commands=[])
FLOW = dict(BEHAVIOR, program=dict(blueprint=BP, flows=[
    dict(start=dict(id='start', event=PROGRAM['nodes'][0]['node']),
         steps=[dict(id='write', set='Enabled', value='true')])]))
GOAL = dict(id='compiled', description='Sensor compiles', command=command('blueprint.inspect', dict(blueprint=BP)),
            path='compile_status', operator='equals', value='BS_UP_TO_DATE')


class GraphWorld(World):
    actions = ['blueprint.graph.inspect', 'blueprint.graph.connect', 'blueprint.graph.add_node',
               'blueprint.graph.set_pin_value', 'blueprint.inspect', 'blueprint.compile',
               'content.list', 'gameplay.verify_startup']

    def __init__(self):
        super().__init__()
        self.nodes = [dict(guid='A', function_name='ReceiveBeginPlay', owner_class='/Script/Engine.Actor',
                           pins=[dict(name='then', direction='output', category='exec')])]
        self.compiled = False
        self.play = []

    def submit(self, document, **kwargs):
        result = super().submit(document, **kwargs)
        if document.get('dry_run'):
            return result
        for row, cmd in zip(result['commands'], document['commands']):
            action, args = cmd['action'], cmd['arguments']
            if action == 'system.capabilities':
                row['data'].update(actions=self.actions, graph_bridge_available=True)
            elif action == 'blueprint.graph.inspect':
                row['data'] = dict(blueprint=BP, graph='EventGraph', nodes=copy.deepcopy(self.nodes))
            elif action == 'blueprint.inspect':
                row['data'] = dict(compile_status='BS_UP_TO_DATE' if self.compiled else 'BS_DIRTY')
            elif action == 'gameplay.verify_startup':
                self.play.append(len(args['steps']))
                row['data'] = dict(ready=True, steps=[dict(index=i, kind=s['kind'], passed=True)
                                                      for i, s in enumerate(args['steps'])])
            elif action.startswith('blueprint.'):
                row['changed_objects'] = result['changed_objects'] = [BP]
                if action == 'blueprint.graph.add_node':
                    self.nodes.append(dict(guid='B', pins=[
                        dict(name='execute', direction='input', category='exec', linked_to=[]),
                        dict(name='Enabled', direction='input', category='bool', default_value='false')]))
                    row['data'] = dict(node_id=args['node_id'], node_guid='B')
                elif action == 'blueprint.graph.connect':
                    self.nodes[1]['pins'][0]['linked_to'] = ['A:then']
                elif action == 'blueprint.graph.set_pin_value':
                    self.nodes[1]['pins'][1]['default_value'] = args['value']
                elif action == 'blueprint.compile':
                    self.compiled = True
                    row['data'] = dict(compiled=True, saved=False, blueprint=BP)
        return result


class AuthoringSessionTests(unittest.TestCase):
    def test_budget_resume_reconciles_graph_without_a_second_model_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = GraphWorld()
            world.project_root = Path(tmp)
            first = TaskAgent(world, Planner([RESEARCH, FLOW], [GOAL]), max_commands=8).run('Initialize sensor')
            self.assertEqual(first.get('phase'), 'budget', first.get('error'))
            self.assertEqual(len(world.nodes), 2)
            second = TaskAgent(world, Planner([RESEARCH, FINISH], [GOAL]))
            report = second.resume(first['task_id'])
            self.assertTrue(report['success'], report.get('error'))
            self.assertTrue(world.compiled)
            self.assertEqual(len(world.nodes), 2)
            self.assertEqual(world.nodes[1]['pins'][1]['default_value'], 'true')
            self.assertEqual(sum(e['kind'] == 'behavior_resumed' for e in second.events), 1)

    def test_graph_host_orchestration_and_repeat_have_one_set_of_writes(self):
        planner = Planner([RESEARCH, FLOW, BEHAVIOR, FINISH], [GOAL])
        world, reviews = GraphWorld(), []
        agent = TaskAgent(world, planner, permissions='review', approve=lambda p: reviews.append(p) or True)
        report = agent.run('Initialize the sensor Blueprint')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(len(world.nodes), 2)
        self.assertEqual(len(reviews), 3)
        self.assertTrue(world.compiled)
        self.assertEqual(world.nodes[1]['pins'][0]['linked_to'], ['A:then'])
        self.assertEqual(world.nodes[1]['pins'][1]['default_value'], 'true')
        self.assertTrue(planner.contexts[-1]['implementation_feedback']['matched'])
        self.assertEqual(bindings_for(PROGRAM, agent.history), {'write': 'B'})
        self.assertEqual(sum(e['kind'] == 'graph_readback' for e in agent.events), 2)

    def test_ir_on_wire_and_read_only_exclusion(self):
        provider = OpenAICompatiblePlanner(model='fixture', profile=dict(context_budget=100000, probe_schema=False))
        ctx = dict(phase='action', action_catalog=describe_contract(GraphWorld.actions), read_only=False,
                   criteria=[GOAL], history=[], steps_remaining=9, behavior_enabled=True)
        with patch.object(provider, '_select_actions', return_value=set(GraphWorld.actions)), \
                patch.object(provider, '_request', side_effect=[response(FLOW), response(FINISH)]) as request:
            self.assertEqual(provider.next_step('Initialize sensor', ctx), FLOW)
            provider.next_step('Inspect sensor', dict(ctx, read_only=True))
        self.assertIn('"const": "behavior"', json.dumps(request.call_args_list[0].args[0]['response_format']))
        self.assertNotIn('"const": "behavior"', json.dumps(request.call_args_list[1].args[0]['response_format']))

    def test_incremental_play_keeps_original_acceptance(self):
        steps = [dict(kind='assert_property', target='pawn', property='Enabled', equals=True),
                 dict(kind='wait', seconds=0.1), dict(kind='assert_property', target='pawn', property='Ready', equals=True)]
        args = dict(world='/Game/Lab', game_mode='/Script/Engine.GameModeBase',
                    pawn='/Script/Engine.DefaultPawn', steps=steps)
        goal = dict(id='play', command=command('gameplay.verify_startup', args), description='Verify in Play',
                    path='ready', operator='equals', value=True)
        planner = Planner([RESEARCH, dict(status='checkpoint', reason='Check first effect', commands=[]), FINISH], [goal])
        world = GraphWorld()
        report = TaskAgent(world, planner).run('Implement the sensor and test in Play')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(world.play, [1, 3])
        self.assertEqual(report['criteria'], [goal])
        self.assertEqual(planner.contexts[-1]['objective']['first_step'], 2)

    def test_discovery_cannot_spend_execution_recovery(self):
        class Limited(AdaptivePlanner):
            profile = {'max_recoveries': 1}
        world = World()
        world.fail_next = True
        read = act('content.list', {'path': '/Game/Target'})
        planner = Limited([RESEARCH, read, read, CREATE,
                           act('content.create_folder', {'path': '/Game/Target', 'conflict_mode': 'reuse'}), FINISH],
                          [dict(strategy='replan', approach='Change tool', reason='Duplicate read'),
                           dict(strategy='inspect', reason='Check state', commands=RESEARCH['commands'])])
        report = TaskAgent(world, planner).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(report['recovery_usage'], dict(discovery=1, execution=1))
