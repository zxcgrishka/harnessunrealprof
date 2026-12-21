import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.visual.evidence import (requires_visual_review, visual_evidence, visual_review_policy,
                                           image_sharing_allowed)
from unreal_harness.providers.profile import profile


class VisualEvidenceTests(unittest.TestCase):
    def test_external_automatic_images_need_consent_and_explicit_disable_wins(self):
        self.assertFalse(image_sharing_allowed('Build a hall', 'https://provider.test/v1'))
        self.assertTrue(image_sharing_allowed('Check the viewport', 'https://provider.test/v1'))
        self.assertTrue(image_sharing_allowed('Build a hall', 'https://provider.test/v1', {'image_sharing': True}))
        self.assertFalse(image_sharing_allowed('Check the viewport', 'https://provider.test/v1', {'image_sharing': False}))
        self.assertFalse(image_sharing_allowed('Build a hall', 'http://localhost.example/v1'))
        for endpoint in ('http://localhost:1234/v1', 'http://127.0.0.1:1234/v1', 'http://[::1]:1234/v1'):
            self.assertTrue(image_sharing_allowed('Build a hall', endpoint))

    def test_visual_profile_settings_validate_and_remain_serializable(self):
        self.assertIsNone(profile()['image_input'])
        self.assertIsNone(profile()['image_sharing'])
        self.assertEqual(profile()['visual_review'], 'auto')
        for settings in ({'image_input': 'yes'}, {'image_sharing': 1}, {'visual_review': 'yes'}):
            with self.assertRaises(ValueError):
                profile(settings)
        self.assertTrue(profile({'image_input': True})['image_input'])

    def test_automatic_scene_review_respects_availability_and_image_permission(self):
        commands = [{'action': 'level.create_primitive'}] * 5
        self.assertFalse(visual_review_policy('Build an exhibition hall', commands)['requested'])
        policy = visual_review_policy('Build an exhibition hall', commands, profile={'continuous_vision': True})
        self.assertTrue(policy['requested'])
        self.assertFalse(policy['required'])
        self.assertEqual(policy['status'], 'unavailable')
        ready = dict(image_available=True, vision_available=True)
        opt_in = dict(ready, profile={'continuous_vision': True})
        self.assertEqual(visual_review_policy('Build a hall', commands, **opt_in)['status'], 'ready')
        self.assertEqual(visual_review_policy('Build a hall', commands, consent=False, **opt_in)['status'], 'unavailable')
        self.assertFalse(visual_review_policy('Build a hall', commands, profile={'visual_review': 'off'}, **ready)['requested'])
        self.assertTrue(visual_review_policy('Build a hall', commands, profile={'visual_review': 'required'})['required'])
        self.assertTrue(visual_review_policy('Check the viewport', [], profile={'visual_review': 'off'})['required'])

    def test_scene_milestone_requires_opt_in(self):
        self.assertFalse(visual_review_policy('Place a statue', [{'action': 'level.spawn_actor'}], milestone=True)['requested'])
        self.assertFalse(visual_review_policy('Create materials', [{'action': 'material.create'}] * 20, milestone=True)['requested'])
        self.assertFalse(visual_review_policy('Place a statue', [{'action': 'level.spawn_actor'}])['requested'])

    def test_auto_missing_evidence_is_disclosed_without_pass_or_completion_block(self):
        policy = {'kind': 'visual_review_policy', 'policy': {
            'requested': True, 'required': False, 'status': 'unavailable', 'reason': 'No model image support'}}
        evidence = visual_evidence('Build a hall', [policy])
        self.assertEqual(evidence['status'], 'unavailable')
        self.assertFalse(evidence['required'])
        events = self.events() + [dict(policy, policy=dict(policy['policy'], status='ready'))]
        evidence = visual_evidence('Build a hall', events)
        self.assertEqual(evidence['status'], 'passed')
        self.assertFalse(evidence['required'])

    def test_explicit_visual_intent_in_both_languages(self):
        for task in ('Build a bridge and check its appearance in the viewport',
                     'Visually verify the cube', 'Review the screenshot',
                     'Построй мост и проверь внешний вид через viewport',
                     'Проверь, как выглядит куб', 'Посмотри скриншот'):
            self.assertTrue(requires_visual_review(task), task)
        for task in ('Place a bridge', 'Create a red cube', 'Open the viewport',
                     'Проверь количество объектов', 'Do not check the screenshot',
                     'Не проверяй внешний вид'):
            self.assertFalse(requires_visual_review(task), task)

    @staticmethod
    def events(verdict='matches', reason='The requested red cube is visible.'):
        capture = {'image_path': '/project/Saved/HarnessAudit/viewport_test.png'}
        return [{'kind': 'unreal_response', 'result': {'success': True, 'viewport_capture': capture}},
                {'kind': 'viewport_vlm_review', 'viewport_capture': capture,
                 'review': {'verdict': verdict, 'reason': reason}}]

    def test_verdicts_require_correlated_native_capture_and_reason(self):
        task = 'Check appearance in the viewport'
        for verdict, status in (('matches', 'passed'), ('needs_adjustment', 'failed'), ('uncertain', 'unavailable')):
            result = visual_evidence(task, self.events(verdict))
            self.assertEqual(result['status'], status)
            self.assertTrue(result['required'])
            self.assertIn('image_path', result)
        self.assertEqual(visual_evidence(task, self.events(reason=''))['status'], 'unavailable')
        self.assertEqual(visual_evidence(task, self.events()[1:])['status'], 'unavailable')
        self.assertEqual(visual_evidence(task, [])['status'], 'not_run')
        self.assertEqual(visual_evidence(task, self.events()[:1])['status'], 'unavailable')

    def test_negative_incidental_review_is_advisory(self):
        evidence = visual_evidence('Place a bridge', self.events('needs_adjustment'))
        self.assertFalse(evidence['required'])
        self.assertEqual(evidence['status'], 'failed')

    def test_latest_capture_and_mutation_invalidate_old_pass(self):
        task = 'Check the viewport'
        events = self.events()
        events.append({'kind': 'unreal_response', 'result': {'success': True, 'viewport_capture': {
            'image_path': '/project/Saved/HarnessAudit/viewport_new.png'}}})
        self.assertEqual(visual_evidence(task, events)['status'], 'unavailable')
        events = self.events() + [{'kind': 'unreal_response', 'result': {'success': True,
                                                                       'changed_objects': ['/Game/Map']}}]
        self.assertEqual(visual_evidence(task, events)['status'], 'unavailable')


class ViewportProviderTests(unittest.TestCase):
    def setUp(self):
        self.planner = OpenAICompatiblePlanner(endpoint='http://localhost:1234/v1', model='fixture')
        self.planner.supports_vision = Mock(return_value=True)
        self.planner._request_safe = Mock(return_value={'choices': [{'message': {'content':
            '{"verdict":"matches","reason":"A red cube is visible"}'}}]})

    def test_explicit_request_reviews_spawned_mesh_without_primitives(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'Saved' / 'HarnessAudit' / 'viewport_test.png'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'\x89PNG\r\n\x1a\nfixture')
            review = self.planner.review_viewport_capture('Check the viewport', {'image_path': str(path)}, [])
            self.assertEqual(review['verdict'], 'matches')
            payload = self.planner._request_safe.call_args.args[0]
            self.assertNotIn('already been mathematically verified', payload['messages'][0]['content'])
            self.assertNotIn('adjustments', self.planner._request_safe.call_args.kwargs['output_schema']['properties'])

    def test_arbitrary_files_and_invalid_images_never_reach_model(self):
        with tempfile.TemporaryDirectory() as project:
            for relative, content in (('secret.png', b'\x89PNG\r\n\x1a\nsecret'),
                                      ('Saved/HarnessAudit/viewport_test.png', b'not png'),
                                      ('Saved/HarnessAudit/viewport_large.png', b'\x89PNG\r\n\x1a\n' + b'x' * (512 * 1024))):
                path = Path(project) / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                self.assertIsNone(self.planner.review_viewport_capture('Check the viewport', {'image_path': str(path)}, []))
            self.planner._request_safe.assert_not_called()

    def test_no_vision_cannot_produce_a_pass(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'Saved/HarnessAudit/viewport_test.png'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'\x89PNG\r\n\x1a\nfixture')
            self.planner.supports_vision.return_value = False
            self.assertIsNone(self.planner.review_viewport_capture('Check appearance', {'image_path': str(path)}, []))
            self.planner._request_safe.assert_not_called()

    def test_small_incidental_capture_is_not_reviewed_and_errors_are_unavailable(self):
        with tempfile.TemporaryDirectory() as project:
            path = Path(project) / 'Saved/HarnessAudit/viewport_test.png'
            path.parent.mkdir(parents=True)
            path.write_bytes(b'\x89PNG\r\n\x1a\nfixture')
            self.assertIsNone(self.planner.review_viewport_capture('Place a bridge', {'image_path': str(path)}, []))
            self.planner._request_safe.assert_not_called()
            self.planner._request_safe.side_effect = RuntimeError('Vision request failed')
            self.assertIsNone(self.planner.review_viewport_capture('Check appearance', {'image_path': str(path)}, []))


if __name__ == '__main__':
    unittest.main()
