import copy
import math
import unittest

from unreal_harness.unreal.spatial.measurements import compile_layout, spatial_schema


def group(name='Column', **values):
    result = dict(name=name, shape='cube', center=[100, 200, 300], size=[100, 200, 50], pattern={'kind': 'single'})
    result.update(values)
    return result


class SpatialTests(unittest.TestCase):
    def test_single_preserves_world_units_and_input(self):
        plan = {'groups': [group(color=[1, 0, 0, 1])]}
        before = copy.deepcopy(plan)
        commands = compile_layout(plan)
        self.assertEqual(plan, before)
        args = commands[0]['arguments']
        self.assertEqual(args['transform'], dict(location=[100, 200, 300], rotation=[0, 0, 0], scale=[1, 2, .5]))
        self.assertEqual(args['color'], [1, 0, 0, 1])
        self.assertEqual(args['actor_label'], 'Column')

    def test_centered_grid_and_line(self):
        commands = compile_layout({'groups': [group(pattern={'kind': 'line', 'count': 4, 'step': [100, 0, 0]})]})
        self.assertEqual([c['arguments']['transform']['location'][0] for c in commands], [-50, 50, 150, 250])
        commands = compile_layout({'groups': [group(pattern={'kind': 'grid', 'counts': [2, 2, 1], 'step': [100, 200, 0]})]})
        self.assertEqual([c['arguments']['transform']['location'] for c in commands], [[50, 100, 300], [50, 300, 300], [150, 100, 300], [150, 300, 300]])
        self.assertEqual(len({c['arguments']['actor_label'] for c in commands}), 4)

    def test_circle_tangent_and_partial_arc(self):
        g = group(center=[0, 0, 10], rotation=[0, 15, 0], pattern={'kind': 'radial', 'count': 4, 'radius': 100, 'orient': 'tangent'})
        commands = compile_layout({'groups': [g]})
        for command, angle in zip(commands, [0, 90, 180, 270]):
            transform = command['arguments']['transform']
            self.assertAlmostEqual(math.hypot(*transform['location'][:2]), 100)
            self.assertEqual(transform['rotation'], [0, angle + 105, 0])
        g['pattern'].update(count=3, sweep_angle=180, start_angle=90)
        positions = [c['arguments']['transform']['location'] for c in compile_layout({'groups': [g]})]
        self.assertAlmostEqual(positions[0][1], 100)
        self.assertAlmostEqual(positions[-1][1], -100)

    def test_budget_is_checked_before_generating_large_grid(self):
        with self.assertRaisesRegex(ValueError, 'object budget'):
            compile_layout({'groups': [group(pattern={'kind': 'grid', 'counts': [2000, 2000, 2000], 'step': [1, 1, 1]})]})
        commands = compile_layout({'groups': [group(pattern={'kind': 'line', 'count': 201, 'step': [1, 0, 0]})]}, max_objects=201)
        self.assertEqual(len(commands), 201)

    def test_rejects_ambiguous_invalid_or_nonfinite_layout(self):
        bad = [group(size=[0, 1, 1]), group(center=[float('nan'), 0, 0]),
               group(center=[True, 0, 0]), group(name='../../Bad'),
               group(pattern={'kind': 'line', 'count': 2, 'step': [0, 0, 0]}),
               group(pattern={'kind': 'grid', 'counts': [2, 1, 1], 'step': [0, 0, 0]}),
               group(pattern={'kind': 'radial', 'count': 3, 'radius': -1}),
               group(material='/Game/M.M', color=[1, 0, 0, 1])]
        for g in bad:
            with self.subTest(g=g), self.assertRaises(ValueError):
                compile_layout({'groups': [g]})
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            compile_layout({'groups': [group(), group()]})

    def test_plane_thickness_and_schema_are_independent(self):
        commands = compile_layout({'groups': [group(shape='plane', size=[200, 300, 4])]})
        self.assertEqual(commands[0]['arguments']['transform']['scale'], [2, 3, 1])
        first = spatial_schema()
        first.clear()
        self.assertIn('groups', spatial_schema()['properties'])
