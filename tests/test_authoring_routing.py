import json
import unittest
from unittest.mock import patch

from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.unreal.blueprint.tools import tool_requirements
from unreal_harness.planning.decision_review import review_stop
from unreal_harness.providers.profile import DEFAULTS, profile
from unreal_harness.unreal.planner import OpenAICompatiblePlanner
from unreal_harness.session.agent import TaskAgent
from test_authoring_tools import observation, criterion
from test_authoring_milestones import lookups
from test_guidance import help_step, response
from test_task_agent import Planner, World, RESEARCH, CREATE, FINISH


class NarrowPlanner(Planner):
    def next_step(self, task, context):
        self.last_step_contracts = {'content.list'}
        if not context.get('authoring_focus') or context.get('decision_feedback'):
            self.last_step_contracts.add('content.create_folder')
        return super().next_step(task, context)


class AuthoringRoutingTests(unittest.TestCase):
    def test_current_window_is_reviewed_even_when_earlier_steps_had_tool(self):
        stop = dict(status='unsupported', reason='No editing command in the current window', commands=[])
        for request in [stop, help_step('content.create_folder')]:
            with self.subTest(status=request['status']):
                planner = NarrowPlanner([RESEARCH, *lookups(6), request, CREATE, FINISH])
                world = World()
                report = TaskAgent(world, planner).run('Create folder')
                self.assertTrue(report['success'], report.get('error'))
                retry = planner.contexts[-2]
                self.assertEqual(retry['decision_feedback']['missing_contracts'], ['content.create_folder'])
                self.assertFalse(retry['authoring_focus']['allow_contract_request'])
                self.assertEqual(sum(not d.get('dry_run') and c['action'] == 'content.create_folder'
                                     for d in world.documents for c in d['commands']), 1)

    def test_repeated_stop_is_bounded_and_never_acts(self):
        stop = dict(status='unsupported', reason='Missing content.create_folder', commands=[])
        planner = NarrowPlanner([RESEARCH, *lookups(6), stop, stop])
        report = TaskAgent(World(), planner).run('Create folder')
        self.assertEqual(report['phase'], 'unsupported')
        self.assertFalse(report['changed_objects'])

    def test_compact_profile_size_and_legacy_settings_round_trip(self):
        previous = {k: v for k, v in DEFAULTS.items() if k != 'catalog_mode'}
        self.assertEqual(profile(previous)['catalog_mode'], 'auto')
        self.assertEqual(profile(dict(previous, catalog_size=8))['catalog_mode'], 'fixed')
        self.assertEqual(profile(profile(dict(catalog_size=6)))['catalog_mode'], 'fixed')

    def test_stop_review_respects_permissions_even_for_exact_contract(self):
        catalog = describe_contract(['blueprint.graph.connect', 'blueprint.graph.inspect'])
        plan = dict(items=[dict(status='active', writes=[])])
        reason = 'Missing blueprint.graph.connect and fake.action'
        self.assertFalse(review_stop(reason, [], [], catalog, plan, set()))
        plan['items'][0]['writes'].append('blueprint.graph.connect')
        self.assertEqual(review_stop(reason, [], [], catalog, plan, set())['missing_contracts'],
                         ['blueprint.graph.connect'])

    def test_behavior_window_after_unrelated_reads_and_focus(self):
        catalog = describe_contract()
        criteria = [criterion('sensor', 'blueprint.inspect', '/Game/BP_Sensor'),
                    criterion('panel', 'blueprint.widget.inspect', '/Game/WBP_Status'),
                    criterion('effect', 'gameplay.verify_startup', '/Game/Lab')]
        history = [observation('blueprint.graph.inspect', '/Game/BP_Sensor'),
                   observation('blueprint.widget.inspect', '/Game/WBP_Status'),
                   observation('gameplay.inspect_level', '/Game/Lab')]
        objective = dict(checks=['effect'], intent='implement_behavior')
        requirements = tool_requirements(catalog, criteria, objective, history)
        ctx = dict(phase='action', read_only=False, history=history, steps_remaining=4,
                   action_catalog=catalog, criteria=criteria, objective=objective, authoring_tools=requirements,
                   authoring_focus=dict(allow_targeted_read=True, allow_contract_request=True,
                                        recent_actions=['gameplay.inspect_level']))
        planner = OpenAICompatiblePlanner(model='fixture', profile=dict(context_budget=300000, probe_schema=False))
        with patch.object(planner, '_select_actions', return_value={'gameplay.set_mode'}), \
                patch.object(planner, '_request', return_value=response(FINISH)) as request:
            planner.next_step('Implement sensor and display status', ctx)
        data = json.loads(request.call_args.args[0]['messages'][1]['content'])
        visible = {meta['name'] for meta in data['catalog']}
        self.assertGreater(len(visible), 6)
        self.assertTrue({'blueprint.graph.connect', 'blueprint.graph.add_node', 'blueprint.widget.edit'}
                        <= visible)
        self.assertNotIn('gameplay.verify_startup', visible)
        self.assertEqual(planner.last_step_contracts, visible)

    def test_one_slot_switch_uses_real_schema_without_general_help(self):
        planner = OpenAICompatiblePlanner(model='fixture', profile=dict(catalog_size=1, probe_schema=False))
        ctx = dict(phase='action', read_only=False, history=[], steps_remaining=4,
                   action_catalog=describe_contract(['content.list', 'content.create_folder']), criteria=[],
                   authoring_focus=dict(allow_targeted_read=True, allow_contract_request=True))
        with patch.object(planner, '_select_actions', return_value={'content.create_folder'}), \
                patch.object(planner, '_structured', return_value=FINISH) as call:
            planner.next_step('Create folder', ctx)
            validate = call.call_args.args[3]
            name, = {'content.list', 'content.create_folder'} - planner.last_step_contracts
            validate(help_step(name))
            with self.assertRaises(ValueError):
                validate(help_step('workflow'))
            ctx.update(decision_feedback=dict(missing_contracts=[name]),
                       authoring_focus=dict(allow_targeted_read=False, allow_contract_request=False))
            planner.next_step('Create folder', ctx)
            self.assertEqual(planner.last_step_contracts, {name})
