import unittest

from unreal_harness.acceptance import validate_criteria
from unreal_harness.requirements import persistence_errors, persistence_probes


PATH = '/Game/Examples/BP_Test.BP_Test'
TASK = 'Create a Blueprint and save it.'


def execution(action='blueprint.create', args=None, data=None, **response):
    command = {'id': 'operation', 'action': action, 'arguments': args or {}}
    result = {'id': 'operation', 'success': True, 'data': data if data is not None else {'asset_path': PATH, 'created': True}}
    result.update(response)
    return {'phase': 'action', 'document': {'commands': [command]}, 'result': {'success': True, 'commands': [result]}}


class PersistenceRequirementsTests(unittest.TestCase):
    def test_explicit_english_and_russian_save_requests(self):
        for task in (TASK, 'Создай Blueprint и сохрани его.', 'Создать материал с сохранением на диск.',
                     'Create a Blueprint; ensure it is saved.', 'Создай ассет, он должен быть сохранён.',
                     "Create and don't forget to save it.", 'Создай и не забудь сохранить.'):
            with self.subTest(task=task):
                probes = persistence_probes(task, [execution()])
                self.assertEqual(len(probes), 1)
                self.assertEqual(probes[0]['command']['arguments'], {'asset': PATH})
                self.assertEqual(probes[0]['path'], 'exists_on_disk')
                validate_criteria(probes, {'asset.inspect'})
                self.assertEqual(persistence_errors(task, [execution()]), [])

    def test_absence_negations_and_read_only_requests(self):
        for task in ('Create a Blueprint.', "Create it but don't save it.", 'Create without saving.',
                     'Create it; do not save.', 'Create it and do not ever save.', 'Create with no saving.',
                     'Create it; ensure it is not saved.',
                     'Create it; saving is not required.', 'Создай, но не сохраняй.', 'Создать без сохранения.',
                     'Создай: не надо ничего сохранять.', 'Создай ассет, сохранение не требуется.',
                     'Создай копию сохраненного материала.', 'Создай актор. Уровень сохранять не требуется.',
                     'Создай: не нужно сохранять.', 'Create and save; read-only.',
                     'Создай и сохрани; ничего не меняй.'):
            with self.subTest(task=task):
                self.assertEqual(persistence_probes(task, [execution()]), [])
                self.assertEqual(persistence_errors(task, [execution()]), [])

    def test_only_successfully_created_assets_not_proposals_reuse_or_dry_runs(self):
        histories = [[], [execution(data={})], [execution(success=False)], [execution(skipped=True)],
                     [execution(data={'asset_path': PATH, 'created': False})],
                     [execution(data={'asset_path': PATH, 'reused': True})]]
        preflight = execution()
        preflight['phase'] = 'criteria_preflight'
        histories.append([preflight])
        for where in ('document', 'result'):
            dry = execution()
            dry[where]['dry_run'] = True
            histories.append([dry])
        for history in histories:
            with self.subTest(history=history):
                self.assertEqual(persistence_probes(TASK, history), [])

    def test_material_blueprint_instance_auto_saves_and_generic_create_does_not(self):
        for action in ('material.create', 'blueprint.create', 'material_instance.create'):
            self.assertEqual(persistence_errors(TASK, [execution(action)]), [])
        for action in ('asset.create', 'asset.duplicate'):
            self.assertEqual(len(persistence_errors(TASK, [execution(action)])), 1)

    def test_later_unsaved_changes_invalidate_earlier_saves_even_with_disk_probe(self):
        history = [execution(), execution('blueprint.edit', {'blueprint': PATH, 'save': False}, {'saved': False})]
        history.append(execution('asset.inspect', {'asset': PATH}, {'exists_on_disk': True}))
        self.assertEqual(len(persistence_errors(TASK, history)), 1)
        history.append(execution('blueprint.compile', {'blueprint': PATH}, {'saved': True}))
        self.assertEqual(persistence_errors(TASK, history), [])

    def test_targeted_save_requires_matching_native_confirmation(self):
        history = [execution('asset.create')]
        unrelated = execution('asset.save', {'assets': [PATH]}, {'assets_saved': ['/Game/Other.Other']})
        history.append(unrelated)
        self.assertTrue(persistence_errors(TASK, history))
        history.append(execution('asset.save', {'packages': ['/Game/Examples/BP_Test']},
                                 {'packages_saved': ['/Game/Examples/BP_Test']}))
        self.assertEqual(persistence_errors(TASK, history), [])

    def test_project_save_requires_assets_confirmation_and_no_skip(self):
        for data, args, response in (({}, {}, {}), ({'assets_saved': False}, {}, {}),
                                     ({'assets_saved': True}, {'save_assets': False}, {}),
                                     ({'assets_saved': True}, {}, {'skipped': True}),
                                     ({'assets_saved': True}, {}, {'success': False})):
            history = [execution('asset.create'), execution('project.save', args, data, **response)]
            self.assertTrue(persistence_errors(TASK, history))
        history = [execution('asset.create'), execution('project.save', {'save_assets': True, 'asset_paths': [PATH]}, {'assets_saved': True, 'asset_paths': [PATH]})]
        self.assertEqual(persistence_errors(TASK, history), [])

    def test_multiple_assets_deduplicate_and_resolve_refs_in_order(self):
        material = '/Game/Examples/M_Test.M_Test'
        history = [execution(), execution('material.create', data={'asset_path': material})]
        batch = execution('blueprint.edit', {'blueprint': {'$ref': 'created.data.asset_path'}, 'save': False}, {'saved': False})
        batch['document']['commands'].insert(0, {'id': 'created', 'action': 'asset.inspect', 'arguments': {'asset': PATH}})
        batch['result']['commands'].insert(0, {'id': 'created', 'success': True, 'data': {'asset_path': PATH}})
        history.append(batch)
        self.assertEqual(len(persistence_probes(TASK, history)), 2)
        self.assertEqual(len(persistence_errors(TASK, history)), 1)
        self.assertIn(PATH, persistence_errors(TASK, history)[0])

    def test_partial_batch_success_and_failed_edit_changes_remain_evidence(self):
        created = execution()
        created['result']['success'] = False
        history = [created, execution('object.set', {'object': PATH}, {}, success=False, changed_objects=[PATH])]
        self.assertEqual(len(persistence_probes(TASK, history)), 1)
        self.assertTrue(persistence_errors(TASK, history))

    def test_reuse_is_not_a_write_and_native_material_updates_save(self):
        history = [execution(), execution(data={'asset_path': PATH, 'created': False, 'reused': True})]
        self.assertEqual(persistence_errors(TASK, history), [])
        history += [execution('object.set', {'object': PATH}, {}),
                    execution('material.create', data={'asset_path': PATH, 'created': False, 'updated': True})]
        self.assertEqual(persistence_errors(TASK, history), [])


if __name__ == '__main__':
    unittest.main()
