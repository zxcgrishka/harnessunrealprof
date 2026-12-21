import ast
import re
import types
import unittest
from pathlib import Path
from unreal_harness.unreal.contracts.action_contract import validate_arguments, check, RESULT_SCHEMAS
from unreal_harness.verification.predicates import result_field


EXECUTOR = Path(__file__).resolve().parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'


def functions(names, **namespace):
    tree = ast.parse(EXECUTOR.read_text(encoding='utf-8'))
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    namespace['re'] = re
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(EXECUTOR), 'exec'), namespace)
    return namespace


class DiscoveryTests(unittest.TestCase):
    def test_blueprint_specific_target_readback(self):
        def require(ok, message, code=None):
            if not ok:
                raise ValueError(message)
        class Target:
            def __init__(self, name, value):
                self.get_name = lambda: name
                self.get_class = lambda: types.SimpleNamespace(get_path_name=lambda: '/Script/Test.Type')
                self.get_editor_property = lambda key: {'strength': value}[key]
                self.path = '/Game/Test.Test:' + name
        class Blueprint:
            path = '/Game/Test.Test'
            def generated_class(self):
                return Target('Class', 0)
            def get_editor_property(self, name):
                return 'compiled'
        blueprint = Blueprint()
        component = Target('Lamp_GEN_VARIABLE', 55)
        engine = types.SimpleNamespace(Blueprint=Blueprint, load_asset=lambda path: blueprint,
                                       get_default_object=lambda cls: Target('Default', 12),
                                       SceneComponent=type(None), PrimitiveComponent=type(None),
                                       MeshComponent=type(None), StaticMeshComponent=type(None))
        ns = functions({'execute_inspect_blueprint', 'find_component', 'inspect_property_values',
                        'reflected_property_available'}, unreal=engine, require=require,
                       object_path=lambda v: v.path, validate_game_path=str, asset_package_path=str,
                       blueprint_status_name=str, serialize_reflected_value=lambda v, *args: v,
                       get_blueprint_components=lambda bp: (None, None, {'Lamp': component}, None),
                       get_variable_name=lambda data: 'Lamp',
                       blueprint_component_hierarchy=lambda bp: {
                           component.path: {'component_name': 'Lamp', 'parent': None,
                                            'children': [], 'hierarchy_known': False, 'is_root': False}})
        read = ns['execute_inspect_blueprint']
        base = {'blueprint': '/Game/Test'}
        self.assertNotIn('properties', read(base))
        for target, expected in (({}, 12), ({'component_name': 'Lamp'}, 55)):
            args = dict(base, properties=['strength'], **target)
            validate_arguments('blueprint.inspect', args)
            value = read(args)
            check(value, RESULT_SCHEMAS['blueprint.inspect'], 'result')
            self.assertEqual(value['properties']['strength'], expected)
            self.assertIn('Lamp' if target else 'Default', value['inspected_object'])
        result_field('blueprint.inspect', 'properties.strength')
        with self.assertRaisesRegex(ValueError, 'Component not found'):
            read(dict(args, component_name='Unknown'))
        with self.assertRaisesRegex(ValueError, 'requires properties'):
            validate_arguments('blueprint.inspect', dict(base, component_name='Lamp'))

    def test_filter_before_pagination_and_disclose_partial_results(self):
        value = types.SimpleNamespace(get_class=lambda: types.SimpleNamespace(get_path_name=lambda: '/Script/Test.Type'))
        ns = functions({'execute_object_describe'}, unreal=types.SimpleNamespace(), require=lambda *args: None,
                       load_reflected_object=lambda path: value, object_path=lambda v: '/Game/Test.Test',
                       reflected_property_discovery=lambda v: (['a', 'beam_a', 'beam_b', 'beam_c'], 'fixture', True))
        args = {'object': '/Game/Test.Test', 'query': 'BEAM', 'limit': 1, 'offset': 1}
        validate_arguments('object.describe', args)
        data = ns['execute_object_describe'](args)
        check(data, RESULT_SCHEMAS['object.describe'], 'result')
        self.assertEqual(data['properties'], [{'name': 'beam_b'}])
        self.assertEqual(data['total'], 3)
        self.assertTrue(data['has_more'])
        self.assertFalse(data['discovery_complete'])

    def test_named_inspection_reads_cdo_without_catalog_enumeration(self):
        class Class:
            pass
        klass = Class()
        cdo = types.SimpleNamespace(get_editor_property=lambda name: 12,
                                    get_class=lambda: types.SimpleNamespace(get_path_name=lambda: '/Script/Test.Class'))
        def require(ok, message, code=None):
            if not ok:
                raise ValueError(message)
        ns = functions({'execute_object_inspect', 'inspect_property_values', 'reflected_property_available'},
                       unreal=types.SimpleNamespace(Class=Class, get_default_object=lambda value: cdo),
                       load_reflected_object=lambda path: klass, require=require,
                       object_path=lambda value: '/Script/Test.Default__Class',
                       serialize_reflected_value=lambda value, *args: value)
        self.assertTrue(ns['reflected_property_available'](cdo, 'outside_catalog', {'known'}))
        result = ns['execute_object_inspect']({'object': '/Script/Test.Class', 'properties': ['outside_catalog']})
        self.assertEqual(result['properties'], {'outside_catalog': 12})
        self.assertEqual(result['object'], '/Script/Test.Default__Class')

    def test_editor_only_inherited_properties_are_read_back_before_advertising(self):
        class Base:
            '''**Editor Properties:** (see get_editor_property/set_editor_property)

            - ``hidden_editor_field`` (float): [Read-Write] A field missing from dir.
            - ``removed_field`` (float): [Read-Write] An unavailable property.
            '''
            def get_editor_property(self, name):
                if name == 'hidden_editor_field':
                    return 42
                raise AttributeError(name)
        class Child(Base):
            visible_method = lambda self: None
        ns = functions({'reflected_property_discovery', 'reflected_property_names'})
        names, source, complete = ns['reflected_property_discovery'](Child())
        self.assertEqual(names, ['hidden_editor_field'])
        self.assertEqual(source, 'python_documentation_and_readback')
        self.assertFalse(complete)

    def test_native_empty_catalog_and_failed_discovery_are_distinguished(self):
        class Value:
            def get_editor_property_names(self):
                return []
        ns = functions({'reflected_property_discovery', 'execute_object_describe'},
                       unreal=types.SimpleNamespace(), object_path=lambda v: '/Script/Test.Object')
        self.assertEqual(ns['reflected_property_discovery'](Value()), ([], 'editor_property_names', True))
        class Broken:
            def get_editor_property_names(self):
                raise RuntimeError('unsupported')
            def get_class(self):
                return self
        def require(ok, message, code=None):
            if not ok:
                raise ValueError(code)
        ns.update(require=require, load_reflected_object=lambda path: Broken())
        with self.assertRaisesRegex(ValueError, 'property_discovery_unavailable'):
            ns['execute_object_describe']({'object': '/Script/Test.Object'})

    def test_factory_default_objects_use_unreal_module_api(self):
        class Factory:
            @staticmethod
            def static_class():
                return types.SimpleNamespace(get_path_name=lambda: '/Script/Test.Factory')
        supported = types.SimpleNamespace(get_path_name=lambda: '/Script/Test.Asset')
        engine = types.SimpleNamespace(
            FixtureFactory=Factory,
            get_default_object=lambda cls: types.SimpleNamespace(get_editor_property=lambda name: supported),
            AssetToolsHelpers=types.SimpleNamespace(get_asset_tools=lambda: object()))
        def require(ok, message, code=None):
            if not ok:
                raise ValueError(message)
        ns = functions({'execute_asset_describe_types'}, unreal=engine, require=require,
                       asset_registry=lambda: types.SimpleNamespace(get_derived_class_names=lambda *args: ['Fixture']),
                       HarnessError=RuntimeError)
        result = ns['execute_asset_describe_types']({})
        self.assertEqual(result['factories'], [{'class': '/Script/Test.Asset', 'factory': '/Script/Test.Factory'}])
        self.assertEqual(ns['execute_asset_describe_types']({'query': 'ASSET'})['factories'], result['factories'])
        self.assertEqual(ns['execute_asset_describe_types']({'query': 'Absent'})['factories'], [])


if __name__ == '__main__':
    unittest.main()
