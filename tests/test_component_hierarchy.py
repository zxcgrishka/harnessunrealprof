import types
import unittest

from test_runtime_discovery import functions
from unreal_harness.unreal.contracts.action_contract import ActionValidationError, validate_arguments


class AttachmentContractTests(unittest.TestCase):
    def test_validate_reparent_chain_including_template_aliases(self):
        operations = [dict(operation='reparent_component', component_name=child, attach_to=parent)
                      for child, parent in [('Lens', 'Mount'), ('Mount', 'Body')]]
        args = dict(blueprint='/Game/Devices/BP_Device.BP_Device', operations=operations)
        validate_arguments('blueprint.edit', args)
        for invalid in ('lens_GEN_VARIABLE', 'Mount'):
            operations[-1]['attach_to'] = invalid
            with self.assertRaisesRegex(ActionValidationError, 'Cyclic'):
                validate_arguments('blueprint.edit', args)


class Handle:
    def __init__(self, value):
        self.value = value


class SubobjectLibrary:
    @staticmethod
    def get_data(handle):
        return handle.value

    @staticmethod
    def get_variable_name(data):
        return data.get('name', 'None')

    @staticmethod
    def get_object_for_blueprint(data, blueprint):
        return data.get('object')

    @staticmethod
    def is_component(data):
        return data.get('component', False)

    @staticmethod
    def is_root_component(data):
        return data.get('root', False)

    @staticmethod
    def get_parent_handle(data):
        return data.get('parent')

    @staticmethod
    def is_handle_valid(handle):
        return isinstance(handle, Handle)


class Subsystem:
    def __init__(self, rows):
        self.rows = [Handle(row) for row in rows]

    def k2_gather_subobject_data_for_blueprint(self, blueprint):
        return self.rows


def fixture(rows, library=SubobjectLibrary):
    subsystem = Subsystem(rows)
    engine = types.SimpleNamespace(
        SubobjectDataSubsystem=object,
        SubobjectDataBlueprintFunctionLibrary=library,
        get_engine_subsystem=lambda cls: subsystem)
    ns = functions({'blueprint_component_hierarchy'}, unreal=engine,
                   object_path=lambda component: component.path)
    return ns['blueprint_component_hierarchy'](object())


class ComponentHierarchyTests(unittest.TestCase):
    def test_nested_hierarchy_resolves_parent_and_children_by_component(self):
        root = {'name': 'Root_GEN_VARIABLE', 'component': True, 'root': True,
                'object': types.SimpleNamespace(path='/BP:Root')}
        body = {'name': 'Body_GEN_VARIABLE', 'component': True, 'object': types.SimpleNamespace(path='/BP:Body')}
        camera = {'name': 'Camera_GEN_VARIABLE', 'component': True, 'object': types.SimpleNamespace(path='/BP:Camera')}
        body['parent'] = Handle(root)
        camera['parent'] = Handle(body)
        result = fixture([root, body, camera])
        self.assertEqual(result['/BP:Root'], {
            'component_name': 'Root', 'parent': None, 'children': ['Body'],
            'hierarchy_known': True, 'is_root': True})
        self.assertEqual(result['/BP:Body']['parent'], 'Root')
        self.assertEqual(result['/BP:Body']['children'], ['Camera'])
        self.assertEqual(result['/BP:Camera']['parent'], 'Body')
        self.assertTrue(all(row['hierarchy_known'] for row in result.values()))

    def test_non_spatial_actor_component_parent_is_known_root(self):
        actor = {'name': 'Actor', 'component': False}
        root = {'name': 'DefaultSceneRoot_GEN_VARIABLE', 'component': True, 'root': True,
                'parent': Handle(actor), 'object': types.SimpleNamespace(path='/BP:Root')}
        result = fixture([actor, root])
        self.assertTrue(result['/BP:Root']['hierarchy_known'])
        self.assertIsNone(result['/BP:Root']['parent'])

    def test_invalid_or_unavailable_parent_is_unknown_not_root(self):
        child = {'name': 'Camera_GEN_VARIABLE', 'component': True,
                 'object': types.SimpleNamespace(path='/BP:Camera'), 'parent': object()}
        result = fixture([child])
        self.assertFalse(result['/BP:Camera']['hierarchy_known'])
        self.assertFalse(result['/BP:Camera']['is_root'])

    def test_missing_hierarchy_api_does_not_claim_root(self):
        class OldSDK:
            get_data = staticmethod(SubobjectLibrary.get_data)
            get_variable_name = staticmethod(SubobjectLibrary.get_variable_name)
            get_object_for_blueprint = staticmethod(SubobjectLibrary.get_object_for_blueprint)
            is_component = staticmethod(SubobjectLibrary.is_component)
            is_root_component = staticmethod(SubobjectLibrary.is_root_component)
        child = {'name': 'Camera_GEN_VARIABLE', 'component': True,
                 'object': types.SimpleNamespace(path='/BP:Camera')}
        result = fixture([child], OldSDK)
        self.assertIn('/BP:Camera', result)
        self.assertFalse(result['/BP:Camera']['hierarchy_known'])

    def test_ambiguous_parent_name_downgrades_child_to_unknown(self):
        first = {'name': 'Body_GEN_VARIABLE', 'component': True,
                 'object': types.SimpleNamespace(path='/BP:BodyA')}
        second = {'name': 'Body_GEN_VARIABLE', 'component': True,
                  'object': types.SimpleNamespace(path='/BP:BodyB')}
        child = {'name': 'Camera_GEN_VARIABLE', 'component': True,
                 'object': types.SimpleNamespace(path='/BP:Camera'), 'parent': Handle(first)}
        result = fixture([first, second, child])
        self.assertFalse(result['/BP:Camera']['hierarchy_known'])


if __name__ == '__main__':
    unittest.main()
