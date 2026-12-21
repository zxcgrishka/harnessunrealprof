import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from unreal_harness.diagnostics.health import task_readiness
from unreal_harness.session.history import interactive_result
from unreal_harness.instructions import (
    authority_policy,
    validate_write_baseline,
)


class TaskReadinessTests(unittest.TestCase):
    def report(self, planner, checks=()):
        with patch('unreal_harness.diagnostics.health.inspect_project', return_value=(Path('.'), list(checks))), patch('unreal_harness.diagnostics.health.validate_runtime'):
            return task_readiness('.', planner, {'actions': ['level.inspect']}, required_actions=['level.inspect'])

    def test_listing_does_not_establish_generation(self):
        planner = SimpleNamespace(profile={}, probe_capabilities=lambda **kw: {'schema_constraint_probe': False})
        self.assertFalse(self.report(planner)['success'])

    def test_cli_shows_failed_probe_reason(self):
        planner = SimpleNamespace(profile={}, probe_capabilities=lambda **kw: {
            'schema_constraint_probe': False, 'probe_error': 'HTTP 400 · Invalid schema'})
        output = interactive_result({'phase': 'readiness', 'error': 'Task preflight failed',
                                     'readiness': self.report(planner)})
        self.assertIn('inference · HTTP 400 · Invalid schema', output)

    def test_live_generation_and_context_have_separate_evidence(self):
        planner = SimpleNamespace(profile={}, probe_capabilities=lambda **kw: {'schema_constraint_probe': True})
        result = self.report(planner)
        self.assertTrue(result['success'])
        self.assertFalse(next(c for c in result['checks'] if c['name'] == 'context_budget')['server_capacity_verified'])

    def test_pending_prevents_generation_even_confirmed(self):
        planner = SimpleNamespace(profile={}, probe_capabilities=lambda **kw: self.fail('pending must block inference'))
        self.assertFalse(self.report(planner, [{'name': 'pending', 'status': 'warning'}])['success'])

    def test_unsaved_work_requires_explicit_acknowledgement(self):
        document = {'commands': [{'id': 'edit', 'action': 'blueprint.compile', 'arguments': {'blueprint': '/Game/BP.BP'}}]}
        baseline = {'complete': True, 'dirty_packages': ['/Game/BP']}
        with self.assertRaisesRegex(ValueError, 'acknowledgement'):
            validate_write_baseline(document, baseline)
        policy = authority_policy({'version': 1, 'acknowledged_dirty_packages': ['/Game/BP']})
        validate_write_baseline(document, baseline, policy)

    def test_other_unsaved_package_does_not_block_targeted_edit(self):
        validate_write_baseline({'commands': [{'id': 'e', 'action': 'blueprint.compile', 'arguments': {'blueprint': '/Game/B'}}]},
                                {'complete': True, 'dirty_packages': ['/Game/A']})

    def test_dirty_aliases_and_unresolved_references_cannot_bypass_baseline(self):
        from unreal_harness.unreal.contracts.action_contract import validate_document
        baseline = {'complete': True, 'dirty_packages': ['/Game/Dirty']}
        for key in ('assets', 'asset_paths', 'packages', 'package_paths'):
            doc = {'commands': [{'id': 'save', 'action': 'asset.save', 'arguments': {key: ['/Game/Dirty.Dirty']}}]}
            validate_document(doc)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, 'acknowledgement'):
                validate_write_baseline(doc, baseline)
        doc = {'commands': [{'id': 'read', 'action': 'asset.inspect', 'arguments': {'asset': '/Game/Dirty'}},
                            {'id': 'compile', 'action': 'blueprint.compile',
                             'arguments': {'blueprint': {'$ref': 'read.data.path'}, 'save': True}}]}
        validate_document(doc)
        with self.assertRaisesRegex(ValueError, 'Unresolved'):
            validate_write_baseline(doc, baseline)

    def test_unknown_baseline_blocks_writes(self):
        with self.assertRaises(ValueError):
            validate_write_baseline({'commands': [{'id': 'e', 'action': 'blueprint.compile', 'arguments': {'blueprint': '/Game/B'}}]}, None)
