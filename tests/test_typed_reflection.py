import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from test_runtime_discovery import functions


class TypedReflectionTests(unittest.TestCase):
    def setUp(self):
        self.target = object()
        self.cls = object()
        self.engine = SimpleNamespace(
            UnrealCodexGraphLibrary=SimpleNamespace(describe_property=Mock(
                return_value=json.dumps(dict(type='class', writable=True)))),
            load_class=Mock(return_value=self.cls), load_object=Mock(return_value=object()))
        def require(ok, message, code=None):
            if not ok:
                raise ValueError(message)
        self.ns = functions({'prepare_property_value', 'reflected_property_metadata',
                             'decode_property_value', 'convert_property_value'},
                            unreal=self.engine, json=json, require=require)

    def test_class_reference_uses_real_property_metadata(self):
        result = self.ns['prepare_property_value'](self.target, 'any_custom_field', '/Game/UI.UI_C')
        self.assertIs(result, self.cls)
        self.engine.load_class.assert_called_once_with(None, '/Game/UI.UI_C')

    def test_regular_string_paths_stay_strings(self):
        self.engine.UnrealCodexGraphLibrary.describe_property.return_value = json.dumps(dict(type='value'))
        self.assertEqual(self.ns['prepare_property_value'](self.target, 'label', '/Game/UI.UI_C'), '/Game/UI.UI_C')
        self.engine.load_class.assert_not_called()

    def test_explicit_references_work_without_native_extension(self):
        del self.engine.UnrealCodexGraphLibrary
        self.assertIs(self.ns['prepare_property_value'](self.target, 'x',
                      {'$type': 'class', 'path': '/Game/UI.UI_C'}), self.cls)

    def test_inheritance_uses_unreal_and_rejects_before_assignment(self):
        self.engine.UnrealCodexGraphLibrary.describe_property.return_value = json.dumps(
            dict(type='class', writable=True, **{'class': '/Script/UMG.UserWidget'}))
        checker = Mock(return_value=False)
        self.engine.MathLibrary = SimpleNamespace(class_is_child_of=checker)
        with self.assertRaisesRegex(ValueError, 'incompatible'):
            self.ns['prepare_property_value'](self.target, 'x', '/Game/UI.UI_C')
        checker.assert_called_once()

    def test_invalid_or_readonly_properties_are_rejected(self):
        for metadata in [dict(error='property_not_found'), dict(type='class', writable=False)]:
            self.engine.UnrealCodexGraphLibrary.describe_property.return_value = json.dumps(metadata)
            with self.assertRaises(ValueError):
                self.ns['prepare_property_value'](self.target, 'x', '/Game/UI.UI_C')
        self.engine.load_class.assert_not_called()
