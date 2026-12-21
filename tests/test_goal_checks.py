import copy
import unittest

from unreal_harness.verification.goal_checks import goal_probes, verify_goal
from unreal_harness.verification.acceptance import validate_criteria, evaluate_criteria


def actor(label, x, extent, z=0):
    return {'label': label, 'bounds': {'origin': [x, 0, z], 'extent': extent}}


def reply(actors, truncated=False):
    return [{'success': True, 'commands': [{'id': 'host_goal_read', 'action': 'level.inspect', 'success': True,
                                          'data': {'actors': actors, 'truncated': truncated}}]}]


class GoalChecks(unittest.TestCase):
    def test_bridge_name_does_not_prove_bridge_span(self):
        supports = [actor('BankA', -500, [100, 150, 100]), actor('BankB', 500, [100, 150, 100])]
        for deck in [actor('Bridge', 0, [50, 50, 10]), actor('Bridge', 0, [400, 50, 10], z=900)]:
            self.assertFalse(verify_goal('Build a bridge between BankA and BankB', reply(supports + [deck]))[0]['success'])
        good = supports + [actor('Bridge', 0, [450, 60, 10])]
        self.assertTrue(verify_goal('Создай мост между BankA и BankB', reply(good))[0]['success'])
        self.assertFalse(verify_goal('Create bridge between BankA and BankB', reply(good, True))[0]['success'])

    def test_unknown_supports_fail_and_unrelated_requests_do_not_add_checks(self):
        self.assertFalse(verify_goal('Build a bridge', reply([]))[0]['success'])
        self.assertEqual(goal_probes('Create a material'), [])
        self.assertEqual(verify_goal('Create a material', []), [])

    def test_multiple_deck_segments_require_continuous_coverage(self):
        actors = [actor('A', -500, [100, 150, 100]), actor('B', 500, [100, 150, 100]),
                  actor('Bridge_Left', -200, [200, 50, 20]), actor('Bridge_Right', 200, [200, 50, 20])]
        task = 'bridge between A and B'
        self.assertTrue(verify_goal(task, reply(actors))[0]['success'])
        actors[-1]['bounds']['extent'][0] = 150
        self.assertFalse(verify_goal(task, reply(actors))[0]['success'])

    def test_cross_result_comparison_requires_both_successful_reads(self):
        def criterion(ident, **extras):
            return dict(id=ident, description=ident, command={'id': ident, 'action': 'level.inspect', 'arguments': {}},
                        path='total', operator='equals', **extras)
        checks = [criterion('parent', value=4), criterion('child', compare_to={'criterion_id': 'parent', 'path': 'total'})]
        validate_criteria(checks, {'level.inspect'})
        replies = [{'success': True, 'commands': [{'id': c['id'], 'success': True, 'data': {'total': 4}}]} for c in checks]
        self.assertTrue(all(c['success'] for c in evaluate_criteria(checks, replies)))
        replies[0]['commands'][0]['skipped'] = True
        self.assertFalse(evaluate_criteria(checks, replies)[1]['success'])
        invalid = copy.deepcopy(checks)
        invalid[1]['compare_to']['criterion_id'] = 'missing'
        with self.assertRaises(ValueError):
            validate_criteria(invalid, {'level.inspect'})

    def test_play_boolean_requires_assertion_and_exact_runtime_target(self):
        from unreal_harness.unreal.planner import OpenAICompatiblePlanner
        from unreal_harness.unreal.contracts.action_contract import describe_contract
        from unreal_harness.unreal.recipes import coverage_errors
        from unittest.mock import patch
        task = "Проверь в PIE свойство can_be_damaged у Pawn со значением true."
        world = {'world': '/Game/Test.Test', 'game_mode': '/Script/Engine.GameMode',
                 'default_pawn': '/Script/Engine.DefaultPawn'}
        context = {'action_catalog': describe_contract(['gameplay.verify_startup']),
                   'history': [{'result': {'commands': [{'action': 'gameplay.inspect_level',
                                                         'success': True, 'data': world}]}}]}
        planner = OpenAICompatiblePlanner(model='fixture')
        step = {'kind': 'assert_property', 'target': 'pawn', 'property': 'can_be_damaged', 'equals': True}
        def decision(instruction, request, schema, validator):
            for bad in (dict(step, equals=False), dict(step, target={'tag': world['default_pawn']})):
                with self.assertRaises(ValueError):
                    validator({'status': 'ready', 'steps': [bad]})
            value = {'status': 'ready', 'steps': [step]}
            validator(value)
            return value
        with patch.object(planner, '_structured', side_effect=decision):
            result = planner.prepare_play_check(task, context)
        self.assertEqual(coverage_errors(task, result['criteria']), [])
        step['kind'] = 'capture_property'
        self.assertTrue(coverage_errors(task, result['criteria']))
