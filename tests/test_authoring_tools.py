import copy
import unittest

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.blueprint.tools import tool_requirements


def criterion(ident, action, target):
    return dict(id=ident, command=dict(action=action, arguments=dict(blueprint=target)))


def observation(action, target, success=True):
    return dict(phase='action', document=dict(commands=[dict(id='c', action=action,
                arguments=dict(blueprint=target))]),
                result=dict(commands=[dict(id='c', action=action, success=success, data={})]))


class AuthoringToolsTests(unittest.TestCase):
    def setUp(self):
        self.catalog = describe_contract()
        self.criteria = [criterion('asset', 'blueprint.inspect', '/Game/BP_Sensor'),
                         criterion('behavior', 'gameplay.verify_startup', '/Game/BP_Sensor')]

    def test_graph_tools_survive_later_state_widget_and_world_inspection(self):
        history = [observation(a, '/Game/BP_Sensor') for a in
                   ('blueprint.graph.inspect', 'blueprint.state.inspect',
                    'blueprint.widget.inspect', 'gameplay.inspect_level')]
        original = copy.deepcopy(history)
        required = tool_requirements(self.catalog, self.criteria,
                                    dict(checks=['behavior'], intent='implement_behavior'), history)['required']
        self.assertEqual(required[:3], ['blueprint.graph.add_node', 'blueprint.graph.connect',
                                        'blueprint.graph.set_pin_value'])
        self.assertIn('blueprint.state.configure', required)
        self.assertIn('blueprint.widget.edit', required)
        self.assertIn('graph.search_functions', required)
        self.assertEqual(history, original)

    def test_target_change_releases_old_workflow_but_behavior_retains_it(self):
        initial = tool_requirements(self.catalog, self.criteria, dict(checks=['asset']),
                                   [observation('blueprint.graph.inspect', '/Game/BP_Sensor')])
        behavior = tool_requirements(self.catalog, self.criteria, dict(checks=['behavior']), previous=initial)
        self.assertIn('blueprint.graph.connect', behavior['required'])
        unrelated = tool_requirements(self.catalog, [criterion('other', 'asset.inspect', '/Game/Other')],
                                      dict(checks=['other']), previous=initial)
        self.assertNotIn('blueprint.graph.connect', unrelated['required'])

    def test_runtime_permissions_and_manual_plan_bound_pins(self):
        history = [observation('blueprint.graph.inspect', '/Game/BP_Sensor')]
        full = tool_requirements(self.catalog, self.criteria, history=history)
        reduced = [m for m in self.catalog if m['name'] != 'blueprint.graph.connect']
        current = tool_requirements(reduced, self.criteria, history=history, previous=full)
        self.assertNotIn('blueprint.graph.connect', current['required'])
        plan = dict(items=[dict(status='active', writes=['blueprint.compile'])])
        current = tool_requirements(self.catalog, self.criteria, history=history, previous=full, plan=plan)
        writes = {m['name'] for m in self.catalog if m['mutates']}
        self.assertLessEqual(set(current['required']) & writes, {'blueprint.compile'})
        current = tool_requirements(self.catalog, self.criteria, history=history, previous=full, read_only=True)
        self.assertFalse(set(current['required']) & writes)

    def test_failed_dry_run_and_other_targets_cannot_pin_graph(self):
        rows = [observation('blueprint.graph.inspect', '/Game/Other'),
                observation('blueprint.graph.inspect', '/Game/BP_Sensor', False)]
        dry = observation('blueprint.graph.inspect', '/Game/BP_Sensor')
        dry['document']['dry_run'] = True
        rows.append(dry)
        current = tool_requirements(self.catalog, self.criteria, history=rows)
        self.assertNotIn('blueprint.graph.connect', current['required'])

    def test_successful_write_keeps_wiring_companion(self):
        current = tool_requirements(self.catalog, self.criteria,
                                   history=[observation('blueprint.graph.add_node', '/Game/BP_Sensor')])
        self.assertIn('blueprint.graph.connect', current['required'])


if __name__ == '__main__':
    unittest.main()
