import copy
import json
import unittest

from unreal_harness.context import ContextManager, deduplicate_context
from unreal_harness.providers.profile import profile


class ContextDeduplicationTests(unittest.TestCase):
    def test_lossless_references_precede_evidence_eviction(self):
        context = {'task': 'inspect', 'history': [{'facts': 'example ' * 360}] * 5}
        request = dict(messages=[dict(role='system', content='system'),
                                 dict(role='user', content=json.dumps(context))])
        manager = ContextManager(project_observations=lambda *a, **k: self.fail('unexpected eviction'),
                                 summarize_previous=lambda v: v)
        snapshot = manager.build(request, profile(dict(context_budget=4200)))
        self.assertGreater(snapshot.before_tokens + snapshot.reserve, snapshot.window)
        self.assertEqual(snapshot.context['history'][4]['context_reference'], '/history/0')

    def test_exact_duplicates_retain_freshness_and_local_addresses(self):
        graph = {'graph': 'EventGraph', 'nodes': [{'guid': str(i), 'pins': ['Value']} for i in range(20)]}
        criteria = [{'id': 'check', 'description': 'verify ' * 60}]
        context = dict(criteria=criteria, history=[
            dict(mutation_epoch=1, data=graph), dict(mutation_epoch=2, data=graph)],
            compaction=dict(protected=dict(criteria=criteria)), catalog=[dict(schema=graph)])
        before = copy.deepcopy(context)
        result = deduplicate_context(context)
        self.assertEqual(result['criteria'], criteria)
        self.assertEqual(result['catalog'], context['catalog'])
        self.assertEqual(result['compaction']['protected']['criteria']['context_reference'], '/criteria')
        self.assertEqual(result['history'][1]['data']['context_reference'], '/history/0/data')
        self.assertEqual(result['history'][1]['mutation_epoch'], 2)
        self.assertEqual(context, before)
        self.assertEqual(deduplicate_context(result), result)

    def test_references_resolve_after_budget_eviction(self):
        value = {'details': 'shared engine facts ' * 80}
        context = {'task': 'inspect', 'history': [
            dict(mutation_epoch=1, data=value), dict(mutation_epoch=2, data=value)],
            'memory': value}
        request = dict(messages=[dict(role='system', content='system'),
                                 dict(role='user', content=json.dumps(context))])
        manager = ContextManager(project_observations=lambda v, **k: v, summarize_previous=lambda v: v)
        result = manager.build(request, profile(dict(context_budget=16384)))
        def verify(value):
            if isinstance(value, dict):
                if 'context_reference' in value:
                    target = result.context
                    for part in value['context_reference'].split('/')[1:]:
                        target = target[int(part)] if isinstance(target, list) else target[part]
                    self.assertIsNotNone(target)
                for child in value.values():
                    verify(child)
            elif isinstance(value, list):
                for child in value:
                    verify(child)
        verify(result.context)
        self.assertLess(result.estimated_tokens, result.before_tokens)
