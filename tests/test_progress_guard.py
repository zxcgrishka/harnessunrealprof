import copy
import unittest

from unreal_harness.recovery.progress_guard import ProgressGuard


def edit(identifier='write', target='/Game/BP_Device'):
    return {'status': 'act', 'commands': [{'id': identifier, 'action': 'blueprint.edit',
            'arguments': {'blueprint': target, 'operations': []}}]}


def result(identifier='write', changed=True, **flags):
    return {'success': True, 'commands': [{'id': identifier, 'success': True, **flags}],
            'changed_objects': ['/Game/BP_Device'] if changed else []}


class ProgressGuardTests(unittest.TestCase):
    def test_confirm_does_not_count_a_second_planning_step(self):
        guard = ProgressGuard(2)
        guard.observe({'status': 'help'})
        self.assertIsNotNone(guard.observe(edit()))
        self.assertIsNone(guard.confirm(edit(), result()))
        self.assertEqual(guard.steps, 2)
        self.assertEqual(guard.without_progress, 0)
        guard.confirm(edit(), result())
        self.assertEqual(guard.steps, 2)
        guard.observe({'status': 'help'})
        self.assertEqual(guard.without_progress, 1)

    def test_changing_queries_and_help_cannot_avoid_implementation(self):
        guard = ProgressGuard(3)
        self.assertIsNone(guard.observe({'status': 'help', 'help_query': 'blueprint.edit'}))
        guard.observe({'status': 'act', 'commands': [{'action': 'asset.search', 'id': 'read', 'arguments': {'query': 'new'}}]},
                      {'success': True, 'commands': [{'id': 'read', 'success': True, 'data': {'new': True}}]})
        feedback = guard.observe({'status': 'help', 'help_query': 'object.describe'})
        self.assertEqual(feedback['steps_without_progress'], 3)
        self.assertEqual(feedback, guard.feedback())
        self.assertEqual(feedback['step_kinds'], {'help': 2, 'act': 1})

    def test_only_confirmed_changed_write_resets_count(self):
        guard = ProgressGuard(2)
        guard.observe(edit(), result(changed=False))
        self.assertIsNotNone(guard.observe(edit(), result(success=False)))
        self.assertEqual(guard.without_progress, 2)
        self.assertIsNone(guard.observe(edit(), result()))
        self.assertEqual(guard.without_progress, 0)
        guard.observe(edit('different-id'), result('different-id'))
        self.assertEqual(guard.without_progress, 1)
        guard.observe(edit('new-target', '/Game/BP_Other'), result('new-target'))
        self.assertEqual(guard.without_progress, 0)

    def test_mixed_partial_batch_credits_only_successfully_changed_command(self):
        guard = ProgressGuard(2)
        step = edit()
        step['commands'].append(dict(edit('second', '/Game/BP_Other')['commands'][0]))
        response = dict(success=False, changed_objects=['/Game/BP_Device'], commands=[
            dict(id='write', success=True), dict(id='second', success=False)])
        guard.observe(step, response)
        self.assertEqual(guard.without_progress, 1)
        response['commands'][0]['changed_objects'] = ['/Game/BP_Device']
        guard.observe(step, response)
        self.assertEqual(guard.without_progress, 0)

    def test_save_compile_play_preflight_and_unknown_outcomes_do_not_create_progress(self):
        for action in ('asset.save', 'project.save', 'blueprint.compile', 'gameplay.verify_startup'):
            guard = ProgressGuard(1)
            step = edit()
            step['commands'][0]['action'] = action
            self.assertIsNotNone(guard.observe(step, result()))
        for response in (None, {}, dict(result(), dry_run=True), result(skipped=True)):
            self.assertIsNotNone(ProgressGuard(1).observe(edit(), response))

    def test_first_passed_check_credits_progress_but_repeated_and_failed_checks_do_not(self):
        guard = ProgressGuard(2)
        step = {'status': 'finish', 'commands': []}
        guard.observe(step, checks=[dict(id='identity', success=False)])
        guard.observe(step, checks=[dict(id='identity', success=True)])
        self.assertEqual(guard.without_progress, 0)
        guard.observe(step, checks=[dict(id='identity', success=True)])
        self.assertEqual(guard.without_progress, 1)
        guard.observe(step, checks=[dict(id='behavior', success=True)])
        self.assertEqual(guard.without_progress, 0)

    def test_roundtrip_resume_does_not_forget_edits_or_repeated_checks(self):
        guard = ProgressGuard(2)
        guard.observe(edit(), result(), checks=[dict(id='identity', success=True)])
        guard.observe({'status': 'help'})
        state = guard.export_state()
        original = copy.deepcopy(state)
        resumed = ProgressGuard.from_state(state)
        self.assertIsNotNone(resumed.observe(edit('renamed'), result('renamed'), checks=[dict(id='identity', success=True)]))
        self.assertEqual(state, original)
        self.assertEqual(resumed.steps, 3)

    def test_identity_memory_is_bounded_and_saturation_never_evicts_old_edits(self):
        guard = ProgressGuard(2)
        guard.MAX_IDENTITIES = 2
        for i in range(10):
            guard.observe(edit(target='/Game/BP_' + str(i)), result())
        state = guard.export_state()
        self.assertEqual(len(state['edits']), 2)
        self.assertTrue(state['saturated'])
        self.assertEqual(guard.without_progress, 8)

    def test_invalid_checkpoint_rejected(self):
        for value in (None, {}, {'version': 3}):
            with self.assertRaises(ValueError):
                ProgressGuard.from_state(value)
        for limit in (True, 0, -1, 101):
            with self.assertRaises(ValueError):
                ProgressGuard(limit)
        state = ProgressGuard().export_state()
        state['edits'] = ['arbitrary-text']
        with self.assertRaises(ValueError):
            ProgressGuard.from_state(state)
