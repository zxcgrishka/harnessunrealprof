import tempfile
import unittest
from unittest.mock import Mock, patch

from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.scene.plan import scene_criteria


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
    def test_viewport_review_preserves_approved_plan_and_frozen_criteria(self):
        class CapturingWorld(RecordingWorld):
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                for command, reply in zip(document['commands'], result['commands']):
                    if command['action'] == 'system.capabilities':
                        reply['data']['actions'].append('level.set_actor_transform')
                    elif command['action'] == 'level.spawn_actor' and not document.get('dry_run'):
                        result['viewport_capture'] = {'image_path': '/fixture/viewport.png'}
                    elif command['action'] == 'level.set_actor_transform' and not document.get('dry_run'):
                        for actor in self.actors:
                            if actor['label'] == command['arguments']['actor_label']:
                                actor.update(command['arguments']['transform'])
                return result

        world = CapturingWorld()
        planner = Mock(spec=['next_step', 'prepare_bounded_plan', 'review_bounded_plan',
                             'review_viewport_capture'])
        planner.next_step.return_value = {'status': 'act', 'reason': 'Discover mesh', 'commands': [
            {'id': 'find', 'action': 'asset.search', 'arguments': {'query': 'Bridge'}}]}
        approved = [{'id': 'place', 'action': 'level.spawn_actor', 'arguments': {
            'asset': '/Game/Props/SM_Bridge.SM_Bridge', 'actor_label': 'Bridge'}}]
        planner.prepare_bounded_plan.return_value = approved
        planner.review_bounded_plan.return_value = {'verdict': 'matches', 'reason': 'Matching mesh'}
        review = {'verdict': 'needs_adjustment', 'reason': 'Suggested visual changes', 'adjustments': [
            {'actor_label': 'Bridge', 'location': [999, 0, 0]},
            {'actor_label': 'UnrelatedActor', 'scale': [10, 10, 10]}]}
        planner.review_viewport_capture.return_value = review
        planner.profile = {'visual_review': 'required'}

        agent = TaskAgent(world, planner)
        result = agent.run('Place a bridge')

        self.assertFalse(result['success'], result)
        self.assertEqual(result['phase'], 'visual_verification')
        self.assertFalse(any(c['action'] == 'level.set_actor_transform'
                             for document in world.documents for c in document['commands']))
        frozen = next(event['preparation']['criteria'] for event in agent.events
                      if event['kind'] == 'task_preparation')
        self.assertEqual(result['criteria'], frozen)
        self.assertEqual(result['criteria'][0]['value']['location'], [0, 0, 0])
        evidence = [event for event in agent.events if event['kind'] == 'viewport_vlm_review']
        self.assertEqual(len(evidence), 1)
        self.assertEqual(evidence[0]['review'], review)
        planner.review_viewport_capture.assert_called_once_with(
            'Place a bridge', {'image_path': '/fixture/viewport.png'}, approved)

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
            with patch('unreal_harness.session.agent.load_task', return_value=previous), \
                 patch('unreal_harness.session.agent.recover_task', return_value=previous):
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
