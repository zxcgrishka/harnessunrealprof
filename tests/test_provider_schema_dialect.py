import copy
import json
import unittest
import io
from urllib.error import HTTPError
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import ActionValidationError, check
from unreal_harness.providers.dialect import provider_schema
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


class ProviderSchemaDialectTests(unittest.TestCase):
    def test_confirmed_constraint_is_skipped_only_for_applicable_schemas(self):
        planner = OpenAICompatiblePlanner(model='fixture-keyword', profile={'probe_schema': False})
        detail = json.dumps({'error': {'code': 'invalid_json_schema', 'message': "'minProperties' is not permitted."}})
        error = HTTPError('https://fixture.invalid', 400, 'Bad Request', {}, io.BytesIO(detail.encode()))
        replies = [{'choices': [{'message': {'content': '{}'}}]}] * 3
        with patch.object(planner, '_request', side_effect=[error, *replies]) as request:
            for name in ('outer', 'different', 'minProperties'):
                child = {'type': 'object'}
                if name != 'minProperties':
                    child['minProperties'] = 1
                planner._request_safe({'messages': []}, {}, output_schema={'type': 'object', 'properties': {name: child}})
        self.assertEqual([c.args[0]['response_format']['type'] for c in request.call_args_list],
                         ['json_schema', 'json_object', 'json_object', 'json_schema'])

    def test_generic_rejections_require_successful_fallback_on_distinct_contracts(self):
        planner = OpenAICompatiblePlanner(model='fixture-rotating', profile={'probe_schema': False})
        detail = b'{"error":{"code":"invalid_request","type":"invalid_request_error","message":"Please check the request parameters."}}'
        errors = [HTTPError('https://fixture.invalid', 400, 'Bad Request', {}, io.BytesIO(detail)) for _ in range(2)]
        reply = {'choices': [{'message': {'content': '{}'}}]}
        with patch.object(planner, '_request', side_effect=[errors[0], reply, errors[1], reply, reply]) as request:
            for name in ('first', 'second', 'third'):
                planner._request_safe({'messages': []}, {}, output_schema={
                    'type': 'object', 'properties': {name: {'type': 'integer'}}})
        self.assertEqual([c.args[0]['response_format']['type'] for c in request.call_args_list],
                         ['json_schema', 'json_object', 'json_schema', 'json_object', 'json_object'])

    def test_optional_field_rejection_negotiates_format_for_other_schemas(self):
        first = {'type': 'object', 'properties': {'optional': {'type': 'boolean'}}}
        second = {'type': 'object', 'properties': {'nested': {'type': 'array', 'items': first}}}
        detail = json.dumps({'error': {'code': 'invalid_json_schema', 'message':
            "'required' must include every key in properties. Missing 'optional'."}})
        planner = OpenAICompatiblePlanner(model='fixture-optional-dialect', profile={'probe_schema': False})
        OpenAICompatiblePlanner.FORMAT_REJECTION_CACHE.clear()
        error = HTTPError('https://fixture.invalid', 400, 'Bad Request', {}, io.BytesIO(detail.encode()))
        reply = {'choices': [{'message': {'content': '{}'}}]}
        with patch.object(planner, '_request', side_effect=[error, reply, reply]) as request:
            for schema in (first, second):
                result = planner._structured('Decide.', {'task': 'Build'}, schema,
                    lambda value, contract=schema: check(value, contract, 'choice'))
                self.assertEqual(result, {})
        self.assertEqual([call.args[0]['response_format']['type'] for call in request.call_args_list],
                         ['json_schema', 'json_object', 'json_object'])
        self.assertNotIn('required', first)
        self.assertIn('Required output JSON Schema:', request.call_args.args[0]['messages'][0]['content'])
        # A resumed task creates another planner. Changing request budgets does
        # not change the provider's JSON dialect, and must not trigger rejection again.
        resumed = OpenAICompatiblePlanner(model=planner.model, endpoint=planner.endpoint,
            profile={'probe_schema': False, 'timeout': 300})
        with patch.object(resumed, '_request', return_value=reply) as request:
            resumed._structured('Decide.', {'task': 'Build'}, second,
                                lambda value: check(value, second, 'choice'))
        self.assertEqual(request.call_args.args[0]['response_format']['type'], 'json_object')
        other_account = OpenAICompatiblePlanner(model=planner.model, endpoint=planner.endpoint,
                                                api_key='different-fixture', profile={'probe_schema': False})
        with patch.object(other_account, '_request', return_value=reply) as request:
            other_account._structured('Decide.', {'task': 'Build'}, first,
                                      lambda value: check(value, first, 'choice'))
        self.assertEqual(request.call_args.args[0]['response_format']['type'], 'json_schema')
        for endpoint, model in ((planner.endpoint, 'other-model'), ('https://other.invalid/v1', planner.model)):
            other = OpenAICompatiblePlanner(endpoint=endpoint, model=model, profile={'probe_schema': False})
            with patch.object(other, '_request', return_value=reply) as request:
                other._structured('Decide.', {'task': 'Build'}, first,
                                  lambda value: check(value, first, 'choice'))
            self.assertEqual(request.call_args.args[0]['response_format']['type'], 'json_schema')

    def test_probe_refresh_preserves_proven_optional_field_incompatibility(self):
        planner = OpenAICompatiblePlanner(model='fixture-refresh-dialect', profile={'probe_schema': True})
        planner._preferred_response_format = 'json_schema'
        identity = planner._profile_identity()
        import time
        planner.FORMAT_REJECTION_CACHE[identity] = dict(at=time.monotonic(), rejections={
            ('json_schema', 'object:optional_fields')})
        # A probe can test its own required-only contract, not disprove the
        # independently observed rejection of optional argument contracts.
        with patch.object(planner, '_request_safe', return_value={'choices': [{'message': {'content': '{"probe":"wrong"}'}}]}):
            planner.probe_capabilities(refresh=True)
        self.assertIn(('json_schema', 'object:optional_fields'), planner._format_rejections)

    def test_wire_union_is_superset_and_literals_are_unchanged(self):
        source = {'type': 'object', 'oneOf': [{'required': ['a']}, {'required': ['b']}],
                  'anyOf': [{'required': ['a']}, {'required': ['b']}],
                  'properties': {'a': {'type': 'integer'}, 'b': {'type': 'integer'},
                                 'literal': {'const': {'oneOf': [1, 2]}}}}
        original = copy.deepcopy(source)
        wire = provider_schema(source)
        self.assertNotIn('oneOf', wire)
        self.assertIn('allOf', wire)
        self.assertEqual(wire['properties']['literal'], source['properties']['literal'])
        self.assertEqual(source, original)
        self.assertEqual(provider_schema(wire), wire)
        check({'a': 1, 'b': 2}, wire, 'wire')
        with self.assertRaises(ActionValidationError):
            check({'a': 1, 'b': 2}, source, 'local')

    def test_structured_request_never_sends_exclusive_union_but_locally_checks_it(self):
        schema = {'type': 'object', 'oneOf': [
            {'properties': {'a': {'type': 'integer'}}, 'required': ['a']},
            {'properties': {'b': {'type': 'integer'}}, 'required': ['b']}]}
        planner = OpenAICompatiblePlanner(model='fixture-dialect', profile={'probe_schema': False})
        bad, good = {'a': 1, 'b': 2}, {'a': 1}
        def response(value):
            return {'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]}
        with patch.object(planner, '_request', side_effect=[response(bad), response(good)]) as request:
            result = planner._structured('Choose.', {'task': 'Choose'}, schema,
                                         lambda value: check(value, schema, 'choice'))
        self.assertEqual(result, good)
        self.assertEqual(request.call_count, 2)
        for call in request.call_args_list:
            wire = call.args[0]['response_format']['json_schema']['schema']
            self.assertNotIn('oneOf', json.dumps(wire))
            self.assertIn('anyOf', wire)
