import unittest
from unittest.mock import Mock

from test_task_agent import Planner, World, command
from unreal_harness.providers.profile import DEFAULTS, profile
from unreal_harness.session.agent import TaskAgent


class GraphCommandBudgetTests(unittest.TestCase):
    def agent(self, max_commands=None):
        agent = TaskAgent(World(), Planner([]), max_commands=max_commands)
        agent.progress_labels = set()
        agent.command_count = 63
        agent._event = Mock()
        return agent

    @staticmethod
    def credit_nodes(agent, count):
        result = dict(success=True, commands=[
            dict(action='blueprint.graph.add_node', success=True, changed_objects=['/Game/BP'],
                 data=dict(node_guid=str(i))) for i in range(count)])
        agent._credit_progress(result, None)

    @staticmethod
    def next_batch(path='/Game/BP.BP'):
        return [command('blueprint.graph.inspect', dict(blueprint=path))]

    def test_graph_progress_covers_next_batch_and_verification(self):
        agent = self.agent()
        self.credit_nodes(agent, 16)
        agent._extend_command_budget(self.next_batch(), 6, 13)
        self.assertEqual(agent.max_commands, 82)
        self.assertEqual(agent._event.call_args.args[0]['reserved_for_verification'], 13)
        self.assertEqual(agent._event.call_args.args[0]['confirmed_graph_edits'], 16)

    def test_explicit_budget_and_unrelated_reads_do_not_extend(self):
        for fixed, target, progress in ((80, '/Game/BP', 16), (None, '/Game/Other', 16), (None, '/Game/BP', 0)):
            with self.subTest(fixed=fixed, target=target, progress=progress):
                agent = self.agent(fixed)
                self.credit_nodes(agent, progress)
                agent._extend_command_budget(self.next_batch(target), 6, 13)
                self.assertEqual(agent.max_commands, 80)

    def test_repeated_progress_does_not_increase_allowance_and_hard_cap_holds(self):
        agent = self.agent()
        self.credit_nodes(agent, 16)
        self.credit_nodes(agent, 16)
        agent._extend_command_budget(self.next_batch(), 38, 13)
        self.assertEqual(agent.max_commands, 80)
        self.credit_nodes(agent, 100)
        agent.command_count = 195
        agent._extend_command_budget(self.next_batch(), 2, 4)
        self.assertEqual(agent.max_commands, 80)
        agent._extend_command_budget(self.next_batch(), 2, 3)
        self.assertEqual(agent.max_commands, 200)

    def test_explicit_default_limit_is_preserved_in_profile(self):
        legacy = {key: value for key, value in DEFAULTS.items() if key != 'max_commands_mode'}
        self.assertEqual(profile(legacy)['max_commands_mode'], 'auto')
        self.assertEqual(profile({'max_commands': 80})['max_commands_mode'], 'fixed')
        self.assertEqual(profile(dict(legacy, max_commands=100))['max_commands_mode'], 'fixed')


if __name__ == '__main__':
    unittest.main()
