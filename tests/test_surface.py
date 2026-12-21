import math
import unittest
from unittest.mock import patch

from unreal_harness.unreal.spatial.surface import verify_surface
from unreal_harness.unreal.spatial.checks import _axes


def box(x, y, sx, sy, top=0, yaw=0):
    return ((x, y, top-5), _axes((0, yaw, 0)), (sx/2, sy/2, 5), (sx, sy, 10), (0, yaw, 0))


def rule(points=None, width=20, closed=False):
    return {'kind': 'surface', 'labels': ['Support_*'], 'points': points or [[0,0,0],[100,0,0]],
            'width': width, 'closed': closed}


class SurfaceTests(unittest.TestCase):
    def test_multiple_supports_cover_whole_segment(self):
        verify_surface(rule(), {'a': box(25,0,50,20), 'b': box(75,0,50,20)})

    def test_gap_between_supports_fails(self):
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(rule(), {'a': box(24.99,0,49.98,20), 'b': box(75.01,0,49.98,20)})

    def test_centerline_coverage_does_not_prove_width(self):
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(rule(), {'a': box(50,0,100,19.9)})

    def test_step_is_not_a_coplanar_support(self):
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(rule(), {'a': box(25,0,50,20), 'b': box(75,0,50,20,top=1)})

    def test_rotated_support(self):
        t = 100/math.sqrt(2)
        verify_surface(rule([[0,0,0],[t,t,0]]), {'a': box(t/2,t/2,100,20,yaw=45)})

    def test_open_corner_requires_miter_coverage(self):
        r = rule([[0,0,0],[100,0,0],[100,100,0]])
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(r, {'a': box(50,0,100,20), 'b': box(100,50,20,100)})
        verify_surface(r, {'a': box(55,0,110,20), 'b': box(100,45,20,110)})

    def test_closed_path(self):
        r = rule([[0,0,0],[100,0,0],[100,100,0],[0,100,0]], closed=True)
        verify_surface(r, {'a': box(50,0,120,20), 'b': box(100,50,20,120),
                           'c': box(50,100,120,20), 'd': box(0,50,20,120)})
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(r, {'a': box(50,0,120,20), 'b': box(100,50,20,120),
                               'c': box(50,100,120,20)})

    def test_interior_hole_is_detected(self):
        supports = {'a':box(10,0,20,20), 'b':box(90,0,20,20),
                    'c':box(50,-6,60,8), 'd':box(50,6,60,8)}
        with self.assertRaisesRegex(ValueError, 'uncovered'):
            verify_surface(rule(), supports)

    def test_bad_path_rejected(self):
        cases = [rule([[0,0,0],[0,0,0]]), rule([[0,0,0],[100,0,1]]),
                 rule([[0,0,0],[100,0,0],[0,0,0]]), rule(width=float('nan'))]
        for r in cases:
            with self.subTest(rule=r), self.assertRaises(ValueError):
                verify_surface(r, {'a':box(50,0,100,20)})

    def test_complexity_fails_closed(self):
        with patch('unreal_harness.unreal.spatial.surface._MAX_CLIPS', 0), self.assertRaisesRegex(ValueError,'complexity'):
            verify_surface(rule(), {'a': box(50,0,100,20)})


if __name__ == '__main__':
    unittest.main()
