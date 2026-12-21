import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.contracts.catalog import preferred_actions, resolve_selection
from unreal_harness.policy import read_catalog
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, PlanningFailure


def response(names):
    value = {'outcome': 'editor_result', 'spatial': False, 'actions': names}
    return {'choices': [{'message': {'content': json.dumps(value)}}]}


class ToolRoutingTests(unittest.TestCase):
    def test_selection_can_span_the_catalog_without_expanding_execution(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        catalog = describe_contract()
        names = [m['name'] for m in catalog if m['name'] != 'asset.create'][:20]
        self.assertGreater(len(names), 16)
        with patch.object(planner, '_request', return_value=response(names + names)) as request:
            selected = planner._select_actions('Build a scene', catalog, {})
        request.assert_called_once()
        self.assertEqual(selected, set(names))
        self.assertLessEqual(len(resolve_selection(catalog, selected, limit=4)), 4)
        schema = request.call_args.args[0]['response_format']['json_schema']['schema']
        self.assertEqual(schema['properties']['actions']['maxItems'], len(catalog))
        self.assertEqual(set(schema['properties']), set(schema['required']))

    def test_unavailable_selection_gets_bounded_repair_and_no_permissions(self):
        planner = OpenAICompatiblePlanner(model='fixture', max_corrections=1, profile={'probe_schema': False})
        catalog = describe_contract(['level.inspect', 'asset.inspect'])
        invalid = response(['level.inspect', 'level.create_primitive'])
        with patch.object(planner, '_request', side_effect=[invalid, response(['level.inspect'])]) as request:
            self.assertEqual(planner._select_actions('Inspect a scene', catalog, {}), {'level.inspect'})
        self.assertEqual(request.call_count, 2)
        self.assertIn('actions', request.call_args.args[0]['messages'][-1]['content'])
        with patch.object(planner, '_request', return_value=invalid) as request:
            with self.assertRaises(PlanningFailure):
                planner._select_actions('Inspect a scene', catalog, {})
        self.assertEqual(request.call_count, 2)

    def test_native_geometry_precedes_general_tools_for_track_outcome(self):
        task = ('Создай простую замкнутую гоночную трассу, дорожное полотно, '
                'непрерывные ограждения по краям, стартовую и финишную линии.')
        catalog = describe_contract()
        selected = {'backend.operation', 'object.describe', 'asset.duplicate', 'asset.search'}
        result = resolve_selection(catalog, selected, task=task, limit=3)
        self.assertEqual(result[0]['name'], 'level.create_primitive')
        self.assertIn('level.inspect', [m['name'] for m in result])
        self.assertTrue(set(m['name'] for m in result) <= set(m['name'] for m in catalog))

    def test_primitive_does_not_need_discovery_of_source_mesh(self):
        catalog = describe_contract()
        result = resolve_selection(catalog, {'asset.search'}, task='Place eight columns around the platform', limit=2)
        self.assertEqual([m['name'] for m in result], ['level.create_primitive', 'level.inspect'])
        self.assertEqual(preferred_actions(catalog, 'Создай ряд колонн и дорожное полотно'), ['level.create_primitive'])

    def test_unavailable_and_read_only_runtime_cannot_gain_native_write(self):
        task = 'Создай трассу и ограждения'
        catalog = describe_contract(['level.inspect', 'backend.capabilities'])
        self.assertEqual(preferred_actions(catalog, task), [])
        result = resolve_selection(catalog, {'level.inspect'}, task=task)
        self.assertNotIn('level.create_primitive', [m['name'] for m in result])
        catalog = read_catalog(describe_contract())
        self.assertEqual(preferred_actions(catalog, task), [])
        result = resolve_selection(catalog, {'level.inspect'}, task=task, read_only=True)
        self.assertTrue(all(not m['mutates'] for m in result))

    def test_specific_asset_mechanism_and_unrelated_outcomes_stay_intact(self):
        catalog = describe_contract()
        for task in ('Create BP_Track Blueprint with a spline road',
                     'Создай сплайн трассы', 'Create a material for the car',
                     'Inspect the existing road', 'Создай машину игрока'):
            with self.subTest(task=task):
                self.assertNotIn('level.create_primitive', preferred_actions(catalog, task))
        self.assertEqual(preferred_actions(catalog, 'Use level.spawn_actor for the road'), ['level.spawn_actor'])

    def test_priority_is_stable_when_router_only_selects_generic_tools(self):
        catalog = describe_contract()
        for selected in ({'backend.operation'}, {'object.call'}, set()):
            result = resolve_selection(catalog, selected, task='Build a road and guardrails', limit=1)
            self.assertEqual([m['name'] for m in result], ['level.create_primitive'])


if __name__ == '__main__':
    unittest.main()
