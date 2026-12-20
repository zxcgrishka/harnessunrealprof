import ast
import re
import types
import unittest
from pathlib import Path


class StructDiscoveryTests(unittest.TestCase):
    def runtime(self):
        class StructBase:
            path = '/Script/Test.Record'
            values = {'enabled': True, 'nested': None}
            def static_struct(self):
                return types.SimpleNamespace(get_path_name=lambda: self.path)
            def get_editor_property(self, key):
                return self.values[key]
            def __dir__(self):
                return list(self.values)
        class ScriptStruct:
            get_path_name = lambda self: StructBase.path
            get_class = lambda self: None
        def require(condition, message, code=None):
            if not condition:
                raise ValueError(code or message)
        engine = types.SimpleNamespace(StructBase=StructBase, ScriptStruct=ScriptStruct,
                                       get_type_from_struct=lambda value: StructBase)
        source = Path(__file__).resolve().parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'
        names = {'load_reflected_object', 'reflected_struct_instance', 'reflected_property_discovery',
                 'execute_object_describe', 'execute_object_inspect', 'inspect_property_values',
                 'reflected_property_available', 'serialize_reflected_value'}
        nodes = [n for n in ast.parse(source.read_text(encoding='utf-8')).body
                 if isinstance(n, ast.FunctionDef) and n.name in names]
        ns = dict(unreal=engine, re=re, require=require, HarnessError=ValueError,
                  object_path=lambda value: value.get_path_name() if hasattr(value, 'get_path_name') else None)
        engine.load_object = lambda outer, path: ScriptStruct()
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), ns)
        return ns, engine, StructBase

    def test_native_struct_description_and_defaults(self):
        ns, _, _ = self.runtime()
        result = ns['execute_object_describe']({'object': '/Script/Test.Record'})
        self.assertEqual(result['properties'], [{'name': 'enabled'}, {'name': 'nested'}])
        self.assertEqual(result['type_kind'], 'struct')
        self.assertFalse(result['discovery_complete'])
        result = ns['execute_object_inspect']({'object': '/Script/Test.Record', 'properties': ['enabled']})
        self.assertEqual(result['object'], '/Script/Test.Record')
        self.assertEqual(result['properties'], {'enabled': True})

    def test_nested_structs_preserve_actual_fields_and_depth(self):
        ns, _, base = self.runtime()
        inner = base()
        inner.values = {'custom_field': 7, 'key_name': 'SpaceBar'}
        outer = base()
        outer.values = {'record': inner, 'items': [inner]}
        self.assertEqual(ns['serialize_reflected_value'](outer, 0, 4),
                         {'record': inner.values, 'items': [inner.values]})
        self.assertEqual(ns['serialize_reflected_value'](outer, 0, 1),
                         {'record': {'$truncated': True}, 'items': {'$truncated': True}})

    def test_mismatched_wrapper_is_rejected(self):
        ns, engine, base = self.runtime()
        class Wrong(base):
            path = '/Script/Test.Other'
        engine.get_type_from_struct = lambda value: Wrong
        with self.assertRaisesRegex(ValueError, 'struct_discovery_unavailable'):
            ns['execute_object_describe']({'object': '/Script/Test.Record'})


if __name__ == '__main__':
    unittest.main()
