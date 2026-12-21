import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from unreal_harness.session.agent import TaskAgent
from unreal_harness.subagents import stage_executor
from unreal_harness.providers.routing import Ledger
from test_prompt_plan import World
from test_goal_behavior import GoalPlanner


class SubagentLayerTests(unittest.TestCase):
    def test_child_gets_explicit_policy_and_own_mutable_state(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            planner.ledger = Ledger()
            child_planner = GoalPlanner()
            child_planner.ledger = planner.ledger
            approval = lambda _: True
            parent = TaskAgent(World(directory), planner, permissions='review', approve=approval)
            parent.prompt_plan = dict(items=[dict(title='task')])
            parent.team_session = object()
            parent.history = [dict(secret='parent observations')]
            parent.external_tools = object()
            with patch('unreal_harness.providers.routing.worker', return_value=child_planner):
                child = stage_executor(parent, 'author', 'builder')
            self.assertIs(child.transport, parent.transport)
            self.assertIs(child.planner.ledger, planner.ledger)
            self.assertEqual(child.permissions, 'review')
            self.assertIs(child.approve, approval)
            self.assertIsNone(child.team_session)
            self.assertFalse(hasattr(child, 'history'))
            self.assertIsNot(child.recovery_usage, parent.recovery_usage)
            self.assertIsNot(child.prompt_plan, parent.prompt_plan)
            self.assertFalse(getattr(child, 'external_tools', None))
            child.prompt_plan['items'][0]['title'] = 'child'
            self.assertEqual(parent.prompt_plan['items'][0]['title'], 'task')
            with self.assertRaisesRegex(ValueError, 'Nested'):
                stage_executor(child, 'author', 'builder')

    def test_review_compatibility_exports(self):
        from unreal_harness.subagents import review_snapshot
        from unreal_harness.subagents import review_snapshot as layered
        self.assertIs(review_snapshot, layered)

    def test_stage_workers_have_separate_persisted_traces(self):
        from unreal_harness.planning.prompt_plan import run_prompt
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            planner.profile = dict(worker_models={'author': 'builder'})
            planner.plan_tasks = lambda *_: [dict(title='Build independent deliverable', access='write'),
                                            dict(title='Build dependent deliverable', access='write')]
            child = GoalPlanner(first_blocked=False)
            events = []
            parent = TaskAgent(World(Path(directory)), planner, progress_callback=events.append)
            with patch('unreal_harness.providers.routing.worker', return_value=child):
                result = run_prompt(parent, 'Create both folders')
            self.assertTrue(result['success'], result.get('error'))
            ids = {e['task_id'] for e in events if e.get('kind') == 'host_build'}
            self.assertEqual(len(ids), 2)
            for ident in ids:
                self.assertTrue((Path(directory) / 'Saved/HarnessTasks' / (ident + '.jsonl')).is_file())
            self.assertEqual({name for name, _ in child.runs}, {'Build dependent deliverable'})
