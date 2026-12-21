"""Hook layer boundaries preserve denial and redact process inputs."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.hooks import HookError, HookManager, Hooks


class HookLayerTests(unittest.TestCase):
    def test_tool_alias_uses_existing_gate_and_action_filters(self):
        hooks = HookManager([dict(event='before_tool_call', name='gate',
                                  command=['fixture'], actions=['material.*'])])
        records = []
        with patch.object(hooks, '_execute', return_value=dict(allow=False, reason='denied')) as execute:
            hooks.dispatch('before_tool_call', dict(document=dict(commands=[dict(action='level.inspect')])),
                           record=records.append)
            execute.assert_not_called()
            with self.assertRaisesRegex(HookError, 'denied'):
                hooks.dispatch('before_action', dict(document=dict(commands=[dict(action='material.create')])),
                               record=records.append)
        self.assertEqual(len(records), 1)
        self.assertFalse(records[0]['success'])

    def test_direct_command_boundary_redacts_without_caller(self):
        hooks = Hooks([dict(event='after_model_call', name='audit', command=[sys.executable])])
        output = hooks._execute([sys.executable, '-c',
                                 'import json,sys; print(json.dumps(json.load(sys.stdin)))'],
                                dict(api_key='private', nested=dict(authorization='Bearer private')), 10)
        self.assertEqual(output, dict(api_key='[REDACTED]', nested=dict(authorization='[REDACTED]')))

    def test_configuration_alias_does_not_change_input_and_keeps_cwd(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / 'hooks.json'
            config = dict(version=1, hooks=[dict(event='before_model_call', name='gate', command=['fixture'])])
            path.write_text(json.dumps(config), encoding='utf8')
            hooks = Hooks.from_file(path)
            self.assertEqual(hooks.cwd, root.resolve())
            self.assertEqual(hooks.entries[0]['event'], 'before_llm_request')
            self.assertEqual(config['hooks'][0]['event'], 'before_model_call')


if __name__ == '__main__':
    unittest.main()
