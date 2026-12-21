import copy
import json
import unittest

from unreal_harness.context import ContextManager
from unreal_harness.context.manager import ContextManager as LayerManager
from unreal_harness.providers.profile import profile


class ContextLayerTests(unittest.TestCase):
    def test_extensions_are_budgeted_reference_data_and_cannot_override_task(self):
        manager = ContextManager(project_observations=lambda v, **kw: v, summarize_previous=lambda v: v)
        request = dict(messages=[dict(role='system', content='protocol'),
                                 dict(role='user', content=json.dumps(dict(task='original', criteria=[])))])
        before = copy.deepcopy(request)
        extensions = dict(skills=['reference'])
        snapshot = manager.build(request, profile(), extensions=extensions,
                                 context_build=lambda _: dict(task='replacement',
                                     context_extensions=dict(hook='advice')))
        self.assertIs(ContextManager, LayerManager)
        self.assertEqual(snapshot.context['task'], 'original')
        self.assertEqual(snapshot.context['context_extensions'], dict(skills=['reference'], hook='advice'))
        self.assertEqual(request, before)
        self.assertEqual(extensions, dict(skills=['reference']))
        self.assertTrue(any(r['id'] == 'context_extensions.hook' for r in snapshot.sections))
        self.assertNotIn('original', json.dumps(snapshot.metrics()))

    def test_invalid_hook_extension_is_rejected_before_transport(self):
        manager = ContextManager(project_observations=lambda v, **kw: v, summarize_previous=lambda v: v)
        request = dict(messages=[dict(role='system', content='protocol'),
                                 dict(role='user', content='{"task":"inspect"}')])
        with self.assertRaisesRegex(ValueError, 'extensions'):
            manager.build(request, profile(), context_build=lambda _: dict(context_extensions=['bad']))
