import unittest

from unreal_harness.unreal.recipes import Recipe, intent_schema, requested_literal


class MaterialIntentTests(unittest.TestCase):
    task = 'Создай материал M_Blue в /Game/Evals/Materials: BaseColor [0,0,1,1], Metallic 1, Roughness 0.25. Сохрани его.'

    def test_sentence_period_is_not_part_of_number(self):
        self.assertTrue(requested_literal(self.task, ['Roughness'], 0.25))
        self.assertFalse(requested_literal('Roughness 0.25.1', ['Roughness'], 0.25))

    def test_full_surface_spec_cannot_select_folder_or_change_values(self):
        variants = intent_schema(self.task)['oneOf']
        self.assertEqual([v['properties']['operation']['const'] for v in variants], ['material', 'fallback'])
        args = dict(folder='/Game/Evals/Materials', name='M_Blue', base_color=[0,0,1,1], metallic=1, roughness=0.25)
        available = {'content.list', 'material.create', 'material.inspect'}
        Recipe({'operation': 'material', 'arguments': args}, self.task, available)
        with self.assertRaises(ValueError):
            Recipe({'operation': 'material', 'arguments': dict(args, roughness=1)}, self.task, available)

    def test_read_recipe_uses_native_material_parameters_and_cannot_write(self):
        path = '/Game/Evals/Materials/M_Blue.M_Blue'
        task = 'Read material parameters on ' + path
        intent = {'operation': 'material_read', 'arguments': {'material': path}}
        recipe = Recipe(intent, task, {'material.inspect'}, read_only=True)
        self.assertEqual({c['path'] for c in recipe.criteria},
                         {'scalar_parameters', 'vector_parameters', 'static_switch_parameters'})
        self.assertEqual(recipe.step({'phase': 'action'})['status'], 'finish')
        with self.assertRaises(ValueError):
            Recipe(intent, task, {'material.inspect'})

    def test_reflected_edit_checks_value_and_saves_only_target_after_write(self):
        path = '/Game/Evals/Materials/M_Blue.M_Blue'
        task = 'Включи свойство two_sided на ' + path + ' и сохрани материал.'
        intent = {'operation': 'object_edit', 'arguments': {
            'object': path, 'properties': {'two_sided': True}, 'save': True}}
        available = {'object.inspect', 'object.set', 'asset.save'}
        recipe = Recipe(intent, task, available)
        self.assertEqual(recipe.criteria[0]['value'], True)
        reply = {'success': True, 'commands': [{'data': {'properties': {'two_sided': False}}}]}
        step = recipe.step({'phase': 'action', 'history': [{'phase': 'research', 'result': reply}]})
        self.assertEqual([c['action'] for c in step['commands']], ['object.set', 'asset.save'])
        self.assertEqual(step['commands'][1]['arguments'], {'assets': [path]})
        self.assertEqual(step['commands'][1]['depends_on'], [step['commands'][0]['id']])
