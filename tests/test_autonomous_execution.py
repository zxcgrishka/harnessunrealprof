import json
import tempfile
import unittest
from collections import deque
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from test_goal_behavior import GoalPlanner, FINISH
from test_prompt_plan import RESEARCH, World, act
from unreal_harness.providers.routing import InferenceBudget
from unreal_harness.unreal.state import project_state
from unreal_harness.planning.prompt_plan import run_prompt
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ProviderError
from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.visual.evidence import visual_review_policy


class LegacyProfileTests(unittest.TestCase):
    def test_expanded_profile_predating_routing_preserves_auto_limits(self):
        from unreal_harness.providers.profile import DEFAULTS, profile
        old = dict(DEFAULTS)
        for key in ('catalog_mode', 'max_commands_mode', 'worker_models', 'fallback_model',
                    'model_prices', 'request_budget', 'token_budget', 'continuous_vision'):
            del old[key]
        self.assertEqual(profile(old)['max_commands_mode'], 'auto')
        self.assertEqual(profile(old)['catalog_mode'], 'auto')
        self.assertEqual(profile({'max_commands': 80})['max_commands_mode'], 'fixed')


class AutonomousExecutionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.world = World(Path(tmp.name))

    def test_new_independent_evidence_wakes_blocker_with_original_predicate(self):
        planner = GoalPlanner(first_blocked=False)
        a, b = 'Inspect shared folder', 'Build independent deliverable'
        planner.plan_tasks = lambda *_: [dict(title=a, access='read', depends_on=[]),
                                         dict(title=b, access='write', depends_on=[])]
        planner.step_queues[a] = deque([RESEARCH, dict(status='unsupported', reason='Missing folder', commands=[]),
                                        RESEARCH, FINISH])
        prepare = planner.prepare_task
        prepared = []
        def fixed(task, context):
            prepared.append(task)
            return prepare(b, context)
        planner.prepare_task = fixed
        report = run_prompt(TaskAgent(self.world, planner, permissions='auto'), 'Create and inspect folder')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(prepared, [a, b])
        self.assertEqual(report['goal_usage']['attempts'], 3)
        self.assertEqual(report['prompt_plan']['items'][0]['automatic_retry']['source'], 's2')
        self.assertEqual(report['latest_acceptance'][0]['id'], 'exists')

    def test_diagnostic_probe_does_not_replace_final_verification(self):
        planner = GoalPlanner(first_blocked=False)
        title = 'Build independent deliverable'
        planner.plan_tasks = lambda *_: [dict(title=title, access='write')]
        planner.step_queues[title] = deque([RESEARCH, dict(status='unsupported', reason='Uncertain', commands=[]),
            act('content.create_folder', {'path': '/Game/Independent'}), FINISH])
        planner.review_strategy = lambda *_: dict(decision='check:exists', reason='Test presence', approach='Inspect first')
        agent = TaskAgent(self.world, planner, permissions='auto')
        result = run_prompt(agent, title)
        self.assertTrue(result['success'], result.get('error'))
        self.assertFalse(next(e['check'] for e in agent.events if e['kind'] == 'hypothesis_result')['success'])
        self.assertTrue(result['latest_acceptance'][0]['success'])

    def test_conflicting_current_reads_only(self):
        def observed(action, data):
            return dict(document=dict(commands=[dict(id='x', action=action, arguments={})]),
                        result=dict(success=True, commands=[dict(id='x', success=True, data=data)]))
        rows = [observed('object.inspect', dict(object='/Game/W.W:Actor', properties=dict(bHidden=True))),
                observed('level.inspect', dict(actors=[dict(path='/Game/W.W:Actor', hidden=False)]))]
        self.assertEqual(project_state(rows)['conflicts'][0]['field'], 'hidden')
        self.assertFalse(project_state(rows, 1)['conflicts'])
        rows.append(observed('level.inspect', dict(actors=[dict(path='/Game/W.W:Actor', hidden=True)])))
        self.assertFalse(project_state(rows)['conflicts'])

    def test_continuous_review_respects_consent(self):
        commands = [dict(action='level.spawn_actor')]
        profile = dict(continuous_vision=True, image_input=True)
        self.assertTrue(visual_review_policy('Build', commands, profile=profile)['requested'])
        self.assertEqual(visual_review_policy('Build', commands, profile=profile, image_available=True,
                        vision_available=True, consent=False)['status'], 'unavailable')

    def test_stage_executor_has_own_planner_and_shared_policy(self):
        parent = GoalPlanner(first_blocked=False)
        parent.profile = dict(worker_models={'author': 'creator'})
        parent.plan_tasks = lambda *_: [dict(title='Build independent deliverable', access='write'),
                                         dict(title='Build dependent deliverable', access='write')]
        child = GoalPlanner(first_blocked=False)
        calls = []
        agent = TaskAgent(self.world, parent, permissions='review', approve=lambda p: calls.append(p) or True)
        with patch('unreal_harness.providers.routing.worker', return_value=child) as dispatch:
            result = run_prompt(agent, 'Create both folders')
        self.assertTrue(result['success'], result.get('error'))
        dispatch.assert_called_once_with(parent, 'creator')
        self.assertEqual(len(calls), 2)
        self.assertEqual({name for name, _ in child.runs}, {'Build dependent deliverable'})
        self.assertEqual(result['prompt_plan']['items'][1]['worker']['model'], 'creator')


class ProviderSelectionTests(unittest.TestCase):
    def call(self, planner):
        return planner._request_safe(dict(model=planner.model, messages=[
            dict(role='system', content='Respond in JSON'), dict(role='user', content=json.dumps(dict(task='inspect')))]),
            {}, output_schema=dict(type='object', properties={}))

    def test_transient_failover_only_with_same_endpoint_and_shared_ledger(self):
        planner = OpenAICompatiblePlanner(model='primary', profile=dict(probe_schema=False,
            fallback_model='secondary', request_budget=2, model_prices={'secondary': [1, 2]}))
        planner.context_extensions = dict(skills=[dict(name='reference')])
        planner.disable_compaction = True
        sent = []
        def send(client, request, headers):
            sent.append((client.endpoint, request['model']))
            if client.model == 'primary':
                raise HTTPError('http://fixture', 502, 'Bad Gateway', {}, BytesIO(b'gateway'))
            self.assertTrue(client.disable_compaction)
            self.assertIsNot(client.context_extensions['skills'], planner.context_extensions['skills'])
            self.assertEqual(json.loads(request['messages'][1]['content'])['context_extensions'],
                             planner.context_extensions)
            return dict(choices=[], usage=dict(prompt_tokens=5, completion_tokens=2))
        with patch.object(OpenAICompatiblePlanner, '_request', send):
            self.call(planner)
            with self.assertRaises(InferenceBudget):
                self.call(planner)
        self.assertEqual(sent, [(planner.endpoint, 'primary'), (planner.endpoint, 'secondary')])
        usage = planner.ledger.report(planner.profile['model_prices'])
        self.assertIsNone(usage['primary']['cost'])
        self.assertEqual(usage['secondary']['cost'], 9 / 1_000_000)

    def test_no_model_change_on_lost_authority_or_throttling(self):
        for code in (401, 403, 429):
            planner = OpenAICompatiblePlanner(model='primary', profile=dict(probe_schema=False, fallback_model='other'))
            with patch.object(OpenAICompatiblePlanner, '_request', side_effect=HTTPError(
                    'http://fixture', code, 'denied', {}, BytesIO(b'denied'))) as send:
                with self.assertRaises(ProviderError):
                    self.call(planner)
                self.assertEqual(send.call_count, 1)

    def test_token_reserve_precedes_dispatch(self):
        planner = OpenAICompatiblePlanner(model='primary', profile=dict(probe_schema=False, token_budget=10))
        with patch.object(planner, '_request') as send:
            with self.assertRaises(InferenceBudget):
                self.call(planner)
            send.assert_not_called()
