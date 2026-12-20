import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import install


ROOT = Path(__file__).resolve().parents[1]


class NativePluginUpdateTests(unittest.TestCase):
    def test_install_refreshes_native_sources_and_keeps_user_edits_as_backups(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            template = root / 'distribution/unreal-project'
            source = template / 'Plugins/UnrealCodexGraph'
            source.mkdir(parents=True)
            (source / 'UnrealCodexGraph.uplugin').write_text('{"Version":2}', encoding='utf-8')
            (source / 'Source').mkdir()
            (source / 'Source/Bridge.cpp').write_text('// new bridge', encoding='utf-8')
            python_dir = template / 'Content/Python'
            python_dir.mkdir(parents=True)
            (python_dir / 'backend_registry.py').write_text('# backend', encoding='utf-8')
            (python_dir / 'mcp_proxy.py').write_text('# proxy', encoding='utf-8')
            (python_dir / 'execute_actions.py').write_text('# executor', encoding='utf-8')
            (python_dir / 'init_unreal.py').write_text('# init', encoding='utf-8')
            (python_dir / 'actions.example.json').write_text('{"commands":[]}', encoding='utf-8')
            project = root / 'Project/Test.uproject'
            project.parent.mkdir()
            project.write_text(json.dumps({'EngineAssociation': '5.8', 'Plugins': []}), encoding='utf-8')
            installed = project.parent / 'Plugins/UnrealCodexGraph'
            (installed / 'Source').mkdir(parents=True)
            (installed / 'UnrealCodexGraph.uplugin').write_text('{"Version":1}', encoding='utf-8')
            local = installed / 'Source/Bridge.cpp'
            local.write_text('// user edit', encoding='utf-8')
            with patch.object(install, 'TEMPLATE_ROOT', template), redirect_stdout(io.StringIO()):
                install.install(install.parse_args(['--project', str(project)]))
                self.assertEqual(local.read_text(encoding='utf-8'), '// user edit')
                reference = project.parent / '.agents/skills/unreal-game-builder/references/actions-schema.md'
                reference.write_text('old schema', encoding='utf-8')
                install.install(install.parse_args(['--project', str(project), '--enable-plugins']))
            self.assertIn('blueprint.graph.add_event_input', reference.read_text(encoding='utf-8'))
            self.assertEqual(next(reference.parent.glob('actions-schema.md.bak.*')).read_bytes(), b'old schema')
            self.assertEqual(local.read_text(encoding='utf-8'), '// new bridge')
            backups = list(local.parent.glob('Bridge.cpp.bak.*'))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding='utf-8'), '// user edit')
            self.assertEqual((installed / 'UnrealCodexGraph.uplugin').read_text(encoding='utf-8'), '{"Version":2}')


if __name__ == '__main__':
    unittest.main()
