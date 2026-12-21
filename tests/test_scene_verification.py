import copy
import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.unreal.scene.program import compile_program, readback


def walkway():
    return {'layout': {'groups': [
        {'name': 'Deck', 'shape': 'cube', 'center': [0, 0, 10], 'size': [200, 150, 20],
         'pattern': {'kind': 'line', 'count': 2, 'step': [200, 0, 0]}}]},
        'constraints': [
            {'kind': 'surface', 'points': [[-200, 0, 20], [200, 0, 20]], 'width': 140,
             'labels': ['Deck_*'], 'closed': False},
            {'kind': 'observed', 'labels': ['Deck_*'], 'properties': {
                'hidden': False, 'collision.actor_enabled': True, 'collision.pawn_response': 'BLOCK'}}]}


def native_deck():
    return [dict(c['arguments']['transform'], label=c['arguments']['actor_label'], primitive='cube',
                 static_mesh='/Engine/BasicShapes/Cube.Cube', hidden=False,
                 collision={'actor_enabled': True, 'pawn_response': 'BLOCK', 'enabled': 'QUERY_AND_PHYSICS',
                            'trace_flag': 'CTF_USE_DEFAULT', 'effective_trace_flag': 'CTF_USE_SIMPLE_AND_COMPLEX', 'boxes': [
                                {'center': [0, 0, 0], 'size': [100, 100, 100], 'rotation': [0, 0, 0]}]})
            for c in compile_program(walkway())]


class SceneVerificationTests(unittest.TestCase):
    def test_negotiated_runtime_must_support_all_required_measurements(self):
        from unreal_harness.unreal.contracts.action_contract import describe_contract
        from unreal_harness.unreal.scene.verification import require_inspection_support
        catalog = copy.deepcopy(describe_contract(['level.inspect']))
        program, evidence = walkway(), []
        compile_program(program, evidence=evidence)
        require_inspection_support(catalog, program['constraints'], evidence)
        props = catalog[0]['result_schema']['properties']['actors']['items']['properties']
        del props['collision']['properties']['boxes']
        with self.assertRaisesRegex(ValueError, 'collision.boxes'):
            require_inspection_support(catalog, program['constraints'], evidence)
        require_inspection_support(catalog, program['constraints'][:1], evidence[:1])

    def test_design_never_certifies_runtime_properties_and_reload_uses_fresh_data(self):
        program = walkway()
        evidence = []
        commands = compile_program(program, evidence=evidence)
        self.assertEqual(len(commands), 2)
        self.assertEqual([r['status'] for r in evidence], ['passed', 'pending', 'pending'])
        self.assertEqual(evidence[-1]['kind'], 'collision_surface')
        actors = native_deck()
        responses = [{'success': True, 'commands': [{'success': True, 'data': {'actors': actors}}]}]
        verified = []
        readback(program, responses, evidence=verified)
        self.assertEqual([r['status'] for r in verified], ['passed', 'passed', 'passed'])
        for value, status in [({'pawn_response': 'IGNORE', 'actor_enabled': True}, 'failed'), ({}, 'unavailable')]:
            fresh = copy.deepcopy(responses)
            fresh[0]['commands'][0]['data']['actors'][1]['collision'] = value
            results = []
            with self.assertRaisesRegex(ValueError, 'Deck_002'):
                readback(program, fresh, phase='reopened', evidence=results)
            self.assertEqual(results[1]['status'], status)
        with self.assertRaisesRegex(ValueError, 'Missing scene'):
            readback(program, [], phase='reopened')

    def test_native_collision_is_independent_of_visible_geometry(self):
        for phase in ('as_built', 'reopened'):
            for defect in ('protrusion', 'gap', 'unavailable'):
                with self.subTest(phase=phase, defect=defect):
                    actors = native_deck()
                    collision = actors[0]['collision']
                    if defect == 'protrusion':
                        collision['boxes'].append({'center': [48, 0, 50], 'size': [4, 4, 2], 'rotation': [0, 0, 0]})
                    elif defect == 'gap':
                        collision['boxes'][0]['size'][0] = 99
                    else:
                        del collision['boxes']
                    results = []
                    responses = [{'success': True, 'commands': [{'success': True, 'data': {'actors': actors}}]}]
                    with self.assertRaisesRegex(ValueError, 'collision_surface'):
                        readback(walkway(), responses, phase=phase, evidence=results)
                    self.assertEqual([r['status'] for r in results[:2]], ['passed', 'passed'])
                    self.assertEqual(results[-1]['status'], 'unavailable' if defect == 'unavailable' else 'failed')
                    if defect == 'protrusion':
                        self.assertIn('protrudes', results[-1]['reason'])

    def test_invalid_targets_or_coverage_are_blocked_before_mutations(self):
        program = walkway()
        program['constraints'][1]['labels'] = ['Other']
        with self.assertRaisesRegex(ValueError, 'Missing labels'):
            compile_program(program)
        program = walkway()
        program['layout']['groups'][0]['size'][0] = 199
        with self.assertRaisesRegex(ValueError, 'surface'):
            compile_program(program)
        program = walkway()
        program['layout']['groups'][0]['shape'] = 'sphere'
        with self.assertRaisesRegex(ValueError, 'verified cube'):
            compile_program(program)

    def test_review_cannot_block_on_scheduled_measurement_or_skip_design_defect(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        program, evidence = walkway(), []
        compile_program(program, evidence=evidence)
        answers = [{'verdict': 'uncertain', 'finding': 'rule_2', 'reason': 'No measurement yet'},
                   {'verdict': 'incomplete', 'finding': 'uncovered_requirement', 'reason': 'Missing railings'}]
        replies = [{'choices': [{'message': {'content': json.dumps(x)}}]} for x in answers]
        with patch.object(planner, '_request', side_effect=replies) as request:
            review = planner.review_spatial_plan('Build a walkway with railings', {
                'phase': 'design', 'design': program, 'verification': evidence})
        self.assertEqual(request.call_count, 2)
        payload = json.loads(request.call_args.args[0]['messages'][1]['content'])
        self.assertEqual([a['location'][0] for a in payload['planned_actors']], [-100, 100])
        self.assertEqual(payload['planned_actors'][0]['size_cm'], [200, 150, 20])
        self.assertNotIn('design', payload)
        self.assertEqual(review, answers[-1])
