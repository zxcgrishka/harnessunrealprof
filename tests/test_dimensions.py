import copy
import json
import unittest
from pathlib import Path

from unreal_harness.unreal.spatial.dimensions import (extract_dimensions, dimension_probes,
                                       validate_dimension_plan, verify_dimensions)

AURORA = ('Создай платформу из цилиндров диаметром 20, 17 и 14 метров, '
          'высотой каждого уровня 50 сантиметров. Присвой префикс Aurora_Reactor.')


def command(label='Aurora_Reactor_Base', shape='cylinder', scale=(20, 20, .5)):
    return {'id': label, 'action': 'level.create_primitive', 'arguments': {
        'shape': shape, 'actor_label': label, 'transform': {'scale': list(scale)}}}


def record(label='Aurora_Reactor_Base', size=(2000, 2000, 50), shape='cylinder'):
    return {'label': label, 'primitive': shape, 'scale': [1, 1, 1],
            'bounds': {'origin': [0, 0, 0], 'extent': [v / 2 for v in size]}}


def response(actors, truncated=False):
    return {'success': True, 'commands': [{'id': 'read', 'action': 'level.inspect',
            'success': True, 'data': {'actors': actors, 'truncated': truncated}}]}


class DimensionTests(unittest.TestCase):
    def test_independent_centimeter_conversion_for_aurora(self):
        parsed = extract_dimensions(AURORA)
        self.assertEqual(parsed['dimensions_cm'], [[2000, 2000, 50], [1700, 1700, 50], [1400, 1400, 50]])
        commands = [command(), command('Aurora_Reactor_Middle', scale=(17, 17, .5)),
                    command('Aurora_Reactor_Top', scale=(14, 14, .5))]
        self.assertEqual(validate_dimension_plan(AURORA, commands), [])
        wrong = copy.deepcopy(commands)
        for cmd in wrong:
            cmd['arguments']['transform']['scale'][0] *= 10
            cmd['arguments']['transform']['scale'][1] *= 10
        self.assertEqual(len(validate_dimension_plan(AURORA, wrong)), 3)
        history = [{'phase': 'action', 'document': {'commands': commands}, 'result': {'success': True}}]
        good = [record(), record('Aurora_Reactor_Middle', (1700, 1700, 50)), record('Aurora_Reactor_Top', (1400, 1400, 50))]
        self.assertTrue(verify_dimensions(AURORA, [response(good)], history)[0]['success'])
        for actor in good:
            actor['bounds']['extent'][0] *= 10
            actor['bounds']['extent'][1] *= 10
        self.assertFalse(verify_dimensions(AURORA, [response(good)], history)[0]['success'])

    def test_identity_shape_complete_evidence_and_unique_labels(self):
        task = 'Create cylinder diameter 20 meters height 50 cm named Base.'
        good = record('Base')
        self.assertTrue(verify_dimensions(task, [response([good])])[0]['success'])
        cases = [[record('Other')], [record('Base', shape='cube')], [good, good],
                 [{'label': 'Base', 'primitive': 'cylinder'}], []]
        for actors in cases:
            with self.subTest(actors=actors):
                self.assertFalse(verify_dimensions(task, [response(actors)])[0]['success'])
        self.assertFalse(verify_dimensions(task, [response([good], True)])[0]['success'])
        self.assertTrue(verify_dimensions(task, [response([good]), response([good])])[0]['success'])

    def test_source_mesh_can_establish_primitive_identity(self):
        task = 'Create cylinder diameter 20 m height 50 cm named Base'
        actor = record('Base')
        actor.pop('primitive')
        actor['static_mesh'] = '/Engine/BasicShapes/Cylinder.Cylinder'
        self.assertTrue(verify_dimensions(task, [response([actor])])[0]['success'])
        actor['static_mesh'] = '/Game/UnrelatedCylinder.UnrelatedCylinder'
        self.assertFalse(verify_dimensions(task, [response([actor])])[0]['success'])

    def test_partial_batches_and_existing_scale_changes(self):
        self.assertEqual(validate_dimension_plan(AURORA, [command()]), [])
        task = 'Change cylinder diameter 20 m height 50 cm named Base'
        actor = record('Base', (20000, 20000, 50))
        actor['scale'] = [200, 200, .5]
        history = [{'phase': 'research', 'result': response([actor])}]
        edit = {'action': 'level.set_actor_transform', 'arguments': {'actor_label': 'Base', 'transform': {'scale': [20, 20, .5]}}}
        self.assertEqual(validate_dimension_plan(task, [edit], history), [])
        edit['arguments']['transform']['scale'] = [200, 200, .5]
        self.assertTrue(validate_dimension_plan(task, [edit], history))

    def test_irrelevant_and_ambiguous_requests_do_not_acquire_dimensions(self):
        for task in ['Inspect materials', 'Create a robot 2 meters high', 'Create sphere and cylinder diameter 2 m height 1 m',
                     'Create cylinder diameter 2 height 3', 'Create cylinder diameter 0 m height 1 m']:
            with self.subTest(task=task):
                self.assertIsNone(extract_dimensions(task))
                self.assertEqual(dimension_probes(task), [])
                self.assertEqual(validate_dimension_plan(task, [command()]), [])
                self.assertEqual(verify_dimensions(task, []), [])

    def test_units_counts_decimal_values_and_probe_scope(self):
        self.assertEqual(extract_dimensions('Создай сферу диаметром 2,5 метра')['dimensions_cm'], [[250, 250, 250]])
        self.assertEqual(extract_dimensions('Create 3 spheres diameter 0.5 m')['dimensions_cm'], [[50, 50, 50]] * 3)
        self.assertEqual(extract_dimensions('Создай куб стороной 2 метра')['dimensions_cm'], [[200, 200, 200]])
        self.assertEqual(dimension_probes(AURORA)[0]['command']['arguments']['query'], 'Aurora_Reactor')
        task = 'Create cylinder diameter 2 m height 50 cm named Base'
        self.assertEqual(dimension_probes(task)[0]['command']['arguments']['actor_label'], 'Base')
        self.assertEqual(dimension_probes('Create cylinder diameter 2 m height 50 cm'), [])

    def test_evaluation_suite_has_independent_expected_sizes(self):
        suite = json.loads((Path(__file__).resolve().parents[1] / 'evals/dimension-tasks.json').read_text(encoding='utf8'))
        self.assertGreaterEqual(len(suite['cases']), 50)
        for case in suite['cases']:
            with self.subTest(case=case['id']):
                self.assertEqual(extract_dimensions(case['task'])['dimensions_cm'], case['dimensions_cm'])
                self.assertEqual(verify_dimensions(case['task'], [response(case['actors'])])[0]['success'], case['expected_success'])


if __name__ == '__main__':
    unittest.main()
