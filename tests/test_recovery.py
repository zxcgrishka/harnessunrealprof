import copy
import json
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.diagnostics.replay import diagnose_task, recorded_cases, replay_case
from unreal_harness.unreal.planner import PlanningFailure, OpenAICompatiblePlanner
from unreal_harness.recovery.strategies import revise_probe
from unreal_harness.unreal.protocol import parse_content
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task
from test_task_agent import World, Planner, RESEARCH, CREATE, FINISH, CRITERIA, act


class AdaptivePlanner(Planner):
    def __init__(self, steps, recoveries, criteria=None):
        super().__init__(steps, criteria)
        self.recoveries = deque(copy.deepcopy(recoveries))
        self.failures = []

    def next_step(self, task, context):
        self.contexts.append(copy.deepcopy(context))
        step = self.steps.popleft()
        if isinstance(step, Exception):
            raise step
        return step

    def recover_step(self, task, context, problem):
        self.failures.append(copy.deepcopy(problem))
        return self.recoveries.popleft()


class SelectedWorld(World):
    def submit(self, document, **kwargs):
        self.documents.append(copy.deepcopy(document))
        if document.get('dry_run'):
            return {'success': True, 'commands': []}
        commands = []
        for command in document['commands']:
            if command['action'] == 'system.capabilities':
                data = {'actions': ['level.inspect'], 'graph_bridge_available': False}
            else:
                actors = [] if command['arguments'].get('selected_only') else [{'label': 'PlayerStart', 'class': '/Script/Engine.PlayerStart'}]
                data = {'actors': actors, 'total': len(actors)}
            commands.append({'id': command['id'], 'action': command['action'], 'success': True, 'data': data})
        return {'success': True, 'commands': commands, 'changed_objects': []}


class RecoveryTests(unittest.TestCase):
    def test_reasoning_examples_are_never_executed_as_final_answers(self):
        final = json.dumps({'status': 'help', 'reason': 'Read schema', 'help_query': 'workflow', 'commands': []})
        reasoning = '<think>Example only: {"commands":[{"action":"object.set"}]}</think>'
        self.assertEqual(parse_content(reasoning + final)['status'], 'help')
        self.assertEqual(parse_content('```json\n' + final + '\n```')['status'], 'help')
        for content in (reasoning + 'status: act\ncommands: []', '<think>' + final, 'Example: ' + final, final + final):
            with self.assertRaises(ValueError):
                parse_content(content)

    def test_arbitrary_json_shapes_are_blocked_or_adapted_without_crashing_replay(self):
        for content in (None, [], 'not JSON', 17, {'status': []}, {'status': {}}, {'status': 'help', 'reason': 'schema', 'commands': {'action': 'object.set'}},
                        {'status': 'act', 'reason': 'bad', 'commands': [{'id': 'x', 'action': 'object.set', 'arguments': None}]}):
            case = {'task': 'inspect', 'phase': 'action', 'stage': 'step', 'criteria': CRITERIA,
                    'actions': ['content.list'], 'content': content}
            result = replay_case(case)
            self.assertIn(result['outcome'], {'adapted', 'rejected'})
            self.assertEqual(result['native_commands_executed'], 0)

    def test_stagnation_triggers_a_different_approach(self):
        planner = AdaptivePlanner([RESEARCH, RESEARCH, RESEARCH, CREATE, FINISH],
                                  [{'strategy': 'replan', 'reason': 'No progress from repeated reads', 'approach': 'Create the requested missing folder'}])
        result = TaskAgent(World(), planner).run('create folder')
        self.assertTrue(result['success'], result)
        self.assertEqual(planner.failures[0]['category'], 'stagnation')

    def test_protocol_failure_recovers_via_fresh_evidence_and_keeps_original_criteria(self):
        with tempfile.TemporaryDirectory() as directory:
            world = World(Path(directory))
            planner = AdaptivePlanner([RESEARCH, PlanningFailure('malformed reply'), CREATE, FINISH],
                                      [{'strategy': 'inspect', 'reason': 'Read actual state', 'commands': RESEARCH['commands']}])
            result = TaskAgent(world, planner).run('create /Game/Target')
            self.assertTrue(result['success'], result)
            self.assertEqual(result['criteria'], CRITERIA)
            self.assertEqual(result['recovery_attempts'], 1)
            self.assertEqual(planner.failures[0]['category'], 'schema_validation')
            self.assertTrue(Path(result['diagnostics_path']).is_file())
            self.assertEqual(len([d for d in world.documents if any(c['action'] == 'content.create_folder' for c in d['commands']) and not d.get('dry_run')]), 1)

    def test_known_native_failure_is_reconciled_and_completed_work_is_preserved(self):
        world = World()
        world.fail_next = True
        revised = act('content.create_folder', {'path': '/Game/Target', 'conflict_mode': 'reuse'})
        planner = AdaptivePlanner([RESEARCH, CREATE, revised, FINISH],
                                  [{'strategy': 'inspect', 'reason': 'Inspect after known failure', 'commands': RESEARCH['commands']}])
        result = TaskAgent(world, planner).run('create folder')
        self.assertTrue(result['success'], result)
        self.assertEqual(planner.failures[0]['category'], 'execution')

    def test_unknown_execution_never_enters_recovery_or_replays_a_mutation(self):
        world = World()
        world.unknown_next = True
        planner = AdaptivePlanner([RESEARCH, CREATE], [{'strategy': 'replan', 'reason': 'unsafe retry', 'approach': 'retry'}])
        result = TaskAgent(world, planner).run('create folder')
        self.assertFalse(result['success'])
        self.assertIn('unknown', result['error'])
        self.assertEqual(planner.failures, [])
        self.assertEqual(result['recovery_attempts'], 0)

    def test_recovery_cannot_execute_mutations_and_uses_a_bounded_fallback(self):
        world = World()
        planner = AdaptivePlanner([RESEARCH, PlanningFailure('bad reply'), CREATE, FINISH],
                                  [{'strategy': 'inspect', 'reason': 'bad', 'commands': CREATE['commands']},
                                   {'strategy': 'help', 'reason': 'get schema', 'help_query': 'content.create_folder'}])
        result = TaskAgent(world, planner).run('create folder')
        self.assertTrue(result['success'], result)
        self.assertEqual(result['recovery_attempts'], 2)
        self.assertEqual(len([d for d in world.documents if not d.get('dry_run') and any(c['action'] == 'content.create_folder' for c in d['commands'])]), 1)

    def test_unproductive_recovery_stops_after_three_episodes_and_exports_one_report(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = AdaptivePlanner([RESEARCH] + [PlanningFailure('bad reply')] * 4,
                                      [{'strategy': 'replan', 'reason': 'simpler', 'approach': 'one read'}] * 3)
            result = TaskAgent(World(Path(directory)), planner).run('create folder')
            self.assertFalse(result['success'])
            self.assertEqual(result['phase'], 'recovery')
            self.assertEqual(result['recovery_attempts'], 1)
            self.assertIn('already attempted', result['error'])
            bundle = json.loads(Path(result['diagnostics_path']).read_text(encoding='utf-8'))
            self.assertEqual(bundle['checkpoint']['task'], 'create folder')
            self.assertTrue(bundle['local_only'])

    def test_retrieval_revision_survives_resume_without_changing_fixed_predicates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            criterion = {'id': 'player', 'description': 'PlayerStart exists', 'command': {'id': 'check', 'action': 'level.inspect', 'arguments': {'selected_only': True}},
                         'path': 'actors', 'operator': 'contains', 'value': {'label': 'PlayerStart'}}
            research = act('level.inspect', {})
            planner = AdaptivePlanner([research, FINISH, {'status': 'unsupported', 'reason': 'paused fixture', 'commands': []}],
                                      [{'strategy': 'revise_probe', 'reason': 'Wrong retrieval scope', 'criterion_id': 'player', 'arguments': {'selected_only': False}}], [criterion])
            stopped = TaskAgent(SelectedWorld(root), planner, max_steps=3).run('Find PlayerStart', read_only=True)
            self.assertFalse(stopped['success'])
            saved = load_task(root, stopped['task_id'])
            self.assertEqual(saved['criteria'], [criterion])
            self.assertEqual(saved['probe_overrides']['player']['selected_only'], False)
            resumed = TaskAgent(SelectedWorld(root), Planner([research, FINISH])).resume(stopped['task_id'])
            self.assertTrue(resumed['success'], resumed)
            self.assertEqual(resumed['criteria'], [criterion])

    def test_probe_revision_cannot_relax_thresholds_targets_or_explicit_selection(self):
        with self.assertRaises(ValueError):
            revise_probe(CRITERIA, {}, 'folder', {'value': False}, 'create folder')
        with self.assertRaises(ValueError):
            revise_probe(CRITERIA, {}, 'folder', {'limit': 100}, 'create folder')
        criterion = {'id': 'actor', 'command': {'id': 'read', 'action': 'level.inspect', 'arguments': {'selected_only': True}},
                     'path': 'actors', 'operator': 'contains', 'value': {'label': 'Car'}}
        for patch_args in ({'class': '/Script/Engine.Actor'}, {'query': 'Car', 'selected_only': False}):
            with self.assertRaises(ValueError):
                revise_probe([criterion], {}, 'actor', patch_args, 'Inspect selected actors')

    def test_actual_recorded_help_payload_is_quarantined_and_replay_is_offline(self):
        content = {'status': 'help', 'reason': 'I need the asset search schema', 'commands': [
            {'id': 'wrong', 'action': 'content.create_folder', 'arguments': {'path': '/Game/Blueprints/SearchTestFolder'}}]}
        case = {'task': 'сделай гонки', 'phase': 'action', 'stage': 'step', 'criteria': CRITERIA,
                'actions': ['asset.search', 'content.create_folder'], 'content': json.dumps(content)}
        with patch.object(OpenAICompatiblePlanner, '_request', side_effect=AssertionError('No inference in replay')):
            result = replay_case(case)
        self.assertEqual(result['outcome'], 'adapted')
        self.assertEqual(result['status'], 'help')
        self.assertEqual(result['quarantined_commands'], 1)
        self.assertEqual(result['native_commands_executed'], 0)

    def test_real_provider_recovers_with_independent_typed_decision(self):
        planner = OpenAICompatiblePlanner(profile={'probe_schema': False}, model='fixture')
        decision = {'strategy': 'inspect', 'reason': 'Read state', 'commands': RESEARCH['commands']}
        with patch.object(planner, '_request', return_value={'choices': [{'message': {'content': json.dumps(decision)}}]}):
            actual = planner.recover_step('create folder', {'action_catalog': describe_contract(['content.list', 'content.create_folder']),
                                                          'criteria': CRITERIA, 'history': []}, {'category': 'protocol', 'error': 'bad status'})
        self.assertEqual(actual, decision)

    def test_local_diagnose_collects_replay_case_without_editing_original_checkpoint(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            planner = AdaptivePlanner([RESEARCH, PlanningFailure('bad reply')], [{'strategy': 'stop', 'reason': 'Need a capable model'}])
            result = TaskAgent(World(root), planner).run('create folder')
            before = Path(result['audit_path']).read_bytes()
            report = diagnose_task(root, result['task_id'])
            self.assertTrue(Path(report['path']).is_file())
            self.assertEqual(Path(result['audit_path']).read_bytes(), before)
