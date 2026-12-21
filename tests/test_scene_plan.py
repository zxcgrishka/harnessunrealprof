import unittest

from unreal_harness.verification.acceptance import evaluate_criteria
from unreal_harness.unreal.scene.plan import scene_criteria


class ScenePlanTests(unittest.TestCase):
    def test_prefix_requires_a_matching_label_and_does_not_relax_exact_names(self):
        from unreal_harness.unreal.recipes import coverage_errors
        check = {'command': {'action': 'level.inspect', 'arguments': {'query': 'Aurora_Reactor'}},
                 'path': 'actors', 'operator': 'contains', 'value': {'label': 'Aurora_Reactor_Base'}}
        self.assertEqual(coverage_errors('Присвой префикс Aurora_Reactor', [check]), [])
        self.assertTrue(coverage_errors('Назови объект Aurora_Reactor', [check]))
        check['value'] = {'label': 'Other'}
        self.assertTrue(coverage_errors('Присвой префикс Aurora_Reactor', [check]))

    def test_material_must_match_the_requested_actor(self):
        path = '/Game/Aurora/M_Steel'
        self.commands[0]['arguments']['material'] = path
        checks = scene_criteria('Create Test_Actor', self.commands[:1])
        actor = {'label': 'Test_Actor', 'primitive': 'cube', 'location': [0, 0, 100], 'scale': [1, 1, 1]}
        other = dict(actor, label='Other', material=path + '.M_Steel')
        reply = {'success': True, 'commands': [{'id': checks[0]['command']['id'], 'success': True,
                                                'data': {'actors': [actor, other]}}]}
        self.assertFalse(evaluate_criteria(checks, [reply])[0]['success'])
        actor['material'] = other['material']
        self.assertTrue(evaluate_criteria(checks, [reply])[0]['success'])

    def test_named_material_excludes_generated_surface(self):
        for key, value in [('color', [0, 0, 0, 1]), ('metallic', 0), ('roughness', 0.5)]:
            args = self.commands[0]['arguments']
            args['material'] = '/Game/Aurora/M_Steel'
            args[key] = value
            with self.assertRaisesRegex(ValueError, 'material cannot be combined'):
                scene_criteria('Create Test_Actor', self.commands[:1])
            del args[key]

    def setUp(self):
        self.commands = [
            {'id': 'create', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cube', 'actor_label': 'Test_Actor', 'transform': {'location': [0, 0, 100]}}},
            {'id': 'move', 'action': 'level.set_actor_transform',
             'arguments': {'actor_label': 'Test_Actor', 'transform': {'location': [10, 20, 30], 'scale': [2, 1, 1]}}},
        ]

    def test_final_readback_matches_shape_identity_and_transform_together(self):
        checks = scene_criteria('Create Test_Actor and move to location=[10,20,30]', self.commands)
        probe = checks[0]['command']
        actor = {'label': 'Test_Actor', 'primitive': 'cube', 'location': [10, 20, 30], 'scale': [2, 1, 1]}
        reply = {'success': True, 'commands': [{'id': probe['id'], 'success': True, 'data': {'actors': [actor]}}]}
        self.assertTrue(evaluate_criteria(checks, [reply])[0]['success'])
        actor['primitive'] = 'sphere'
        self.assertFalse(evaluate_criteria(checks, [reply])[0]['success'])

    def test_missing_explicit_transform_is_rejected(self):
        with self.assertRaisesRegex(ValueError, 'omitted an explicit transform'):
            scene_criteria('Move Test_Actor to location=[50,60,70]', self.commands)

    def test_unsupported_write_is_rejected(self):
        with self.assertRaises(ValueError):
            scene_criteria('Save', [{'id': 'save', 'action': 'project.save', 'arguments': {}}])

    def test_existing_actor_label_in_history_is_rejected(self):
        history = [{'phase': 'research', 'result': {'commands': [
            {'action': 'level.inspect', 'success': True, 'data': {'actors': [{'label': 'Machine-1', 'name': 'StaticMeshActor_1'}]}}
        ]}}]
        commands = [{'id': 'create', 'action': 'level.create_primitive',
                     'arguments': {'shape': 'cube', 'actor_label': 'Machine-1'}}]
        with self.assertRaisesRegex(ValueError, 'already exists'):
            scene_criteria('Create a simple car in the middle of the map', commands, history=history)

    def test_multi_actor_scene_criteria_share_single_probe_command(self):
        commands = [
            {'id': 'body', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cube', 'actor_label': 'CarBody', 'transform': {'location': [0, 0, 50]}}},
            {'id': 'wheel', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cylinder', 'actor_label': 'WheelFL', 'transform': {'location': [80, 60, 25]}}},
        ]
        checks = scene_criteria('сделай простенькую машину посередине карты', commands)
        self.assertEqual(len(checks), 2)
        self.assertEqual(checks[0]['command']['arguments'], {'limit': 5000})
        self.assertEqual(checks[1]['command']['arguments'], {'limit': 5000})

    def test_scene_criteria_verifies_color_rotation_and_attach_to(self):
        commands = [
            {'id': 'chassis', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cube', 'actor_label': 'Car_Chassis', 'color': [0.8, 0.1, 0.1, 1.0],
                           'transform': {'location': [0, 0, 45], 'scale': [4.0, 1.8, 0.4]}}},
            {'id': 'wheel_fl', 'action': 'level.create_primitive',
             'arguments': {'shape': 'cylinder', 'actor_label': 'Car_Wheel_FL', 'color': [0.08, 0.08, 0.08, 1.0],
                           'attach_to': 'Car_Chassis',
                           'transform': {'location': [120, 95, 35], 'rotation': [0, 0, 90], 'scale': [0.7, 0.7, 0.25]}}},
        ]
        checks = scene_criteria('сделай машину', commands)
        self.assertEqual(checks[0]['value']['color'], [0.8, 0.1, 0.1, 1.0])
        self.assertEqual(checks[1]['value']['attach_to'], 'Car_Chassis')
        self.assertEqual(checks[1]['value']['rotation'], [0, 0, 90])
        bad_attach = [{'id': 'orphan', 'action': 'level.create_primitive',
                       'arguments': {'shape': 'cube', 'actor_label': 'Part', 'attach_to': 'MissingParent'}}]
        with self.assertRaisesRegex(ValueError, 'attach_to target'):
            scene_criteria('сделай деталь', bad_attach)

    def test_review_bounded_plan_enforces_wheel_rotation_and_multipart_structure(self):
        from unreal_harness.unreal.planner import OpenAICompatiblePlanner
        planner = OpenAICompatiblePlanner(model='test', profile={'probe_schema': False})
        unrotated_wheel = [
            {'id': 'b', 'action': 'level.create_primitive', 'arguments': {'shape': 'cube', 'actor_label': 'Chassis', 'color': [1, 0, 0, 1], 'transform': {'location': [0, 0, 45], 'scale': [4, 1.8, 0.4]}}},
            {'id': 'w1', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Wheel_FL', 'color': [0.1, 0.1, 0.1, 1], 'attach_to': 'Chassis', 'transform': {'location': [100, -80, 35], 'scale': [0.7, 0.7, 0.25]}}},
            {'id': 'w2', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Wheel_FR', 'color': [0.1, 0.1, 0.1, 1], 'attach_to': 'Chassis', 'transform': {'location': [100, 80, 35], 'scale': [0.7, 0.7, 0.25]}}},
        ]
        verdict = planner.review_bounded_plan('сделай машину', unrotated_wheel, {})
        self.assertEqual(verdict['verdict'], 'incomplete')
        self.assertIn('rotation:[0, 0, 90]', verdict['reason'])
        good_car = [
            {'id': 'c1', 'action': 'level.create_primitive', 'arguments': {'shape': 'cube', 'actor_label': 'Car_Chassis', 'color': [0.8, 0.1, 0.1, 1], 'transform': {'location': [0, 0, 45], 'scale': [4, 1.8, 0.4]}}},
            {'id': 'c2', 'action': 'level.create_primitive', 'arguments': {'shape': 'cube', 'actor_label': 'Car_Cabin', 'color': [0.8, 0.1, 0.1, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [-20, 0, 85], 'scale': [2, 1.6, 0.45]}}},
            {'id': 'c3', 'action': 'level.create_primitive', 'arguments': {'shape': 'cube', 'actor_label': 'Car_Windshield', 'color': [0.15, 0.25, 0.38, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [85, 0, 82], 'rotation': [-30, 0, 0], 'scale': [0.1, 1.5, 0.45]}}},
            {'id': 'w1', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Car_Wheel_FL', 'color': [0.08, 0.08, 0.08, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [120, -95, 35], 'rotation': [0, 0, 90], 'scale': [0.7, 0.7, 0.25]}}},
            {'id': 'w2', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Car_Wheel_FR', 'color': [0.08, 0.08, 0.08, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [120, 95, 35], 'rotation': [0, 0, 90], 'scale': [0.7, 0.7, 0.25]}}},
            {'id': 'w3', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Car_Wheel_RL', 'color': [0.08, 0.08, 0.08, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [-120, -95, 35], 'rotation': [0, 0, 90], 'scale': [0.7, 0.7, 0.25]}}},
            {'id': 'w4', 'action': 'level.create_primitive', 'arguments': {'shape': 'cylinder', 'actor_label': 'Car_Wheel_RR', 'color': [0.08, 0.08, 0.08, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [-120, 95, 35], 'rotation': [0, 0, 90], 'scale': [0.7, 0.7, 0.25]}}},
        ]
        from unittest.mock import patch
        with patch.object(planner, '_structured', return_value={'verdict': 'matches', 'reason': 'reviewed'}) as review:
            verdict = planner.review_bounded_plan('сделай машину', good_car, {})
            review.assert_called_once()
        self.assertEqual(verdict['verdict'], 'matches')
        disconnected = list(good_car) + [
            {'id': 'float', 'action': 'level.create_primitive', 'arguments': {'shape': 'sphere', 'actor_label': 'Car_Floating_Orb', 'color': [1, 1, 0, 1], 'attach_to': 'Car_Chassis', 'transform': {'location': [0, 0, 500], 'scale': [0.5, 0.5, 0.5]}}},
        ]
        with self.assertRaisesRegex(ValueError, 'disconnected'):
            scene_criteria('сделай машину', disconnected, scene_kind='composite_assembly')
