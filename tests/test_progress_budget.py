import unittest
from unittest.mock import Mock

from test_task_agent import Planner, World, CRITERIA, RESEARCH, CREATE, FINISH, act, command
from unreal_harness.session.agent import TaskAgent


class ProgressBudgetTests(unittest.TestCase):
    def test_graph_progress_is_per_batch_with_stable_identity(self):
        planner = Planner([])
        planner.profile = dict(progress_step_cap=6)
        agent = TaskAgent(World(), planner, max_steps=3)
        agent.progress_labels = set()
        agent.command_count = 0
        agent._event = Mock()

        def credit(action, data, path='/Game/BP', **flags):
            item = dict(action=action, success=True, changed_objects=[path], data=data)
            agent._credit_progress(dict(success=True, commands=[item, item], **flags), None)

        credit('blueprint.compile', {})
        credit('blueprint.graph.add_node', dict(node_guid='A'), dry_run=True)
        self.assertEqual(agent.max_steps, 3)
        credit('blueprint.graph.add_node', dict(node_guid='A'))
        credit('blueprint.graph.add_node', dict(node_guid='A'), '/Game/BP.BP')
        self.assertEqual(agent.max_steps, 4)
        credit('blueprint.graph.add_node', dict(node_guid='B'))
        edge = {'from': 'A:Value', 'to': 'B:Value'}
        credit('blueprint.graph.connect', edge)
        credit('blueprint.graph.connect', edge)
        credit('blueprint.graph.add_node', dict(node_guid='C'))
        self.assertEqual(agent.max_steps, 6)
        self.assertEqual(agent._event.call_count, 3)

    def test_partial_verification_continues_without_recovery(self):
        criteria = CRITERIA + [dict(CRITERIA[0], id='extra', command=command(
            'content.list', {'path': '/Game/Extra'}, 'extra_check'))]
        extra = act('content.create_folder', {'path': '/Game/Extra'})
        for cap, success in [(5, True), (3, False), (0, False)]:
            with self.subTest(cap=cap):
                planner = Planner([RESEARCH, CREATE, FINISH, extra, FINISH], criteria)
                planner.profile = dict(progress_step_cap=cap)
                planner.recover_step = Mock(side_effect=AssertionError('unexpected recovery'))
                report = TaskAgent(World(), planner, max_steps=3).run('Create both folders')
                self.assertEqual(report['success'], success, report.get('error'))
                self.assertEqual(report['execution_steps'], 5 if success else 3)
                if success:
                    self.assertEqual(planner.contexts[3]['execution_feedback']['failed_criteria'], ['extra'])
