import copy
import json
import unittest
from types import SimpleNamespace

from unreal_harness.memory.goal_memory import remember, projection, LIMIT
from unreal_harness.context.session import planning_context


class GoalMemoryTests(unittest.TestCase):
    def setUp(self):
        self.plan = dict(task='Build an interactive installation', items=[])
        self.item = dict(stage_id='s1', title='Install controls', status='blocked')

    def result(self, ident='one', success=False):
        command = dict(id='edit', action='content.create_folder', arguments=dict(path='/Game/Lab'))
        return dict(task_id=ident, phase='unsupported', success=success, error='Unavailable',
                    changed_objects=['/Game/Lab'], history=[dict(phase='action',
                    document=dict(commands=[command]), result=dict(commands=[dict(id='edit',
                    success=success, error='Not supported')]))])

    def test_memory_survives_checkpoint_and_retains_failed_strategy(self):
        remember(self.plan, self.item, self.result())
        restored = json.loads(json.dumps(self.plan))
        remember(restored, self.item, self.result('two'))
        context = projection(restored)
        failure = next(p for p in context['unresolved'] if p.get('action'))
        self.assertEqual(failure['repetitions'], 2)
        self.assertEqual(context['original_goal'], self.plan['task'])
        self.assertFalse(context['facts'])
        self.assertEqual(context['progress'][0]['changes'], ['/Game/Lab'])

    def test_successful_command_does_not_verify_outcome(self):
        remember(self.plan, self.item, self.result())
        remember(self.plan, self.item, self.result('two', True))
        context = projection(self.plan)
        self.assertFalse(context['facts'])
        self.assertFalse(any(p.get('action') for p in context['unresolved']))
        self.assertTrue(context['progress'][0]['stage_success'])
        self.assertTrue(context['unresolved'])  # Stage failure remains independently unresolved.

    def test_actual_checks_replace_old_evidence_without_mutating_report(self):
        report = self.result()
        report['latest_acceptance'] = [dict(id='control', actual=0, expected=5, success=False)]
        original = copy.deepcopy(report)
        remember(self.plan, self.item, report)
        remember(self.plan, self.item, report)
        self.assertEqual(len(self.plan['working_memory']['attempts']), 1)
        self.assertEqual(report, original)
        report.update(task_id='two', latest_acceptance=[dict(id='control', actual=6, expected=5, success=True)])
        remember(self.plan, self.item, report)
        context = projection(self.plan)
        self.assertEqual(len(context['facts']), 1)
        self.assertTrue(context['facts'][0]['verified'])
        context['facts'][0]['actual'] = 999
        self.assertEqual(projection(self.plan)['facts'][0]['actual'], 6)

    def test_bounded_memory_and_proposed_alternatives(self):
        for i in range(LIMIT + 10):
            result = self.result(str(i))
            result['history'].append(dict(phase='recovery', decision=dict(approach='Try another supported tool')))
            item = dict(self.item, stage_id=str(i))
            remember(self.plan, item, result)
        memory = self.plan['working_memory']
        for key in ('attempts', 'facts', 'problems', 'alternatives', 'progress'):
            self.assertLessEqual(len(memory[key]), LIMIT)
        self.assertEqual(projection(self.plan)['alternatives'][0]['status'], 'proposed')

    def test_planner_receives_blocked_stages_and_current_dependencies(self):
        remember(self.plan, self.item, self.result())
        self.plan['items'] = [dict(self.item, task_id='current'),
                              dict(stage_id='s2', title='Build presentation', status='active',
                                   task_id='current', depends_on=[], verification='inspect')]
        agent = SimpleNamespace(prompt_plan=self.plan, run_id='current', task='Build presentation',
                                read_only=False, max_commands=80, command_count=2, max_steps=20,
                                step_count=1, prior_evidence=None, history=[], criteria=[])
        context = planning_context(agent, dict(phase='action'))
        self.assertEqual(context['verification'], 'inspect')
        self.assertEqual(context['blocked_stages'][0]['stage_id'], 's1')
        self.assertEqual(context['working_memory']['original_goal'], self.plan['task'])
