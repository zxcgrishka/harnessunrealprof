"""Regressions for facts lost between native reads and model requests."""
import copy
import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.planner import recent_observations, compact_observations, OpenAICompatiblePlanner
from unreal_harness.unreal.contracts.action_contract import describe_contract, validate_document
from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.unreal.protocol import criteria_errors
from unreal_harness.diagnostics.observability import summarize_previous_task


def batch(commands, data, phase='research'):
    return {'phase': phase, 'document': {'commands': commands}, 'result': {
        'success': True, 'changed_objects': [], 'commands': [
            {'id': c['id'], 'action': c['action'], 'success': True, 'data': d}
            for c, d in zip(commands, data)]}}


class EvidenceTests(unittest.TestCase):
    def test_long_discovery_retains_distinct_queries_and_replaces_superseded_reads(self):
        history = [batch([{'id': 'probe', 'action': 'object.describe',
                           'arguments': {'object': '/Script/Test.Type' + str(i)}}],
                         [{'properties': [{'name': 'field' + str(i)}]}]) for i in range(20)]
        snapshots = recent_observations(history + history[1:2])
        self.assertEqual(len(snapshots), 20)
        self.assertEqual(snapshots[0]['result']['data']['properties'][0]['name'], 'field0')
        self.assertEqual(snapshots[-1]['arguments']['object'], '/Script/Test.Type1')

    def test_handoff_preserves_user_center_beyond_shortened_task(self):
        previous = {'task_id': 'a' * 32, 'task': 'Создай платформу. ' * 80 +
                    '\nUser clarification: Используй центр основания X=-4000, Y=0, Z=0 сантиметров.'}
        summary = summarize_previous_task(previous)
        self.assertNotIn('X=-4000', summary['task'])
        self.assertEqual(summary['spatial_references'], [
            {'name': 'user_center', 'location': [-4000, 0, 0],
             'source': 'user_clarification', 'verified': False}])
        self.assertEqual(summarize_previous_task(summary), summary)

    def test_handoff_uses_latest_successful_acceptance_by_actor_label(self):
        def acceptance(location, success=True):
            return {'phase': 'acceptance', 'checks': [
                {'success': success, 'operator': 'contains', 'expected': {'label': 'Reactor_Base'},
                 'actual': [{'label': 'Other', 'location': [99, 99, 99]},
                            {'label': 'Reactor_Base', 'location': location}]}]}
        previous = {'history': [acceptance([1, 2, 3]), acceptance([-4000, 0, 25])]}
        summary = summarize_previous_task(previous)
        self.assertEqual(summary['spatial_references'], [
            {'name': 'Reactor_Base', 'location': [-4000, 0, 25], 'source': 'acceptance', 'verified': True}])
        self.assertEqual(summarize_previous_task(summary), summary)
        previous['history'].append(acceptance([9, 8, 7], success=False))
        self.assertNotIn('spatial_references', summarize_previous_task(previous))

    def test_spatial_handoff_stays_bounded_and_rejects_nonfinite_coordinates(self):
        previous = {'task_id': 'a' * 32, 'task': 'Описание ' * 100,
                    'targets': [{'path': '/Game/' + 'x' * 480 + str(i)} for i in range(20)],
                    'spatial_references': [
                        {'name': 'Bad', 'location': [float('nan'), 0, 0], 'source': 'acceptance', 'verified': True},
                        {'name': 'Center', 'location': [-4000, 0, 0], 'source': 'user_clarification', 'verified': False}]}
        summary = summarize_previous_task(previous)
        self.assertEqual([ref['name'] for ref in summary['spatial_references']], ['Center'])
        self.assertLessEqual(len(json.dumps(summary, ensure_ascii=False).encode('utf-8')), 2048)
        self.assertEqual(summarize_previous_task(summary), summary)

    def discovery(self):
        commands = [{'id': 'world', 'action': 'level.inspect', 'arguments': {}},
                    {'id': 'game', 'action': 'asset.search', 'arguments': {'path': '/Game'}},
                    {'id': 'engine', 'action': 'asset.search', 'arguments': {'path': '/Engine/BasicShapes'}}]
        actors = [{'name': 'Actor' + str(i), 'location': [1, 2, 3], 'scale': [1, 1, 1],
                   'bounds': {'origin': [10, 20, 30], 'extent': [50, 50, 50]}} for i in range(138)]
        assets = [{'name': name, 'path': '/Engine/BasicShapes/' + name} for name in ['Cone', 'Cube', 'Cylinder', 'Plane', 'Sphere', 'Other']]
        return batch(commands, [{'actors': actors}, {'assets': []}, {'assets': assets}])

    def test_budget_compaction_preserves_every_tool_result_and_atomic_values(self):
        history = [self.discovery()]
        original = copy.deepcopy(history)
        projected = recent_observations(history, limit=1)
        self.assertEqual([r['action'] for r in projected], ['level.inspect', 'asset.search', 'asset.search'])
        self.assertEqual(len(projected[-1]['result']['data']['assets']), 6)
        actor = projected[0]['result']['data']['actors'][0]
        self.assertEqual(actor['location'], [1, 2, 3])
        self.assertEqual(actor['bounds']['extent'], [50, 50, 50])
        self.assertEqual(history, original)

    def test_repeated_reads_and_help_do_not_evict_other_queries(self):
        history = [self.discovery()]
        for i in range(10):
            history.append(batch([{'id': str(i), 'action': 'level.inspect', 'arguments': {}}], [{'actors': []}], 'action'))
            history.append({'phase': 'tool_help', 'result': {'name': 'level.inspect'}})
        facts = recent_observations(history, limit=1)
        self.assertEqual(len(facts), 3)
        self.assertEqual(next(f for f in facts if f['arguments'].get('path') == '/Engine/BasicShapes')['result']['data']['assets'][4]['name'], 'Sphere')

    def test_reprojection_retains_omission_counts_and_does_not_nest_previews(self):
        first = recent_observations([self.discovery()], limit=4)
        again = recent_observations(first, limit=4)
        self.assertEqual(first, again)
        small = recent_observations(first, limit=1)
        self.assertEqual(small[0]['result']['data']['actors'][-1]['omitted_items'], 137)
        self.assertEqual(len(small[-1]['result']['data']['assets']), 6)

    def test_query_arguments_and_property_arrays_are_not_pages(self):
        data = {'arguments': {'properties': [str(i) for i in range(30)]},
                'properties': {'weights': list(range(40)), 'matrix': [[1, 2, 3], [4, 5, 6], [7, 8, 9]]}}
        self.assertEqual(compact_observations(data, limit=1), data)

    def test_actual_request_under_budget_retains_discovery_sources(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        context = {'action_catalog': describe_contract(), 'phase': 'action', 'criteria': [],
                   'history': [self.discovery()], 'steps_remaining': 4, 'read_only': False}
        seen = []
        def respond(payload, headers):
            seen.append(json.loads(payload['messages'][1]['content']))
            return {'choices': [{'message': {'content': json.dumps({'status': 'finish', 'reason': 'fixture', 'commands': []})}}]}
        with patch.object(planner, '_select_actions', return_value={'level.spawn_actor', 'level.inspect', 'asset.search'}), patch.object(planner, '_request', side_effect=respond):
            planner.next_step('Place an object', context)
        facts = seen[-1]['history']
        self.assertEqual(len(facts), 3)
        self.assertEqual(facts[-1]['result']['data']['assets'][4]['name'], 'Sphere')

    def test_unbound_actor_state_cannot_be_frozen(self):
        criterion = {'id': 'target', 'description': 'target state',
                     'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
                     'path': 'actors.0.location', 'operator': 'equals', 'value': [1, 2, 3]}
        self.assertTrue(criteria_errors([criterion], {'level.inspect'}, 'Move an object'))
        criterion.update(path='actors', operator='contains', value={'location': [1, 2, 3]})
        self.assertTrue(criteria_errors([criterion], {'level.inspect'}, 'Move an object'))
        criterion['value']['label'] = 'Target'
        self.assertEqual(criteria_errors([criterion], {'level.inspect'}, 'Move an object'), [])

    def test_acceptance_read_back_replaces_stale_snapshot_for_repair(self):
        history = [self.discovery()]
        probe = {'id': 'verify', 'action': 'level.inspect', 'arguments': {}}
        response = {'success': True, 'commands': [{'id': 'verify', 'action': 'level.inspect', 'success': True,
                                                 'data': {'actors': [{'label': 'Target', 'location': [9, 8, 7]}]}}]}
        history.append({'phase': 'acceptance', 'probes': [probe], 'results': [response],
                        'checks': [{'id': 'target', 'success': False}]})
        facts = recent_observations(history, limit=1)
        current = next(f for f in facts if f['action'] == 'level.inspect')
        self.assertEqual(current['phase'], 'acceptance')
        self.assertEqual(current['result']['data']['actors'][0]['location'], [9, 8, 7])

    def test_primitive_is_a_typed_operation_with_no_search_dependency(self):
        meta = describe_contract(['level.create_primitive'])[0]
        self.assertEqual(meta['discovery'], ['level.inspect'])
        for shape in ('cube', 'sphere', 'cylinder', 'cone', 'plane'):
            validate_document({'commands': [{'id': 'create', 'action': meta['name'], 'arguments': {'shape': shape, 'actor_label': 'Test'}}]})
        with self.assertRaises(ValueError):
            validate_document({'commands': [{'id': 'create', 'action': meta['name'], 'arguments': {'shape': 'arbitrary/path', 'actor_label': 'Test'}}]})

    def test_asset_inspect_accepts_package_spelling_for_the_primary_object(self):
        package = '/Game/Aurora/Materials/M_DarkTitanium'
        criterion = {'id': 'saved', 'description': 'Saved asset', 'path': '',
                     'command': {'id': 'read', 'action': 'asset.inspect', 'arguments': {'asset': package}},
                     'operator': 'equals', 'value': {'path': package, 'exists_on_disk': True}}
        data = {'path': package + '.M_DarkTitanium', 'exists_on_disk': True, 'package': package}
        response = {'success': True, 'commands': [{'id': 'read', 'success': True, 'data': data}]}
        self.assertTrue(evaluate_criteria([criterion], [response])[0]['success'])
        self.assertTrue(evaluate_criteria([dict(criterion, path='path', value=package)], [response])[0]['success'])
        data['exists_on_disk'] = False
        self.assertFalse(evaluate_criteria([criterion], [response])[0]['success'])
        data.update(path=package + '.DifferentObject', exists_on_disk=True)
        self.assertFalse(evaluate_criteria([criterion], [response])[0]['success'])

    def test_integer_counts_require_exact_equality(self):
        criterion = {'id': 'count', 'description': 'Exact actor count', 'path': 'total',
                     'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
                     'operator': 'equals', 'value': 20000}
        response = {'success': True, 'commands': [{'id': 'read', 'success': True, 'data': {'total': 20001}}]}
        for expected in (20000, 20000.0):
            with self.subTest(expected=expected):
                criterion['value'] = expected
                self.assertFalse(evaluate_criteria([criterion], [response])[0]['success'])
        response['commands'][0]['data']['total'] = 20000
        self.assertTrue(evaluate_criteria([criterion], [response])[0]['success'])


if __name__ == '__main__':
    unittest.main()
