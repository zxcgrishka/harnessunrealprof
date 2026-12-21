import copy
import json
import sys
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from unreal_harness.unreal.contracts.action_contract import describe_contract, is_mutating, validate_document
from unreal_harness.execution.single_pass import AgentRun
from unreal_harness.unreal.recipes import Recipe, coverage_errors
from unreal_harness.session.interactive import load_settings, save_settings
from unreal_harness.providers.profile import profile
from unreal_harness.providers.response import final_object, ResponseError
from unreal_harness.diagnostics.observability import project_observation, redact
from unreal_harness.policy import authorize, read_catalog, infer_read_only
from unreal_harness.unreal.protocol import step_schema, validate_step
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ProviderError, command_schema, wire_schema, model_info, preparation_schemas
from unreal_harness.session.agent import TaskAgent
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA, command


def response(value, finish='stop'):
    return {'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': finish}]}


class ModernizationTests(unittest.TestCase):
    def setUp(self):
        OpenAICompatiblePlanner.CAPABILITY_CACHE.clear()
        OpenAICompatiblePlanner.FORMAT_REJECTION_CACHE.clear()

    def planner(self, **values):
        return OpenAICompatiblePlanner(model='simulation', profile=dict({'probe_schema': False}, **values))

    def test_wire_empty_array_avoids_negative_repeat_without_changing_host_schema(self):
        source = step_schema(command_schema({'content.list'}, describe_contract(['content.list'])))
        converted = wire_schema(source)
        for branch in source['oneOf']:
            if branch['properties']['status']['const'] != 'act':
                self.assertEqual(branch['properties']['commands']['maxItems'], 0)
        for branch in converted['oneOf']:
            commands = branch['properties']['commands']
            if 'maxItems' in commands:
                self.assertGreaterEqual(commands['maxItems'] - 1, 0)
            else:
                self.assertEqual(commands['const'], [])
                self.assertNotIn('items', commands)
        invalid = {'status': 'finish', 'reason': 'done', 'commands': [command('content.list')]}
        with self.assertRaises(ValueError):
            validate_step(invalid, source, task='read', phase='action', available={'content.list'})

    def test_reasoning_prefill_and_fences_preserve_only_explicit_final_channel(self):
        expected = {'status': 'help', 'reason': 'schema', 'commands': [], 'help_query': 'workflow'}
        for text in ('thinking with example {"danger":true}\n</think>\n```json\n' + json.dumps(expected) + '\n```',
                     '<think>example {"danger":true}</think>' + json.dumps(expected), json.dumps(expected)):
            self.assertEqual(final_object({'choices': [{'message': {'content': text}, 'finish_reason': 'stop'}]}), expected)
        for text in ('', '{} {}', '{"a":', '<think>{"example":true}', '</think>{}</think>{}'):
            with self.subTest(text=text), self.assertRaises(ResponseError):
                final_object({'choices': [{'message': {'content': text}}]})
        literal = {'reason': 'A literal </think> inside JSON is data'}
        for content in (json.dumps(literal), '```json\n' + json.dumps(literal) + '\n```'):
            self.assertEqual(final_object({'choices': [{'message': {'content': content}}]}), literal)

    def test_envelope_errors_never_become_executable_json(self):
        cases = [({}, 'response_shape'), ({'error': 'failed'}, 'http_api'),
                 (response({'commands': []}, 'length'), 'output_length'),
                 (response({'commands': []}, 'content_filter'), 'refusal'),
                 (response({'commands': []}, 'tool_calls'), 'finish_reason'),
                 (response({'commands': []}, 'unexpected'), 'finish_reason')]
        for body, category in cases:
            with self.subTest(body=body), self.assertRaises(ResponseError) as caught:
                final_object(body)
            self.assertEqual(caught.exception.category, category)
        for field in ('refusal', 'tool_calls'):
            body = response({'commands': []})
            body['choices'][0]['message'][field] = 'refused' if field == 'refusal' else [{'function': 'mutation'}]
            with self.assertRaises(ResponseError):
                final_object(body)
        body = response({})
        body['choices'][0]['message']['content'] = [{'type': 'refusal', 'refusal': 'no'}, {'type': 'text', 'text': '{}'}]
        with self.assertRaises(ResponseError) as caught:
            final_object(body)
        self.assertEqual(caught.exception.category, 'refusal')

    def test_model_refusal_is_not_repaired_into_a_command(self):
        planner = self.planner(fast_path=False)
        body = response({'commands': [CREATE['commands'][0]]})
        body['choices'][0]['message']['refusal'] = 'no'
        with patch.object(planner, '_request', return_value=body) as request, self.assertRaises(ProviderError):
            planner('create', {'capabilities': {'actions': ['content.create_folder']}})
        self.assertEqual(request.call_count, 1)

    def test_grammar_rejection_is_cached_per_schema_and_not_retried_identically(self):
        planner = self.planner()
        error = HTTPError('http://local', 400, 'grammar', {}, BytesIO(b'failed to parse grammar {0,-1}'))
        output = response({'ok': True})
        with patch.object(planner, '_request', side_effect=[error, output, output]) as request:
            for _ in range(2):
                planner._request_safe({'messages': []}, {}, output_schema={'type': 'object'})
        formats = [c.args[0]['response_format']['type'] for c in request.call_args_list]
        self.assertEqual(formats, ['json_schema', 'json_object', 'json_object'])

    def test_text_fallback_requires_explicit_permission(self):
        planner = self.planner()
        def rejected(*args):
            raise HTTPError('http://local', 400, 'unsupported', {}, BytesIO(b'response_format unsupported'))
        with patch.object(planner, '_request', side_effect=rejected) as request, self.assertRaisesRegex(ProviderError, 'explicit allow_text'):
            planner._request_safe({'messages': []}, {})
        self.assertEqual(request.call_count, 2)
        planner = self.planner(response_format='text', allow_text=True)
        with patch.object(planner, '_request', return_value=response({})) as request:
            planner._request_safe({'messages': []}, {})
        self.assertNotIn('response_format', request.call_args.args[0])

    def test_projected_unions_are_not_blacklisted_by_oneof_rejection(self):
        planner = OpenAICompatiblePlanner(model='provider-no-oneof', profile={'probe_schema': False})
        rejected = HTTPError('http://fixture', 400, 'invalid', {},
                             BytesIO(b"Invalid schema: 'oneOf' is not permitted"))
        schema = {'oneOf': [{'type': 'object', 'required': ['a']}, {'type': 'object', 'required': ['b']}]}
        second = {'type': 'object', 'properties': {'field': {'oneOf': [{'type': 'string'}, {'type': 'integer'}]}}}
        with patch.object(planner, '_request', side_effect=[rejected, response({}), response({}), response({})]) as request:
            for output in (schema, second, {'type': 'object', 'properties': {}}):
                planner._request_safe({'messages': []}, {}, output_schema=output)
        self.assertEqual([call.args[0]['response_format']['type'] for call in request.call_args_list],
                         ['json_schema', 'json_object', 'json_schema', 'json_schema'])

    def test_probe_retains_redacted_schema_rejection_after_fallback(self):
        planner = OpenAICompatiblePlanner(model='reject-schema', api_key='test-secret')
        error = HTTPError('http://fixture', 400, 'invalid', {}, BytesIO(b'Invalid schema: missing type test-secret'))
        with patch.object(planner, '_request', side_effect=[error, response({'probe': 'unconstrained'})]):
            result = planner.probe_capabilities(refresh=True)
        self.assertFalse(result['schema_constraint_probe'])
        self.assertIn('HTTP 400', result['probe_error'])
        self.assertNotIn('test-secret', result['probe_error'])

    def test_schema_probe_checks_behavior_and_cache_is_model_scoped(self):
        OpenAICompatiblePlanner.CAPABILITY_CACHE.clear()
        planner = OpenAICompatiblePlanner(model='probe-model')
        def obey_schema(payload, headers):
            self.assertEqual(payload['response_format']['json_schema']['schema']['properties']['probe']['type'], 'string')
            return response({'probe': payload['response_format']['json_schema']['schema']['properties']['probe']['const']})
        with patch.object(planner, '_request', side_effect=obey_schema) as request:
            self.assertTrue(planner.probe_capabilities()['schema_constraint_probe'])
            self.assertTrue(planner.probe_capabilities()['schema_constraint_probe'])
            self.assertEqual(request.call_count, 1)
        ignored = OpenAICompatiblePlanner(model='ignores-schema')
        with patch.object(ignored, '_request', return_value=response({'probe': 'unconstrained'})):
            self.assertFalse(ignored.probe_capabilities()['schema_constraint_probe'])
        with patch.object(ignored, '_request', return_value=response({})) as request:
            ignored._request_safe({'messages': []}, {})
        self.assertEqual(request.call_args.args[0]['response_format']['type'], 'json_object')

    def test_strict_selected_tool_schema_contains_actual_nested_arguments(self):
        metadata = describe_contract(['blueprint.edit', 'material.create'])
        schema = command_schema({m['name'] for m in metadata}, metadata)
        edit = next(v for v in schema['oneOf'] if v['properties']['action']['enum'] == ['blueprint.edit'])
        self.assertEqual(edit['properties']['arguments'], metadata[0]['arguments_schema'])
        self.assertIn('operations', edit['properties']['arguments']['required'])
        self.assertFalse(edit['properties']['arguments']['additionalProperties'])

    def test_numeric_comparisons_are_numbers_in_generation_schema_and_full_client_validation_remains(self):
        wire, client = preparation_schemas(describe_contract(['level.inspect']))
        generated = wire['$defs']['probe_command']['oneOf'][0]['properties']
        canonical = client['properties']['criteria']['items']['properties']['command']['oneOf'][0]['properties']
        self.assertEqual(set(generated), {'id', 'action', 'arguments'})
        expected_arguments = copy.deepcopy(canonical['arguments'])
        expected_arguments['properties'].pop('conflict_mode', None)
        self.assertEqual(generated['arguments'], expected_arguments)
        self.assertIn('conflict_mode', canonical['arguments']['properties'])
        self.assertIn('condition', canonical)
        for variant in wire['properties']['criteria']['items']['oneOf']:
            if 'compare_to' in variant['required']:
                self.assertNotIn('value', variant['properties'])
                self.assertIn('gte', variant['properties']['operator']['enum'])
            elif variant['properties']['operator']['const'] in {'gte', 'lte'}:
                self.assertEqual(variant['properties']['value'], {'type': 'number'})
                self.assertIn('value', variant['required'])
            self.assertEqual(variant['properties']['command']['$ref'], '#/$defs/probe_command')

    def test_all_canonical_tools_have_semantics_and_valid_examples(self):
        catalog = describe_contract()
        from scripts.validate_install import action_handlers_from_python
        executor = Path(__file__).resolve().parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'
        self.assertCountEqual([m['name'] for m in catalog], action_handlers_from_python(executor))
        self.assertFalse(next(m for m in catalog if m['name'] == 'graph.search_functions')['mutates'])
        self.assertFalse(next(m for m in catalog if m['name'] == 'level.raycast')['mutates'])
        for meta in catalog:
            self.assertTrue(meta['description'])
            self.assertTrue({'purpose', 'required_arguments', 'access', 'prerequisites', 'limits', 'result', 'side_effects'} <= set(meta['usage']))
            validate_document({'commands': [meta['example']]})

    def test_dynamic_backend_permission_fields_block_both_agents(self):
        dynamic = command('backend.operation', {'backend': 'native', 'operation': {'$ref': 'first.data.operation'}})
        self.assertTrue(is_mutating(dynamic))
        for operation in ('inspect', 'validate', 'diagnostics'):
            self.assertFalse(is_mutating(command('backend.operation', {'backend': 'native', 'operation': operation})))
        document = {'commands': [command('backend.capabilities', ident='first'), dynamic]}
        for readonly in (False, True):
            with self.assertRaisesRegex(ValueError, 'literal strings'):
                authorize(document, read_only=readonly)
        world = World()
        plan = AgentRun(world, lambda task, context: document).run('read', read_only=True)
        self.assertFalse(plan['success'])
        self.assertEqual(len(world.documents), 1)
        world = World()
        plan = TaskAgent(world, Planner([{'status': 'act', 'commands': document['commands']}])).run('read', read_only=True)
        self.assertFalse(plan['success'])
        self.assertEqual(len(world.documents), 1)

    def test_read_backend_catalog_retains_safe_operations_without_write_escape(self):
        catalog = read_catalog(describe_contract(['backend.operation']))
        self.assertEqual(len(catalog), 1)
        self.assertFalse(catalog[0]['mutates'])
        self.assertNotIn('mutate', catalog[0]['arguments_schema']['properties']['operation']['enum'])
        readonly = {'commands': [command('backend.operation', {'backend': 'native', 'operation': 'inspect', 'payload': {}})]}
        self.assertEqual(authorize(readonly, {'backend.operation'}, read_only=True), readonly)
        readonly['commands'][0]['arguments']['operation'] = 'mutate'
        with self.assertRaisesRegex(ValueError, 'read-only'):
            authorize(readonly, {'backend.operation'}, read_only=True)

    def test_reconciliation_and_step_limits_share_authorization(self):
        with self.assertRaisesRegex(ValueError, 'read-only'):
            authorize({'commands': CREATE['commands']}, reconcile=True)
        with self.assertRaisesRegex(ValueError, 'mutation budget'):
            authorize({'commands': [command('content.create_folder', {'path': '/Game/A'}, ident='A'), command('content.create_folder', {'path': '/Game/B'}, ident='B')]}, max_mutations=1)

    def test_plain_read_request_automatically_blocks_accidental_mutations(self):
        self.assertTrue(infer_read_only('Прочитай свойства объекта'))
        self.assertFalse(infer_read_only('Прочитай материал и создай копию'))
        self.assertTrue(infer_read_only('Диагностика, только чтение, ничего не меняй'))
        world = World()
        report = TaskAgent(world, Planner([RESEARCH, CREATE, FINISH])).run('Read folder /Game/Target')
        self.assertFalse(report['success'])
        self.assertFalse(report['changed_objects'])

    def test_two_named_objects_cannot_be_accepted_with_one_check(self):
        task = 'Create two objects Sphere_A and Sphere_B'
        criteria = copy.deepcopy(CRITERIA)
        criteria[0]['description'] = 'Sphere_A exists'
        self.assertTrue(coverage_errors(task, criteria))
        world = World()
        report = TaskAgent(world, Planner([RESEARCH, CREATE, FINISH], criteria)).run(task)
        self.assertFalse(report['success'])
        self.assertFalse(report['changed_objects'])
        self.assertIn('Sphere_B', report['error'])
        criteria[0]['description'] = 'Sphere_A and Sphere_B both exist'
        criteria[0]['command']['arguments']['query'] = 'Sphere_B'
        self.assertTrue(coverage_errors(task, criteria))

    def test_critical_identities_are_not_silently_string_truncated(self):
        path = '/Game/' + 'LongName' * 300
        data = {'actors': [{'path': path, 'label': 'LastTarget'}] * 100, 'error': 'native error'}
        projected = project_observation(data, limit=2)
        self.assertEqual(projected['actors']['identities'][-1]['path'], path)
        self.assertEqual(projected['error'], 'native error')
        self.assertTrue(projected['actors']['details_available'])
        targets = [{'name': 'Other_' + str(i)} for i in range(99)] + [{'name': 'Wanted_99', 'path': path}]
        projected = project_observation(targets, limit=2, targets=['Read Wanted_99'])
        self.assertEqual(projected['items'][0]['name'], 'Wanted_99')
        self.assertEqual(projected['selected_indices'][0], 99)

    def test_source_binding_preserves_unreal_subobject_paths_and_unicode_labels(self):
        from unreal_harness.unreal.recipes import literal_paths
        path = '/Game/Maps/Test.Test:PersistentLevel.Light_0'
        self.assertEqual(literal_paths('Read Intensity on ' + path), {path})
        recipe = Recipe({'operation': 'object_read', 'arguments': {'object': path, 'properties': ['Intensity']}}, 'Read Intensity on ' + path, {'object.inspect'}, True)
        self.assertEqual(recipe.reads[0]['arguments']['object'], path)
        self.assertTrue(coverage_errors('Создай два объекта «Сфера А» и «Сфера Б»', CRITERIA))

    def test_null_property_read_is_verified_as_present_not_non_null(self):
        from unreal_harness.verification.acceptance import evaluate_criteria, validate_criteria
        recipe = Recipe({'operation': 'object_read', 'arguments': {'object': '/Game/Data/Object', 'properties': ['Nullable']}}, 'Read Nullable on /Game/Data/Object', {'object.inspect'})
        validate_criteria(recipe.criteria, {'object.inspect'})
        probe = recipe.criteria[0]['command']
        native = {'success': True, 'commands': [{'id': probe['id'], 'success': True, 'data': {'properties': {'Nullable': None}}}]}
        self.assertTrue(evaluate_criteria(recipe.criteria, [native])[0]['success'])
        native['commands'][0]['data']['properties'] = {}
        self.assertFalse(evaluate_criteria(recipe.criteria, [native])[0]['success'])

    def test_model_info_distinguishes_advertised_and_allocated_context_using_get_only(self):
        body = {'models': [{'key': 'bonsai', 'max_context_length': 262144, 'quantization': {'name': 'TEST'},
                            'loaded_instances': [{'id': 'bonsai', 'config': {'context_length': 8192}}]}]}
        stream = BytesIO(json.dumps(body).encode())
        with patch('unreal_harness.providers.transport.urlopen', return_value=stream) as request:
            info = model_info(endpoint='http://localhost:1234/v1', model='bonsai')
        self.assertEqual(info['advertised_context'], 262144)
        self.assertEqual(info['server_context'], 8192)
        self.assertEqual(request.call_args.args[0].get_method(), 'GET')
        self.assertTrue(request.call_args.args[0].full_url.endswith('/api/v1/models'))

    def test_optional_generation_parameters_are_not_sent_without_configuration(self):
        planner = self.planner(send_temperature=False, token_limit_parameter=None)
        with patch.object(planner, '_request', return_value=response({})) as request:
            planner._request_safe({'messages': [], 'temperature': 0, 'max_tokens': 10}, {})
        payload = request.call_args.args[0]
        self.assertNotIn('temperature', payload)
        self.assertNotIn('max_tokens', payload)
        self.assertNotIn('enable_thinking', payload)
        self.assertNotIn('reasoning_effort', payload)

    def test_http_read_deadline_is_total_wall_time_not_reset_by_small_chunks(self):
        now = [0.0]
        class SlowChunks(BytesIO):
            def read1(self, size):
                now[0] += 0.3
                return b' '
        planner = OpenAICompatiblePlanner(model='timeout-fixture', timeout=0.5, profile={'probe_schema': False})
        with patch('unreal_harness.unreal.planner.time.monotonic', side_effect=lambda: now[0]), patch('unreal_harness.providers.transport.urlopen', return_value=SlowChunks()), self.assertRaises(TimeoutError):
            planner._request({'messages': []}, {})
        self.assertLess(now[0], 1)

    def test_debug_raw_is_explicit_and_redacts_the_configured_api_key(self):
        planner = self.planner(debug_raw=True)
        planner.api_key = 'secret-value'
        events = []
        planner.trace_callback = events.append
        with patch('unreal_harness.providers.transport.urlopen', return_value=BytesIO(json.dumps(response({'reason': 'secret-value'})).encode())):
            planner._request({'messages': []}, {})
        self.assertEqual(events[0]['kind'], 'debug_raw_response')
        self.assertNotIn('secret-value', events[0]['raw'])

    def test_over_budget_request_stops_before_network_and_preserves_requirements(self):
        planner = self.planner(context_budget=4096, response_reserve=2048)
        payload = {'messages': [{'role': 'user', 'content': 'critical ' * 3000}]}
        original = copy.deepcopy(payload)
        with patch.object(planner, '_request') as request, self.assertRaisesRegex(ProviderError, 'context budget'):
            planner._request_safe(payload, {})
        request.assert_not_called()
        self.assertEqual(payload, original)

    def test_profile_settings_roundtrip_and_secret_redaction(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings.json'
            settings = {'model_profile': profile({'max_mutations': 1, 'debug_raw': True}), 'api_key': 'private'}
            with patch('unreal_harness.session.interactive.config_path', return_value=path):
                save_settings(settings)
                self.assertEqual(load_settings()['model_profile'], settings['model_profile'])
            self.assertNotIn('private', path.read_text())
        for invalid in ({'max_mutations': 0}, {'allow_text': 'yes'}, {'response_format': 'text'}, {'reasoning_parameter': 'invented'}, {'server_context': 100}):
            with self.assertRaises(ValueError):
                profile(invalid)
        value = {'Authorization': 'Bearer private', 'text': 'password=abc api_key=secret Bearer private'}
        redacted = json.dumps(redact(value, ('private',)))
        for secret in ('private', 'abc', 'secret'):
            self.assertNotIn(secret, redacted)

    def test_fast_paths_and_error_recovery_match_independent_simulated_state(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
        from benchmark_scenarios import measure, scenarios
        for case in scenarios():
            with self.subTest(case=case[0]):
                ordinary, fast = measure(*case, False), measure(*case, True)
                self.assertTrue(ordinary['complete'], ordinary)
                self.assertTrue(fast['complete'], fast)
                self.assertEqual(ordinary['changed_objects'], fast['changed_objects'])
                if case[0] in {'folder', 'nested_folder', 'material', 'material_instance', 'object_read', 'large_read'}:
                    self.assertEqual(fast['llm_requests'], 1)
                    self.assertLess(fast['llm_requests'], ordinary['llm_requests'])

    def test_ambiguous_intent_never_defaults_required_material_arguments(self):
        with self.assertRaises(ValueError):
            Recipe({'operation': 'material', 'arguments': {'folder': '/Game/M', 'name': 'M_Test'}}, 'create material', set(m['name'] for m in describe_contract()))

    def test_recorded_bonsai_invented_parameter_names_cannot_become_frozen_criteria(self):
        available = {m['name'] for m in describe_contract()}
        task = 'Set Roughness=0.4 in /Game/Materials/MI_Test'
        bad = {'operation': 'material_instance', 'arguments': {'material_instance': '/Game/Materials/MI_Test', 'scalar': {'name': 0.4, 'property': 13}}}
        with self.assertRaises(ValueError):
            Recipe(bad, task, available)
        bad['arguments']['scalar'] = {'Roughness': 0.9}
        with self.assertRaisesRegex(ValueError, 'original request|expected 0.4'):
            Recipe(bad, task, available)
        bad['arguments']['scalar'] = {'Roughness': 0.4}
        recipe = Recipe(bad, task, available)
        self.assertEqual(recipe.criteria[0]['value'], {'name': 'Roughness', 'value': 0.4})
        with self.assertRaisesRegex(ValueError, 'omits'):
            Recipe(bad, task + ', Metallic=1', available)

    def test_read_only_intent_schema_does_not_offer_any_write_recipe(self):
        from unreal_harness.unreal.recipes import intent_schema, fast_eligible
        variants = intent_schema('Read Intensity on /Game/Map.Light', read_only=True)['oneOf']
        self.assertEqual({v['properties']['operation']['const'] for v in variants}, {'object_read', 'material_read', 'fallback'})
        self.assertFalse(fast_eligible('Create two actors Sphere_A and Sphere_B'))
        self.assertFalse(fast_eligible('Build a racing game'))
        read = next(v for v in variants if v['properties']['operation']['const'] == 'object_read')
        self.assertEqual(read['properties']['arguments']['properties']['properties']['items']['enum'], ['Intensity'])

    def test_intent_cannot_swap_explicit_material_values_or_choose_alternatives(self):
        available = {m['name'] for m in describe_contract()}
        args = {'folder': '/Game/M', 'name': 'M_Test', 'base_color': [0, 0, 1, 1], 'metallic': 0.3, 'roughness': 1}
        task = 'Create material M_Test in /Game/M, BaseColor [0,0,1,1], Metallic 1, Roughness 0.3'
        with self.assertRaisesRegex(ValueError, 'grounded'):
            Recipe({'operation': 'material', 'arguments': args}, task, available)
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            Recipe({'operation': 'folder', 'arguments': {'path': '/Game/A'}}, 'Create folder /Game/A or /Game/B', available)

    def test_failed_initial_inspection_can_recover_before_mutations_or_criteria(self):
        from test_recovery import AdaptivePlanner
        class FailInitialRead(World):
            failed = False
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                if not document.get('dry_run') and document['commands'][0]['action'] == 'content.list' and not self.failed:
                    self.failed = True
                    result['success'] = result['commands'][0]['success'] = False
                    result['commands'][0]['error'] = 'Injected known read failure'
                return result
        world = FailInitialRead()
        planner = AdaptivePlanner([RESEARCH, CREATE, FINISH], [{'strategy': 'inspect', 'reason': 'Use a fresh read', 'commands': RESEARCH['commands']}])
        report = TaskAgent(world, planner).run('Create folder /Game/Target')
        self.assertTrue(report['success'], report)
        self.assertEqual(report['recovery_attempts'], 1)
        self.assertEqual(planner.failures[0]['category'], 'research_execution')
        world = FailInitialRead()
        help_step = {'status': 'help', 'help_query': 'content.list', 'reason': 'Read contract', 'commands': []}
        planner = AdaptivePlanner([RESEARCH, help_step, RESEARCH, CREATE, FINISH],
                                  [{'strategy': 'replan', 'reason': 'Request tool help then read', 'approach': 'Inspect folder after reading contract'}])
        report = TaskAgent(world, planner).run('Create folder /Game/Target')
        self.assertTrue(report['success'], report)

    def test_identical_read_after_mutation_is_fresh_evidence_not_stagnation(self):
        from test_recovery import AdaptivePlanner
        planner = AdaptivePlanner([RESEARCH, RESEARCH, CREATE, RESEARCH, FINISH], [])
        report = TaskAgent(World(), planner).run('Create folder /Game/Target')
        self.assertTrue(report['success'], report)
        self.assertEqual(report['recovery_attempts'], 0)

    def test_task_capability_routing_is_cached_across_execution_phases(self):
        planner = self.planner(fast_path=False)
        context = {'phase': 'research', 'action_catalog': describe_contract(), 'criteria': [], 'history': [], 'steps_remaining': 8, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'content.list'}) as select, patch.object(planner, '_request', return_value=response(RESEARCH)):
            planner.next_step('inspect folder', context)
            planner.next_step('inspect folder', context)
            self.assertEqual(select.call_count, 1)
            context['phase'] = 'action'
            planner.next_step('inspect folder', context)
            self.assertEqual(select.call_count, 1)

    def test_recorded_bonsai_projection_preserves_every_expected_constraint(self):
        from unreal_harness.verification.predicates import normalize_projections, validate_comparison_type
        criterion = {'id': 'actor', 'command': command('level.inspect', {}, 'read'),
                     'path': 'actors.0.label', 'operator': 'equals',
                     'value': {'label': 'Sphere_A', 'class': '/Script/Engine.Actor'}}
        original = copy.deepcopy(criterion['value'])
        events = []
        preparation = {'criteria': [criterion]}
        normalize_projections(preparation, events.append)
        self.assertEqual(criterion['path'], 'actors.0')
        self.assertEqual(criterion['value'], original)
        self.assertEqual(events[0]['preserved_value'], original)
        validate_comparison_type(criterion)
        criterion['path'] = 'actors.0.label'
        criterion['value']['invented'] = True
        normalize_projections(preparation)
        self.assertEqual(criterion['path'], 'actors.0.label')
        with self.assertRaises(ValueError):
            validate_comparison_type(criterion)

    def test_criterion_result_types_reject_impossible_fields_and_comparisons(self):
        from unreal_harness.verification.predicates import validate_comparison_type
        criterion = {'command': command('level.inspect', {}, 'read'),
                     'path': 'actors.0.label', 'operator': 'gte', 'value': 2}
        with self.assertRaisesRegex(ValueError, 'numeric result'):
            validate_comparison_type(criterion)
        criterion.update(path='invented', operator='exists')
        with self.assertRaisesRegex(ValueError, 'Unknown result field'):
            validate_comparison_type(criterion)
        criterion.update(path='actors', operator='contains', value={'label': 'Sphere_A', 'hidden': False})
        validate_comparison_type(criterion)

    def test_two_labels_cannot_be_frozen_as_the_same_actor_index(self):
        from unreal_harness.verification.predicates import comparison_conflicts
        first = {'id': 'a', 'command': command('level.inspect', {'limit': 10}),
                 'path': 'actors.0', 'operator': 'equals',
                 'value': {'label': 'Sphere_A', 'class': '/Script/Engine.Actor'}}
        second = copy.deepcopy(first)
        second.update(id='b', value={'label': 'Sphere_B', 'class': '/Script/Engine.Actor'})
        self.assertEqual(len(comparison_conflicts([first, second])), 1)
        second['command']['arguments']['query'] = 'Sphere_B'
        self.assertEqual(comparison_conflicts([first, second]), [])
        second['command']['arguments'].pop('query')
        second['value'] = {'class': '/Script/Engine.Actor'}
        self.assertEqual(comparison_conflicts([first, second]), [])


if __name__ == '__main__':
    unittest.main()
