import copy
import unittest
from unittest.mock import patch

from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.planning.requirement_registry import extract_requirements


class PlanRepairTests(unittest.TestCase):
    def setUp(self):
        self.planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        self.task = 'Inspect the existing sensor and enable it when found.'
        self.requirements = extract_requirements(self.task)
        self.context = dict(requirements=self.requirements, read_only=False, single_outcome=True)
        self.initial = dict(tasks=[dict(title='Inspect sensor', access='read', covers=['req_1'],
                                       verification='inspect')])
        self.repaired = dict(tasks=[dict(title=self.task, access='write', covers=['req_1'],
                                        verification='inspect')])
        self.missing = dict(requirements=[dict(id='req_1', covered=False, reason='Missing enable after inspection')])
        self.covered = dict(requirements=[dict(id='req_1', covered=True, reason='Includes enable')])

    def execute(self, replies):
        calls = []

        def structured(instruction, payload, schema, validator):
            calls.append(copy.deepcopy(payload))
            answer = copy.deepcopy(next(replies))
            validator(answer)
            return answer

        with patch.object(self.planner, '_structured', side_effect=structured):
            result = self.planner.plan_tasks(self.task, self.context)
        return result, calls

    def test_missing_semantic_requirement_is_repaired_and_reviewed_again(self):
        before = copy.deepcopy(self.context)
        result, calls = self.execute(iter([self.initial, self.missing, self.repaired, self.covered]))
        self.assertEqual(result, self.repaired['tasks'])
        self.assertEqual([c['stage'] for c in calls],
                         ['task_plan', 'plan_coverage', 'task_plan_repair', 'plan_coverage'])
        self.assertEqual(calls[2]['coverage_findings'], self.missing['requirements'])
        self.assertTrue(all(c['requirements'] == self.requirements for c in calls))
        self.assertEqual(before, self.context)

    def test_repairs_stop_after_two_attempts_without_dropping_requirement(self):
        replies = [self.initial, self.missing, self.repaired, self.missing, self.repaired, self.missing]
        with self.assertRaisesRegex(ValueError, 'after bounded repair.*req_1'):
            self.execute(iter(replies))

    def test_repair_cannot_remove_requirement_bindings(self):
        invalid = copy.deepcopy(self.repaired)
        invalid['tasks'][0]['covers'] = []
        with self.assertRaises(ValueError):
            self.execute(iter([self.initial, self.missing, invalid]))

    def test_repair_cannot_escalate_read_only_access(self):
        self.context['read_only'] = True
        with self.assertRaises(ValueError):
            self.execute(iter([self.initial, self.missing, self.repaired]))

    def test_covered_plan_does_not_make_a_repair_request(self):
        result, calls = self.execute(iter([self.initial, self.covered]))
        self.assertEqual(result, self.initial['tasks'])
        self.assertEqual(len(calls), 2)
