import json
import ast
import os
import re
import runpy
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import CONTRACT_FINGERPRINT


ROOT = Path(__file__).resolve().parents[1]
EXECUTOR = ROOT / "templates/unreal-project/Content/Python/execute_actions.py"
ACTION_FIXTURE = ROOT / "tests/fixtures/actions-v0.1.json"


class ExecutorContractTests(unittest.TestCase):
    def test_native_collision_readback_does_not_infer_missing_evidence(self):
        import math
        tree = ast.parse(EXECUTOR.read_text(encoding='utf-8'))
        node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'actor_collision_record')
        engine = types.SimpleNamespace(CollisionChannel=types.SimpleNamespace(PAWN=object()),
                                       StaticMeshEditorSubsystem=object())
        engine.get_editor_subsystem = lambda cls: types.SimpleNamespace(get_simple_collision_count=lambda mesh: 1)
        namespace = {'unreal': engine, 'math': math,
                     'vector_values': lambda v: [v.x, v.y, v.z],
                     'rotator_values': lambda v: [v.pitch, v.yaw, v.roll]}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<collision>', 'exec'), namespace)
        inspect = namespace['actor_collision_record']
        actor = types.SimpleNamespace(get_actor_enable_collision=lambda: True)
        component = types.SimpleNamespace(
            get_collision_enabled=lambda: types.SimpleNamespace(name='QUERY_AND_PHYSICS'),
            get_collision_response_to_channel=lambda channel: types.SimpleNamespace(name='BLOCK'))
        mesh = types.SimpleNamespace(get_editor_property=lambda key: types.SimpleNamespace(
            get_editor_property=lambda key: types.SimpleNamespace(name='CTF_USE_DEFAULT')))
        self.assertEqual(inspect(actor, component, mesh), {'actor_enabled': True, 'enabled': 'QUERY_AND_PHYSICS',
                         'pawn_response': 'BLOCK', 'simple_collision_count': 1, 'trace_flag': 'CTF_USE_DEFAULT'})
        engine.CollisionChannel = types.SimpleNamespace(ECC_PAWN=object())
        component.get_collision_response_to_channel = lambda channel: types.SimpleNamespace(name='ECR_BLOCK')
        self.assertEqual(inspect(actor, component, mesh)['pawn_response'], 'BLOCK')
        actor.get_actor_enable_collision = lambda: False
        component.get_collision_enabled = lambda: types.SimpleNamespace(name='NO_COLLISION')
        self.assertEqual(inspect(actor, component, None)['enabled'], 'NO_COLLISION')
        self.assertFalse(inspect(actor, component, None)['actor_enabled'])
        self.assertEqual(inspect(object(), object(), None), {})
        engine.get_editor_subsystem = lambda cls: types.SimpleNamespace(get_simple_collision_count=lambda mesh: -1)
        self.assertNotIn('simple_collision_count', inspect(actor, component, mesh))
        # A commandlet need not expose StaticMeshEditorSubsystem. Geometry is
        # still read directly from the asset's reflected BodySetup.
        vector = types.SimpleNamespace(x=1, y=2, z=3)
        rotation = types.SimpleNamespace(pitch=0, yaw=45, roll=0)
        box = types.SimpleNamespace(get_editor_property=lambda key: {
            'center': vector, 'rotation': rotation, 'x': 100, 'y': 80, 'z': 60}[key])
        geometries = {'box_elems': [box], 'sphere_elems': [], 'sphyl_elems': [], 'convex_elems': [],
                      'tapered_capsule_elems': [], 'level_set_elems': [], 'skinned_level_set_elems': []}
        aggregate = types.SimpleNamespace(get_editor_property=lambda key: geometries[key])
        mesh.get_editor_property = lambda key: types.SimpleNamespace(get_editor_property=lambda key: {
            'agg_geom': aggregate, 'collision_trace_flag': types.SimpleNamespace(name='CTF_USE_DEFAULT')}[key])
        evidence = inspect(actor, component, mesh)
        self.assertEqual(evidence['simple_collision_count'], 1)
        self.assertEqual(evidence['boxes'], [{'center': [1, 2, 3], 'rotation': [0, 45, 0], 'size': [100, 80, 60]}])
        geometries['sphere_elems'] = [object()]
        self.assertNotIn('boxes', inspect(actor, component, mesh))
        geometries.pop('sphere_elems')
        self.assertNotIn('boxes', inspect(actor, component, mesh))

    def test_level_open_loads_existing_project_map(self):
        calls = []
        active = {"path": "/Temp/Untitled_1.Untitled_1"}

        def configure(unreal):
            unreal.EditorAssetLibrary = types.SimpleNamespace(does_asset_exist=lambda path: True)
            unreal.EditorAssetLibrary.find_asset_data = lambda path: types.SimpleNamespace(
                asset_class_path=types.SimpleNamespace(asset_name="World"))
            unreal.EditorLoadingAndSavingUtils = types.SimpleNamespace(
                get_dirty_map_packages=lambda: [], get_dirty_content_packages=lambda: [])
            unreal.UnrealEditorSubsystem = object()
            unreal.LevelEditorSubsystem = object()
            unreal.get_editor_subsystem = lambda cls: (
                types.SimpleNamespace(get_editor_world=lambda: types.SimpleNamespace(
                    get_path_name=lambda: active["path"])) if cls is unreal.UnrealEditorSubsystem
                else types.SimpleNamespace(load_level=lambda path: calls.append(("load", path)) or active.update(path=path + ".Race") or True,
                                           new_level_from_template=lambda *args: calls.append(("new", args)) or True))

        result = self.run_document({"commands": [{"id": "open", "action": "level.open",
            "arguments": {"level": "/Game/Maps/Race.Race"}}]}, configure)
        self.assertTrue(result["success"], result)
        self.assertEqual(calls, [("load", "/Game/Maps/Race")])
        self.assertEqual(result["commands"][0]["data"], {"world": "/Game/Maps/Race.Race", "created": False})

    def test_level_open_creates_project_map_from_engine_template(self):
        calls = []

        def configure(unreal):
            unreal.EditorAssetLibrary = types.SimpleNamespace(does_asset_exist=lambda path: False,
                find_asset_data=lambda path: types.SimpleNamespace(
                    asset_class_path=types.SimpleNamespace(asset_name="World")))
            unreal.EditorLoadingAndSavingUtils = types.SimpleNamespace(
                get_dirty_map_packages=lambda: [], get_dirty_content_packages=lambda: [])
            unreal.UnrealEditorSubsystem = object()
            unreal.LevelEditorSubsystem = object()
            unreal.get_editor_subsystem = lambda cls: (
                types.SimpleNamespace(get_editor_world=lambda: types.SimpleNamespace(
                    get_path_name=lambda: "/Game/Maps/Race.Race")) if cls is unreal.UnrealEditorSubsystem
                else types.SimpleNamespace(load_level=lambda path: calls.append(("load", path)) or True,
                    new_level_from_template=lambda path, template: calls.append(("new", path, template)) or True))

        result = self.run_document({"commands": [{"id": "open", "action": "level.open",
            "arguments": {"level": "/Game/Maps/Race", "template": "/Engine/Maps/Templates/Template_Default.Template_Default"}}]}, configure)
        self.assertTrue(result["success"], result)
        self.assertEqual(calls, [("new", "/Game/Maps/Race", "/Engine/Maps/Templates/Template_Default")])
        self.assertEqual(result["commands"][0]["data"], {"world": "/Game/Maps/Race.Race", "created": True})

    def test_level_open_refuses_dirty_world_and_existing_template_destination(self):
        for case in ("dirty", "exists"):
            with self.subTest(case=case):
                calls = []
                def configure(unreal):
                    unreal.EditorAssetLibrary = types.SimpleNamespace(
                        does_asset_exist=lambda path: case == "exists",
                        find_asset_data=lambda path: types.SimpleNamespace(
                            asset_class_path=types.SimpleNamespace(asset_name="World")))
                    unreal.EditorLoadingAndSavingUtils = types.SimpleNamespace(
                        get_dirty_map_packages=lambda: [types.SimpleNamespace(get_name=lambda: "/Game/Maps/Current")] if case == "dirty" else [],
                        get_dirty_content_packages=lambda: [])
                    unreal.UnrealEditorSubsystem = object()
                    unreal.LevelEditorSubsystem = object()
                    unreal.get_editor_subsystem = lambda cls: (
                        types.SimpleNamespace(get_editor_world=lambda: types.SimpleNamespace(
                            get_path_name=lambda: "/Game/Maps/Current.Current")) if cls is unreal.UnrealEditorSubsystem
                        else types.SimpleNamespace(load_level=lambda path: calls.append(("load", path)),
                            new_level_from_template=lambda *args: calls.append(("new", args))))
                result = self.run_document({"commands": [{"id": "open", "action": "level.open",
                    "arguments": {"level": "/Game/Maps/Race", "template": "/Engine/Maps/Templates/Template_Default"}}]}, configure)
                self.assertFalse(result["success"], result)
                self.assertEqual(calls, [])

    def test_raycast_reads_editor_world_without_changing_scene(self):
        for case in ('hit', 'miss', 'nonblocking', 'no_actor', 'no_world'):
            with self.subTest(case=case):
                calls = []
                world = object()
                def vector(x, y, z):
                    return types.SimpleNamespace(x=x, y=y, z=z)
                actor = types.SimpleNamespace(get_path_name=lambda: '/Game/Test.Test:PersistentLevel.Ground',
                                              get_actor_label=lambda: 'Ground')
                def trace(*args):
                    calls.append(args)
                    return None if case == 'miss' else types.SimpleNamespace(to_tuple=break_result)
                def break_result():
                    return (case != 'nonblocking', False, 0.5, 50.0, vector(0, 0, 0),
                            vector(1, 2, 3), vector(0, 0, 1), vector(0, 0, 1), None,
                            None if case == 'no_actor' else actor)
                def configure(unreal):
                    unreal.Vector = vector
                    unreal.UnrealEditorSubsystem = object()
                    subsystem = types.SimpleNamespace(get_editor_world=lambda: None if case == 'no_world' else world)
                    unreal.get_editor_subsystem = lambda cls: subsystem
                    unreal.TraceTypeQuery = types.SimpleNamespace(TRACE_TYPE_QUERY1='visibility')
                    unreal.DrawDebugTrace = types.SimpleNamespace(NONE='none')
                    unreal.SystemLibrary = types.SimpleNamespace(line_trace_single=trace)
                result = self.run_document({'commands': [
                    {'id': 'trace', 'action': 'level.raycast',
                     'arguments': {'start': [1, 2, 53], 'end': [1, 2, -47], 'trace_complex': True}}
                ]}, configure)
                self.assertEqual(result['changed_objects'], [])
                if case == 'no_world':
                    self.assertFalse(result['success'])
                    self.assertEqual(calls, [])
                    continue
                self.assertTrue(result['success'], result)
                self.assertEqual(calls, [(world, vector(1, 2, 53), vector(1, 2, -47),
                                          'visibility', True, [], 'none', True)])
                data = result['commands'][0]['data']
                if case in ('miss', 'nonblocking'):
                    self.assertEqual(data, {'hit': False})
                else:
                    self.assertTrue(data['hit'])
                    self.assertEqual(data['location'], [1, 2, 3])
                    self.assertEqual(data['normal'], [0, 0, 1])
                    self.assertEqual(data['distance'], 50.0)
                    if case == 'no_actor':
                        self.assertNotIn('actor_path', data)
                    else:
                        self.assertEqual(data['actor_label'], 'Ground')
                        self.assertEqual(data['actor_path'], actor.get_path_name())

    def test_primitive_material_is_validated_before_spawn_and_visible_to_inspection(self):
        path = "/Game/Aurora/Materials/M_Titanium.M_Titanium"
        for case in ('valid', 'wrong_type', 'missing'):
            valid = case == 'valid'
            with self.subTest(case=case):
                actors, spawned = [], []
                class MaterialInterface:
                    def get_path_name(self):
                        return path
                material = MaterialInterface() if valid else (None if case == 'missing' else object())
                slots = [None]
                component = types.SimpleNamespace(
                    get_editor_property=lambda name: None,
                    get_num_materials=lambda: len(slots),
                    get_material=lambda index: slots[index],
                    set_material=lambda index, value: slots.__setitem__(index, value),
                )
                vector = types.SimpleNamespace(x=0, y=0, z=0)
                rotation = types.SimpleNamespace(pitch=0, yaw=0, roll=0)
                actor = types.SimpleNamespace(
                    label="Platform", get_name=lambda: "Platform",
                    get_actor_label=lambda: actor.label,
                    set_actor_label=lambda value: setattr(actor, "label", value),
                    get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.StaticMeshActor"),
                    get_path_name=lambda: "/Game/Test.Test:PersistentLevel.Platform",
                    set_actor_scale3d=lambda value: None, get_actor_scale3d=lambda: vector,
                    get_actor_location=lambda: vector, get_actor_rotation=lambda: rotation,
                    is_hidden_ed=lambda: False, tags=[], static_mesh_component=component,
                )
                def spawn(*args):
                    spawned.append(args)
                    actors.append(actor)
                    return actor
                def configure(unreal):
                    unreal.ScopedEditorTransaction = lambda name: types.SimpleNamespace(cancel=lambda: None)
                    unreal.MaterialInterface = MaterialInterface
                    unreal.load_asset = lambda asset: material if asset == path else types.SimpleNamespace(
                        get_path_name=lambda: asset,
                        get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.StaticMesh"))
                    unreal.Vector = lambda x, y, z: vector
                    unreal.Rotator = lambda **kwargs: rotation
                    unreal.EditorActorSubsystem = object()
                    subsystem = types.SimpleNamespace(get_all_level_actors=lambda: actors, spawn_actor_from_object=spawn)
                    unreal.get_editor_subsystem = lambda cls: subsystem
                result = self.run_document({"commands": [
                    {"id": "create", "action": "level.create_primitive",
                     "arguments": {"shape": "cylinder", "actor_label": "Platform", "material": path}},
                    {"id": "inspect", "action": "level.inspect", "depends_on": ["create"],
                     "arguments": {"actor_label": "Platform"}},
                ]}, configure)
                self.assertEqual(result["success"], valid, result)
                self.assertEqual(bool(spawned), valid, result)
                if valid:
                    self.assertIs(slots[0], material)
                    self.assertEqual(result["commands"][1]["data"]["actors"][0]["material"], path)
                else:
                    self.assertEqual(result["changed_objects"], [])

    def test_level_inspect_reports_material_paths_for_each_mesh_slot(self):
        vector = types.SimpleNamespace(x=0, y=0, z=0)
        rotation = types.SimpleNamespace(pitch=0, yaw=0, roll=0)
        titanium = types.SimpleNamespace(get_path_name=lambda: "/Game/Aurora/Materials/M_Titanium.M_Titanium")
        steel = types.SimpleNamespace(get_path_name=lambda: "/Game/Aurora/Materials/M_Steel.M_Steel")
        slots = [titanium, None, steel]
        component = types.SimpleNamespace(
            get_editor_property=lambda name: None,
            get_num_materials=lambda: len(slots),
            get_material=lambda index: slots[index],
        )
        actor = types.SimpleNamespace(
            get_name=lambda: "Platform",
            get_actor_label=lambda: "Aurora_Reactor",
            get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.StaticMeshActor"),
            get_path_name=lambda: "/Game/Test.Test:PersistentLevel.Platform",
            get_actor_location=lambda: vector,
            get_actor_rotation=lambda: rotation,
            get_actor_scale3d=lambda: vector,
            is_hidden_ed=lambda: False,
            get_editor_property=lambda name: {'hidden': True}[name],
            tags=[],
            static_mesh_component=component,
        )

        def configure(unreal):
            subsystem = types.SimpleNamespace(get_all_level_actors=lambda: [actor])
            unreal.EditorActorSubsystem = object()
            unreal.get_editor_subsystem = lambda cls: subsystem

        result = self.run_document({"commands": [
            {"id": "inspect", "action": "level.inspect", "arguments": {"actor_label": "Aurora_Reactor"}}
        ]}, configure)
        self.assertTrue(result["success"], result)
        record = result["commands"][0]["data"]["actors"][0]
        self.assertTrue(record['hidden'])
        self.assertFalse(record['editor_hidden'])
        self.assertEqual(record["material"], titanium.get_path_name())
        self.assertEqual(record["materials"], [titanium.get_path_name(), None, steel.get_path_name()])

    def test_play_sublevel_lookup_requires_unique_exact_path_in_current_world(self):
        names = {"object_path", "editor_world_path", "find_play_actor", "require", "HarnessError"}
        nodes = [node for node in ast.parse(EXECUTOR.read_text(encoding="utf-8")).body
                 if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and node.name in names]
        world = types.SimpleNamespace(get_path_name=lambda: "/Game/UEDPIE_0_Main.Main")
        actor = types.SimpleNamespace(get_path_name=lambda: "/Game/UEDPIE_0_Sub.Sub:PersistentLevel.Trigger")
        actors = [actor]
        def loaded(current, actor_type):
            self.assertIs(current, world)
            return actors
        fake = types.SimpleNamespace(Actor=object, GameplayStatics=types.SimpleNamespace(get_all_actors_of_class=loaded))
        namespace = {"unreal": fake, "re": re}
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(EXECUTOR), "exec"), namespace)
        find = namespace["find_play_actor"]
        selector = {"actor_path": "/Game/Sub.Sub:PersistentLevel.Trigger"}
        self.assertIs(find(world, selector), actor)
        with self.assertRaisesRegex(RuntimeError, "outside"):
            find(world, {"actor_path": "/Game/Other.Other:PersistentLevel.Trigger"})
        actors.append(actor)
        with self.assertRaisesRegex(RuntimeError, "Ambiguous"):
            find(world, selector)

    def test_runtime_advertises_the_same_fingerprint_in_both_discovery_replies(self):
        def configure(fake):
            fake.SystemLibrary = types.SimpleNamespace(get_engine_version=lambda: '5.8')

        result = self.run_document({'commands': [
            {'id': 'caps', 'action': 'system.capabilities'},
            {'id': 'describe', 'action': 'system.describe_actions'},
        ]}, configure)
        self.assertTrue(result['success'], result)
        self.assertEqual([command['data']['contract_fingerprint'] for command in result['commands']],
                         [CONTRACT_FINGERPRINT, CONTRACT_FINGERPRINT])

    def test_result_publication_retries_same_response_after_sharing_violation(self):
        replace = os.replace
        attempts = []

        def transient_replace(source, target):
            if Path(target).name == 'result.json':
                attempts.append(Path(source).read_bytes())
                if len(attempts) <= 2:
                    raise PermissionError('Temporary sharing violation')
            return replace(source, target)

        with patch.object(os, 'replace', side_effect=transient_replace):
            result = self.run_document({'run_id': 'retry-same-result', 'commands': []}, lambda _: None)
        self.assertTrue(result['success'])
        self.assertEqual(result['run_id'], 'retry-same-result')
        self.assertEqual(len(attempts), 3)
        self.assertEqual(len(set(attempts)), 1)

    def test_actor_setter_failure_keeps_potentially_changed_actor(self):
        path = "/Game/Test/Test.Test:PersistentLevel.Target"
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        for action, arguments in (
            ("level.set_actor_transform", {"transform": {"location": [1, 2, 3], "scale": [2, 2, 2]}}),
            ("level.set_actor_property", {"property": "hidden", "value": True}),
        ):
            with self.subTest(action=action):
                applied = []
                def fail_after_write(*values):
                    applied.append(values)
                    raise RuntimeError("native setter failed after writing")
                def configure(fake):
                    fake.ScopedEditorTransaction = Transaction
                    fake.Vector = lambda x, y, z: types.SimpleNamespace(x=x, y=y, z=z)
                    fake.Rotator = lambda **values: types.SimpleNamespace(**values)
                    actor = types.SimpleNamespace(
                        get_name=lambda: "Target",
                        get_path_name=lambda: path,
                        get_actor_location=lambda: fake.Vector(0, 0, 0),
                        get_actor_rotation=lambda: fake.Rotator(pitch=0, yaw=0, roll=0),
                        get_actor_scale3d=lambda: fake.Vector(1, 1, 1),
                        set_actor_location_and_rotation=lambda *values: applied.append(values),
                        set_actor_scale3d=fail_after_write,
                        set_editor_property=fail_after_write,
                    )
                    fake.EditorActorSubsystem = object()
                    fake.get_editor_subsystem = lambda subsystem: types.SimpleNamespace(get_all_level_actors=lambda: [actor])
                result = self.run_document({"commands": [{"id": "edit", "action": action,
                    "arguments": {"actor_name": "Target", **arguments}}]}, configure)
                self.assertTrue(applied)
                self.assertFalse(result["success"])
                self.assertTrue(result["partial_changes"])
                self.assertEqual(result["changed_objects"], [path])
                self.assertEqual(result["commands"][0]["changed_objects"], [path])
                self.assertEqual(result["commands"][0]["error"], "native setter failed after writing")

    def test_actor_property_preflight_failure_has_no_changed_objects(self):
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.ScopedEditorTransaction = Transaction
            fake.EditorActorSubsystem = object()
            actor = types.SimpleNamespace(get_name=lambda: "Target")
            fake.get_editor_subsystem = lambda subsystem: types.SimpleNamespace(get_all_level_actors=lambda: [actor])
        result = self.run_document({"commands": [{"id": "edit", "action": "level.set_actor_property",
            "arguments": {"actor_name": "Target", "property": "invalid-name", "value": True}}]}, configure)
        self.assertFalse(result["success"])
        self.assertIn("Invalid Unreal name", result["commands"][0]["error"])
        self.assertEqual(result["changed_objects"], [])

    def test_actor_property_requires_all_supplied_identity_fields(self):
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        for selectors, expected_success in (
            ({"actor_name": "Target", "actor_label": "Other"}, False),
            ({"actor_name": "Other", "actor_label": "Displayed"}, False),
            ({"actor_name": "Target", "actor_label": "Displayed"}, True),
            ({"actor_name": "Target"}, True),
            ({"actor_label": "Displayed"}, True),
        ):
            with self.subTest(selectors=selectors):
                applied = []
                def configure(fake):
                    fake.ScopedEditorTransaction = Transaction
                    fake.EditorActorSubsystem = object()
                    actor = types.SimpleNamespace(
                        get_name=lambda: "Target", get_actor_label=lambda: "Displayed",
                        get_path_name=lambda: "/Game/Test.Test:PersistentLevel.Target",
                        set_editor_property=lambda *values: applied.append(values))
                    fake.get_editor_subsystem = lambda subsystem: types.SimpleNamespace(get_all_level_actors=lambda: [actor])
                result = self.run_document({"commands": [{"id": "edit", "action": "level.set_actor_property",
                    "arguments": {**selectors, "property": "hidden", "value": True}}]}, configure)
                self.assertEqual(result["success"], expected_success, result)
                self.assertEqual(bool(applied), expected_success)
                self.assertEqual(bool(result["changed_objects"]), expected_success)

    def test_spawn_conflict_modes_require_all_supplied_identity_fields(self):
        class_path = "/Script/Engine.Actor"
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        for mode in ("fail", "reuse", "update"):
            for selectors, matches in (
                ({"actor_name": "Target", "actor_label": "Other"}, False),
                ({"actor_name": "Other", "actor_label": "Displayed"}, False),
                ({"actor_name": "Target", "actor_label": "Displayed"}, True),
                ({"actor_name": "Target"}, True),
                ({"actor_label": "Displayed"}, True),
            ):
                with self.subTest(mode=mode, selectors=selectors):
                    applied = []
                    def configure(fake):
                        fake.ScopedEditorTransaction = Transaction
                        fake.Vector = lambda x, y, z: types.SimpleNamespace(x=x, y=y, z=z)
                        fake.Rotator = lambda **values: types.SimpleNamespace(**values)
                        fake.EditorActorSubsystem = object()
                        fake.load_class = lambda *args: object()
                        actor = types.SimpleNamespace(
                            get_name=lambda: "Target", get_actor_label=lambda: "Displayed",
                            get_path_name=lambda: "/Game/Test.Test:PersistentLevel.Target",
                            get_class=lambda: types.SimpleNamespace(get_path_name=lambda: class_path),
                            set_actor_location_and_rotation=lambda *values: applied.append(values),
                            set_actor_scale3d=lambda *values: applied.append(values))
                        fake.get_editor_subsystem = lambda subsystem: types.SimpleNamespace(
                            get_all_level_actors=lambda: [actor],
                            spawn_actor_from_class=lambda *values: applied.append(values))
                    result = self.run_document({"commands": [{"id": "spawn", "action": "level.spawn_actor",
                        "arguments": {**selectors, "class": class_path, "conflict_mode": mode}}]}, configure)
                    expected_success = matches and mode != "fail"
                    self.assertEqual(result["success"], expected_success, result)
                    self.assertEqual(bool(applied), expected_success and mode == "update")
                    self.assertEqual(bool(result["changed_objects"]), expected_success and mode == "update")
                    if not expected_success:
                        self.assertEqual(result["commands"][0]["error_code"], "conflict")

    def test_native_graph_failure_keeps_potentially_touched_blueprint(self):
        bp = "/Game/Test/BP_Test.BP_Test"
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        for response in ('{"success": false, "error": "native failed"}', 'bad native JSON'):
            def configure(fake):
                fake.ScopedEditorTransaction = Transaction
                fake.Vector2D = lambda x, y: (x, y)
                fake.UnrealCodexGraphLibrary = types.SimpleNamespace(add_node=lambda *args: response)
            result = self.run_document({"commands": [{"id": "node", "action": "blueprint.graph.add_node",
                "arguments": {"blueprint": bp, "node_id": "first", "node": {"kind": "sequence"}}}]}, configure)
            self.assertFalse(result["success"])
            self.assertEqual(result["changed_objects"], [bp])
            self.assertEqual(result["commands"][0]["changed_objects"], [bp])

    def test_graph_aliases_are_initialized_and_resolved_by_full_executor(self):
        connected = []
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.ScopedEditorTransaction = Transaction
            fake.Vector2D = lambda x, y: (x, y)
            fake.UnrealCodexGraphLibrary = types.SimpleNamespace(
                add_node=lambda bp, graph, kind, spec, pos: json.dumps({"success": True, "node_guid": "guid-" + kind}),
                connect_pins=lambda *args: connected.append(args) or json.dumps({"success": True}))
        bp = "/Game/Test/BP_Test.BP_Test"
        commands = [
            {"id": "a", "action": "blueprint.graph.add_node", "arguments": {"blueprint": bp, "node_id": "first", "node": {"kind": "sequence"}}},
            {"id": "b", "action": "blueprint.graph.add_node", "arguments": {"blueprint": bp, "node_id": "second", "node": {"kind": "branch"}}},
            {"id": "wire", "action": "blueprint.graph.connect", "depends_on": ["a", "b"], "arguments": {"blueprint": bp, "from": {"node": "first", "pin": "then_0"}, "to": {"node": "second", "pin": "execute"}}},
        ]
        result = self.run_document({"commands": commands}, configure)
        self.assertTrue(result["success"], result)
        self.assertEqual(connected[0][2:6], ("guid-sequence", "then_0", "guid-branch", "execute"))

    def test_package_disk_check_uses_project_content_and_rejects_escape_paths(self):
        node = next(node for node in ast.parse(EXECUTOR.read_text(encoding="utf-8")).body if isinstance(node, ast.FunctionDef) and node.name == "package_file_exists")
        with tempfile.TemporaryDirectory() as directory:
            content = Path(directory) / "Content"
            python_dir = content / "Python"
            python_dir.mkdir(parents=True)
            (content / "M_Test.uasset").write_bytes(b"fixture")
            namespace = {"os": os, "SCRIPT_DIR": str(python_dir)}
            exec(compile(ast.Module(body=[node], type_ignores=[]), str(EXECUTOR), "exec"), namespace)
            exists = namespace["package_file_exists"]
            self.assertTrue(exists("/Game/M_Test"))
            self.assertFalse(exists("/Game/M_Missing"))
            self.assertFalse(exists("/Game/../M_Test"))
            self.assertFalse(exists("/Game/C:\\M_Test"))
            self.assertFalse(exists("/Game//outside/M_Test"))

    def test_iterative_agent_uses_real_executor_for_research_and_acceptance(self):
        from unittest.mock import patch
        from unreal_harness.session.agent import TaskAgent
        from unreal_harness.unreal.planner import OpenAICompatiblePlanner
        folders = {"/Game"}
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.SystemLibrary = types.SimpleNamespace(get_engine_version=lambda: "5.8")
            fake.ScopedEditorTransaction = Transaction
            fake.EditorAssetLibrary = types.SimpleNamespace(does_directory_exist=lambda path: path in folders,
                make_directory=lambda path: folders.add(path) or True, list_assets=lambda *args: [])
        owner = self
        class Transport:
            def submit(self, document, **kwargs):
                return owner.run_document(document, configure)
        research = {"status": "act", "reason": "inspect folders", "commands": [{"id": "read", "action": "content.list", "arguments": {"path": "/Game"}}]}
        preparation = {"status": "ready", "goal": "create requested folder", "criteria": [{"id": "folder", "description": "Folder exists",
            "command": {"id": "check", "action": "content.list", "arguments": {"path": "/Game/Loop"}}, "path": "directory_exists", "operator": "equals", "value": True}]}
        create = {"status": "act", "reason": "create folder", "commands": [{"id": "create", "action": "content.create_folder", "arguments": {"path": "/Game/Loop"}}]}
        finish = {"status": "finish", "reason": "check outcome", "commands": []}
        def response(value):
            return {"choices": [{"message": {"content": json.dumps(value)}}]}
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model="test")
        with patch.object(planner, "_select_actions", return_value={"content.list", "content.create_folder"}), patch.object(planner, "_request", side_effect=[response(research), response(preparation), response(create), response(finish)]):
            result = TaskAgent(Transport(), planner).run("create /Game/Loop")
        self.assertTrue(result["success"], result)
        self.assertIn("/Game/Loop", folders)

    def test_auto_save_persists_each_success_and_skips_existing_dirty_packages(self):
        manual = '/Game/Existing'
        dirty = {manual}
        operations = []

        def configure(unreal):
            def create(path):
                operations.append(('create', path))
                dirty.add(path)
                return path != '/Game/Failed'

            def save(packages, only_dirty):
                names = [package.get_name() for package in packages]
                operations.append(('save', names))
                dirty.difference_update(names)
                return True

            unreal.EditorAssetLibrary = types.SimpleNamespace(
                does_directory_exist=lambda path: False, make_directory=create)
            unreal.ScopedEditorTransaction = lambda title: types.SimpleNamespace(cancel=lambda: None)
            unreal.EditorLoadingAndSavingUtils = types.SimpleNamespace(
                get_dirty_content_packages=lambda: [types.SimpleNamespace(get_name=lambda name=name: name) for name in dirty],
                get_dirty_map_packages=lambda: [], save_packages=save)

        result = self.run_document({'auto_save': True, 'commands': [
            {'id': 'create_' + name, 'action': 'content.create_folder', 'arguments': {'path': '/Game/' + name}}
            for name in ('First', 'Second', 'Failed', 'Blocked')
        ]}, configure)
        self.assertEqual(operations, [('create', '/Game/First'), ('save', ['/Game/First']),
                                      ('create', '/Game/Second'), ('save', ['/Game/Second']),
                                      ('create', '/Game/Failed')])
        self.assertEqual(result['commands'][0]['auto_saved_packages'], ['/Game/First'])
        self.assertFalse(result['success'])
        self.assertEqual(dirty, {manual, '/Game/Failed'})

    def test_save_only_selected_asset_and_check_native_failure(self):
        selected = types.SimpleNamespace(get_path_name=lambda: "/Game/Test/A.A")
        for native_success in (True, False):
            with self.subTest(native_success=native_success):
                saved = []
                class Transaction:
                    def __init__(self, title): pass
                    def cancel(self): pass
                def configure(fake):
                    fake.ScopedEditorTransaction = Transaction
                    fake.load_asset = lambda path: selected
                    fake.EditorAssetLibrary = types.SimpleNamespace(
                        save_loaded_asset=lambda asset, dirty: saved.append(asset) or native_success)
                result = self.run_document({"commands": [{"id": "save", "action": "asset.save", "arguments": {"assets": ["/Game/Test/A.A"]}}]}, configure)
                self.assertEqual(saved, [selected])
                self.assertEqual(result["success"], native_success)
                if not native_success:
                    self.assertEqual(result["commands"][0]["error_code"], "save_failed")

    def test_missing_creation_arguments_stop_entire_batch_before_mutation(self):
        touched = []
        def configure(fake):
            fake.EditorAssetLibrary = types.SimpleNamespace(make_directory=lambda path: touched.append(path))
        result = self.run_document({"format_version": "1.0", "commands": [
            {"id": "folder", "action": "content.create_folder", "arguments": {"path": "/Game/Test"}},
            {"id": "invalid", "action": "blueprint.create", "arguments": {"name": "BP_Test"}},
        ]}, configure)
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "missing_argument")
        self.assertEqual(touched, [])
        self.assertEqual(result["changed_objects"], [])

    def test_save_and_unrelated_mutations_blocked_after_failure(self):
        saved = []
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.ScopedEditorTransaction = Transaction
            fake.EditorAssetLibrary = types.SimpleNamespace(
                does_directory_exist=lambda path: False,
                make_directory=lambda path: False,
                save_loaded_asset=lambda *args: saved.append(args))
        result = self.run_document({"format_version": "1.0", "commands": [
            {"id": "failed", "action": "content.create_folder", "arguments": {"path": "/Game/Test"}},
            {"id": "save", "action": "asset.save", "arguments": {"assets": ["/Game/Test/A.A"]}},
            {"id": "other", "action": "content.create_folder", "arguments": {"path": "/Game/Other"}},
        ]}, configure)
        self.assertFalse(result["success"])
        self.assertEqual(result["commands"][1]["error_code"], "execution_blocked")
        self.assertTrue(result["commands"][2]["skipped"])
        self.assertEqual(saved, [])

    def test_agent_model_repair_execute_and_read_back_using_real_executor(self):
        from unittest.mock import patch
        from unreal_harness.execution.single_pass import AgentRun
        from unreal_harness.unreal.planner import OpenAICompatiblePlanner
        folders = set()
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.SystemLibrary = types.SimpleNamespace(get_engine_version=lambda: "5.8")
            fake.ScopedEditorTransaction = Transaction
            fake.EditorAssetLibrary = types.SimpleNamespace(
                does_directory_exist=lambda path: path in folders,
                make_directory=lambda path: folders.add(path) or True,
                list_assets=lambda *args: [])
        owner = self
        class Transport:
            def submit(self, doc):
                return owner.run_document(dict(doc, format_version="1.0"), configure)
        good = {"commands": [{"id": "create", "action": "content.create_folder", "arguments": {"path": "/Game/Checked"}}]}
        bad = {"commands": [{"id": "create", "action": "content.create_folder", "arguments": {}}]}
        def response(plan):
            return {"choices": [{"message": {"content": json.dumps(plan)}}]}
        planner = OpenAICompatiblePlanner(profile={'fast_path': False, 'probe_schema': False}, model="test")
        with patch.object(planner, "_request", side_effect=[response({"outcome": "editor_result", "actions": ["content.create_folder"]}), response(bad), response(good)]):
            result = AgentRun(Transport(), planner).run("create folder")
        self.assertTrue(result["success"], result)
        self.assertEqual(result["phase"], "verify")
        self.assertEqual(folders, {"/Game/Checked"})

    def run_document(self, document, configure_unreal=None):
        with tempfile.TemporaryDirectory(prefix="unreal-codex-executor-") as directory:
            root = Path(directory)
            shutil.copy2(EXECUTOR, root / "execute_actions.py")
            shutil.copy2(ROOT / "unreal_harness/unreal/contracts/action_contract.py", root / "action_contract.py")
            (root / "actions.json").write_text(json.dumps(document), encoding="utf-8")
            fake_unreal = types.ModuleType("unreal")
            fake_unreal.log = lambda message: None
            fake_unreal.log_error = lambda message: None
            if configure_unreal:
                configure_unreal(fake_unreal)
            previous = sys.modules.get("unreal")
            sys.modules["unreal"] = fake_unreal
            try:
                runpy.run_path(str(root / "execute_actions.py"), run_name="__main__")
            finally:
                if previous is None:
                    del sys.modules["unreal"]
                else:
                    sys.modules["unreal"] = previous
            return json.loads((root / "result.json").read_text(encoding="utf-8"))

    def test_asset_search_by_blueprint_ancestry_filters_before_pagination(self):
        filters = []

        def configure(unreal):
            def find_blueprints(asset_filter):
                filters.append(asset_filter)
                class_path = types.SimpleNamespace(package_name='/Script/Engine', asset_name='Blueprint')
                return [types.SimpleNamespace(package_name=f'/Game/Actors/{name}', asset_name=name,
                        asset_class_path=class_path) for name in ('PawnZ', 'Other', 'PawnA')]

            unreal.ARFilter = types.SimpleNamespace
            unreal.TopLevelAssetPath = lambda package, name: (package, name)
            unreal.AssetRegistryHelpers = types.SimpleNamespace(get_asset_registry=object,
                                                               get_blueprint_assets=find_blueprints)

        result = self.run_document({'format_version': '1.0', 'commands': [
            {'id': 'search', 'action': 'asset.search', 'arguments': {
                'path': '/Game/Actors', 'recursive': False, 'query': 'pawn', 'class': 'Blueprint',
                'blueprint_parent': '/Script/Engine.Pawn', 'offset': 1, 'limit': 1}},
        ]}, configure)

        self.assertTrue(result['success'], result)
        self.assertEqual(vars(filters[0]), {'package_paths': ['/Game/Actors'], 'recursive_paths': False,
                                          'class_paths': [('/Script/Engine', 'Pawn')], 'recursive_classes': True})
        data = result['commands'][0]['data']
        self.assertEqual(data['total'], 2)
        self.assertEqual([asset['path'] for asset in data['assets']], ['/Game/Actors/PawnZ.PawnZ'])
        self.assertEqual(data['assets'][0]['class'], '/Script/Engine.Blueprint')
        self.assertFalse(data['has_more'])
        self.assertEqual(result['changed_objects'], [])

    def test_gameplay_override_rejects_stale_observation(self):
        changes = []
        world_path = '/Game/Maps/Arena.Arena'
        existing = '/Game/Modes/BP_Existing.BP_Existing_C'
        desired = '/Game/Modes/BP_New.BP_New_C'

        def configure(unreal):
            current = types.SimpleNamespace(get_path_name=lambda: existing)
            settings = types.SimpleNamespace(get_editor_property=lambda name: current,
                                             set_editor_property=lambda *args: changes.append(args))
            world = types.SimpleNamespace(get_path_name=lambda: world_path, get_world_settings=lambda: settings)
            editor = types.SimpleNamespace(get_editor_world=lambda: world, get_game_world=lambda: None)
            unreal.UnrealEditorSubsystem = object()
            unreal.get_editor_subsystem = lambda cls: editor
            unreal.ScopedEditorTransaction = lambda name: types.SimpleNamespace(cancel=lambda: None)

        result = self.run_document({'format_version': '1.0', 'commands': [
            {'id': 'stale', 'action': 'gameplay.set_mode',
             'arguments': {'world': world_path, 'expected_mode': None, 'game_mode': desired}},
        ]}, configure)

        self.assertFalse(result['success'], result)
        self.assertEqual(result['commands'][0]['error_code'], 'game_mode_conflict')
        self.assertEqual(result['changed_objects'], [])
        self.assertEqual(changes, [])

    def test_result_preserves_submitted_run_id(self):
        run_id = "smoke-run-123"
        result = self.run_document(
            {
                "format_version": "1.0",
                "run_id": run_id,
                "dry_run": True,
                "commands": [],
            }
        )
        self.assertEqual(result["run_id"], run_id)

    def test_dry_run_validates_without_unreal_calls(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "dry_run": True,
                "commands": [
                    {
                        "id": "inspect",
                        "action": "level.inspect",
                        "arguments": {"limit": 10},
                    },
                    {
                        "id": "save",
                        "action": "project.save",
                        "depends_on": ["inspect"],
                        "arguments": {},
                    },
                ],
            }
        )
        self.assertTrue(result["success"])
        self.assertTrue(result["dry_run"])
        self.assertEqual([item["id"] for item in result["plan"]], ["inspect", "save"])
        self.assertFalse(result["plan"][0]["mutating"])
        self.assertEqual(result["changed_objects"], [])

    def test_dry_run_structure_is_deterministic(self):
        document = {
            "format_version": "1.0",
            "dry_run": True,
            "commands": [
                {"id": "capabilities", "action": "system.capabilities", "arguments": {}},
                {"id": "inspect", "action": "level.inspect", "arguments": {"limit": 10}},
            ],
        }
        first = self.run_document(document)
        second = self.run_document(document)
        for result in (first, second):
            result.pop("run_id")
            result.pop("started_at")
            result.pop("finished_at")
            result.pop("audit_path")
        self.assertEqual(first, second)

    def test_duplicate_ids_fail_before_execution(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [
                    {"id": "same", "action": "level.inspect", "arguments": {}},
                    {"id": "same", "action": "level.inspect", "arguments": {}},
                ],
            }
        )
        self.assertFalse(result["success"])
        self.assertIn("Duplicate command id", result["errors"][0]["message"])
        self.assertEqual(result["errors"][0]["code"], "duplicate_command_id")
        self.assertEqual(result["changed_objects"], [])

    def test_forward_dependency_fails_before_execution(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [
                    {
                        "id": "first",
                        "action": "project.save",
                        "depends_on": ["later"],
                        "arguments": {},
                    },
                    {"id": "later", "action": "level.inspect", "arguments": {}},
                ],
            }
        )
        self.assertFalse(result["success"])
        self.assertIn("Dependencies must refer to earlier commands", result["errors"][0]["message"])
        self.assertEqual(result["errors"][0]["code"], "invalid_dependencies")

    def test_all_documented_actions_have_a_dry_run_fixture(self):
        actions = json.loads(ACTION_FIXTURE.read_text(encoding="utf-8"))
        document = {
            "format_version": "1.0",
            "dry_run": True,
            "commands": [
                {"id": "fixture_{}".format(index), "action": action, "arguments": arguments}
                for index, (action, arguments) in enumerate(actions.items())
            ],
        }
        def configure(fake):
            fake.load_asset = lambda path: None
            fake.BlueprintEditorLibrary = types.SimpleNamespace(
                get_basic_type_by_name=lambda name: types.SimpleNamespace(export_text=lambda: name))
        result = self.run_document(document, configure)
        self.assertTrue(result["success"])
        self.assertEqual(len(result["plan"]), 39)
        self.assertEqual({item["action"] for item in result["plan"]}, set(actions))

    def test_content_list_normalizes_unreal_array_values_to_strings(self):
        class UnrealPath:
            def __str__(self):
                return "/Game/Test/BP_Test.BP_Test"

        def configure(fake_unreal):
            fake_unreal.EditorAssetLibrary = types.SimpleNamespace(
                does_directory_exist=lambda path: True,
                list_assets=lambda path, recursive, include_folder: [UnrealPath()]
            )

        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [
                    {
                        "id": "list",
                        "action": "content.list",
                        "arguments": {"path": "/Game/Test", "limit": 10},
                    }
                ],
            },
            configure,
        )
        self.assertTrue(result["success"])
        self.assertEqual(
            result["commands"][0]["data"]["assets"],
            ["/Game/Test/BP_Test.BP_Test"],
        )

    def test_blueprint_compile_reports_unreal_compile_error(self):
        class Blueprint:
            def get_editor_property(self, name):
                self.assert_status_property(name)
                return "error"

            @staticmethod
            def assert_status_property(name):
                if name != "status":
                    raise AssertionError("Unexpected property: " + name)

            @staticmethod
            def get_path_name():
                return "/Game/Test/BP_Broken.BP_Broken"

        class Transaction:
            def __init__(self, description):
                self.description = description

            def cancel(self):
                pass

        def configure(fake_unreal):
            fake_unreal.Blueprint = Blueprint
            fake_unreal.BlueprintStatus = types.SimpleNamespace(BS_ERROR="error")
            fake_unreal.BlueprintEditorLibrary = types.SimpleNamespace(
                compile_blueprint=lambda blueprint: None
            )
            fake_unreal.ScopedEditorTransaction = Transaction
            fake_unreal.load_asset = lambda path: Blueprint()

        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [
                    {
                        "id": "compile",
                        "action": "blueprint.compile",
                        "arguments": {
                            "blueprint": "/Game/Test/BP_Broken.BP_Broken",
                            "save": False,
                        },
                    }
                ],
            },
            configure,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "blueprint_compile_failed")

    def test_object_reflection_read_and_write_contract(self):
        class ReflectedClass:
            def get_path_name(self):
                return "/Script/Engine.Actor"

        class ReflectedObject:
            def __init__(self):
                self.values = {"label": "Before", "enabled": False}
                self.modified = False

            def get_path_name(self):
                return "/Game/Test/BP_Test.BP_Test_C"

            def get_name(self):
                return "BP_Test_C"

            def get_class(self):
                return ReflectedClass()

            def get_editor_property_names(self):
                return list(self.values)

            def get_editor_property(self, name):
                return self.values[name]

            def set_editor_property(self, name, value):
                self.values[name] = value

            def modify(self):
                self.modified = True

        reflected = ReflectedObject()

        class Transaction:
            def __init__(self, description):
                self.description = description

            def cancel(self):
                raise AssertionError("unexpected transaction cancel")

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: reflected
            fake_unreal.ScopedEditorTransaction = Transaction

        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [
                    {"id": "describe", "action": "object.describe", "arguments": {"object": reflected.get_path_name()}},
                    {"id": "inspect", "action": "object.inspect", "arguments": {"object": reflected.get_path_name(), "properties": ["label", "enabled"]}},
                    {"id": "set", "action": "object.set", "arguments": {"object": reflected.get_path_name(), "properties": {"label": "After", "enabled": True}}},
                ],
            },
            configure,
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["commands"][0]["data"]["class"], "/Script/Engine.Actor")
        self.assertEqual(result["commands"][1]["data"]["properties"]["label"], "Before")
        self.assertEqual(reflected.values, {"label": "After", "enabled": True})
        self.assertTrue(reflected.modified)
        self.assertEqual(result["commands"][2]["changed_objects"], [reflected.get_path_name()])

    def test_object_reflection_rejects_unknown_property_before_mutation(self):
        class ReflectedObject:
            def get_path_name(self):
                return "/Game/Test/Object.Object"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object")

            def get_editor_property_names(self):
                return ["label"]

            def modify(self):
                raise AssertionError("modify must not run")

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: ReflectedObject()
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [{"id": "set", "action": "object.set", "arguments": {"object": "/Game/Test/Object.Object", "properties": {"missing": 1}}}],
            },
            configure,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "property_not_found")
    def test_object_set_decodes_typed_reference_before_mutation(self):
        class ReflectedObject:
            def __init__(self):
                self.values = {"asset": None}

            def get_path_name(self):
                return "/Game/Test/Object.Object"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object")

            def get_editor_property_names(self):
                return ["asset"]

            def modify(self):
                pass

            def set_editor_property(self, name, value):
                self.values[name] = value

        target = ReflectedObject()
        reference = types.SimpleNamespace(get_path_name=lambda: "/Game/Test/Asset.Asset")

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: target if path == target.get_path_name() else reference
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        result = self.run_document(
            {
                "format_version": "1.0",
                "commands": [{"id": "set", "action": "object.set", "arguments": {"object": target.get_path_name(), "properties": {"asset": {"$type": "object", "path": reference.get_path_name()}}}}],
            },
            configure,
        )
        self.assertTrue(result["success"])
        self.assertIs(target.values["asset"], reference)


    def test_object_set_rejects_metadata_flags_and_type_before_modify(self):
        class ReflectedObject:
            def get_path_name(self):
                return "/Game/Test/Object.Object"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object")

            def get_editor_property_names(self):
                return ["locked", "enabled"]

            def get_editor_property_metadata(self, name):
                return {"flags": ["EditConst"]} if name == "locked" else {"type": "bool"}

            def modify(self):
                raise AssertionError("modify must not run")

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: ReflectedObject()
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        for property_name, property_value, code in (("locked", 1, "property_not_writable"), ("enabled", "yes", "property_type_mismatch")):
            result = self.run_document(
                {"format_version": "1.0", "commands": [{"id": "set", "action": "object.set", "arguments": {"object": "/Game/Test/Object.Object", "properties": {property_name: property_value}}}]},
                configure,
            )
            self.assertFalse(result["success"])
            self.assertEqual(result["errors"][0]["code"], code)

    def test_object_set_validates_enum_and_struct_metadata(self):
        class ReflectedObject:
            def __init__(self):
                self.values = {"mode": "Idle", "transform": {"x": 0, "y": 0}}
                self.modified = False

            def get_path_name(self):
                return "/Game/Test/Object.Object"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object")

            def get_editor_property_names(self):
                return list(self.values)

            def get_editor_property_metadata(self, name):
                if name == "mode":
                    return {"type": "enum", "values": ["Idle", "Run"]}
                return {"type": "struct", "fields": ["x", "y"], "required": ["x", "y"]}

            def modify(self):
                self.modified = True

            def set_editor_property(self, name, value):
                self.values[name] = value

        target = ReflectedObject()

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: target
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        invalid = self.run_document({"format_version": "1.0", "commands": [{"id": "set", "action": "object.set", "arguments": {"object": target.get_path_name(), "properties": {"mode": {"$type": "enum", "name": "Broken"}}}}]}, configure)
        self.assertFalse(invalid["success"])
        self.assertEqual(invalid["errors"][0]["code"], "enum_value_invalid")
        self.assertFalse(target.modified)

        valid = self.run_document({"format_version": "1.0", "commands": [{"id": "set", "action": "object.set", "arguments": {"object": target.get_path_name(), "properties": {"mode": {"$type": "enum", "name": "Run"}, "transform": {"x": 10, "y": 20}}}}]}, configure)
        self.assertTrue(valid["success"])
        self.assertEqual(target.values["mode"], "Run")
        self.assertEqual(target.values["transform"], {"x": 10, "y": 20})

    def test_object_describe_functions_exposes_only_allowlist(self):
        class Context:
            def get_path_name(self):
                return "/Game/Test/Context.Context"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputMappingContext")

        context = Context()

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: context

        result = self.run_document(
            {"format_version": "1.0", "commands": [{
                "id": "describe",
                "action": "object.describe_functions",
                "arguments": {"object": context.get_path_name()},
            }]},
            configure,
        )
        self.assertTrue(result["success"])
        functions = result["commands"][0]["data"]["functions"]
        self.assertEqual([item["name"] for item in functions], ["MapKey"])
        self.assertTrue(functions[0]["metadata"]["editor_safe"])
        self.assertEqual(
            [(item["name"], item["type"]) for item in functions[0]["returns"]],
            [("action", "object"), ("key", "struct"), ("triggers", "array"), ("modifiers", "array")],
        )

    def test_object_call_denied_function_does_not_modify(self):
        class Context:
            def __init__(self):
                self.called = False

            def get_path_name(self):
                return "/Game/Test/Context.Context"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputMappingContext")

            def modify(self):
                self.called = True

            def call_method(self, name, **kwargs):
                self.called = True

        context = Context()

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: context
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        result = self.run_document(
            {"format_version": "1.0", "commands": [{
                "id": "call",
                "action": "object.call",
                "arguments": {"object": context.get_path_name(), "function": "Rename", "arguments": {}},
            }]},
            configure,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "function_not_allowed")
        self.assertFalse(context.called)
        self.assertEqual(result["changed_objects"], [])

    def test_object_call_validates_typed_object_before_modify(self):
        class Context:
            def __init__(self):
                self.modified = False
                self.calls = []

            def get_path_name(self):
                return "/Game/Test/Context.Context"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputMappingContext")

            def modify(self):
                self.modified = True

            def call_method(self, name, **kwargs):
                self.calls.append((name, kwargs))
                return None

        context = Context()
        wrong = types.SimpleNamespace(get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object"))

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: context if path == context.get_path_name() else wrong
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})

        result = self.run_document(
            {"format_version": "1.0", "commands": [{
                "id": "call",
                "action": "object.call",
                "arguments": {
                    "object": context.get_path_name(),
                    "function": "MapKey",
                    "arguments": {
                        "action": {"$type": "object", "path": "/Game/Test/Wrong.Wrong"},
                        "key": {"code": "K"},
                    },
                },
            }]},
            configure,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "function_argument_invalid")
        self.assertFalse(context.modified)
        self.assertEqual(context.calls, [])
    def test_object_call_serializes_structured_return(self):
        class Context:
            def get_path_name(self):
                return "/Game/Test/Context.Context"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputMappingContext")

            def modify(self):
                pass

            def call_method(self, name, **kwargs):
                return types.SimpleNamespace(
                    get_editor_property=lambda field: {
                        "action": action,
                        "key": {"key_name": "SpaceBar"},
                        "triggers": [],
                        "modifiers": [],
                    }[field]
                )

        action = types.SimpleNamespace(
            get_path_name=lambda: "/Game/Test/Action.Action",
            get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputAction"),
        )
        context = Context()

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: context if path == context.get_path_name() else action
            fake_unreal.ScopedEditorTransaction = type("Transaction", (), {"__init__": lambda self, description: None, "cancel": lambda self: None})
            fake_unreal.Key = lambda **fields: fields

        result = self.run_document(
            {"format_version": "1.0", "commands": [{
                "id": "call",
                "action": "object.call",
                "arguments": {
                    "object": context.get_path_name(),
                    "function": "MapKey",
                    "arguments": {
                        "action": {"$type": "object", "path": "/Game/Test/Action.Action"},
                        "to_key": {"$type": "struct", "class": "Key", "value": {"key_name": "SpaceBar"}},
                    },
                },
            }]},
            configure,
        )
        self.assertTrue(result["success"])
        returned = result["commands"][0]["data"]["return"]
        self.assertEqual(returned["action"], {"$type": "object", "path": "/Game/Test/Action.Action"})
        self.assertEqual(returned["key"]["key_name"], "SpaceBar")
        self.assertEqual(returned["triggers"], [])
        self.assertEqual(returned["modifiers"], [])
    def test_object_call_exception_cancels_transaction_without_changes(self):
        class Context:
            def __init__(self):
                self.modified = False

            def get_path_name(self):
                return "/Game/Test/Context.Context"

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputMappingContext")

            def modify(self):
                self.modified = True

            def call_method(self, name, **kwargs):
                raise RuntimeError("native function failed")

        class Transaction:
            cancelled = False

            def __init__(self, description):
                self.description = description

            def cancel(self):
                type(self).cancelled = True

        context = Context()
        action = types.SimpleNamespace(
            get_class=lambda: types.SimpleNamespace(get_path_name=lambda: "/Script/EnhancedInput.InputAction")
        )

        def load_object(outer, path):
            return context if path == context.get_path_name() else action

        def configure(fake_unreal):
            fake_unreal.load_object = load_object
            fake_unreal.Key = lambda **fields: fields
            fake_unreal.ScopedEditorTransaction = Transaction

        result = self.run_document(
            {"format_version": "1.0", "commands": [{
                "id": "call",
                "action": "object.call",
                "arguments": {
                    "object": context.get_path_name(),
                    "function": "MapKey",
                    "arguments": {
                        "action": {"$type": "object", "path": "/Game/Test/Action.Action"},
                        "to_key": {"$type": "struct", "class": "Key", "value": {"key_name": "SpaceBar"}},
                    },
                },
            }]},
            configure,
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "function_call_failed")
        self.assertTrue(Transaction.cancelled)
        self.assertTrue(context.modified)
        self.assertEqual(result["commands"][0]["changed_objects"], [])
        self.assertEqual(result["changed_objects"], [])


    def test_recipe_duplicate_nested_command_ids_fail_preflight(self):
        result = self.run_document({
            "format_version": "1.0",
            "commands": [{"id": "execute", "action": "recipe.execute", "arguments": {"recipe": {
                "commands": [
                    {"id": "same", "action": "level.inspect", "arguments": {}},
                    {"id": "same", "action": "level.inspect", "arguments": {}},
                ]
            }}}]
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "duplicate_command_id")
        self.assertEqual(result["changed_objects"], [])

    def test_recipe_forward_and_missing_references_fail_preflight(self):
        for reference in ("later.success", "missing.success"):
            with self.subTest(reference=reference):
                result = self.run_document({
                    "format_version": "1.0",
                    "commands": [{"id": "validate", "action": "recipe.validate", "arguments": {"recipe": {
                        "commands": [{"id": "first", "action": "level.inspect", "arguments": {"value": {"$ref": reference}}}]
                    }}}]
                })
                self.assertFalse(result["success"])
                self.assertEqual(result["errors"][0]["code"], "invalid_reference")
                self.assertEqual(result["changed_objects"], [])

    def test_recipe_rejects_invalid_condition_and_argument_shapes(self):
        cases = (({"condition": "yes"}, "invalid_condition"), ({"arguments": []}, "invalid_arguments"))
        for override, code in cases:
            with self.subTest(code=code):
                command = {"id": "invalid", "action": "level.inspect", "arguments": {}}
                command.update(override)
                result = self.run_document({
                    "format_version": "1.0",
                    "commands": [{"id": "validate", "action": "recipe.validate", "arguments": {"recipe": {"commands": [command]}}}]
                })
                self.assertFalse(result["success"])
                self.assertEqual(result["errors"][0]["code"], code)
                self.assertEqual(result["changed_objects"], [])

    def test_recipe_preflight_failure_reports_no_changed_objects(self):
        result = self.run_document({
            "format_version": "1.0",
            "commands": [{"id": "execute", "action": "recipe.execute", "arguments": {"recipe": {
                "commands": [{"id": "broken", "action": "level.inspect", "arguments": []}]
            }}}]
        })
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "invalid_arguments")
        self.assertEqual(result["changed_objects"], [])

    def test_recipe_late_nested_failure_preserves_provenance_and_changed_objects(self):
        class ReflectedObject:
            def __init__(self, path):
                self.path = path
                self.values = {"label": "Before"}

            def get_path_name(self):
                return self.path

            def get_class(self):
                return types.SimpleNamespace(get_path_name=lambda: "/Script/Engine.Object")

            def get_editor_property_names(self):
                return ["label"]

            def get_editor_property(self, name):
                return self.values[name]

            def set_editor_property(self, name, value):
                self.values[name] = value

            def modify(self):
                pass

        target = ReflectedObject("/Game/Test/Object.Object")
        transactions = []

        class Transaction:
            def __init__(self, description):
                self.description = description
                self.cancelled = False
                transactions.append(self)

            def cancel(self):
                self.cancelled = True

        def configure(fake_unreal):
            fake_unreal.load_object = lambda outer, path: target
            fake_unreal.ScopedEditorTransaction = Transaction

        result = self.run_document({
            "format_version": "1.0",
            "commands": [{"id": "run", "action": "recipe.execute", "arguments": {"recipe": {
                "id": "late-failure",
                "commands": [
                    {"id": "write", "action": "object.set", "arguments": {"object": target.get_path_name(), "properties": {"label": "After"}}},
                    {"id": "fail", "action": "object.set", "arguments": {"object": target.get_path_name(), "properties": {"missing": "x"}}},
                ],
            }}}],
        }, configure)

        self.assertFalse(result["success"])
        self.assertEqual(result["commands"][0]["error_code"], "recipe_command_failed")
        self.assertEqual(result["commands"][0]["recipe_id"], "late-failure")
        self.assertEqual(result["commands"][0]["changed_objects"], [])
        details = result["errors"][0]["details"]
        self.assertEqual(details["recipe_id"], "late-failure")
        self.assertEqual(details["command_id"], "fail")
        self.assertEqual(details["commands"][0]["changed_objects"], [target.get_path_name()])
        self.assertEqual(result["changed_objects"], [])
        self.assertEqual(len(transactions), 1)
        self.assertTrue(transactions[0].cancelled)

    def test_recipe_patterns_expand_before_validation(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "dry_run": True,
                "commands": [],
                "recipes": [
                    {
                        "id": "patterns",
                        "conflict_mode": "reuse",
                        "commands": [
                            {
                                "$repeat": {
                                    "items": [
                                        {"name": "A", "limit": 3},
                                        {"name": "B", "limit": 4},
                                    ],
                                    "template": {
                                        "id": "repeat_${name}",
                                        "action": "level.inspect",
                                        "arguments": {"query": "${name}", "limit": "${limit}"},
                                    },
                                }
                            },
                            {
                                "$mirror": {
                                    "axis": "x",
                                    "item": {"name": "Left", "x": -10},
                                    "overrides": {"name": "Right"},
                                    "template": {
                                        "id": "mirror_${name}",
                                        "action": "level.inspect",
                                        "arguments": {"query": "x=${x}"},
                                    },
                                }
                            },
                            {
                                "$grid": {
                                    "axes": {"x": [-1, 1], "y": [10, 20]},
                                    "template": {
                                        "id": "grid_${x_index}_${y_index}",
                                        "action": "level.inspect",
                                        "arguments": {"query": "${x},${y}"},
                                    },
                                }
                            },
                        ],
                    }
                ],
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(len(result["plan"]), 8)
        self.assertEqual(result["recipes"][0]["conflict_mode"], "reuse")
        self.assertTrue(all(item["recipe_id"] == "patterns" for item in result["plan"]))
        self.assertTrue(
            all(item["arguments"]["conflict_mode"] == "reuse" for item in result["plan"])
        )
        repeat_a = next(item for item in result["plan"] if item["id"] == "repeat_A")
        self.assertEqual(repeat_a["arguments"]["limit"], 3)
        mirror_right = next(item for item in result["plan"] if item["id"] == "mirror_Right")
        self.assertEqual(mirror_right["arguments"]["query"], "x=10")

    def test_recipe_rejects_unknown_conflict_mode(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "recipes": [
                    {"id": "invalid", "conflict_mode": "overwrite", "commands": []}
                ],
            }
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["errors"][0]["code"], "invalid_conflict_mode")


    def test_recipe_validate_checks_parameter_schema(self):
        result = self.run_document({
            "format_version": "1.0",
            "commands": [{"id": "validate", "action": "recipe.validate", "arguments": {"recipe": {
                "parameters": {"count": 2},
                "parameter_schema": {"required": ["count"], "types": {"count": "number"}},
                "commands": [{"id": "inspect", "action": "level.inspect", "arguments": {"limit": "${count}"}}]
            }}}]
        })
        self.assertTrue(result["success"])
        self.assertEqual(result["commands"][0]["data"]["commands"][0]["arguments"]["limit"], 2)

    def test_result_reference_and_condition_skip_mutation(self):
        result = self.run_document({
            "format_version": "1.0",
            "dry_run": True,
            "commands": [
                {"id": "first", "action": "level.inspect", "arguments": {"limit": 1}},
                {"id": "second", "action": "level.inspect", "condition": {"ref": "first.success", "equals": True}, "arguments": {"limit": {"$ref": "first.success"}}}
            ]
        })
        self.assertTrue(result["success"])
        self.assertEqual(result["plan"][1]["arguments"]["limit"]["$ref"], "first.success")
    def test_asset_create_is_exposed_as_mutating_dry_run_action(self):
        result = self.run_document(
            {
                "format_version": "1.0",
                "dry_run": True,
                "commands": [
                    {
                        "id": "create",
                        "action": "asset.create",
                        "arguments": {
                            "folder": "/Game/Test",
                            "name": "DA_Test",
                            "class": "/Script/Engine.DataAsset",
                        },
                    }
                ],
            }
        )
        self.assertTrue(result["success"])
        self.assertTrue(result["plan"][0]["mutating"])
        self.assertEqual(result["plan"][0]["action"], "asset.create")

if __name__ == "__main__":
    unittest.main()
