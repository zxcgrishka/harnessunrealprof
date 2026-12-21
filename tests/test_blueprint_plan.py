import unittest

from unreal_harness.unreal.blueprint.plan import blueprint_criteria


class BlueprintPlanTests(unittest.TestCase):
    def setUp(self):
        self.task = 'Create BP_Test in /Game/Evals from /Script/Engine.Actor with Body at [0,0,50]. Compile and save.'
        self.commands = [
            {'id': 'create', 'action': 'blueprint.create', 'arguments': {
                'folder': '/Game/Evals', 'name': 'BP_Test', 'parent_class': '/Script/Engine.Actor'}},
            {'id': 'edit', 'action': 'blueprint.edit', 'arguments': {
                'blueprint': '/Game/Evals/BP_Test.BP_Test', 'operations': [
                    {'operation': 'add_component', 'component_name': 'Body', 'component_type': '/Script/Engine.StaticMeshComponent'},
                    {'operation': 'set_component_transform', 'component_name': 'Body', 'location': [0, 0, 50]},
                ], 'compile': True, 'save': True}},
        ]

    def test_checks_identity_transform_compilation_and_disk(self):
        checks = {c['path']: c['value'] for c in blueprint_criteria(self.task, self.commands)}
        self.assertEqual(checks['parent_class'], '/Script/Engine.Actor')
        self.assertEqual(checks['components']['relative_location'], [0, 0, 50])
        self.assertEqual(checks['components']['name'], 'Body_GEN_VARIABLE')
        self.assertEqual(checks['compile_status'], 'BS_UP_TO_DATE')
        self.assertTrue(checks['exists_on_disk'])

    def test_attachment_is_checked_in_the_same_record_as_component_identity(self):
        operations = self.commands[1]['arguments']['operations']
        operations.append(dict(operation='add_component', component_name='Beacon',
                               component_type='/Script/Engine.PointLightComponent', attach_to='Body'))
        expected = blueprint_criteria(self.task, self.commands)[-1]['value']
        self.assertEqual(expected, dict(name='Beacon_GEN_VARIABLE', hierarchy_known=True, parent='Body',
                                        **{'class': '/Script/Engine.PointLightComponent'}))
        for parent in ('Beacon', 'Missing'):
            operations[-1]['attach_to'] = parent
            with self.assertRaisesRegex(ValueError, 'parent'):
                blueprint_criteria(self.task, self.commands)

    def test_named_component_must_match_both_class_and_name(self):
        for request in ('Добавь компонент StaticMeshComponent с именем Body',
                        'Add a StaticMeshComponent named Body'):
            blueprint_criteria(self.task + ' ' + request, self.commands)
            for wrong in (request.replace('Body', 'Head'), request.replace('StaticMesh', 'Scene')):
                with self.assertRaisesRegex(ValueError, 'omitted requested component'):
                    blueprint_criteria(self.task + ' ' + wrong, self.commands)

    def test_rejects_unrelated_target_or_omitted_transform(self):
        with self.assertRaisesRegex(ValueError, 'omitted'):
            blueprint_criteria(self.task, self.commands[:1])
        self.commands[1]['arguments']['blueprint'] = '/Game/Other/BP_Test'
        with self.assertRaisesRegex(ValueError, 'newly created'):
            blueprint_criteria(self.task, self.commands)

    def test_intermediate_transform_is_not_final_evidence(self):
        self.commands[1]['arguments']['operations'].append({
            'operation': 'set_component_transform', 'component_name': 'Body', 'location': [0, 0, 25]})
        with self.assertRaisesRegex(ValueError, 'omitted an explicit component transform'):
            blueprint_criteria(self.task, self.commands)

    def test_supports_natural_language_character_blueprint_and_regression_guards(self):
        from unreal_harness.verification.predicates import result_hints
        from unreal_harness.unreal.guidance import resolve_known_help
        from unreal_harness.policy import missing_explicit_capability
        commands = [
            {'id': 'create', 'action': 'blueprint.create', 'arguments': {
                'folder': '/Game/HarnessGenerated', 'name': 'BP_Character', 'parent_class': '/Script/Engine.Character'}},
        ]
        checks = {c['path']: c['value'] for c in blueprint_criteria('создай персонажа, чтобы он мог ходить', commands)}
        self.assertEqual(checks['parent_class'], '/Script/Engine.Character')
        self.assertIn('/delete', missing_explicit_capability('очисти сцену', {'level.inspect'}))
        schema = {'type': 'object', 'properties': {'actors': {'type': 'array', 'items': {'type': 'object', 'properties': {'label': {'type': 'string'}}}}}}
        self.assertIn('actors[].label', result_hints(schema))
        self.assertNotIn('actors.0.label', result_hints(schema))
        step = {'status': 'help', 'help_query': 'level.delete_actor', 'reason': 'Delete actor', 'commands': []}
        with self.assertRaisesRegex(ValueError, 'unavailable in this runtime/policy'):
            resolve_known_help(step, [{'name': 'level.inspect'}], {'level.delete_actor': {'unavailable': 'level.delete_actor'}}, 'action')

    def test_character_bounded_plan_filters_graph_actions_and_avoids_existing_name(self):
        from unittest.mock import patch
        from unreal_harness.unreal.contracts.action_contract import describe_contract
        from unreal_harness.security.identity import signature
        from unreal_harness.unreal.planner import OpenAICompatiblePlanner

        task = 'создай персонажа, чтобы он мог ходить'
        catalog = describe_contract()
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        planner._resolved_capability_scope = {
            'task': task,
            'catalog': signature([m['name'] for m in catalog]),
            'actions': {'blueprint.create', 'blueprint.edit', 'blueprint.graph.add_node', 'project.save'},
        }
        history = [{'phase': 'research', 'result': {'commands': [
            {'action': 'content.list', 'success': True, 'data': {'assets': ['/Game/HarnessGenerated/BP_Character']}}
        ]}}]
        expected = [{'id': 'c1', 'action': 'blueprint.create', 'arguments': {
            'folder': '/Game/HarnessGenerated', 'name': 'BP_Character_2', 'parent_class': '/Script/Engine.Character'}}]
        with patch.object(planner, '_structured', return_value={'commands': expected}) as structured:
            result = planner.prepare_bounded_plan(task, {'action_catalog': catalog, 'history': history})
        self.assertEqual(result, expected)
        sent_catalog = structured.call_args.args[1]['catalog']
        self.assertEqual([m['name'] for m in sent_catalog], ['blueprint.create'])
        props = sent_catalog[0]['arguments_schema']['properties']
        self.assertEqual(props['name']['const'], 'BP_Character_2')
        self.assertEqual(props['parent_class']['enum'], ['/Script/Engine.Character'])
