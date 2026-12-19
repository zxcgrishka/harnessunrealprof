import copy
import unittest
from scripts.validate_release_evidence import validate_reports


def report():
    return {'model': 'example', 'project': '/test/project', 'model_inference_tested': True,
            'requested': 1, 'completed': 1, 'cases': [{
                'id': 'end_to_end', 'success': True, 'known_failure_injected': True,
                'agent_result': {'success': True}, 'checks': [{'success': True}],
                'metrics': {'recovery_attempts': 1},
                'release_evidence': {'version': 1, 'source': 'run_agent_evals',
                    'model_requests': 2, 'model_responses': 2, 'native_confirmations': [{
                        'run_id': 'native', 'audit_path': '/native/result.json', 'commands': [
                            {'action': 'level.create_primitive', 'success': True},
                            {'action': 'gameplay.verify_startup', 'success': True,
                             'data': {'steps': [{'kind': 'assert_property', 'passed': True}]}}]}]},
                'reopen': {'status': 'completed', 'success': True, 'checks': [{'success': True}],
                    'result': {'run_id': 'reopened', 'audit_path': '/reopened/result.json',
                               'success': True, 'changed_objects': []}}}]}


class ReleaseEvidenceTests(unittest.TestCase):
    def test_full_recorded_coverage_passes(self):
        self.assertTrue(validate_reports([report()])['success'])

    def test_play_without_an_assertion_does_not_establish_behavior_or_writes(self):
        value = report()
        receipts = value['cases'][0]['release_evidence']['native_confirmations']
        receipts[0]['commands'].pop(0)
        receipts[0]['commands'][0]['data']['steps'][0]['kind'] = 'move_pawn'
        outcome = validate_reports([value])
        self.assertFalse(outcome['coverage']['gameplay'])
        self.assertFalse(outcome['coverage']['mutation'])

    def test_inline_compile_requires_native_read_back_of_the_same_blueprint(self):
        value = report()
        case = value['cases'][0]
        case['required_tools'] = ['blueprint.compile']
        commands = case['release_evidence']['native_confirmations'][0]['commands']
        commands.extend([{'action': 'blueprint.edit', 'success': True,
                          'data': {'compiled': True, 'blueprint': '/Game/Test', 'compile_status': 'BS_UP_TO_DATE'}},
                         {'action': 'blueprint.inspect', 'success': True,
                          'data': {'path': '/Game/Other.Other', 'compile_status': 'BS_UP_TO_DATE'}}])
        self.assertFalse(validate_reports([value])['success'])
        commands[-1]['data']['path'] = '/Game/Test.Test'
        self.assertTrue(validate_reports([value])['success'])

    def test_synthetic_and_legacy_reports_do_not_establish_live_reliability(self):
        for value in ({'cases': 60, 'correct_decisions': 60}, {},
                      dict(report(), model_inference_tested=False)):
            self.assertFalse(validate_reports([value])['success'])

    def test_each_requirement_is_independently_required(self):
        base = report()
        variants = []
        for field, value in [('known_failure_injected', False), ('metrics', {}),
                             ('reopen', {'status': 'pending'}), ('checks', []), ('success', False)]:
            altered = copy.deepcopy(base)
            altered['cases'][0][field] = value
            variants.append(altered)
        for field, value in [('model_requests', 0), ('model_responses', 0),
                             ('native_confirmations', []), ('source', 'synthetic')]:
            altered = copy.deepcopy(base)
            altered['cases'][0]['release_evidence'][field] = value
            variants.append(altered)
        for altered in variants:
            self.assertFalse(validate_reports([altered])['success'], altered)

    def test_skipped_or_failed_native_commands_never_prove_coverage(self):
        for field, value in [('skipped', True), ('success', False)]:
            altered = report()
            for cmd in altered['cases'][0]['release_evidence']['native_confirmations'][0]['commands']:
                cmd[field] = value
            self.assertFalse(validate_reports([altered])['success'])

    def test_pending_or_empty_reopen_proof_fails(self):
        for field, value in [('checks', []), ('result', {'success': True}), ('status', 'pending')]:
            altered = report()
            altered['cases'][0]['reopen'][field] = value
            self.assertFalse(validate_reports([altered])['success'])

    def test_duplicate_confirmation_does_not_create_new_evidence(self):
        first = report()
        second = copy.deepcopy(first)
        self.assertFalse(validate_reports([first, second])['success'])
