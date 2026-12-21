import copy
import types
import unittest

from unreal_harness.planning.requirement_registry import migrate_saved_plan, record_stage, final_check
from unreal_harness.planning.prompt_plan import activate
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


def saved_plan():
    return {'task': 'Build a deck; add a railing', 'read_only': False, 'items': [
        {'title': 'Build deck', 'status': 'verified', 'task_id': 'old', 'access': 'write'},
        {'title': 'Add railing', 'status': 'active', 'task_id': 'current', 'access': 'read'}]}


def checkpoint():
    checks = [{'id': 'deck', 'success': True, 'description': 'Native deck dimensions match'}]
    return {'status': 'completed', 'prompt_stage': 'Build deck', 'report': {'success': True},
            'history': [{'phase': 'acceptance', 'checks': checks, 'results': [
                {'success': True, 'commands': [{'action': 'level.inspect', 'success': True,
                                               'data': {'actors': [{'label': 'Deck'}]}}]}]}]}


class MigrationTests(unittest.TestCase):
    def test_shared_checks_are_sent_once_and_only_for_final_review(self):
        from unreal_harness.planning.requirement_registry import requirement_sources, review_complete_request
        plan = migrate_saved_plan(saved_plan(), lambda ident: checkpoint())
        self.assertTrue(all('evidence' not in r for r in requirement_sources(plan)))
        planner = types.SimpleNamespace(_structured=lambda instruction, context, *args: context)
        review = review_complete_request(planner, plan)
        self.assertEqual(len(review['stage_evidence']), 1)
        self.assertEqual(review['stage_evidence'][0]['covers'], ['req_1', 'req_2'])
        self.assertEqual(review['stage_evidence'][0]['checks'], checkpoint()['history'][0]['checks'])
        self.assertTrue(all('evidence' not in r for r in review['requirements']))
        self.assertTrue(all(r['evidence'] for r in plan['requirements']))

    def test_completed_stage_proofs_recovered_without_changing_stages_or_rights(self):
        source = saved_plan()
        original = copy.deepcopy(source)
        calls = []
        def load(ident):
            calls.append(ident)
            return checkpoint()
        plan = migrate_saved_plan(source, load)
        self.assertEqual(source, original)
        self.assertEqual(calls, ['old'])
        self.assertEqual(plan['migration']['gaps'], [])
        for before, after in zip(source['items'], plan['items']):
            for key in before:
                self.assertEqual(after[key], before[key])
        with self.assertRaisesRegex(ValueError, 'lack complete'):
            final_check(plan)
        record_stage(plan, {'task_id': 'current', 'success': True,
                            'latest_acceptance': [{'id': 'railing', 'success': True}]})
        final_check(plan)
        self.assertEqual(len(plan['requirements'][0]['evidence']), 2)

    def test_missing_stale_or_wrong_stage_proofs_remain_explicit_gaps(self):
        for defect in ('missing', 'wrong_stage', 'stale', 'dry_run', 'skipped', 'failed'):
            with self.subTest(defect=defect):
                state = checkpoint()
                if defect == 'wrong_stage': state['prompt_stage'] = 'Different stage'
                if defect == 'stale': state['history'].append({'phase': 'action', 'document': {'commands': [
                    {'action': 'level.create_primitive', 'arguments': {}}]}})
                if defect == 'dry_run': state['history'][0]['results'][0]['dry_run'] = True
                if defect == 'skipped': state['history'][0]['results'][0]['commands'][0]['skipped'] = True
                if defect == 'failed': state['report']['success'] = False
                def load(ident):
                    if defect == 'missing': raise ValueError('Checkpoint missing')
                    return state
                plan = migrate_saved_plan(saved_plan(), load)
                self.assertEqual(len(plan['migration']['gaps']), 1)
                self.assertNotIn('requirement_evidence', plan['items'][0])
                self.assertEqual(plan['items'][0]['status'], 'verified')
                self.assertTrue(all(r['status'] == 'pending' for r in plan['requirements']))

    def test_legacy_adapter_activation_does_not_migrate_or_read_checkpoints(self):
        plan = saved_plan()
        agent = types.SimpleNamespace(prompt_plan=plan, planner=types.SimpleNamespace(), run_id='new',
                                      _event=lambda event: None)
        activate(agent)
        self.assertNotIn('requirements', plan)
        self.assertEqual(plan['items'][0]['task_id'], 'old')
        self.assertEqual(plan['items'][1]['task_id'], 'new')
