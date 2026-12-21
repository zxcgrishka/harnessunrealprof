import copy
import unittest

from unreal_harness.diagnostics.evidence import format_evidence, task_evidence


class TaskEvidenceTests(unittest.TestCase):
    def state(self):
        document = dict(run_id='r', commands=[dict(id='play', action='gameplay.verify_startup',
                         arguments=dict(steps=[dict(kind='input_action'), dict(kind='assert_transform_delta')]))])
        failure = dict(index=1, kind='assert_transform_delta', actual=0.0, expected=5, passed=False)
        result = dict(commands=[dict(id='play', action='gameplay.verify_startup', success=False,
                                    error='No movement', error_code='play_assertion_failed',
                                    data=dict(steps=[dict(index=0, passed=True), failure]))])
        return dict(task_id='task', task='Build', status='stopped', report=dict(phase='agent', error='reconcile'),
                    events=[dict(kind='host_build'), dict(kind='unreal_request', document=document),
                            dict(kind='unreal_response', phase='acceptance', request_id='r', result=result),
                            dict(kind='host_build')])

    def test_inherited_failure_keeps_exact_actual_and_expectation(self):
        state = self.state()
        original = copy.deepcopy(state)
        evidence = task_evidence(state)
        play = evidence['last_play']
        self.assertTrue(play['inherited'])
        self.assertEqual(play['failed_step']['actual'], 0.0)
        self.assertEqual(play['failed_step']['expected'], 5)
        self.assertEqual(play['requested_step']['kind'], 'assert_transform_delta')
        self.assertEqual(evidence['stop']['error'], 'reconcile')
        self.assertIn('0.0', format_evidence(state))
        play['failed_step']['actual'] = 999
        self.assertEqual(state, original)

    def test_new_success_retains_failure_as_history(self):
        state = self.state()
        new = copy.deepcopy(state['events'][1:3])
        new[1]['phase'] = 'incremental_verification'
        command = new[1]['result']['commands'][0]
        command.update(success=True, error='')
        command['data']['steps'][1]['passed'] = True
        state['events'].extend(new)
        evidence = task_evidence(state)
        self.assertTrue(evidence['last_play']['success'])
        self.assertFalse(evidence['last_play']['inherited'])
        self.assertFalse(evidence['last_failed_play']['success'])
        self.assertIn('промежуточный фрагмент', format_evidence(state))

    def test_dry_runs_skips_and_intentions_do_not_become_play_results(self):
        state = self.state()
        state['events'][1]['document']['dry_run'] = True
        state['events'].append(dict(kind='agent_step', step=dict(reason='Will verify in Play')))
        self.assertIsNone(task_evidence(state)['last_play'])
        self.assertIn('Результатов Play', format_evidence(state))

    def test_unmatched_play_response_is_not_evidence(self):
        state = self.state()
        state['events'][2]['request_id'] = 'another'
        self.assertIsNone(task_evidence(state)['last_play'])

    def test_partial_writes_are_reported_with_failure(self):
        state = self.state()
        state['events'].append(dict(kind='unreal_response', result=dict(commands=[dict(
            id='edit', action='blueprint.edit', success=False, changed_objects=['/Game/BP'], error='Failed')]),
            phase='action'))
        evidence = task_evidence(state)
        self.assertEqual(evidence['changes'][0]['objects'], ['/Game/BP'])
        self.assertFalse(evidence['changes'][0]['success'])
        self.assertEqual(evidence['inspection_errors'][0]['error'], 'Failed')
