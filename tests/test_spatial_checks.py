import unittest

from unreal_harness.unreal.spatial.checks import check_geometry


def cube(label, xyz, scale=(1, 1, 1), yaw=0):
    return {'action': 'level.create_primitive', 'arguments': {'shape': 'cube', 'actor_label': label,
            'transform': {'location': list(xyz), 'scale': list(scale), 'rotation': [0, yaw, 0]}}}


class SpatialChecksTests(unittest.TestCase):
    def test_ordered_series_detects_gap_and_missing_closure(self):
        commands = [cube('Row_1', (0, 0, 0)), cube('Row_2', (100, 0, 0)), cube('Row_3', (200, 0, 0))]
        rule = {'kind': 'connected', 'labels': ['Row_*'], 'tolerance': 0.1}
        self.assertEqual(check_geometry(commands, [rule]), [])
        self.assertTrue(check_geometry(commands, [dict(rule, closed=True)]))
        commands[1]['arguments']['transform']['location'][0] = 110
        self.assertTrue(check_geometry(commands, [rule]))

    def test_oriented_boxes_do_not_use_world_aligned_overlap(self):
        commands = [cube('A', (0, 0, 0), (4, .1, 1), 45), cube('B', (-15, 15, 0), (4, .1, 1), 45)]
        rule = {'kind': 'no_overlap', 'labels': ['A', 'B']}
        self.assertEqual(check_geometry(commands, [rule]), [])
        commands[1]['arguments']['transform']['location'] = [0, 0, 0]
        self.assertTrue(check_geometry(commands, [rule]))

    def test_clearance_requires_free_width_and_height(self):
        rule = {'kind': 'clearance', 'labels': ['Wall'], 'start': [-500, 0, 100],
                'end': [500, 0, 100], 'width': 200, 'height': 180}
        self.assertEqual(check_geometry([cube('Wall', (0, 200, 100))], [rule]), [])
        self.assertTrue(check_geometry([cube('Wall', (0, 100, 100))], [rule]))

    def test_native_results_override_intended_position(self):
        commands = [cube('A', (0, 0, 0)), cube('B', (200, 0, 0))]
        rule = {'kind': 'distance', 'labels': ['A', 'B'], 'minimum': 150}
        self.assertEqual(check_geometry(commands, [rule]), [])
        actors = [{'label': name, 'location': [0, 0, 0], 'rotation': [0, 0, 0], 'scale': [1, 1, 1],
                   'static_mesh': '/Engine/BasicShapes/Cube.Cube'} for name in ('A', 'B')]
        self.assertTrue(check_geometry(commands, [rule], actors))
        self.assertTrue(check_geometry(commands, [rule], actors[:1]))

    def test_count_size_orientation_and_ambiguous_names(self):
        commands = [cube('A', (0, 0, 0), (2, 1, 1), 360)]
        rules = [{'kind': 'count', 'labels': ['*'], 'minimum': 1, 'maximum': 1},
                 {'kind': 'size', 'labels': ['A'], 'minimum': [200, 100, 100], 'maximum': [200, 100, 100]},
                 {'kind': 'orientation', 'labels': ['A'], 'rotation': [0, 0, 0]}]
        self.assertEqual(check_geometry(commands, rules), [])
        self.assertTrue(check_geometry(commands, [dict(rules[0], labels=['A', 'A'])]))
        self.assertTrue(check_geometry(commands * 2, rules))
        self.assertTrue(check_geometry(commands, [{'kind': 'unsupported', 'labels': ['A']}]))


if __name__ == '__main__':
    unittest.main()
