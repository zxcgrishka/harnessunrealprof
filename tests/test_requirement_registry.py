import unittest
import json
from unittest.mock import patch
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.planning.requirement_registry import extract_requirements, validate_bindings, record_stage, final_check
from unreal_harness.policy import infer_read_only, requests_play_verification


class RegistryTests(unittest.TestCase):
    def test_incomplete_plan_is_rejected_by_independent_review_before_execution(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        request = 'Create deck and three supporting columns'
        answers = [{'tasks': [{'title': 'Create deck', 'access': 'write', 'covers': ['req_1'],
                              'verification': 'inspect'}]},
                   {'requirements': [{'id': 'req_1', 'covered': False, 'reason': 'Three columns missing'}]}]
        replies = [{'choices': [{'message': {'content': json.dumps(x)}}]} for x in answers * 3]
        with patch.object(planner, '_request', side_effect=replies):
            with self.assertRaisesRegex(ValueError, 'Three columns missing'):
                planner.plan_tasks(request, {'requirements': extract_requirements(request),
                                             'read_only': False, 'single_outcome': False})

    def test_source_clauses_survive_newlines_and_periods(self):
        source = 'Create deck\nCreate two columns. Verify input in Play.'
        rules = extract_requirements(source)
        self.assertEqual(len(rules), 3)
        self.assertEqual(rules[-1]['verification'], 'play')
        with self.assertRaisesRegex(ValueError, 'omits'):
            validate_bindings(rules, [{'covers': ['req_1']}])
        with self.assertRaisesRegex(ValueError, 'explicit Play'):
            validate_bindings(rules, [{'covers': [r['id'] for r in rules], 'verification': 'inspect'}])

    def test_prohibition_and_play_variations(self):
        for text in ['Пока не исправляй', 'Не меняй проект', 'Только анализ', 'Do not modify the map']:
            self.assertTrue(infer_read_only(text), text)
        for text in ['Запусти Play и пройди маршрут', 'Выполни Play-тест', 'Test in PIE']:
            self.assertTrue(requests_play_verification(text), text)

    def test_stage_needs_evidence_and_native_play_not_dry_run(self):
        plan = {'requirements': extract_requirements('Test in Play'), 'items': [
            {'title': 'Test input', 'task_id': 'task', 'covers': ['req_1'], 'verification': 'play'}]}
        result = {'task_id': 'task', 'success': True, 'latest_acceptance': [{'id': 'play', 'success': True}],
                  'history': [{'phase': 'acceptance', 'results': [{'dry_run': True, 'commands': [
                      {'action': 'gameplay.verify_startup', 'success': True}]}]}]}
        with self.assertRaisesRegex(ValueError, 'Play evidence'):
            record_stage(plan, result)
        with self.assertRaisesRegex(ValueError, 'lack complete'):
            final_check(plan)
        del result['history'][0]['results'][0]['dry_run']
        record_stage(plan, result)
        final_check(plan)
        self.assertEqual(plan['requirements'][0]['evidence'][0]['checks'], result['latest_acceptance'])
