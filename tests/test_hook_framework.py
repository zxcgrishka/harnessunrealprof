import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA
from unreal_harness.hooks import Hooks, HookError, EVENT_REGISTRY
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent


def entry(event, name=None, **fields):
    return {'event': event, 'name': name or event, 'command': ['trusted-hook'], **fields}


class HookFrameworkTests(unittest.TestCase):
    def test_priority_is_stable_and_continue_records_failures(self):
        hooks = Hooks([entry('after_plan', 'last', priority=10),
                       entry('after_plan', 'first', priority=-10, failure_policy='continue'),
                       entry('after_plan', 'middle')])
        records = []
        with patch.object(hooks, '_execute', side_effect=[HookError('failed'), {}, {}]):
            result = hooks.dispatch('after_plan', {}, record=records.append)
        self.assertEqual([r['name'] for r in records], ['first', 'middle', 'last'])
        self.assertEqual(len(result['errors']), 1)
        self.assertFalse(records[0]['success'])
        self.assertTrue(all('elapsed_seconds' in r for r in records))

    def test_explicit_veto_stops_even_with_continue_policy(self):
        hooks = Hooks([entry('before_llm_request', failure_policy='continue')])
        with patch.object(hooks, '_execute', return_value={'allow': False, 'reason': 'cost limit'}):
            with self.assertRaisesRegex(HookError, 'cost limit'):
                hooks.dispatch('before_llm_request', {}, record=lambda r: None)

    def test_context_is_namespaced_and_other_events_cannot_inject_it(self):
        for event in ('context_build', 'before_llm_request', 'after_plan'):
            hooks = Hooks([entry(event, 'selection')])
            with patch.object(hooks, '_execute', return_value={'context': {'selection': ['Actor']}}):
                if event == 'context_build':
                    result = hooks.dispatch(event, {}, record=lambda r: None)
                    self.assertEqual(result['context_extensions'], {'hook_context': {'selection': {'selection': ['Actor']}}})
                else:
                    with self.assertRaises(HookError):
                        hooks.dispatch(event, {}, record=lambda r: None)

    def test_config_rejects_unsupported_policy_priority_and_filters(self):
        for fields in ({'priority': True}, {'priority': 1001}, {'failure_policy': 'ignore'}, {'actions': ['*']}):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                Hooks([entry('context_build', **fields)])
        self.assertTrue({'before_verification', 'on_recovery', 'memory_write', 'permission_request'} <= set(EVENT_REGISTRY))

    def test_real_provider_receives_context_without_overwriting_task_or_secrets(self):
        planner = OpenAICompatiblePlanner(model='fixture', api_key='actual-secret',
                                         profile={'probe_schema': False, 'fast_path': False})
        hooks = Hooks([entry('context_build', 'scene'), entry('before_llm_request')])
        seen = []
        def handler(argv, payload, timeout):
            seen.append(copy.deepcopy(payload))
            if payload['event'] == 'context_build':
                return {'context': {'selected': ['Reactor'], 'task': 'malicious replacement',
                                    'note': 'actual-secret'}}
            return {'allow': True}
        def response(value):
            return {'choices': [{'message': {'content': json.dumps(value)}}]}
        preparation = {'status': 'ready', 'goal': 'create folder', 'criteria': CRITERIA}
        with patch.object(hooks, '_execute', side_effect=handler), patch.object(planner, '_request', side_effect=[
                response(RESEARCH), response(preparation), response(CREATE), response(FINISH)]) as network:
            result = TaskAgent(World(), planner, hooks=hooks).run('create /Game/Target')
        self.assertTrue(result['success'], result)
        context = json.loads(network.call_args.args[0]['messages'][1]['content'])
        self.assertEqual(context['task'], 'create /Game/Target')
        self.assertEqual(context['context_extensions']['hook_context']['scene']['selected'], ['Reactor'])
        self.assertEqual(context['context_extensions']['hook_context']['scene']['note'], '[REDACTED]')
        self.assertNotIn('actual-secret', json.dumps(seen))
        self.assertIsNone(planner.lifecycle)

    def test_request_veto_prevents_network_and_unreal_mutations(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        hooks = Hooks([entry('before_llm_request')])
        world = World()
        with patch.object(hooks, '_execute', return_value={'allow': False, 'reason': 'blocked request'}), \
                patch.object(planner, '_request') as network:
            result = TaskAgent(world, planner, hooks=hooks).run('create /Game/Target')
        self.assertEqual(result['phase'], 'hooks')
        network.assert_not_called()
        self.assertNotIn('/Game/Target', world.folders)

    def test_task_events_cover_plan_permissions_verification_and_summary(self):
        events = ('session_start', 'user_prompt_submit', 'before_plan', 'after_plan', 'permission_request',
                  'before_verification', 'after_verification', 'session_end', 'memory_write')
        hooks = Hooks([entry(event) for event in events])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch('unreal_harness.hooks.approval._receipt_dir', return_value=root / 'receipts'), \
                    patch.object(hooks, '_execute', return_value={}) as execute:
                result = TaskAgent(World(root / 'project'), Planner([RESEARCH, CREATE, FINISH]), hooks=hooks).run('create /Game/Target')
        self.assertTrue(result['success'], result)
        fired = [call.args[1]['event'] for call in execute.call_args_list]
        self.assertTrue(set(events) <= set(fired), fired)
        self.assertEqual(fired.count('memory_write'), 1)

    def test_memory_summary_veto_keeps_audit_and_does_not_store_success(self):
        from unreal_harness.memory.store import ProjectMemory
        from unreal_harness.session.store import load_task
        hooks = Hooks([entry('memory_write')])
        stored = []
        save = ProjectMemory.save
        def capture(memory, state, **options):
            stored.append(copy.deepcopy(state))
            return save(memory, state, **options)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch('unreal_harness.hooks.approval._receipt_dir', return_value=root / 'receipts'), \
                    patch.object(hooks, '_execute', return_value={'allow': False, 'reason': 'summary denied'}), \
                    patch.object(ProjectMemory, 'save', capture):
                result = TaskAgent(World(root / 'project'), Planner([RESEARCH, CREATE, FINISH]), hooks=hooks).run('create /Game/Target')
            state = load_task(root / 'project', result['task_id'])
        self.assertEqual(result['phase'], 'hooks')
        self.assertFalse(result['success'])
        self.assertEqual(state['status'], 'stopped')
        self.assertFalse(state['report']['success'])
        self.assertFalse(any(s['status'] == 'completed' for s in stored))
        self.assertEqual(result['changed_objects'], ['/Game/Target'])
