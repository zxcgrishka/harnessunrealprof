import unittest
from unittest.mock import patch

from test_blueprint_revisions import ADD, BP, CHECK, COMPILE
from test_task_agent import Planner, World, RESEARCH, act
from unreal_harness.verification.requirements import pending_blueprint_compiles, new_blueprint_save_checks
from unreal_harness.session.agent import TaskAgent


class RevisionEditor(World):
    dirty = False

    def submit(self, doc, **kwargs):
        cmd = doc['commands'][0]
        action = cmd['action']
        if action in {'system.capabilities', 'content.list'}:
            response = super().submit(doc, **kwargs)
            if action == 'system.capabilities':
                response['commands'][0]['data'].update(graph_bridge_available=True, actions=[
                    'content.list', ADD['action'], 'blueprint.compile', 'blueprint.inspect', 'asset.inspect'])
            return response
        self.documents.append(doc)
        if doc.get('dry_run'):
            return dict(success=True, commands=[])
        if action == ADD['action']:
            self.dirty = True
        elif action == 'blueprint.compile':
            self.dirty = False
        changed = [BP] if action in (ADD['action'], 'blueprint.compile') else []
        data = {'blueprint.compile': dict(saved=True, blueprint=BP),
                'asset.inspect': dict(exists_on_disk=True),
                'blueprint.inspect': dict(compile_status='BS_DIRTY' if self.dirty else 'BS_UP_TO_DATE')}
        return dict(success=True, changed_objects=changed, commands=[
            dict(id=cmd['id'], action=action, success=True, data=data.get(action, {}), changed_objects=changed)])


class FinalizationBudgetTests(unittest.TestCase):
    def test_forecast_deduplicates_packages_and_accounts_for_order(self):
        other = dict(ADD, arguments=dict(ADD['arguments'], blueprint=BP))
        self.assertEqual(pending_blueprint_compiles([CHECK], [], proposed=[ADD, other]), [BP])
        self.assertEqual(pending_blueprint_compiles([CHECK], [], proposed=[ADD, COMPILE]), [])
        self.assertEqual(pending_blueprint_compiles([CHECK], [], proposed=[COMPILE, ADD]), [BP])
        self.assertEqual(new_blueprint_save_checks([ADD, other], []), 1)
        self.assertEqual(new_blueprint_save_checks([ADD], [{'command': {
            'action': 'asset.inspect', 'arguments': {'asset': BP}}}]), 0)

    def test_budget_stop_compiles_committed_revision_before_readback(self):
        for steps, commands in [(2, 9), (3, 10), (6, 9)]:
            with self.subTest(steps=steps, commands=commands):
                world = RevisionEditor()
                planner = Planner([RESEARCH, act(ADD['action'], ADD['arguments']),
                                   act('content.list', {'path': '/Game/Other'})], [CHECK])
                approvals = []
                agent = TaskAgent(world, planner, permissions='review', max_steps=steps,
                                  max_commands=commands, approve=lambda p: approvals.append(p) or True)
                with patch('unreal_harness.verification.reopen.verify_saved_state', return_value={
                        'success': True, 'checks': [], 'result': {'commands': []}}):
                    report = agent.run('Edit the Blueprint, compile and save')
                self.assertEqual(report['phase'], 'budget', report.get('error'))
                self.assertFalse(report['success'])
                self.assertEqual(report['commands_submitted'], commands)
                self.assertFalse(world.dirty)
                self.assertEqual([p['commands'][0]['action'] for p in approvals], [ADD['action'], 'blueprint.compile'])
                self.assertTrue(all(c['success'] for c in report['acceptance']))

    def test_no_write_when_first_batch_would_consume_the_compile_reserve(self):
        world = RevisionEditor()
        planner = Planner([RESEARCH, act(ADD['action'], ADD['arguments'])], [CHECK])
        report = TaskAgent(world, planner, max_commands=8).run('Edit the Blueprint, compile and save')
        self.assertEqual(report['phase'], 'budget', report.get('error'))
        self.assertFalse(any(d['commands'][0]['action'] == ADD['action'] for d in world.documents))
