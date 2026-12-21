import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.session.agent import TaskAgent
from unreal_harness.unreal.scene.program import compile_program
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.planning.prompt_plan import run_prompt


def gallery():
    return {'layout': {'groups': [
        {'name': 'Base', 'shape': 'cube', 'size': [800, 400, 40], 'center': [0, 0, 20],
         'pattern': {'kind': 'single'}},
        {'name': 'Pillar', 'shape': 'cylinder', 'size': [60, 60, 300], 'center': [0, 0, 190],
         'pattern': {'kind': 'grid', 'counts': [4, 2, 1], 'step': [180, 240, 0]}}]},
        'constraints': [{'kind': 'no_overlap', 'labels': ['Pillar_*']},
                        {'kind': 'clearance', 'labels': ['Pillar_*'], 'start': [-350, 0, 180],
                         'end': [350, 0, 180], 'width': 100, 'height': 220}]}


class Planner:
    profile = {'max_mutations': 3, 'progress_step_cap': 12}

    def next_step(self, task, context):
        self._resolved_capability_scope = {'task': task, 'spatial': True}
        return {'status': 'act', 'commands': [{'action': 'level.inspect', 'arguments': {}, 'id': 'read'}]}

    def prepare_spatial_plan(self, task, context):
        return gallery()

    def review_spatial_plan(self, task, context):
        return {'verdict': 'matches', 'reason': 'Layout contains a clear passage'}


class World:
    timeout = 5

    def __init__(self):
        self.actors = []
        self.writes = []
        self.preflights = []

    def submit(self, doc, **kwargs):
        output = []
        if doc.get('dry_run'):
            self.preflights.append(doc['commands'])
            return {'commands': [], 'success': True}
        for cmd in doc['commands']:
            action, args = cmd['action'], cmd['arguments']
            changed = []
            if action == 'system.capabilities':
                data = {'actions': ['level.inspect', 'level.create_primitive', 'project.save']}
            elif action == 'level.inspect':
                actors = [a for a in self.actors if args.get('query', '') in a['label']]
                data = {'actors': copy.deepcopy(actors), 'total': len(actors), 'truncated': False}
            elif action == 'level.create_primitive':
                assert doc['commands'] in self.preflights
                label = args['actor_label']
                self.actors.append(dict(args['transform'], label=label, primitive=args['shape'],
                                        static_mesh='/Engine/BasicShapes/' + args['shape']))
                changed = ['/Game/Gallery.Gallery:PersistentLevel.' + label]
                data = {'actor_label': label, 'actor_path': changed[0]}
                self.writes.append(label)
            else:
                raise AssertionError(action)
            output.append(dict(action=action, id=cmd['id'], data=data, success=True, changed_objects=changed))
        return {'commands': output, 'success': True,
                'changed_objects': [p for c in output for p in c['changed_objects']]}


class ProgramTests(unittest.TestCase):
    def test_existing_actor_checked_before_build_and_again_on_readback(self):
        from unreal_harness.unreal.scene.program import milestones, readback
        world = World()
        anchor = dict(label='Anchor', location=[2000, 0, 0], rotation=[0, 0, 0],
                      scale=[1, 1, 1], static_mesh='/Engine/BasicShapes/Cube.Cube')
        world.actors.append(anchor)
        program = gallery()
        program['constraints'].append({'kind': 'distance', 'labels': ['Base', 'Anchor'], 'minimum': 1000})
        with self.assertRaisesRegex(ValueError, 'Missing labels'):
            compile_program(program)
        with self.assertRaisesRegex(ValueError, 'ambiguous'):
            compile_program(program, existing=[anchor, anchor])
        planner = Planner()
        with patch.object(planner, 'prepare_spatial_plan', return_value=program):
            report = TaskAgent(world, planner).run('Build a gallery away from the anchor')
        self.assertTrue(report['success'], report.get('error'))
        self.assertNotIn('Anchor', world.writes)
        probes, _ = milestones(program, False)
        def verify():
            return readback(program, [world.submit({'commands': [p['command']]}) for p in probes])
        self.assertEqual(len(verify()), 9)
        anchor['location'][0] = 100
        with self.assertRaisesRegex(ValueError, 'Invalid distance'):
            verify()
        world.actors.remove(anchor)
        with self.assertRaisesRegex(ValueError, 'Missing labels'):
            verify()

    def test_clearance_uses_center_height_above_support(self):
        program = gallery()
        corridor = program['constraints'][1]
        corridor['labels'].append('Base')
        corridor['start'][2] = corridor['end'][2] = 41
        with self.assertRaisesRegex(ValueError, 'bottom Z=-69'):
            compile_program(program)
        corridor['start'][2] = corridor['end'][2] = 150
        self.assertEqual(len(compile_program(program)), 9)

    def test_spatial_contract_survives_unconstrained_formats_and_corrections(self):
        from unreal_harness.unreal.scene.program import program_schema
        for mode in ('json_object', 'text'):
            with self.subTest(mode=mode):
                planner = OpenAICompatiblePlanner(model='fixture', profile={
                    'probe_schema': False, 'response_format': mode, 'allow_text': True})
                planner.prompt_context = {'original_request': 'Build a gallery'}
                answers = [{'prompt_plan': {}, 'groups': []}, {'layout': gallery()['layout']},
                           gallery(), {'verdict': 'matches', 'reason': 'Fits'}]
                replies = [{'choices': [{'message': {'content': json.dumps(x)}}]} for x in answers]
                with patch.object(planner, '_request', side_effect=replies) as request:
                    plan = planner.prepare_spatial_plan('Gallery', {'object_limit': 10, 'command_budget': 40})
                    self.assertEqual(plan, gallery())
                    planner.review_spatial_plan('Gallery', {'design': plan})
                self.assertEqual(request.call_count, 4)
                for index, call in enumerate(request.call_args_list):
                    system = call.args[0]['messages'][0]['content']
                    contract = json.loads(system.split('Required output JSON Schema: ')[1])
                    if index < 3:
                        from unreal_harness.providers.dialect import shared_schema
                        self.assertEqual(contract, shared_schema(program_schema()))
                    else:
                        self.assertEqual(contract['required'], ['verdict', 'reason'])

    def test_placement_uses_one_inventory_and_native_checks_without_rule_generation(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        world = World()
        support = {'label': 'Existing', 'location': [0, 0, -10], 'primitive': 'cube',
                   'scale': [10, 10, .2], 'rotation': [0, 0, 0]}
        world.actors.append(copy.deepcopy(support))
        answers = [{'tasks': [{'title': 'Make a display', 'access': 'write', 'spatial': True,
                              'covers': ['req_1'], 'verification': 'inspect'}]},
                   {'layout': gallery()['layout']},
                   {'requirements': [{'id': 'req_1', 'status': 'verified', 'reason': 'Native checks prove display'}]}]
        replies = [{'choices': [{'message': {'content': json.dumps(value)}}]} for value in answers]
        agent = TaskAgent(world, planner)
        with patch.object(planner, '_request', side_effect=replies) as request, \
                patch.object(planner, 'next_step', side_effect=AssertionError('duplicate research')), \
                patch.object(planner, 'review_spatial_plan', side_effect=AssertionError('duplicate review')):
            result = run_prompt(agent, 'Build a display on Existing')
        self.assertTrue(result['success'], result.get('error'))
        self.assertEqual(len(world.writes), 9)
        self.assertEqual(world.actors[0], support)
        self.assertEqual(request.call_count, 3)
        self.assertEqual(sum(e.get('phase') == 'research' and e['kind'] == 'unreal_request'
                             for e in agent.events), 1)
        self.assertEqual(agent.scene_program['mode'], 'placement')
        self.assertEqual(agent.scene_program['constraints'], [])

    def test_wire_plan_and_semantic_reviews_are_executed_for_selected_layout(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        answers = [{'tasks': [{'title': 'Build a gallery', 'access': 'write', 'spatial': True,
                              'covers': ['req_1'], 'verification': 'inspect', 'relationships': True}]},
                   gallery(), {'verdict': 'matches', 'reason': 'Design fits'},
                   {'verdict': 'matches', 'reason': 'Measured dimensions fit'},
                   {'requirements': [{'id': 'req_1', 'status': 'verified', 'reason': 'Native checks prove gallery'}]}]
        replies = [{'choices': [{'message': {'content': json.dumps(value)}}]} for value in answers]
        research = {'status': 'act', 'commands': [{'action': 'level.inspect', 'arguments': {}, 'id': 'read'}]}
        with patch.object(planner, '_request', side_effect=replies) as request, \
                patch.object(planner, 'next_step', return_value=research):
            report = run_prompt(TaskAgent(World(), planner), 'Build a gallery')
        self.assertTrue(report['success'], report.get('error'))
        evidence = json.loads(request.call_args_list[-2].args[0]['messages'][1]['content'])
        self.assertEqual(evidence['phase'], 'as_built')
        self.assertEqual(len(evidence['actors']), 9)

    def test_existing_stage_uses_current_inventory_without_inventing_disk_save(self):
        world = World()
        world.actors = [dict(label=f'Source{i}', location=[i * 200, 0, 0]) for i in range(140)]
        before = copy.deepcopy(world.actors)
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        agent = TaskAgent(world, planner)
        stage = 'Build the display. On failure save successful parts.'
        agent.prompt_plan = {'task': 'Build a display on an existing support', 'read_only': False,
                             'items': [{'title': 'Inspect Source139', 'access': 'read', 'status': 'verified'},
                                       {'title': stage, 'access': 'write', 'spatial': True, 'status': 'active'},
                                       {'title': 'Inspect result', 'access': 'read', 'status': 'planned'}]}
        reply = {'choices': [{'message': {'content': json.dumps({'layout': gallery()['layout']})}}]}
        with patch.object(planner, '_request', side_effect=[reply]) as request:
            result = agent.run(stage)
        self.assertTrue(result['success'], result.get('error'))
        self.assertEqual(request.call_count, 1)
        self.assertIn('Source139', str(request.call_args))
        self.assertEqual(world.actors[:140], before)
        self.assertEqual(len(world.writes), 9)

    def test_placement_repairs_existing_labels_before_submitting_any_writes(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        layout = gallery()['layout']
        corrected = copy.deepcopy(layout)
        corrected['groups'][0]['name'] = 'NewBase'
        answers = [{'choices': [{'message': {'content': json.dumps({'layout': value})}}]}
                   for value in (layout, corrected)]
        with patch.object(planner, '_request', side_effect=answers) as request:
            plan = planner.prepare_spatial_plan('Build a display', {
                'placement': True, 'object_limit': 20, 'command_budget': 60,
                '_inventory': [{'label': 'Base'}]})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(plan['layout'], corrected)
        self.assertIn('Existing labels: Base', str(request.call_args))

    def test_resume_reinspects_and_never_replays_previous_group(self):
        with tempfile.TemporaryDirectory() as folder:
            world = World()
            world.project_root = Path(folder)
            (world.project_root / 'Test.uproject').write_text('{}')
            agent = TaskAgent(world, Planner())
            original = agent._submit
            def pause(doc, phase):
                if doc.get('dry_run') and len(world.actors) == 1:
                    raise KeyboardInterrupt
                return original(doc, phase)
            with patch.object(agent, '_submit', side_effect=pause):
                stopped = agent.run('Build a gallery')
            self.assertEqual(len(world.writes), 1)
            planner = Planner()
            with patch.object(planner, 'prepare_spatial_plan', side_effect=AssertionError('unexpected new layout')):
                report = TaskAgent(world, planner).resume(stopped['task_id'])
            self.assertTrue(report['success'], report.get('error'))
            self.assertEqual(len(set(world.writes)), 9)
            self.assertEqual(len(world.writes), 9)

    def test_interrupted_placement_reconciles_without_replanning_or_duplicate_writes(self):
        with tempfile.TemporaryDirectory() as folder:
            world = World()
            world.project_root = Path(folder)
            (world.project_root / 'Test.uproject').write_text('{}')
            planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
            task = 'Build a display'
            answers = [{'tasks': [{'title': task, 'access': 'write', 'spatial': True,
                                   'covers': ['req_1'], 'verification': 'inspect'}]},
                       {'layout': gallery()['layout']},
                       {'requirements': [{'id': 'req_1', 'status': 'verified', 'reason': 'Native checks passed'}]}]
            replies = [{'choices': [{'message': {'content': json.dumps(x)}}]} for x in answers]
            agent = TaskAgent(world, planner)
            submit = agent._submit

            def pause(doc, phase):
                if doc.get('dry_run') and world.writes:
                    raise KeyboardInterrupt
                return submit(doc, phase)

            with patch.object(planner, '_request', side_effect=replies) as request:
                with patch.object(agent, '_submit', side_effect=pause):
                    stopped = run_prompt(agent, task)
                self.assertEqual(world.writes, ['Base'])
                resumed = TaskAgent(world, planner)
                resumed.plan_prompt = True
                inspect = {'status': 'act', 'commands': [{'id': 'read', 'action': 'level.inspect', 'arguments': {}}]}
                with patch.object(planner, 'next_step', return_value=inspect) as reconcile:
                    result = resumed.resume(stopped['task_id'])
                self.assertTrue(result['success'], result.get('error'))
                reconcile.assert_called_once()
                self.assertEqual(request.call_count, 3)
                self.assertEqual(len(set(world.writes)), 9)
                self.assertEqual(len(world.writes), 9)

    def test_hierarchical_batched_creation_with_progress_and_verified_milestones(self):
        world = World()
        agent = TaskAgent(world, Planner(), max_steps=3)
        result = agent.run('Build a colonnade with a central aisle')
        self.assertTrue(result['success'], str(result.get('error')))
        self.assertEqual(len(world.writes), 9)
        self.assertEqual(len(set(world.writes)), 9)
        self.assertGreater(result['execution_steps'], 3)
        self.assertEqual([m['status'] for m in agent.active_plan['items']], ['verified', 'verified'])
        self.assertEqual(result['visual_review']['status'], 'not_run')
        self.assertTrue(any(c['id'] == 'host_spatial' for c in result['acceptance']))

    def test_invalid_geometry_and_insufficient_budget_stop_before_writes(self):
        invalid = gallery()
        invalid['layout']['groups'][1]['pattern']['step'][0] = 20
        with self.assertRaises(ValueError):
            compile_program(invalid)
        world = World()
        result = TaskAgent(world, Planner(), max_commands=12).run('Build a gallery')
        self.assertFalse(result['success'])
        self.assertFalse(world.writes)
        planner = Planner()
        planner.profile = dict(planner.profile, progress_step_cap=0)
        result = TaskAgent(world, planner, max_steps=3).run('Build a gallery')
        self.assertIn('execution ceiling', result['error'])
        self.assertFalse(world.writes)

    def test_native_mismatch_stops_before_next_group(self):
        class BadWorld(World):
            def submit(self, doc, **kwargs):
                result = super().submit(doc, **kwargs)
                if self.actors:
                    self.actors[0]['location'] = [500, 0, 0]
                return result
        world = BadWorld()
        result = TaskAgent(world, Planner()).run('Build a gallery')
        self.assertFalse(result['success'])
        self.assertIn('Unexpected location', result['error'])
        self.assertEqual(world.writes, ['Base'])

    def test_semantic_review_can_reject_complete_geometry(self):
        planner = Planner()
        with patch.object(planner, 'review_spatial_plan', side_effect=[
                {'verdict': 'matches', 'reason': 'design'},
                {'verdict': 'incomplete', 'reason': 'Missing accessible entrance'}]):
            result = TaskAgent(World(), planner).run('Build a gallery')
        self.assertFalse(result['success'])
        self.assertIn('Missing accessible entrance', result['error'])

    def test_optional_visual_review_requires_consent_and_remains_advisory(self):
        class CaptureWorld(World):
            def submit(self, doc, **kwargs):
                result = super().submit(doc, **kwargs)
                if result.get('changed_objects'):
                    result['viewport_capture'] = {'image_path': '/fixture/viewport.png'}
                return result
        for consent in (False, True):
            world, planner = CaptureWorld(), Planner()
            planner.endpoint = 'https://provider.test/v1'
            planner.profile = dict(planner.profile, image_sharing=consent, image_input=True, continuous_vision=True)
            with patch.object(planner, 'review_viewport_capture', create=True, return_value={
                    'verdict': 'needs_adjustment', 'reason': 'Obstructed entrance'}) as critic:
                report = TaskAgent(world, planner).run('Build a gallery')
            self.assertEqual(bool(critic.call_count), consent)
            self.assertTrue(report['success'], report.get('error'))
            if consent:
                self.assertEqual(report['visual_review']['status'], 'failed')
                self.assertEqual(len(world.writes), 9)

    def test_router_persists_spatial_decision_for_next_stage(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        selection = {'actions': ['level.create_primitive', 'level.inspect'], 'outcome': 'editor_result',
                     'spatial': True}
        from unreal_harness.unreal.contracts.action_contract import describe_contract
        with patch.object(planner, '_request_safe', return_value={
                'choices': [{'message': {'content': json.dumps(selection)}}]}):
            planner.next_step('Build a gallery', {'action_catalog': describe_contract(), 'read_only': False,
                'phase': 'research', 'host_discovery': True, 'history': [], 'criteria': [], 'steps_remaining': 8})
        self.assertTrue(planner._resolved_capability_scope['spatial'])
