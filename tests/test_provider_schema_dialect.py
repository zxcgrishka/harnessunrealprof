import copy
import json
import unittest
from unittest.mock import patch

from unreal_harness.action_contract import ActionValidationError, check
from unreal_harness.provider_contract import provider_schema
from unreal_harness.providers import OpenAICompatiblePlanner


class ProviderSchemaDialectTests(unittest.TestCase):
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
