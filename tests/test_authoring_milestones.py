import copy
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.planning import work_plan
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.planning.decision_review import observed_matches
from unreal_harness.unreal.planner import PlanningFailure
from unreal_harness.recovery.progress_guard import ProgressGuard
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent
from test_task_agent import CREATE, CRITERIA, FINISH, RESEARCH, Planner, World, act, command


def lookups(count):
    return [act('content.list', {'path': '/Game/Lookup' + str(i)}) for i in range(count)]


class MilestoneTests(unittest.TestCase):
    def test_write_keeps_cursor_but_new_contradictory_evidence_resets_it(self):
        cursor = set()
        world = World()
        world.folders.add('/Game/Target')
        read = dict(commands=[CRITERIA[0]['command']])
        history = [dict(document=read, result=world.submit(read))]
        self.assertEqual(observed_matches(CRITERIA, history, working_matches=cursor), ['folder'])
        history.append(dict(document=CREATE))
        self.assertEqual(observed_matches(CRITERIA, history, working_matches=cursor), [])
        self.assertEqual(cursor, {'folder'})
        world.folders.clear()
        history.append(dict(document=read, result=world.submit(read)))
        self.assertEqual(observed_matches(CRITERIA, history, working_matches=cursor), [])
        self.assertFalse(cursor)

    def test_focus_schema_failure_preserves_cause_without_nested_recovery(self):
        class Invalid(Planner):
            def next_step(self, task, context):
                if context.get('authoring_focus'):
                    raise PlanningFailure('invalid focused step')
                return super().next_step(task, context)

            def recover_step(self, *args, **kwargs):
                raise AssertionError('unexpected recovery')

        report = TaskAgent(World(), Invalid([RESEARCH, *lookups(6)])).run('Create folder')
        self.assertEqual(report['phase'], 'schema_validation')
        self.assertIn('invalid focused step', report['error'])

    def test_grouping_trace_prefix_regression_and_full_check(self):
        steps = [dict(kind=k) for k in ('capture_property', 'wait', 'assert_property_delta', 'assert_state')]
        criteria = [dict(id='play', command=command(work_plan.PLAY, dict(steps=steps))),
                    dict(id='asset', command=command('asset.inspect', dict(asset='/Game/B.B'))),
                    dict(id='other', command=command('asset.inspect', dict(asset='/Game/C'))),
                    dict(id='bp', command=command('blueprint.inspect', dict(blueprint='/Game/B')))]
        original = copy.deepcopy(criteria)
        plan = work_plan.publish(criteria, [], reason='test')
        self.assertEqual([i['checks'] for i in plan['items']], [['asset', 'bp'], ['other'], ['play']])
        matches = ['asset', 'bp', 'other']
        self.assertEqual(work_plan.objective(plan, criteria, matches)['steps'], steps[:3])
        trace = [dict(step, index=i, passed=i < 3) for i, step in enumerate(steps)]
        reply = dict(commands=[dict(id='step', action=work_plan.PLAY, success=False, data=dict(steps=trace))])
        confirmed = work_plan.record_play(plan, criteria, [reply], 42)
        self.assertEqual(confirmed, [('play', 2)])
        self.assertEqual(work_plan.objective(plan, criteria, matches)['first_step'], 4)
        guard = ProgressGuard()
        self.assertTrue(guard.confirm_segments(confirmed))
        self.assertFalse(ProgressGuard.from_state(guard.export_state()).confirm_segments(confirmed))
        trace[1]['index'] = 3
        self.assertEqual(work_plan.record_play(plan, criteria, [reply], 43), [])
        self.assertEqual(work_plan.objective(plan, criteria, matches)['first_step'], 1)
        self.assertFalse(any(i['status'] == 'verified' for i in plan['items']))
        self.assertEqual(criteria, original)
        self.assertFalse(work_plan.refresh_default(plan, []))
        del plan['play_segments']
        self.assertTrue(work_plan.refresh_default(plan, []))
        manual = work_plan.publish(criteria, [], reason='manual', milestones=plan['items'])
        self.assertFalse(work_plan.refresh_default(manual, ['asset.save']))
        self.assertIsNone(work_plan.objective(manual, criteria, []))

    def test_changing_queries_trigger_focus_and_edit_releases_it(self):
        planner = Planner([RESEARCH, *lookups(6), CREATE, FINISH])
        report = TaskAgent(World(), planner).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual(planner.contexts[7]['authoring_focus']['steps_without_progress'], 6)
        self.assertNotIn('authoring_focus', planner.contexts[8])

    def test_stalled_reads_stop_and_resume_starts_a_fresh_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            world = World(Path(tmp))
            report = TaskAgent(world, Planner([RESEARCH, *lookups(10)])).run('Create folder')
            self.assertEqual(report['phase'], 'stagnation', report.get('error'))
            self.assertNotIn('/Game/Target', world.folders)
            self.assertFalse(any(c['arguments'].get('path') == '/Game/Lookup7'
                                 for doc in world.documents for c in doc['commands']))
            planner = Planner([RESEARCH, CREATE, FINISH])
            resumed = TaskAgent(world, planner).resume(report['task_id'])
            self.assertTrue(resumed['success'], resumed.get('error'))
            self.assertNotIn('authoring_focus', planner.contexts[1])

    def test_focus_prioritizes_inspected_workflow_and_disallows_more_reads(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'catalog_size': 6, 'probe_schema': False})
        context = dict(phase='action', read_only=False, history=[], steps_remaining=8,
                       action_catalog=describe_contract(), criteria=[],
                       authoring_focus=dict(allow_targeted_read=False, recent_actions=['blueprint.graph.inspect']))
        with patch.object(planner, '_select_actions', return_value={'asset.save', 'blueprint.compile'}), \
                patch.object(planner, '_structured', return_value=FINISH) as call:
            planner.next_step('Implement sensor behavior', context)
        _, payload, schema, validate = call.call_args.args
        self.assertTrue({'blueprint.graph.add_node', 'blueprint.graph.connect', 'blueprint.graph.inspect'}
                        <= set(payload['known_contracts']))
        self.assertEqual({v['properties']['status']['const'] for v in schema['oneOf']},
                         {'act', 'finish', 'unsupported', 'clarify'})
        with self.assertRaises(ValueError):
            validate(act('blueprint.graph.inspect', dict(blueprint='/Game/B')))
