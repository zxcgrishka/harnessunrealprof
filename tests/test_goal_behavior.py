"""End-to-end behavior checks for goal scheduling and safe partial progress."""
import copy
import tempfile
import unittest
from collections import deque
from pathlib import Path
from unittest.mock import patch
from unreal_harness.session.store import load_task

from test_prompt_plan import World, command, act, RESEARCH
from unreal_harness.planning.prompt_plan import resume_prompt, run_prompt
from unreal_harness.session.agent import TaskAgent

FINISH = {"status": "finish", "reason": "done", "commands": []}


class GoalPlanner:
    def __init__(self, dependency=None, first_blocked=True):
        self.dependency = dependency
        self.first_blocked = first_blocked
        self.runs = []
        self.step_queues = {}

    def plan_tasks(self, task, context):
        return [
            {"title": "Inspect unavailable capability", "access": "read", "depends_on": []},
            {"title": "Build independent deliverable", "access": "write", "depends_on": []},
            {"title": "Build dependent deliverable", "access": "write",
             "depends_on": ["s1"] if self.dependency is None else self.dependency},
        ]

    def prepare_task(self, task, context):
        if self.first_blocked and task == "Inspect unavailable capability":
            return {"status": "unsupported", "goal": task, "reason": "Capability unavailable", "criteria": []}
        folder = "/Game/Independent" if "independent" in task else "/Game/Dependent"
        return {"status": "ready", "goal": task, "criteria": [{
            "id": "exists", "description": "Requested folder exists",
            "command": command("content.list", {"path": folder}, "check"),
            "path": "directory_exists", "operator": "equals", "value": True,
        }]}

    def next_step(self, task, context):
        self.runs.append((task, copy.deepcopy(context)))
        if self.first_blocked and task == "Inspect unavailable capability":
            return {"status": "unsupported", "reason": "Capability unavailable", "commands": []}
        if task not in self.step_queues:
            folder = "/Game/Independent" if "independent" in task else "/Game/Dependent"
            self.step_queues[task] = deque([RESEARCH, act("content.create_folder", {"path": folder}), FINISH])
        return self.step_queues[task].popleft()


class GoalBehaviorTests(unittest.TestCase):
    def test_failed_fixed_check_gets_alternative_then_fresh_verification(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            title = 'Build independent deliverable'
            planner.plan_tasks = lambda *_: [dict(title=title, access='write')]
            planner.step_queues[title] = deque([RESEARCH, FINISH,
                act('content.create_folder', {'path': '/Game/Independent'}), FINISH])
            reviews = []
            def choose(task, context):
                reviews.append(context['phase'])
                return dict(decision='alternative', reason='No folder observed', approach='Create the folder')
            planner.review_strategy = choose
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, title)
            self.assertTrue(result['success'], result.get('error'))
            self.assertEqual(reviews, ['verification'])
            self.assertEqual([h['checks'][0]['success'] for h in result['history']
                              if h.get('phase') == 'acceptance'], [False, True])

    def test_new_write_breaking_prior_outcome_fails_final_verification(self):
        class ConflictingWorld(World):
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                if '/Game/Dependent' in result.get('changed_objects', []):
                    self.folders.remove('/Game/Independent')
                    result['changed_objects'].append('/Game/Independent')
                return result
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            planner.plan_tasks = lambda *_: [dict(title='Build independent deliverable', access='write'),
                                             dict(title='Build dependent deliverable', access='write')]
            world = ConflictingWorld(Path(directory))
            result = run_prompt(TaskAgent(world, planner, permissions='auto'), 'Create both folders')
            self.assertFalse(result['success'])
            self.assertEqual(result['phase'], 'requirement_verification', result.get('error'))
            first = result['prompt_plan']['items'][0]
            self.assertFalse(result['deferred_acceptance'][first['task_id']][0]['success'])

    def test_memory_failure_does_not_publish_continuation(self):
        from unreal_harness.session.agent import ProjectMemory
        save = ProjectMemory.save
        def faulty(memory, state, **kwargs):
            if state['report'].get('continue_independent'):
                raise OSError('memory unavailable')
            return save(memory, state, **kwargs)
        with tempfile.TemporaryDirectory() as directory, patch.object(ProjectMemory, 'save', faulty):
            world, agent = self.make_agent(Path(directory), GoalPlanner())
            result = run_prompt(agent, 'Complete three deliverables')
            state = load_task(Path(directory), result['task_id'])
            self.assertEqual(state['report']['phase'], 'audit')
            self.assertNotIn('continue_independent', state['report'])
            self.assertEqual(state['prompt_plan']['items'][0]['status'], 'active')
            self.assertEqual(world.folders, {'/Game'})

    def make_agent(self, root, planner):
        world = World(root)
        return world, TaskAgent(world, planner, permissions="auto")

    def test_local_block_runs_only_independent_work_and_keeps_final_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, "Complete three deliverables")
            self.assertFalse(result["success"])
            self.assertEqual(result["phase"], "partial")
            statuses = {i["title"]: i["status"] for i in result["prompt_plan"]["items"]}
            self.assertEqual(statuses["Inspect unavailable capability"], "blocked")
            self.assertEqual(statuses["Build independent deliverable"], "verified")
            self.assertEqual(statuses["Build dependent deliverable"], "planned")
            self.assertIn("/Game/Independent", world.folders)
            self.assertNotIn("/Game/Dependent", world.folders)
            self.assertEqual(list(dict.fromkeys(task for task, _ in planner.runs)),
                             ["Inspect unavailable capability", "Build independent deliverable"])
            state = planner.runs[-1][1]['session_state']
            self.assertEqual(state['blocked_stages'][0]['stage_id'], 's1')
            self.assertIn('Capability unavailable', str(state['working_memory']['unresolved']))

    def test_strategy_can_split_inferred_chain_but_never_override_explicit_edge(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            stages = planner.plan_tasks('', {})
            stages[1].pop('depends_on')
            planner.plan_tasks = lambda *_: stages
            def review(task, context):
                self.assertIn('s2', context['options'])
                self.assertNotIn('s3', context['options'])
                return dict(decision='s2', reason='No shared inputs', approach='Create the folder independently')
            planner.review_strategy = review
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, "Complete three deliverables")
            self.assertEqual(result['phase'], 'partial', result.get('error'))
            self.assertIn('/Game/Independent', world.folders)
            self.assertNotIn('/Game/Dependent', world.folders)

    def test_alternative_changes_method_and_preserves_fixed_acceptance(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            title = 'Build independent deliverable'
            planner.plan_tasks = lambda *_: [dict(title=title, access='write')]
            planner.step_queues[title] = deque([RESEARCH, dict(status='unsupported', reason='No template', commands=[]),
                act('content.create_folder', {'path': '/Game/Independent'}), FINISH])
            planner.review_strategy = lambda *_: dict(decision='alternative', reason='Template unnecessary',
                                                        approach='Use native folder creation')
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, title)
            self.assertTrue(result['success'], result.get('error'))
            self.assertEqual(planner.runs[-1][1]['session_state']['strategy'], 'Use native folder creation')
            self.assertEqual([c['id'] for c in result['latest_acceptance']], ['exists'])
            self.assertIn('/Game/Independent', world.folders)

    def test_revisit_blocked_stage_then_unlock_dependents_without_repeating_sibling(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            world, agent = self.make_agent(Path(directory), planner)
            partial = run_prompt(agent, 'Complete three deliverables')
            retry = GoalPlanner(first_blocked=False)
            title = partial['prompt_plan']['items'][0]['title']
            retry.step_queues[title] = deque([RESEARCH, FINISH])
            original = retry.prepare_task
            def prepare(task, context):
                result = original(task, context)
                if task == title:
                    result['criteria'][0]['command']['arguments']['path'] = '/Game'
                return result
            retry.prepare_task = prepare
            resumed = resume_prompt(TaskAgent(world, retry, permissions='auto'), partial['task_id'])
            self.assertTrue(resumed['success'], resumed.get('error'))
            self.assertTrue(all(i['status'] == 'verified' for i in resumed['prompt_plan']['items']))
            self.assertEqual([c['arguments']['path'] for d in world.documents if not d.get('dry_run')
                              for c in d['commands'] if c['action'] == 'content.create_folder'],
                             ['/Game/Independent', '/Game/Dependent'])

    def test_declined_write_never_unblocks_or_executes_later_tasks(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            planner.plan_tasks = lambda *_: [dict(title='Build independent deliverable', access='write', depends_on=[]),
                                             dict(title='Build dependent deliverable', access='write', depends_on=[])]
            world, agent = self.make_agent(Path(directory), planner)
            agent.permissions = "review"
            agent.approve = lambda proposal: False
            result = run_prompt(agent, "Complete three deliverables")
            self.assertFalse(result["success"])
            self.assertNotIn("/Game/Independent", world.folders)
            self.assertNotIn("/Game/Dependent", world.folders)
            self.assertEqual(result['phase'], 'approval_denied')
            self.assertEqual(len([d for d in world.documents if not d.get('dry_run') and any(
                c["action"] == "content.create_folder" for c in d["commands"])]), 0)

    def test_lost_write_reply_never_runs_another_stage_or_retries(self):
        class LostReply(World):
            def submit(self, document, **kwargs):
                result = super().submit(document, **kwargs)
                if not document.get('dry_run') and any(
                        c['action'] == 'content.create_folder' for c in document['commands']):
                    raise OSError('disconnected after write')
                return result
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            planner.plan_tasks = lambda *_: [dict(title='Build independent deliverable', access='write', depends_on=[]),
                                             dict(title='Build dependent deliverable', access='write', depends_on=[])]
            world = LostReply(Path(directory))
            result = run_prompt(TaskAgent(world, planner, permissions='auto'), 'Create two folders')
            self.assertEqual(result['continuation'], 'requires_execution_reconciliation')
            self.assertEqual(world.folders, {'/Game', '/Game/Independent'})
            self.assertEqual(sum(not d.get('dry_run') and c['action'] == 'content.create_folder'
                                 for d in world.documents for c in d['commands']), 1)

    def test_draft_review_removes_incidental_method_before_criteria_are_fixed(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            title = 'Build independent deliverable'
            planner.plan_tasks = lambda *_: [dict(title=title, access='write')]
            prepare = planner.prepare_task
            def draft(task, context):
                value = prepare(task, context)
                if not context['session_state'].get('strategy'):
                    incidental = copy.deepcopy(value['criteria'][0])
                    incidental['id'] = 'template'
                    incidental['description'] = 'A specific template must exist'
                    incidental['command']['arguments']['path'] = '/Game/UnusedTemplate'
                    value['criteria'].append(incidental)
                return value
            planner.prepare_task = draft
            planner.review_strategy = lambda *_: dict(decision='revise', reason='No template requested',
                                                        approach='Observe the requested folder directly')
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, title)
            self.assertTrue(result['success'], result.get('error'))
            self.assertEqual([c['id'] for c in result['criteria']], ['exists'])
            self.assertTrue(any(e['kind'] == 'draft_revised' for e in agent.events))
            self.assertNotIn('/Game/UnusedTemplate', world.folders)

    def test_resume_partial_preserves_verified_work_and_does_not_repeat_it(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner()
            world, agent = self.make_agent(Path(directory), planner)
            partial = run_prompt(agent, "Complete three deliverables")
            writes_before = [c["arguments"]["path"] for d in world.documents if not d.get("dry_run")
                             for c in d["commands"] if c["action"] == "content.create_folder"]
            resumed = resume_prompt(agent, partial["task_id"])
            writes_after = [c["arguments"]["path"] for d in world.documents if not d.get("dry_run")
                            for c in d["commands"] if c["action"] == "content.create_folder"]
            self.assertFalse(resumed["success"])
            self.assertEqual(resumed["phase"], "partial")
            self.assertEqual(writes_after, writes_before)
            statuses = {i["title"]: i["status"] for i in resumed["prompt_plan"]["items"]}
            self.assertEqual(statuses["Build independent deliverable"], "verified")
            self.assertEqual(statuses["Inspect unavailable capability"], "blocked")

    def test_successful_sequential_plan_does_not_repeat_mutations(self):
        with tempfile.TemporaryDirectory() as directory:
            planner = GoalPlanner(first_blocked=False)
            planner.plan_tasks = lambda task, context: [
                {"title": "Build independent deliverable", "access": "write", "depends_on": []},
                {"title": "Build dependent deliverable", "access": "write", "depends_on": ["s1"]},
            ]
            world, agent = self.make_agent(Path(directory), planner)
            result = run_prompt(agent, "Complete two deliverables")
            self.assertTrue(result["success"], result.get("error"))
            writes = [c["arguments"]["path"] for d in world.documents if not d.get("dry_run")
                      for c in d["commands"] if c["action"] == "content.create_folder"]
            self.assertCountEqual(writes, ["/Game/Independent", "/Game/Dependent"])
            self.assertEqual(len(writes), len(set(writes)))

if __name__ == "__main__":
    unittest.main()
