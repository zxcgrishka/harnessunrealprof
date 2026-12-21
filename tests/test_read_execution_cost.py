import unittest

from test_task_agent import Planner, World, RESEARCH, CREATE, FINISH, act
from unreal_harness.session.agent import TaskAgent


class ReadExecutionCostTests(unittest.TestCase):
    def test_action_reads_execute_once_and_mutations_still_preflight(self):
        world = World()
        read = act('content.list', {'path': '/Game/Elsewhere'})
        planner = Planner([RESEARCH, read, CREATE, FINISH])
        report = TaskAgent(world, planner).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        observations = [doc for doc in world.documents
                        if doc['commands'][0]['arguments'].get('path') == '/Game/Elsewhere']
        self.assertEqual(len(observations), 1)
        self.assertFalse(observations[0].get('dry_run'))
        writes = [doc for doc in world.documents if doc['commands'][0]['action'] == 'content.create_folder']
        self.assertEqual([bool(doc.get('dry_run')) for doc in writes], [True, False])

    def test_read_budget_uses_single_native_submission(self):
        # capabilities + research dry-run + research + action read +
        # mutation dry-run + mutation + host acceptance = seven commands.
        planner = Planner([RESEARCH, act('content.list', {'path': '/Game/Elsewhere'}), CREATE, FINISH])
        report = TaskAgent(World(), planner, max_commands=7).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(report['commands_submitted'], 7)
