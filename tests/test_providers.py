import json
import copy
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ProviderError, compact_observations, recent_observations


class LandscapeObservationTests(unittest.TestCase):
    def terrain(self):
        return [{'name': 'LandscapeStreamingProxy_' + str(index),
                 'class': '/Script/Landscape.LandscapeStreamingProxy',
                 'path': '/Temp/World.World:PersistentLevel.LandscapeStreamingProxy_' + str(index),
                 'location': [index * 100, 0, 10], 'scale': [100, 100, 100],
                 'bounds': {'origin': [index * 100, 0, 10], 'extent': [50, 50, 20]}}
                for index in range(64)]

    def test_large_landscape_page_retains_overall_bounds_and_exact_sample_coordinates(self):
        history = [{'phase': 'research', 'document': {'commands': [
            {'id': 'terrain', 'action': 'level.inspect', 'arguments': {'class': '/Script/Landscape.LandscapeStreamingProxy'}}]},
            'result': {'commands': [{'id': 'terrain', 'success': True, 'data': {'total': 64, 'actors': self.terrain()}}]}}]
        original = copy.deepcopy(history)
        snapshots = recent_observations(history)
        actors = snapshots[0]['result']['data']['actors']
        overview = actors[-1]['landscape_overview']
        self.assertEqual(overview['count'], 64)
        self.assertEqual(overview['bounds_count'], 64)
        self.assertEqual(overview['world_bounds'], {'min': [-50, -50, -10], 'max': [6350, 50, 30]})
        self.assertIn('not surface heights', overview['notice'])
        self.assertEqual(actors[0], original[0]['result']['commands'][0]['data']['actors'][0])
        self.assertEqual(history, original)
        smaller = recent_observations(snapshots, limit=1)[0]['result']['data']['actors']
        self.assertEqual(smaller[-1]['landscape_overview'], overview)
        self.assertEqual(smaller[-1]['omitted_items'], 63)
        self.assertEqual(recent_observations(snapshots), snapshots)

    def test_focused_landscape_query_keeps_full_record(self):
        data = {'actors': [dict(self.terrain()[0], custom_properties={'visible': True})]}
        self.assertEqual(compact_observations(data, limit=1), data)

    def test_partial_terrain_bounds_are_not_presented_as_complete(self):
        records = self.terrain()
        records[-1]['bounds'] = {'origin': [0, 0, 0], 'extent': [-1, 1, 1]}
        result = compact_observations({'actors': records}, limit=1)
        overview = result['actors'][-1]['landscape_overview']
        self.assertEqual((overview['count'], overview['bounds_count']), (64, 63))
        self.assertEqual(overview['world_bounds']['max'], [6250, 50, 30])


class ProviderContractTests(unittest.TestCase):
    def setUp(self):
        OpenAICompatiblePlanner.CAPABILITY_CACHE.clear()
        OpenAICompatiblePlanner.FORMAT_REJECTION_CACHE.clear()

    def test_access_check_unavailable_retries_same_model_request(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
        error = HTTPError('http://fixture', 503, 'Unavailable', {'Retry-After': '3'},
                          BytesIO(b'{"error":"access check unavailable"}'))
        events = []
        planner.trace_callback = events.append
        with patch('unreal_harness.unreal.planner.time.sleep') as wait, \
                patch.object(planner, '_request', side_effect=[error, {'choices': []}]) as request:
            planner._request_safe({'messages': []}, {})
        self.assertEqual(wait.call_count, 3)
        self.assertEqual(request.call_args_list[0], request.call_args_list[1])
        self.assertEqual(planner.metrics['requests'], 2)
        self.assertEqual([e['attempt'] for e in events if e['kind'] == 'model_service_retry'], [1])

    def test_service_retries_are_bounded_by_attempts_and_deadline(self):
        for deadline, expected in ((None, 3), (0, 1)):
            planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
            planner.task_deadline = deadline
            errors = [HTTPError('http://fixture', 503, 'Unavailable', {}, BytesIO(b'busy')) for _ in range(3)]
            with patch('unreal_harness.unreal.planner.time.sleep'), \
                    patch.object(planner, '_request', side_effect=errors) as request:
                with self.assertRaisesRegex(ProviderError, 'HTTP 503'):
                    planner._request_safe({'messages': []}, {})
            self.assertEqual(request.call_count, expected)

    def test_falls_back_to_json_object_when_server_rejects_schema(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="test")
        unsupported = HTTPError(
            "http://localhost/chat/completions", 400, "Bad Request", {},
            BytesIO(b'{"error":"response_format.type must be json_object or text"}'),
        )
        response = {"choices": [{"message": {"content": '{"commands": [{"id":"read","action":"level.inspect","arguments":{}}]}'}}]}
        with patch.object(planner, "_request", side_effect=[unsupported, response]) as request:
            self.assertEqual(planner("inspect", {"capabilities": {"actions": ["level.inspect"]}}), {"commands": [{"id": "read", "action": "level.inspect", "arguments": {}}]})
        self.assertIn("response_format", request.call_args_list[0].args[0])
        retry_format = request.call_args_list[1].args[0]["response_format"]
        self.assertEqual(retry_format["type"], "json_object")
        self.assertEqual(request.call_args_list[0].args[0]["response_format"]["json_schema"]["schema"]["properties"]["commands"]["items"]["anyOf"][0]["properties"]["action"]["enum"], ["level.inspect"])

    def test_short_prompt_uses_typed_task_plan_and_repairs_duplicates(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
        tasks = [{'title': 'Найди центр платформы', 'access': 'read'},
                 {'title': 'Создай ядро над центром платформы', 'access': 'write'}]
        replies = [{'choices': [{'message': {'content': json.dumps({'tasks': titles})}}]}
                   for titles in ([tasks[0], tasks[0]], tasks)]
        with patch.object(planner, '_request', side_effect=replies) as request:
            result = planner.plan_tasks('Добавь ядро', {'read_only': False, 'single_outcome': False})
        self.assertEqual(result, tasks)
        self.assertEqual(request.call_count, 2)
        schema = request.call_args.args[0]['response_format']['json_schema']['schema']
        self.assertEqual(schema['required'], ['tasks'])

    def test_valid_plan_accepts_ordered_dependencies(self):
        OpenAICompatiblePlanner.validate_plan(
            {
                "format_version": "1.0",
                "commands": [
                    {"id": "spawn", "action": "level.spawn_actor", "arguments": {}},
                    {"id": "save", "action": "project.save", "depends_on": ["spawn"], "arguments": {}},
                ],
            },
            ["level.spawn_actor", "project.save"],
        )

    def test_plan_correction_keeps_negotiated_argument_schema(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='test')
        catalog = describe_contract(['level.inspect'])
        del catalog[0]['arguments_schema']['properties']['tag']
        first = {'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {'tag': 'Old'}}]}
        corrected = {'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {'query': 'Old'}}]}
        responses = [{'choices': [{'message': {'content': json.dumps(plan)}}]} for plan in (first, corrected)]
        with patch.object(planner, '_request', side_effect=responses) as request:
            self.assertEqual(planner('Inspect actor', {'action_catalog': catalog}), corrected)
        feedback = json.loads(request.call_args_list[-1].args[0]['messages'][-1]['content'])
        self.assertIn('unknown field tag', feedback['validation_error'])
        self.assertNotIn('tag', feedback['action_schemas'][0]['arguments_schema']['properties'])

    def test_unknown_action_is_rejected(self):
        with self.assertRaisesRegex(ProviderError, "unsupported action"):
            OpenAICompatiblePlanner.validate_plan(
                {"commands": [{"id": "x", "action": "object.call", "arguments": {}}]},
                ["level.inspect"],
            )

    def test_forward_dependency_is_rejected(self):
        with self.assertRaisesRegex(ProviderError, "invalid dependency"):
            OpenAICompatiblePlanner.validate_plan(
                {
                    "commands": [
                        {"id": "save", "action": "project.save", "depends_on": ["spawn"], "arguments": {}},
                        {"id": "spawn", "action": "level.spawn_actor", "arguments": {}},
                    ]
                },
                ["level.spawn_actor", "project.save"],
            )

    def test_command_limit_is_rejected(self):
        with self.assertRaisesRegex(ProviderError, "200"):
            OpenAICompatiblePlanner.validate_plan(
                {"commands": [{"id": str(i), "action": "level.inspect", "arguments": {}} for i in range(201)]},
                ["level.inspect"],
            )

    def test_verification_planner_rejects_mutating_actions(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="test")
        response = {"choices": [{"message": {"content": json.dumps({"commands": [{"id": "save", "action": "project.save", "arguments": {"save_assets": True}}], "assertions": [{"command_id": "save", "path": "$.success", "operator": "equals", "value": True}]})}}]}
        with patch.object(planner, "_request", return_value=response):
            with self.assertRaisesRegex(ProviderError, "Read-only plans"):
                planner.plan_verification("create asset", {"capabilities": {"actions": [
                    {"name": "project.save", "mutates": True}
                ]}})


if __name__ == "__main__":
    unittest.main()
