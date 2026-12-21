import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from test_prompt_plan import Planner, World
from unreal_harness.session import interactive
from unreal_harness.session.conversation import intent, route
from unreal_harness.planning.prompt_plan import advance_plan, run_prompt
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task


ACK = 'я проверил, всё нормально, можешь приступать к следующей задаче'
QUESTION = 'Ты пишешь "Не подтверждено · Verify requested behavior in Play", что именно не получилось подтвердить?'


class ConversationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.world = World(self.root)
        self.project = self.root / 'Test.uproject'
        self.project.write_text('{}')
        self.plan = dict(task='Create two rooms', read_only=False, coverage_mode='legacy',
                         requirements=[dict(id='r', status='pending', verification='inspect')],
                         items=[dict(title='Create first room', status='active', access='write',
                                     task_id='a'*32, covers=['r']),
                                dict(title='Create second room', status='planned', access='write', covers=['r'])])
        self.state = dict(schema_version=1, project=str(self.root), task_id='a'*32, read_only=False,
                          task='Create first room', permissions='review', status='stopped', prompt_plan=self.plan,
                          criteria=Planner().prepare_task('first', {})['criteria'], history=[], events=[],
                          report=dict(success=False, phase='verify', error='Missing folder'))
        self.save(self.state)

    def save(self, state):
        path = self.root / 'Saved/HarnessTasks' / (state['task_id'] + '.json')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state), encoding='utf8')

    def test_questions_are_offline_and_do_not_create_wrapper_tasks(self):
        settings = {'project': str(self.project), 'model': '', 'auto_editor': False}
        with patch.object(interactive, 'load_settings', return_value=settings), \
                patch.object(interactive, 'prepare_project') as prepare, \
                patch.object(interactive, 'list_models') as models, \
                patch('builtins.input', side_effect=['/why aaaa', '/continue aaaa', QUESTION, '/exit']), \
                redirect_stdout(io.StringIO()) as output:
            interactive.launch(['--no-editor'], cli_main=lambda *args: self.fail('unexpected execution'))
        self.assertEqual(output.getvalue().count('Missing folder'), 2)
        models.assert_not_called()
        self.assertEqual(prepare.call_count, 1)

    def test_parent_selection_ignores_only_passive_turns(self):
        wrapper = dict(self.state, task_id='b'*32, task=QUESTION, parent_task_id='a'*32,
                       criteria=[], report=dict(phase='unsupported'))
        self.save(wrapper)
        self.assertEqual(route(self.root, 'b'*32, ACK, 'review').task_id, 'a'*32)
        wrapper['events'] = [dict(kind='unreal_request', document=dict(commands=[
            dict(action='content.create_folder', arguments=dict(path='/Game/Example'))]))]
        self.save(wrapper)
        self.assertEqual(route(self.root, 'b'*32, 'дальше', 'review').task_id, 'b'*32)
        for text in ['почему упала задача и исправь её', 'я проверил, но не работает', 'продолжай строить']:
            self.assertEqual(intent(text), 'task')
        self.assertEqual(route(self.root, 'a'*32, ACK, 'read-only').intent, 'answer')

    def test_explicit_transition_resolves_saved_plan_before_dispatch(self):
        settings = {'project': str(self.project), 'model': 'test', 'auto_editor': False}
        dispatch = Mock()
        with patch.object(interactive, 'load_settings', return_value=settings), \
                patch.object(interactive, 'prepare_project', return_value=True), \
                patch.object(interactive, 'list_models', return_value=['test']), \
                patch('builtins.input', side_effect=['/next', '/next aaaa', '/exit']), \
                redirect_stdout(io.StringIO()):
            interactive.launch(['--no-editor'], cli_main=dispatch)
        dispatch.assert_called_once()
        args = dispatch.call_args.args[0]
        self.assertEqual(args[:2], ['ask', '/next'])
        self.assertEqual(args[args.index('--session') + 1], 'a'*32)

    def test_handoff_with_subject_and_uncertain_statements(self):
        for text in ['я подтверждаю, что установка в порядке, приступай к следующей задаче',
                     'Проверил, освещение работает, переходи к следующему этапу', '/next']:
            self.assertEqual(route(self.root, 'a'*32, text, 'review').intent, 'advance')
        for text in ['я проверил, освещение не работает, переходи к следующему этапу',
                     'пока не переходи к следующему этапу']:
            self.assertTrue(route(self.root, 'a'*32, text, 'review').blocked)
        for mode in ('read-only', 'plan'):
            self.assertTrue(route(self.root, 'a'*32, '/next', mode).blocked)

    def test_handoff_preserves_criteria_and_rechecks_at_finish(self):
        self.world.folders.add('/Game/First')
        planner = Planner()
        reviews = []
        agent = TaskAgent(self.world, planner, permissions='auto', approve=lambda p: reviews.append(p) or True)
        result = run_prompt(agent, ACK, session='a'*32)
        self.assertTrue(result['success'], result.get('error'))
        self.assertEqual(planner.plan_calls, [])
        self.assertEqual(len(reviews), 1)
        self.assertEqual(len([c for doc in self.world.documents if not doc.get('dry_run')
                              for c in doc['commands'] if c['action'] == 'content.create_folder']), 1)
        self.assertIn('/Game/Second', self.world.folders)
        self.assertTrue(all(i['status'] == 'verified' for i in result['prompt_plan']['items']))
        self.assertEqual(load_task(self.root, 'a'*32), self.state)
        self.assertTrue(any(e['kind'] == 'user_acknowledgement' for e in agent.events))
        self.assertTrue(any(e['kind'] == 'deferred_verification' for e in agent.events))

    def test_manual_confirmation_cannot_certify_missing_work(self):
        agent = TaskAgent(self.world, Planner(), permissions='review', approve=lambda p: True)
        result = run_prompt(agent, ACK, session='a'*32)
        self.assertFalse(result['success'])
        self.assertFalse(result['deferred_acceptance']['a'*32][0]['success'])
        self.assertTrue(result['latest_acceptance'][0]['success'])
        self.assertIn('/Game/Second', self.world.folders)
        self.assertIn('отложенные проверки', result['error'])
        self.assertEqual(result['prompt_plan']['items'][0]['status'], 'accepted_by_user')
        self.assertEqual(result['prompt_plan']['requirements'][0]['status'], 'pending')

    def test_probe_cost_and_execution_share_only_within_one_round(self):
        agent = TaskAgent(self.world, Planner())
        agent.prompt_plan = advance_plan(self.state, ACK)
        agent.prompt_plan['items'][1]['status'] = 'active'
        probes = copy.deepcopy(self.state['criteria'][:1])
        probes.append(copy.deepcopy(probes[0]))
        probes[1]['command']['id'] = 'second'
        agent._submit = Mock(return_value=dict(commands=[dict(id='first')]))
        self.assertEqual(agent._probe_cost(probes), 2)
        for _ in range(2):
            results = agent._execute_probes(probes)
            self.assertEqual(results[1]['commands'][0]['id'], 'second')
            self.assertNotEqual(results[0]['commands'][0]['id'], 'second')
        self.assertEqual(agent._submit.call_count, 2)

    def test_only_affected_level_needs_review(self):
        confirm = Mock(side_effect=[False, True])
        agent = TaskAgent(self.world, Planner(), permissions='review', acknowledge_dirty=confirm)
        agent.mode, agent.run_authority = 'review', None
        agent._acknowledged, agent._event = set(), Mock()
        agent._baseline = dict(complete=True, dirty_packages=['/Game/Lab', '/Game/Other'], world='/Game/Lab.Lab')
        doc = dict(commands=[dict(id='move', action='level.set_actor_transform',
                                  arguments=dict(actor_label='Start', transform=dict(location=[0, 0, 0])))])
        review = agent._review_resume_targets
        self.assertEqual(review(dict(doc, dry_run=True)), agent._baseline)
        confirm.assert_not_called()
        self.assertEqual(review(doc), agent._baseline)
        confirm.assert_called_once_with('/Game/Lab')
        self.assertEqual(review(doc)['dirty_packages'], ['/Game/Other'])
        self.assertEqual(review(doc)['dirty_packages'], ['/Game/Other'])
        self.assertEqual(confirm.call_count, 2)

    def test_handoff_never_skips_pending_authorization(self):
        for phase in ('approval_required', 'clarification', 'paused'):
            state = copy.deepcopy(self.state)
            state['report']['phase'] = phase
            with self.assertRaises(ValueError):
                advance_plan(state, ACK)
        with self.assertRaises(ValueError):
            advance_plan(self.state, 'дальше')
