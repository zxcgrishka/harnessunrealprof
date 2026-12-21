import json
import io
import math
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import patch

from unreal_harness.execution.transport import FileExecutionTransport, UnrealExecutionError, validate_response
from unreal_harness.unreal.contracts.compatibility import validate_runtime
from unreal_harness.unreal.contracts.action_contract import CONTRACT_FINGERPRINT, describe_contract
from unreal_harness.execution.single_pass import AgentRun
from unreal_harness.cli import main
from unreal_harness.session.agent import TaskAgent
from scripts import install
from test_task_agent import World, Planner, FINISH, act


class RuntimeSafetyTests(unittest.TestCase):
    def legacy_transport(self, fingerprint=None, described=None, versioned=True):
        class LegacyTransport:
            def __init__(self):
                self.documents = []

            def submit(self, document, **kwargs):
                self.documents.append(document)
                if document.get('dry_run'):
                    return {'success': True, 'commands': []}
                commands = []
                for command in document['commands']:
                    action = command['action']
                    names = ['system.capabilities', 'system.describe_actions', 'level.inspect']
                    if action == 'system.capabilities':
                        data = {'actions': names, 'engine_version': '5.8'}
                        if versioned:
                            data['contract_version'] = '1.0'
                        if fingerprint is not None:
                            data['contract_fingerprint'] = fingerprint
                    elif action == 'system.describe_actions':
                        actions = describe_contract(names)
                        inspect = next(meta for meta in actions if meta['name'] == 'level.inspect')
                        del inspect['arguments_schema']['properties']['tag']
                        data = {'actions': actions, 'contract_version': '1.0'}
                        if described is not None:
                            data['contract_fingerprint'] = described
                    else:
                        data = {'total': 1, 'actors': [{'label': 'Fixture'}]}
                    commands.append({'id': command['id'], 'action': action, 'success': True, 'data': data})
                return {'success': True, 'commands': commands}

        return LegacyTransport()

    def test_legacy_runtime_catalog_is_narrowed_before_either_agent_plans(self):
        probe = {'id': 'probe', 'action': 'level.inspect', 'arguments': {}}
        criteria = [{'id': 'actor', 'description': 'Found Fixture', 'command': probe,
                     'path': 'actors', 'operator': 'contains', 'value': {'label': 'Fixture'}}]
        for stepped in (False, True):
            with self.subTest(stepped=stepped):
                transport = self.legacy_transport()
                contexts = []
                if stepped:
                    planner = Planner([act('level.inspect', {}), FINISH], criteria=criteria)
                    contexts = planner.contexts
                    agent = TaskAgent(transport, planner)
                else:
                    def plan(task, context):
                        contexts.append(context)
                        return {'commands': [probe]}
                    agent = AgentRun(transport, plan)
                result = agent.run('Inspect the Fixture actor', read_only=True)
                self.assertTrue(result['success'], result)
                self.assertEqual(transport.documents[1]['commands'][0]['action'], 'system.describe_actions')
                meta = next(meta for meta in contexts[0]['action_catalog'] if meta['name'] == 'level.inspect')
                self.assertIn('query', meta['arguments_schema']['properties'])
                self.assertNotIn('tag', meta['arguments_schema']['properties'])

    def test_legacy_runtime_unsupported_arguments_do_not_reach_unreal(self):
        for versioned in (True, False):
            with self.subTest(versioned=versioned):
                transport = self.legacy_transport(versioned=versioned)
                command = act('level.inspect', {'tag': 'Fixture'})
                result = TaskAgent(transport, Planner([command])).run('Inspect the Fixture actor')
                self.assertFalse(result['success'], result)
                self.assertIn('update the installed runtime', result['error'])
                self.assertEqual([d['commands'][0]['action'] for d in transport.documents],
                                 ['system.capabilities', 'system.describe_actions'])

    def test_ask_accepts_source_drift_only_after_negotiating_live_schema(self):
        transport = self.legacy_transport()
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(io.StringIO()) as output:
            root = Path(directory)
            project = root / 'Legacy.uproject'
            project.write_text('{"EngineAssociation":"5.8"}', encoding='utf-8')
            install.install(install.parse_args(['--project', str(project), '--enable-plugins']))
            path = root / 'Content/Python/action_contract.py'
            path.write_text(path.read_text(encoding='utf-8') + '\n# Previous installed revision\n', encoding='utf-8')
            output.seek(0)
            output.truncate(0)
            with patch('unreal_harness.cli.OpenAICompatiblePlanner') as planner:
                planner.return_value.return_value = {'commands': [{'id': 'read', 'action': 'level.inspect'}]}
                code = main(['ask', '--project', str(project), '--single-pass', '--model', 'fixture', '--json',
                             'Inspect the Fixture actor'], transport_factory=lambda *_args, **_kwargs: transport)
            self.assertEqual(code, 0, output.getvalue())
            self.assertTrue(json.loads(output.getvalue())['success'])
            self.assertEqual(transport.documents[1]['commands'][0]['action'], 'system.describe_actions')

    def test_matching_runtime_fingerprint_uses_local_catalog_without_second_probe(self):
        transport = self.legacy_transport(fingerprint=CONTRACT_FINGERPRINT)

        def plan(task, context):
            catalog = {meta['name']: meta for meta in context['action_catalog']}
            self.assertIn('tag', catalog['level.inspect']['arguments_schema']['properties'])
            return {'commands': [{'id': 'read', 'action': 'level.inspect'}]}

        self.assertTrue(AgentRun(transport, plan).run('Inspect the Fixture actor')['success'])
        self.assertEqual(transport.documents[1]['commands'][0]['action'], 'level.inspect')

    def test_changed_runtime_fingerprint_during_discovery_stops_before_model(self):
        for described in ('0' * 64, '1' * 64):
            with self.subTest(described=described):
                transport = self.legacy_transport(fingerprint='0' * 64, described=described)
                planner = Planner([act('level.inspect', {})], criteria=[])
                TaskAgent(transport, planner).run('Inspect the Fixture actor')
                self.assertEqual(bool(planner.contexts), described == '0' * 64)

    def test_incompatible_fixed_criterion_stops_before_action(self):
        transport = self.legacy_transport()
        criteria = [{'id': 'actor', 'description': 'Found Fixture', 'path': 'total', 'operator': 'gte', 'value': 1,
                     'command': {'id': 'probe', 'action': 'level.inspect', 'arguments': {'tag': 'Fixture'}}}]
        planner = Planner([act('level.inspect', {}), FINISH], criteria=criteria)
        result = TaskAgent(transport, planner).run('Inspect the Fixture actor')
        self.assertFalse(result['success'])
        self.assertIn('update the installed runtime', result['error'])
        self.assertEqual(len(planner.contexts), 1)

    def test_invalid_timeout_cannot_publish(self):
        with tempfile.TemporaryDirectory() as root:
            for value in (0, -1, float("nan"), float("inf"), True):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    FileExecutionTransport(root, timeout=value)
            transport = FileExecutionTransport(root)
            with self.assertRaises(ValueError):
                transport.submit({"commands": []}, timeout=math.nan)
            self.assertFalse(transport.input_path.exists())

    def test_malformed_late_reply_cannot_clear_pending(self):
        with tempfile.TemporaryDirectory() as root:
            transport = FileExecutionTransport(root)
            pending = {"format_version": "1.0", "run_id": "pending", "commands": []}
            transport.input_path.parent.mkdir(parents=True)
            for path in (transport.input_path, transport.pending_path):
                path.write_text(json.dumps(pending), encoding="utf-8")
            original = transport.input_path.read_bytes()
            for reply in ({"run_id": pending["run_id"]}, {"run_id": pending["run_id"], "success": True, "commands": [], "execution_status": "unknown"}):
                transport.result_path.write_text(json.dumps(reply))
                with self.assertRaisesRegex(UnrealExecutionError, "Previous request"):
                    transport.submit({"commands": []})
                self.assertTrue(transport.pending_path.exists())
                self.assertEqual(transport.input_path.read_bytes(), original)

    def test_success_must_include_unique_successful_command_results(self):
        document = {"run_id": "test", "commands": [{"id": "read", "action": "content.list", "arguments": {}}]}
        for commands in ([], [{"id": "read", "success": False}], [{"id": "read", "success": True}] * 2):
            with self.subTest(commands=commands), self.assertRaises(UnrealExecutionError):
                validate_response({"run_id": "test", "success": True, "commands": commands}, document)

    def test_dryrun_empty_result_and_failed_validation_are_known_outcomes(self):
        document = {"run_id": "test", "dry_run": True, "commands": [{"id": "read", "action": "content.list"}]}
        validate_response({"run_id": "test", "success": True, "commands": []}, document)
        validate_response({"run_id": "test", "success": False, "commands": []}, dict(document, dry_run=False))

    def test_invalid_changed_objects_and_correlation_rejected(self):
        with self.assertRaisesRegex(UnrealExecutionError, "correlation"):
            validate_response({"success": True, "commands": []}, {"commands": []})
        for extra in ({"changed_objects": "not a list"}, {"run_id": "wrong"}):
            with self.assertRaises(UnrealExecutionError):
                validate_response({"run_id": "test", "success": True, "commands": [], **extra}, {"run_id": "test", "commands": []})

    def test_incompatible_caps_stop_before_model(self):
        world, planner = World(), Planner([])
        original = world.submit
        def submit(document, **kwargs):
            result = original(document, **kwargs)
            result["commands"][0]["data"]["engine_version"] = "5.7.4"
            return result
        with patch.object(world, "submit", side_effect=submit):
            result = TaskAgent(world, planner).run("inspect")
        self.assertFalse(result["success"])
        self.assertIn("expected 5.8", result["error"])
        self.assertEqual(planner.contexts, [])

    def test_engine_and_contract_match_exactly(self):
        validate_runtime({"engine_version": "5.8.3-123+++UE5", "contract_version": "1.0"})
        for data in ({"engine_version": "5.80"}, {"engine_version": "6.0"}, {"contract_version": "2.0"}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                validate_runtime(data)
