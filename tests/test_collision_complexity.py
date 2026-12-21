import ast
import math
import types
import unittest
from pathlib import Path

from unreal_harness.unreal.scene.verification import _collision_boxes


def record():
    return {'Mesh': {'location': [0, 0, 0], 'rotation': [0, 0, 0], 'scale': [2, 1, 1],
                     'collision': {'actor_enabled': True, 'enabled': 'QUERY_AND_PHYSICS',
                                   'pawn_response': 'BLOCK', 'trace_flag': 'CTF_USE_DEFAULT',
                                   'boxes': [{'center': [0, 0, 0], 'rotation': [0, 0, 0],
                                              'size': [100, 100, 100]}]}}}


class CollisionComplexityTests(unittest.TestCase):
    def test_project_default_is_measured_before_acceptance(self):
        rows = record()
        with self.assertRaisesRegex(ValueError, 'Unavailable observation'):
            _collision_boxes(rows)
        collision = rows['Mesh']['collision']
        collision['effective_trace_flag'] = 'CTF_USE_COMPLEX_AS_SIMPLE'
        with self.assertRaisesRegex(ValueError, 'Unavailable observation'):
            _collision_boxes(rows)
        collision['effective_trace_flag'] = 'CTF_USE_SIMPLE_AND_COMPLEX'
        self.assertEqual(_collision_boxes(rows)['Mesh[0]'][2], (100, 50, 50))

    def test_rotated_collision_uses_scaled_local_axes(self):
        rows = record()
        collision = rows['Mesh']['collision']
        collision['trace_flag'] = 'CTF_USE_SIMPLE_AS_COMPLEX'
        collision['boxes'][0]['rotation'] = [0, 90, 0]
        self.assertAlmostEqual(_collision_boxes(rows)['Mesh[0]'][2][0], 50)
        self.assertAlmostEqual(_collision_boxes(rows)['Mesh[0]'][2][1], 100)
        collision['boxes'][0]['rotation'] = [0, 45, 0]
        with self.assertRaisesRegex(ValueError, 'sheared'):
            _collision_boxes(rows)
        rows['Mesh']['scale'] = [2, 2, 2]
        for extent in _collision_boxes(rows)['Mesh[0]'][2]:
            self.assertAlmostEqual(extent, 100)

    def test_native_reads_project_setting_and_omits_unknown_effective_flag(self):
        source = Path('templates/unreal-project/Content/Python/execute_actions.py').read_text(encoding='utf-8')
        node = next(n for n in ast.parse(source).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'actor_collision_record')
        body = types.SimpleNamespace(get_editor_property=lambda key:
                                     types.SimpleNamespace(name='CTF_USE_DEFAULT'))
        mesh = types.SimpleNamespace(get_editor_property=lambda key: body)
        settings = types.SimpleNamespace(get_editor_property=lambda key:
                                         types.SimpleNamespace(name='CTF_USE_COMPLEX_AS_SIMPLE'))
        unreal = types.SimpleNamespace(PhysicsSettings=object(), get_default_object=lambda cls: settings)
        scope = {'unreal': unreal, 'math': math}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<collision>', 'exec'), scope)
        inspect = scope['actor_collision_record']
        self.assertEqual(inspect(object(), object(), mesh)['effective_trace_flag'], 'CTF_USE_COMPLEX_AS_SIMPLE')
        unreal.get_default_object = lambda cls: object()
        self.assertNotIn('effective_trace_flag', inspect(object(), object(), mesh))
