import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from unreal_harness.diagnostics.evaluation import load_suite, render, score
from scripts.run_agent_evals import case_metrics, main, reopen_case

ROOT = Path(__file__).resolve().parents[1]


class AgentEvaluationTests(unittest.TestCase):
    def test_goal_plan_preserves_evidence_across_workers(self):
        def execute(agent, task, **kwargs):
            for stage in ('first', 'second'):
                for kind in ('model_request', 'model_response', 'recovery_decision'):
                    agent.progress_callback(dict(kind=kind, task_id=stage))
                agent.progress_callback(dict(kind='hook_result', task_id=stage, success=True))
                agent.progress_callback(dict(kind='context_snapshot', task_id=stage, compacted=True))
                agent.progress_callback(dict(kind='unreal_request', task_id=stage,
                                             document=dict(run_id=stage, commands=[dict(action='level.inspect')])))
                agent.progress_callback(dict(kind='unreal_response', task_id=stage, request_id=stage,
                                             result=dict(run_id=stage, audit_path='native', commands=[dict(success=True)])))
            return dict(success=True)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / 'report.json'
            planner = SimpleNamespace(model='fixture', profile={}, server_capabilities={})
            with patch('scripts.run_agent_evals.inspect_project', return_value=(root, [])), \
                    patch('scripts.run_agent_evals.OpenAICompatiblePlanner', return_value=planner), \
                    patch('scripts.run_agent_evals.TaskAgent') as agent, \
                    patch('scripts.run_agent_evals.EvalTransport') as transport, \
                    patch('scripts.run_agent_evals.score', return_value=dict(success=True)), \
                    patch('unreal_harness.planning.prompt_plan.run_prompt', side_effect=execute):
                transport.return_value.pending_path.exists.return_value = False
                transport.return_value.submit.return_value = dict(success=True)
                self.assertEqual(main(['--suite', str(ROOT / 'evals/reliability-tasks.json'), '--case', 'find_actor',
                                       '--project', str(root / 'Test.uproject'), '--goal-plan', '--output', str(output)]), 0)
                agent.return_value.run.assert_not_called()
            case = json.loads(output.read_text(encoding='utf-8'))['cases'][0]
            self.assertEqual(case['stage_ids'], ['first', 'second'])
            self.assertEqual(case['metrics']['model_requests'], 2)
            self.assertEqual(case['metrics']['recovery_attempts'], 2)
            self.assertEqual(case['hook_failures'], 0)
            self.assertEqual(case['context_compactions'], 2)
            self.assertEqual(len(case['release_evidence']['native_confirmations']), 2)

    def test_pending_reopen_is_not_counted_as_success_or_fail_fast(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            planner = SimpleNamespace(model="fixture", profile={}, server_capabilities={})
            observed = []
            def reopen(*args):
                summary = json.loads(output.read_text(encoding="utf-8"))
                observed.append((summary["completed"], summary["passed"]))
                return {"success": len(observed) == 1}
            with patch("scripts.run_agent_evals.evaluation_project", return_value=nullcontext(root / "Test.uproject")), \
                    patch("scripts.run_agent_evals.inspect_project", return_value=(root, [])), \
                    patch("scripts.run_agent_evals.OpenAICompatiblePlanner", return_value=planner), \
                    patch("scripts.run_agent_evals.TaskAgent") as agent, \
                    patch("scripts.run_agent_evals.EvalTransport") as transport, \
                    patch("scripts.run_agent_evals.score", return_value={"success": True}), \
                    patch("scripts.run_agent_evals.resolve_editor"), \
                    patch("scripts.run_agent_evals.reopen_case", side_effect=reopen):
                agent.return_value.run.return_value = {"success": True}
                transport.return_value.pending_path.exists.return_value = False
                transport.return_value.submit.return_value = {"success": True}
                status = main(["--suite", str(ROOT / "evals/reliability-tasks.json"), "--case", "saved_blueprint",
                               "--disposable", directory, "--reopen", "--fail-fast", "--trials", "2", "--output", str(output)])
            self.assertEqual(observed, [(2, 0), (2, 1)])
            self.assertEqual(status, 1)
            self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["pass_rate"], 0.5)

    def test_three_task_suite_checks_identity_tags_transform_and_saved_blueprint(self):
        suite = load_suite(ROOT / "evals/reliability-tasks.json")
        self.assertEqual([case['id'] for case in suite['cases']], ['find_actor', 'tagged_cube', 'saved_blueprint'])
        expected = suite['cases'][1]['criteria'][0]['value']
        self.assertEqual(expected['tags'], ['HarnessReliability'])
        self.assertEqual(expected['location'], [100, 200, 300])
        self.assertIn('label', expected)
        self.assertTrue(suite['cases'][2]['reopen'])

    def test_metrics_report_actual_requests_corrections_and_stop_reason(self):
        result = {'success': False, 'phase': 'recovery', 'error': 'Could not plan',
                  'model_metrics': {'requests': 5, 'fallbacks': 1}, 'recovery_attempts': 2}
        events = [{'kind': 'model_validation_error', 'will_retry': True},
                  {'kind': 'model_validation_error', 'will_retry': False}, {'kind': 'model_error'}]
        metrics = case_metrics(result, events)
        self.assertEqual(metrics, {'model_requests': 5, 'format_fallbacks': 1, 'correction_retries': 1,
                                  'model_errors': 1, 'recovery_attempts': 2, 'stop_reason': 'Could not plan'})

    def test_reopen_cannot_accept_result_from_another_run(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'Test.uproject'
            project.write_text('{}', encoding='utf-8')
            runtime = project.parent / 'Content/Python'
            runtime.mkdir(parents=True)
            def execute(*args, **kwargs):
                (runtime / 'result.json').write_text(json.dumps({'run_id': 'stale', 'success': True, 'commands': []}), encoding='utf-8')
                return type('Completed', (), {'returncode': 0})()
            with patch('scripts.run_agent_evals.subprocess.run', side_effect=execute):
                with self.assertRaisesRegex(RuntimeError, 'correlation'):
                    reopen_case(project, Path('UnrealEditor-Cmd.exe'), {'criteria': []})

    def test_setup_failure_is_reported_before_agent_has_events(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / 'eval.json'
            planner = SimpleNamespace(model='fixture', profile={}, server_capabilities={})
            with patch('scripts.run_agent_evals.inspect_project', return_value=(Path(directory), [])), \
                    patch('scripts.run_agent_evals.OpenAICompatiblePlanner', return_value=planner), \
                    patch('scripts.run_agent_evals.TaskAgent', return_value=object()), \
                    patch('scripts.run_agent_evals.EvalTransport') as transport:
                transport.return_value.submit.side_effect = RuntimeError('Setup timed out')
                transport.return_value.pending_path.exists.return_value = True
                status = main(['--project', directory, '--case', 'inspect_material', '--output', str(output)])
            self.assertEqual(status, 1)
            record = json.loads(output.read_text(encoding='utf-8'))['cases'][0]
            self.assertEqual(record['metrics']['model_requests'], 0)
            self.assertEqual(record['metrics']['stop_reason'], 'Setup timed out')

    def test_reopen_refuses_to_overwrite_an_outstanding_request(self):
        with tempfile.TemporaryDirectory() as directory:
            project = Path(directory) / 'Test.uproject'
            runtime = project.parent / 'Content/Python'
            runtime.mkdir(parents=True)
            pending = runtime / 'harness.pending.json'
            pending.write_text('{"run_id":"unknown"}', encoding='utf-8')
            with patch('scripts.run_agent_evals.subprocess.run') as execute:
                with self.assertRaisesRegex(RuntimeError, 'Pending'):
                    reopen_case(project, Path('UnrealEditor-Cmd.exe'), {'criteria': []})
            execute.assert_not_called()
            self.assertEqual(pending.read_text(encoding='utf-8'), '{"run_id":"unknown"}')

    def test_shipped_suite_contains_real_prompts_and_golden_checks(self):
        suite = load_suite(ROOT / "evals/agent-tasks.json")
        self.assertIn('blueprint_component', {c['id'] for c in suite['cases']})
        self.assertTrue(any(c.get("read_only") for c in suite["cases"]))
        self.assertTrue(any(c.get("expected") == "unsupported" for c in suite["cases"]))

    def test_model_success_does_not_override_failed_golden_check(self):
        case = render(load_suite(ROOT / "evals/agent-tasks.json")["cases"][0], "/Game/Eval")
        response = {"success": True, "commands": [{"id": "folder", "success": True, "data": {"directory_exists": False}}]}
        grade = score(case, {"success": True, "acceptance": [{"success": True}]}, [response])
        self.assertFalse(grade["success"])

    def test_unsupported_task_must_not_leave_changes(self):
        case = {"expected": "unsupported"}
        self.assertTrue(score(case, {"success": False, "phase": "unsupported"}, [])["success"])
        self.assertFalse(score(case, {"success": False, "phase": "unsupported", "changed_objects": ["/Game/Unexpected"]}, [])["success"])

    def test_case_namespace_is_rendered_in_tasks_and_checks(self):
        case = load_suite(ROOT / "evals/agent-tasks.json")["cases"][1]
        concrete = render(case, "/Game/IsolatedRun")
        self.assertNotIn("{root}", json.dumps(concrete))
        self.assertIn("/Game/IsolatedRun", concrete["task"])

    def test_invalid_golden_mutation_is_rejected(self):
        suite = load_suite(ROOT / "evals/agent-tasks.json")
        suite["cases"][0]["criteria"][0]["command"] = {"id": "bad", "action": "content.create_folder", "arguments": {"path": "/Game/Bad"}}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "suite.json"
            path.write_text(json.dumps(suite), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "read-only"):
                load_suite(path)
