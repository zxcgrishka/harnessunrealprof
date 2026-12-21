import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.tools.wasm import ToolError, run, register, dispatch, MAX_JSON

ROOT = Path(__file__).resolve().parents[1]
IDENTITY = ROOT / 'examples/wasm/identity.wat'


class ToolInputTests(unittest.TestCase):
    def test_bad_input_rejected_before_runtime(self):
        for data in [float('nan'), object(), 'x' * MAX_JSON]:
            with self.assertRaises(ToolError):
                run(IDENTITY, data)

    def test_operator_must_select_regular_module_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'plugin.py'
            path.write_text('pass')
            with self.assertRaises(ToolError):
                run(path, {})


@unittest.skipUnless(importlib.util.find_spec('wasmtime'), 'optional wasm runtime unavailable')
class ToolRuntimeTests(unittest.TestCase):
    def execute(self, source, data=None):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'tool.wat'
            path.write_text(source)
            return run(path, {} if data is None else data)

    def test_identity_roundtrip_and_command_data_is_never_executed(self):
        data = {'commands': [{'action': 'project.save'}], 'text': 'привет', 'values': [1, True, None]}
        self.assertEqual(run(IDENTITY, data), data)

    def test_host_imports_rejected(self):
        for module in ['wasi_snapshot_preview1', 'env']:
            with self.assertRaisesRegex(ToolError, 'cannot import'):
                self.execute('(module (import "' + module + '" "fd_write" (func)))')

    def test_infinite_loop_runs_out_of_fuel(self):
        source = IDENTITY.read_text().replace('local.get $ptr\n', '(loop $forever br $forever)\nlocal.get $ptr\n', 1)
        with self.assertRaisesRegex(ToolError, 'fuel'):
            self.execute(source)

    def test_memory_limit_enforced(self):
        with self.assertRaises(ToolError):
            self.execute(IDENTITY.read_text().replace('8 256', '300 300'))

    def test_module_start_is_also_fuel_bounded(self):
        source = '(module (func $start (loop $again br $again)) (start $start))'
        with self.assertRaisesRegex(ToolError, 'fuel'):
            self.execute(source)

    def test_oversized_output_is_rejected(self):
        source = '(module (memory (export "memory") 8) (func (export "alloc") (param i32) (result i32) i32.const 0) (func (export "process") (param i32 i32) (result i64) i64.const 262145))'
        with self.assertRaisesRegex(ToolError, 'exceeds JSON limit'):
            self.execute(source)

    def test_wrong_abi_and_bad_pointers_rejected(self):
        for source in [IDENTITY.read_text().replace('i32.const 0', 'i32.const -1'),
                       '(module (memory (export "memory") 1))',
                       IDENTITY.read_text().replace('(result i64)', '(result i32)')]:
            with self.assertRaises(ToolError):
                self.execute(source)

    def test_invalid_json_output_rejected(self):
        source = '(module (memory (export "memory") 1) (data (i32.const 32) "NaN") (func (export "alloc") (param i32) (result i32) i32.const 0) (func (export "process") (param i32 i32) (result i64) i64.const 137438953475))'
        with self.assertRaisesRegex(ToolError, 'nonfinite'):
            self.execute(source)

    def test_cli_labels_output_untrusted(self):
        parser = argparse.ArgumentParser()
        register(parser.add_subparsers(dest='command'))
        args = parser.parse_args(['tool', '--module', str(IDENTITY), '--input-json', '{"n":3}'])
        with patch('builtins.print') as output:
            self.assertEqual(dispatch(args), 0)
        value = json.loads(output.call_args.args[0])
        self.assertFalse(value['trusted'])
        self.assertEqual(value['data'], {'n': 3})
