import json
import tempfile
import unittest
from pathlib import Path

from scripts.create_smoke_project import REPO_ROOT, create_project
from scripts.run_ue_smoke_test import smoke_document


class SmokeWorkflowTests(unittest.TestCase):
    def test_smoke_project_installs_contract_and_only_enables_copied_graph_plugin(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            plugin = root / "package"
            plugin.mkdir()
            (plugin / "UnrealCodexGraph.uplugin").write_text("{}", encoding="utf-8")
            for name, package in (("basic", None), ("graph", plugin)):
                with self.subTest(name=name):
                    project = create_project(root / name, graph_plugin_package=package)
                    skill = project.parent / ".agents/skills/unreal-game-builder"
                    self.assertTrue((skill / "SKILL.md").is_file())
                    self.assertTrue((skill / "references/actions-schema.md").is_file())
                    settings = json.loads(project.read_text(encoding="utf-8"))
                    graph_entries = [entry for entry in settings["Plugins"] if entry["Name"] == "UnrealCodexGraph"]
                    expected_entries = [] if package is None else [{"Name": "UnrealCodexGraph", "Enabled": True}]
                    self.assertEqual(graph_entries, expected_entries)
                    contract = project.parent / "Content/Python/action_contract.py"
                    self.assertEqual(contract.read_bytes(), (REPO_ROOT / "unreal_harness/unreal/contracts/action_contract.py").read_bytes())
                    self.assertEqual((project.parent / "Plugins/UnrealCodexGraph/UnrealCodexGraph.uplugin").is_file(), bool(package))

    def test_material_reopen_rejects_lost_parameter_values(self):
        from scripts.run_ue_smoke_test import validate_material_reopen_result
        result = {"success": True, "changed_objects": [], "commands": [
            {"id": "material", "data": {"expression_count": 3}},
            {"id": "instance", "data": {"parent": "/Game/Test/M.M", "scalar_parameters": [{"name": "Metallic", "value": 0.65}, {"name": "Roughness", "value": 0.15}], "vector_parameters": [{"name": "BaseColor", "value": [0.8, 0.1, 0.05, 1]}]}},
            {"id": "blueprint", "data": {"components": [{"materials": ["/Game/Test/MI.MI"]}]}},
        ]}
        validate_material_reopen_result(result)
        result["commands"][1]["data"]["scalar_parameters"][0]["value"] = 0
        with self.assertRaisesRegex(AssertionError, "scalar values"):
            validate_material_reopen_result(result)

    def test_smoke_document_has_recovery_inspection(self):
        document = smoke_document("contract")
        commands = {command["id"]: command for command in document["commands"]}
        self.assertIn("inspect_graph", commands)
        self.assertEqual(commands["inspect_graph"]["depends_on"], ["compile"])
        self.assertEqual(commands["spawn"]["depends_on"], ["compile"])

    def test_smoke_namespace_isolated_in_game_path_and_actor_label(self):
        document = smoke_document("unique")
        serialized = str(document)
        self.assertIn("/Game/CodexHarnessSmoke/unique", serialized)
        self.assertIn("CodexHarnessSmoke_unique", serialized)


    def test_recovery_document_has_failed_and_repaired_phases(self):
        from scripts.run_ue_smoke_test import recovery_document, recovery_followup_document

        commands = {command["id"]: command for command in recovery_document("contract")["commands"]}
        self.assertEqual(commands["invalid_compile"]["depends_on"], ["cast_wire"])
        self.assertNotEqual(commands["cast_wire"]["arguments"]["from"], commands["wire"]["arguments"]["from"])
        self.assertNotIn("remove_invalid_cast", commands)
        followup = {c["id"]: c for c in recovery_followup_document("contract", "native-guid")["commands"]}
        self.assertEqual(followup["remove_invalid_cast"]["arguments"]["node"], "native-guid")
        self.assertEqual(followup["recovered_compile"]["depends_on"], ["remove_invalid_cast"])
        self.assertEqual(followup["remove_invalid_cast"]["depends_on"], ["reconcile"])

    def test_smoke_document_uses_unique_run_id(self):
        from scripts.run_ue_smoke_test import smoke_document

        first = smoke_document("contract")
        second = smoke_document("contract")
        self.assertNotEqual(first["run_id"], second["run_id"])

    def test_smoke_result_must_match_submitted_run(self):
        from scripts.run_ue_smoke_test import validate_run_result

        with self.assertRaisesRegex(AssertionError, "run_id"):
            validate_run_result({"run_id": "stale"}, "current")

        validate_run_result({"run_id": "current"}, "current")

if __name__ == "__main__":
    unittest.main()
