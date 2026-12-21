import copy
import io
import unittest
from contextlib import redirect_stdout

from unreal_harness.planning import work_plan
from unreal_harness.session.interactive import show_progress


class BehaviorPlanTests(unittest.TestCase):
    def setUp(self):
        self.criteria = [
            dict(id='saved', command=dict(action='asset.inspect', arguments=dict(asset='/Game/Unit.Unit'))),
            dict(id='compiled', command=dict(action='blueprint.inspect', arguments=dict(blueprint='/Game/Unit'))),
            dict(id='behavior', command=dict(action=work_plan.PLAY, arguments=dict(
                world='/Game/Test.Test', game_mode='/Game/Mode.Mode_C', pawn='/Game/Unit.Unit_C',
                steps=[dict(kind='assert_state', target='game_mode', properties=dict(State='Running'))])))]

    def test_technical_verification_leaves_behavior_implementation_open(self):
        original = copy.deepcopy(self.criteria)
        plan = work_plan.publish(self.criteria, ['blueprint.graph.connect'], reason='test')
        plan = work_plan.record_checks(plan, [dict(id='saved', success=True),
                                            dict(id='compiled', success=True)], 1)
        target = work_plan.objective(plan, self.criteria, ['saved', 'compiled'])
        self.assertEqual(target['intent'], 'implement_behavior')
        self.assertEqual(target['verification'], 'full_play')
        self.assertFalse(target['behavior_verified'])
        self.assertEqual(target['implementation_targets'], ['/Game/Test', '/Game/Mode', '/Game/Unit'])
        self.assertEqual(work_plan.progress_summary(plan), dict(technical_verified=1, technical_total=1,
                                                              behavior_verified=0, behavior_total=1))
        self.assertEqual(self.criteria, original)
        work_plan.allow_batch(plan, [dict(action='blueprint.graph.connect')])

    def test_verified_summary_requires_complete_behavior_check(self):
        plan = work_plan.publish(self.criteria, [], reason='test')
        partial = work_plan.record_checks(plan, [dict(id=c['id'], success=c['id'] != 'behavior')
                                                for c in self.criteria], 1)
        complete = work_plan.record_checks(partial, [dict(id=c['id'], success=True)
                                                    for c in self.criteria], 2)
        self.assertEqual(work_plan.progress_summary(complete)['behavior_verified'], 1)
        self.assertEqual(work_plan.objective(complete, self.criteria, [c['id'] for c in self.criteria])['intent'],
                         'verify_outcome')

    def test_cli_separates_preparation_and_behavior(self):
        plan = work_plan.publish(self.criteria, [], reason='test')
        out = io.StringIO()
        with redirect_stdout(out):
            show_progress(dict(kind='plan_published', plan=plan))
            show_progress(dict(kind='milestone_verification',
                               objective=work_plan.objective(plan, self.criteria, ['saved', 'compiled'])))
        self.assertIn('проверки поведения · 0/1', out.getvalue())
        self.assertIn('Реализация поведения', out.getvalue())

    def test_manual_plan_keeps_write_boundaries_and_representation(self):
        milestones = [dict(title='Manual', checks=[c['id'] for c in self.criteria], writes=[])]
        plan = work_plan.publish(self.criteria, [], reason='manual', milestones=milestones)
        self.assertNotIn('verification_kinds', plan['items'][0])
        self.assertIsNone(work_plan.objective(plan, self.criteria, []))
        self.assertEqual(plan['items'][0]['writes'], [])

    def test_existing_automatic_plan_refreshes_verification_metadata(self):
        plan = work_plan.publish(self.criteria, [], reason='test')
        del plan['items'][0]['verification_kinds']
        self.assertTrue(work_plan.refresh_default(plan, []))
