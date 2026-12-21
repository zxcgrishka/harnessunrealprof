import ast
from pathlib import Path
import types
import unittest

from unreal_harness.unreal.contracts.action_contract import validate_document


class AutosaveRevisionTests(unittest.TestCase):
    def helper(self, dirty, saved, clear=True):
        path = Path(__file__).resolve().parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'
        node = next(n for n in ast.parse(path.read_text(encoding='utf8')).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'auto_save_command_result')
        def save(packages, only_dirty):
            saved.extend(packages)
            if clear:
                for p in packages:
                    dirty.pop(p)
            return True
        def require(value, message, code):
            if not value:
                raise ValueError(code)
        ns = {'dirty_project_packages': lambda: dict(dirty), 'require': require,
              'unreal': types.SimpleNamespace(EditorLoadingAndSavingUtils=types.SimpleNamespace(save_packages=save))}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<autosave>', 'exec'), ns)
        return ns['auto_save_command_result']

    def test_owned_changed_revision_saved_even_if_already_dirty(self):
        dirty = {'/Game/Map': '/Game/Map', '/Game/Manual': '/Game/Manual'}
        saved = []
        save = self.helper(dirty, saved)
        row = {'changed_objects': ['/Game/Map.Map:PersistentLevel.Block']}
        save(row, dict(dirty), ['/Game/Map'])
        self.assertEqual(saved, ['/Game/Map'])
        self.assertEqual(row['auto_saved_packages'], ['/Game/Map'])
        self.assertEqual(dirty, {'/Game/Manual': '/Game/Manual'})

    def test_preexisting_dirty_and_unmodified_owned_packages_are_preserved(self):
        dirty = {'/Game/Map': '/Game/Map', '/Game/Manual': '/Game/Manual'}
        saved = []
        save = self.helper(dirty, saved)
        save({'changed_objects': ['/Game/Manual.Manual']}, dict(dirty), ['/Game/Map'])
        self.assertEqual(saved, [])

    def test_native_save_success_must_clear_dirty_revision(self):
        dirty = {'/Game/Map': '/Game/Map'}
        save = self.helper(dirty, [], clear=False)
        row = {'changed_objects': ['/Game/Map.Map']}
        with self.assertRaisesRegex(ValueError, 'auto_save_unconfirmed'):
            save(row, {}, [])
        self.assertNotIn('auto_saved_packages', row)

    def test_ownership_is_host_only(self):
        doc = {'auto_save': True, 'auto_save_owned_packages': ['/Game/Map'],
               'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {}}]}
        validate_document(doc)
        with self.assertRaises(ValueError):
            validate_document(doc, planner=True)
