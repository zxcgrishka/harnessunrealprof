import copy
import unittest

from unreal_harness.planning.goal_graph import initialize, select, defer


class GoalGraphTests(unittest.TestCase):
    def plan(self):
        return {'items': [{'title': title, 'status': 'planned'} for title in ['prepare', 'build', 'inspect']]}

    def test_legacy_plan_keeps_dependency_order(self):
        plan = initialize(self.plan())
        self.assertEqual(select(plan)['stage_id'], 's1')
        plan['items'][0]['status'] = 'blocked'
        self.assertIsNone(select(plan))
        plan['items'][0]['status'] = 'accepted_by_user'
        self.assertEqual(select(plan)['stage_id'], 's2')
        plan['items'][0]['status'] = 'verified'
        self.assertEqual(select(plan)['stage_id'], 's2')

    def test_local_failure_allows_independent_work_without_certifying_blocked_work(self):
        plan = initialize(self.plan(), [{'depends_on': []}, {'depends_on': ['s1']}, {'depends_on': []}])
        first = select(plan)
        first['status'] = 'active'
        self.assertTrue(defer(plan, first, dict(success=False, phase='unsupported', error='Unavailable tool')))
        self.assertEqual(select(plan)['stage_id'], 's3')
        self.assertFalse(first['blockage']['resolved'])
        plan['items'][2]['status'] = 'verified'
        self.assertIsNone(select(plan))
        first['status'] = 'verified'
        self.assertEqual(select(plan)['stage_id'], 's2')

    def test_invalid_graph_is_rejected_atomically(self):
        for deps in [['s4'], ['s1'], ['s2', 's2'], 's2']:
            plan = self.plan()
            original = copy.deepcopy(plan)
            with self.assertRaises(ValueError):
                initialize(plan, [{'depends_on': deps}, {}, {}])
            self.assertEqual(plan, original)
        with self.assertRaises(ValueError):
            initialize(self.plan(), [{'depends_on': ['s3']}, {}, {}])

    def test_authorization_and_unknown_execution_stop_whole_run(self):
        for flag in [dict(phase='approval_required'), dict(error_category='permissions'),
                     dict(outcome='declined'), dict(pending_request='r'), dict(control=dict(pending_requests=['id'])),
                     dict(result=dict(commands=[dict(execution_status='unknown')])),
                     dict(history=[dict(phase='hooks')]), dict(phase='budget')]:
            plan = initialize(self.plan())
            item = select(plan)
            item['status'] = 'active'
            before = copy.deepcopy(plan)
            self.assertFalse(defer(plan, item, dict(dict(success=False, phase='agent'), **flag)))
            self.assertEqual(plan, before)

    def test_pending_requirements_are_not_pending_editor_requests(self):
        plan = initialize(self.plan())
        first = select(plan)
        first['status'] = 'active'
        report = dict(phase='unsupported', success=False, control=dict(pending_requests=[]),
                      prompt_plan=dict(requirements=[dict(status='pending')]))
        self.assertTrue(defer(plan, first, report))

    def test_partial_writes_require_execution_reconciliation(self):
        plan = initialize(self.plan())
        item = select(plan)
        item['status'] = 'active'
        report = dict(success=False, phase='agent', error_category='business_invariant', partial_changes=True, changed_objects=['/Game/Asset'])
        self.assertFalse(defer(plan, item, report))
        report['reconciled'] = True
        self.assertTrue(defer(plan, item, report))

    def test_active_stage_retains_ownership(self):
        plan = initialize(self.plan(), [{'depends_on': []} for _ in range(3)])
        plan['items'][1]['status'] = 'active'
        self.assertIs(select(plan), plan['items'][1])
        plan['items'][0]['status'] = 'active'
        with self.assertRaises(ValueError):
            select(plan)

    def test_external_failures_are_not_treated_as_local_obstacles(self):
        for category in ['provider', 'context_limit', 'model_budget', None]:
            plan = initialize(self.plan())
            item = select(plan)
            item['status'] = 'active'
            self.assertFalse(defer(plan, item, dict(success=False, phase='agent', error_category=category)))

    def test_successful_write_evidence_allows_independent_scheduling(self):
        plan = initialize(self.plan())
        item = select(plan)
        item['status'] = 'active'
        report = dict(success=False, phase='unsupported', partial_changes=True,
                      history=[dict(document=dict(commands=[dict(id='create', action='content.create_folder')]),
                                    result=dict(commands=[dict(id='create', success=True)]))])
        self.assertTrue(defer(plan, item, report))
