import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

from unreal_harness.unreal import installation as setup


class ProjectSetupTests(unittest.TestCase):
    def test_installed_resources_extract_on_first_run_and_reject_escaping_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            module = root / "site-packages/unreal_harness/unreal/installation.py"
            module.parent.mkdir(parents=True)
            archive = module.parents[1] / "_resources.zip"
            with ZipFile(archive, "w") as zipped:
                zipped.writestr("scripts/install.py", "# installer")
            with patch.object(setup, "__file__", str(module)), patch.dict("os.environ", {"LOCALAPPDATA": str(root / "cache")}):
                extracted = setup.distribution_root()
                self.assertEqual((extracted / "scripts/install.py").read_text(), "# installer")
                self.assertEqual(setup.distribution_root(), extracted)
                with ZipFile(archive, "w") as zipped:
                    zipped.writestr("../outside.py", "bad")
                with self.assertRaisesRegex(RuntimeError, "Некорректный путь"):
                    setup.distribution_root()
                self.assertFalse(list((root / "cache").rglob("outside.py")))

    def engine(self, root):
        engine = root / "Engine"
        (engine / "Build").mkdir(parents=True)
        (engine / "Build/Build.version").write_text('{"MajorVersion":5,"MinorVersion":8}')
        binary = engine / "Binaries/Win64"
        binary.mkdir(parents=True)
        (binary / "UnrealEditor.exe").write_bytes(b"editor")
        (binary / "UnrealEditor.modules").write_text('{"BuildId":"fixture"}')
        return engine

    def plugin(self, root):
        plugin = root / "Plugins/UnrealCodexGraph"
        (plugin / "Source").mkdir(parents=True)
        (plugin / "UnrealCodexGraph.uplugin").write_text('{"Version":1}')
        (plugin / "Source/Bridge.cpp").write_text("// fixture")
        return plugin

    def build(self, plugin, engine, output, log):
        shutil.copytree(plugin / "Source", output / "Source")
        (output / "UnrealCodexGraph.uplugin").write_text('{"Version":1,"Installed":true}')
        binary = output / "Binaries/Win64"
        binary.mkdir(parents=True)
        (binary / "UnrealEditor.modules").write_text('{"BuildId":"fixture","Modules":{"UnrealCodexGraph":"UnrealEditor-UnrealCodexGraph.dll"}}')
        (binary / "UnrealEditor-UnrealCodexGraph.dll").write_bytes(b"compiled")

    def test_first_install_builds_and_next_project_reuses_same_engine_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = self.engine(root)
            first, second = self.plugin(root / "first"), self.plugin(root / "second")
            editor = engine / "Binaries/Win64/UnrealEditor.exe"
            with patch.object(setup, "build_plugin", side_effect=self.build) as build, redirect_stdout(io.StringIO()):
                for project in ("first", "first", "second"):
                    setup.ensure_native({"project": str(root / project / "Test.uproject")}, editor, root / "cache")
                self.assertEqual(build.call_count, 1)
            self.assertTrue(setup.native_ready(first, engine))
            self.assertTrue(setup.native_ready(second, engine))
            (first / "Source/Bridge.cpp").write_text("// changed source")
            self.assertFalse(setup.native_ready(first, engine))
            modules = engine / "Binaries/Win64/UnrealEditor.modules"
            modules.write_text('{"BuildId":"different-engine"}')
            self.assertFalse(setup.native_ready(second, engine))

    def test_failed_or_wrong_engine_build_is_not_installed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = self.engine(root)
            plugin = self.plugin(root / "project")
            def wrong_build(*args):
                self.build(*args)
                (args[2] / "Binaries/Win64/UnrealEditor.modules").write_text('{"BuildId":"wrong"}')
            editor = engine / "Binaries/Win64/UnrealEditor.exe"
            with patch.object(setup, "build_plugin", side_effect=wrong_build), redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "не соответствует"):
                setup.ensure_native({"project": str(root / "project/Test.uproject")}, editor, root / "cache")
            self.assertFalse((plugin / "Binaries").exists())

    def test_replacing_binaries_keeps_backup_and_engine_version_is_checked(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = self.engine(root)
            plugin = self.plugin(root / "project")
            self.build(plugin, engine, root / "built", root / "log")
            destination = plugin / "Binaries/Win64/UnrealEditor-UnrealCodexGraph.dll"
            destination.parent.mkdir(parents=True)
            destination.write_bytes(b"old")
            setup.install_binaries(root / "built", plugin, "key")
            self.assertEqual(destination.read_bytes(), b"compiled")
            self.assertEqual(next(destination.parent.glob("*.bak.*")).read_bytes(), b"old")
            (engine / "Build/Build.version").write_text('{"MajorVersion":5,"MinorVersion":7}')
            with self.assertRaisesRegex(ValueError, "5.8"):
                setup.engine_root(engine / "Binaries/Win64/UnrealEditor.exe")

    def test_native_ready_requires_and_installs_every_editor_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            engine = self.engine(root)
            plugin = self.plugin(root / "project")
            (plugin / "UnrealCodexGraph.uplugin").write_text(json.dumps({
                "Version": 1, "Modules": [
                    {"Name": "UnrealCodexGraph", "Type": "Editor"},
                    {"Name": "UnrealCodexInput", "Type": "Runtime"},
                ]}), encoding="utf-8")
            def build_multi(source, target_engine, output, log):
                self.build(source, target_engine, output, log)
                dll = output / "Binaries/Win64/UnrealEditor-UnrealCodexInput.dll"
                dll.write_bytes(b"input module")
                descriptor = json.loads((output / "Binaries/Win64/UnrealEditor.modules").read_text())
                descriptor["Modules"]["UnrealCodexInput"] = dll.name
                (output / "Binaries/Win64/UnrealEditor.modules").write_text(json.dumps(descriptor))
            editor = engine / "Binaries/Win64/UnrealEditor.exe"
            with patch.object(setup, "build_plugin", side_effect=build_multi), redirect_stdout(io.StringIO()):
                setup.ensure_native({"project": str(root / "project/Test.uproject")}, editor, root / "cache")
            self.assertTrue((plugin / "Binaries/Win64/UnrealEditor-UnrealCodexInput.dll").is_file())
            self.assertTrue(setup.native_ready(plugin, engine))
            (plugin / "Binaries/Win64/UnrealEditor-UnrealCodexInput.dll").unlink()
            self.assertFalse(setup.native_ready(plugin, engine))
