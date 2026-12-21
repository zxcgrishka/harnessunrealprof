import unittest

from test_task_agent import Planner, World, RESEARCH, CREATE, FINISH, act, command
from unreal_harness.unreal.contracts.action_contract import describe_contract
from unreal_harness.planning.decision_review import missing_authoring_contracts, review_evidence
from unreal_harness.session.agent import TaskAgent


STOP = dict(status='unsupported', reason='No usable authoring action', commands=[])
READ = act('content.list', {'path': '/Game/Target'})


class DecisionReviewTests(unittest.TestCase):
    def test_stop_with_matching_editor_read_still_reviews_missing_operations_once(self):
        class LimitedWindow(Planner):
            def next_step(self, task, context):
                self.last_step_contracts = {'content.list'}
                return super().next_step(task, context)

        world = World()
        world.folders.add('/Game/Target')
        planner = LimitedWindow([RESEARCH, READ, STOP, STOP])
        report = TaskAgent(world, planner).run('Create folder')
        self.assertEqual(report['phase'], 'unsupported')
        self.assertEqual(len(planner.contexts), 4)
        self.assertEqual(planner.contexts[-1]['decision_feedback']['missing_contracts'], ['content.create_folder'])
        self.assertFalse(report['changed_objects'])

    def test_missing_authoring_window_respects_current_milestone_and_live_tools(self):
        query = command('blueprint.graph.inspect', {'blueprint': '/Game/BP_Sensor'})
        history = [dict(phase='action', document=dict(commands=[query]), result=dict(success=True, commands=[
            dict(id='step', data=dict(nodes=[], connections=[]), success=True)]))]
        catalog = describe_contract(['blueprint.graph.inspect', 'blueprint.graph.connect', 'blueprint.graph.add_node'])
        plan = dict(items=[dict(status='active', writes=['blueprint.graph.connect', 'blueprint.graph.remove_node'])])
        shown = {'blueprint.graph.inspect'}
        self.assertEqual(missing_authoring_contracts(history, catalog, plan, shown), ['blueprint.graph.connect'])
        self.assertEqual(missing_authoring_contracts(history, catalog, plan, shown | {'blueprint.graph.connect'}), [])
        plan['items'][0]['status'] = 'verified'
        self.assertEqual(missing_authoring_contracts(history, catalog, plan, shown), [])

    def test_actionable_stop_gets_one_review_then_normal_verification(self):
        planner = Planner([RESEARCH, READ, STOP, CREATE, FINISH])
        report = TaskAgent(World(), planner).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        feedback = planner.contexts[3]['decision_feedback']
        self.assertEqual(feedback['unmet_in_observations'][0]['criterion'], 'folder')
        self.assertIn('content.create_folder', feedback['related_actions'])
        self.assertNotIn('decision_feedback', planner.contexts[4])

    def test_stop_review_is_bounded_and_cannot_mark_success(self):
        planner = Planner([RESEARCH, READ, STOP, STOP])
        report = TaskAgent(World(), planner).run('Create folder')
        self.assertFalse(report['success'])
        self.assertEqual(report['phase'], 'unsupported')
        self.assertEqual(report['outcome'], 'unconfirmed')
        self.assertEqual(len(planner.contexts), 4)

    def test_duplicate_listing_is_redirected_without_extra_execution(self):
        world = World()
        planner = Planner([RESEARCH, READ, READ, READ, CREATE, FINISH])
        report = TaskAgent(world, planner).run('Create folder')
        self.assertTrue(report['success'], report.get('error'))
        feedback = planner.contexts[4]['decision_feedback']
        self.assertTrue(feedback['repeated_read']['confirmed_repeat'])
        reads = [c for doc in world.documents if not doc.get('dry_run') for c in doc['commands']
                 if c['action'] == 'content.list' and c['arguments'].get('path') == '/Game/Target']
        self.assertEqual(len(reads), 3)  # two observations plus fresh host verification

    def test_graph_diagnostics_distinguish_unwired_pin_and_missing_node(self):
        query = command('blueprint.graph.inspect', {'blueprint': '/Game/BP_Sensor'})
        graph = dict(nodes=[dict(guid='A', title='ReadSensor')], connections=[],
                     pins=[dict(node_guid='A', direction='output', name='Signal')])
        history = [dict(document=dict(commands=[query]), result=dict(success=True, commands=[
            dict(id='step', data=graph, success=True)]))]
        check = dict(id='signal', description='Forward signal', command=dict(query, id='probe'),
                     path='connections', operator='contains',
                     value={'from': {'title': 'ReadSensor', 'pin': 'Signal'}, 'to': {'title': 'SetLight'}})
        catalog = describe_contract(['blueprint.graph.connect', 'blueprint.graph.inspect'])
        facts = review_evidence([check], history, catalog)
        ends = facts['unmet_in_observations'][0]['endpoints']
        self.assertEqual(ends['from']['matches'], [dict(guid='A', pins=['Signal'])])
        self.assertEqual(ends['to']['count'], 0)
        self.assertEqual(facts['related_actions'], ['blueprint.graph.connect'])
        other = dict(query, arguments={'blueprint': '/Game/BP_Other'})
        self.assertIsNone(review_evidence([dict(check, command=other)], history, catalog))
        history.append(dict(document=dict(commands=[command('blueprint.compile')]), result=dict(success=False)))
        self.assertIsNone(review_evidence([check], history, catalog))
