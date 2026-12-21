import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts import action_contract as contract


class VariablePreflightTests(unittest.TestCase):
    def setUp(self):
        self.bp = object()
        self.variables = {}
        self.writes = []
        self.lib = Mock()
        self.lib.get_basic_type_by_name.side_effect = lambda name: SimpleNamespace(export_text=lambda: name)
        self.lib.get_member_variable_type.side_effect = lambda bp, name: self.variables.get(name.casefold())
        self.lib.list_member_variable_names.side_effect = lambda *a: list(self.variables)
        self.lib.add_member_variable.side_effect = self.add
        self.engine = SimpleNamespace(BlueprintEditorLibrary=self.lib, load_asset=Mock(return_value=self.bp))
        self.ns = functions({'validate_variable_operation', 'validate_blueprint_variable_edits',
                             'validate_variable_preflight', 'add_variable', 'execute_edit_blueprint'},
                            unreal=self.engine, _CONTRACT=vars(contract), require=self.require,
                            asset_package_path=lambda p: p.split('.')[0], mark_changed=Mock())

    def add(self, bp, name, pin):
        self.writes.append(name)
        self.variables[name.casefold()] = pin
        return True

    @staticmethod
    def require(ok, message, code='validation_error'):
        if not ok:
            raise ValueError(message)

    @staticmethod
    def operation(name='Count', **kwargs):
        return dict(operation='add_variable', name=name, variable_type='int', **kwargs)

    def edit(self, *ops, **kwargs):
        return dict(blueprint='/Game/BP_Test', operations=list(ops), **kwargs)

    def test_existing_reuse_with_property_fails_before_any_operation(self):
        self.variables['count'] = self.lib.get_basic_type_by_name('int')
        args = self.edit(self.operation('New'), self.operation(conflict_mode='reuse', instance_editable=False))
        for check in [self.ns['validate_blueprint_variable_edits'], self.ns['execute_edit_blueprint']]:
            with self.assertRaisesRegex(ValueError, 'Use update'):
                check(args)
        self.assertFalse(self.writes)
        self.ns['mark_changed'].assert_not_called()
        self.lib.set_blueprint_variable_instance_editable.assert_not_called()

    def test_reuse_new_variable_keeps_creation_and_property_semantics(self):
        op = self.operation(conflict_mode='reuse', instance_editable=False)
        self.ns['validate_blueprint_variable_edits'](self.edit(op))
        self.assertFalse(self.writes)
        result = self.ns['add_variable'](self.bp, op)
        self.assertTrue(result['created'])
        self.lib.set_blueprint_variable_instance_editable.assert_called_once_with(self.bp, 'Count', False)
        self.assertFalse(self.ns['add_variable'](self.bp, self.operation(conflict_mode='reuse'))['created'])

    def test_repeated_variables_projected_across_operations_and_commands(self):
        first = self.operation('Count')
        conflict = self.operation('count', conflict_mode='reuse', instance_editable=True)
        with self.assertRaisesRegex(ValueError, 'Use update'):
            self.ns['validate_blueprint_variable_edits'](self.edit(first, conflict))
        batch = [dict(action='blueprint.edit', arguments=self.edit(op)) for op in [first, conflict]]
        with self.assertRaisesRegex(ValueError, 'Use update'):
            self.ns['validate_variable_preflight'](batch)
        self.assertFalse(self.writes)
        conflict['conflict_mode'] = 'update'
        self.ns['validate_blueprint_variable_edits'](self.edit(first, conflict))

    def test_new_blueprint_batch_is_projected_without_creating_asset(self):
        self.engine.load_asset.return_value = None
        commands = [dict(action='blueprint.create', arguments=dict(folder='/Game', name='BP_Test')),
                    dict(action='blueprint.edit', arguments=self.edit(
                        self.operation(), self.operation(conflict_mode='fail')))]
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.ns['validate_variable_preflight'](commands)
        self.assertFalse(self.writes)

    def test_read_only_and_non_variable_edits_do_not_load_assets(self):
        self.ns['validate_variable_preflight']([dict(action='blueprint.inspect', arguments=dict(blueprint='/Game/BP'))])
        self.ns['validate_blueprint_variable_edits'](self.edit(dict(operation='add_component')))
        self.engine.load_asset.assert_not_called()

    def test_widget_creation_and_duplicate_preserve_projected_variable_state(self):
        self.engine.load_asset.return_value = None
        commands = [dict(action='blueprint.widget.create', arguments=dict(folder='/Game', name='BP_Test')),
                    dict(action='blueprint.edit', arguments=self.edit(self.operation())),
                    dict(action='asset.duplicate', arguments=dict(source='/Game/BP_Test', destination='/Game/Copy')),
                    dict(action='blueprint.edit', arguments=dict(self.edit(self.operation('Second')),
                                                                blueprint='/Game/Copy'))]
        self.ns['validate_variable_preflight'](commands)
        commands[-1]['arguments']['operations'] = [self.operation('Count')]
        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.ns['validate_variable_preflight'](commands)
        self.assertFalse(self.writes)

    def test_conditional_and_referenced_commands_do_not_hide_later_conflicts(self):
        create = dict(action='blueprint.edit', arguments=self.edit(self.operation()))
        conditional = dict(create, condition=dict(command='prior', path='value', operator='equals', value=True))
        self.ns['validate_variable_preflight']([conditional, create])
        self.variables['count'] = self.lib.get_basic_type_by_name('int')
        referenced = dict(action='blueprint.edit', arguments=dict(
            blueprint={'$ref': 'prior.data.asset'}, operations=[self.operation()]))
        conflict = dict(action='blueprint.edit', arguments=self.edit(
            self.operation(conflict_mode='reuse', instance_editable=True)))
        with self.assertRaisesRegex(ValueError, 'Count'):
            self.ns['validate_variable_preflight']([referenced, conflict])

    def test_inherited_or_wrong_types_cannot_be_updated(self):
        self.variables['count'] = self.lib.get_basic_type_by_name('float')
        with self.assertRaisesRegex(ValueError, 'match'):
            self.ns['validate_blueprint_variable_edits'](self.edit(self.operation(conflict_mode='update')))
        self.assertFalse(self.writes)

    def test_dry_run_reports_conflict_without_recording_changes(self):
        from test_executor_contract import ExecutorContractTests
        self.variables['count'] = self.lib.get_basic_type_by_name('int')
        def configure(fake):
            fake.BlueprintEditorLibrary = self.lib
            fake.load_asset = lambda path: self.bp
        document = dict(dry_run=True, commands=[dict(id='edit', action='blueprint.edit',
                        arguments=self.edit(self.operation(conflict_mode='reuse', instance_editable=False)))])
        report = ExecutorContractTests().run_document(document, configure)
        self.assertFalse(report['success'])
        self.assertTrue(report['dry_run'])
        self.assertEqual(report['errors'][0]['code'], 'validation_error')
        self.assertIn('Use update', report['errors'][0]['message'])
        self.assertFalse(report['changed_objects'])
        self.assertFalse(self.writes)
