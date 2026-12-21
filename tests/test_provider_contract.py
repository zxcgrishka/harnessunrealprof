import json
import unittest
from unittest.mock import patch

from unreal_harness.providers.dialect import typed_schema, shared_schema
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.contracts.action_contract import describe_contract, check


def response(value):
    return {'choices': [{'message': {'content': json.dumps(value)}}]}


class ProviderContractTests(unittest.TestCase):
    def test_optional_fields_and_literal_types_are_structural(self):
        from unreal_harness.providers.dialect import has_optional_fields
        value = {'type': 'array', 'items': {'properties': {'option': {'enum': ['a', 'b']}}}}
        self.assertTrue(has_optional_fields(value))
        self.assertEqual(typed_schema(value)['items']['properties']['option']['type'], 'string')
        self.assertNotIn('type', typed_schema({'enum': [1, 'one']}))
        self.assertFalse(has_optional_fields({'const': value}))
        literal = {'type': 'object', 'title': 'Required value', 'description': 'x' * 200}
        self.assertEqual(shared_schema({'enum': [literal, literal]}), {'enum': [literal, literal]})

    def test_literal_types_do_not_change_user_data_or_optional_fields(self):
        source = {'type': 'object', 'properties': {'kind': {'const': 'deck'},
                   'optional': {'const': False}}, 'required': ['kind']}
        wire = typed_schema(source)
        self.assertEqual(wire['properties']['kind']['type'], 'string')
        self.assertEqual(wire['properties']['optional']['type'], 'boolean')
        self.assertEqual(wire['required'], ['kind'])
        self.assertNotIn('type', source['properties']['kind'])

    def test_every_format_has_output_contract_and_one_previous_candidate(self):
        schema = {'type': 'object', 'properties': {'decision': {'enum': ['ready']}},
                  'required': ['decision'], 'additionalProperties': False}
        for stage in ('blueprint_plan', 'playable_criteria', 'recovery'):
            for mode in ('json_object', 'text'):
                with self.subTest(stage=stage, mode=mode):
                    planner = OpenAICompatiblePlanner(model='fixture', profile={
                        'probe_schema': False, 'response_format': mode, 'allow_text': True})
                    bad, good = {'decision': 'unknown'}, {'decision': 'ready'}
                    with patch.object(planner, '_request', side_effect=[response(bad), response(good)]) as request:
                        self.assertEqual(planner._structured('Decide.', {'stage': stage, 'task': 'Build'}, schema,
                            lambda value: check(value, schema, stage)), good)
                    for call in request.call_args_list:
                        system = call.args[0]['messages'][0]['content']
                        self.assertEqual(json.loads(system.split('Required output JSON Schema: ')[1]), schema)
                    self.assertEqual([json.loads(m['content']) for m in request.call_args.args[0]['messages']
                                      if m['role'] == 'assistant'], [bad])

    def test_shared_contract_retains_nested_array_item_grammar(self):
        play = next(a for a in describe_contract() if a['name'] == 'gameplay.verify_startup')
        schema = shared_schema(play['arguments_schema'])
        self.assertIn('input_action', json.dumps(schema))
        self.assertIn('assert_pawn_displacement', json.dumps(schema))
        fields = {'type': 'object', 'properties': {'description': {'type': 'string'},
                  'title': {'type': 'string'}}, 'required': ['description', 'title']}
        self.assertEqual(shared_schema(fields), fields)
