import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.planner import OpenAICompatiblePlanner


def reply(value):
    return {'choices': [{'message': {'content': json.dumps(value)}}]}


class AuthoringGateTests(unittest.TestCase):
    def test_asset_factory_selection_is_not_proof_of_geometry_authoring(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        catalog = describe_contract(['asset.create', 'asset.describe_types'])
        with patch.object(planner, '_request', side_effect=[
                reply({'outcome': 'editor_result', 'actions': ['asset.create']}), reply({'outcome': 'mesh_authoring'})]) as request:
            selected = planner._select_actions('Build a shape with new vertices from text', catalog, {})
        self.assertFalse(selected)
        self.assertEqual(selected.missing_capability, 'mesh_authoring')
        self.assertEqual(request.call_count, 2)

    def test_existing_asset_placement_does_not_call_authoring_gate(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        catalog = describe_contract(['asset.create', 'level.spawn_actor'])
        with patch.object(planner, '_request', return_value=reply({'outcome': 'editor_result', 'actions': ['level.spawn_actor']})) as request:
            selected = planner._select_actions('Place an existing mesh', catalog, {})
        self.assertEqual(selected, {'level.spawn_actor'})
        request.assert_called_once()

    def test_explicit_generation_checks_capability_before_large_catalog(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        catalog = describe_contract(['asset.create', 'level.spawn_actor'])
        with patch.object(planner, '_request', return_value=reply({'outcome': 'mesh_authoring'})) as request:
            selected = planner._select_actions('Generate new geometry from text', catalog, {})
        self.assertFalse(selected)
        self.assertEqual(selected.missing_capability, 'mesh_authoring')
        request.assert_called_once()
