import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_task_agent import CRITERIA, FINISH, RESEARCH, Planner, World, act, command
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.planning.decision_review import continuation_summary, observed_matches
from unreal_harness.memory.store import ProjectMemory
from unreal_harness.unreal.planner import OpenAICompatiblePlanner, ProviderError
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task


class ResumeProgressTests(unittest.TestCase):
    def test_recovery_loads_next_contracts_before_planning_without_executing_them(self):
        from test_recovery import AdaptivePlanner
        planner = AdaptivePlanner([RESEARCH, RESEARCH, RESEARCH, FINISH], [
            dict(strategy='replan', reason='Already inspected', approach='Consider authoring',
                 next_actions=['content.create_folder'])])
        world = World()
        world.folders.add('/Game/Target')
        result = TaskAgent(world, planner).run('Create a folder')
        self.assertTrue(result['success'], result.get('error'))
        self.assertEqual(planner.contexts[-1]['tool_help']['requested_actions'], ['content.create_folder'])
        self.assertFalse(result['changed_objects'])

    def test_partial_read_redirect_runs_only_new_commands_and_preserves_original_proposal(self):
        target = act('content.list', {'path': '/Game/Target'})
        mixed = copy.deepcopy(target)
        mixed['commands'].append(command('content.list', {'path': '/Game/Other'}, 'other'))
        planner = Planner([target, target, mixed, FINISH])
        world = World()
        world.folders.add('/Game/Target')
        result = TaskAgent(world, planner).run('Create a folder')
        self.assertTrue(result['success'], result.get('error'))
        actions = [row['document']['commands'] for row in result['history'] if row['phase'] == 'action']
        self.assertEqual(actions, [target['commands'], [mixed['commands'][1]]])
        feedback = planner.contexts[-1]['decision_feedback']['repeated_read']
        self.assertEqual(feedback['repeated_command_ids'], ['step'])
        self.assertEqual(len(mixed['commands']), 2)

    def test_resume_rechecks_external_changes_without_rehydrating_old_observations(self):
        inspect = act('content.list', {'path': '/Game/Target'})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            world = World(root)
            first = TaskAgent(world, Planner([RESEARCH, inspect]), max_steps=2).run('Create a folder')
            self.assertFalse(first['success'])
            world.folders.add('/Game/Target')
            planner = Planner([inspect, FINISH])
            result = TaskAgent(world, planner).resume(first['task_id'])
            self.assertTrue(result['success'], result.get('error'))
            self.assertEqual(planner.contexts[0]['history'], [])
            self.assertEqual(planner.contexts[0]['continuation']['refresh_criteria'], ['folder'])
            self.assertEqual(planner.contexts[1]['observed_matches'], ['folder'])
            self.assertTrue(any(row['phase'] == 'acceptance' for row in result['history']))
            self.assertGreater(len(load_task(root, result['task_id'])['history']), len(first['history']))
            memory = ProjectMemory(root)
            with patch.object(memory, 'load_checkpoint', side_effect=AssertionError('hydrated archive')):
                chain = memory.lineage_handoff(result['task_id'])
            self.assertEqual(chain['turns'][1]['same_prompt_as'], result['task_id'])

    def test_reconcile_uses_inspected_criteria_and_never_plays_or_replays_writes(self):
        probe = CRITERIA[0]['command']
        prior = dict(document={'commands': [probe]}, result={'success': True, 'commands': [
            dict(id=probe['id'], success=True, data={'directory_exists': True})]})
        criteria = CRITERIA + [dict(CRITERIA[0], id='play', command=dict(probe, action='gameplay.verify_startup'))]
        summary = continuation_summary([prior], criteria)
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        context = dict(phase='reconcile', history=[], host_discovery=True, criteria=criteria, continuation=summary,
                       action_catalog=describe_contract(['content.list', 'content.create_folder']), read_only=False)
        with patch.object(planner, '_request', side_effect=AssertionError('unexpected model call')):
            result = planner.next_step('Create a folder', context)
        self.assertEqual(result['commands'], [dict(probe, id='refresh_1')])
        self.assertEqual(observed_matches(criteria, [prior]), ['folder'])
        write = dict(document=act('content.create_folder', {'path': '/Game/New'}), result={'success': False})
        self.assertEqual(observed_matches(criteria, [prior, write]), [])

    def test_request_deduplication_does_not_move_session_history_boundary(self):
        agent = TaskAgent(World(), Planner([RESEARCH, FINISH]))
        agent.run('Inspect folders')
        agent.history = [copy.deepcopy(agent.history[0]) for _ in range(12)]
        agent._event(dict(kind='context_compaction', reason='pre_request_budget'))
        self.assertIsNone(agent.compaction)
        agent.compaction = {'history_offset': 8}
        feedback = {'repeated_read': {'observations': [{'history_index': 1}]}}
        self.assertEqual(len(agent._working_history(feedback)), 5)

    def test_task_deadline_is_distinct_from_provider_timeout(self):
        planner = OpenAICompatiblePlanner(model='deadline-fixture', profile={'probe_schema': False})
        planner.task_deadline = 0
        with patch.object(planner, '_request', side_effect=TimeoutError('waiting for headers')):
            with self.assertRaisesRegex(ProviderError, 'Task time budget exhausted'):
                planner._request_safe({'messages': []}, {}, output_schema={'type': 'object'})
