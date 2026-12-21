import copy
import unittest
from unittest.mock import patch

from test_authoring_session import BP, FLOW, GOAL, GraphWorld
from test_task_agent import FINISH, RESEARCH, Planner
from unreal_harness.unreal.blueprint.behavior_ir import inspect_command
from unreal_harness.session.agent import TaskAgent


class GraphStepTests(unittest.TestCase):
    def test_graph_reconciliation_has_a_separate_command_budget(self):
        world = GraphWorld()
        planner = Planner([RESEARCH, FLOW, FINISH], [GOAL])
        agent = TaskAgent(world, planner, max_steps=3)

        report = agent.run('Initialize sensor')

        self.assertTrue(report['success'], report.get('error'))
        self.assertTrue(world.compiled)
        self.assertEqual(report['execution_steps'], 3)
        self.assertEqual(len(planner.contexts), 3)
        engine_steps = [event for event in agent.events if event['kind'] == 'graph_execution_step']
        self.assertEqual(len(engine_steps), 7)
        self.assertTrue(all(event['model_steps'] == 2 for event in engine_steps))

    def test_graph_finishes_on_last_model_step_without_calling_the_model_again(self):
        world = GraphWorld()
        planner = Planner([RESEARCH, FLOW, FINISH], [GOAL])
        agent = TaskAgent(world, planner, max_steps=2)

        report = agent.run('Initialize sensor')

        self.assertEqual(report['phase'], 'budget')
        self.assertTrue(world.compiled)
        self.assertEqual(len(planner.steps), 1)
        self.assertTrue(any(event['kind'] == 'graph_readback' for event in agent.events))

    def test_repeated_rejected_proposals_spend_model_steps(self):
        broken = copy.deepcopy(FLOW)
        broken['program']['flows'][0]['steps'][0]['id'] = 'start'
        planner = Planner([RESEARCH, broken, broken, FINISH], [GOAL])
        world = GraphWorld()
        agent = TaskAgent(world, planner, max_steps=3)

        report = agent.run('Initialize sensor')

        self.assertEqual(report['phase'], 'budget')
        self.assertEqual(report['execution_steps'], 3)
        self.assertEqual(len(planner.steps), 1)
        self.assertEqual(len(world.nodes), 1)
        self.assertEqual(sum(event['kind'] == 'behavior_rejected' for event in agent.events), 2)

    def test_graph_work_stops_retrying_an_unchanged_batch(self):
        world = GraphWorld()
        planner = Planner([RESEARCH, FLOW, FINISH], [GOAL])
        agent = TaskAgent(world, planner, max_steps=3)
        repeat = [inspect_command({'blueprint': BP})]

        with patch('unreal_harness.session.agent.graph_batch', return_value=repeat):
            report = agent.run('Initialize sensor')

        self.assertFalse(report['success'])
        self.assertEqual(sum(event['kind'] == 'graph_execution_step' for event in agent.events), 1)
        self.assertTrue(any(event['kind'] == 'behavior_rejected' and
                            'readback' in event['error'] for event in agent.events))
