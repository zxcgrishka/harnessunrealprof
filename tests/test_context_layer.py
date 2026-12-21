import copy
import json
import unittest
from unittest.mock import patch

from unreal_harness.context import ContextManager, ContextBudgetExceeded
from unreal_harness.providers.profile import profile
from unreal_harness.diagnostics.observability import summarize_previous_task
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, compact_observations, recent_observations


def request(context):
    return {'model': 'fixture', 'messages': [{'role': 'system', 'content': 'Fixed protocol'},
            {'role': 'user', 'content': json.dumps(context)}]}


def manager():
    return ContextManager(project_observations=lambda rows, **kwargs:
                          compact_observations(recent_observations(rows, limit=1), limit=1,
                                               targets=[kwargs['task']]),
                          summarize_previous=summarize_previous_task)


class ContextLayerTests(unittest.TestCase):
    def test_pressure_preserves_original_task_checks_and_schema(self):
        fixed = {'task': 'Create Aurora with 20 metre diameter', 'criteria': [{'value': 2000}],
                 'critical_state': {'coordinates': [-4000, 0, 0]},
                 'catalog': [{'name': 'level.inspect', 'arguments_schema': {'exact': True}}],
                 'examples': ['Unrelated example ' * 1000]}
        original = copy.deepcopy(fixed)
        snapshot = manager().build(request(fixed), profile({'context_budget': 3000}))
        self.assertLessEqual(snapshot.estimated_tokens + snapshot.reserve, snapshot.window)
        for name in ('task', 'criteria', 'critical_state', 'catalog'):
            self.assertEqual(snapshot.context[name], fixed[name])
        self.assertEqual(fixed, original)
        self.assertIn('examples', snapshot.omitted)

    def test_failure_happens_before_transport_and_never_discards_requirements(self):
        context = {'task': 'Explicit requirements ' * 2000, 'criteria': [{'value': 20}]}
        with self.assertRaises(ContextBudgetExceeded) as caught:
            manager().build(request(context), profile({'context_budget': 3000}))
        self.assertEqual(caught.exception.snapshot.context, context)

    def test_evidence_priority_retains_relevant_recent_fact(self):
        rows = []
        for i in range(10):
            rows.append({'evidence_snapshot': True, 'action': 'level.inspect', 'arguments': {'actor_label': str(i)},
                         'mutation_epoch': i, 'current_mutation_epoch': 9,
                         'result': {'success': True, 'data': {'detail': ('Aurora' if i == 9 else 'Other') * 100}}})
        context = {'task': 'Build Aurora', 'observations': rows, 'examples': ['unused' * 1000]}
        snapshot = manager().build(request(context), profile({'context_budget': 4000}))
        self.assertTrue(any(r.get('mutation_epoch') == 9 for r in snapshot.context['observations']))
        self.assertLessEqual(snapshot.estimated_tokens + snapshot.reserve, snapshot.window)
        self.assertTrue(snapshot.metrics()['compacted'])

    def test_snapshot_does_not_expose_context_contents(self):
        snapshot = manager().build(request({'task': 'secret-value-123', 'api_key': 'secret-key-456'}), profile())
        encoded = json.dumps(snapshot.metrics())
        self.assertNotIn('secret-value-123', encoded)
        self.assertNotIn('secret-key-456', encoded)
        self.assertIn('digest', encoded)

    def test_extensions_and_lifecycle_cannot_overwrite_fixed_task(self):
        planner = OpenAICompatiblePlanner(model='fixture', api_key='secret-key-456', profile={'probe_schema': False})
        planner.context_extensions = {'skills': [{'name': 'building'}]}
        calls = []
        def lifecycle(event, data):
            calls.append((event, data))
            if event == 'context_build':
                data['context']['task'] = 'tampered'
                return {'context_extensions': {'task': 'reference-only'}}
            return {}
        planner.lifecycle = lifecycle
        payload = request({'task': 'Create Aurora', 'api_key': 'secret-key-456'})
        with patch.object(planner, '_request', return_value={'choices': []}) as transport:
            planner._request_safe(payload, {'Authorization': 'Bearer secret-key-456'}, output_schema={'type': 'object'})
        sent = json.loads(transport.call_args.args[0]['messages'][1]['content'])
        self.assertEqual(sent['task'], 'Create Aurora')
        self.assertEqual(sent['context_extensions']['task'], 'reference-only')
        self.assertEqual([event for event, _ in calls], ['context_build', 'before_llm_request', 'after_llm_response'])
        self.assertNotIn('secret-key-456', json.dumps(calls))
        self.assertNotIn('context_extensions', json.loads(payload['messages'][1]['content']))

    def test_ablation_disables_compaction_but_keeps_the_hard_limit(self):
        value = request({'task': 'Create Aurora', 'examples': ['Discardable ' * 2000]})
        enabled = manager().build(value, profile({'context_budget': 3000}))
        self.assertTrue(enabled.metrics()['compacted'])
        with self.assertRaises(ContextBudgetExceeded) as caught:
            manager().build(value, profile({'context_budget': 3000}), disable_compaction=True)
        disabled = caught.exception.snapshot
        self.assertEqual(disabled.estimated_tokens, disabled.before_tokens)
        self.assertIn('examples', disabled.context)
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'context_budget': 3000})
        planner.disable_compaction = True
        with patch.object(planner, '_request') as transport, self.assertRaisesRegex(Exception, 'context budget'):
            planner._request_safe(value, {}, output_schema={'type': 'object'})
        transport.assert_not_called()

    def test_snapshot_records_source_and_freshness_without_values(self):
        snapshot = manager().build(request({'task': 'Create Aurora', 'memory': {'value': 'history'},
                                           'project_conventions': 'rules',
                                           'context_extensions': {'skills': ['city'], 'hook_context': {'guard': 'ok'}}}), profile())
        sections = {section['id']: section for section in snapshot.sections}
        self.assertEqual(sections['memory']['source'], 'project_memory')
        self.assertEqual(sections['memory']['freshness'], 'historical')
        self.assertEqual(sections['context_extensions.skills']['source'], 'project_skills')
        self.assertEqual(sections['context_extensions.hook_context']['source'], 'lifecycle_hook')
        self.assertTrue(sections['project_conventions']['pinned'])

    def test_context_failure_does_not_call_network(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'context_budget': 3000})
        with patch.object(planner, '_request') as transport, self.assertRaisesRegex(Exception, 'context budget'):
            planner._request_safe(request({'task': 'Required ' * 5000}), {}, output_schema={'type': 'object'})
        transport.assert_not_called()
