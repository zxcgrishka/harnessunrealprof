import json
import tempfile
import unittest
from pathlib import Path

from unreal_harness.project_instructions import (read_instructions, with_instructions,
                                                authority_policy, validate_authority, load_authority)


def document(action, **arguments):
    return {'commands': [{'id': 'test', 'action': action, 'arguments': arguments}]}


class PolicyChainTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name).resolve()
        self.project = self.root / 'project'
        self.project.mkdir()
        self.policy = {'version': 1, 'allowed_packages': ['/Game/Aurora'],
                       'protected_packages': ['/Game/Aurora/Protected'],
                       'allowed_actor_paths': ['/Game/Maps/Main.Main:PersistentLevel.Core']}

    def test_chain_applies_only_explicit_scopes_in_ancestor_order(self):
        (self.project / 'AGENTS.md').write_text('Root', encoding='utf8')
        nested = self.project / 'Plugins' / 'Aurora'
        nested.mkdir(parents=True)
        (nested.parent / 'AGENTS.md').write_text('Plugin', encoding='utf8')
        (nested / 'AGENTS.md').write_text('Nested', encoding='utf8')
        trusted = self.root / 'SYSTEM.md'
        trusted.write_text('Trusted', encoding='utf8')
        self.assertEqual(read_instructions(self.project)['content'], 'Root')
        instructions = read_instructions(self.project, system_policy=trusted, scopes=['Plugins/Aurora'])
        self.assertEqual(instructions['content'], 'Trusted\n\nRoot\n\nPlugin\n\nNested')
        payload = with_instructions({'messages': [{'role': 'system', 'content': 'Protocol'},
                                                {'role': 'user', 'content': '{"task":"test"}'}]}, instructions)
        data = json.loads(payload['messages'][1]['content'])
        self.assertEqual(data['trusted_system_policy'], 'Trusted')
        self.assertEqual(len(data['instruction_layers']), 4)

    def test_scope_escape_and_missing_explicit_policy_fail(self):
        with self.assertRaises(ValueError):
            read_instructions(self.project, scopes=['..'])
        with self.assertRaises(ValueError):
            read_instructions(self.project, system_policy=self.root / 'missing.md')

    def test_package_boundaries_and_protection_are_enforced(self):
        validate_authority(document('material.create', folder='/Game/Aurora', name='M_Core'), self.policy)
        for folder in ('/Game/AuroraBackup', '/Game/Aurora/Protected', '/Game/Aurora/../Other'):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                validate_authority(document('material.create', folder=folder, name='M_Core'), self.policy)

    def test_saves_check_every_package_and_reject_broad_save(self):
        validate_authority(document('project.save', save_level=False, asset_paths=['/Game/Aurora/M.M']), self.policy)
        for action, args in [('project.save', {'save_level': True, 'asset_paths': ['/Game/Aurora/M']}),
                             ('project.save', {'save_level': False}),
                             ('asset.save', {'assets': ['/Game/Aurora/M', '/Game/Other/M']}),
                             ('asset.save', {'packages': ['/Game/Aurora/Protected/M']})]:
            with self.subTest(action=action, args=args), self.assertRaises(ValueError):
                validate_authority(document(action, **args), self.policy)

    def test_actor_writes_require_exact_identity_and_respect_protected_map(self):
        actor = self.policy['allowed_actor_paths'][0]
        validate_authority(document('level.set_actor_transform', actor_path=actor), self.policy)
        with self.assertRaises(ValueError):
            validate_authority(document('level.set_actor_transform', actor_label='Core'), self.policy)
        with self.assertRaises(ValueError):
            validate_authority(document('level.set_actor_transform', actor_path=actor + 'Other'), self.policy)
        protected = dict(self.policy, protected_packages=['/Game/Maps'])
        with self.assertRaises(ValueError):
            validate_authority(document('level.delete_actor', actor_path=actor), protected)

    def test_unknown_write_denied_and_reads_unaffected(self):
        with self.assertRaises(ValueError):
            validate_authority(document('object.set', object='/Game/Aurora/M'), self.policy)
        validate_authority(document('asset.inspect', asset='/Game/Other/M'), self.policy)

    def test_explicit_file_normalizes_and_rejects_ambiguous_policy(self):
        path = self.root / 'authority.json'
        path.write_text(json.dumps(self.policy), encoding='utf8')
        self.assertEqual(load_authority(path), authority_policy(self.policy))
        for policy in ({'version': True}, {'version': 1, 'allowed_packages': ['/Game/*']},
                       {'version': 1, 'unexpected': []}):
            with self.subTest(policy=policy), self.assertRaises(ValueError):
                authority_policy(policy)
