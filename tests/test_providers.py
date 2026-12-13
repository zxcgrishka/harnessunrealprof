import json
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from unreal_harness.action_contract import describe_contract
from unreal_harness.providers import OpenAICompatiblePlanner, ProviderError


class ProviderContractTests(unittest.TestCase):
    def setUp(self):
        OpenAICompatiblePlanner.CAPABILITY_CACHE.clear()
        OpenAICompatiblePlanner.FORMAT_REJECTION_CACHE.clear()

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
        self.assertEqual(request.call_args_list[0].args[0]["response_format"]["json_schema"]["schema"]["properties"]["commands"]["items"]["oneOf"][0]["properties"]["action"]["enum"], ["level.inspect"])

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
