import unittest
from unittest.mock import Mock, patch

from unreal_harness.planning import work_plan
from unreal_harness.unreal.contracts.action_contract import validate_arguments
from unreal_harness.unreal.contracts.identity import command_key, completed_mutations
from unreal_harness.verification.requirements import pending_blueprint_compiles
from unreal_harness.session.agent import TaskAgent
from test_task_agent import Planner, World, RESEARCH, FINISH, act, command


BP = '/Game/Examples/BP_Test'
COMPILE = command('blueprint.compile', {'blueprint': BP, 'save': True})
ADD = command('blueprint.graph.add_node', {'blueprint': BP + '.BP_Test', 'node_id': 'example',
                                         'node': {'kind': 'branch'}})
CHECK = {'id': 'compiled', 'description': 'Blueprint compiled', 'operator': 'equals',
         'command': command('blueprint.inspect', {'blueprint': BP}, 'check'),
         'path': 'compile_status', 'value': 'BS_UP_TO_DATE'}


def append(events, cmd, *, dry=False, **outcome):
    run = str(len(events))
    events.extend([{'kind': 'unreal_request', 'document': {'run_id': run, 'dry_run': dry, 'commands': [cmd]}},
                   {'kind': 'unreal_response', 'request_id': run, 'result': {
                       'commands': [{'id': cmd['id'], 'success': True, **outcome}]}}])


class RevisionTests(unittest.TestCase):
    def test_only_new_write_on_same_blueprint_releases_compile(self):
        events = []
        append(events, COMPILE)
        append(events, CHECK['command'])
        append(events, ADD, dry=True)
        append(events, ADD, skipped=True)
        append(events, ADD, success=False)
        append(events, command('blueprint.edit', {'blueprint': '/Game/Other'}))
        alias = command('blueprint.compile', {'blueprint': BP + '.BP_Test', 'save': True})
        self.assertIn(command_key(alias), completed_mutations(events))
        append(events, ADD)
        self.assertNotIn(command_key(COMPILE), completed_mutations(events))
        append(events, alias)
        self.assertIn(command_key(COMPILE), completed_mutations(events))
        self.assertIn(command_key(ADD), completed_mutations(events))

    def test_partial_or_unresolved_compile_cannot_be_replayed(self):
        events = []
        append(events, COMPILE, success=False, changed_objects=[BP])
        append(events, ADD)
        self.assertIn(command_key(COMPILE), completed_mutations(events))
        self.assertIn(command_key(COMPILE), completed_mutations(events[:1] + events[2:]))

    def test_asset_save_is_bound_to_package(self):
        events = []
        save = command('asset.save', {'assets': [BP]})
        append(events, save)
        append(events, command('blueprint.edit', {'blueprint': '/Game/Other'}))
        self.assertIn(command_key(save), completed_mutations(events))
        append(events, ADD)
        self.assertNotIn(command_key(save), completed_mutations(events))

    def test_resume_finalization_respects_negation_and_review_scope(self):
        agent = TaskAgent(World(), Planner([]))
        agent.active_plan = work_plan.publish([CHECK], {'blueprint.compile'}, reason='initial')
        agent.history = [{'phase': 'action', 'document': {'commands': [ADD]},
                          'result': {'commands': [{'id': ADD['id'], 'success': True}]}}]
        agent.attempt_start = 1
        agent.command_count = 0
        agent.resuming, agent.read_only, agent.mode = True, False, 'auto'
        agent.events = []
        append(agent.events, COMPILE)
        append(agent.events, ADD)
        agent._submit = Mock(return_value={'success': True})
        agent._persist = Mock()
        def finish(task):
            agent._finalize_blueprints(task, {'blueprint.compile'}, [CHECK], None)
        finish('compile and save')
        agent.mode = 'review'
        finish('compile but do not save')
        agent._submit.assert_not_called()
        finish('compile and save')
        self.assertEqual([call.args[1] for call in agent._submit.call_args_list], ['preflight', 'action'])
        self.assertEqual(agent._submit.call_args.args[0]['commands'][0]['arguments'], COMPILE['arguments'])

    def test_dirty_acknowledgement_is_scoped_and_opt_in(self):
        agent = TaskAgent(World(), Planner([]), acknowledge_dirty=Mock(return_value=True))
        agent._acknowledged = set()
        agent._baseline = {'complete': True, 'dirty_packages': [BP, '/Game/Other']}
        agent.changed = {BP + '.BP_Test'}
        agent.resuming, agent.run_authority, agent.mode = True, None, 'auto'
        agent._event = Mock()
        doc = {'commands': [COMPILE]}
        self.assertIs(agent._review_resume_targets(doc), agent._baseline)
        agent.mode = 'review'
        self.assertIs(agent._review_resume_targets(dict(doc, dry_run=True)), agent._baseline)
        agent.acknowledge_dirty.assert_not_called()
        self.assertEqual(agent._review_resume_targets(doc)['dirty_packages'], ['/Game/Other'])
        agent.acknowledge_dirty.assert_called_once_with(BP)
        self.assertEqual(len(agent._baseline['dirty_packages']), 2)

    def test_finalization_targets_only_requested_revisions(self):
        history = [{'phase': 'action', 'document': {'commands': [ADD]},
                    'result': {'commands': [{'id': ADD['id'], 'success': True}]}}]
        self.assertEqual(pending_blueprint_compiles([CHECK], history), [BP])
        self.assertEqual(pending_blueprint_compiles([], history), [])
        history.append({'phase': 'action', 'document': {'commands': [COMPILE]},
                        'result': {'commands': [{'id': COMPILE['id'], 'success': True}]}})
        self.assertEqual(pending_blueprint_compiles([CHECK], history), [])

    def test_finish_uses_preflight_and_review_before_compile(self):
        class Editor(World):
            def submit(self, doc, **kw):
                if doc['commands'][0]['action'] in {'system.capabilities', 'content.list'}:
                    result = super().submit(doc, **kw)
                    if doc['commands'][0]['action'] == 'system.capabilities':
                        result['commands'][0]['data'].update(graph_bridge_available=True, actions=[
                            'content.list', 'blueprint.graph.add_node', 'blueprint.compile',
                            'blueprint.inspect', 'asset.inspect'])
                    return result
                self.documents.append(doc)
                c = doc['commands'][0]
                if doc.get('dry_run'):
                    return {'success': True, 'commands': []}
                data = {'blueprint.compile': {'saved': True, 'blueprint': BP},
                        'asset.inspect': {'exists_on_disk': True},
                        'blueprint.inspect': {'compile_status': 'BS_UP_TO_DATE'}}.get(c['action'], {})
                return {'success': True, 'commands': [{'id': c['id'], 'action': c['action'],
                        'success': True, 'data': data}], 'changed_objects': [BP] if c['action'] in
                        ('blueprint.graph.add_node', 'blueprint.compile') else []}
        world = Editor()
        planner = Planner([RESEARCH, act(ADD['action'], ADD['arguments']), FINISH], [CHECK])
        approvals = []
        agent = TaskAgent(world, planner, permissions='review', approve=lambda p: approvals.append(p) or True)
        with patch('unreal_harness.verification.reopen.verify_saved_state', return_value={
                'success': True, 'checks': [], 'result': {'commands': []}}):
            report = agent.run('Edit the Blueprint, compile and save')
        self.assertTrue(report['success'], report.get('error'))
        self.assertEqual([p['commands'][0]['action'] for p in approvals], [ADD['action'], 'blueprint.compile'])
        self.assertEqual([d.get('dry_run') for d in world.documents
                          if d['commands'][0]['action'] == 'blueprint.compile'], [True, False])

    def test_event_inputs_and_custom_milestones(self):
        args = {'blueprint': BP, 'node': 'event', 'parameter_name': 'Amount', 'parameter_type': 'float'}
        validate_arguments('blueprint.graph.add_event_input', args)
        with self.assertRaises(ValueError):
            validate_arguments('blueprint.graph.add_event_input', dict(args, parameter_type='arbitrary'))
        plan = work_plan.publish([CHECK], {'blueprint.compile'}, reason='initial')
        updated = {'blueprint.compile', 'blueprint.graph.add_event_input'}
        self.assertTrue(work_plan.refresh_default(plan, updated))
        custom = work_plan.publish([CHECK], updated, reason='explicit', milestones=plan['items'])
        self.assertFalse(work_plan.refresh_default(custom, updated))
