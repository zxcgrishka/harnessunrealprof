import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.security.identity import signature
from unreal_harness.unreal.contracts.identity import command_key
from unreal_harness.session.projection import derive_state, strategy_key
from unreal_harness.unreal.contracts.catalog import registry_check, capability_view, resolve_selection
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.guidance import tool_help
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, PlanningFailure
from unreal_harness.recovery.strategies import RecoveryStopped
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA, act
from test_recovery import AdaptivePlanner


def response(value):
    return {'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]}


class ControlTests(unittest.TestCase):
    def test_registry_and_policy_views_are_consistent_for_every_action(self):
        self.assertEqual(registry_check(), [])
        for meta in describe_contract():
            self.assertTrue(meta['usage']['permissions'])
            self.assertTrue(meta['usage']['errors'])
        catalog = describe_contract(['content.list', 'content.create_folder'])
        view = capability_view(catalog, 'research')
        self.assertIn('content.create_folder', view['runtime_available'])
        self.assertNotIn('content.create_folder', view['policy_allowed'])
        self.assertEqual(view['selected'], [])

    def test_empty_or_read_only_selection_never_hides_permitted_write(self):
        for write in (m for m in describe_contract() if m['mutates']):
            read = describe_contract(['content.list'])[0]
            catalog = [read, write]
            for selected in (set(), {'content.list'}):
                result = resolve_selection(catalog, selected, task=write['name'])
                self.assertIn(write['name'], {m['name'] for m in result})
        catalog = describe_contract(['content.list'])
        self.assertEqual({m['name'] for m in resolve_selection(catalog, set(), read_only=True)}, {'content.list'})

    def test_capability_discovery_sees_writes_once_and_execution_phase_stays_read_only(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        context = {'phase': 'research', 'action_catalog': describe_contract(), 'criteria': [],
                   'history': [], 'steps_remaining': 5, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'content.list', 'content.create_folder'}) as router, patch.object(planner, '_request', side_effect=[response(RESEARCH), response(CREATE)]) as request:
            self.assertEqual(planner.next_step('create folder', context)['status'], 'act')
            context.update(phase='action', criteria=CRITERIA)
            planner.next_step('create folder', context)
        self.assertEqual(router.call_count, 1)
        self.assertTrue(any(m['mutates'] for m in router.call_args.args[1]))
        research = json.loads(request.call_args_list[0].args[0]['messages'][1]['content'])
        self.assertNotIn('content.create_folder', research['capability_resolution']['policy_allowed'])
        self.assertIn('content.create_folder', research['capability_resolution']['runtime_available'])

    def test_known_mutating_contract_never_executes_example_arguments(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        catalog = describe_contract()
        context = {'phase': 'action', 'action_catalog': catalog, 'criteria': CRITERIA,
                   'history': [], 'steps_remaining': 4, 'read_only': False,
                   'known_help': {'content.create_folder': tool_help(catalog, 'content.create_folder')}}
        duplicate = {'status': 'help', 'reason': 'same contract', 'help_query': 'content.create_folder', 'commands': []}
        with patch.object(planner, '_select_actions') as router, patch.object(planner, '_request', return_value=response(duplicate)) as request:
            with self.assertRaises(PlanningFailure):
                planner.next_step('create folder', context)
        router.assert_not_called()
        self.assertEqual(request.call_count, planner.max_corrections + 1)

    def test_signatures_ignore_command_ids_and_dictionary_order(self):
        left = CREATE['commands'][0]
        right = dict(left, id='different', arguments=dict(reversed(list(left['arguments'].items()))))
        self.assertEqual(command_key(left), command_key(right))
        self.assertEqual(signature({'a': 1, 'b': 2}), signature({'b': 2, 'a': 1}))
        self.assertEqual(strategy_key({'strategy': 'inspect', 'commands': [left], 'reason': 'one'}),
                         strategy_key({'reason': 'two', 'commands': [right], 'strategy': 'inspect'}))

    def test_alternating_reads_do_not_manufacture_progress(self):
        alternate = act('content.list', {'path': '/Game/Elsewhere'})
        planner = AdaptivePlanner([RESEARCH, RESEARCH, alternate, RESEARCH, alternate, RESEARCH],
                                  [{'strategy': 'replan', 'reason': 'different', 'approach': 'another plan'}] * 2)
        report = TaskAgent(World(), planner, max_steps=8).run('create folder')
        self.assertFalse(report['success'])
        self.assertTrue(any(f['category'] == 'stagnation' for f in planner.failures))
        self.assertIn('already attempted', report['error'])
        self.assertEqual(report['recovery_attempts'], 1)

    def test_budget_and_cancel_failures_never_enter_model_recovery(self):
        for category in ('context_limit', 'output_length', 'timeout', 'cancelled', 'permissions', 'unknown_execution'):
            planner = AdaptivePlanner([RESEARCH, PlanningFailure('terminal', category)], [])
            report = TaskAgent(World(), planner).run('create folder')
            self.assertFalse(report['success'])
            self.assertEqual(planner.failures, [])
            self.assertEqual(report['recovery_attempts'], 0)

    def test_resume_rebuilds_control_from_events_not_cached_projection(self):
        with tempfile.TemporaryDirectory() as directory:
            world = World(Path(directory))
            help_step = {'status': 'help', 'reason': 'contract', 'help_query': 'content.list', 'commands': []}
            stopped = TaskAgent(world, Planner([help_step, RESEARCH, CREATE]), max_steps=3).run('create /Game/Target')
            saved = load_task(directory, stopped['task_id'])
            self.assertIn('content.list', saved['control']['help_cache'])
            saved['control']['confirmed_changes'] = ['/Game/Forged']
            Path(stopped['audit_path']).write_text(json.dumps(saved), encoding='utf-8')
            planner = Planner([RESEARCH, FINISH])
            resumed = TaskAgent(world, planner).resume(stopped['task_id'])
            self.assertTrue(resumed['success'], resumed)
            self.assertIn('content.list', planner.contexts[0]['known_help'])
            self.assertNotIn('/Game/Forged', resumed['control']['confirmed_changes'])
            self.assertEqual(len([d for d in world.documents if not d.get('dry_run') and any(c['action'] == 'content.create_folder' for c in d['commands'])]), 1)

    def test_projection_keeps_partial_results_and_unknown_pending_distinct(self):
        command = CREATE['commands'][0]
        events = [{'kind': 'unreal_request', 'document': {'run_id': 'one', 'commands': [command]}},
                  {'kind': 'unreal_response', 'request_id': 'one', 'result': {'success': True,
                   'commands': [{'id': command['id'], 'success': True}], 'changed_objects': ['/Game/Target']}},
                  {'kind': 'unreal_request', 'document': {'run_id': 'two', 'commands': [command]}}]
        state = derive_state('original', events, CRITERIA)
        self.assertEqual(state['pending_requests'], ['two'])
        self.assertEqual(state['confirmed_changes'], ['/Game/Target'])
        self.assertEqual(state['requirements'], CRITERIA)
        self.assertEqual(state['operations'][0]['success'], True)

    def test_context_compaction_precedes_http_and_keeps_requirements(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'context_budget': 4096,
            'max_output_tokens': 256, 'response_reserve': 256})
        original = {'task': 'Preserve /Game/Exact', 'criteria': CRITERIA, 'confirmed_changes': ['/Game/Done'],
                    'history': [{'phase': 'read', 'result': {'items': [{'name': str(i)} for i in range(1000)]}}],
                    'examples': ['x' * 20000]}
        payload = {'messages': [{'role': 'system', 'content': 'instructions'}, {'role': 'user', 'content': json.dumps(original)}]}
        events = []
        planner.trace_callback = events.append
        with patch.object(planner, '_request', return_value=response({})) as request:
            planner._request_safe(payload, {}, output_schema={'type': 'object'})
        sent = json.loads(request.call_args.args[0]['messages'][1]['content'])
        self.assertEqual(sent['task'], original['task'])
        self.assertEqual(sent['criteria'], CRITERIA)
        self.assertEqual(sent['confirmed_changes'], ['/Game/Done'])
        self.assertTrue(any(e['kind'] == 'context_compaction' for e in events))
        self.assertEqual(len(original['history'][0]['result']['items']), 1000)

    def test_runtime_revision_invalidates_discovery_but_phase_change_does_not(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        context = {'phase': 'action', 'action_catalog': describe_contract(), 'criteria': CRITERIA,
                   'history': [], 'steps_remaining': 5, 'read_only': False, 'control_state': {'backend_revision': 'v1'}}
        with patch.object(planner, '_select_actions', return_value={'content.list', 'content.create_folder'}) as router, patch.object(planner, '_request', return_value=response(CREATE)):
            planner.next_step('create folder', context)
            planner.next_step('create folder', context)
            context['control_state']['backend_revision'] = 'v2'
            planner.next_step('create folder', context)
        self.assertEqual(router.call_count, 2)

    def test_cancel_preserves_completed_work_and_is_resumable(self):
        class CancelPlanner(Planner):
            def next_step(self, task, context):
                if len(self.contexts) == 2:
                    raise KeyboardInterrupt()
                return super().next_step(task, context)
        with tempfile.TemporaryDirectory() as directory:
            world = World(Path(directory))
            stopped = TaskAgent(world, CancelPlanner([RESEARCH, CREATE])).run('create /Game/Target')
            self.assertEqual(stopped['phase'], 'cancelled')
            self.assertEqual(stopped['changed_objects'], ['/Game/Target'])
            resumed = TaskAgent(world, Planner([RESEARCH, FINISH])).resume(stopped['task_id'])
            self.assertTrue(resumed['success'], resumed)

    def test_help_cache_uses_canonical_identity_not_query_whitespace(self):
        first = {'status': 'help', 'reason': 'schema', 'help_query': 'content.list', 'commands': []}
        second = dict(first, help_query='  content.list  ')
        planner = Planner([first, second, FINISH])
        world = World()
        world.folders.add('/Game/Target')
        result = TaskAgent(world, planner).run('inspect')
        self.assertTrue(result['success'], result)
        self.assertEqual(len(planner.contexts), 3)
        self.assertTrue(any(d['commands'][0]['action'] == 'content.list' and not d.get('dry_run') for d in world.documents))

    def test_model_unsupported_claim_is_not_a_verified_backend_limit(self):
        unsupported = {'status': 'unsupported', 'reason': 'cannot plan', 'commands': []}
        result = TaskAgent(World(), Planner([RESEARCH, unsupported])).run('create folder')
        self.assertFalse(result['success'])
        self.assertEqual(result['outcome'], 'unconfirmed')

    def test_recovery_can_discover_any_runtime_read_not_a_fixed_shortlist(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        context = {'action_catalog': describe_contract(['object.describe_functions']), 'criteria': [], 'history': []}
        decision = {'strategy': 'inspect', 'reason': 'Discover functions', 'commands': [
            {'id': 'read', 'action': 'object.describe_functions', 'arguments': {'object': '/Game/Test'}}]}
        with patch.object(planner, '_request', return_value=response(decision)):
            result = planner.recover_step('Inspect available functions', context, {'category': 'missing_information', 'error': 'need contract'})
        self.assertEqual(result, decision)


if __name__ == '__main__':
    unittest.main()
