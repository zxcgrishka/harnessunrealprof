import ast
import copy
import math
import unittest
from pathlib import Path

from unreal_harness.unreal.contracts.action_contract import check, validate_arguments
from unreal_harness.verification.goal_checks import goal_probes, verify_goal
from unreal_harness.policy import requests_play_verification, infer_read_only, forbids_play
from unreal_harness.unreal.scene.program import compile_program, _require_revision, milestones, _cost
from unreal_harness.unreal.scene.context import project_inventory
from unreal_harness.unreal.spatial.checks import check_geometry
from test_scene_verification import walkway
from test_scene_program import gallery
from test_goal_checks import reply, actor


class ArchitectureRegressionTests(unittest.TestCase):
    def test_numeric_contracts_remain_strict_but_geometry_allows_roundoff(self):
        for value, schema in [(0, {'exclusiveMinimum': 0}), (1, {'exclusiveMaximum': 1}),
                              ({'a': 1, 'b': 2}, {'maxProperties': 1})]:
            with self.assertRaises(ValueError):
                check(value, schema, 'argument')
        program = walkway()
        group = program['layout']['groups'][0]
        group['size'][0] = 6440
        self.assertNotEqual(6440 / 100 * 100, 6440)
        program['constraints'] = [{'kind': 'size', 'labels': ['Deck_*'], 'maximum': [6440, 150, 20]}]
        self.assertEqual(len(compile_program(program)), 2)
        group['size'][0] += .001
        with self.assertRaisesRegex(ValueError, 'Dimensions'):
            compile_program(program)

    def test_partial_surface_verification_rejected_even_when_rules_reordered(self):
        program = walkway()
        program['constraints'][1]['labels'] = ['Deck_001']
        program['constraints'].reverse()
        with self.assertRaisesRegex(ValueError, 'Deck_002'):
            compile_program(program)

    def test_clearance_wildcard_includes_preexisting_actors(self):
        program = walkway()
        rule = {'kind': 'clearance', 'labels': ['Deck_*'], 'start': [-100, 0, 70],
                'end': [100, 0, 70], 'width': 80, 'height': 100}
        commands = compile_program(program)
        obstacle = {'label': 'Deck_Old', 'location': [0, 0, 65], 'scale': [1, 1, 1],
                    'rotation': [0, 0, 0], 'static_mesh': '/Engine/BasicShapes/Cube.Cube'}
        self.assertFalse(check_geometry(commands, [rule]))
        self.assertIn('Deck_Old', check_geometry(commands, [rule], existing=[obstacle])[0])
        self.assertNotIn('query', milestones(program, False)[0][-1]['command']['arguments'])

    def test_large_world_focus_and_inventory(self):
        rows = [{'label': 'Item_' + str(i), 'location': [1000*i, 0, 0]} for i in range(500)]
        context = project_inventory(rows, 'Inspect Item_498')
        self.assertEqual(context['existing'][0]['label'], 'Item_498')
        self.assertEqual(context['omitted_actor_count'], 400)
        self.assertIn('Item_499', [a['label'] for a in context['existing']])
        self.assertEqual(project_inventory(rows, 'Build', anchors=[[499000, 0, 0]])['existing'][0]['label'],
                         'Item_499')

    def test_revision_freezes_committed_work_and_evidence(self):
        old = gallery()
        changed = copy.deepcopy(old)
        changed['layout']['groups'][1]['center'][2] += 5
        revision = {'previous': old, 'fixed': ['Base']}
        _require_revision(changed, revision)
        changed['layout']['groups'][0]['center'][2] += 5
        with self.assertRaisesRegex(ValueError, 'submitted'):
            _require_revision(changed, revision)
        changed = copy.deepcopy(old)
        changed['constraints'].pop()
        with self.assertRaisesRegex(ValueError, 'constraints'):
            _require_revision(changed, revision)
        commands = compile_program(old)
        commands[0]['arguments']['color'] = [0, 0, 1, 1]
        self.assertEqual(_cost(commands, 2, True, 2), 18 + 4 + 2 + 1 + 2)

    def test_independent_bounds_and_scope(self):
        for term in ('видимость', 'совместимость', 'необходимости', 'зависимости', 'мостовая'):
            self.assertFalse(goal_probes('Проверь ' + term))
        program = {'constraints': [{'kind': 'connected', 'labels': ['Left', 'Beam', 'Right']}]}
        rows = [actor('Left', -500, [100, 150, 100]), actor('Right', 500, [100, 150, 100]),
                actor('Beam', 0, [450, 60, 10])]
        self.assertTrue(verify_goal('Построй мост', reply(rows), program=program)[0]['success'])
        self.assertFalse(verify_goal('Построй мост', reply(rows[:2]), program=program)[0]['success'])
        self.assertTrue(forbids_play('Проверь без запуска Play'))
        self.assertFalse(requests_play_verification('Не запускай Play, только проверь Blueprint'))
        self.assertFalse(infer_read_only('Создай башню, но не меняй существующие здания.'))
        self.assertTrue(infer_read_only('Проанализируй проект. Пока не исправляй'))

    def test_play_time_budget_and_transform_dependencies(self):
        args = dict(world='/Game/Map.Map', game_mode='/Script/Engine.GameModeBase', pawn='/Script/Engine.DefaultPawn')
        def verify(steps):
            validate_arguments('gameplay.verify_startup', dict(args, steps=steps))
        baseline = {'kind': 'capture_transform', 'target': {'tag': 'Patrol'}}
        delta = {'kind': 'assert_transform_delta', 'axis': 'yaw', 'target': {'tag': 'Patrol'},
                 'operator': 'gte', 'value': 15, 'timeout': 8}
        verify([baseline] + [{'kind': 'wait', 'seconds': 1}]*12 + [delta])
        for invalid in [[delta], [baseline, dict(delta, target='pawn')],
                        [{'kind': 'wait', 'seconds': 50}]*2, [{'kind': 'wait', 'seconds': 1}]*33]:
            with self.assertRaises(ValueError):
                verify(invalid)

    def test_held_inputs_do_not_reset_start_position(self):
        source = Path(__file__).parents[1] / 'templates/unreal-project/Content/Python/execute_actions.py'
        node = next(n for n in ast.parse(source.read_text(encoding='utf8')).body
                    if isinstance(n, ast.FunctionDef) and n.name == 'advance_play_step')
        calls = []
        def observe(world, step, previous):
            calls.append(step['asset'])
            return dict(pawn='Player', origin=[len(calls), 0, 0], passed=True)
        ns = {'observe_play_step': observe, 'require': lambda value, *args: self.assertTrue(value)}
        exec(compile(ast.Module(body=[node], type_ignores=[]), '<play>', 'exec'), ns)
        step = {'kind': 'input_action', 'duration': 1, 'asset': 'A', 'concurrent': [{'asset': 'B'}]}
        state = {}
        for now in (1, 1.5):
            self.assertIsNone(ns['advance_play_step'](None, step, [], state, now))
        result = ns['advance_play_step'](None, step, [], state, 2)
        self.assertEqual(calls, ['A', 'B', 'A', 'B'])
        self.assertEqual(result['origin'], [1, 0, 0])
        self.assertTrue(math.isclose(result['duration'], 1))
