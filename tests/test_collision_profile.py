import unittest
from types import SimpleNamespace

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts.action_contract import describe_contract, validate_arguments
from unreal_harness.unreal.contracts.compatibility import runtime_catalog, validate_runtime_commands
from unreal_harness.unreal.planner import runtime_interfaces
from unreal_harness.verification.checks import evaluate_verification


class CollisionProfileTests(unittest.TestCase):
    operation = {'operation': 'set_collision_profile', 'component_name': 'Panel', 'profile': 'ProjectPreset'}

    def test_native_preset_and_prevalidation(self):
        class Primitive:
            profile = 'NoCollision'
            modified = False

            def modify(self):
                self.modified = True

            def set_collision_profile_name(self, name, overlaps):
                self.profile = name if name == 'ProjectPreset' else 'Custom'

            def get_collision_profile_name(self):
                return self.profile

        def require(condition, message, code):
            if not condition:
                raise ValueError(code)

        engine = SimpleNamespace(PrimitiveComponent=Primitive, BoxComponent=Primitive, new_object=lambda cls: cls())
        apply = functions({'set_collision_profile'}, unreal=engine, require=require,
                          find_component=dict.get)['set_collision_profile']
        panel = Primitive()
        for invalid in ('Missing', 'Custom', 'None', ' '):
            with self.assertRaisesRegex(ValueError, 'invalid_collision_profile'):
                apply({'Panel': panel}, dict(self.operation, profile=invalid))
            self.assertFalse(panel.modified)
            self.assertEqual(panel.profile, 'NoCollision')
        with self.assertRaisesRegex(ValueError, 'invalid_component'):
            apply({'Panel': object()}, self.operation)
        apply({'Panel': panel}, self.operation)
        self.assertTrue(panel.modified)
        self.assertEqual(panel.profile, 'ProjectPreset')

    def test_checks_native_readback(self):
        args = {'blueprint': '/Game/BP_Panel', 'operations': [self.operation]}
        validate_arguments('blueprint.edit', args)
        checks = [{'id': 'probe', 'source': 'edit', 'expected': {'operations': args['operations']}}]
        component = {'name': 'Panel_GEN_VARIABLE'}
        result = {'commands': [{'id': 'probe', 'success': True, 'data': {'components': [component]}}]}
        self.assertTrue(evaluate_verification(result, checks))
        component['collision_profile_name'] = 'Custom'
        self.assertTrue(evaluate_verification(result, checks))
        component['collision_profile_name'] = 'ProjectPreset'
        self.assertFalse(evaluate_verification(result, checks))

    def test_old_editor_keeps_other_operations_without_advertising_new_preset(self):
        names = ['system.describe_actions', 'blueprint.edit']
        remote = describe_contract(names)
        self.assertIn('collision_presets', runtime_interfaces({'action_catalog': remote, 'phase': 'action'}))
        edit = next(m for m in remote if m['name'] == 'blueprint.edit')
        items = edit['arguments_schema']['properties']['operations']['items']
        items['anyOf'] = [v for v in items['anyOf'] if v['properties']['operation']['const'] != 'set_collision_profile']
        from unreal_harness.unreal.contracts.action_contract import CONTRACT_VERSION
        data = {'actions': remote, 'contract_fingerprint': 'old', 'contract_version': CONTRACT_VERSION}
        catalog, schemas = runtime_catalog({'contract_fingerprint': 'old'}, names, lambda: {
            'success': True, 'commands': [{'id': 'describe', 'success': True, 'data': data}]})
        self.assertNotIn('collision_presets', runtime_interfaces({'action_catalog': catalog, 'phase': 'action'}))
        args = {'blueprint': '/Game/BP', 'operations': [self.operation]}
        command = {'action': 'blueprint.edit', 'arguments': args}
        with self.assertRaises(ValueError):
            validate_runtime_commands([command], schemas)
        args['operations'] = [{'operation': 'set_component_transform', 'component_name': 'Panel',
                               'location': [0, 0, 0]}]
        validate_runtime_commands([command], schemas)
