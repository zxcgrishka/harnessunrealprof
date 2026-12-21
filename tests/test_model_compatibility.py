import copy
import json
import unittest
import re
from pathlib import Path
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

from unreal_harness.unreal.contracts.action_contract import describe_contract, validate_document
from unreal_harness.verification.acceptance import validate_criteria
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ProviderError, assign_missing_command_ids, command_schema, compact_observations, wire_schema, recent_observations


def response(step):
    return {"choices": [{"message": {"content": json.dumps(step)}}]}


class ModelCompatibilityTests(unittest.TestCase):
    def test_coordinate_handoff_is_a_host_responsibility_in_criteria(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False})
        catalog = describe_contract(['level.inspect', 'level.create_primitive'])
        decision = {'status': 'ready', 'goal': 'platform', 'criteria': [{
            'id': 'base', 'description': 'Verify center', 'command': {
                'id': 'read', 'action': 'level.inspect', 'arguments': {'actor_label': 'Base'}},
            'path': 'actors', 'operator': 'contains', 'value': {'label': 'Base', 'location': [-4000, 0, 25]}}]}
        with patch.object(planner, '_request', return_value=response(decision)) as request:
            planner.prepare_task('Создай платформу и запомни координаты центра для дальнейшего строительства.',
                                 {'action_catalog': catalog, 'history': []})
        self.assertIn('Remembering coordinates', request.call_args.args[0]['messages'][0]['content'])

    def test_material_criteria_use_the_same_catalog_as_the_model(self):
        from unreal_harness.unreal.contracts import action_contract
        catalog = describe_contract(['level.inspect', 'level.create_primitive', 'level.raycast'])
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False, 'max_corrections': 0})
        stale = copy.deepcopy(action_contract.ACTION_METADATA['level.inspect'])
        fields = stale['result_schema']['properties']['actors']['items']['properties']
        del fields['material'], fields['materials']
        path = '/Game/Aurora/M_Steel.M_Steel'
        for key, value in [('material', path), ('materials', [path])]:
            decision = {'status': 'ready', 'goal': 'platform', 'criteria': [{
                'id': 'base', 'description': 'Verify platform', 'command': {
                    'id': 'read', 'action': 'level.inspect', 'arguments': {'query': 'Aurora_Reactor'}},
                'path': 'actors', 'operator': 'contains', 'value': {'label': 'Aurora_Reactor_Base', key: value}}]}
            with patch.dict(action_contract.ACTION_METADATA, {'level.inspect': stale}), patch.object(
                    planner, '_request', return_value=response(decision)) as request:
                output = planner.prepare_task('Присвой объектам префикс Aurora_Reactor и материал M_Steel',
                                              {'action_catalog': catalog, 'history': []})
                self.assertEqual(output, decision)
                sent = json.loads(request.call_args.args[0]['messages'][1]['content'])
                self.assertIn('level.raycast', sent['inspection_tools'])

    def test_recovery_repair_asks_for_complete_strategy(self):
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False})
        fixed = {'strategy': 'replan', 'reason': 'Inspect the material slot', 'approach': 'Use level.inspect'}
        with patch.object(planner, '_request', side_effect=[response({'status': 'replan'}), response(fixed)]) as request:
            result = planner.recover_step('Inspect level', {'action_catalog': describe_contract(['level.inspect'])},
                                          {'category': 'schema_validation'})
        self.assertEqual(result, fixed)
        repair = request.call_args.args[0]['messages'][-1]['content']
        self.assertIn('strategy, reason', repair)
        self.assertNotIn('act needs', repair)

    def setUp(self):
        OpenAICompatiblePlanner.CAPABILITY_CACHE.clear()
        OpenAICompatiblePlanner.FORMAT_REJECTION_CACHE.clear()

    def test_whole_level_criteria_cannot_silently_restrict_to_editor_selection(self):
        bad = {'status': 'ready', 'goal': 'Find PlayerStart', 'criteria': [
            {'id': 'actor', 'description': 'Actor exists', 'command': {'id': 'read', 'action': 'level.inspect',
             'arguments': {'selected_only': True}}, 'path': 'actors', 'operator': 'contains', 'value': {'label': 'PlayerStart'}}]}
        good = copy.deepcopy(bad)
        good['criteria'][0]['command']['arguments']['selected_only'] = False
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture')
        with patch.object(planner, '_request', side_effect=[response(bad), response(good)]) as request:
            self.assertEqual(planner.prepare_task('Найди PlayerStart во всём уровне', {'action_catalog': describe_contract(['level.inspect']), 'history': []}), good)
        payload = request.call_args.args[0]
        schema = payload['response_format']['json_schema']['schema']
        commands = schema['$defs']['probe_command']['anyOf']
        self.assertEqual(commands[0]['properties']['arguments']['properties']['selected_only']['const'], False)
        repair = json.loads(payload['messages'][-1]['content'])
        self.assertIn('narrows the task', repair['issues'][0]['error'])
        with patch.object(planner, '_request', return_value=response(bad)):
            self.assertEqual(planner.prepare_task('Проверь выделенные акторы', {'action_catalog': describe_contract(['level.inspect']), 'history': []}), bad)

    def test_unrequested_selection_filter_is_rejected_in_action_steps_too(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture', max_corrections=0)
        step = {'status': 'act', 'reason': 'inspect', 'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {'selected_only': True}}]}
        with patch.object(planner, '_request', return_value=response(step)), self.assertRaisesRegex(ProviderError, 'selected_only'):
            planner.next_step('Inspect the level', self.context())
        with patch.object(planner, '_request', return_value=response(step)):
            self.assertEqual(planner.next_step('Inspect selected actors', self.context()), step)

    def test_recorded_gemma_criteria_failure_gets_focused_repair_and_constrained_paths(self):
        bad = json.loads((Path(__file__).parent / 'fixtures/gemma-invalid-racing-criteria.json').read_text(encoding='utf-8'))
        good = {'status': 'ready', 'goal': 'Inspect requested actor', 'criteria': [
            {'id': 'actor', 'description': 'Actor exists', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
             'path': 'actors', 'operator': 'contains', 'value': {'label': 'RaceCar'}}]}
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture')
        events = []
        planner.trace_callback = events.append
        context = {'action_catalog': describe_contract(['level.inspect']), 'history': [], 'read_only': False}
        with patch.object(planner, '_request', side_effect=[response(bad), response(good)]) as request:
            result = planner.prepare_task('сделай гонки (упрощённую версию)', context)
        self.assertEqual(result, good)
        retry = request.call_args.args[0]
        self.assertEqual(retry['response_format']['type'], 'json_schema')
        criterion_schema = retry['response_format']['json_schema']['schema']['properties']['criteria']['items']['anyOf'][0]
        path_pattern = criterion_schema['properties']['path']['pattern']
        self.assertIsNone(re.fullmatch(path_pattern, 'actors[*].label'))
        self.assertIsNotNone(re.fullmatch(path_pattern, 'actors.0.label'))
        self.assertIn('id', criterion_schema['required'])
        self.assertIn('command', criterion_schema['required'])
        messages = retry['messages']
        self.assertEqual(sum(m['role'] == 'assistant' for m in messages), 1)
        repair = json.loads(messages[-1]['content'])
        self.assertEqual({i['id'] for i in repair['issues']}, {'check_actors', 'check_movement_components'})
        self.assertEqual(repair['valid_forms'][0], {'path': 'actors', 'operator': 'contains', 'value': {'label': 'ExactLabel'}})
        self.assertTrue(any(e['kind'] == 'model_validation_error' for e in events))

    def test_numeric_wrappers_and_nested_contains_are_reported_together_without_weakening(self):
        bad = {'status': 'ready', 'goal': 'inspect', 'criteria': [
            {'id': 'numeric', 'description': 'count', 'command': {'id': 'count', 'action': 'level.inspect', 'arguments': {}},
             'path': 'total', 'operator': 'gte', 'value': {'type': 'integer', 'value': '1'}},
            {'id': 'actor', 'description': 'actor', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
             'path': 'actors', 'operator': 'contains', 'value': {'contains': ['Car']}}]}
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture', max_corrections=0)
        with patch.object(planner, '_request', return_value=response(bad)), self.assertRaisesRegex(ProviderError, 'numeric.*Numeric comparison.*actor.*ONE list item'):
            planner.prepare_task('inspect', {'action_catalog': describe_contract(['level.inspect']), 'history': []})
        self.assertEqual(bad['criteria'][0]['value'], {'type': 'integer', 'value': '1'})

    def test_typed_numeric_literal_preserves_exact_comparison_threshold(self):
        preparation = {'status': 'ready', 'goal': 'count', 'criteria': [
            {'id': 'count', 'description': 'count', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
             'path': 'total', 'operator': 'gte', 'value': {'type': 'integer', 'value': 17}}]}
        original = copy.deepcopy(preparation)
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture', max_corrections=0)
        with patch.object(planner, '_request', return_value=response(preparation)) as request:
            result = planner.prepare_task('count actors', {'action_catalog': describe_contract(['level.inspect']), 'history': []})
        self.assertEqual(result['criteria'][0]['value'], 17)
        self.assertEqual(result['criteria'][0]['operator'], 'gte')
        self.assertEqual(preparation, original)
        self.assertEqual(request.call_count, 1)

    def test_empty_action_only_requests_host_verification_after_fixed_criteria(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture', max_corrections=0)
        step = {'status': 'act', 'reason': 'I will finish the task', 'commands': []}
        context = self.context()
        context['phase'] = 'action'
        context['criteria'] = [{'id': 'fixed'}]
        with patch.object(planner, '_request', return_value=response(step)):
            self.assertEqual(planner.next_step('inspect', context)['status'], 'finish')
        context['phase'] = 'research'
        with patch.object(planner, '_request', return_value=response(step)), self.assertRaisesRegex(ProviderError, 'empty'):
            planner.next_step('inspect', context)
        context['phase'], context['criteria'] = 'action', []
        with patch.object(planner, '_request', return_value=response(step)), self.assertRaisesRegex(ProviderError, 'empty'):
            planner.next_step('inspect', context)

    def test_repeated_recorded_bad_criteria_never_get_accepted_as_success(self):
        bad = json.loads((Path(__file__).parent / 'fixtures/gemma-invalid-racing-criteria.json').read_text(encoding='utf-8'))
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture')
        with patch.object(planner, '_request', return_value=response(bad)) as request, self.assertRaises(ProviderError):
            planner.prepare_task('сделай гонки', {'action_catalog': describe_contract(['level.inspect']), 'history': []})
        self.assertEqual(request.call_count, 3)

    def test_resume_truncation_retries_smaller_context_without_appending_partial_json(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture")
        context = self.context()
        context['history'] = [{'phase': 'old'}, {'phase': 'latest', 'result': {'actors': [{'label': str(i)} for i in range(138)]}}]
        context['criteria'] = [{'fixed': 'unchanged'}]
        original = copy.deepcopy(context)
        partial = {'choices': [{'message': {'content': '{"status":"act","reason":"cut'}, 'finish_reason': 'length'}],
                   'usage': {'prompt_tokens': 4056, 'completion_tokens': 40, 'total_tokens': 4096}}
        good = {'status': 'act', 'reason': 'inspect', 'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {}}]}
        with patch.object(planner, '_request', side_effect=[partial, response(good)]) as request:
            result = planner.next_step('original goal', context)
        messages = request.call_args.args[0]['messages']
        self.assertEqual(len(messages), 2)
        compacted = json.loads(messages[1]['content'])
        self.assertEqual(compacted['task'], 'original goal')
        self.assertEqual(compacted['criteria'], context['criteria'])
        self.assertLess(len(messages[1]['content']), len(request.call_args_list[0].args[0]['messages'][1]['content']))
        self.assertEqual(context, original)
        self.assertEqual(result, good)

    def test_persistent_truncation_has_specific_limit_error(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture', max_corrections=0)
        partial = {'choices': [{'message': {'content': '{'}, 'finish_reason': 'length'}], 'usage': {'total_tokens': 4096}}
        with patch.object(planner, '_request', return_value=partial), self.assertRaisesRegex(ProviderError, 'truncated.*4096'):
            planner.next_step('inspect', self.context())

    def test_compaction_keeps_latest_observations(self):
        history = [{'step': index} for index in range(12)]
        compacted = recent_observations(history)
        self.assertEqual([item['step'] for item in compacted if 'step' in item], [8, 9, 10, 11])
        self.assertEqual(compacted[0]['omitted_history_entries'], 8)

    def test_wire_regex_compatibility_preserves_original_host_schema(self):
        source = {"properties": {"class": {"pattern": "^/"}, "path": {"pattern": "^/Game(?:/|$)"}}}
        converted = wire_schema(source)
        self.assertEqual(source["properties"]["class"]["pattern"], "^/")
        self.assertEqual(converted["properties"]["class"]["pattern"], "^/.*$")
        self.assertNotIn("pattern", converted["properties"]["path"])

    def test_corrections_do_not_accumulate_large_invalid_responses(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture", max_corrections=2)
        bad = {"status": "act", "reason": "x" * 4000, "commands": [{"id": "bad", "action": "level.inspect", "arguments": {"fake": True}}]}
        good = {"status": "act", "reason": "inspect", "commands": [{"id": "read", "action": "level.inspect", "arguments": {}}]}
        with patch.object(planner, "_request", side_effect=[response(bad), response(bad), response(good)]) as request:
            planner.next_step("inspect", self.context())
        last_messages = request.call_args.args[0]["messages"]
        self.assertEqual(len(last_messages), 4)
        self.assertEqual([json.loads(m['content']) for m in last_messages if m['role'] == 'assistant'], [bad])
        self.assertIn('validation_error', json.loads(last_messages[-1]['content']))

    def test_large_observations_are_bounded_without_modifying_original_or_hiding_omissions(self):
        data = {"actors": [{"label": str(index)} for index in range(138)]}
        original = copy.deepcopy(data)
        result = compact_observations(data)
        self.assertEqual(data, original)
        self.assertEqual(result["actors"][-1]["omitted_items"], 134)
        self.assertTrue(result["actors"][-1]["truncated"])

    def test_unsupported_jsonpath_is_rejected_before_criteria_are_frozen(self):
        criterion = {"id": "actor", "description": "Actor exists", "command": {"id": "read", "action": "level.inspect", "arguments": {}},
                     "path": 'actors[?(@.class == "Vehicle")].name', "operator": "exists"}
        with self.assertRaisesRegex(ValueError, "JSONPath"):
            validate_criteria([criterion], {"level.inspect"})
        criterion["path"] = "actors.0.label"
        validate_criteria([criterion], {"level.inspect"})

    def test_mutation_only_routing_keeps_acceptance_probes_and_never_sends_empty_enum(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture")
        catalog = describe_contract()
        preparation = {"status": "ready", "goal": "create folder", "criteria": [
            {"id": "exists", "description": "Folder exists", "command": {"id": "read", "action": "content.list",
             "arguments": {"path": "/Game/Target"}}, "path": "directory_exists", "operator": "equals", "value": True}]}
        with patch.object(planner, "_select_actions", return_value={"content.create_folder"}), patch.object(planner, "_request", return_value=response(preparation)) as request:
            result = planner.prepare_task("create folder", {"action_catalog": catalog, "history": []})
        self.assertEqual(result, preparation)
        # Exercise the actual JSON-schema branch, as used by Gemma's server.
        planner._preferred_response_format = "json_schema"
        with patch.object(planner, "_select_actions", return_value={"content.create_folder"}), patch.object(planner, "_request", return_value=response(preparation)) as request:
            planner.prepare_task("create folder", {"action_catalog": catalog, "history": []})
        payload = request.call_args.args[0]
        schema = payload["response_format"]["json_schema"]["schema"]
        variants = schema['$defs']['probe_command']['anyOf']
        names = [name for variant in variants for name in variant["properties"]["action"]["enum"]]
        self.assertIn("content.list", names)
        self.assertNotIn("content.create_folder", names)
        catalog = json.loads(payload["messages"][1]["content"])["catalog"]
        self.assertIn("content.list", [meta["name"] for meta in catalog])

    def test_no_probes_returns_unsupported_without_calling_the_model(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture")
        with patch.object(planner, "_request") as request:
            result = planner.prepare_task("create folder", {"action_catalog": describe_contract(["content.create_folder"]), "history": []})
        self.assertEqual(result["status"], "unsupported")
        request.assert_not_called()
        with self.assertRaises(ProviderError):
            command_schema([])

    def context(self):
        return {"phase": "research", "action_catalog": describe_contract(["level.inspect"]),
                "criteria": [], "history": [], "steps_remaining": 8, "read_only": False}

    def test_racing_research_retries_generic_400_and_validates_the_reply(self):
        body = b'{"error":{"message":"The request could not be processed. Please check the request parameters.","type":"invalid_request_error","code":"invalid_request"}}'
        planner = OpenAICompatiblePlanner(model="racing-fallback", profile={"probe_schema": False})
        step = {"status": "act", "reason": "Inspect the level", "commands": [
            {"id": "level", "action": "level.inspect", "arguments": {}}]}
        invalid = copy.deepcopy(step)
        invalid["commands"][0]["action"] = "unknown.action"
        rejected = HTTPError("http://fixture", 400, "Bad Request", {}, BytesIO(body))
        with patch.object(planner, "_request", side_effect=[
                rejected, response(invalid), response(step), response({})]) as request:
            result = planner.next_step("Создай гонки", self.context())
            planner._request_safe({"messages": []}, {}, output_schema={"type": "object", "properties": {}})
        sent = [call.args[0] for call in request.call_args_list]
        self.assertEqual([p["response_format"]["type"] for p in sent],
                         ["json_schema", "json_object", "json_object", "json_schema"])
        self.assertEqual(sent[0]["messages"][1:], sent[1]["messages"][1:])
        self.assertIn("Required output JSON Schema", sent[1]["messages"][0]["content"])
        self.assertEqual(result["commands"], step["commands"])
        self.assertEqual(planner.metrics["fallbacks"], 1)

    def test_generic_bad_request_on_both_formats_does_not_disable_schema(self):
        body = b'{"error":{"message":"Please check the request parameters.","type":"invalid_request_error","code":"invalid_request"}}'
        planner = OpenAICompatiblePlanner(model="racing-error", profile={"probe_schema": False})
        errors = [HTTPError("http://fixture", 400, "Bad Request", {}, BytesIO(body)) for _ in range(2)]
        with patch.object(planner, "_request", side_effect=errors) as request:
            with self.assertRaisesRegex(ProviderError, "HTTP 400"):
                planner.next_step("Создай гонки", self.context())
        self.assertEqual(request.call_count, 2)
        self.assertFalse(planner._format_rejections)

    def test_recorded_gemma_missing_id_is_repaired_and_format_rejection_is_remembered(self):
        step = {"status": "act", "reason": "Inspect the current level before creating a simplified racing game.",
                "commands": [{"action": "level.inspect", "arguments": {"query": ""}}]}
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture")
        events = []
        planner.trace_callback = events.append
        rejected = HTTPError("http://fixture", 400, "Bad Request", {}, BytesIO(b'{"error":"response_format.type must be json_object or text"}'))
        with patch.object(planner, "_request", side_effect=[rejected, response(step), response(step)]) as request:
            first = planner.next_step("сделай гонки", self.context())
            second = planner.next_step("сделай гонки", self.context())
        self.assertEqual(first["commands"][0]["id"], "command_1")
        validate_document({"commands": first["commands"]})
        self.assertEqual(second, first)
        schema = request.call_args_list[0].args[0]["response_format"]["json_schema"]["schema"]
        act_schema = next(v for v in schema['anyOf'] if v['properties']['status']['const'] == 'act')
        self.assertEqual(act_schema["properties"]["commands"]["items"]["anyOf"][0]["required"], ["id", "action", "arguments"])
        self.assertEqual(request.call_args_list[2].args[0]["response_format"]["type"], "json_object")
        self.assertEqual(len([e for e in events if e["kind"] == "model_normalization"]), 2)

    def test_missing_ids_do_not_bind_unresolved_references_or_dependencies(self):
        commands = [{"action": "content.list", "arguments": {"path": {"$ref": "command_1.data.path"}}},
                    {"id": "named", "action": "content.list", "depends_on": ["command_2"], "arguments": {}}]
        assign_missing_command_ids(commands)
        self.assertEqual(commands[0]["id"], "command_1_")
        with self.assertRaises(ValueError):
            validate_document({"commands": commands})

    def test_duplicate_or_typed_ids_and_invalid_arguments_remain_rejected(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model="fixture", max_corrections=0)
        cases = [[{"id": "same", "action": "level.inspect", "arguments": {}}] * 2,
                 [{"id": 1, "action": "level.inspect", "arguments": {}}],
                 [{"action": "level.inspect", "arguments": {"made_up": True}}]]
        for commands in cases:
            with self.subTest(commands=commands), patch.object(planner, "_request", return_value=response(
                    {"status": "act", "reason": "inspect", "commands": copy.deepcopy(commands)})), self.assertRaises(ProviderError):
                planner.next_step("inspect", self.context())

    def test_valid_explicit_ids_are_preserved_and_generated_ids_do_not_collide(self):
        commands = [{"id": "command_2", "action": "level.inspect", "arguments": {}},
                    {"action": "level.inspect", "arguments": {}}]
        assign_missing_command_ids(commands)
        self.assertEqual([command["id"] for command in commands], ["command_2", "command_2_"])
