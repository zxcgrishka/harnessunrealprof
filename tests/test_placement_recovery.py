import unittest
from unittest.mock import Mock

from unreal_harness.session.agent import TaskAgent


class PlacementRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.command = {'id': 'spawn', 'action': 'level.spawn_actor', 'arguments': {
            'asset': '/Engine/BasicShapes/Cube.Cube', 'actor_label': 'Target'}}
        self.failed = {'success': False, 'commands': [{'id': 'spawn', 'success': False}]}
        planner = Mock()
        planner.review_retry.return_value = {'decision': 'retry', 'reason': 'transient'}
        agent = self.agent = TaskAgent(Mock(), planner)
        agent.task = 'Place Target'
        agent.recovery_count, agent.max_recoveries, agent.command_count = 0, 3, 10
        agent.history = []
        agent.available_actions = {'level.inspect', 'level.spawn_actor'}
        agent._lifecycle, agent._event = Mock(), Mock()
        agent._submit = Mock(return_value={'success': True, 'commands': [
            {'success': True, 'data': {'actors': [], 'total': 0, 'truncated': False}}]})

    def test_requires_fresh_absence_and_review_before_retry(self):
        retry = self.agent._review_placement_failure({'commands': [self.command]}, self.failed, 2)
        self.assertEqual(retry['arguments']['conflict_mode'], 'fail')
        self.assertNotIn('conflict_mode', self.command['arguments'])
        self.agent.planner.review_retry.assert_called_once()
        read = self.agent._submit.call_args.args[0]['commands'][0]
        self.assertEqual(read['arguments']['actor_label'], 'Target')
        self.assertEqual(read['action'], 'level.inspect')

    def test_ambiguous_or_partial_writes_are_never_retried(self):
        for result in (dict(self.failed, execution_status='unknown'), dict(self.failed, changed_objects=['/Game/A']),
                       dict(self.failed, commands=[]), dict(self.failed, commands=[{'success': False, 'id': 'other'}])):
            self.assertIsNone(self.agent._review_placement_failure({'commands': [self.command]}, result, 1))
        self.agent._submit.assert_not_called()
        for data in ({'actors': [], 'truncated': True, 'total': 0}, {'actors': [{}], 'truncated': False, 'total': 1}):
            self.agent._submit.return_value['commands'][0]['data'] = data
            self.assertIsNone(self.agent._review_placement_failure({'commands': [self.command]}, self.failed, 1))
        self.agent.planner.review_retry.assert_not_called()
