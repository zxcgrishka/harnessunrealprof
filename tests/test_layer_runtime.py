import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_layer_mcp import SERVER
from test_prompt_plan import Planner, World, RESEARCH, act
from unreal_harness.mcp import load
from unreal_harness.unreal.protocol import step_schema, validate_step
from unreal_harness.session.agent import TaskAgent
from unreal_harness.tools import ToolRegistry


EXTERNAL = dict(status='external', tool_name='mcp.demo.echo', commands=[],
                arguments_json='{"key":17}', reason='Check external reference')


class LayerPlanner(Planner):
    def __init__(self):
        super().__init__()
        self.views = []
        self.actions = iter([RESEARCH, EXTERNAL, act('content.create_folder', {'path': '/Game/First'}),
                             dict(status='finish', commands=[], reason='verify')])

    def next_step(self, task, context):
        self.views.append(context['session_state'])
        return next(self.actions)


class LayerRuntimeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.world = World(root)
        script = root / 'fixture.py'
        script.write_text(SERVER)
        config = root / 'tools.json'
        config.write_text(json.dumps(dict(servers=dict(demo=dict(command=sys.executable,
                                                                 args=['-u', str(script)])))))
        self.pool = load(config)
        self.addCleanup(self.pool.close)
        self.pool.__enter__()
        self.planner = LayerPlanner()

    def test_external_observation_then_native_acceptance(self):
        approvals = []
        agent = TaskAgent(self.world, self.planner, permissions='review', external_tools=self.pool,
                          approve=lambda p: approvals.append(p) or True)
        result = agent.run('Create first room')
        self.assertTrue(result['success'], result.get('error'))
        self.assertNotIn('external_tools', self.planner.views[0])
        self.assertIn('mcp.demo.echo', self.planner.views[1]['external_tools'])
        observed = self.planner.views[2]['external_observations'][0]
        self.assertFalse(observed['trusted'])
        self.assertIn('17', observed['content'])
        self.assertEqual(approvals[0]['commands'][0]['action'], 'mcp.demo.echo')
        self.assertFalse(any(c['action'].startswith('mcp.') for d in self.world.documents for c in d['commands']))
        self.assertEqual(result['latest_acceptance'][0]['id'], 'folder')
        self.assertEqual(sum(e['kind'] == 'external_response' for e in agent.events), 1)

    def test_review_denial_stops_before_server_request(self):
        agent = TaskAgent(self.world, self.planner, permissions='review', external_tools=self.pool,
                          approve=lambda p: False)
        result = agent.run('Create first room')
        self.assertEqual(result['phase'], 'approval_denied')
        self.assertFalse(any(e['kind'] == 'external_request' for e in agent.events))
        self.assertIsNone(self.planner.trace_callback)

    def test_disconnect_requires_correlated_resolution_and_prevents_replay(self):
        agent = TaskAgent(self.world, self.planner, external_tools=self.pool)
        with patch.object(self.pool, 'call', side_effect=OSError('connection lost')) as call:
            result = agent.run('Create first room')
            self.assertFalse(result['success'])
            ident = next(e['document']['run_id'] for e in agent.events if e['kind'] == 'external_request')
            with self.assertRaisesRegex(ValueError, ident):
                agent.resume(result['task_id'])
            with self.assertRaisesRegex(ValueError, 'match'):
                agent.resume(result['task_id'], external_resolution='wrong=applied')
            resumed = TaskAgent(self.world, LayerPlanner(), external_tools=self.pool)
            retry = resumed.resume(result['task_id'], external_resolution=ident + '=applied')
            self.assertIn('already confirmed', retry.get('error', ''))
            call.assert_called_once()

    def test_external_cannot_enter_native_or_read_only_paths(self):
        registry = ToolRegistry(None, self.pool)
        with self.assertRaises(ValueError):
            registry.submit(None, dict(commands=[dict(action=EXTERNAL['tool_name'])]), 'acceptance')
        schema = step_schema({}, external=self.pool.catalog())
        for phase in ['research', 'reconcile']:
            with self.assertRaises(ValueError):
                validate_step(EXTERNAL, schema, task='inspect', phase=phase, available=set())
        for invalid in [dict(EXTERNAL, tool_name='mcp.hidden.echo'), dict(EXTERNAL, arguments_json='[]')]:
            with self.assertRaises(ValueError):
                validate_step(invalid, schema, task='check', phase='action', available=set())
