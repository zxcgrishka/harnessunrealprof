import copy
import unittest

from unreal_harness.unreal.gameplay.readiness import play_guidance


def command(steps, world='/Game/Lab'):
    return dict(id='play', action='gameplay.verify_startup', arguments=dict(
        world=world, game_mode='/Game/BP_Mode', pawn='/Game/BP_Pawn', steps=steps))


WAIT = dict(kind='wait_state', target='game_mode', properties={'Phase': 'Active'}, timeout=4)
INPUT = dict(kind='input_action', asset='/Game/IA_Move', value=[1, 0, 0], duration=0.5)
ASSERT = dict(kind='assert_transform_delta', axis='x', operator='gte', value=5)


def record(cmd, failed=None, phase='action'):
    observed = [dict(index=i, kind=step['kind'], passed=i != failed)
                for i, step in enumerate(cmd['arguments']['steps']) if failed is None or i <= failed]
    if failed is not None:
        observed[-1].update(actual=0.0, expected=5)
    result = dict(success=failed is None, commands=[dict(id='play', action=cmd['action'],
                  success=failed is None, data=dict(steps=observed))])
    if phase == 'acceptance':
        return dict(phase=phase, probes=[cmd], results=[result])
    return dict(phase=phase, document=dict(commands=[cmd]), result=result)


class PlayReadinessTests(unittest.TestCase):
    def test_exact_scope_successful_wait_is_available_before_planning(self):
        history = [record(command([WAIT]))]
        evidence = play_guidance(history)
        self.assertEqual(evidence['observed_wait_states'][0]['step'], WAIT)
        criteria = [dict(id='motion', command=command([INPUT, ASSERT]))]
        snapshot = copy.deepcopy(criteria)
        row = play_guidance(history, criteria)['input_scenarios'][0]
        self.assertEqual(row['suggested_wait_state'], WAIT)
        self.assertEqual(row['readiness'], 'unconfirmed')
        self.assertEqual(criteria, snapshot)
        criteria[0]['command']['arguments']['world'] = '/Game/Other'
        self.assertNotIn('suggested_wait_state', play_guidance(history, criteria)['input_scenarios'][0])

    def test_failed_movement_without_readiness_is_inconclusive(self):
        row = play_guidance([record(command([INPUT, ASSERT]), failed=1)])['input_scenarios'][0]
        self.assertEqual(row['readiness'], 'unconfirmed')
        self.assertEqual(row['failure']['actual'], 0.0)
        self.assertIn('unresolved', row['interpretation'])

    def test_wait_passed_before_input_and_failed_assertion_are_distinct(self):
        row = play_guidance([record(command([WAIT, INPUT, ASSERT]), failed=2,
                                    phase='acceptance')])['input_scenarios'][0]
        self.assertEqual(row['readiness'], 'observed_state')
        self.assertEqual(row['failure']['index'], 2)

    def test_failed_or_noncontiguous_wait_does_not_authorize_suggestion(self):
        for failed in (0, 1):
            history = [record(command([dict(kind='assert_state'), WAIT]), failed=failed)]
            self.assertEqual(play_guidance(history)['observed_wait_states'], [])
        history[0]['document']['dry_run'] = True
        self.assertEqual(play_guidance(history)['observed_wait_states'], [])

    def test_editor_changes_expire_wait_examples(self):
        history = [record(command([WAIT])), dict(phase='action', document=dict(commands=[
            dict(id='edit', action='blueprint.compile', arguments=dict(blueprint='/Game/BP_Mode'))]),
            result=dict(success=True))]
        evidence = play_guidance(history, [dict(command=command([INPUT, ASSERT]))])
        self.assertTrue(evidence['observed_wait_states'][0]['stale'])
        self.assertNotIn('suggested_wait_state', evidence['input_scenarios'][0])

    def test_failed_wait_identifies_unreached_state_before_input(self):
        row = play_guidance([record(command([WAIT, INPUT, ASSERT]), failed=0)])['input_scenarios'][0]
        self.assertEqual(row['readiness'], 'failed_state_wait')
        self.assertEqual(row['readiness_failure']['index'], 0)
        self.assertNotIn('failure', row)
