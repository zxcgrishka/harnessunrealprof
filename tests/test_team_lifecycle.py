import threading
import unittest
from unreal_harness.subagents import TeamSession, model_snapshot_reviewer


class TeamLifecycleTests(unittest.TestCase):
    def test_factory_is_lazy_and_independent(self):
        made = []
        class Planner:
            def _structured(self, instruction, context, schema, validator):
                result = {'verdict': 'approve', 'summary': 'ok', 'evidence_refs': ['/commands'], 'proposals': []}
                validator(result)
                return result
        def factory():
            made.append(Planner())
            return made[-1]
        reviewer = model_snapshot_reviewer(factory)
        self.assertFalse(made)
        session = TeamSession([{'worker_id': 'a', 'ownership': ['/Game/A']},
                               {'worker_id': 'b', 'ownership': ['/Game/B']}], reviewer)
        for worker in ('a', 'b'):
            session.dispatch('spawn', worker_id=worker, task='review', snapshot={'commands': []})
        for worker in ('a', 'b'):
            self.assertTrue(session.dispatch('wait', worker_id=worker)['success'])
        self.assertTrue(session.dispatch('merge')['success'])
        self.assertFalse(session.dispatch('merge', snapshot={'commands': ['changed']})['success'])
        self.assertEqual(len(made), 2)
        session.dispatch('cancel', worker_id='a')
        self.assertFalse(session.dispatch('merge')['success'])

    def test_overlap_and_invalid_evidence_fail_closed(self):
        reviewer = lambda *args: {'verdict': 'approve', 'summary': '', 'evidence_refs': ['/missing']}
        session = TeamSession([{'worker_id': 'a', 'ownership': ['x']},
                               {'worker_id': 'b', 'ownership': ['x']}], reviewer)
        with self.assertRaises(ValueError):
            session.dispatch('spawn', worker_id='a', task='test', snapshot={})
        session = TeamSession([{'worker_id': 'a', 'ownership': ['x']}], reviewer)
        session.dispatch('spawn', worker_id='a', task='test', snapshot={})
        self.assertFalse(session.dispatch('wait', worker_id='a')['success'])

    def test_agent_dispatches_worker_steps_and_still_reviews_writes(self):
        from unreal_harness.session.agent import TaskAgent
        from test_task_agent import Planner, World, RESEARCH, CREATE, FINISH
        reviews = []
        def review(task, snapshot, assignment):
            reviews.append(snapshot)
            return {'verdict': 'approve', 'summary': 'ok', 'evidence_refs': ['/criteria']}
        def team(operation):
            return {'status': 'team', 'operation': operation, 'worker_id': 'a' if operation != 'merge' else '',
                    'message': '', 'commands': [], 'reason': 'inspect'}
        planner = Planner([RESEARCH, team('spawn'), team('wait'), team('merge'), CREATE, FINISH])
        agent = TaskAgent(World(), planner, review_assignments=[{'worker_id': 'a', 'ownership': ['/Game/Target']}],
                          snapshot_reviewer=review)
        result = agent.run('create /Game/Target')
        self.assertTrue(result['success'], result.get('error'))
        self.assertTrue(planner.contexts[4]['team_result']['result']['success'])
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[-1]['commands'], CREATE['commands'])
