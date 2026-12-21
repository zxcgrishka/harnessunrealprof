import types
import unittest
import test_executor_contract as executor_tests


class ExecutorIntegrityTests(unittest.TestCase):
    def run_document(self, document, configure_unreal=None):
        def configure(fake):
            fake.ScopedEditorTransaction = lambda _: types.SimpleNamespace(cancel=lambda: None)
            if configure_unreal:
                configure_unreal(fake)
        return executor_tests.ExecutorContractTests.run_document(self, document, configure)

    def test_asset_save_scope_is_checked_before_saving_map(self):
        calls = []
        def configure(fake):
            fake.LevelEditorSubsystem = object()
            fake.get_editor_subsystem = lambda _: types.SimpleNamespace(save_current_level=lambda: calls.append("map") or True)
        result = self.run_document({"commands": [{"id": "save", "action": "project.save",
                                   "arguments": {"save_assets": True}}]}, configure)
        self.assertFalse(result["success"])
        self.assertEqual(calls, [])
        self.assertEqual(result["commands"][0]["error_code"], "save_scope_required")

    def test_project_save_defaults_to_map_only(self):
        calls = []
        def configure(fake):
            fake.LevelEditorSubsystem = object()
            fake.get_editor_subsystem = lambda _: types.SimpleNamespace(save_current_level=lambda: calls.append("map") or True)
            fake.EditorLoadingAndSavingUtils = types.SimpleNamespace(save_dirty_packages=lambda *a: calls.append("ALL"))
        result = self.run_document({"commands": [{"id": "save", "action": "project.save"}]}, configure)
        self.assertTrue(result["success"], result)
        self.assertEqual(calls, ["map"])
        self.assertFalse(result["commands"][0]["data"]["assets_saved"])

    def test_skipped_prerequisite_blocks_dependent_save(self):
        calls = []
        def configure(fake):
            fake.LevelEditorSubsystem = object()
            fake.get_editor_subsystem = lambda _: types.SimpleNamespace(save_current_level=lambda: calls.append("map") or True)
        result = self.run_document({"commands": [
            {"id": "read", "action": "system.describe_actions"},
            {"id": "conditional", "action": "project.save", "condition": {"ref": "read.success", "equals": False}},
            {"id": "dependent", "action": "project.save", "depends_on": ["conditional"]}]}, configure)
        self.assertFalse(result["success"], result)
        self.assertTrue(result["commands"][1]["skipped"])
        self.assertTrue(result["commands"][2]["skipped"])
        self.assertEqual(calls, [])

    def test_wrong_world_rejects_actor_edit(self):
        def configure(fake):
            fake.UnrealEditorSubsystem = object()
            world = types.SimpleNamespace(get_path_name=lambda: "/Game/New.New")
            fake.get_editor_subsystem = lambda _: types.SimpleNamespace(get_editor_world=lambda: world)
        result = self.run_document({"commands": [{"id": "move", "action": "level.set_actor_transform",
            "arguments": {"actor_label": "Cube", "expected_world": "/Game/Old.Old", "transform": {"location": [1,2,3]}}}]}, configure)
        self.assertFalse(result["success"])
        self.assertEqual(result["commands"][0]["error_code"], "world_conflict")

    def test_readback_rejects_wrong_parent_and_finish(self):
        from unreal_harness.verification.checks import build_verification, evaluate_verification
        command = {"id": "make", "action": "level.create_primitive", "arguments": {
            "shape": "cube", "actor_label": "Part", "color": [0.1,0.2,0.3,1],
            "metallic": 0.7, "roughness": 0.4, "attach_to": "Parent"}}
        read, checks, uncovered = build_verification({"commands": [command]}, {"commands": [
            {"id": "make", "success": True, "data": {"actor_name": "Part"}}]})
        actor = {"name": "Part", "static_mesh": "/Engine/BasicShapes/Cube.Cube",
                 "color": [0.1,0.2,0.3,1], "metallic": 0.7, "roughness": 0.4, "attach_to": "Parent"}
        def check():
            return evaluate_verification({"commands": [{"id": read["commands"][0]["id"],
                "success": True, "data": {"actors": [actor]}}]}, checks)
        self.assertFalse(uncovered)
        self.assertFalse(check())
        actor["attach_to"] = "Wrong"
        self.assertTrue(check())
        actor["attach_to"] = "Parent"
        actor["metallic"] = 0.0
        self.assertTrue(check())

    def test_explicit_asset_list_does_not_implicitly_save_level(self):
        path = "/Game/Target.Target"
        calls = []
        def configure(fake):
            fake.load_asset = lambda _: types.SimpleNamespace(get_path_name=lambda: path)
            fake.EditorAssetLibrary = types.SimpleNamespace(save_loaded_asset=lambda a, _: calls.append(a.get_path_name()) or True)
            fake.LevelEditorSubsystem = object()
            fake.get_editor_subsystem = lambda _: types.SimpleNamespace(save_current_level=lambda: calls.append("map") or True)
        result = self.run_document({"commands": [{"id": "save", "action": "project.save",
            "arguments": {"save_assets": True, "asset_paths": [path]}}]}, configure)
        self.assertTrue(result["success"], result)
        self.assertEqual(calls, [path])
        self.assertEqual(result["commands"][0]["data"]["asset_paths"], [path])
