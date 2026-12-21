import copy
import tempfile
import unittest
from pathlib import Path

from test_authoring_milestones import lookups
from test_recovery import AdaptivePlanner
from test_task_agent import CREATE, FINISH, RESEARCH, World, act
from unreal_harness.recovery.progress_guard import ProgressGuard
from unreal_harness.recovery.strategies import command_failure, diagnosed_repair
from unreal_harness.session.agent import TaskAgent


INSPECT = dict(strategy='inspect', reason='Check current state', commands=RESEARCH['commands'])
REVISED = act('content.create_folder', {'path': '/Game/Target', 'conflict_mode': 'reuse'})


class RejectPreflight(World):
    def submit(self, document, **kwargs):
        response = super().submit(document, **kwargs)
        if document.get('dry_run') and document['commands'] == CREATE['commands']:
            return dict(success=False, commands=[], errors=[dict(message='Existing target requires a conflict mode')])
        return response


class RepairTurnTests(unittest.TestCase):
    def test_last_focused_decision_can_repair_after_preflight_or_execution(self):
        for phase in ('preflight', 'execution'):
            with self.subTest(phase=phase):
                world = RejectPreflight() if phase == 'preflight' else World()
                world.fail_next = phase == 'execution'
                planner = AdaptivePlanner([RESEARCH, *lookups(7), CREATE, REVISED, FINISH], [INSPECT])
                agent = TaskAgent(world, planner)
                report = agent.run('Create folder')
                self.assertTrue(report['success'], report.get('error'))
                repair = planner.contexts[-2]
                self.assertEqual(repair['repair']['failure']['category'], phase)
                self.assertEqual(repair['repair']['actions'], ['content.create_folder'])
                self.assertEqual(repair['authoring_focus']['steps_without_progress'], 8)
                self.assertFalse(repair['authoring_focus']['allow_targeted_read'])
                self.assertFalse(repair['authoring_focus']['allow_contract_request'])
                self.assertNotIn('repair', planner.contexts[-1])
                self.assertNotIn('authoring_focus', planner.contexts[-1])
                self.assertEqual(sum(e['kind'] == 'repair_turn' for e in agent.events), 1)
                self.assertTrue(any(row['phase'] == 'acceptance' for row in agent.history))
                if phase == 'preflight':
                    self.assertIn('Existing target', planner.failures[0]['error'])
                    self.assertFalse(any(not d.get('dry_run') and d['commands'] == CREATE['commands']
                                         for d in world.documents))

    def test_repair_cannot_turn_into_more_research(self):
        world = World()
        world.fail_next = True
        planner = AdaptivePlanner([RESEARCH, *lookups(7), CREATE, RESEARCH], [INSPECT])
        agent = TaskAgent(world, planner)
        report = agent.run('Create folder')
        self.assertEqual(report['phase'], 'stagnation')
        self.assertEqual(agent.progress_guard.without_progress, 9)
        self.assertNotIn('/Game/Target', world.folders)
        self.assertEqual(sum(e['kind'] == 'authoring_redirect' for e in agent.events), 1)

    def test_resume_only_resets_the_current_streak(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = World(Path(tmp))
            world.folders.add('/Game/Target')
            probe = act('content.list', dict(path='/Game/Target'))
            first = TaskAgent(world, AdaptivePlanner([RESEARCH, probe, *lookups(9)], []))
            report = first.run('Create folder')
            self.assertEqual(report['phase'], 'stagnation')
            old = first.progress_guard.export_state()
            self.assertTrue(old['checks'])
            planner = AdaptivePlanner([RESEARCH, probe, FINISH], [])
            second = TaskAgent(world, planner)
            resumed = second.resume(report['task_id'])
            self.assertTrue(resumed['success'], resumed.get('error'))
            self.assertNotIn('authoring_focus', planner.contexts[1])
            self.assertEqual(second.progress_guard.export_state()['checks'], old['checks'])
            self.assertEqual(second.progress_guard.steps, old['steps'] + 2)
            self.assertEqual(second.progress_guard.without_progress, 2)

    def test_diagnosis_is_bound_to_real_reads_not_request_ids_or_text(self):
        failed = dict(success=False, commands=[dict(id='step', action='content.create_folder', success=False)])
        problem = command_failure('execution', failed)
        read = dict(phase='recovery_inspect', document=copy.deepcopy(RESEARCH), result=World().submit(RESEARCH))
        permit = diagnosed_repair(CREATE, failed, problem, read)
        guard = ProgressGuard()
        self.assertTrue(guard.claim_repair(permit['key']))
        restored = ProgressGuard.from_state(guard.export_state())
        restored.begin_attempt()
        read['document']['commands'][0]['id'] = read['result']['commands'][0]['id'] = 'another'
        problem['error'] = 'same failure in different words'
        self.assertFalse(restored.claim_repair(diagnosed_repair(CREATE, failed, problem, read)['key']))
        for invalid in [dict(dry_run=True), dict(success=False), dict(commands=[]), dict(changed_objects=['X'])]:
            bad = dict(read, result=dict(read['result'], **invalid))
            self.assertIsNone(diagnosed_repair(CREATE, failed, problem, bad))
        self.assertIsNone(diagnosed_repair(CREATE, failed, dict(problem, category='stagnation'), read))
