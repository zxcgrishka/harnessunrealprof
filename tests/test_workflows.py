import copy
import json
import types
import unittest
from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

import test_executor_contract as executor_tests
from unreal_harness.unreal.contracts.action_contract import describe_contract, validate_document, DISCOVERY, check
from unreal_harness.unreal.contracts.catalog import resolve_selection
from unreal_harness.unreal.guidance import resolve_known_help, workflow_guidance, tool_help
from unreal_harness.policy import read_catalog
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, PlanningFailure, command_schema, wire_schema, preparation_schemas
from unreal_harness.unreal.protocol import criteria_errors
from unreal_harness.verification.predicates import normalize_projections
from unreal_harness.verification.checks import build_verification, evaluate_verification


class WorkflowTests(unittest.TestCase):
    def test_criteria_json_fallback_accepts_inspection_without_goal(self):
        task = 'Build a platform using M_DarkTitanium'
        planner = OpenAICompatiblePlanner(model='fixture-criteria-union', max_corrections=0, profile={'probe_schema': False})
        context = {'action_catalog': describe_contract(['asset.search', 'level.create_primitive']),
                   'phase': 'research', 'history': [], 'read_only': False}
        rejected = HTTPError('http://fixture', 400, 'invalid schema', {},
                             BytesIO(b"Invalid schema: 'oneOf' is not permitted"))
        inspection = {'status': 'inspect', 'criteria': [], 'inspection': [
            {'action': 'asset.search', 'arguments': {'path': '/Game', 'query': 'M_DarkTitanium'}}]}
        reply = {'choices': [{'message': {'content': json.dumps(inspection)}, 'finish_reason': 'stop'}]}
        with patch.object(planner, '_request', side_effect=[rejected, reply]) as request:
            result = planner.prepare_task(task, context)
        self.assertEqual(result['goal'], task)
        self.assertEqual(result['inspection'][0]['id'], 'command_1')
        self.assertEqual([call.args[0]['response_format']['type'] for call in request.call_args_list],
                         ['json_schema', 'json_object'])

    def test_playable_outcome_routes_to_runtime_verification_before_authoring(self):
        planner = OpenAICompatiblePlanner(model='fixture', max_corrections=0, profile={'probe_schema': False})
        task = 'Создай шутер'
        context = {'action_catalog': describe_contract(), 'phase': 'research', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False}

        def reply(value):
            return {'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]}

        selection = {'outcome': 'playable', 'actions': ['blueprint.create', 'level.create_primitive']}
        with patch.object(planner, '_request', return_value=reply(selection)):
            discovery = planner.next_step(task, context)
        self.assertIn('gameplay.inspect_level', {command['action'] for command in discovery['commands']})
        self.assertTrue(any(command['action'] == 'asset.search' and command['arguments'] == {'path': '/Game', 'limit': 30}
                            for command in discovery['commands']))
        self.assertIsNone(planner.prepare_bounded_plan(task, context))

        mode = '/Script/Engine.GameMode'
        play = {'id': 'play', 'description': 'Play check', 'command': {
            'id': 'play', 'action': 'gameplay.verify_startup', 'arguments': {
                'world': '/Game/Arena.Arena', 'game_mode': mode, 'pawn': '/Script/Engine.DefaultPawn'}},
            'path': 'game_mode', 'operator': 'equals', 'value': mode}
        response = {'status': 'ready', 'goal': task, 'criteria': []}
        with patch.object(planner, '_request', return_value=reply(response)):
            with self.assertRaisesRegex(PlanningFailure, 'requires the play test arguments'):
                planner.prepare_task(task, context)
        arguments = play['command']['arguments']
        response['play'] = arguments
        arguments['steps'] = [{'kind': 'move_pawn', 'location': [0, 0, 0]}]
        with patch.object(planner, '_request', return_value=reply(response)):
            with self.assertRaisesRegex(PlanningFailure, 'requires at least one behavior assertion'):
                planner.prepare_task(task, context)
        arguments['steps'].append({'kind': 'assert_overlap', 'tag': 'Target', 'equals': True})
        play['description'] = 'Verify requested behavior in Play'
        with patch.object(planner, '_request', return_value=reply(response)):
            self.assertEqual(planner.prepare_task(task, context)['criteria'], [play])

    def test_explicit_play_request_keeps_runtime_checks_when_router_omits_them(self):
        planner = OpenAICompatiblePlanner(model='fixture', max_corrections=0, profile={'probe_schema': False})
        task = 'Create /Game/Check and verify in Play that the mode starts'
        context = {'action_catalog': describe_contract(), 'phase': 'research', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'content.create_folder'}):
            step = planner.next_step(task, context)
        self.assertIn('gameplay.inspect_level', {c['action'] for c in step['commands']})
        self.assertTrue(any(c['action'] == 'asset.search' and c['arguments'].get('class') == 'InputAction'
                            for c in step['commands']))
        folder = {'id': 'folder', 'description': 'Folder exists', 'command': {
            'id': 'folder', 'action': 'content.list', 'arguments': {'path': '/Game/Check'}},
            'path': 'directory_exists', 'operator': 'equals', 'value': True}
        response = {'status': 'ready', 'goal': task, 'criteria': [folder]}

        def reply(value):
            return {'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]}

        with patch.object(planner, '_request', return_value=reply(response)):
            with self.assertRaisesRegex(PlanningFailure, 'explicitly requires a Play test'):
                planner.prepare_task(task, context)
        mode = '/Script/Engine.GameMode'
        play = {'id': 'play', 'description': 'Mode starts', 'command': {
            'id': 'play', 'action': 'gameplay.verify_startup', 'arguments': {
                'world': '/Game/Arena.Arena', 'game_mode': mode, 'pawn': '/Script/Engine.DefaultPawn'}},
            'path': 'game_mode', 'operator': 'equals', 'value': mode}
        with patch.object(planner, '_request', return_value=reply(dict(response, criteria=[folder, play]))):
            self.assertEqual(planner.prepare_task(task, context)['criteria'], [folder, play])

        task = 'Проверь в Play, что режим запускается'
        context = dict(context, read_only=True, play_only=True)
        with patch.object(planner, '_select_actions') as router:
            discovery = planner.next_step(task, context)
        router.assert_not_called()
        self.assertEqual({c['action'] for c in discovery['commands']}, {'gameplay.inspect_level', 'level.inspect', 'asset.search'})
        with patch.object(planner, '_request', return_value=reply(dict(response, goal=task, criteria=[play]))):
            self.assertEqual(planner.prepare_task(task, context)['criteria'], [play])

        observed = {'world': '/Game/Arena.Arena', 'game_mode': mode, 'default_pawn': '/Script/Engine.DefaultPawn'}
        context['history'] = [{'phase': 'research', 'result': {'commands': [
            {'action': 'gameplay.inspect_level', 'success': True, 'data': observed},
        ]}}]
        task = 'Проверь в Play, что активируется Test_Zone'
        steps = [{'kind': 'assert_property', 'target': {'tag': 'Test_Zone'}, 'property': 'Activated', 'equals': True}]
        with patch.object(planner, '_request', return_value=reply({'status': 'ready', 'steps': steps})):
            result = planner.prepare_task(task, context)['criteria'][0]
        self.assertEqual(result['command']['arguments'], {
            'world': observed['world'], 'game_mode': mode, 'pawn': observed['default_pawn'], 'steps': steps})
        with patch.object(planner, '_request', return_value=reply({'status': 'ready', 'steps': []})):
            with self.assertRaisesRegex(PlanningFailure, 'Missing checks for explicit requested targets'):
                planner.prepare_task(task, context)

        actor_path = observed['world'] + ':PersistentLevel.TriggerVolume_0'
        path_steps = [dict(steps[0], target={'actor_path': actor_path})]
        context['history'][0]['result']['commands'].append({
            'action': 'level.inspect', 'success': True,
            'data': {'actors': [{'path': actor_path, 'tags': ['Test_Zone']}]},
        })
        with patch.object(planner, '_request', return_value=reply({'status': 'ready', 'steps': path_steps})) as request:
            criterion = planner.prepare_task(task, context)['criteria'][0]
            self.assertEqual(criterion['command']['arguments']['steps'], path_steps)
            payload = json.loads(request.call_args.args[0]['messages'][1]['content'])
            self.assertEqual(payload['actor_targets'], [{
                'requested_names': ['Test_Zone'], 'target': {'actor_path': actor_path}, 'location': None}])
            context['history'][0]['result']['commands'][-1]['data']['actors'][0]['path'] += '1'
            with self.assertRaisesRegex(PlanningFailure, 'Missing checks for explicit requested targets'):
                planner.prepare_task(task, context)
        capture = {key: value for key, value in steps[0].items() if key != 'equals'}
        capture['kind'] = 'capture_property'
        with patch.object(planner, '_request', return_value=reply({'status': 'ready', 'steps': [capture]})):
            with self.assertRaisesRegex(PlanningFailure, 'Missing checks for explicit requested targets'):
                planner.prepare_task(task, context)

    def test_mutation_criteria_schema_cannot_emit_whole_response_existence(self):
        metadata = describe_contract(['level.inspect'])
        for concrete in (True, False):
            schema, _ = preparation_schemas(metadata, require_concrete=concrete)
            for branch in schema['properties']['criteria']['items']['oneOf']:
                if branch['properties']['operator'].get('const') in {'exists', 'present'}:
                    self.assertEqual(branch['properties']['path'].get('minLength', 0), 1 if concrete else 0)

        play = describe_contract(['gameplay.verify_startup'])
        schema, _ = preparation_schemas(play, require_concrete=True)
        branches = schema['properties']['criteria']['items']['oneOf']
        self.assertEqual(len(branches), 1)
        self.assertEqual(branches[0]['properties']['path'], {'const': 'game_mode'})
        self.assertEqual(branches[0]['properties']['operator'], {'const': 'equals'})
        self.assertEqual(branches[0]['properties']['value']['type'], 'string')
    def test_collection_wrapper_projection_preserves_all_predicates(self):
        value = {'label': 'RequestedObject', 'location': [10, 20, 30]}
        criterion = {'id': 'target', 'description': 'Exact requested object', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
                     'path': '', 'operator': 'contains', 'value': copy.deepcopy(value)}
        events = []
        normalize_projections({'criteria': [criterion]}, events.append)
        self.assertEqual(criterion['path'], 'actors')
        self.assertEqual(criterion['value'], value)
        self.assertEqual(events[0]['preserved_value'], value)
        self.assertEqual(criteria_errors([criterion], {'level.inspect'}, 'Place object'), [])

    def test_ambiguous_collection_projection_is_not_guessed(self):
        criterion = {'id': 'target', 'description': 'Parameter', 'command': {'id': 'read', 'action': 'material.inspect', 'arguments': {'material': '/Game/M'}},
                     'path': '', 'operator': 'contains', 'value': {'name': 'Parameter'}}
        normalize_projections({'criteria': [criterion]})
        self.assertEqual(criterion['path'], '')
        self.assertTrue(criteria_errors([criterion], {'material.inspect'}, 'Inspect parameter'))

    def test_verification_uses_resolved_contracts_and_expands_on_unsupported(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        catalog = describe_contract()
        context = {'action_catalog': catalog, 'phase': 'research', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'level.spawn_actor'}):
            planner.next_step('Place an existing object', context)
        criterion = {'id': 'object', 'description': 'Object exists', 'command': {'id': 'check', 'action': 'level.inspect', 'arguments': {}},
                     'path': 'actors', 'operator': 'contains', 'value': {'label': 'PlacedFixture'}}
        answers = [{'status': 'unsupported', 'goal': 'Place', 'reason': 'Need another verifier', 'criteria': []},
                   {'status': 'ready', 'goal': 'Place', 'criteria': [criterion]}]
        with patch.object(planner, '_request', side_effect=[{'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]} for value in answers]) as request:
            result = planner.prepare_task('Place an existing object', context)
        self.assertEqual(result['status'], 'ready')
        sent = [json.loads(call.args[0]['messages'][1]['content']) for call in request.call_args_list]
        self.assertEqual({m['name'] for m in sent[0]['catalog']}, {'level.inspect', 'asset.inspect'})
        self.assertGreater(len(sent[1]['catalog']), len(sent[0]['catalog']))

    def test_verification_scope_does_not_hide_opaque_backend_contracts(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        catalog = describe_contract()
        context = {'action_catalog': catalog, 'phase': 'research', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False}
        with patch.object(planner, '_select_actions', return_value={'backend.operation'}):
            planner.next_step('Use a registered adapter', context)
        answer = {'status': 'unsupported', 'goal': 'Adapter', 'reason': 'No adapter schema available', 'criteria': []}
        with patch.object(planner, '_request', return_value={'choices': [{'message': {'content': json.dumps(answer)}, 'finish_reason': 'stop'}]}) as request:
            planner.prepare_task('Use a registered adapter', context)
        sent = json.loads(request.call_args.args[0]['messages'][1]['content'])
        self.assertIn('object.inspect', {m['name'] for m in sent['catalog']})
        self.assertIn('backend.operation', {m['name'] for m in sent['catalog']})

    def test_wire_object_alternatives_remain_typed_and_equivalent(self):
        schema = describe_contract(['level.spawn_actor'])[0]['arguments_schema']
        wire = wire_schema(schema)
        self.assertTrue(all(branch.get('type') == 'object' for branch in wire['oneOf']))
        for value, valid in [({'class': '/Script/Engine.Actor'}, True), ({'asset': '/Engine/Asset'}, True),
                             ({}, False), ({'class': '/Script/Engine.Actor', 'asset': '/Engine/Asset'}, False)]:
            for current in (schema, wire):
                if valid:
                    check(value, current, 'source')
                else:
                    with self.assertRaises(ValueError):
                        check(value, current, 'source')

    def test_wire_alternative_property_constraints_do_not_replace_base_type(self):
        schema = {'type': 'object', 'properties': {'count': {'type': 'number'}}, 'required': ['count'],
                  'additionalProperties': False, 'anyOf': [{'properties': {'count': {'minimum': 0}}}]}
        wire = wire_schema(schema)
        for current in (schema, wire):
            check({'count': 1}, current, 'value')
            for invalid in (-1, 'text'):
                with self.assertRaises(ValueError):
                    check({'count': invalid}, current, 'value')

    def test_actor_class_checks_are_grounded_before_freeze(self):
        criterion = {'id': 'class', 'description': 'class', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {}},
                     'path': 'actors', 'operator': 'contains', 'value': {'class': '/Unknown/Actor'}}
        observations = [{'result': {'actors': [{'label': 'Existing', 'location': [0, 0, 0], 'class': '/Script/Engine.StaticMeshActor'}]}}]
        self.assertTrue(criteria_errors([criterion], {'level.inspect'}, 'Place an existing object', observations))
        criterion['value']['class'] = '/Script/Engine.StaticMeshActor'
        self.assertEqual(criteria_errors([criterion], {'level.inspect'}, 'Place an existing object', observations), [])
    def test_initial_discovery_runs_prerequisites_without_another_model_decision(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        context = {'action_catalog': describe_contract(), 'phase': 'research', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False}
        selected = {'asset.describe_types', 'blueprint.create', 'level.spawn_actor'}
        with patch.object(planner, '_select_actions', return_value=selected), patch.object(planner, '_request') as request:
            step = planner.next_step('Arrange existing scene content', context)
        request.assert_not_called()
        self.assertIn('level.inspect', {c['action'] for c in step['commands']})
        self.assertNotIn('asset.describe_types', {c['action'] for c in step['commands']})
        self.assertTrue(any(c['action'] == 'asset.search' and c['arguments'].get('path') == '/Engine/BasicShapes' for c in step['commands']))
        validate_document({'commands': step['commands']})

    def test_stale_read_help_cannot_replace_task_routing_on_resume(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        catalog = describe_contract()
        context = {'action_catalog': catalog, 'phase': 'reconcile', 'criteria': [], 'history': [],
                   'host_discovery': True, 'steps_remaining': 5, 'read_only': False,
                   'known_help': {'asset.describe_types': tool_help(catalog, 'asset.describe_types')}}
        with patch.object(planner, '_select_actions', return_value={'level.spawn_actor'}) as route, patch.object(planner, '_request') as request:
            step = planner.next_step('Arrange existing scene content', context)
        self.assertEqual(route.call_count, 1)
        request.assert_not_called()
        self.assertIn('level.inspect', {c['action'] for c in step['commands']})

    def test_bookkeeping_generation_schema_rejects_invalid_empty_fields(self):
        schema = command_schema({'level.inspect'}, describe_contract(['level.inspect']))
        valid = {'id': 'read', 'action': 'level.inspect', 'arguments': {}}
        for field, value in [('recipe_id', ''), ('condition', {})]:
            with self.assertRaises(ValueError):
                check(dict(valid, **{field: value}), schema, 'command')
        conditional = dict(valid, condition={'ref': 'previous.success', 'equals': True})
        check(conditional, schema, 'command')

    def test_every_registered_dependency_survives_read_phase(self):
        catalog = describe_contract()
        for action, dependencies in DISCOVERY.items():
            selected = resolve_selection(read_catalog(catalog), {action}, read_only=True, limit=6)
            self.assertTrue(set(dependencies) <= {m['name'] for m in selected}, action)
            self.assertTrue(all(not m['mutates'] for m in selected))

    def test_recorded_mixed_selection_keeps_scene_inspection(self):
        selected = {'asset.describe_types', 'content.create_folder', 'blueprint.create',
                    'blueprint.graph.add_node', 'blueprint.graph.set_pin_value', 'level.spawn_actor'}
        result = resolve_selection(read_catalog(describe_contract()), selected, read_only=True, limit=6)
        self.assertIn('level.inspect', {m['name'] for m in result})
        skills = workflow_guidance(describe_contract(selected))
        self.assertIn('scene', skills)
        self.assertIn('Content Browser', skills['scene']['avoid'])

    def test_known_parameterless_read_fetches_data_without_inventing_arguments(self):
        catalog = describe_contract(['level.inspect'])
        known = {'level.inspect': tool_help(catalog, 'level.inspect')}
        step = {'status': 'help', 'help_query': 'level.inspect', 'reason': 'need data', 'commands': []}
        resolved = resolve_known_help(step, catalog, known, 'research')
        self.assertEqual(resolved['status'], 'act')
        self.assertEqual(resolved['commands'][0]['arguments'], {})
        self.assertEqual(step['status'], 'help')

    def test_help_never_executes_mutations_or_guesses_required_targets(self):
        for name in ('level.spawn_actor', 'object.inspect'):
            catalog = describe_contract([name])
            known = {name: tool_help(catalog, name)}
            with self.assertRaisesRegex(ValueError, 'No mutation or example arguments'):
                resolve_known_help({'status': 'help', 'help_query': name, 'commands': []}, catalog, known, 'action')

    def test_model_duplicate_read_help_is_converted_and_validated_once(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False, 'fast_path': False})
        catalog = describe_contract(['level.inspect'])
        context = {'action_catalog': catalog, 'phase': 'research', 'criteria': [], 'history': [],
                   'steps_remaining': 4, 'read_only': False, 'known_help': {'level.inspect': tool_help(catalog, 'level.inspect')}}
        value = {'status': 'help', 'help_query': 'level.inspect', 'reason': 'need actual data', 'commands': []}
        with patch.object(planner, '_request', return_value={'choices': [{'message': {'content': json.dumps(value)}, 'finish_reason': 'stop'}]}) as request:
            step = planner.next_step('Inspect current world', context)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(step['status'], 'act')

    def test_asset_and_class_are_exclusive_and_engine_is_read_only(self):
        for arguments in ({}, {'class': '/Script/Engine.Actor', 'asset': '/Engine/Example'}):
            with self.assertRaises(ValueError):
                validate_document({'commands': [{'id': 'x', 'action': 'level.spawn_actor', 'arguments': arguments}]})
        for arguments in ({'class': '/Script/Engine.Actor'}, {'asset': '/Engine/Example'}):
            validate_document({'commands': [{'id': 'x', 'action': 'level.spawn_actor', 'arguments': arguments}]})
        validate_document({'commands': [{'id': 'x', 'action': 'asset.search', 'arguments': {'path': '/Engine'}}]})
        for action, arguments in (('asset.save', {'assets': ['/Engine/Example']}),
                                  ('asset.create', {'folder': '/Engine', 'name': 'Example', 'class': '/Script/Engine.DataAsset'})):
            with self.assertRaises(ValueError):
                validate_document({'commands': [{'id': 'x', 'action': action, 'arguments': arguments}]})

    def test_existing_mesh_is_placed_by_native_factory_and_independently_verified(self):
        source = '/Engine/Test/SM_Example.SM_Example'
        actors, placed = [], []
        def vector(x=0, y=0, z=0):
            return types.SimpleNamespace(x=x, y=y, z=z)
        mesh = types.SimpleNamespace(get_path_name=lambda: source,
            get_class=lambda: types.SimpleNamespace(get_path_name=lambda: '/Script/Engine.StaticMesh'))
        class Actor:
            label = 'PlacedFixture'
            scale = vector(1, 1, 1)
            static_mesh_component = types.SimpleNamespace(get_editor_property=lambda name: mesh)
            def get_name(self): return 'Fixture_0'
            def get_actor_label(self): return self.label
            def get_path_name(self): return '/Game/Test.Test:PersistentLevel.Fixture_0'
            def get_class(self): return types.SimpleNamespace(get_path_name=lambda: '/Script/Engine.StaticMeshActor')
            def set_actor_label(self, label): self.label = label
            def set_actor_scale3d(self, scale): self.scale = scale
            def get_actor_scale3d(self): return self.scale
            def get_actor_location(self): return vector(10, 20, 30)
            def get_actor_rotation(self): return types.SimpleNamespace(pitch=0, yaw=0, roll=0)
            def get_actor_bounds(self, only_colliding): return vector(10, 20, 30), vector(50, 50, 50)
            def is_hidden_ed(self): return False
        def spawn(asset, location, rotation):
            placed.append(asset)
            actor = Actor()
            actors.append(actor)
            return actor
        class Transaction:
            def __init__(self, title): pass
            def cancel(self): pass
        def configure(fake):
            fake.Vector = vector
            fake.Rotator = lambda *args, **kwargs: types.SimpleNamespace(pitch=0, yaw=0, roll=0)
            fake.ScopedEditorTransaction = Transaction
            fake.EditorActorSubsystem = object()
            fake.get_editor_subsystem = lambda cls: types.SimpleNamespace(
                spawn_actor_from_object=spawn, get_all_level_actors=lambda: actors)
            fake.load_asset = lambda path: mesh
        document = {'commands': [
            {'id': 'place', 'action': 'level.spawn_actor', 'arguments': {'asset': source, 'actor_label': 'PlacedFixture', 'transform': {'location': [10, 20, 30]}}},
            {'id': 'read', 'action': 'level.inspect', 'arguments': {}}]}
        result = executor_tests.ExecutorContractTests().run_document(document, configure)
        self.assertTrue(result['success'], result)
        self.assertEqual(placed, [mesh])
        record = result['commands'][1]['data']['actors'][0]
        self.assertEqual(record['static_mesh'], source)
        self.assertEqual(record['bounds']['extent'], [50, 50, 50])
        probes, checks, uncovered = build_verification({'commands': document['commands'][:1]}, result)
        self.assertEqual(uncovered, [])
        verification = {'success': True, 'commands': [{'id': probes['commands'][0]['id'], 'success': True,
                         'data': result['commands'][1]['data']}]}
        self.assertEqual(evaluate_verification(verification, checks), [])
        wrong = copy.deepcopy(verification)
        wrong['commands'][0]['data']['actors'][0]['static_mesh'] = '/Engine/Wrong.Wrong'
        self.assertTrue(evaluate_verification(wrong, checks))


if __name__ == '__main__':
    unittest.main()
