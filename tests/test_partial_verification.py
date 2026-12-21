import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_prompt_plan import Planner, World, RESEARCH
from unreal_harness.planning.prompt_plan import resume_prompt, run_prompt
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.history import interactive_result
from unreal_harness.session.store import load_task
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.contracts.action_contract import ACTION_METADATA
from unreal_harness.verification.acceptance import validate_preparation


GAP = dict(requirement='Folder tint', reason='No color field in inventory',
           missing_capability='Folder color inspection')


class LimitedPlanner(Planner):
    def prepare_task(self, task, context):
        result = super().prepare_task(task, context)
        if 'first' in task:
            result['verification_gaps'] = [GAP]
        return result


class PartialVerificationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / 'Test.uproject').write_text('{}')
        self.world = World(self.root)

    def test_available_work_executes_without_claiming_unobserved_requirement(self):
        agent = TaskAgent(self.world, LimitedPlanner())
        report = agent.run('Create first room')
        self.assertIn('/Game/First', self.world.folders)
        self.assertFalse(report['success'])
        self.assertEqual(report['phase'], 'partial_verification', report.get('error'))
        self.assertEqual(report['outcome'], 'partial_success')
        self.assertTrue(report['execution_succeeded'])
        self.assertFalse(report['verification_complete'])
        self.assertEqual(report['verification_gaps'], [GAP])
        self.assertTrue(report['latest_acceptance'][0]['success'])
        self.assertIn('Folder tint', interactive_result(report))
        checkpoint = load_task(self.root, report['task_id'])
        self.assertEqual(checkpoint['verification_gaps'], [GAP])
        self.world.documents.clear()
        resumed = TaskAgent(self.world, LimitedPlanner()).resume(report['task_id'])
        self.assertEqual(resumed['phase'], 'partial_verification', resumed.get('error'))
        self.assertFalse(resumed['success'])
        actions = [c['action'] for d in self.world.documents for c in d['commands']]
        self.assertIn('content.list', actions)
        self.assertNotIn('content.create_folder', actions)

    def test_independent_stage_runs_but_unproven_precondition_stays_blocked(self):
        planner = LimitedPlanner()
        planner.plan_tasks = lambda *_: [
            dict(title='Create first room', access='write', depends_on=[]),
            dict(title='Create second room', access='write', depends_on=[]),
            dict(title='Dependent', access='write', depends_on=['s1'])]
        result = run_prompt(TaskAgent(self.world, planner), 'Build rooms')
        self.assertEqual(self.world.folders, {'/Game', '/Game/First', '/Game/Second'})
        self.assertFalse(result['success'])
        items = result['prompt_plan']['items']
        self.assertEqual([x['status'] for x in items], ['blocked', 'verified', 'planned'])
        self.assertEqual(items[0]['blockage']['verification_gaps'], [GAP])
        self.assertEqual(result['verification_gaps'], [GAP])
        self.assertFalse(result['verification_complete'])
        for _ in range(2):
            self.world.documents.clear()
            result = resume_prompt(TaskAgent(self.world, planner), result['task_id'])
            self.assertEqual(result['phase'], 'partial')
            self.assertEqual(result['verification_gaps'], [GAP])
            actions = [c['action'] for d in self.world.documents for c in d['commands']]
            self.assertIn('content.list', actions)
            self.assertNotIn('content.create_folder', actions)

    def test_gap_cannot_authorize_writes_or_hide_failed_check(self):
        planner = LimitedPlanner()
        report = TaskAgent(self.world, planner).run('Create first room', read_only=True)
        self.assertNotIn('/Game/First', self.world.folders)
        self.assertFalse(report['success'])
        planner = LimitedPlanner()
        planner.next_step = lambda task, ctx: copy.deepcopy(RESEARCH) if ctx['phase'] == 'research' else {
            'status': 'finish', 'reason': 'done', 'commands': []}
        result = TaskAgent(self.world, planner, max_steps=3).run('Create first room')
        self.assertFalse(result['success'])
        self.assertNotEqual(result['phase'], 'partial_verification')
        self.assertFalse(result.get('execution_succeeded'))

    def test_gap_requires_concrete_checks_and_reason(self):
        prep = LimitedPlanner().prepare_task('first', {})
        validate_preparation(prep)
        for invalid in (dict(prep, criteria=[]), dict(prep, status='unsupported'),
                        dict(prep, verification_gaps=[dict(GAP, reason=' ')])):
            with self.assertRaises(ValueError):
                validate_preparation(invalid)

    def test_provider_sends_tree_contract_and_accepts_partial_readback(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        catalog = [dict(ACTION_METADATA[name], name=name) for name in
                   ('blueprint.inspect', 'blueprint.edit', 'content.list', 'content.create_folder')]
        prepared = LimitedPlanner().prepare_task('first', {})
        reply = {'choices': [{'message': {'content': json.dumps(prepared)}}]}
        with patch.object(planner, '_request', return_value=reply) as request:
            result = planner.prepare_task('Create first room', dict(history=[], action_catalog=catalog))
        self.assertEqual(result['verification_gaps'], [GAP])
        self.assertIn('components[].hierarchy_known', str(request.call_args))
        self.assertIn('components[].parent', str(request.call_args))
