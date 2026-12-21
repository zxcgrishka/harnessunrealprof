import unittest

from unreal_harness.verification.requirements import acceptance_snapshot, persistence_errors
from unreal_harness.session.history import format_task, interactive_result


class SaveEvidenceTests(unittest.TestCase):
    def test_saved_edit_after_failed_check_requires_fresh_acceptance(self):
        path = '/Game/Examples/BP_Test.BP_Test'
        old = [{'id': 'save', 'success': False, 'host_requirement': 'persistence'}]
        history = [
            {'phase': 'acceptance', 'checks': old},
            {'phase': 'action', 'document': {'commands': [
                {'id': 'edit', 'action': 'blueprint.edit', 'arguments': {'blueprint': path, 'save': True}}]},
             'result': {'commands': [{'id': 'edit', 'success': True, 'data': {'blueprint': path, 'saved': True}}]}},
        ]
        self.assertEqual(persistence_errors('Save the Blueprint', history, read_only=False), [])
        self.assertEqual(acceptance_snapshot(history), (old, True))
        archived = {'task_id': 'a' * 32, 'task': 'save', 'history': history,
                    'report': {'latest_acceptance': old, 'remaining_checks': ['host_save']}}
        output = format_task(archived)
        self.assertIn('устарели', output)
        self.assertNotIn('host_save', output)
        self.assertNotIn('FAIL', output)
        history.append({'phase': 'acceptance', 'checks': [{'id': 'save', 'success': True}]})
        self.assertEqual(acceptance_snapshot(history), (history[-1]['checks'], False))

    def test_preflight_and_skipped_writes_preserve_checks_but_unknown_write_invalidates(self):
        old = [{'id': 'state', 'success': True}]
        command = {'id': 'edit', 'action': 'blueprint.edit', 'arguments': {}}
        for extra in (
            {'phase': 'preflight', 'document': {'commands': [command]}},
            {'phase': 'action', 'document': {'commands': [command], 'dry_run': True}},
            {'phase': 'action', 'document': {'commands': [command]},
             'result': {'commands': [{'id': 'edit', 'skipped': True}]}}):
            self.assertEqual(acceptance_snapshot([{'phase': 'acceptance', 'checks': old}, extra]), (old, False))
        extra = {'phase': 'action', 'document': {'commands': [command]},
                 'result': {'execution_status': 'unknown'}}
        self.assertEqual(acceptance_snapshot([{'phase': 'acceptance', 'checks': old}, extra]), (old, True))

    def test_stale_report_does_not_render_old_failure_as_current(self):
        output = interactive_result({'success': False, 'acceptance_stale': True,
            'acceptance': [{'id': 'save', 'success': False, 'description': 'obsolete failure'}]})
        self.assertIn('устарели', output)
        self.assertNotIn('obsolete failure', output)
        self.assertNotIn('Проверки ·', output)
