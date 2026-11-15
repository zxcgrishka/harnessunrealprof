import tempfile
import unittest
from unittest.mock import Mock, patch

from unreal_harness.task_agent import TaskAgent
from unreal_harness.scene_plan import scene_criteria


class RecordingWorld:
    def __init__(self):
        self.documents = []
        self.actors = []

    def submit(self, document, **kwargs):
        self.documents.append(document)
        replies = []
        for command in document['commands']:
            action = command['action']
            args = command['arguments']
            if action == 'system.capabilities':
                data = {'actions': ['system.capabilities', 'level.inspect', 'level.create_primitive',
                                    'asset.search', 'level.spawn_actor']}
            elif action == 'asset.search':
                data = {'assets': [{'path': '/Game/Props/SM_Bridge.SM_Bridge', 'class': '/Script/Engine.StaticMesh'}]}
            elif action == 'level.spawn_actor' and not document.get('dry_run'):
                self.actors.append({'label': args['actor_label'], 'static_mesh': args['asset'],
                                    'location': [0, 0, 0], 'scale': [1, 1, 1]})
                data = {}
            else:
                data = {'actors': list(self.actors)}
            replies.append({'id': command['id'], 'action': command['action'], 'success': True, 'data': data})
        return {'success': True, 'commands': replies, 'changed_objects': [], 'run_id': document.get('run_id')}


class PlanReviewTests(unittest.TestCase):
    def test_incomplete_or_uncertain_plan_stops_before_even_mutation_preflight(self):
        for verdict in ('incomplete', 'uncertain'):
            with self.subTest(verdict=verdict):
                world = RecordingWorld()
                planner = Mock(spec=['next_step', 'prepare_bounded_plan', 'review_bounded_plan'])
                planner.next_step.return_value = {'status': 'act', 'reason': 'Read', 'commands': [
                    {'id': 'inspect', 'action': 'level.inspect', 'arguments': {}}]}
                planner.prepare_bounded_plan.return_value = [
                    {'id': 'write', 'action': 'level.create_primitive',
                     'arguments': {'shape': 'cube', 'actor_label': 'Bridge'}}]
                planner.review_bounded_plan.return_value = {'verdict': verdict, 'reason': 'Missing defining structure'}
                task = 'Build a bridge across the river'
                result = TaskAgent(world, planner).run(task)
                self.assertEqual(result['phase'], 'plan_review', result)
                self.assertFalse(result['success'])
                self.assertEqual(planner.review_bounded_plan.call_args.args[0], task)
                self.assertTrue(all(c['action'] != 'level.create_primitive'
                                    for d in world.documents for c in d['commands']))

    def test_rejected_plan_can_inspect_and_replace_approach_before_any_write(self):
        world = RecordingWorld()
        planner = Mock(spec=['next_step', 'prepare_bounded_plan', 'review_bounded_plan'])
        planner.next_step.return_value = {'status': 'act', 'reason': 'Read', 'commands': [
            {'id': 'inspect', 'action': 'level.inspect', 'arguments': {}}]}
        rejected = [{'id': 'bad', 'action': 'level.create_primitive',
                     'arguments': {'shape': 'cube', 'actor_label': 'Bridge'}}]
        revised = [{'id': 'good', 'action': 'level.spawn_actor',
                    'arguments': {'asset': '/Game/Props/SM_Bridge.SM_Bridge', 'actor_label': 'Bridge'}}]
        planner.prepare_bounded_plan.side_effect = [rejected, revised]
        planner.review_bounded_plan.side_effect = [
            {'verdict': 'matches', 'reason': 'Still needs inspection', 'inspection': {
                'id': 'find', 'action': 'asset.search', 'arguments': {'query': 'Bridge'}}},
            {'verdict': 'matches', 'reason': 'Places the matching bridge mesh'}]
        previous = {'task_id': 'a' * 32, 'task': 'Inspect the level', 'history': [], 'report': {}}
        with tempfile.TemporaryDirectory() as project:
            world.project_root = project
            with patch('unreal_harness.task_agent.load_task', return_value=previous), \
                 patch('unreal_harness.task_agent.recover_task', return_value=previous):
                result = TaskAgent(world, planner).run('Place a bridge', session=previous['task_id'])
        self.assertTrue(result['success'], result)
        self.assertEqual(planner.review_bounded_plan.call_count, 2)
        context = planner.prepare_bounded_plan.call_args.args[1]
        self.assertEqual(context['previous_task']['task_id'], previous['task_id'])
        self.assertEqual(context['plan_revision']['rejected_commands'], rejected)
        self.assertEqual(context['history'][-1]['result']['commands'][0]['action'], 'asset.search')
        self.assertFalse(any(c['action'] == 'level.create_primitive' for d in world.documents for c in d['commands']))
        self.assertEqual(result['criteria'][0]['value']['static_mesh'], revised[0]['arguments']['asset'])
        with self.assertRaisesRegex(ValueError, 'successful asset read'):
            scene_criteria('Place a bridge', revised)
