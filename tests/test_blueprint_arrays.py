import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts import action_contract as contract
from unreal_harness.unreal.contracts.compatibility import runtime_catalog, validate_runtime_commands
from unreal_harness.unreal.planner import runtime_interfaces


class BlueprintArrayTests(unittest.TestCase):
    variable = dict(operation='add_variable', name='Samples', variable_type='vector',
                    container='array', instance_editable=True)
    default = dict(operation='set_class_property', property='Samples', value=[dict(x=1, y=2, z=3)])

    def test_batch_compiles_before_defaults_and_after_edit(self):
        args = dict(blueprint='/Game/BP', operations=[self.variable, self.default], save=False)
        contract.validate_arguments('blueprint.edit', args)
        for invalid in [dict(args, compile=False), dict(args, operations=[dict(self.variable, container='map')])]:
            with self.assertRaises(contract.ActionValidationError):
                contract.validate_arguments('blueprint.edit', invalid)
        calls = []
        engine = Mock()
        engine.BlueprintEditorLibrary.get_member_variable_type.return_value = None
        engine.BlueprintEditorLibrary.add_member_variable.side_effect = lambda *a: calls.append('declare') or True
        engine.get_default_object.return_value.set_editor_property.side_effect = lambda *a: calls.append(a)
        edit = functions({'add_variable', 'validate_variable_operation', 'validate_blueprint_variable_edits',
                          'execute_edit_blueprint', 'set_class_property', 'decode_property_value',
                          'prepare_property_value', 'reflected_property_metadata', 'convert_property_value'},
                         unreal=engine, require=lambda ok, msg, *args: self.assertTrue(ok, msg), _CONTRACT=vars(contract),
                         asset_package_path=str, mark_changed=Mock(), get_blueprint_components=lambda b: (None,) * 4,
                         compile_blueprint_checked=lambda b: (calls.append('compile'), None))['execute_edit_blueprint']
        edit(args)
        self.assertEqual(calls, ['declare', 'compile', ('Samples', self.default['value']), 'compile'])
        lib = engine.BlueprintEditorLibrary
        self.assertEqual(lib.get_array_type.call_count, 2)
        lib.get_array_type.assert_called_with(lib.get_struct_type.return_value)
        lib.set_blueprint_variable_instance_editable.assert_called_once_with(engine.load_asset.return_value, 'Samples', True)

    def test_type_conflict_never_changes_existing_variable(self):
        lib = Mock()
        lib.list_member_variable_names.return_value = ['Samples']
        lib.get_member_variable_type.return_value.export_text.return_value = 'scalar'
        lib.get_array_type.return_value.export_text.return_value = 'array'
        add = functions({'add_variable', 'validate_variable_operation'}, unreal=SimpleNamespace(BlueprintEditorLibrary=lib, Vector=Mock()),
                        require=self.assertTrue, _CONTRACT=vars(contract))['add_variable']
        with self.assertRaisesRegex(AssertionError, 'match'):
            add(object(), dict(self.variable, conflict_mode='update'))
        lib.add_member_variable.assert_not_called()
        lib.set_blueprint_variable_instance_editable.assert_not_called()

    def test_old_runtime_keeps_scalar_variables(self):
        names = ['system.describe_actions', 'blueprint.edit']
        remote = contract.describe_contract(names)
        self.assertIn('blueprint_variables', runtime_interfaces({'action_catalog': remote}))
        edit = next(m for m in remote if m['name'] == 'blueprint.edit')
        variants = edit['arguments_schema']['properties']['operations']['items']['anyOf']
        fields = next(v['properties'] for v in variants if v['properties']['operation']['const'] == 'add_variable')
        del fields['container'], fields['instance_editable']
        fields['variable_type']['enum'].remove('vector')
        data = dict(actions=remote, contract_fingerprint='old', contract_version=contract.CONTRACT_VERSION)
        catalog, schemas = runtime_catalog({'contract_fingerprint': 'old'}, names, lambda: {
            'success': True, 'commands': [dict(id='describe', success=True, data=data)]})
        self.assertNotIn('blueprint_variables', runtime_interfaces({'action_catalog': catalog}))
        args = dict(blueprint='/Game/BP', operations=[dict(operation='add_variable', name='N', variable_type='int')])
        cmd = dict(action='blueprint.edit', arguments=args)
        validate_runtime_commands([cmd], schemas)
        args['operations'] = [self.variable]
        with self.assertRaises(ValueError):
            validate_runtime_commands([cmd], schemas)
