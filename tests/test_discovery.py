import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.tools.discovery import DiscoveryBudget
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent
from unreal_harness.session.store import load_task
from test_task_agent import Planner, World, RESEARCH, CREATE, FINISH, CRITERIA


def lookup(name):
    return {'status': 'help', 'help_query': name, 'reason': 'contract', 'commands': []}


class DiscoveryTests(unittest.TestCase):
    def test_only_distinct_checks_and_new_project_evidence_extend_allowance(self):
        tracker = DiscoveryBudget(4, 3)
        criteria = [{'command': {'action': 'level.inspect', 'arguments': {'query': str(i)}}}
                    for i in range(10)]
        for i in range(7):
            self.assertTrue(tracker.charge(criteria))
            tracker.observe({'success': True, 'commands': [
                {'action': 'level.inspect', 'success': True, 'data': {'actors': [i]}}]})
        self.assertEqual(tracker.view(criteria)['limit'], 7)
        self.assertFalse(tracker.charge(criteria))
        self.assertEqual(tracker.view(CRITERIA * 10)['limit'], 4)

    def test_repackaging_old_facts_does_not_break_streak(self):
        tracker = DiscoveryBudget(8, 6)
        item = {'action': 'content.list', 'success': True, 'data': {'assets': []}}
        tracker.observe({'success': True, 'commands': [item]})
        for i in range(3):
            tracker.charge([])
            tracker.observe({'success': True, 'commands': [dict(item, id=str(i)), item]})
        self.assertTrue(tracker.view([])['focus'])
        tracker.observe({'success': False, 'commands': [dict(item, data={'assets': ['A']})]})
        self.assertTrue(tracker.view([])['focus'])
        tracker.observe({'success': True, 'commands': [dict(item, data={'assets': ['A']})]})
        self.assertFalse(tracker.view([])['focus'])

    def test_lookup_streak_changes_strategy_and_keeps_real_action_budget(self):
        planner = Planner([RESEARCH, lookup('workflow'), lookup('errors'), lookup('memory'), CREATE, FINISH])
        agent = TaskAgent(World(), planner, max_steps=4)
        result = agent.run('create folder')
        self.assertTrue(result['success'], result)
        self.assertTrue(planner.contexts[-2]['discovery']['focus'])
        self.assertFalse(planner.contexts[-1]['discovery']['focus'])
        self.assertEqual(result['discovery_steps'], 3)

    def test_focused_wire_schema_supplies_direct_action_even_if_router_misses_it(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile={'probe_schema': False})
        context = dict(phase='action', action_catalog=describe_contract(), criteria=[], history=[],
                       steps_remaining=4, read_only=False, memory={'summary': 'x'},
                       discovery={'focus': True, 'used': 4, 'limit': 8})
        with patch.object(planner, '_select_actions', return_value={'backend.operation', 'asset.duplicate'}), \
                patch.object(planner, '_structured', return_value=FINISH) as call:
            planner.next_step('Создай замкнутую гоночную трассу с ограждениями', context)
        _, payload, schema, _ = call.call_args.args
        statuses = {v['properties']['status']['const'] for v in schema['oneOf']}
        self.assertFalse({'help', 'recall'} & statuses)
        self.assertIn('act', statuses)
        self.assertIn('level.create_primitive', payload['direct_actions'])
        self.assertIn('level.create_primitive', planner._resolved_capability_scope['actions'])

    def test_studied_contract_survives_new_stage_without_reusing_scene_data(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / 'Test.uproject').write_text('{}')
            world = World(root)
            result = TaskAgent(world, Planner([lookup('content.list'), RESEARCH, CREATE, FINISH])).run('create folder')
            self.assertTrue(result['success'], result)
            stored = load_task(root, result['task_id'])['tool_memory']['contracts']
            self.assertEqual([c['name'] for c in stored], ['content.list'])
            planner = Planner([RESEARCH, FINISH])
            second = TaskAgent(world, planner).run('inspect folder', session=result['task_id'])
            self.assertTrue(second['success'], second)
            self.assertIn('content.list', planner.contexts[0]['known_help'])
            self.assertEqual(planner.contexts[0]['history'], [])
