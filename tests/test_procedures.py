import copy
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from unreal_harness.memory.procedures import learn, recall


class ProcedureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.available = {'content.create_folder', 'content.list'}
        checks = [dict(id='folder', success=True, actual=True)]
        command = dict(id='create', action='content.create_folder', arguments=dict(path='/Game/PrivateName'))
        reply = dict(command, success=True, changed_objects=['/Game/PrivateName'])
        self.result = dict(task_id='a'*32, phase='verify', success=True, latest_acceptance=checks,
                           history=[dict(document=dict(commands=[command]), result=dict(success=True, commands=[reply])),
                                    dict(phase='acceptance', checks=copy.deepcopy(checks), results=[dict(success=True,
                                        commands=[dict(id='check', action='content.list', success=True,
                                                       data=dict(directory_exists=True))])])])

    def test_learned_method_survives_reload_and_is_relevant_advice(self):
        self.assertTrue(learn(self.root, 'Create a folder', self.result))
        hints = recall(self.root, 'Create another folder', self.available)
        self.assertEqual(len(hints), 1)
        self.assertEqual(hints[0]['actions'], ['content.create_folder'])
        self.assertEqual(hints[0]['verification_tools'], ['content.list'])
        self.assertEqual(recall(self.root, 'Build a material', self.available), [])
        self.assertNotIn('commands', hints[0])

    def test_commands_without_acceptance_are_not_procedures(self):
        for field, value in [('latest_acceptance', []), ('success', False), ('acceptance_stale', True),
                             ('phase', 'agent')]:
            report = dict(self.result, **{field: value})
            self.assertFalse(learn(self.root, 'Create a folder', report))
        report = copy.deepcopy(self.result)
        report['history'][-1]['results'][0]['commands'][0]['success'] = False
        self.assertFalse(learn(self.root, 'Create a folder', report))
        self.assertFalse(recall(self.root, 'folder', self.available))

    def test_failed_or_uncertain_writes_never_become_successful_methods(self):
        for field, value in [('success', False), ('execution_status', 'unknown'), ('skipped', True)]:
            report = copy.deepcopy(self.result)
            report['history'][0]['result']['commands'][0][field] = value
            self.assertFalse(learn(self.root, 'Create folder', report))

    def test_same_task_is_idempotent(self):
        self.assertTrue(learn(self.root, 'Create folder', self.result))
        self.assertFalse(learn(self.root, 'Create folder', self.result))
        self.assertEqual(recall(self.root, 'folder', self.available)[0]['confirmed_attempts'], 1)

    def test_confirmed_contradiction_suppresses_method(self):
        learn(self.root, 'Create folder', self.result)
        failed = copy.deepcopy(self.result)
        failed.update(success=False, task_id='b'*32)
        failed['latest_acceptance'][0]['success'] = False
        failed['history'][-1]['checks'][0]['success'] = False
        self.assertTrue(learn(self.root, 'Create folder', failed))
        self.assertEqual(recall(self.root, 'folder', self.available), [])

    def test_provider_failure_does_not_contradict_verified_method(self):
        learn(self.root, 'Create folder', self.result)
        failed = dict(self.result, success=False, task_id='c'*32, phase='agent', error='HTTP 400')
        self.assertFalse(learn(self.root, 'Create folder', failed))
        self.assertEqual(len(recall(self.root, 'folder', self.available)), 1)

    def test_changed_tool_catalog_excludes_stale_method(self):
        learn(self.root, 'Create folder', self.result)
        self.assertEqual(recall(self.root, 'folder', {'content.list'}), [])

    def test_task_text_values_and_secrets_are_never_stored(self):
        learn(self.root, 'Create folder api-key SECRET_UNIQUE_VALUE password hunter2', self.result)
        path = self.root / 'Saved/HarnessMemory/procedures.sqlite3'
        with closing(sqlite3.connect(path)) as db:
            stored = json.dumps(db.execute('SELECT * FROM procedures').fetchall())
        for text in ['SECRET_UNIQUE_VALUE', 'hunter2', '/Game/PrivateName', 'api-key']:
            self.assertNotIn(text, stored)

    def test_later_mutation_invalidates_method_evidence(self):
        self.result['history'].append(copy.deepcopy(self.result['history'][0]))
        self.assertFalse(learn(self.root, 'Create folder', self.result))
